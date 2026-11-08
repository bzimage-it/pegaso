"""Stable, portable names for a Drive object tree; no writes to the provider."""
from collections import Counter, defaultdict
from copy import deepcopy
import hashlib
import json
from pathlib import PurePosixPath
import re
import unicodedata


class MappingError(ValueError):
    pass


def folded(name):
    return unicodedata.normalize('NFC', name).casefold()


def object_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]+(?:\t[A-Za-z0-9_-]+)?', value):
        raise MappingError('ID Drive assente o non valido: impossibile identificare un oggetto senza ambiguità')
    return value


def occurrence(parent, ident):
    return hashlib.sha256(json.dumps([parent, ident], ensure_ascii=True).encode()).hexdigest()


def suffixed(name, ident, directory, counter=0):
    token = object_id(ident).replace('\t', '--shortcut--')
    extension = '' if directory else PurePosixPath(name).suffix
    stem = name[:-len(extension)] if extension else name
    suffix = '__gdrive_' + token + (f'__{counter}' if counter else '')
    budget = 255 - len((suffix + extension).encode('utf-8'))
    if budget < 1:
        raise MappingError('ID ed estensione non rappresentabili in un nome locale di 255 byte')
    stem = stem.encode('utf-8')[:budget].decode('utf-8', errors='ignore') or '_'
    return stem + suffix + extension


class NameMap:
    def __init__(self, seed=None):
        self.data = deepcopy(seed) if seed else {'schema_version': 1, 'records': {}, 'reservations': {}}
        if (not isinstance(self.data, dict) or self.data.get('schema_version') != 1
                or not isinstance(self.data.get('records'), dict) or not isinstance(self.data.get('reservations'), dict)):
            raise MappingError('Manifest dei nomi non valido')
        for key, record in self.data['records'].items():
            if not isinstance(record, dict) or not isinstance(record.get('backup_name'), str):
                raise MappingError('Record del manifest dei nomi non valido')
            record['active'] = False
        for names in self.data['reservations'].values():
            if not isinstance(names, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in names.items()):
                raise MappingError('Prenotazioni del manifest dei nomi non valide')

    def siblings(self, rows, parent, original_prefix, backup_prefix):
        counts = Counter(folded(row['Path']) for row in rows)
        natural_names = set(counts)
        reserved = self.data['reservations'].setdefault(parent, {})
        assigned, seen = {}, set()
        indexed = []
        for row in rows:
            ident = object_id(row.get('ID'))
            key = occurrence(parent, ident)
            if key in seen:
                raise MappingError('Lo stesso ID compare più volte nello stesso ramo: inventario non affidabile')
            seen.add(key)
            indexed.append((key, row))
        indexed.sort(key=lambda pair: (folded(pair[1]['Path']), pair[1]['Path'], pair[0]))
        # Reuse previous assignments before assigning any newly discovered object.
        for key, row in indexed:
            previous = self.data['records'].get(key)
            if previous and previous.get('name') == row['Path']:
                name = previous['backup_name']
                if ('/' in name or '\\' in name or name in ('', '.', '..') or '\x00' in name
                        or len(name.encode('utf-8')) > 255 or reserved.get(folded(name)) != key):
                    raise MappingError('Associazione persistente dei nomi non valida')
                assigned[key] = name
        for key, row in indexed:
            if key in assigned:
                continue
            name = row['Path']
            if counts[folded(name)] == 1 and len(name.encode('utf-8')) <= 255 and reserved.get(folded(name), key) == key:
                assigned[key] = name
                reserved[folded(name)] = key
        for key, row in indexed:
            if key in assigned:
                continue
            counter = 0
            while True:
                name = suffixed(row['Path'], row['ID'], row['IsDir'], counter)
                if folded(name) not in natural_names and reserved.get(folded(name), key) == key:
                    break
                counter += 1
            assigned[key] = name
            reserved[folded(name)] = key
        output = []
        for key, row in indexed:
            name = assigned[key]
            reserved[folded(name)] = key
            original = original_prefix + row.get('OriginalName', row['Path'])
            backup = backup_prefix + name
            self.data['records'][key] = {
                'source_id': row['ID'], 'parent_key': parent, 'name': row['Path'], 'backup_name': name,
                'source_path': original, 'backup_path': backup, 'is_dir': row['IsDir'], 'active': True,
            }
            if row.get('Representation'):
                self.data['records'][key]['representation'] = row['Representation']
                self.data['records'][key]['original_name'] = row['OriginalName']
            output.append((key, row, original, backup))
        return output


def map_inventory(rows, seed, list_folder, normalize):
    """Reuse a recursive listing; relist only branches with duplicate folder paths by ID."""
    mapper = NameMap(seed)
    inventory = {}

    def walk(items, parent='root', original_prefix='', backup_prefix='', ancestors=(), depth=0):
        if depth > 200:
            raise MappingError('Alberatura Drive troppo profonda o ciclica')
        if not isinstance(items, list):
            raise MappingError('Elenco Drive non valido')
        direct, descendants = [], defaultdict(list)
        for row in items:
            if not isinstance(row, dict) or type(row.get('IsDir')) is not bool:
                raise MappingError('Elemento Drive non valido')
            path = row.get('Path')
            # Run the common strict schema/path validation without collapsing IDs.
            normalize([row])
            if '/' in path:
                name, remainder = path.split('/', 1)
                descendants[name].append({**row, 'Path': remainder})
            else:
                if row.get('MimeType') == 'application/vnd.google-apps.shortcut.dangling':
                    if row['IsDir']:
                        raise MappingError('Shortcut dangling dichiarato directory: inventario incoerente')
                    row = {**row, 'Path': row['Path'] + '.gdrive-shortcut.json',
                           'OriginalName': row['Path'], 'Representation': 'dangling_shortcut_descriptor'}
                direct.append(row)
        directories = Counter(row['Path'] for row in direct if row['IsDir'])
        if any(name not in directories for name in descendants):
            raise MappingError('Inventario Drive incompleto: figli senza cartella padre')
        for key, row, original, backup in mapper.siblings(direct, parent, original_prefix, backup_prefix):
            entry = normalize([{**row, 'Path': backup}])[backup]
            entry.update(mapping_key=key, source_path=original, parent_key=parent)
            if row.get('Representation'):
                entry.update(representation=row['Representation'], source_size=entry['size'], size=None, export=None)
            inventory[backup] = entry
            if row['IsDir']:
                target = object_id(row['ID']).split('\t', 1)[0]
                if target in ancestors:
                    raise MappingError('Shortcut di cartella ciclico: scansione Drive bloccata')
                children = list_folder(target) if directories[row['Path']] > 1 else descendants.get(row['Path'], [])
                walk(children, key, original + '/', backup + '/', (*ancestors, target), depth + 1)
    walk(rows)
    # Validate the resulting namespace too: never resolve a generated collision by overwrite.
    paths = set()
    for path in inventory:
        if folded(path) in paths:
            raise MappingError('Collisione nei nomi generati: manifest non coerente')
        paths.add(folded(path))
    return dict(sorted(inventory.items())), mapper.data
