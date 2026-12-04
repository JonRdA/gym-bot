# TODO

## Rethink Mongo backups

`scripts/backup.py` silently dumps whatever `GYMBOT_MONGO_URI` in `.env` points to. On the laptop that is the local dev container, so a "backup" on 2026-11-05 produced stale data (ending 2026-04-14) instead of production.

Problems:
- No explicit target: can't choose local vs Pi without editing `.env`, and the connected host isn't logged.
- `upload` has the same blind spot and upserts by `_id`, so a stale dump can overwrite newer production data.
- `trainings_backup/` is never cleared and isn't tagged by source, so dumps from different databases mix and deleted trainings linger.
- Needs `GYMBOT_TELEGRAM_TOKEN` because it builds the full `Settings`.
- `db.close()` isn't in a `finally`.

Find a better strategy rather than patching the script. Options to evaluate:
- Scheduled `mongodump` on the Pi (systemd timer or cron via Ansible) with rotation, plus off-device copy (rsync/rclone).
- Keep a Python export only for human-readable JSON, with an explicit `--uri`, masked-host logging, dated output dirs, and a confirmation before uploading to a non-local target.
- Test restoring a backup, not just creating one.

Related cleanup on the laptop: local `gym-bot-mongo` runs `mongo:8` while `docker-compose.yml` pins `mongo:4.4.18` (recreating would break the data dir); a stray exited `mongo:latest` container should be removed.
