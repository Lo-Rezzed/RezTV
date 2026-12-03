"""Upload policies: filler length alignment and cleanup of expired originals.

* Filler length. Length is never a reason to reject or block an upload. In folders
  that match ALIGN_LENGTH_FOLDERS (default "*filler"), a clip that is within
  FIX_FRAMES (15) frames of a whole number of HLS segments is quietly padded (last
  picture repeated, sound padded) or trimmed to that length, so clips join cleanly
  and segments line up. A clip further off is left exactly as it is, and the admin
  list gets a soft note.
* Originals. An upload's original is kept KEEP_ORIGINALS_DAYS after it is normalized,
  then removed by sweep_originals(). The sweep only deletes files that sit under
  the media directory and are named like an upload original, and never the
  converted file.
"""
import logging
import os
import re
import time
from datetime import datetime
from fnmatch import fnmatch

from app.services import convert as C

log = logging.getLogger("reztv.policies")

FIX_FRAMES = 15
ALIGN_LENGTH_FOLDERS = [p.strip().lower() for p in
                        os.getenv("ALIGN_LENGTH_FOLDERS", "*filler").split(",") if p.strip()]
# Cleanup of expired originals never starts before this local hour (default 5 AM).
CLEANUP_NOT_BEFORE_HOUR = int(os.getenv("CLEANUP_NOT_BEFORE_HOUR", "5"))
CLEANUP_TIMEZONE = os.getenv("CLEANUP_TIMEZONE", "America/New_York")
_ORIGINAL_NAME = re.compile(r"^[0-9a-fA-F-]{36}\.original\.[A-Za-z0-9]+$")


# ---------------------------------------------------------------- length
def aligns_length(folder: str | None) -> bool:
    name = (folder or "").lower()
    return any(fnmatch(name, pat) for pat in ALIGN_LENGTH_FOLDERS)


def segment_frames() -> int:
    from app.services.hls import hls_time
    return hls_time() * C.FPS


def length_policy(frames: int, folder: str | None) -> dict:
    """What to do about a clip's length: {"target": frames or None, "note": text or None}.
    `target` is set only for the silent auto-fix (within FIX_FRAMES of a whole number
    of segments). `note` is the soft note for a clip further off. Never a reject."""
    if frames <= 0 or not aligns_length(folder):
        return {"target": None, "note": None}
    seg = segment_frames()
    nearest = max(1, round(frames / seg)) * seg
    diff = nearest - frames
    if diff == 0:
        return {"target": None, "note": None}
    if abs(diff) <= FIX_FRAMES:
        return {"target": nearest, "note": None}
    from app.services.hls import hls_time
    return {"target": None,
            "note": (f"Length {frames / C.FPS:.1f}s is not a whole number of {hls_time()}s "
                     f"segments (nearest {nearest / C.FPS:g}s); it plays as it is.")}


# ---------------------------------------------------------------- originals
def cleanup_window_open(now: datetime | None = None, hour: int | None = None) -> bool:
    """True once it is `hour` (default CLEANUP_NOT_BEFORE_HOUR) or later in CLEANUP_TIMEZONE."""
    try:
        from zoneinfo import ZoneInfo
        local = (now or datetime.now(ZoneInfo(CLEANUP_TIMEZONE))).astimezone(ZoneInfo(CLEANUP_TIMEZONE))
    except Exception:
        local = now or datetime.now()
    return local.hour >= (CLEANUP_NOT_BEFORE_HOUR if hour is None else hour)


def _safe_original(path: str, media_root: str, converted: str | None) -> bool:
    """Only a file under the media directory, named like an upload original, and
    not the converted file, may be removed."""
    real = os.path.realpath(path)
    root = os.path.realpath(media_root)
    if os.path.commonpath([real, root]) != root or real == root:
        return False
    if not _ORIGINAL_NAME.match(os.path.basename(real)):
        return False
    return not converted or real != os.path.realpath(converted)


def _safe_replaced(path: str, media_root: str, current: str | None) -> bool:
    """A file the backfill replaced: under the media directory, an .mp4, and not the
    file the row plays now."""
    real = os.path.realpath(path)
    root = os.path.realpath(media_root)
    if os.path.commonpath([real, root]) != root or real == root:
        return False
    if not real.lower().endswith(".mp4"):
        return False
    return not current or real != os.path.realpath(current)


def sweep_originals(session_factory, media_model, media_root: str,
                    now: float | None = None) -> dict:
    """Remove originals whose keep time has passed. Rows with no expiry (uploads from
    before this policy) are never touched."""
    now = time.time() if now is None else now
    out = {"checked": 0, "removed": 0, "skipped": 0}
    db = session_factory()
    try:
        rows = db.query(media_model).filter(
            media_model.original_expires.isnot(None), media_model.original_expires <= now,
            media_model.original_path.isnot(None), media_model.status == "ready").all()
        for m in rows:
            out["checked"] += 1
            path = m.original_path
            if os.path.lexists(path):
                if not _safe_original(path, media_root, m.filepath):
                    log.warning("Media %s: not removing %r (outside the originals directory)",
                                m.id, os.path.basename(path))
                    m.original_expires = None
                    out["skipped"] += 1
                    continue
                try:
                    os.remove(path)
                except OSError as e:
                    log.warning("Media %s: could not remove its original: %s", m.id, e)
                    out["skipped"] += 1
                    continue
            m.original_path, m.original_expires = None, None
            out["removed"] += 1
        # Files the library backfill replaced (kept for the same time as an original).
        rows = db.query(media_model).filter(
            media_model.replaced_expires.isnot(None), media_model.replaced_expires <= now,
            media_model.replaced_path.isnot(None), media_model.status == "ready").all()
        for m in rows:
            out["checked"] += 1
            path = m.replaced_path
            if os.path.lexists(path):
                in_use = db.query(media_model.id).filter(
                    media_model.filepath == path).first() is not None
                if in_use or not _safe_replaced(path, media_root, m.filepath):
                    log.warning("Media %s: not removing a replaced file (%s)", m.id,
                                "still in use" if in_use else "outside the media directory")
                    m.replaced_expires = None
                    out["skipped"] += 1
                    continue
                try:
                    os.remove(path)
                except OSError as e:
                    log.warning("Media %s: could not remove its replaced file: %s", m.id, e)
                    out["skipped"] += 1
                    continue
            m.replaced_path, m.replaced_expires = None, None
            out["removed"] += 1
        db.commit()
    finally:
        db.close()
    if out["removed"]:
        log.info("Expired originals removed: %s", out)
    return out
