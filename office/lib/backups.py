"""Office's own backups: one a day and one before an upgrade. Of each of the last three days that have any, the latest stays.

One takes seconds. Where the disk can share blocks between files (APFS), it only takes the room of the database. They lie
beside the data, so they help against a bad upgrade or a mistake, not against losing the disk.
"""
import json
import re
import shutil
import sys
import time
import uuid
from pathlib import Path

from storage import StorageError, directory_lock

TEXT = json.loads(Path(__file__).with_name("backups_text.json").read_text(encoding="utf-8"))
DAYS = 3                    # A backup that holds a `.keep` file stays as well, whatever its day.
TELL_AFTER = 48 * 3600      # Without one for this long, the user gets a letter.
SPARE = 1 << 30             # What must stay free on the disk.
UPGRADE_TIMEOUT = 180.0
_NAME = r"snapshot-(\d+)-[0-9a-f]{8}"
_PROBLEM = "backup.problem"  # meta: when the last attempt failed and why, in each language.


def _folder(home):
    place = Path(home) / "backups/routine"
    if place.is_symlink() or place.parent.is_symlink():
        raise ValueError("Office backup directories must not be symbolic links")
    return place


def _taken(place):
    """(when, where) of every backup, latest first. The time is the one in the name: opening a backup touches the folder."""
    found = []
    for path in place.iterdir() if place.is_dir() else ():
        name = re.fullmatch(_NAME, path.name)
        if name and not path.is_symlink() and (path / "office_core.db").is_file():
            found.append((int(name[1]) / 1e9, path))
    return sorted(found, reverse=True)


def last(home):
    """When the latest one was taken. None without any, or where the folder cannot be used: `take` then says why."""
    now = time.time()
    try:
        return next((at for at, _ in _taken(_folder(home)) if at <= now), None)
    except (OSError, ValueError):
        return None


def _day(at):
    return time.strftime("%Y-%m-%d", time.localtime(at))


def due(home):
    """Whether today has none yet."""
    at = last(home)
    return at is None or _day(at) != _day(time.time())


def take(core):
    """Copy the data, then drop what no longer stays. Why it failed is on record until one succeeds."""
    try:
        place = _folder(core.home)
        place.mkdir(mode=0o700, parents=True, exist_ok=True)
        with directory_lock(place, exclusive=True):
            for left in place.iterdir():        # Interrupted: whoever was writing it held this lock.
                if re.fullmatch(_NAME + r"\.partial-.*", left.name):
                    shutil.rmtree(left)
            _check_room(core.home)
            done = core.store_snapshot(place / _new_name())
            done.update(_drop_old(place))
    except Exception as exc:
        _failed(core, exc)
        raise
    with core._txn() as conn:
        conn.execute("DELETE FROM meta WHERE k=?", (_PROBLEM,))
        conn.execute("UPDATE letter_states SET state='archived',state_reason='obsolete'"
                     " WHERE letter_id GLOB 'backup-*' AND state<>'archived'")
    return done


def before_upgrade(home, run):
    """The version in place copies its own data, before the new one touches it. `run` is subprocess.run with check=True."""
    officed = home / "runtime/office/officed.py"
    if not officed.is_file() or not (home / "office_core.db").is_file():
        return
    place = _folder(home)
    place.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Up to 6.0 it copies every artifact in full. A name with a dot is a file still being written.
    _check_room(home, sum(path.stat().st_size for path in (home / "artifacts").glob("[!.]*")))
    made = place.parent / f"upgrade-{uuid.uuid4().hex[:8]}"
    try:
        run(sys.executable, officed, "--home", home, "--backup", made, timeout=UPGRADE_TIMEOUT, capture_output=True)
        with directory_lock(place, exclusive=True):
            made.rename(place / _new_name())
            _drop_old(place)
    finally:
        for left in made.parent.glob(made.name + "*"):
            shutil.rmtree(left, ignore_errors=True)


def state(core, conn, locale):
    """What the settings page shows: when the latest was taken, where they are, and why the last attempt failed."""
    row = conn.execute("SELECT v FROM meta WHERE k=?", (_PROBLEM,)).fetchone()
    problem, at = json.loads(row[0]) if row else {}, last(core.home)
    return {"at": at, "folder": str(_folder(core.home)) if at else None,
            "problem": problem["why"][locale] if problem.get("at", 0) > (at or 0) else None}


def _new_name():
    return f"snapshot-{time.time_ns()}-{uuid.uuid4().hex[:8]}"


def _check_room(home, more=0):
    need, free = 2 * (Path(home) / "office_core.db").stat().st_size + more + SPARE, shutil.disk_usage(home).free
    if free < need:
        said = {locale: text.format(need=f"{need / 1e9:.1f}", free=f"{free / 1e9:.1f}") for locale, text in TEXT["no_space"].items()}
        raise StorageError("capability_missing", said["zh"], en=said["en"])


def _drop_old(place):
    days, dropped, errors = set(), 0, []
    for at, path in _taken(place):
        if (path / ".keep").exists():
            continue
        if _day(at) not in days and len(days) < DAYS:
            days.add(_day(at))
            continue
        try:
            shutil.rmtree(path)
            dropped += 1
        except OSError:
            errors.append(path.name)
    return {"pruned": dropped, "retention_errors": errors}


def _failed(core, exc):
    now, at = time.time(), last(core.home)
    zh = getattr(exc, "message", None) or str(exc)
    why = {"zh": zh, "en": getattr(exc, "message_en", None) or zh}
    with core._txn() as conn:
        conn.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                     (_PROBLEM, json.dumps({"at": now, "why": why}, ensure_ascii=False)))
        born = core.db_path.stat()
        user = core._request_user()
        if user and now - (at or getattr(born, "st_birthtime", born.st_ctime)) >= TELL_AFTER:
            locale = core._locale_of(core._config(), user)
            say = {key: TEXT[key][locale] for key in ("never", "subject", "need", "body")}
            core.system_letter(
                letter_id=f"backup-{int(at or 0)}", boxes=[user], kind="backup.failed", fact_key=f"backup:{int(at or 0)}",
                subject=say["subject"], need=say["need"],
                body=say["body"].format(at=core._now(at) if at else say["never"], why=why[locale]), conn=conn)
