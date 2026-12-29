#!/usr/bin/env python3
"""Root-run VPS worker for owner-confirmed Evergreen database restores."""
import datetime
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

BASE = Path("/srv/evergreen")
STATE = Path("/var/lib/evergreen/restore")
MEDIA = Path("/var/lib/evergreen/media")
BACKUPS = Path("/var/lib/evergreen/backups")
DB = "evergreen"
PYTHON = str(BASE / "venv/bin/python")


def run(args, **kwargs):
    return subprocess.run(args, check=True, text=True, **kwargs)


def status(message):
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
    fd = os.open(STATE / "status.json", flags, 0o644)
    with os.fdopen(fd, "w") as file:
        json.dump({"message": message}, file)


def safe_open(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError("Not a regular file")
    return os.fdopen(fd, "rb")


def postgres(sql):
    run(["runuser", "-u", "postgres", "--", "psql", "-v", "ON_ERROR_STOP=1", "-d", "postgres", "-c", sql], stdout=subprocess.DEVNULL)


def main():
    token = None
    stage_db = None
    old_db = None
    stage_media = None
    old_media = None
    app_stopped = False
    old_renamed = False
    new_renamed = False
    media_swapped = False
    media_old_moved = False
    env = os.environ.copy()
    for line in Path("/etc/evergreen.env").read_text().splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            env[key] = value
    try:
        with safe_open(STATE / "pending.json") as file:
            raw = file.read(1025)
        if len(raw) > 1024:
            raise ValueError("Invalid request")
        token = json.loads(raw)["token"]
        if not isinstance(token, str) or not re.fullmatch("[a-f0-9]{32}", token):
            raise ValueError("Invalid request")
        status("Verifying and preparing the backup.")
        suffix = token[:16]
        stage_db = "evergreen_restore_" + suffix
        old_db = "evergreen_previous_" + suffix
        staging_root = BASE / "restore-staging"
        staging_root.mkdir(mode=0o700, exist_ok=True)
        stage_media = staging_root / ("media_restore_" + suffix)
        old_media = MEDIA.parent / ("media_previous_" + suffix)
        if stage_media.exists() or old_media.exists():
            raise ValueError("Restore destination already exists")
        with tempfile.TemporaryDirectory(prefix="evergreen-import-") as tempdir:
            work = Path(tempdir)
            shutil.chown(work, group="evergreen")
            os.chmod(work, 0o750)
            archive = work / "backup.zip"
            with safe_open(STATE / (token + ".zip")) as source, archive.open("xb") as destination:
                shutil.copyfileobj(source, destination, 1024 * 1024)
            shutil.chown(archive, group="evergreen")
            os.chmod(archive, 0o640)
            run(["runuser", "-u", "evergreen", "--", PYTHON, "manage.py", "verify_backup", str(archive)], cwd=BASE / "current", env=env)
            with zipfile.ZipFile(archive) as source:
                manifest = json.loads(source.read("manifest.json"))
                if manifest["database"] != "database.dump":
                    raise ValueError("PostgreSQL backup required")
                dump = work / "database.dump"
                with source.open("database.dump") as reader, dump.open("xb") as writer:
                    shutil.copyfileobj(reader, writer, 1024 * 1024)
                shutil.chown(dump, group="evergreen")
                os.chmod(dump, 0o640)
                stage_media.mkdir(mode=0o750)
                for entry in source.infolist():
                    if not entry.filename.startswith("media/") or entry.is_dir():
                        continue
                    relative = PurePosixPath(entry.filename).relative_to("media")
                    if not relative.parts or ".." in relative.parts or "\\" in entry.filename or stat.S_ISLNK(entry.external_attr >> 16):
                        raise ValueError("Unsafe file in archive")
                    target = stage_media.joinpath(*relative.parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with source.open(entry) as reader, target.open("xb") as writer:
                        shutil.copyfileobj(reader, writer, 1024 * 1024)
            run(["chown", "-R", "evergreen:evergreen", str(stage_media)])
            run(["runuser", "-u", "postgres", "--", "createdb", "-O", "evergreen", stage_db])
            run(["runuser", "-u", "evergreen", "--", "/usr/lib/postgresql/16/bin/pg_restore", "--exit-on-error", "--no-owner", "--no-privileges", "--dbname", stage_db, str(dump)], stdout=subprocess.DEVNULL)
            check_env = env.copy(); check_env["POSTGRES_DB"] = stage_db
            plan = run(["runuser", "-u", "evergreen", "--", PYTHON, "manage.py", "showmigrations", "--plan"], cwd=BASE / "current", env=check_env, capture_output=True).stdout
            if "[ ]" in plan:
                raise ValueError("Backup schema is not compatible with this version")
            result = run(["runuser", "-u", "postgres", "--", "psql", "-At", "-d", stage_db, "-c", "SELECT count(*) FROM auth_user WHERE is_superuser AND is_active"], capture_output=True).stdout.strip()
            if int(result) < 1:
                raise ValueError("Backup has no active owner account")
            if os.environ.get("EVERGREEN_RESTORE_VALIDATE_ONLY") == "1":
                run(["runuser", "-u", "postgres", "--", "dropdb", stage_db])
                shutil.rmtree(stage_media)
                status("Backup passed an isolated restore test.")
                return
            status("Preparing a safety backup; Evergreen will briefly restart.")
            run(["systemctl", "stop", "evergreen"]); app_stopped = True
            safety = BACKUPS / ("before-import-" + datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + suffix + ".zip")
            run(["runuser", "-u", "evergreen", "--", PYTHON, "manage.py", "backup_shop", "--output", str(safety)], cwd=BASE / "current", env=env)
            run(["runuser", "-u", "evergreen", "--", PYTHON, "manage.py", "verify_backup", str(safety)], cwd=BASE / "current", env=env)
            postgres("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname IN ('" + DB + "','" + stage_db + "') AND pid <> pg_backend_pid()")
            postgres('ALTER DATABASE "' + DB + '" RENAME TO "' + old_db + '"'); old_renamed = True
            postgres('ALTER DATABASE "' + stage_db + '" RENAME TO "' + DB + '"'); new_renamed = True
            MEDIA.rename(old_media); media_old_moved = True
            stage_media.rename(MEDIA); media_swapped = True
            run(["systemctl", "start", "evergreen"]); app_stopped = False
            import urllib.request, time
            for attempt in range(15):
                try:
                    req = urllib.request.Request("http://127.0.0.1:8011/healthz/", headers={"Host": "evergreengroup.cloud", "X-Forwarded-Proto": "https"})
                    with urllib.request.urlopen(req, timeout=3) as response:
                        if response.status == 200: break
                except Exception:
                    if attempt == 14: raise
                    time.sleep(1)
            status("Import completed. Sign in with the owner credentials from the imported backup.")
    except Exception as exc:
        try:
            if new_renamed or old_renamed or media_old_moved:
                subprocess.run(["systemctl", "stop", "evergreen"], check=False); app_stopped = True
                if media_swapped:
                    MEDIA.rename(stage_media)
                if media_old_moved:
                    old_media.rename(MEDIA)
                if new_renamed:
                    postgres("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '" + DB + "' AND pid <> pg_backend_pid()")
                    postgres('ALTER DATABASE "' + DB + '" RENAME TO "' + stage_db + '"')
                if old_renamed:
                    postgres('ALTER DATABASE "' + old_db + '" RENAME TO "' + DB + '"')
            if app_stopped:
                run(["systemctl", "start", "evergreen"]); app_stopped = False
            status("Import failed; the previous data was kept. Contact support.")
        except Exception as rollback_error:
            print("Rollback failed:", rollback_error, file=sys.stderr)
            status("Import failed and needs immediate administrator attention.")
        print("Restore failed:", exc, file=sys.stderr)
        raise
    finally:
        (STATE / "pending.json").unlink(missing_ok=True)
        (STATE / "import.lock").unlink(missing_ok=True)


if __name__ == "__main__":
    main()
