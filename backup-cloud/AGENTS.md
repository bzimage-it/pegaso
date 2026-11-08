# Repository Guidelines

## Project Structure & Module Organization

This is an implemented Python 3.10+ and rclone backup tool inside the parent `pegaso` repository. `backup-cloud` launches `backup_guard.py`; `drive_mapping.py` handles Drive identities and name collisions. `scripts/pegaso-backup-cloud` supplies the parent `bin/` wrapper. Examples live in `config/`, user units in `systemd/`, and standard-library tests in `tests/`.

Read `README.md` for current behavior, `SPEC_BACKUP_GDRIVE_AGENT.md` for original requirements, and `HANDOFF.md` for session context. `TODO.md` records future work and unresolved decisions; proposals there are not implemented interfaces. Runtime state belongs outside backup data, normally under `${XDG_STATE_HOME:-$HOME/.local/state}/backup-cloud/`.

## Build, Test, and Development Commands

- `python3 -m unittest discover -s tests -v` runs isolated tests; rclone integration tests require the executable.
- `python3 -m py_compile backup_guard.py drive_mapping.py` checks Python syntax.
- `bash -n backup-cloud scripts/pegaso-backup-cloud` checks launchers.
- `shellcheck backup-cloud scripts/pegaso-backup-cloud` lints launchers when installed.
- `./backup-cloud --config /tmp/isolated-job.json dry-run` previews an explicitly prepared test job. Never use example or personal paths blindly.

No build step or formatter is configured. Use four-space Python indentation, `snake_case`, standard-library modules where practical, Bash strict mode, and quoted paths.

## Testing & Safety

Use temporary directories and simulated/local backends, never real credentials or Drive data. Cover approvals, thresholds, locking, unsafe paths, interrupted transfers, staging reuse, exclusions, retention, and recovery. Blocked/incomplete runs must preserve baseline; transfer failures skip retention. Preserve ID/name reservations and per-file exclusion reasons. Transfers are not transactional; writable history is not immutable.

## Future Encryption Work

The provider-independent GPG repository and recovery CLI are design proposals in `TODO.md`. Do not implement encryption, change configuration, or migrate data until the user explicitly authorizes that work. Preserve open questions rather than treating examples as settled requirements.

## Commit & Pull Request Guidelines

Use short, action-oriented subjects consistent with parent history. Describe behavior, safety implications, checks, and limitations. Scope staging explicitly: the parent has unrelated changes, and this project may be untracked. Exclude personal configs, editor backups, inventories, logs, credentials, and session launchers. Do not run real backups, approvals, cleanup, or activate timers merely to verify code.
