"""Library backfill: bring videos uploaded before the ingest normalizer up to the station
spec, one file at a time, so copy playout can use them.

Opt-in only. Nothing here runs at startup or on upload; it is started from the admin
page ("Prepare library for copy playout") or with `python -m app.backfill`.

For every ready video whose stamp is not today's station stamp (or that has no picture
hash), the backfill:

  * decodes it once and records the picture hash (so duplicates can be found);
  * if the file already matches the spec, stamps it IN PLACE: the file is not rewritten;
  * otherwise writes a new file beside the old one with the normalizer (`ingest.process`:
    the same checks as an upload, and it must verify), then points the row at the new
    file. The old file is kept for KEEP_ORIGINALS_DAYS (default 14) as `replaced_path`
    and removed by the existing nightly cleanup, after CLEANUP_NOT_BEFORE_HOUR;
  * flags a duplicate for the admin (`duplicate_of`); it never removes or rejects one;
  * leaves a Filler clip that is not a whole number of segments as it is, with the soft
    note, as uploads do.

Music is out of scope. A file that cannot be read or fails verification is left exactly
as it was, marked `backfill_error`, and skipped until retried. Each file is committed on
its own, so a stop or a crash loses at most the file in progress, and a re-run continues
where it left off (the work list is just "not stamped for today's spec, or no hash").

One worker, one ffmpeg at a time at CONVERT_NICE (default 19); it waits while the machine
is busy or an upload is converting, sleeps between files, and never starts before
`not_before_hour` (default 5, America/New_York). `rollback()` undoes it.
"""
import collections
import contextlib
import fcntl
import json
import logging
import os
import shutil
import threading
import time

from app.services import convert as C
from app.services import ingest, policies

log = logging.getLogger("reztv.backfill")

SLEEP_SECONDS = float(os.getenv("BACKFILL_SLEEP_SECONDS", "3"))        # pause between files
MAX_LOAD = float(os.getenv("BACKFILL_MAX_LOAD", "0")) or float(os.cpu_count() or 1)
LOAD_WAIT_SECONDS = 30            # recheck interval while the machine is busy
LOAD_PATIENCE_SECONDS = 600       # give up (stop the run) after this long busy
MIN_FREE_BYTES = int(float(os.getenv("BACKFILL_MIN_FREE_GB", "2")) * 1024 ** 3)
LOG_LINES = 200


class BackfillBusy(Exception):
    """Another backfill is already running (lock held)."""


# ---------------------------------------------------------------- progress
class Progress:
    """Counts and a short log for the admin page; the CLI prints the same lines."""

    def __init__(self, echo=None):
        self.lock = threading.Lock()
        self.echo = echo          # the command line prints each line as it is logged
        self.reset()

    def reset(self):
        with self.lock:
            self.running = False
            self.stop_requested = False
            self.options: dict = {}
            self.counts = collections.Counter()
            self.total = 0
            self.current: str | None = None
            self.lines: collections.deque = collections.deque(maxlen=LOG_LINES)
            self.stopped_because: str | None = None
            self.started_at: float | None = None
            self.finished_at: float | None = None

    def add(self, line: str):
        log.info("%s", line)
        if self.echo:
            self.echo(line)
        with self.lock:
            self.lines.append(line)

    def bump(self, key: str, n: int = 1):
        with self.lock:
            self.counts[key] += n

    def snapshot(self) -> dict:
        with self.lock:
            return {"running": self.running, "options": dict(self.options),
                    "counts": dict(self.counts), "total": self.total,
                    "current": self.current, "stopped_because": self.stopped_because,
                    "started_at": self.started_at, "finished_at": self.finished_at,
                    "log": list(self.lines)}


PROGRESS = Progress()


class single_flight:
    """Only one backfill at a time (admin page or command line), across processes."""

    def __init__(self, media_root: str):
        self.path = os.path.join(media_root, ".backfill.lock")
        self.fh = None

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.fh = open(self.path, "w")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.fh.close()
            raise BackfillBusy("a backfill is already running")
        return self

    def __exit__(self, *a):
        try:
            fcntl.flock(self.fh, fcntl.LOCK_UN)
        finally:
            self.fh.close()


# ---------------------------------------------------------------- work list
def _is_video(Media):
    return (Media.kind == "video") | Media.kind.is_(None)


def todo_query(db, Media, retry_failed: bool = False):
    """Ready videos not yet verified for today's station spec, or without a picture hash."""
    stamp = ingest.spec_stamp()
    q = db.query(Media).filter(
        Media.status == "ready", _is_video(Media),
        Media.spec_stamp.is_(None) | (Media.spec_stamp != stamp) | Media.video_hash.is_(None))
    if not retry_failed:
        q = q.filter(Media.backfill_error.is_(None))
    return q.order_by(Media.id)


def counts(db, Media) -> dict:
    """Library numbers for the admin page (database only, no file is opened)."""
    stamp = ingest.spec_stamp()
    videos = db.query(Media).filter(Media.status == "ready", _is_video(Media))
    total = videos.count()
    verified = videos.filter(Media.spec_stamp == stamp, Media.video_hash.isnot(None)).count()
    failed = videos.filter(Media.backfill_error.isnot(None), Media.spec_stamp.is_(None)
                           | (Media.spec_stamp != stamp)).count()
    return {"videos": total, "verified": verified, "todo": total - verified,
            "failed_before": failed, "window_open": policies.cleanup_window_open()}


# ---------------------------------------------------------------- one file
def plan_file(path: str, folder: str | None) -> dict:
    """What the backfill would do with one file, from a probe only (no decode):
    action "stamp" (already on spec), "reencode" or "unreadable"."""
    info = ingest.inspect_video(path)
    if "error" in info:
        return {"action": "unreadable", "labels": [], "reason": info["error"]}
    findings = ingest.check(info)
    plan = ingest.plan_from(findings, C.SKIP_MATCHING)
    frames = round(ingest._picture_seconds(info) * C.FPS) if info.get("frames") else 0
    lp = policies.length_policy(frames, folder)
    labels = ingest._labels(findings)
    if lp["target"]:
        labels.append(f"Filler length {frames} to {lp['target']} frames")
    if not C.SKIP_MATCHING:
        labels = labels or ["re-encoded (CONVERT_SKIP_MATCHING=false)"]
    stamp_ok = plan == "remux" and not findings and not lp["target"] and C.SKIP_MATCHING
    return {"action": "stamp" if stamp_ok else "reencode", "labels": labels,
            "note": lp["note"], "target": lp["target"], "frames": frames}


def _sibling(old: str) -> str:
    """A new, unused file name beside `old` (never the same path)."""
    stem = os.path.splitext(old)[0]
    for n in range(1, 1000):
        cand = f"{stem}.bf{n}.mp4"
        if not os.path.lexists(cand) and not os.path.lexists(cand + ".part.mp4"):
            return cand
    raise OSError("no free file name for the new file")


def flag_duplicates(db, Media, picture_hash: str | None) -> int:
    """Admin flag only: every video with this picture except the lowest id is marked as
    a possible copy of it (unless the admin already chose Keep anyway). Nothing is
    removed, rejected or skipped."""
    if not picture_hash:
        return 0
    group = db.query(Media).filter(
        Media.status == "ready", _is_video(Media),
        (Media.source_hash == picture_hash) | (Media.video_hash == picture_hash)
    ).order_by(Media.id).all()
    if len(group) < 2:
        return 0
    keeper, flagged = group[0], 0
    for m in group[1:]:
        if m.duplicate_ok or m.duplicate_of:
            continue
        m.duplicate_of = keeper.id
        m.duplicate_name = keeper.original_filename or keeper.filename
        flagged += 1
    return flagged


def _fail(session_factory, Media, mid: int, reason: str) -> dict:
    db = session_factory()
    try:
        m = db.query(Media).filter(Media.id == mid).first()
        if m is not None:
            m.backfill_error = reason[:500]
            db.commit()
    finally:
        db.close()
    return {"result": "failed", "reason": reason}


def _commit(session_factory, Media, mid: int, expect_path: str, fields: dict,
            hash_for_flags: str | None) -> tuple[bool, int]:
    """Write one file's result in one transaction, only if the row still exists and still
    points at the file that was processed. Returns (committed, duplicates flagged)."""
    db = session_factory()
    try:
        m = db.query(Media).filter(Media.id == mid).first()
        if m is None or m.filepath != expect_path or m.status != "ready":
            return False, 0
        for k, v in fields.items():
            setattr(m, k, v)
        db.flush()
        flagged = flag_duplicates(db, Media, hash_for_flags)
        db.commit()
        return True, flagged
    finally:
        db.close()


def process_one(session_factory, Media, mid: int, *, stamp_only: bool = False,
                keep_days: float | None = None) -> dict:
    """Backfill one media row. Returns {"result": ..., ...} where result is one of
    stamped, replaced, skipped, failed, gone."""
    keep_days = C.KEEP_ORIGINALS_DAYS if keep_days is None else keep_days
    db = session_factory()
    try:
        m = db.query(Media).filter(Media.id == mid).first()
        if m is None:
            return {"result": "gone"}
        old, folder, name = m.filepath, m.folder, m.original_filename or m.filename
        duration, kept_replaced = m.duration, m.replaced_path
    finally:
        db.close()
    if not old or not os.path.isfile(old):
        return _fail(session_factory, Media, mid, "file is missing")

    plan = plan_file(old, folder)
    if plan["action"] == "unreadable":
        return _fail(session_factory, Media, mid, f"not a readable video ({plan['reason']})")
    if plan["action"] == "reencode" and stamp_only:
        return {"result": "skipped", "reason": "needs a re-encode (stamp-only run)",
                "labels": plan["labels"]}

    if plan["action"] == "stamp":
        dec = ingest.decode_and_hash(old)
        if not dec["decoded"]:
            first = dec["errors"][0] if dec["errors"] else "ffmpeg exit code"
            return _fail(session_factory, Media, mid, f"failed full decode ({first})")
        if not dec["warnings"]:
            ok, flagged = _commit(session_factory, Media, mid, old, {
                "outcome": "passed", "changes": None, "source_hash": dec["hash"],
                "video_hash": dec["hash"], "spec_stamp": ingest.spec_stamp(),
                "note": plan["note"], "backfilled_at": time.time(), "backfill_error": None},
                dec["hash"])
            if not ok:
                return {"result": "gone", "reason": "changed while it was being checked"}
            return {"result": "stamped", "hash": dec["hash"], "flagged": flagged,
                    "note": plan["note"]}
        # Decode warnings: the normalizer re-encodes these (never stamps them as is).
        if stamp_only:
            return {"result": "skipped", "reason": "decode warnings; needs a re-encode",
                    "labels": ["re-encoded after decode warnings"]}

    # Re-encode into a new file beside the old one. A row still holding an earlier replaced
    # file (kept 14 days, or put back by a rollback) would lose track of it, so it waits
    # until the cleanup has removed that file.
    if kept_replaced and os.path.lexists(kept_replaced):
        return _fail(session_factory, Media, mid,
                     "an earlier replaced file is still kept; run again after the cleanup removes it")
    free = shutil.disk_usage(os.path.dirname(old)).free
    need = max(MIN_FREE_BYTES, 2 * os.path.getsize(old))
    if free < need:
        return {"result": "stop", "reason": f"low disk space ({free // 2**20} MB free)"}
    new = _sibling(old)
    tmp = new + ".part.mp4"
    res = ingest.process(old, tmp, folder, is_gif=False, find_duplicate=None)
    if res["outcome"] == "rejected":
        if os.path.exists(tmp):
            os.remove(tmp)
        return _fail(session_factory, Media, mid, res["reason"])
    try:
        os.replace(tmp, new)
        out = C.probe(new, "video")
    except (OSError, ValueError) as e:
        for p in (tmp, new):
            if os.path.exists(p):
                os.remove(p)
        return _fail(session_factory, Media, mid, f"new file could not be read ({e})")
    keep = keep_days > 0
    fields = {
        "filepath": new, "replaced_path": old if keep else None,
        "replaced_expires": time.time() + keep_days * 86400 if keep else None,
        "duration": out["duration"] or duration,
        "duration_source": "measured" if out["duration"] else None,
        "outcome": res["outcome"],
        "changes": json.dumps(res["changes"]) if res["changes"] else None,
        "source_hash": res["source_hash"], "video_hash": res["video_hash"],
        "spec_stamp": res["stamp"], "note": res.get("note"),
        "backfilled_at": time.time(), "backfill_error": None}
    try:
        ok, flagged = _commit(session_factory, Media, mid, old, fields, res["video_hash"])
        if ok and res["source_hash"] != res["video_hash"]:
            # Also compare on the old picture (the hashes differ after a Filler pad).
            db = session_factory()
            try:
                flagged += flag_duplicates(db, Media, res["source_hash"])
                db.commit()
            finally:
                db.close()
    except Exception:
        if os.path.exists(new):
            os.remove(new)
        raise
    if not ok:
        if os.path.exists(new):
            os.remove(new)
        return {"result": "gone", "reason": "changed while it was being converted"}
    if not keep:
        log.info("KEEP_ORIGINALS_DAYS is 0: the replaced file %s is kept; remove it by hand",
                 os.path.basename(old))
    return {"result": "replaced", "changes": res["changes"], "hash": res["video_hash"],
            "flagged": flagged, "note": res.get("note"), "new": os.path.basename(new)}


# ---------------------------------------------------------------- the run
def _wait_for_quiet(session_factory, Media, progress: Progress, deadline: float | None,
                    load_fn=os.getloadavg) -> str | None:
    """Wait while the machine is busy or an upload is converting. Returns None when it
    is clear to go, else the reason to stop."""
    waited = 0.0
    while True:
        if progress.stop_requested:
            return "stopped"
        busy = None
        try:
            if load_fn()[0] > MAX_LOAD:
                busy = "machine busy"
        except OSError:
            pass
        if busy is None:
            db = session_factory()
            try:
                if db.query(Media.id).filter(
                        Media.status.in_(["pending", "converting"])).first() is not None:
                    busy = "an upload is converting"
            finally:
                db.close()
        if busy is None:
            return None
        if waited >= LOAD_PATIENCE_SECONDS or (deadline and time.time() + LOAD_WAIT_SECONDS > deadline):
            return f"{busy}; stopped (run again later)"
        if waited == 0:
            progress.add(f"waiting: {busy}")
        time.sleep(LOAD_WAIT_SECONDS)
        waited += LOAD_WAIT_SECONDS


def run(session_factory, Media, media_root: str, *, dry_run: bool = False,
        stamp_only: bool = False, limit: int | None = None,
        max_minutes: float | None = None, not_before_hour: int | None = None,
        sleep_seconds: float | None = None, retry_failed: bool = False,
        progress: Progress | None = None, load_fn=os.getloadavg) -> dict:
    """Run the backfill. Returns the summary (counts, stopped_because, log)."""
    progress = progress or PROGRESS
    sleep_seconds = SLEEP_SECONDS if sleep_seconds is None else sleep_seconds
    hour = policies.CLEANUP_NOT_BEFORE_HOUR if not_before_hour is None else not_before_hour
    # A dry run only reads, so it takes no lock and writes nothing at all.
    with (contextlib.nullcontext() if dry_run else single_flight(media_root)):
        progress.reset()
        with progress.lock:
            progress.running, progress.started_at = True, time.time()
            progress.options = {"dry_run": dry_run, "stamp_only": stamp_only, "limit": limit,
                                "max_minutes": max_minutes, "not_before_hour": hour,
                                "retry_failed": retry_failed}
        try:
            return _run(session_factory, Media, media_root, progress, dry_run, stamp_only,
                        limit, max_minutes, hour, sleep_seconds, retry_failed, load_fn)
        finally:
            with progress.lock:
                progress.running, progress.finished_at, progress.current = False, time.time(), None


def _run(session_factory, Media, media_root, progress, dry_run, stamp_only, limit,
         max_minutes, hour, sleep_seconds, retry_failed, load_fn) -> dict:
    if not dry_run and not policies.cleanup_window_open(hour=hour):
        progress.stopped_because = f"before {hour}:00 {policies.CLEANUP_TIMEZONE}; not started"
        progress.add(progress.stopped_because)
        return progress.snapshot()
    deadline = time.time() + max_minutes * 60 if max_minutes else None
    db = session_factory()
    try:
        items = [(m.id, m.duration or 0.0) for m in todo_query(db, Media, retry_failed).all()]
    finally:
        db.close()
    if limit:
        items = items[:limit]
    progress.total = len(items)
    progress.add(f"{'dry run: ' if dry_run else ''}{len(items)} video(s) to look at"
                 f"{' (stamp only)' if stamp_only else ''}")
    for mid, dur in items:
        if progress.stop_requested:
            progress.stopped_because = "stopped"
            break
        if deadline and time.time() >= deadline:
            progress.stopped_because = "time limit reached"
            break
        progress.current = f"media {mid}"
        if dry_run:
            _dry_one(session_factory, Media, mid, stamp_only, progress)
            continue
        # A long file that cannot finish before the deadline waits for the next run.
        if deadline and dur * 0.8 > deadline - time.time():
            progress.bump("deferred")
            progress.add(f"media {mid}: too long for the time left; left for the next run")
            continue
        why = _wait_for_quiet(session_factory, Media, progress, deadline, load_fn)
        if why:
            progress.stopped_because = why
            progress.add(why)
            break
        started = time.time()
        try:
            r = process_one(session_factory, Media, mid, stamp_only=stamp_only)
        except Exception as e:      # one bad file never stops the library
            log.exception("Backfill of media %s crashed", mid)
            r = _fail(session_factory, Media, mid, f"crashed: {e}")
        _record(progress, mid, r, time.time() - started)
        if r["result"] == "stop":
            progress.stopped_because = r["reason"]
            break
        if r["result"] not in ("skipped", "gone"):    # only real work needs the breather
            time.sleep(sleep_seconds)
    progress.current = None
    progress.add("done: " + ", ".join(f"{k} {v}" for k, v in sorted(progress.counts.items()))
                 + (f" (stopped: {progress.stopped_because})" if progress.stopped_because else ""))
    return progress.snapshot()


def _record(progress: Progress, mid: int, r: dict, secs: float):
    result = r["result"]
    progress.bump(result)
    if r.get("flagged"):
        progress.bump("flagged", r["flagged"])
    extra = r.get("reason") or "; ".join(r.get("changes") or []) or ""
    progress.add(f"media {mid}: {result}" + (f" ({extra})" if extra else "")
                 + (" [possible duplicate flagged]" if r.get("flagged") else "")
                 + f" in {secs:.0f}s")


def _dry_one(session_factory, Media, mid: int, stamp_only: bool, progress: Progress):
    db = session_factory()
    try:
        m = db.query(Media).filter(Media.id == mid).first()
        path, folder = (m.filepath, m.folder) if m else (None, None)
    finally:
        db.close()
    if not path or not os.path.isfile(path):
        progress.bump("would fail")
        progress.add(f"media {mid}: file is missing")
        return
    p = plan_file(path, folder)
    if p["action"] == "unreadable":
        progress.bump("would fail")
        progress.add(f"media {mid}: not readable ({p['reason']})")
    elif p["action"] == "stamp":
        progress.bump("would stamp")
        progress.add(f"media {mid}: would hash and stamp in place" + (f" ({p['note']})" if p["note"] else ""))
    elif stamp_only:
        progress.bump("would skip")
        progress.add(f"media {mid}: would skip (needs re-encode: {'; '.join(p['labels'])})")
    else:
        progress.bump("would replace")
        progress.add(f"media {mid}: would re-encode ({'; '.join(p['labels'])})")


# ---------------------------------------------------------------- undo
def rollback(session_factory, Media, ids: list[int] | None = None, dry_run: bool = False,
             keep_days: float | None = None) -> dict:
    """Undo the backfill for the given rows (default: every row it touched).

    A replaced file is put back: the row points at the kept original again, the stamp is
    cleared, and the new file becomes the "replaced" file (removed by the nightly cleanup
    after the keep time). A file stamped in place just loses its stamp, so it goes back
    to live encode. Nothing is deleted. Rows whose kept original is gone are listed and
    left as they are."""
    keep_days = C.KEEP_ORIGINALS_DAYS if keep_days is None else keep_days
    out = {"restored": 0, "unstamped": 0, "missing_original": [], "dry_run": dry_run}
    db = session_factory()
    try:
        q = db.query(Media).filter(Media.backfilled_at.isnot(None))
        if ids:
            q = q.filter(Media.id.in_(ids))
        for m in q.order_by(Media.id).all():
            if m.replaced_path:
                if not os.path.isfile(m.replaced_path):
                    out["missing_original"].append(m.id)
                    continue
                if dry_run:
                    out["restored"] += 1
                    continue
                new_path, m.filepath = m.filepath, m.replaced_path
                m.replaced_path = new_path
                m.replaced_expires = time.time() + keep_days * 86400 if keep_days > 0 else None
                try:
                    d = C.probe(m.filepath, "video")["duration"]
                    if d:
                        m.duration = d
                except (OSError, ValueError):
                    pass
                m.video_hash = m.source_hash
                out["restored"] += 1
            else:
                if dry_run:
                    out["unstamped"] += 1
                    continue
                out["unstamped"] += 1
            m.spec_stamp = m.outcome = m.changes = m.note = None
            m.backfilled_at = None
        if not dry_run:
            db.commit()
    finally:
        db.close()
    return out
