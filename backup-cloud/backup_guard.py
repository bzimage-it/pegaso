#!/usr/bin/env python3
"""Fail-closed, single-pair rclone backups. Python standard library only."""
from __future__ import annotations

import argparse
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import smtplib
import ssl
import stat
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.request
import uuid
from email.message import EmailMessage

from drive_mapping import MappingError, map_inventory, object_id

OK, WARNING, BLOCK, CONFIG, SOURCE, TRANSFER, VERIFY, RETENTION, NOTIFY, LOCKED, UNAVAILABLE = (0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100)
STAGING = 110
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")
RUN_ID = re.compile(r"\d{8}T\d{6}Z-[a-f0-9]{12}\Z")
REMOTE = re.compile(r"([\w.+@](?:[\w .+@-]*[\w.+@-])?):(.*)\Z")
DEFAULT_THRESHOLDS = {
    "deleted_files_pct_block": 5, "deleted_files_absolute_block": 100,
    "total_bytes_reduction_pct_block": 10, "modified_files_pct_warn": 20,
    "modified_files_block": False, "protected_directories": [],
    "small_files_bytes": 1024, "small_files_pct_block": 20,
    "renamed_files_pct_block": 20, "extension_changes_pct_block": 20,
    "history_min_samples": 7, "history_mad_multiplier": 6,
}
CONFIG_KEYS = {
    "schema_version", "job_id", "mode", "source", "destination", "destination_policy",
    "retention_days", "history_window_runs", "bootstrap_requires_approval", "thresholds",
    "notifications", "verify", "source_job_id", "source_mount", "destination_mount",
    "source_device", "destination_device", "min_free_bytes", "approval_ttl_hours",
    "command_timeout_seconds", "export_formats", "exclude", "exclusion_reason",
    "drive_name_policy", "exclude_drive_ids",
}


class BackupError(Exception):
    def __init__(self, message, code=CONFIG):
        super().__init__(message)
        self.code = code


class Progress:
    """Human progress on stderr; never forward unfiltered provider diagnostics."""

    def __init__(self, quiet=False, interval=10):
        self.quiet = quiet
        self.interval = interval

    def emit(self, message):
        if not self.quiet:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] backup-cloud: {message}", file=sys.stderr, flush=True)

    @contextmanager
    def waiting(self, label):
        self.emit(label + "…")
        if self.quiet:
            yield
            return
        stop = threading.Event()
        started = time.monotonic()

        def heartbeat():
            while not stop.wait(self.interval):
                self.emit(f"{label}: ancora in corso ({int(time.monotonic() - started)} s)")

        worker = threading.Thread(target=heartbeat, daemon=True)
        worker.start()
        try:
            yield
        finally:
            stop.set()
            worker.join()


def utcnow():
    return datetime.now(timezone.utc)


def stamp():
    return utcnow().isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False).encode()).hexdigest()


def no_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise BackupError(f"Chiave JSON duplicata: {key}")
        result[key] = value
    return result


def read_json(path):
    try:
        return json.loads(Path(path).read_text(), object_pairs_hook=no_duplicates,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError("numero non finito")))
    except (OSError, ValueError) as exc:
        raise BackupError(f"JSON assente o non valido: {path}") from exc


def no_symlink(path):
    path = Path(os.path.abspath(path))
    for part in [*reversed(path.parents), path]:
        if part.is_symlink():
            raise BackupError(f"Symlink non consentito nel percorso: {part}")
    return path


def atomic_json(path, value):
    path = no_symlink(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as out:
            json.dump(value, out, ensure_ascii=True, sort_keys=True, allow_nan=False)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def known_keys(value, allowed, label):
    if not isinstance(value, dict) or set(value) - allowed:
        raise BackupError(f"Oggetto o chiavi non validi: {label}")


def number(value, label, minimum=0, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < minimum:
        raise BackupError(f"Valore numerico non valido: {label}")
    if integer and not isinstance(value, int):
        raise BackupError(f"È richiesto un intero: {label}")


def relative(path):
    if not isinstance(path, str) or not path or path.startswith("/") or "\x00" in path or "\\" in path:
        raise BackupError("Path inventario non sicuro", SOURCE)
    if any(p in ("", ".", "..") for p in path.split("/")):
        raise BackupError("Path inventario non normalizzato", SOURCE)
    return path


def peer(value):
    if not isinstance(value, str) or not value or "\x00" in value or "\n" in value:
        raise BackupError("Peer non valido")
    match = REMOTE.fullmatch(value)
    if match:
        name, path = match.groups()
        if path.startswith("/") or any(p in (".", "..") for p in path.split("/")):
            raise BackupError("Usare remote:path relativo alla root, senza ..")
        if "//" in path or "\\" in path:
            raise BackupError("Path remoto non normalizzato")
        return name + ":" + path.rstrip("/")
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise BackupError("I percorsi locali devono essere assoluti (o iniziare con ~)")
    return str(no_symlink(path))


def remote(path):
    return REMOTE.fullmatch(path) is not None


def join(root, *parts):
    return root.rstrip("/") + "/" + "/".join(parts) if not root.endswith(":") else root + "/".join(parts)


def contains(a, b):
    return a == b or b.startswith(a.rstrip("/") + "/") or (a.endswith(":") and b.startswith(a))


def overlap(a, b):
    return contains(a, b) or contains(b, a)


def load_config(path):
    cfg = read_json(path)
    known_keys(cfg, CONFIG_KEYS, "configurazione")
    if type(cfg.get("schema_version")) is not int or cfg["schema_version"] != 1:
        raise BackupError("schema_version deve essere 1")
    if not isinstance(cfg.get("job_id"), str) or not ID.fullmatch(cfg["job_id"]):
        raise BackupError("job_id non valido")
    if cfg.get("mode") not in ("versioned", "raw"):
        raise BackupError("mode deve essere versioned o raw")
    cfg["source"], cfg["destination"] = peer(cfg.get("source")), peer(cfg.get("destination"))
    if overlap(cfg["source"], cfg["destination"]):
        raise BackupError("Sorgente e destinazione sovrapposte")
    if cfg["destination"] in ("/", str(Path.home())) or (remote(cfg["destination"]) and cfg["destination"].endswith(":")):
        raise BackupError("Usare una sottodirectory di destinazione dedicata")
    if cfg["mode"] == "raw":
        if remote(cfg["source"]):
            raise BackupError("La sorgente raw deve essere locale")
        if cfg.get("destination_policy") != "mirror" or "retention_days" in cfg:
            raise BackupError("raw richiede destination_policy=mirror e non accetta retention_days")
        if not remote(cfg["destination"]) and not cfg.get("destination_mount"):
            raise BackupError("raw locale richiede destination_mount esplicito")
        if "drive_name_policy" in cfg:
            raise BackupError("drive_name_policy è solo per sorgenti versioned remote")
    elif "destination_policy" in cfg or "source_job_id" in cfg:
        raise BackupError("destination_policy e source_job_id sono solo per raw")
    if cfg["mode"] == "versioned" and remote(cfg["source"]):
        cfg.setdefault("drive_name_policy", "id")
        if cfg["drive_name_policy"] not in ("id", "block"):
            raise BackupError("drive_name_policy deve essere id o block")
    elif "drive_name_policy" in cfg:
        raise BackupError("drive_name_policy richiede una sorgente remota versioned")
    for key, default, minimum in (("history_window_runs", 30, 1), ("min_free_bytes", 104857600, 0),
                                  ("approval_ttl_hours", 24, 1), ("command_timeout_seconds", 3600, 1)):
        cfg.setdefault(key, default)
        number(cfg[key], key, minimum, integer=True)
    if cfg["mode"] == "versioned":
        cfg.setdefault("retention_days", 90)
        number(cfg["retention_days"], "retention_days", 1, integer=True)
    cfg.setdefault("bootstrap_requires_approval", True)
    if type(cfg["bootstrap_requires_approval"]) is not bool:
        raise BackupError("bootstrap_requires_approval deve essere booleano")
    if "source_job_id" in cfg and (not isinstance(cfg["source_job_id"], str) or not ID.fullmatch(cfg["source_job_id"])):
        raise BackupError("source_job_id non valido")
    for side in ("source", "destination"):
        mount_key, device_key = side + "_mount", side + "_device"
        if device_key in cfg and mount_key not in cfg:
            raise BackupError(f"{device_key} richiede {mount_key}")
        if mount_key in cfg:
            cfg[mount_key] = peer(cfg[mount_key])
            if remote(cfg[mount_key]) or remote(cfg[side]) or not contains(cfg[mount_key], cfg[side]):
                raise BackupError(f"Mount non pertinente: {mount_key}")
        if device_key in cfg and (not isinstance(cfg[device_key], str) or not cfg[device_key].startswith("/dev/")):
            raise BackupError("device deve identificare un device sotto /dev/")
    thresholds = cfg.setdefault("thresholds", {})
    known_keys(thresholds, set(DEFAULT_THRESHOLDS), "thresholds")
    for key, default in DEFAULT_THRESHOLDS.items():
        thresholds.setdefault(key, default.copy() if isinstance(default, list) else default)
        if key == "protected_directories":
            if not isinstance(thresholds[key], list):
                raise BackupError("protected_directories deve essere una lista")
            for item in thresholds[key]:
                relative(item)
        elif key == "modified_files_block":
            if type(thresholds[key]) is not bool:
                raise BackupError("modified_files_block deve essere booleano")
        else:
            number(thresholds[key], key)
            if "pct" in key and thresholds[key] > 100:
                raise BackupError(f"Percentuale oltre 100: {key}")
            if key == "history_min_samples":
                number(thresholds[key], key, 1, integer=True)
    cfg.setdefault("export_formats", ["docx", "xlsx", "pptx", "svg"])
    if not isinstance(cfg["export_formats"], list) or not cfg["export_formats"] or any(not isinstance(x, str) or not re.fullmatch(r"[a-z0-9]+", x) for x in cfg["export_formats"]):
        raise BackupError("export_formats deve contenere estensioni semplici")
    cfg.setdefault("exclude", [])
    if not isinstance(cfg["exclude"], list) or any(not isinstance(x, str) or not x or "\n" in x or "\x00" in x for x in cfg["exclude"]):
        raise BackupError("exclude deve essere una lista di pattern rclone")
    if cfg["exclude"] and not cfg.get("exclusion_reason"):
        raise BackupError("Le esclusioni richiedono exclusion_reason")
    if cfg["mode"] == "raw" and cfg["exclude"]:
        raise BackupError("raw replica l'intero albero: exclude non ammesso")
    exclusions = cfg.setdefault('exclude_drive_ids', [])
    if not isinstance(exclusions, list):
        raise BackupError('exclude_drive_ids deve essere una lista di oggetti con id e reason')
    normalized, seen = [], set()
    for exclusion in exclusions:
        # Accept the former string-list format using its shared reason.
        if isinstance(exclusion, str):
            exclusion = {'id': exclusion, 'reason': cfg.get('exclusion_reason')}
        if not isinstance(exclusion, dict):
            raise BackupError('Ogni esclusione Drive deve contenere id e reason')
        known_keys(exclusion, {'id', 'reason'}, 'esclusione Drive')
        ident, reason = exclusion.get('id'), exclusion.get('reason')
        if not isinstance(ident, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', ident) or ident in seen:
            raise BackupError('Le esclusioni Drive richiedono ID validi e univoci')
        if not isinstance(reason, str) or not reason.strip():
            raise BackupError('Ogni esclusione Drive richiede una reason non vuota')
        seen.add(ident)
        normalized.append({'id': ident, 'reason': reason})
    cfg['exclude_drive_ids'] = normalized
    if normalized:
        if cfg.get('drive_name_policy') != 'id':
            raise BackupError('exclude_drive_ids richiede una sorgente Drive versioned con politica id')
    cfg.setdefault("verify", {"mode": "metadata"})
    known_keys(cfg["verify"], {"mode"}, "verify")
    if cfg["verify"].get("mode") not in ("metadata", "download"):
        raise BackupError("verify.mode deve essere metadata o download")
    cfg.setdefault("notifications", {})
    validate_notifications(cfg["notifications"])
    return cfg


def validate_notifications(settings):
    known_keys(settings, {"log", "email", "webhook", "success"}, "notifications")
    for key in ("log", "success"):
        if key in settings and type(settings[key]) is not bool:
            raise BackupError(f"notifications.{key} deve essere booleano")
    if settings.get("log") is False:
        raise BackupError("Il log locale non può essere disabilitato")
    known_keys(settings.get("email", {}), {"enabled", "host", "port", "from", "to", "username_env", "password_env"}, "email")
    known_keys(settings.get("webhook", {}), {"enabled", "url_env"}, "webhook")
    for channel in ("email", "webhook"):
        value = settings.get(channel, {})
        if type(value.get("enabled", False)) is not bool:
            raise BackupError("enabled deve essere booleano")
        if value.get("enabled"):
            required = ("host", "from", "to") if channel == "email" else ("url_env",)
            if any(not isinstance(value.get(k), str) or not value[k] or "\n" in value[k] or "\r" in value[k] for k in required):
                raise BackupError(f"Configurazione {channel} incompleta")
            if channel == "email":
                number(value.get("port", 587), "email.port", 1, integer=True)
        for key in ("username_env", "password_env", "url_env"):
            if key in value and (not isinstance(value[key], str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value[key])):
                raise BackupError("Nome variabile d'ambiente non valido")


def normalize_inventory(items):
    if not isinstance(items, list):
        raise BackupError("Inventario non è una lista", SOURCE)
    result, folded, collisions = {}, {}, []
    for row in items:
        if not isinstance(row, dict) or type(row.get("IsDir")) is not bool:
            raise BackupError("Elemento inventario non valido", SOURCE)
        path = relative(row.get("Path"))
        key = unicodedata.normalize("NFC", path).casefold()
        if path in result:
            collisions.append(("path duplicato", path, path, result[path]["id"], row.get("ID")))
            continue
        if key in folded:
            previous = folded[key]
            reason = "maiuscole/minuscole" if previous.casefold() == path.casefold() else "normalizzazione Unicode"
            collisions.append((reason, previous, path, result[previous]["id"], row.get("ID")))
            continue
        folded[key] = path
        size = row.get("Size")
        if size is not None and (type(size) is not int or size < -1):
            raise BackupError("Dimensione inventario non valida", SOURCE)
        if size == -1:
            size = None
        hashes = row.get("Hashes") or {}
        if not isinstance(hashes, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in hashes.items()):
            raise BackupError("Hash inventario non validi", SOURCE)
        modtime = row.get("ModTime") or None
        if modtime is not None:
            try:
                if datetime.fromisoformat(modtime.replace("Z", "+00:00")).tzinfo is None:
                    raise ValueError()
            except (ValueError, AttributeError) as exc:
                raise BackupError("Timestamp inventario non valido", SOURCE) from exc
        entry = {"dir": row["IsDir"], "size": None if row["IsDir"] else size,
                 "mtime": None if row["IsDir"] else modtime,
                 "id": row.get("ID"), "hashes": {k.lower().replace("-", ""): v for k, v in hashes.items() if v},
                 "mime": row.get("MimeType"), "export": None}
        if entry["id"] is not None and not isinstance(entry["id"], str):
            raise BackupError("ID inventario non valido", SOURCE)
        if entry["mime"] is not None and not isinstance(entry["mime"], str):
            raise BackupError("MIME inventario non valido", SOURCE)
        if not entry["dir"] and (size is None or str(entry["mime"]).startswith("application/vnd.google-apps.")):
            entry["export"] = PurePosixPath(path).suffix.lstrip(".") or None
        result[path] = entry
    if collisions:
        details = []
        for reason, first, second, first_id, second_id in collisions[:20]:
            paths = f"{first!r} e {second!r}"
            ids = f" (ID {first_id!r}, {second_id!r})" if first_id is not None or second_id is not None else ""
            details.append(f"- {reason}: {paths}{ids}")
        suffix = f"\nMostrate le prime 20 di {len(collisions)} collisioni." if len(collisions) > 20 else ""
        raise BackupError(f"Collisioni nell'inventario ({len(collisions)}):\n" + "\n".join(details) + suffix
                          + "\nNessun file ignorato o rinominato automaticamente. "
                          + "I nomi differenti solo per maiuscole/Unicode sono bloccati dalla politica portabile; "
                          + "i path identici non sono rappresentabili senza ambiguità.", SOURCE)
    for path, entry in result.items():
        for parent in PurePosixPath(path).parents:
            if str(parent) != "." and str(parent) in result and not result[str(parent)]["dir"]:
                raise BackupError("Conflitto file/directory nell'inventario", SOURCE)
    return dict(sorted(result.items()))


def files(inventory):
    return {p: e for p, e in inventory.items() if not e["dir"]}


def same_mtime(first, second):
    if first is None or second is None:
        return first == second
    a = datetime.fromisoformat(first.replace('Z', '+00:00'))
    b = datetime.fromisoformat(second.replace('Z', '+00:00'))
    return abs(a - b) <= timedelta(microseconds=1)


def changed(a, b):
    if a["dir"] != b["dir"]:
        return True
    if a["dir"]:
        return False
    common = set(a["hashes"]) & set(b["hashes"])
    return a["size"] != b["size"] or not same_mtime(a["mtime"], b["mtime"]) or any(a["hashes"][h] != b["hashes"][h] for h in common)


def compare(before, after):
    old, new = files(before), files(after)
    removed, added = sorted(set(old) - set(new)), sorted(set(new) - set(old))
    modified = sorted(p for p in old.keys() & new.keys() if changed(old[p], new[p]))
    old_ids, new_ids = {}, {}
    for path in removed:
        if old[path]["id"]:
            old_ids.setdefault(old[path]["id"], []).append(path)
    for path in added:
        if new[path]["id"]:
            new_ids.setdefault(new[path]["id"], []).append(path)
    renamed = [[old_ids[i][0], new_ids[i][0]] for i in old_ids.keys() & new_ids.keys() if len(old_ids[i]) == len(new_ids[i]) == 1]
    denominator = len(old)
    pct = lambda n: 100 * n / denominator if denominator else 0
    known_paths = [p for p in old if old[p]["size"] is not None and (p not in new or new[p]["size"] is not None)]
    old_bytes = sum(old[p]["size"] for p in known_paths)
    new_bytes = sum(new[p]["size"] for p in known_paths if p in new)
    return {"added": added, "removed": removed, "modified": modified, "renamed": sorted(renamed),
            "old_count": len(old), "new_count": len(new), "removed_pct": pct(len(removed)),
            "modified_pct": pct(len(modified)), "renamed_pct": pct(len(renamed)),
            "old_bytes": old_bytes, "new_bytes": new_bytes,
            "bytes_reduction_pct": max(0, 100 * (old_bytes - new_bytes) / old_bytes) if old_bytes else 0,
            "change_volume": len(removed) + len(added) + len(modified)}


def rule(code, severity, detail, bypassable=True):
    return {"code": code, "severity": severity, "detail": detail, "bypassable": bypassable}


def evaluate(before, candidate, destination, cfg, metrics_history, desired=None):
    thresholds = cfg["thresholds"]
    diff = compare(before or {}, candidate)
    plan = compare(destination, candidate if desired is None else desired)
    rules = []
    if not files(candidate):
        rules.append(rule("empty_source", "BLOCK", "Sorgente senza file: controllare inventario e mount", False))
    dangling = [entry for entry in candidate.values() if entry.get('representation') == 'dangling_shortcut_descriptor']
    if dangling:
        rules.append(rule('dangling_shortcuts', 'WARN', f'{len(dangling)} collegamenti Drive senza bersaglio accessibile: previsti solo descrittori JSON, senza contenuto dei bersagli'))
        unavailable = {entry['id'] for entry in dangling}
        if before and any(entry.get('id') and entry.get('representation') != 'dangling_shortcut_descriptor'
                          and '\t' in entry['id'] and entry['id'].rsplit('\t', 1)[-1] in unavailable for entry in before.values()):
            rules.append(rule('shortcut_target_unavailable', 'BLOCK', 'Un collegamento prima leggibile non è più accessibile: approvare esplicitamente la sostituzione del contenuto corrente con un descrittore'))
    if before is None and (cfg["bootstrap_requires_approval"] or destination):
        rules.append(rule("bootstrap", "BLOCK", "Inizializzazione/adozione della destinazione da approvare"))
    for label, delta in (("source", diff), ("destination", plan)):
        if delta["removed_pct"] > thresholds["deleted_files_pct_block"] or len(delta["removed"]) > thresholds["deleted_files_absolute_block"]:
            rules.append(rule(label + "_deletions", "BLOCK", f"Rimozioni: {len(delta['removed'])} ({delta['removed_pct']:.2f}%)"))
        if delta["bytes_reduction_pct"] > thresholds["total_bytes_reduction_pct_block"]:
            rules.append(rule(label + "_bytes", "BLOCK", f"Riduzione byte: {delta['bytes_reduction_pct']:.2f}%"))
        if delta["modified_pct"] > thresholds["modified_files_pct_warn"]:
            rules.append(rule(label + "_modifications", "BLOCK" if thresholds["modified_files_block"] else "WARN", f"Modifiche: {delta['modified_pct']:.2f}%"))
    if before:
        for path in thresholds["protected_directories"]:
            old_paths = [entry.get('source_path', p) for p, entry in before.items()]
            new_paths = [entry.get('source_path', p) for p, entry in candidate.items()]
            if any(p == path or p.startswith(path + '/') for p in old_paths) and not any(p == path or p.startswith(path + '/') for p in new_paths):
                rules.append(rule("protected_directory:" + path, "BLOCK", "Directory protetta scomparsa"))
        old, new = files(before), files(candidate)
        tiny = sum(1 for p in old.keys() & new.keys() if old[p]["size"] is not None and new[p]["size"] is not None and old[p]["size"] > thresholds["small_files_bytes"] >= new[p]["size"])
        if old and tiny * 100 / len(old) > thresholds["small_files_pct_block"]:
            rules.append(rule("small_files", "BLOCK", f"File diventati piccoli: {tiny}"))
        if diff["renamed_pct"] > thresholds["renamed_files_pct_block"]:
            rules.append(rule("renames", "BLOCK", f"Rinomine: {len(diff['renamed'])}"))
        extension_changes = sum(PurePosixPath(a).suffix != PurePosixPath(b).suffix for a, b in diff["renamed"])
        # Also catch mass extension changes where stable provider IDs are unavailable.
        unmatched_old = set(diff["removed"]) - {a for a, _ in diff["renamed"]}
        unmatched_new = set(diff["added"]) - {b for _, b in diff["renamed"]}
        stems = {str(PurePosixPath(p).with_suffix("")) for p in unmatched_new}
        extension_changes += sum(str(PurePosixPath(p).with_suffix("")) in stems for p in unmatched_old)
        if old and extension_changes * 100 / len(old) > thresholds["extension_changes_pct_block"]:
            rules.append(rule("extensions", "BLOCK", f"Cambi estensione: {extension_changes}"))
    samples = [m["change_volume"] for m in metrics_history[-cfg["history_window_runs"]:]]
    if len(samples) < thresholds["history_min_samples"]:
        rules.append(rule("statistics_warmup", "INFO", f"Campioni validi: {len(samples)}"))
    else:
        median = statistics.median(samples)
        mad = statistics.median(abs(v - median) for v in samples)
        boundary = median + thresholds["history_mad_multiplier"] * max(mad, 1)
        if diff["change_volume"] > boundary:
            rules.append(rule("historical_outlier", "BLOCK", f"Volume {diff['change_volume']} > soglia robusta {boundary}"))
    return diff, plan, rules


def assert_local_tree(path, missing=False):
    root = no_symlink(path)
    if not root.exists() and missing:
        return
    if not root.is_dir():
        raise BackupError("Directory locale assente", UNAVAILABLE)
    def onerror(_):
        raise BackupError("Scansione locale incompleta", SOURCE)
    for current, dirs, names in os.walk(root, followlinks=False, onerror=onerror):
        for name in dirs + names:
            mode = os.lstat(Path(current) / name).st_mode
            if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                raise BackupError("Symlink o file speciale non supportato: scansione interrotta", SOURCE)


class Rclone:
    def __init__(self, cfg, progress=None):
        self.cfg = cfg
        self.progress = progress or Progress(quiet=True)
        if not shutil.which("rclone"):
            raise BackupError("Dipendenza mancante: rclone")
        self.common = ["--retries", "1", "--low-level-retries", "2", "--contimeout", "15s", "--timeout", "2m",
                       "--drive-export-formats", ",".join(cfg["export_formats"])]
        # Exclude only on source/destination inventories and sync, never retention.
        self.filters = [arg for pattern in cfg["exclude"] for arg in ("--exclude", pattern)]
        self.local_roots = {}
        self.configured_remotes = None
        self.drive_enabled = False
        self.drive_seed = None
        self.drive_map = None
        self.drive_inventory = None
        self.drive_receipts = {}
        self.drive_baseline = {}
        self.precommit_check = None
        self.drive_root_id = None
        self.failure_context = None
        self.lock_fds = ()
        self.stage_started = None
        self.prepared_candidates = None
        self.record_prepared = None
        self.transfer_failures = []
        self.reused_files = []
        self.excluded_files = []

    def initialize_drive(self, features):
        if (self.cfg.get("drive_name_policy") != "id" or features["Features"].get("IsLocal")
                or self.drive_enabled or not features["Features"].get("Command")):
            return
        help_text = self.call(["backend", "help", self.cfg["source"]], CONFIG).decode('utf-8')
        names = set(re.findall(r'^###\s+(\w+)\s*$', help_text, re.MULTILINE))
        self.drive_enabled = {"copyid", "exportformats"} <= names
        if self.cfg.get('exclude_drive_ids') and not self.drive_enabled:
            raise BackupError('Esclusioni per ID richieste su un backend senza mappatura Drive')
        if self.drive_enabled:
            if self.cfg["exclude"]:
                raise BackupError("Le esclusioni per path non sono compatibili con la mappatura ID; usare una root Drive dedicata")
            self.progress.emit("Sorgente Google Drive: mappatura persistente per ID attiva")
            self.resolve_drive_root()

    def resolve_drive_root(self):
        match = REMOTE.fullmatch(self.cfg['source'])
        suffix = match.group(2)
        if not suffix:
            return
        root = match.group(1) + ':'
        ident = None
        for component in suffix.split('/'):
            args = ['lsjson', root]
            if ident:
                args += ['--drive-root-folder-id', ident]
            rows = self.json(args)
            if not isinstance(rows, list):
                raise BackupError('Elenco cartelle sorgente non valido', SOURCE)
            matches = [r for r in rows if isinstance(r, dict) and r.get('IsDir') is True and r.get('Path') == component]
            if len(matches) != 1:
                raise BackupError('Root sorgente assente o ambigua: configurare un remote rclone con root_folder_id esplicito', SOURCE)
            try:
                ident = object_id(matches[0].get('ID')).split('\t', 1)[0]
            except MappingError as exc:
                raise BackupError(str(exc), SOURCE) from exc
        if self.drive_seed and self.drive_seed.get('source_root_id') not in (None, ident):
            raise BackupError('Identità della cartella sorgente cambiata rispetto al manifest', SOURCE)
        self.drive_root_id = ident

    def call(self, args, code=SOURCE, allow_missing=False, input_data=None):
        # Avoid shell parsing and rclone's automatic OAuth/browser interaction.
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("RCLONE_") or k == "RCLONE_CONFIG" or k.startswith("RCLONE_CONFIG_")}
        label = {
            "listremotes": "Lettura remote configurati",
            "backend": "Acquisizione file Drive per ID" if len(args) > 1 and args[1] == 'copyid' else "Controllo capacità backend",
            "lsjson": f"Lettura inventario {args[1]!r}" if len(args) > 1 else "Lettura inventario",
            "sync": "Simulazione trasferimento" if "--dry-run" in args else "Trasferimento",
            "check": "Verifica integrale dei contenuti",
            "about": "Controllo quota cloud",
            "cat": "Lettura manifest archivio",
            "rcat": "Salvataggio manifest archivio",
            "purge": "Pulizia area di preparazione gestita" if len(args) > 1 and '/.backup-cloud/staging/' in args[1] else "Eliminazione archivio scaduto",
            "copy": "Aggiornamento dei file preparati",
            "copyto": "Salvataggio export acquisito",
            "move": "Aggiornamento e versionamento dei file preparati",
            "moveto": "Archiviazione di un file rimosso",
            "mkdir": "Creazione directory del backup",
            "rmdir": "Rimozione directory vuota obsoleta",
            "hashsum": "Verifica hash del contenuto",
        }.get(args[0], "Operazione rclone")
        try:
            with self.progress.waiting(label):
                result = subprocess.run(["rclone", *self.common, *args], input=input_data,
                                        capture_output=True, timeout=self.cfg["command_timeout_seconds"], env=env,
                                        pass_fds=self.lock_fds)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise BackupError("rclone non eseguito o timeout; verificare lo stato del trasferimento", code) from exc
        if result.returncode:
            if allow_missing and result.returncode == 3:
                return None
            # Recognize known failures, without echoing provider text or OAuth URLs.
            diagnostic = (result.stderr or b"").decode("utf-8", errors="replace").lower()
            if "didn't find section in config file" in diagnostic:
                hint = "remote non configurato; controllare source/destination e rclone listremotes"
            elif any(s in diagnostic for s in ("invalid_grant", "token has been expired", "token has expired", "failed to refresh token")):
                hint = "autenticazione rclone scaduta o revocata; riconnettere il remote con rclone"
            elif "unknown flag" in diagnostic or "unknown command" in diagnostic:
                hint = "comando/opzione non supportato dalla versione rclone installata"
            elif any(s in diagnostic for s in ("no such host", "network is unreachable", "connection refused", "i/o timeout")):
                hint = "connessione o risoluzione DNS non disponibile"
            elif "permission denied" in diagnostic or "insufficient permission" in diagnostic:
                hint = "permessi insufficienti sul peer o sul filesystem"
            elif "directory not found" in diagnostic:
                hint = "directory non trovata sul peer"
            elif "can't read dangling shortcut" in diagnostic:
                hint = "collegamento Drive con bersaglio non disponibile"
            else:
                hint = "eseguire il controllo rclone equivalente nel terminale per la diagnostica completa"
            operation = " ".join(args[:2]) if args[0] == "backend" else args[0]
            raise BackupError(f"rclone {operation} fallito (exit {result.returncode}): {hint}", code)
        return result.stdout

    def json(self, args, code=SOURCE, allow_missing=False):
        raw = self.call(args, code, allow_missing)
        if raw is None:
            return None
        try:
            return json.loads(raw, object_pairs_hook=no_duplicates)
        except (ValueError, UnicodeError) as exc:
            raise BackupError("Risposta JSON rclone non valida", code) from exc

    def features(self, path):
        if remote(path):
            if self.configured_remotes is None:
                raw = self.call(["listremotes"], CONFIG)
                self.configured_remotes = raw.decode("utf-8").splitlines()
            name = REMOTE.fullmatch(path).group(1) + ":"
            if name not in self.configured_remotes:
                available = ", ".join(repr(value) for value in self.configured_remotes) or "nessuno"
                raise BackupError(f"Remote rclone {name!r} non configurato. Remote disponibili: {available}. Aggiornare source/destination nel JSON.")
        value = self.json(["backend", "features", path], CONFIG)
        if not isinstance(value, dict) or not isinstance(value.get("Features"), dict):
            raise BackupError("Capacità backend non valide")
        if value["Features"].get("IsLocal"):
            self.local_roots[path] = str(no_symlink(value["Root"]))
        return value

    def local_path(self, path):
        if not remote(path):
            return path
        for prefix, actual in self.local_roots.items():
            if contains(prefix, path):
                suffix = path[len(prefix):].lstrip("/")
                return str(no_symlink(Path(actual) / suffix))
        return None

    def inventory(self, path, filtered=True, missing=False):
        if self.drive_enabled and path == self.cfg["source"]:
            return self.mapped_drive_inventory()
        if self.drive_enabled and contains(self.cfg["destination"], path):
            filtered = False
        local = self.local_path(path)
        if local is not None:
            with self.progress.waiting(f"Controllo albero locale {local!r}"):
                assert_local_tree(local, missing)
            if missing and not Path(local).exists():
                self.progress.emit("Destinazione non ancora presente: inventario vuoto")
                return {}
        args = ["lsjson", path, "--recursive", "--hash", "--hash-type", "MD5"]
        if filtered:
            args += self.filters
        value = self.json(args, allow_missing=missing)
        if value is None:
            return {}
        try:
            inventory = normalize_inventory(value)
        except BackupError as exc:
            raise BackupError(f"Inventario del peer {path!r}: {exc}", exc.code) from exc
        file_count = len(files(inventory))
        self.progress.emit(f"Inventario completato: {file_count} file, {len(inventory) - file_count} directory")
        return inventory

    def mapped_drive_inventory(self):
        source = self.cfg["source"]
        root = REMOTE.fullmatch(source).group(1) + ":"
        args = ["lsjson", root if self.drive_root_id else source, "--recursive", "--hash", "--hash-type", "MD5"]
        if self.drive_root_id:
            args += ['--drive-root-folder-id', self.drive_root_id]
        rows = self.json(args)

        def list_folder(ident):
            return self.json(["lsjson", root, "--drive-root-folder-id", ident,
                              "--recursive", "--hash", "--hash-type", "MD5"])
        try:
            inventory, mapping = map_inventory(rows, self.drive_map or self.drive_seed, list_folder, normalize_inventory)
        except MappingError as exc:
            raise BackupError(f"Inventario Drive per ID non valido: {exc}", SOURCE) from exc
        self.drive_map, self.drive_inventory = mapping, inventory
        excluded = {item['id']: item['reason'] for item in self.cfg.get('exclude_drive_ids', [])}
        self.excluded_files = []
        for path, entry in list(inventory.items()):
            if entry.get('id', '').split('\t', 1)[0] in excluded:
                if entry['dir']:
                    raise BackupError('exclude_drive_ids accetta solo file, non directory')
                ident = entry['id'].split('\t', 1)[0]
                self.excluded_files.append({'source_id': entry['id'], 'backup_path': path,
                                            'reason': excluded[ident]})
                del inventory[path]
        if self.drive_root_id:
            self.drive_map['source_root_id'] = self.drive_root_id
        count = sum(record["active"] and record["name"] != record["backup_name"] for record in mapping["records"].values())
        self.progress.emit(f"Inventario Drive completato: {len(files(inventory))} file; {count} nomi distinti tramite manifest")
        return inventory

    def desired_inventory(self, candidate):
        if not self.drive_enabled:
            return candidate
        desired = {p: dict(entry) for p, entry in candidate.items()}
        for path, entry in files(candidate).items():
            if entry.get('representation') == 'dangling_shortcut_descriptor':
                receipt = self.shortcut_receipt(entry)
                desired[path] = {**entry, 'size': receipt['size'], 'hashes': {'md5': receipt['md5']}}
                continue
            receipt = self.drive_receipts.get(entry['mapping_key'])
            if receipt and receipt.get('source_signature') == digest(entry):
                desired[path] = {**entry, 'size': receipt['size'], 'hashes': {'md5': receipt['md5']}}
        return desired

    def shortcut_payload(self, entry):
        return (json.dumps({'schema_version': 1, 'kind': 'google_drive_dangling_shortcut',
                            'source_id': entry['id'], 'source_path': entry['source_path'],
                            'source_mime_type': entry['mime'], 'modified_time': entry['mtime'],
                            'target_status': 'unavailable', 'target_content_copied': False},
                           ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode('utf-8')

    def shortcut_receipt(self, entry):
        payload = self.shortcut_payload(entry)
        return {'source_signature': digest(entry), 'size': len(payload), 'md5': hashlib.md5(payload).hexdigest()}

    def hash_file(self, path, deep=True):
        args = ['hashsum', 'MD5', path]
        if deep:
            args.append('--download')
        raw = self.call(args, VERIFY).decode('utf-8')
        match = re.match(r'^([a-fA-F0-9]{32})\s', raw)
        if not match:
            raise BackupError('Hash del contenuto non disponibile o non valido', VERIFY)
        return match.group(1).lower()

    def receipt_matches(self, item, receipt, path, deep=False):
        if not item or item['dir'] or item['size'] != receipt['size']:
            return False
        actual = item['hashes'].get('md5')
        if deep or not actual:
            actual = self.hash_file(path)
        return actual == receipt['md5']

    def acquire_drive_file(self, path, entry, stage_file):
        expected_md5 = entry['hashes'].get('md5')
        signature = digest(entry)
        ident = entry['id'].split('\t', 1)[0]
        if entry.get('representation') == 'dangling_shortcut_descriptor':
            with tempfile.TemporaryDirectory(prefix='backup-cloud-shortcut-') as temp:
                descriptor = Path(temp) / 'shortcut.json'
                descriptor.write_bytes(self.shortcut_payload(entry))
                if entry['mtime']:
                    modified = datetime.fromisoformat(entry['mtime'].replace('Z', '+00:00')).timestamp()
                    os.utime(descriptor, (modified, modified))
                self.call(['copyto', str(descriptor), stage_file, '--ignore-times'], TRANSFER)
            receipt = self.shortcut_receipt(entry)
        elif expected_md5 and entry['size'] is not None:
            self.call(['backend', 'copyid', REMOTE.fullmatch(self.cfg['source']).group(1) + ':', '--ignore-times', '--', ident, stage_file], TRANSFER)
            receipt = {'source_signature': signature, 'size': entry['size'], 'md5': expected_md5}
        else:
            # Capture a single export once: two exports of a native document need not be byte-identical.
            with tempfile.TemporaryDirectory(prefix='backup-cloud-export-') as temp:
                capture = Path(temp) / ('payload' + PurePosixPath(path).suffix)
                self.call(['backend', 'copyid', REMOTE.fullmatch(self.cfg['source']).group(1) + ':', '--ignore-times', '--', ident, str(capture)], TRANSFER)
                with capture.open('rb') as inp:
                    checksum = hashlib.md5()
                    for block in iter(lambda: inp.read(1024 * 1024), b''):
                        checksum.update(block)
                receipt = {'source_signature': signature, 'size': capture.stat().st_size, 'md5': checksum.hexdigest()}
                self.call(['copyto', str(capture), stage_file, '--ignore-times'], TRANSFER)
        return receipt

    def sync_mapped_drive(self, target, history, delete_limit, dry_run):
        candidate = self.drive_inventory
        if candidate is None or not history or not RUN_ID.fullmatch(history.rsplit('/', 1)[-1]):
            raise BackupError('Trasferimento Drive privo di inventario/storico valido', TRANSFER)
        destination = self.inventory(target, missing=True)
        plan = compare(destination, self.desired_inventory(candidate))
        if len(plan['removed']) > delete_limit:
            raise BackupError('Destinazione cambiata rispetto al piano autorizzato', BLOCK)
        # A mapped preview is a manifest plan: never invoke path-based sync on an ambiguous Drive tree.
        if dry_run:
            self.progress.emit('Simulazione trasferimento per ID: nessuna scrittura sui peer')
            return
        snapshot = digest(candidate)
        destination_snapshot = digest(destination)
        staging = join(self.cfg['destination'], '.backup-cloud', 'staging', history.rsplit('/', 1)[-1], 'data')
        staged, receipts = {}, {}
        registered = False
        reusable = self.prepared_candidates() if self.prepared_candidates else {}
        try:
            source_files = files(candidate)
            for index, (path, entry) in enumerate(source_files.items(), 1):
                key = entry['mapping_key']
                signature = digest(entry)
                previous = self.drive_receipts.get(key)
                expected_md5 = entry['hashes'].get('md5')
                if entry.get('representation') == 'dangling_shortcut_descriptor':
                    receipt = self.shortcut_receipt(entry)
                elif expected_md5 and entry['size'] is not None:
                    receipt = {'source_signature': signature, 'size': entry['size'], 'md5': expected_md5}
                elif previous and entry['mtime'] is not None and previous.get('source_signature') == signature:
                    receipt = previous
                else:
                    receipt = None
                if receipt and self.receipt_matches(destination.get(path), receipt, join(target, path)):
                    receipts[key] = receipt
                    continue
                self.progress.emit(f'Preparazione file {index}/{len(source_files)}: {path!r}')
                if not registered and self.stage_started:
                    self.stage_started(history.rsplit('/', 1)[-1], snapshot)
                    registered = True
                self.failure_context = {'phase': 'preparing', 'backup_path': path, 'source_id': entry['id']}
                stage_file = join(staging, path)
                try:
                    reused = False
                    for cached in reusable.get(signature, []):
                        if (entry['mtime'] is None and not expected_md5):
                            continue
                        if not self.receipt_matches(cached['item'], cached['receipt'], cached['path'], deep=True):
                            continue
                        self.call(['copyto', cached['path'], stage_file, '--ignore-times'], TRANSFER)
                        receipt = cached['receipt']
                        self.reused_files.append({'backup_path': path, 'source_id': entry['id'],
                                                  'from_run_id': cached['run_id']})
                        self.progress.emit(f"Riutilizzo contenuto verificato da {cached['run_id']}: {path!r}")
                        reused = True
                        break
                    if not reused:
                        receipt = self.acquire_drive_file(path, entry, stage_file)
                    if self.hash_file(stage_file) != receipt['md5']:
                        raise BackupError('Contenuto acquisito per ID non verificato: current preservata', VERIFY)
                    if self.record_prepared:
                        self.record_prepared(path, entry, receipt)
                except (BackupError, OSError) as exc:
                    if isinstance(exc, BackupError) and exc.code != TRANSFER:
                        raise
                    failure = {**self.failure_context, 'error': str(exc) if isinstance(exc, BackupError)
                               else 'Errore I/O locale durante acquisizione Drive'}
                    self.transfer_failures.append(failure)
                    self.progress.emit(f"File non acquisito: {path!r}; continuo con gli altri file")
                    continue
                receipts[key] = receipt
                staged[path] = entry
            if self.transfer_failures:
                self.failure_context = {'phase': 'preparing', 'failed_files': len(self.transfer_failures)}
                raise BackupError(f'{len(self.transfer_failures)} file Drive non acquisiti; current preservata', TRANSFER)
            if staged:
                self.failure_context = {'phase': 'staging_verification'}
                actual_stage = self.inventory(staging, filtered=False)
                if set(files(actual_stage)) != set(staged):
                    raise BackupError('File inattesi o mancanti nello staging per ID', VERIFY)
                for path, entry in staged.items():
                    self.failure_context = {'phase': 'staging_verification', 'backup_path': path, 'source_id': entry['id']}
                    if not self.receipt_matches(actual_stage.get(path), receipts[entry['mapping_key']], join(staging, path)):
                        raise BackupError('Contenuto acquisito per ID non verificato: current preservata', VERIFY)
            # All downloads/exports finish before overwriting or removing a current file.
            self.failure_context = {'phase': 'precommit_validation'}
            if digest(self.inventory(self.cfg['source'])) != snapshot or digest(self.inventory(target, missing=True)) != destination_snapshot:
                raise BackupError('Peer cambiato durante la preparazione per ID: current preservata', VERIFY)
            if self.precommit_check:
                self.precommit_check()
            self.progress.emit('Acquisizione per ID verificata; aggiornamento della copia corrente')
            self.failure_context = {'phase': 'commit'}
            for path in plan['removed']:
                self.failure_context = {'phase': 'commit', 'backup_path': path, 'operation': 'archive_removed_file'}
                self.call(['moveto', join(target, path), join(history, path)], TRANSFER)
            obsolete_dirs = [p for p, item in destination.items() if item['dir'] and (p not in candidate or not candidate[p]['dir'])]
            for path in sorted(obsolete_dirs, key=lambda p: (-p.count('/'), p)):
                self.failure_context = {'phase': 'commit', 'backup_path': path, 'operation': 'remove_empty_directory'}
                self.call(['rmdir', join(target, path)], TRANSFER)
            if staged:
                self.failure_context = {'phase': 'commit', 'operation': 'move_prepared_files'}
                self.call(['move', staging, target, '--backup-dir', history, '--ignore-times', '--create-empty-src-dirs'], TRANSFER)
            parents = {str(parent) for path in candidate for parent in PurePosixPath(path).parents}
            for path, entry in candidate.items():
                if entry['dir'] and path not in parents and (path not in destination or not destination[path]['dir']):
                    self.call(['mkdir', join(target, path)], TRANSFER)
            self.drive_receipts = receipts
            if staged:
                self.call(['purge', staging.rsplit('/', 1)[0]], TRANSFER, allow_missing=True)
            self.failure_context = None
        except OSError as exc:
            raise BackupError('Errore durante la preparazione di un export Drive; nessun rollback dichiarato', TRANSFER) from exc

    def verify_mapped_drive(self, target, before, dst_features, deep=False):
        if digest(self.inventory(self.cfg['source'])) != digest(before):
            raise BackupError('Sorgente Drive cambiata: baseline non aggiornata', VERIFY)
        destination = self.inventory(target)
        if set(files(before)) != set(files(destination)):
            raise BackupError('Verifica per ID fallita: file mancanti o inattesi', VERIFY)
        if dst_features['Features'].get('CanHaveEmptyDirectories') and set(before) != set(destination):
            raise BackupError('Verifica per ID fallita: directory mancanti o inattese', VERIFY)
        downloaded = 0
        for path, entry in files(before).items():
            receipt = self.drive_receipts.get(entry['mapping_key'])
            if (not receipt or receipt.get('source_signature') != digest(entry)
                    or not self.receipt_matches(destination.get(path), receipt, join(target, path), deep)):
                raise BackupError('Verifica per ID fallita: contenuto diverso dal file acquisito', VERIFY)
            downloaded += bool(deep or not destination[path]['hashes'].get('md5'))
        if digest(self.inventory(self.cfg['source'])) != digest(before):
            raise BackupError('Sorgente Drive cambiata durante la verifica per ID', VERIFY)
        return {'hash_checked': len(files(before)), 'size_only': 0, 'download_checked': downloaded,
                'empty_directories_supported': bool(dst_features['Features'].get('CanHaveEmptyDirectories')),
                'method': 'provider_id_and_captured_export',
                'unavailable_target_contents': sum(e.get('representation') == 'dangling_shortcut_descriptor' for e in before.values())}

    def sync(self, source, target, history, delete_limit, dry_run=False, force=False):
        if self.drive_enabled and source == self.cfg["source"]:
            return self.sync_mapped_drive(target, history, delete_limit, dry_run)
        args = ["sync", source, target, "--create-empty-src-dirs", "--delete-after", "--check-first",
                "--max-delete", str(delete_limit), *self.filters]
        if force:
            args += ["--ignore-times"]
        if history:
            args += ["--backup-dir", history]
        if dry_run:
            args += ["--dry-run"]
        self.call(args, TRANSFER)

    def verify(self, source, target, before, src_features, dst_features, deep=False):
        if self.drive_enabled and source == self.cfg["source"]:
            return self.verify_mapped_drive(target, before, dst_features, deep)
        after = self.inventory(source)
        if digest(after) != digest(before):
            raise BackupError("Sorgente cambiata durante la copia: baseline non aggiornata; destinazione potenzialmente parziale", VERIFY)
        destination = self.inventory(target, missing=False)
        if set(files(before)) != set(files(destination)):
            raise BackupError("Verifica fallita: insieme dei file differente", VERIFY)
        if dst_features["Features"].get("CanHaveEmptyDirectories"):
            if set(before) != set(destination):
                raise BackupError("Verifica fallita: directory mancanti o extra", VERIFY)
        fallback = deep
        hashed, sized, downloaded = 0, 0, 0
        for path, item in files(before).items():
            other = destination[path]
            if item["size"] is not None and other["size"] != item["size"]:
                raise BackupError("Verifica fallita: dimensione diversa", VERIFY)
            common = set(item["hashes"]) & set(other["hashes"])
            if any(item["hashes"][key] != other["hashes"][key] for key in common):
                raise BackupError("Verifica fallita: hash differente", VERIFY)
            if common:
                hashed += 1
            elif item["size"] is not None:
                sized += 1
            if not common or item["size"] is None:
                fallback = True
        if fallback:
            # Includes exported Google documents with unknown size/no provider hash.
            self.call(["check", source, target, "--download", *self.filters], VERIFY)
            downloaded = len(files(before))
        # A second source inventory detects changes while reading for verification.
        if digest(self.inventory(source)) != digest(before):
            raise BackupError("Sorgente cambiata durante la verifica", VERIFY)
        return {"hash_checked": hashed, "size_only": sized if not fallback else 0,
                "download_checked": downloaded, "empty_directories_supported": bool(dst_features["Features"].get("CanHaveEmptyDirectories"))}


def state_root():
    base = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))).expanduser()
    if not base.is_absolute():
        raise BackupError("XDG_STATE_HOME deve essere assoluto")
    return no_symlink(base / "backup-cloud")


@contextmanager
def locked(path):
    path = no_symlink(path)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BackupError("Un altro job detiene il lock; nessuna operazione eseguita", LOCKED) from exc
        yield fd
    finally:
        os.close(fd)


class Job:
    def __init__(self, cfg, progress=None):
        self.cfg = cfg
        self.progress = progress or Progress(quiet=True)
        self.root = state_root()
        self.home = no_symlink(self.root / cfg["job_id"])
        for path in (cfg["source"], cfg["destination"]):
            if not remote(path) and overlap(path, str(self.root)):
                raise BackupError("Stato locale e dati di backup devono essere separati")
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.rclone = Rclone(cfg, self.progress)
        # ID exclusions change the approved scope, not name ownership. Keep the old
        # baseline/reservations so removals are planned and archived explicitly.
        identity_keys = ("source", "destination", "mode", "destination_policy", "export_formats", "exclude", "source_job_id", "drive_name_policy")
        self.identity = {key: cfg[key] for key in identity_keys if key in cfg}
        self.identity_hash = digest(self.identity)
        # Full fingerprint also invalidates pending approval when policies change.
        self.fingerprint = digest(cfg)
        self.prior_drive_state = self.load('drive-state.json')
        if self.prior_drive_state is not None:
            known_keys(self.prior_drive_state, {'schema_version', 'identity_hash', 'run_id', 'name_map', 'receipts'}, 'drive-state.json')
            if (self.prior_drive_state.get('schema_version') != 1
                    or not isinstance(self.prior_drive_state.get('name_map'), dict)
                    or not isinstance(self.prior_drive_state.get('receipts'), dict)):
                raise BackupError('Manifest Drive persistente non valido')
            for receipt in self.prior_drive_state['receipts'].values():
                if (not isinstance(receipt, dict) or type(receipt.get('size')) is not int or receipt['size'] < 0
                        or not isinstance(receipt.get('md5'), str) or not re.fullmatch(r'[a-f0-9]{32}', receipt['md5'])
                        or not isinstance(receipt.get('source_signature'), str)
                        or not re.fullmatch(r'[a-f0-9]{64}', receipt['source_signature'])):
                    raise BackupError('Ricevuta del contenuto acquisito non valida')
        if self.prior_drive_state and self.prior_drive_state.get('identity_hash') == self.identity_hash:
            self.rclone.drive_seed = self.prior_drive_state['name_map']
            self.rclone.drive_receipts = self.prior_drive_state['receipts']
        else:
            self.prior_drive_state = None
        self.prior_drive_reservations = self.load('drive-name-reservations.json')
        if self.prior_drive_reservations is not None:
            known_keys(self.prior_drive_reservations, {'schema_version', 'identity_hash', 'run_id', 'name_map'}, 'drive-name-reservations.json')
            if not isinstance(self.prior_drive_reservations.get('name_map'), dict):
                raise BackupError('Prenotazioni persistenti dei nomi non valide')
        if self.prior_drive_reservations and self.prior_drive_reservations.get('identity_hash') == self.identity_hash:
            self.rclone.drive_seed = self.prior_drive_reservations['name_map']
        else:
            self.prior_drive_reservations = None
        self.rclone.precommit_check = self.preflight
        self.rclone.stage_started = self.register_staging
        self.rclone.prepared_candidates = self.prepared_candidates
        self.rclone.record_prepared = self.record_prepared
        self.run_id = None
        self.report = None

    def file(self, name):
        return no_symlink(self.home / name)

    def load(self, name, default=None):
        path = self.file(name)
        return read_json(path) if path.exists() else default

    def save(self, name, value):
        atomic_json(self.file(name), value)

    def event(self, event, severity="INFO", **details):
        record = {"timestamp": stamp(), "job_id": self.cfg["job_id"], "run_id": self.run_id,
                  "event": event, "severity": severity, **details}
        path = self.file("logs/events.jsonl")
        path.parent.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a") as out:
            out.write(json.dumps(record, ensure_ascii=True, sort_keys=True) + "\n")
            out.flush()
            os.fsync(out.fileno())

    def notify(self, event, code):
        settings = self.cfg["notifications"]
        if code == OK and not settings.get("success", False):
            return code
        payload = {"event": event, "job_id": self.cfg["job_id"], "run_id": self.run_id, "exit_code": code}
        failed = False
        for channel in ("email", "webhook"):
            opts = settings.get(channel, {})
            if not opts.get("enabled", False):
                continue
            try:
                if channel == "webhook":
                    url = os.environ[opts["url_env"]]
                    if not url.startswith("https://"):
                        raise ValueError("HTTPS richiesto")
                    request = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
                    # Refuse redirects so credentials in URLs cannot be forwarded.
                    class NoRedirect(urllib.request.HTTPRedirectHandler):
                        def redirect_request(self, req, fp, code, msg, headers, newurl):
                            return None
                    with urllib.request.build_opener(NoRedirect()).open(request, timeout=15) as response:
                        if not 200 <= response.status < 300:
                            raise ValueError("HTTP non riuscito")
                else:
                    message = EmailMessage()
                    message["From"], message["To"] = opts["from"], opts["to"]
                    message["Subject"] = f"backup-cloud {self.cfg['job_id']}: {event}"
                    message.set_content(json.dumps(payload, indent=2))
                    with smtplib.SMTP(opts["host"], opts.get("port", 587), timeout=15) as smtp:
                        smtp.starttls(context=ssl.create_default_context())
                        if opts.get("username_env"):
                            smtp.login(os.environ[opts["username_env"]], os.environ[opts["password_env"]])
                        smtp.send_message(message)
            except Exception:
                # Deliberately do not log exception bodies, URLs, credentials or SMTP replies.
                self.event("notification_failed", "ERROR", channel=channel)
                failed = True
        if failed:
            self.save("notification.json", {"at": stamp(), "run_id": self.run_id, "failed": True, "operation_exit_code": code})
            return NOTIFY if code in (OK, WARNING) else code
        if any(settings.get(channel, {}).get("enabled") for channel in ("email", "webhook")):
            self.save("notification.json", {"at": stamp(), "run_id": self.run_id, "failed": False, "operation_exit_code": code})
        return code

    def validate_registration(self):
        registry = self.root / "jobs"
        registry.mkdir(mode=0o700, exist_ok=True)
        for path in registry.glob("*.json"):
            record = read_json(no_symlink(path))
            recorded_destination = record.get("effective_destination", record["destination"])
            if record["job_id"] != self.cfg["job_id"] and overlap(recorded_destination, self.effective_destination):
                raise BackupError("Destinazione già gestita da un altro job")
            if record["job_id"] != self.cfg["job_id"] and overlap(recorded_destination, self.effective_source):
                if self.cfg.get("source_job_id") != record["job_id"] or self.effective_source != recorded_destination:
                    raise BackupError("La sorgente gestita richiede source_job_id e la root esatta del job produttore")
        atomic_json(registry / (self.cfg["job_id"] + ".json"), {"job_id": self.cfg["job_id"], **self.identity,
                    "identity_hash": self.identity_hash, "effective_destination": self.effective_destination})

    def preflight(self):
        cfg = self.cfg
        self.progress.emit("Controlli preliminari su sorgente e destinazione")
        sf, df = self.rclone.features(cfg["source"]), self.rclone.features(cfg["destination"])
        self.rclone.initialize_drive(sf)
        if cfg.get('exclude_drive_ids') and not self.rclone.drive_enabled:
            raise BackupError('exclude_drive_ids richiede un backend Drive con mappatura ID')
        if self.rclone.drive_enabled and self.baseline() is not None and self.prior_drive_state is None:
            raise BackupError('Manifest dei nomi mancante per una baseline Drive esistente: ripristinare drive-state.json')
        last_state = self.load('status.json', {})
        reservations = self.load('drive-name-reservations.json', {})
        if (self.rclone.drive_enabled and last_state.get('identity_hash') == self.identity_hash
                and last_state.get('status') in ('partial', 'transferring')
                and reservations.get('identity_hash') != self.identity_hash):
            raise BackupError('Prenotazioni dei nomi mancanti dopo un tentativo incompleto: ripristinare drive-name-reservations.json')
        self.effective_source = self.rclone.local_path(cfg["source"]) or cfg["source"]
        self.effective_destination = self.rclone.local_path(cfg["destination"]) or cfg["destination"]
        if overlap(self.effective_source, self.effective_destination):
            raise BackupError("Sorgente e destinazione effettive sovrapposte (alias locale)")
        for path in (self.effective_source, self.effective_destination):
            if not remote(path) and overlap(path, str(self.root)):
                raise BackupError("Alias locale sovrapposto allo stato operativo")
        self.validate_registration()
        for side in ("source", "destination"):
            path = self.rclone.local_path(cfg[side]) or cfg[side]
            if remote(path):
                continue
            no_symlink(path)
            mount = cfg.get(side + "_mount")
            if mount and not os.path.ismount(mount):
                raise BackupError(f"Volume {side} non montato: job non eseguito", UNAVAILABLE)
            device = cfg.get(side + "_device")
            if device:
                try:
                    dev = os.stat(device)
                    if not stat.S_ISBLK(dev.st_mode) or os.stat(mount).st_dev != dev.st_rdev:
                        raise BackupError(f"Identità volume {side} differente", UNAVAILABLE)
                except OSError as exc:
                    raise BackupError(f"Device {side} non disponibile", UNAVAILABLE) from exc
            if side == "source":
                with self.progress.waiting(f"Controllo sorgente locale {path!r}"):
                    assert_local_tree(path)
            else:
                with self.progress.waiting(f"Controllo destinazione locale {path!r}"):
                    assert_local_tree(path, missing=True)
                parent = Path(path)
                while not parent.exists():
                    parent = parent.parent
                if not os.access(parent, os.W_OK | os.X_OK):
                    raise BackupError("Destinazione non scrivibile", UNAVAILABLE)
                if shutil.disk_usage(parent).free < cfg["min_free_bytes"]:
                    raise BackupError("Spazio libero inferiore alla riserva configurata", UNAVAILABLE)
        source_job = cfg.get("source_job_id")
        if source_job:
            producer = self.root / source_job
            status = read_json(no_symlink(producer / "status.json"))
            registered = read_json(no_symlink(self.root / "jobs" / (source_job + ".json")))
            baseline = read_json(no_symlink(producer / "baseline.json"))
            if (registered.get("destination") != cfg["source"] or status.get("data_valid") is not True
                    or status.get("status") != "verified"
                    or baseline.get("identity_hash") != registered.get("identity_hash")
                    or status.get("identity_hash") != registered.get("identity_hash")):
                raise BackupError("Sorgente gestita non completata e verificata: replica bloccata", SOURCE)
        if cfg["mode"] == "versioned" and not (df["Features"].get("Move") or df["Features"].get("Copy")):
            raise BackupError("Destinazione incompatibile con --backup-dir")
        if remote(cfg["destination"]) and not df["Features"].get("IsLocal"):
            quota = self.rclone.json(["about", cfg["destination"], "--json"], CONFIG) if df["Features"].get("About") else {}
            if not isinstance(quota, dict):
                raise BackupError("Risposta quota non valida")
            free = quota.get("free")
            if free is not None:
                number(free, "quota.free")
                if free < cfg["min_free_bytes"]:
                    raise BackupError("Quota cloud sotto la riserva configurata", UNAVAILABLE)
            else:
                self.event("quota_unknown", "WARN", policy="proceed_with_reserve_unverifiable")
        return sf, df

    def validate_managed_source(self, inventory):
        source_job = self.cfg.get("source_job_id")
        if not source_job:
            return
        producer = self.root / source_job
        record = read_json(producer / "baseline.json")
        registration = read_json(self.root / "jobs" / (source_job + ".json"))
        expected = files(record["inventory"])
        actual = files({p[len("current/"):]: e for p, e in inventory.items() if p.startswith("current/")}) if registration["mode"] == "versioned" else files(inventory)
        if set(expected) != set(actual):
            raise BackupError("Copia corrente del produttore diversa dalla baseline verificata", SOURCE)
        capture_state = self.load_producer_drive_state(producer, record) if any(e.get('mapping_key') for e in expected.values()) else None
        for path, entry in expected.items():
            other = actual[path]
            common = set(entry["hashes"]) & set(other["hashes"])
            if ((entry["size"] is not None and entry["size"] != other["size"])
                    or any(entry["hashes"][key] != other["hashes"][key] for key in common)):
                raise BackupError("Contenuto corrente del produttore alterato dopo la verifica", SOURCE)
            if entry.get('mapping_key'):
                receipt = capture_state.get('receipts', {}).get(entry['mapping_key']) if capture_state else None
                if (not receipt or other['size'] != receipt['size']
                        or other['hashes'].get('md5') != receipt['md5']):
                    raise BackupError('Export corrente del produttore diverso dal manifest acquisito', SOURCE)

    def load_producer_drive_state(self, producer, baseline):
        path = no_symlink(producer / 'drive-state.json')
        if not path.exists():
            return None
        value = read_json(path)
        if value.get('identity_hash') != baseline.get('identity_hash') or value.get('run_id') != baseline.get('run_id'):
            raise BackupError('Manifest Drive del produttore non coerente con la baseline', SOURCE)
        return value

    def target(self):
        return join(self.cfg["destination"], "current") if self.cfg["mode"] == "versioned" else self.cfg["destination"]

    def baseline(self):
        baseline = self.load("baseline.json")
        if baseline and baseline.get("identity_hash") == self.identity_hash:
            return baseline["inventory"]
        return None

    def metrics(self):
        return self.load("metrics.json", [])

    def pending_path(self, run_id):
        if not RUN_ID.fullmatch(run_id):
            raise BackupError("RUN_ID non valido")
        return "runs/" + run_id + ".json"

    def register_staging(self, run_id, candidate_hash):
        if run_id != self.run_id or self.report.get('candidate_hash') != candidate_hash:
            raise BackupError('Registrazione staging non coerente con il piano', STAGING)
        self.report.update(staging_protocol=1, rclone_lock_inherited=bool(self.rclone.lock_fds))
        self.save(self.pending_path(run_id), {**self.report, 'status': 'transferring'})
        owner = {'schema_version': 1, 'job_id': self.cfg['job_id'], 'identity_hash': self.identity_hash,
                 'run_id': run_id, 'candidate_hash': candidate_hash}
        self.rclone.call(['rcat', join(self.cfg['destination'], '.backup-cloud', 'staging', run_id, '.owner.json')],
                         TRANSFER, input_data=json.dumps(owner, sort_keys=True).encode())

    def record_prepared(self, path, entry, receipt):
        # Separate small durable receipts avoid rewriting the full inventory per file.
        key = digest(entry)
        self.save(f'prepared/{self.run_id}/{key}.json',
                  {'backup_path': path, 'receipt': receipt})

    def prepared_candidates(self):
        result = {}
        # Reuse only staging whose ownership and contents pass the cleanup validator.
        recognized = self.cleanup_staging(preview=True, exclude_run_id=self.run_id)
        for item in recognized['eligible']:
            run_id = item['run_id']
            record = self.load(self.pending_path(run_id))
            base = join(self.cfg['destination'], '.backup-cloud', 'staging', run_id, 'data')
            inventory = self.rclone.inventory(base, filtered=False, missing=True)
            for path, entry in files(record['candidate']).items():
                signature = digest(entry)
                saved = self.load(f'prepared/{run_id}/{signature}.json', {})
                receipt = saved.get('receipt') if saved.get('backup_path') == path else None
                # Older runs have no export receipts. Known source hashes still allow safe reuse.
                if receipt is None and entry.get('hashes', {}).get('md5') and entry.get('size') is not None:
                    receipt = {'source_signature': signature, 'size': entry['size'], 'md5': entry['hashes']['md5']}
                if (not isinstance(receipt, dict) or receipt.get('source_signature') != signature
                        or type(receipt.get('size')) is not int or receipt['size'] < 0
                        or not isinstance(receipt.get('md5'), str)
                        or not re.fullmatch(r'[a-f0-9]{32}', receipt['md5'])):
                    continue
                if path in inventory and self.rclone.receipt_matches(inventory[path], receipt, join(base, relative(path))):
                    result.setdefault(signature, []).append({'run_id': run_id, 'path': join(base, path),
                                                              'item': inventory[path], 'receipt': receipt})
        return result

    def staging_preflight(self):
        if self.cfg['mode'] != 'versioned':
            raise BackupError('La modalità raw non possiede staging da eliminare')
        self.rclone.features(self.cfg['destination'])
        local = self.rclone.local_path(self.cfg['destination'])
        if local:
            no_symlink(local)
            mount = self.cfg.get('destination_mount')
            if mount and not os.path.ismount(mount):
                raise BackupError('Volume di destinazione non montato', UNAVAILABLE)
            device = self.cfg.get('destination_device')
            if device:
                expected = os.stat(device)
                if not stat.S_ISBLK(expected.st_mode) or os.stat(mount).st_dev != expected.st_rdev:
                    raise BackupError('Identità del volume di destinazione differente', UNAVAILABLE)
        # No source authentication or minimum-free-space check: cleanup can free a full volume.

    def staging_inventory(self, path):
        local = self.rclone.local_path(path)
        if local:
            assert_local_tree(local, missing=True)
        rows = self.rclone.json(['lsjson', path, '--recursive'], STAGING, allow_missing=True)
        return {} if rows is None else normalize_inventory(rows)

    def cleanup_staging(self, preview=False, exclude_run_id=None):
        self.staging_preflight()
        base = join(self.cfg['destination'], '.backup-cloud', 'staging')
        local = self.rclone.local_path(base)
        if local:
            no_symlink(local)
            if not Path(local).exists():
                return {'eligible': [], 'skipped': [], 'deleted': []}
        rows = self.rclone.json(['lsjson', base], STAGING, allow_missing=True)
        if rows is None:
            return {'eligible': [], 'skipped': [], 'deleted': []}
        if not isinstance(rows, list):
            raise BackupError('Elenco staging non valido', STAGING)
        result = {'eligible': [], 'skipped': [], 'deleted': []}
        validated = {}
        for row in rows:
            if not isinstance(row, dict):
                raise BackupError('Elemento staging non valido', STAGING)
            name = relative(row.get('Path'))
            if '/' in name:
                raise BackupError('Elenco staging non limitato ai figli diretti', STAGING)
            def skip(reason):
                result['skipped'].append({'name': name, 'reason': reason})
            if name == exclude_run_id:
                skip('current_run')
                continue
            if not RUN_ID.fullmatch(name) or row.get('IsDir') is not True:
                skip('unrecognized_directory')
                continue
            record = self.load(self.pending_path(name))
            if (not isinstance(record, dict) or record.get('run_id') != name
                    or record.get('job_id') != self.cfg['job_id'] or record.get('identity_hash') != self.identity_hash
                    or not isinstance(record.get('candidate'), dict)
                    or record.get('candidate_hash') != digest(record['candidate'])):
                skip('missing_or_foreign_report')
                continue
            if any(not isinstance(entry, dict) or type(entry.get('dir')) is not bool for entry in record['candidate'].values()):
                skip('invalid_candidate_report')
                continue
            if record.get('status') not in ('partial', 'completed', 'transferring', 'retention_failed', 'staging_cleanup_failed'):
                skip('unrecognized_run_state')
                continue
            if record['status'] == 'transferring' and not (record.get('staging_protocol') == 1 and record.get('rclone_lock_inherited') is True):
                skip('legacy_run_may_have_a_live_child')
                continue
            path = join(base, name)
            inventory = self.staging_inventory(path)
            owner_present = '.owner.json' in inventory
            if owner_present:
                try:
                    owner = self.rclone.json(['cat', join(path, '.owner.json')], STAGING)
                except BackupError:
                    skip('owner_manifest_unreadable')
                    continue
                expected = {'schema_version': 1, 'job_id': self.cfg['job_id'], 'identity_hash': self.identity_hash,
                            'run_id': name, 'candidate_hash': record['candidate_hash']}
                if owner != expected:
                    skip('owner_manifest_mismatch')
                    continue
                valid = all(p == '.owner.json' and not entry['dir'] or p == 'data' and entry['dir'] or p.startswith('data/') for p, entry in inventory.items())
            else:
                # Pre-marker releases: adopt only exact paths of the recorded candidate.
                allowed_files = {'data/' + relative(p) for p, entry in record['candidate'].items() if entry.get('dir') is False}
                allowed_dirs = {'data'} | {str(parent) for p in allowed_files for parent in PurePosixPath(p).parents if str(parent) != '.'}
                valid = all(p in (allowed_dirs if entry['dir'] else allowed_files) for p, entry in inventory.items())
            if not valid:
                skip('unexpected_contents')
                continue
            item = {'run_id': name, 'files': len(files(inventory)),
                    'bytes': sum(e['size'] or 0 for e in files(inventory).values()), 'legacy': not owner_present}
            result['eligible'].append(item)
            validated[name] = (digest(inventory), record)
        # Validate the whole plan before deleting any run. The operation lock also
        # remains inherited by rclone children if the Python parent is killed.
        if not preview:
            for item in result['eligible']:
                name = item['run_id']
                path = join(base, name)
                snapshot, record = validated[name]
                if digest(self.staging_inventory(path)) != snapshot:
                    raise BackupError('Staging modificato dopo la verifica; pulizia interrotta', STAGING)
                self.rclone.call(['purge', path], STAGING, allow_missing=True)
                record['staging_cleanup'] = {'deleted_at': stamp(), 'by_run_id': self.run_id}
                self.save(self.pending_path(name), record)
                self.event('staging_deleted', **item)
                result['deleted'].append(item)
        self.progress.emit(f"Staging: {len(result['eligible'])} eliminabili, {len(result['deleted'])} eliminati, {len(result['skipped'])} esclusi")
        return result

    def finish_report(self, status, code, **extra):
        self.report.update(status=status, exit_code=code, finished_at=stamp(), **extra)
        self.save(self.pending_path(self.run_id), self.report)
        self.save("last_report.json", {"run_id": self.run_id, "status": status, "exit_code": code, "at": stamp()})
        self.event(status, "ERROR" if code >= BLOCK else "WARN" if code == WARNING else "INFO", exit_code=code)
        result = self.notify(status, code)
        if result != code:
            self.report.update(operation_exit_code=code, exit_code=result, notification_failed=True)
            self.save(self.pending_path(self.run_id), self.report)
            self.save("last_report.json", {"run_id": self.run_id, "status": status, "exit_code": result, "at": stamp()})
        self.progress.emit(f"Esito: {status}; codice {result}; run {self.run_id}")
        if self.report.get('error'):
            context = self.report.get('failure_context') or {}
            label = f"File {context['backup_path']!r}: " if context.get('backup_path') else ''
            print(f"backup-cloud: {label}{self.report['error']}", file=sys.stderr, flush=True)
        return result

    def retention(self, preview=False):
        self.progress.emit("Anteprima retention" if preview else "Controllo retention degli archivi verificati")
        if self.cfg["mode"] != "versioned":
            raise BackupError("raw non applica retention")
        cutoff = utcnow() - timedelta(days=self.cfg["retention_days"])
        result = []
        folder = self.file("archives")
        if not folder.exists():
            return result
        for path in sorted(folder.glob("*.json")):
            record = read_json(no_symlink(path))
            run_id = path.stem
            if not RUN_ID.fullmatch(run_id) or record.get("run_id") != run_id or record.get("identity_hash") != self.identity_hash:
                raise BackupError("Manifest storico non valido o appartenente a un'altra configurazione", RETENTION)
            try:
                archived = datetime.fromisoformat(record["archived_at"])
                if archived.tzinfo is None:
                    raise ValueError()
            except (KeyError, ValueError, TypeError) as exc:
                raise BackupError("Timestamp archivio non valido", RETENTION) from exc
            if archived >= cutoff or record.get("deleted"):
                continue
            archive = join(self.cfg["destination"], "history", run_id)
            portable = self.rclone.json(["cat", join(self.cfg["destination"], ".backup-cloud", "manifests", run_id + ".json")], RETENTION)
            if (not isinstance(portable, dict) or portable.get("run_id") != run_id
                    or portable.get("identity_hash") != self.identity_hash
                    or portable.get("inventory_hash") != record.get("inventory_hash")):
                raise BackupError("Manifest di destinazione mancante o non coerente", RETENTION)
            inventory = self.rclone.inventory(archive, filtered=False, missing=False)
            if digest(inventory) != record.get("inventory_hash"):
                raise BackupError("Storico modificato rispetto al manifest: nessuna cancellazione", RETENTION)
            result.append({"run_id": run_id, "files": len(files(inventory)),
                           "bytes": sum(e["size"] or 0 for e in files(inventory).values())})
        # Validate every candidate before deleting the first one.
        if not preview:
            for item in result:
                archive = join(self.cfg["destination"], "history", item["run_id"])
                record = read_json(folder / (item["run_id"] + ".json"))
                if digest(self.rclone.inventory(archive, filtered=False)) != record["inventory_hash"]:
                    raise BackupError("Storico cambiato prima della cancellazione", RETENTION)
                self.rclone.call(["purge", archive], RETENTION)
                record.update(deleted=True, deleted_at=stamp())
                atomic_json(folder / (item["run_id"] + ".json"), record)
                self.event("retention_deleted", **item)
        return result

    def run(self, preview=False, approved=None):
        sf, df = self.preflight()
        candidate = self.rclone.inventory(self.cfg["source"])
        self.validate_managed_source(candidate)
        destination = self.rclone.inventory(self.target(), missing=True)
        before = self.baseline()
        delta, plan, rules = evaluate(before, candidate, destination, self.cfg, self.metrics(), self.rclone.desired_inventory(candidate))
        baseline_record = self.load('baseline.json', {})
        exclusions = sorted(self.cfg.get('exclude_drive_ids', []), key=lambda item: item['id'])
        excluded_ids = [item['id'] for item in exclusions]
        if excluded_ids:
            rules.append(rule('drive_exclusions', 'WARN',
                              f'{len(excluded_ids)} ID esclusi esplicitamente dal backup; motivazioni nel report'))
        if excluded_ids != sorted(baseline_record.get('exclude_drive_ids', [])):
            rules.append(rule('drive_exclusions_changed', 'BLOCK',
                              'Modifica delle esclusioni per ID: verificare file esclusi e rimozioni dal backup'))
        self.progress.emit(f"Piano: {len(plan['added'])} file da aggiungere, {len(plan['modified'])} da aggiornare, {len(plan['removed'])} da rimuovere dalla copia corrente")
        if not df["Features"].get("CanHaveEmptyDirectories"):
            parents = {str(parent) for path in candidate for parent in PurePosixPath(path).parents}
            empty_dirs = [p for p, e in candidate.items() if e["dir"] and p not in parents]
            if empty_dirs:
                rules.append(rule("empty_directories_unsupported", "BLOCK", "Il backend non può conservare tutte le directory vuote", False))
        force = any(
            candidate[p]["size"] == destination[p]["size"]
            and same_mtime(candidate[p]["mtime"], destination[p]["mtime"])
            and (changed(destination[p], candidate[p]) or p in delta["modified"])
            for p in files(candidate).keys() & files(destination).keys()
        )
        for finding in rules:
            if finding['severity'] in ('WARN', 'BLOCK'):
                self.progress.emit(f"{finding['severity']} {finding['code']}: {finding['detail']}")
        self.run_id = utcnow().strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:12]
        self.report = {"run_id": self.run_id, "job_id": self.cfg["job_id"], "started_at": stamp(),
                       "config_hash": self.fingerprint, "identity_hash": self.identity_hash,
                       "candidate": candidate, "candidate_hash": digest(candidate),
                       "destination_hash": digest(destination), "baseline_hash": digest(before),
                       "diff": delta, "plan": plan, "rules": rules, "preview": preview,
                       "mode": self.cfg["mode"],
                       "name_map_hash": digest(self.rclone.drive_map) if self.rclone.drive_enabled else None,
                       "name_map": self.rclone.drive_map if self.rclone.drive_enabled else None}
        self.report.update(exclude_drive_ids=exclusions, excluded_files=self.rclone.excluded_files,
                           exclusion_reason=self.cfg.get('exclusion_reason'),
                           failed_files=self.rclone.transfer_failures, reused_files=self.rclone.reused_files)
        blocked = {r["code"] for r in rules if r["severity"] == "BLOCK"}
        pending = None
        if approved:
            if preview:
                raise BackupError("dry-run non consuma approvazioni")
            pending = self.load(self.pending_path(approved))
            approval = pending.get("approval") if pending else None
            binding_keys = ("config_hash", "candidate_hash", "destination_hash", "baseline_hash", "name_map_hash")
            valid = (approval and not approval.get("consumed") and not approval.get("rejected")
                     and pending.get("status") in ("blocked", "preview")
                     and all(pending.get(k) == self.report[k] for k in binding_keys)
                     and approval.get("rules") == sorted(blocked))
            try:
                valid = valid and datetime.fromisoformat(approval["expires_at"]) > utcnow()
            except (KeyError, TypeError, ValueError):
                valid = False
            if not valid:
                if approval:
                    approval.update(rejected=True, invalidated_at=stamp())
                    self.save(self.pending_path(approved), pending)
                self.finish_report("approval_invalid", BLOCK)
                raise BackupError("Approvazione assente, scaduta, usata o inventario/configurazione cambiati", BLOCK)
            self.report["approved_run_id"] = approved
        if preview:
            # rclone preview is still forbidden on unreadable/empty sources.
            if any(r["severity"] == "BLOCK" and not r["bypassable"] for r in rules):
                return self.finish_report("blocked", BLOCK)
            preview_history = join(self.cfg["destination"], "history", self.run_id) if self.cfg["mode"] == "versioned" else None
            self.rclone.sync(self.cfg["source"], self.target(), preview_history, len(plan["removed"]), dry_run=True, force=force)
            self.report["retention_preview"] = self.retention(preview=True) if before is not None and self.cfg["mode"] == "versioned" else []
            return self.finish_report("preview", BLOCK if blocked else WARNING if any(r["severity"] == "WARN" for r in rules) else OK)
        if blocked and (not pending or any(r["severity"] == "BLOCK" and not r["bypassable"] for r in rules)):
            return self.finish_report("blocked", BLOCK)
        # No sync begins without a second complete scan of both peers.
        self.progress.emit("Ricontrollo degli inventari prima del trasferimento")
        if digest(self.rclone.inventory(self.cfg["source"])) != digest(candidate) or digest(self.rclone.inventory(self.target(), missing=True)) != digest(destination):
            return self.finish_report("pre_sync_changed", BLOCK)
        # Recheck mounts, quota and producer status immediately before mutation.
        self.preflight()
        local_destination = self.rclone.local_path(self.cfg["destination"])
        if local_destination is not None:
            parent = Path(local_destination)
            while not parent.exists():
                parent = parent.parent
            needed = sum(candidate[p]["size"] or 0 for p in plan["added"] + plan["modified"])
            if shutil.disk_usage(parent).free < needed + self.cfg["min_free_bytes"]:
                return self.finish_report("insufficient_space", UNAVAILABLE)
        if pending:
            pending["approval"].update(consumed=True, consumed_at=stamp())
            self.save(self.pending_path(approved), pending)
        if self.rclone.drive_enabled:
            # Reserve names durably even if staging/commit later fails. This does not promote the baseline.
            self.save('drive-name-reservations.json', {'schema_version': 1, 'identity_hash': self.identity_hash,
                      'run_id': self.run_id, 'name_map': self.rclone.drive_map})
        # Durable dirty marker before rclone; a crash/kill cannot leave a false success.
        self.save("status.json", {"status": "transferring", "run_id": self.run_id, "data_valid": False,
                                  "identity_hash": self.identity_hash, "at": stamp()})
        self.save(self.pending_path(self.run_id), {**self.report, "status": "transferring"})
        history = join(self.cfg["destination"], "history", self.run_id) if self.cfg["mode"] == "versioned" else None
        try:
            self.rclone.sync(self.cfg["source"], self.target(), history, len(plan["removed"]), force=force)
            self.progress.emit("Trasferimento terminato; verifica post-backup")
            verification = self.rclone.verify(self.cfg["source"], self.target(), candidate, sf, df,
                                              self.cfg["verify"]["mode"] == "download")
            self.report["verification"] = verification
            if history:
                history_inventory = self.rclone.inventory(history, filtered=False, missing=True)
                if history_inventory:
                    archive = {"run_id": self.run_id, "identity_hash": self.identity_hash,
                               "archived_at": stamp(), "inventory_hash": digest(history_inventory),
                               "inventory": history_inventory}
                    if self.rclone.drive_enabled:
                        archive['previous_drive_state'] = self.prior_drive_state
                        archive['previous_name_reservations'] = self.prior_drive_reservations
                    # Portable ownership manifest, separate from versioned data.
                    self.rclone.call(["rcat", join(self.cfg["destination"], ".backup-cloud", "manifests", self.run_id + ".json")],
                                     VERIFY, input_data=json.dumps(archive, sort_keys=True).encode())
                    self.save("archives/" + self.run_id + ".json", archive)
            if self.rclone.drive_enabled:
                drive_state = {'schema_version': 1, 'identity_hash': self.identity_hash,
                               'run_id': self.run_id, 'name_map': self.rclone.drive_map,
                               'receipts': self.rclone.drive_receipts}
                payload = json.dumps(drive_state, sort_keys=True).encode()
                self.rclone.call(['rcat', join(self.cfg['destination'], '.backup-cloud', 'maps', self.run_id + '.json')], VERIFY, input_data=payload)
                self.rclone.call(['rcat', join(self.cfg['destination'], '.backup-cloud', 'name-map.json')], VERIFY, input_data=payload)
                self.save('drive-state.json', drive_state)
            self.save("baseline.json", {"identity_hash": self.identity_hash, "inventory": candidate,
                                        "run_id": self.run_id, "verified_at": stamp(),
                                        "exclude_drive_ids": excluded_ids})
            metric_history = self.metrics()
            metric_history.append({"run_id": self.run_id, "at": stamp(), "change_volume": delta["change_volume"]})
            self.save("metrics.json", metric_history[-self.cfg["history_window_runs"]:])
            self.save("status.json", {"status": "verified", "run_id": self.run_id, "data_valid": True,
                                      "identity_hash": self.identity_hash, "at": stamp()})
        except (BackupError, KeyboardInterrupt) as exc:
            code = exc.code if isinstance(exc, BackupError) else TRANSFER
            self.save("status.json", {"status": "partial", "run_id": self.run_id, "data_valid": False,
                                      "identity_hash": self.identity_hash, "at": stamp()})
            self.report["error"] = str(exc) if isinstance(exc, BackupError) else "Trasferimento interrotto"
            self.report['failure_context'] = self.rclone.failure_context
            return self.finish_report("partial", code)
        try:
            if history and before is not None:
                self.report["retention"] = self.retention()
        except BackupError:
            # The primary data was verified; maintenance failure stays distinct.
            self.save("status.json", {"status": "retention_failed", "run_id": self.run_id,
                                      "data_valid": True, "identity_hash": self.identity_hash, "at": stamp()})
            return self.finish_report("retention_failed", RETENTION)
        if self.rclone.drive_enabled:
            try:
                self.report['staging_cleanup'] = self.cleanup_staging(exclude_run_id=self.run_id)
            except (BackupError, OSError) as exc:
                self.save('status.json', {'status': 'staging_cleanup_failed', 'run_id': self.run_id,
                          'data_valid': True, 'identity_hash': self.identity_hash, 'at': stamp()})
                self.report['error'] = f'Backup verificato, ma pulizia staging fallita: {exc}'
                return self.finish_report('staging_cleanup_failed', STAGING)
        warning = (any(r["severity"] == "WARN" for r in rules) or verification["size_only"] > 0
                   or bool(self.report.get('staging_cleanup', {}).get('skipped')))
        return self.finish_report("completed", WARNING if warning else OK)

    def approve(self, run_id, selected=None, reason=None):
        record = self.load(self.pending_path(run_id))
        if not record or record.get("status") not in ("blocked", "preview") or record.get("config_hash") != self.fingerprint:
            raise BackupError("Esecuzione non approvabile o configurazione cambiata", BLOCK)
        blocking = [r for r in record["rules"] if r["severity"] == "BLOCK"]
        if not blocking or any(not r["bypassable"] for r in blocking):
            raise BackupError("Nessun blocco approvabile oppure errore non bypassabile", BLOCK)
        if record.get("approval", {}).get("consumed") or record.get("approval", {}).get("rejected"):
            raise BackupError("Approvazione già consumata o rifiutata", BLOCK)
        codes = sorted(r["code"] for r in blocking)
        if selected is not None and sorted(set(selected)) != codes:
            raise BackupError("Selezionare esattamente le regole BLOCK riportate per autorizzare il run", BLOCK)
        record["approval"] = {"rules": codes, "at": stamp(), "user": os.getuid(), "reason": reason,
                              "expires_at": (utcnow() + timedelta(hours=self.cfg["approval_ttl_hours"])).isoformat(),
                              "consumed": False, "rejected": False}
        self.save(self.pending_path(run_id), record)
        self.run_id = run_id
        self.event("approved", rules=codes)
        return {"run_id": run_id, "approved_rules": codes, "next": f"run --approved {run_id}"}

    def reject(self, run_id):
        record = self.load(self.pending_path(run_id))
        if not record or record.get("status") not in ("blocked", "preview"):
            raise BackupError("Esecuzione non rifiutabile", BLOCK)
        record.setdefault("approval", {}).update(rejected=True, rejected_at=stamp())
        self.save(self.pending_path(run_id), record)
        self.run_id = run_id
        self.event("rejected")
        return {"run_id": run_id, "rejected": True}


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog="backup-cloud", description="Backup unidirezionale con rclone: un job, due peer.")
    parser.add_argument("--config", required=True, help="JSON del singolo job")
    parser.add_argument("--quiet", action="store_true", help="Disabilita il progresso su stderr; mantiene risultato ed errori")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Esegue un singolo backup")
    run.add_argument("--approved", metavar="RUN_ID", help="Consuma un'approvazione puntuale")
    commands.add_parser("dry-run", help="Inventario, piano e anteprima senza modificare i dati")
    commands.add_parser("status", help="Ultimo stato dei dati e notifiche")
    commands.add_parser("verify", help="Confronta integralmente i contenuti, senza scritture sui peer")
    commands.add_parser("retention-preview", help="Elenca soltanto gli archivi eliminabili")
    commands.add_parser('staging-preview', help='Mostra staging riconosciuti eliminabili e directory escluse')
    commands.add_parser('staging-clean', help='Elimina soltanto staging riconosciuti, sotto lock esclusivo')
    approve = commands.add_parser("approve", help="Approva un inventario; non esegue il backup")
    approve.add_argument("run_id")
    approve.add_argument("--rule", action="append", help="Codice BLOCK; ripetibile (default: tutti i BLOCK bypassabili)")
    approve.add_argument("--reason", help="Motivazione; non inserire segreti")
    reject = commands.add_parser("reject")
    reject.add_argument("run_id")
    report = commands.add_parser("report")
    report.add_argument("run_id")
    args = parser.parse_args(argv)
    job = None
    try:
        cfg = load_config(args.config)
        progress = Progress(quiet=args.quiet)
        if args.command in ("run", "dry-run", "verify", "retention-preview", 'staging-preview', 'staging-clean'):
            progress.emit(f"Avvio {args.command}; job {cfg['job_id']}; {cfg['source']!r} → {cfg['destination']!r}")
        job = Job(cfg, progress)
        # One host, one shared state root. Serializing jobs also protects overlapping
        # source/destination trees and prevents reader/writer races across job IDs.
        readonly = args.command in ("status", "report")
        with (nullcontext() if readonly else locked(job.root / "operation.lock")) as operation_fd, (nullcontext() if readonly else locked(job.file("backup.lock"))) as job_fd:
            job.rclone.lock_fds = () if readonly else (operation_fd, job_fd)
            if args.command in ("run", "dry-run"):
                code = job.run(args.command == "dry-run", getattr(args, "approved", None))
                print(json.dumps(job.report, ensure_ascii=True, indent=2), flush=True)
                progress.emit(f"RUN_ID: {job.run_id}")
                return code
            if args.command == "approve":
                output = job.approve(args.run_id, args.rule, args.reason)
            elif args.command == "reject":
                output = job.reject(args.run_id)
            elif args.command == "report":
                output = job.load(job.pending_path(args.run_id))
                if output is None:
                    raise BackupError("Report inesistente")
            elif args.command == "status":
                output = {"job_id": cfg["job_id"], "data": job.load("status.json", {"status": "not_initialized", "data_valid": False}),
                          "last_report": job.load("last_report.json"),
                          "notification": job.load("notification.json")}
            elif args.command == "retention-preview":
                job.preflight()
                output = job.retention(preview=True)
            elif args.command in ('staging-preview', 'staging-clean'):
                output = job.cleanup_staging(preview=args.command == 'staging-preview')
                if args.command == 'staging-clean':
                    job.save('staging-maintenance.json', {'at': stamp(), **output})
                    current = job.load('status.json', {})
                    baseline = job.load('baseline.json', {})
                    if (not output['skipped'] and current.get('status') == 'staging_cleanup_failed'
                            and current.get('data_valid') is True and current.get('identity_hash') == job.identity_hash
                            and baseline.get('identity_hash') == job.identity_hash and baseline.get('run_id') == current.get('run_id')):
                        job.save('status.json', {**current, 'status': 'verified', 'at': stamp()})
            else:
                sf, df = job.preflight()
                source = job.rclone.inventory(cfg["source"])
                if not files(source):
                    raise BackupError("Sorgente vuota: verifica non conclusiva", VERIFY)
                output = job.rclone.verify(cfg["source"], job.target(), source, sf, df, deep=True)
            print(json.dumps(output, ensure_ascii=True, indent=2))
            if args.command == 'verify' and output.get('unavailable_target_contents'):
                return WARNING
            if args.command in ('staging-preview', 'staging-clean') and output['skipped']:
                return WARNING
            return OK
    except BackupError as exc:
        if job:
            job.event("failed", "ERROR", exit_code=exc.code, message=str(exc))
            job.notify("failed", exc.code)
        print(f"backup-cloud: {exc}", file=sys.stderr)
        return exc.code
    except (OSError, ValueError, KeyError, TypeError) as exc:
        # No provider/notification exception text is emitted here.
        if job:
            job.event("state_or_io_error", "ERROR")
        print(f"backup-cloud: stato o I/O non valido ({type(exc).__name__})", file=sys.stderr)
        return CONFIG
    except KeyboardInterrupt:
        print("backup-cloud: interrotto; consultare status prima di una nuova copia", file=sys.stderr)
        return TRANSFER


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    sys.exit(main())
