from fastapi import FastAPI, UploadFile, File, Form, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import inspect, text, func
from pydantic import BaseModel, Field, field_validator
import json
import subprocess
import time
import threading
from collections import defaultdict, deque
from fastapi import Request
from typing import List
import os
import uuid
import re

import logging
from contextlib import asynccontextmanager
from app.services.hls import (start_playlist_stream, stop_playlist_stream, stop_all,
                              stream_status, read_log_tail, ENGINES, station_engine)
from app.core.database import SessionLocal

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("reztv")
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from urllib.parse import quote
import html as html_lib
from app.core.database import engine, Base, get_db
from app.models.media import Media
from app.models.playlist import Playlist
from app.models.playlist import (playlist_media, playlist_audio, CHANNEL_MODES, PlayHistory,
                                 DEFAULT_REPEAT_GAP_TRACKS, DEFAULT_REPEAT_GAP_MINUTES)
from app.models.settings import Settings
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi import status
import secrets

Base.metadata.create_all(bind=engine)

# Lightweight migration: older databases were created before media folders existed.
# Add the column in place so existing media keeps working (it lands in "Unsorted").
def _ensure_media_folder_column():
    columns = [c["name"] for c in inspect(engine).get_columns("media")]
    if "folder" not in columns:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE media ADD COLUMN folder VARCHAR NOT NULL DEFAULT 'Unsorted'"))

_ensure_media_folder_column()

def _ensure_playlist_running_column():
    columns = [c["name"] for c in inspect(engine).get_columns("playlists")]
    if "stream_running" not in columns:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE playlists ADD COLUMN stream_running BOOLEAN NOT NULL DEFAULT false"))

_ensure_playlist_running_column()

def _ensure_media_conversion_columns():
    # Media that existed before conversion was added is treated as ready, as it streamed before.
    columns = [c["name"] for c in inspect(engine).get_columns("media")]
    with engine.begin() as conn:
        if "status" not in columns:
            conn.execute(text("ALTER TABLE media ADD COLUMN status VARCHAR NOT NULL DEFAULT 'ready'"))
        if "error" not in columns:
            conn.execute(text("ALTER TABLE media ADD COLUMN error VARCHAR"))
        if "original_path" not in columns:
            conn.execute(text("ALTER TABLE media ADD COLUMN original_path VARCHAR"))

_ensure_media_conversion_columns()

def _ensure_channel_mode_columns():
    # Existing media is all video; existing channels keep working as "standard".
    # (The playlist_audio table is new, so create_all above already made it.)
    media_cols = [c["name"] for c in inspect(engine).get_columns("media")]
    playlist_cols = [c["name"] for c in inspect(engine).get_columns("playlists")]
    with engine.begin() as conn:
        if "kind" not in media_cols:
            conn.execute(text("ALTER TABLE media ADD COLUMN kind VARCHAR NOT NULL DEFAULT 'video'"))
        if "mode" not in playlist_cols:
            conn.execute(text("ALTER TABLE playlists ADD COLUMN mode VARCHAR NOT NULL DEFAULT 'standard'"))

_ensure_channel_mode_columns()

def _ensure_mixed_mode_columns():
    # Mixed mode settings. Existing channels get NULL / 30 and are unaffected.
    playlist_cols = [c["name"] for c in inspect(engine).get_columns("playlists")]
    with engine.begin() as conn:
        if "filler_folder" not in playlist_cols:
            conn.execute(text("ALTER TABLE playlists ADD COLUMN filler_folder VARCHAR"))
        if "filler_minutes" not in playlist_cols:
            conn.execute(text("ALTER TABLE playlists ADD COLUMN filler_minutes INTEGER NOT NULL DEFAULT 30"))

_ensure_mixed_mode_columns()

def _ensure_overlay_and_backup_columns():
    # On-screen info toggle (default on) and backup schedule (default off).
    playlist_cols = [c["name"] for c in inspect(engine).get_columns("playlists")]
    settings_cols = [c["name"] for c in inspect(engine).get_columns("settings")]
    with engine.begin() as conn:
        if "show_overlay" not in playlist_cols:
            conn.execute(text("ALTER TABLE playlists ADD COLUMN show_overlay BOOLEAN NOT NULL DEFAULT true"))
        if "backup_interval_hours" not in settings_cols:
            conn.execute(text("ALTER TABLE settings ADD COLUMN backup_interval_hours INTEGER NOT NULL DEFAULT 0"))
        if "backup_keep" not in settings_cols:
            conn.execute(text("ALTER TABLE settings ADD COLUMN backup_keep INTEGER NOT NULL DEFAULT 7"))
        if "backup_include_media" not in settings_cols:
            conn.execute(text("ALTER TABLE settings ADD COLUMN backup_include_media BOOLEAN NOT NULL DEFAULT true"))

_ensure_overlay_and_backup_columns()

def _ensure_audio_rotation_columns():
    # Audio round 2: enable/disable, measured durations, lyrics tag, folder playlists,
    # shuffle and repeat protection. Existing tracks stay enabled with their old
    # (unmeasured) durations, which a startup check re-measures. The play_history
    # table is new, so create_all above already made it.
    media_cols = [c["name"] for c in inspect(engine).get_columns("media")]
    playlist_cols = [c["name"] for c in inspect(engine).get_columns("playlists")]
    with engine.begin() as conn:
        if "enabled" not in media_cols:
            conn.execute(text("ALTER TABLE media ADD COLUMN enabled BOOLEAN NOT NULL DEFAULT true"))
        if "duration_source" not in media_cols:
            conn.execute(text("ALTER TABLE media ADD COLUMN duration_source VARCHAR"))
        if "vocals" not in media_cols:
            conn.execute(text("ALTER TABLE media ADD COLUMN vocals VARCHAR"))
        if "audio_folder" not in playlist_cols:
            conn.execute(text("ALTER TABLE playlists ADD COLUMN audio_folder VARCHAR"))
        if "audio_shuffle" not in playlist_cols:
            conn.execute(text("ALTER TABLE playlists ADD COLUMN audio_shuffle BOOLEAN NOT NULL DEFAULT false"))
        if "repeat_gap_tracks" not in playlist_cols:
            conn.execute(text("ALTER TABLE playlists ADD COLUMN repeat_gap_tracks INTEGER NOT NULL "
                              f"DEFAULT {DEFAULT_REPEAT_GAP_TRACKS}"))
        if "repeat_gap_minutes" not in playlist_cols:
            conn.execute(text("ALTER TABLE playlists ADD COLUMN repeat_gap_minutes INTEGER NOT NULL "
                              f"DEFAULT {DEFAULT_REPEAT_GAP_MINUTES}"))

_ensure_audio_rotation_columns()

def _ensure_ingest_columns():
    # Ingest normalizer: outcome, change list, picture hashes and the verified stamp.
    cols = [c["name"] for c in inspect(engine).get_columns("media")]
    with engine.begin() as conn:
        for name in ("outcome", "changes", "source_hash", "video_hash", "spec_stamp"):
            if name not in cols:
                conn.execute(text(f"ALTER TABLE media ADD COLUMN {name} VARCHAR"))

def _ensure_policy_columns():
    # Upload policies: duplicate flag, original keep time, soft note.
    cols = [c["name"] for c in inspect(engine).get_columns("media")]
    with engine.begin() as conn:
        if "duplicate_of" not in cols:
            conn.execute(text("ALTER TABLE media ADD COLUMN duplicate_of INTEGER"))
        if "duplicate_name" not in cols:
            conn.execute(text("ALTER TABLE media ADD COLUMN duplicate_name VARCHAR"))
        if "duplicate_ok" not in cols:
            conn.execute(text("ALTER TABLE media ADD COLUMN duplicate_ok BOOLEAN NOT NULL DEFAULT false"))
        if "original_expires" not in cols:
            conn.execute(text("ALTER TABLE media ADD COLUMN original_expires FLOAT"))
        if "note" not in cols:
            conn.execute(text("ALTER TABLE media ADD COLUMN note VARCHAR"))

def _ensure_backfill_columns():
    # Library backfill: when a file was stamped/replaced, the replaced file and its
    # keep time, and the reason a file was left alone.
    cols = [c["name"] for c in inspect(engine).get_columns("media")]
    with engine.begin() as conn:
        for name, kind in (("backfilled_at", "FLOAT"), ("replaced_path", "VARCHAR"),
                           ("replaced_expires", "FLOAT"), ("backfill_error", "VARCHAR")):
            if name not in cols:
                conn.execute(text(f"ALTER TABLE media ADD COLUMN {name} {kind}"))

def _ensure_engine_column():
    # Per-channel playout mode (auto|copy|encode); empty = the station default.
    cols = [c["name"] for c in inspect(engine).get_columns("playlists")]
    if "engine" not in cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE playlists ADD COLUMN engine VARCHAR"))

_ensure_ingest_columns()
_ensure_policy_columns()
_ensure_backfill_columns()
_ensure_engine_column()

from app.services.convert import (Converter, probe as probe_media, probe_streams,
                                  conform_plan, measure_duration)
from app.services.ingest import spec_stamp as ingest_spec_stamp, preview as ingest_preview
converter = Converter(SessionLocal, Media)

from datetime import datetime, timedelta, timezone  # noqa: E402

HISTORY_KEEP_DAYS = int(os.getenv("PLAY_HISTORY_DAYS", "90"))
HISTORY_RECENT_ROWS = 300   # plays handed to the rotation on each block/session


def _epoch(dt) -> float:
    if dt is None:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)   # SQLite drops the zone; we store UTC
    return dt.timestamp()


class HistoryRecorder:
    """Writes play_history rows for the stream supervisor (see services/playtrack.py)."""

    def started(self, playlist_id: int, song: dict, mode: str, started_at: float) -> int | None:
        mid = song.get("id")
        db = SessionLocal()
        try:
            row = PlayHistory(playlist_id=playlist_id,
                              media_id=mid if isinstance(mid, int) else None,
                              title=song.get("title"), mode=mode,
                              started_at=datetime.fromtimestamp(started_at, timezone.utc),
                              planned_seconds=song.get("duration"), outcome="playing")
            db.add(row)
            db.commit()
            return row.id
        finally:
            db.close()

    def finished(self, token: int, outcome: str, played_seconds: float, reason: str | None,
                 ended_at: float):
        db = SessionLocal()
        try:
            row = db.query(PlayHistory).filter(PlayHistory.id == token).first()
            if row:
                row.outcome, row.played_seconds, row.reason = outcome, played_seconds, reason
                row.ended_at = datetime.fromtimestamp(ended_at, timezone.utc)
                db.commit()
        finally:
            db.close()


history_recorder = HistoryRecorder()


def close_orphan_plays():
    """Plays still marked "playing" at startup were interrupted by a crash or
    restart of the server: mark them cut. Also drop history older than
    PLAY_HISTORY_DAYS."""
    db = SessionLocal()
    try:
        db.query(PlayHistory).filter(PlayHistory.outcome == "playing").update(
            {"outcome": "cut", "reason": "server restarted"}, synchronize_session=False)
        if HISTORY_KEEP_DAYS > 0:
            cutoff = datetime.now(timezone.utc) - timedelta(days=HISTORY_KEEP_DAYS)
            db.query(PlayHistory).filter(PlayHistory.started_at < cutoff).delete(
                synchronize_session=False)
        db.commit()
    finally:
        db.close()


def channel_music(db: Session, p: Playlist) -> list[Media]:
    """The tracks a channel plays, in list order: the folder playlist when one is
    set (every ready track in that folder, oldest first, so new uploads join
    automatically), otherwise the hand-made audio list. Disabled and unconverted
    tracks are left out."""
    if p.audio_folder:
        items = db.query(Media).filter(Media.folder == p.audio_folder,
                                       Media.kind == "audio").order_by(Media.id).all()
    else:
        items = [m for m in p.audio_items if m.kind == "audio"]
    return [m for m in items if m.status == "ready" and m.enabled is not False]


def playlist_files_loader(playlist_id: int):
    """Returns a function that reads the channel's current files from the DB.
    The stream supervisor calls it on every (re)start, with a fresh session."""
    def load() -> dict:
        db = SessionLocal()
        try:
            p = db.query(Playlist).filter(Playlist.id == playlist_id).first()
            if not p:
                return {"mode": "standard", "video": [], "audio": []}
            mode = p.mode or "standard"
            meta = lambda m: {"id": m.id, "title": m.title or m.original_filename,
                              "duration": m.duration}
            video_m = [m for m in p.media_items
                       if m.status == "ready" and (m.kind or "video") == "video"]
            audio_m = channel_music(db, p) if mode in ("separate_audio", "mixed") else []
            recent = []
            if audio_m:
                rows = db.query(PlayHistory.media_id, PlayHistory.started_at,
                                PlayHistory.outcome).filter(
                    PlayHistory.playlist_id == playlist_id).order_by(
                    PlayHistory.started_at.desc(), PlayHistory.id.desc()).limit(
                    HISTORY_RECENT_ROWS).all()
                recent = [{"media_id": r[0], "started_at": _epoch(r[1]), "outcome": r[2]}
                          for r in rows]
            filler_m = []
            if mode == "mixed" and p.filler_folder:
                filler_m = db.query(Media).filter(
                    Media.folder == p.filler_folder, Media.kind == "video",
                    Media.status == "ready").order_by(Media.id).all()
            current = ingest_spec_stamp()
            return {"mode": mode,
                    "engine": p.engine or "",
                    # Copy playout needs a file already verified against today's station spec.
                    "video_stamped": [bool(m.spec_stamp) and m.spec_stamp == current
                                      and os.path.isfile(m.filepath) for m in video_m],
                    "video": [m.filepath for m in video_m],
                    "audio": [m.filepath for m in audio_m],
                    "filler": [m.filepath for m in filler_m],
                    "video_meta": [meta(m) for m in video_m],
                    "audio_meta": [meta(m) for m in audio_m],
                    "filler_meta": [meta(m) for m in filler_m],
                    "overlay": p.show_overlay is not False,
                    "rotation": {"shuffle": bool(p.audio_shuffle),
                                 "gap_tracks": p.repeat_gap_tracks
                                 if p.repeat_gap_tracks is not None else DEFAULT_REPEAT_GAP_TRACKS,
                                 "gap_minutes": p.repeat_gap_minutes
                                 if p.repeat_gap_minutes is not None else DEFAULT_REPEAT_GAP_MINUTES},
                    "recent": recent,
                    "filler_seconds": (p.filler_minutes or 30) * 60}
        finally:
            db.close()
    return load


def start_channel(playlist_id: int) -> str:
    """Start (or restart) a channel's supervised stream with play-history recording."""
    return start_playlist_stream(playlist_id, playlist_files_loader(playlist_id),
                                 recorder=history_recorder)


def remeasure_durations(only_unmeasured: bool = True) -> dict:
    """Re-measure audio durations from the converted files on disk. By default only
    tracks whose duration was never measured (stored from upload metadata)."""
    db = SessionLocal()
    try:
        q = db.query(Media).filter(Media.kind == "audio", Media.status == "ready")
        if only_unmeasured:
            q = q.filter(Media.duration_source.is_(None))
        ids = [m.id for m in q.order_by(Media.id).all()]
    finally:
        db.close()
    result = {"checked": 0, "changed": 0, "missing": 0, "failed": 0}
    for mid in ids:
        db = SessionLocal()
        try:
            m = db.query(Media).filter(Media.id == mid).first()
            if not m:
                continue
            result["checked"] += 1
            if not m.filepath or not os.path.exists(m.filepath):
                result["missing"] += 1
                continue
            d = measure_duration(m.filepath, "audio")
            if not d:
                result["failed"] += 1
                continue
            if m.duration is None or abs((m.duration or 0) - d) > 0.05:
                log.info("Media %s duration %s -> %.3f s (measured)", mid, m.duration, d)
                result["changed"] += 1
            m.duration, m.duration_source = d, "measured"
            db.commit()
        finally:
            db.close()
    return result


def _startup_remeasure():
    try:
        r = remeasure_durations(only_unmeasured=True)
        if r["checked"]:
            log.info("Startup duration check: %s", r)
    except Exception:
        log.exception("Startup duration check failed")


def resume_streams():
    db = SessionLocal()
    try:
        ids = [p.id for p in db.query(Playlist).filter(Playlist.stream_running.is_(True)).all()]
    finally:
        db.close()
    for pid in ids:
        try:
            start_channel(pid)
            log.info("Resumed channel %s after startup", pid)
        except ValueError as e:
            log.warning("Channel %s marked running but could not resume: %s", pid, e)


@asynccontextmanager
async def lifespan(app):
    converter.start()
    close_orphan_plays()
    # Durations drive song scheduling: re-measure any stored from upload metadata
    # (a quick packet scan per track, in the background; channels use the new
    # numbers from their next song block).
    threading.Thread(target=_startup_remeasure, daemon=True, name="remeasure").start()
    resume_streams()
    backup_scheduler.start()
    yield
    backup_scheduler.stop()
    stop_all()  # stream_running flags stay set, so channels come back on next start

DEFAULT_FOLDER = "Unsorted"

def clean_folder_name(name: str | None) -> str:
    """Folder names are also used as directory names, so keep them simple and safe."""
    name = (name or "").strip()
    name = re.sub(r"[^A-Za-z0-9 _-]", "", name)
    name = re.sub(r"\s+", " ", name).strip()[:64]
    return name or DEFAULT_FOLDER

app = FastAPI(title="RezTV", version="0.1.0", lifespan=lifespan)
# auto_error=False: missing Basic must not send WWW-Authenticate, which triggers the browser popup.
security = HTTPBasic(auto_error=False)

ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD")
if not ADMIN_PASSWORD:
    raise RuntimeError("ADMIN_PASSWORD is not set. Put it in your .env file before starting RezTV.")

SESSION_SECRET = os.getenv("SESSION_SECRET")
if not SESSION_SECRET:
    raise RuntimeError("SESSION_SECRET is not set. Put it in your .env file before starting RezTV.")
SESSION_COOKIE = "reztv_session"
SESSION_MAX_AGE = 30 * 24 * 60 * 60  # 30 days
_session_signer = URLSafeTimedSerializer(SESSION_SECRET, salt="reztv-admin-session")

# Simple login rate limiting: too many failed logins from one IP locks it out for a while.
LOGIN_MAX_FAILURES = int(os.getenv("LOGIN_MAX_FAILURES", "5"))
LOGIN_WINDOW_SECONDS = int(os.getenv("LOGIN_WINDOW_SECONDS", "900"))
_failed_logins: dict[str, deque] = defaultdict(deque)
_failed_lock = threading.Lock()

def _client_ip(request: Request) -> str:
    # Behind nginx the real address arrives in X-Real-IP / X-Forwarded-For.
    # Port 8000 is bound to 127.0.0.1 so only nginx can set these.
    fwd = request.headers.get("x-real-ip") or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    return fwd or (request.client.host if request.client else "unknown")

def _lockout_status(ip: str) -> tuple[bool, int]:
    """Return (is_locked, retry_after_seconds). Drops failures outside the window."""
    now = time.monotonic()
    with _failed_lock:
        q = _failed_logins[ip]
        while q and now - q[0] > LOGIN_WINDOW_SECONDS:
            q.popleft()
        if len(q) >= LOGIN_MAX_FAILURES:
            return True, int(LOGIN_WINDOW_SECONDS - (now - q[0])) + 1
    return False, 0

def _record_failed_login(ip: str) -> None:
    with _failed_lock:
        _failed_logins[ip].append(time.monotonic())

def _clear_failed_logins(ip: str) -> None:
    with _failed_lock:
        _failed_logins.pop(ip, None)

def _raise_if_locked(ip: str) -> None:
    locked, retry_after = _lockout_status(ip)
    if locked:
        raise HTTPException(status_code=429, detail="Too many failed logins. Try again later.",
                            headers={"Retry-After": str(retry_after)})

def _check_password(username: str, password: str) -> bool:
    # compare_digest is constant-time; both sides must be strings of any length.
    ok_user = secrets.compare_digest(username, ADMIN_USERNAME)
    ok_pass = secrets.compare_digest(password, ADMIN_PASSWORD)
    return ok_user and ok_pass

def _issue_session_token(username: str) -> str:
    return _session_signer.dumps({"u": username})

def _user_from_session_cookie(request: Request) -> str | None:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    try:
        data = _session_signer.loads(token, max_age=SESSION_MAX_AGE)
    except (BadSignature, SignatureExpired, Exception):
        return None
    if not isinstance(data, dict):
        return None
    username = data.get("u")
    if not isinstance(username, str) or not secrets.compare_digest(username, ADMIN_USERNAME):
        return None
    return username

def _set_session_cookie(response: Response, username: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE,
        value=_issue_session_token(username),
        max_age=SESSION_MAX_AGE,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )

def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(
        key=SESSION_COOKIE,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )

def _safe_next(next_url: str | None) -> str:
    """Only allow same-origin relative paths, to prevent open redirects."""
    if not next_url:
        return "/admin"
    next_url = next_url.strip()
    if (next_url.startswith("/") and not next_url.startswith("//")
            and "\\" not in next_url and ":" not in next_url
            and "\n" not in next_url and "\r" not in next_url):
        return next_url
    return "/admin"

def verify_admin(request: Request, credentials: HTTPBasicCredentials | None = Depends(security)):
    """Accept a valid session cookie or HTTP Basic credentials.

    Missing auth on API routes returns 401 without WWW-Authenticate, so browsers
    never show the Basic-auth popup. The /admin HTML page redirects to /login instead.
    """
    ip = _client_ip(request)
    _raise_if_locked(ip)

    user = _user_from_session_cookie(request)
    if user:
        return user

    if credentials is not None:
        if _check_password(credentials.username, credentials.password):
            _clear_failed_logins(ip)
            return credentials.username
        _record_failed_login(ip)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
        )

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated",
    )

app.mount("/static", StaticFiles(directory="app/static"), name="static")

MEDIA_PATH = os.getenv("MEDIA_PATH", "/app/media")
HLS_PATH = os.getenv("HLS_PATH", "/app/hls")

# Create folders before mounting: StaticFiles refuses to start if the directory is missing.
os.makedirs(MEDIA_PATH, exist_ok=True)
os.makedirs(HLS_PATH, exist_ok=True)

app.mount("/hls", StaticFiles(directory=HLS_PATH), name="hls")

MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_MB", "2048")) * 1024 * 1024
VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".gif"}
AUDIO_EXTENSIONS = {".mp3", ".m4a", ".aac", ".flac", ".wav", ".ogg"}
ALLOWED_EXTENSIONS = VIDEO_EXTENSIONS | AUDIO_EXTENSIONS
CHUNK_SIZE = 1024 * 1024

def _clean_text(v: str) -> str:
    v = re.sub(r"[\x00-\x1f\x7f]", "", v).strip()
    if not v:
        raise ValueError("must not be empty")
    return v

def _check_engine(v):
    if v is not None and v != "" and v not in ENGINES:
        raise ValueError(f"engine must be one of: {', '.join(ENGINES)} (or empty for the station default)")
    return v

def _check_mode(v):
    if v is not None and v not in CHANNEL_MODES:
        raise ValueError(f"mode must be one of: {', '.join(CHANNEL_MODES)}")
    return v

class PlaylistCreate(BaseModel):
    name: str = Field(max_length=100)
    description: str | None = Field(default=None, max_length=500)
    mode: str = "standard"
    filler_folder: str | None = Field(default=None, max_length=100)
    filler_minutes: int = Field(default=30, ge=1, le=720)
    show_overlay: bool = True
    audio_folder: str | None = Field(default=None, max_length=100)
    audio_shuffle: bool = False
    repeat_gap_tracks: int = Field(default=DEFAULT_REPEAT_GAP_TRACKS, ge=0, le=1000)
    repeat_gap_minutes: int = Field(default=DEFAULT_REPEAT_GAP_MINUTES, ge=0, le=7 * 24 * 60)
    engine: str | None = None
    @field_validator("engine")
    @classmethod
    def _engine(cls, v):
        return _check_engine(v)
    @field_validator("mode")
    @classmethod
    def _mode(cls, v):
        return _check_mode(v)
    @field_validator("name")
    @classmethod
    def _name(cls, v):
        return _clean_text(v)
class PlaylistUpdate(BaseModel):
    model_config = {"extra": "forbid"}
    name: str | None = Field(default=None, max_length=100)
    description: str | None = Field(default=None, max_length=500)
    mode: str | None = None
    filler_folder: str | None = Field(default=None, max_length=100)
    filler_minutes: int | None = Field(default=None, ge=1, le=720)
    show_overlay: bool | None = None
    audio_folder: str | None = Field(default=None, max_length=100)   # "" = use the list
    audio_shuffle: bool | None = None
    repeat_gap_tracks: int | None = Field(default=None, ge=0, le=1000)
    repeat_gap_minutes: int | None = Field(default=None, ge=0, le=7 * 24 * 60)
    engine: str | None = None   # "" = use the station default
    @field_validator("engine")
    @classmethod
    def _engine(cls, v):
        return _check_engine(v)
    @field_validator("mode")
    @classmethod
    def _mode(cls, v):
        return _check_mode(v)
    @field_validator("name")
    @classmethod
    def _name(cls, v):
        return None if v is None else _clean_text(v)
class SettingsUpdate(BaseModel):
    model_config = {"extra": "forbid"}
    station_name: str | None = Field(default=None, max_length=100)
    @field_validator("station_name")
    @classmethod
    def _sn(cls, v):
        return None if v is None else _clean_text(v)

def media_public(m: Media) -> dict:
    # Never expose server file paths or stored filenames.
    return {"id": m.id, "title": m.title or m.original_filename,
            "original_filename": m.original_filename, "folder": m.folder,
            "kind": m.kind or "video", "duration": m.duration, "status": m.status, "error": m.error,
            "has_original": bool(m.original_path), "created_at": m.created_at,
            "enabled": m.enabled is not False, "duration_measured": m.duration_source == "measured",
            "vocals": m.vocals, "outcome": m.outcome,
            "changes": json.loads(m.changes) if m.changes else [],
            "verified": bool(m.spec_stamp) and m.spec_stamp == ingest_spec_stamp(),
            "duplicate": ({"of": m.duplicate_of, "name": m.duplicate_name}
                          if m.duplicate_of and not m.duplicate_ok else None),
            "note": m.note, "original_expires": m.original_expires}

def playlist_public(p: Playlist) -> dict:
    return {"id": p.id, "name": p.name, "description": p.description,
            "mode": p.mode or "standard", "filler_folder": p.filler_folder,
            "filler_minutes": p.filler_minutes or 30,
            "show_overlay": p.show_overlay is not False, "created_at": p.created_at,
            "audio_folder": p.audio_folder, "audio_shuffle": bool(p.audio_shuffle),
            "repeat_gap_tracks": p.repeat_gap_tracks if p.repeat_gap_tracks is not None
            else DEFAULT_REPEAT_GAP_TRACKS,
            "repeat_gap_minutes": p.repeat_gap_minutes if p.repeat_gap_minutes is not None
            else DEFAULT_REPEAT_GAP_MINUTES,
            "engine": p.engine or None, "engine_effective": p.engine or station_engine()}

class ReorderRequest(BaseModel):
    media_ids: List[int]
VOCALS_TAGS = ("vocals", "instrumental")

class MediaUpdate(BaseModel):
    folder: str | None = None
    title: str | None = None
    enabled: bool | None = None
    vocals: str | None = None   # "vocals", "instrumental", or "" to clear the tag
    @field_validator("vocals")
    @classmethod
    def _vocals(cls, v):
        if v is not None and v != "" and v not in VOCALS_TAGS:
            raise ValueError("vocals must be vocals, instrumental or empty")
        return v
class FolderRequest(BaseModel):
    folder: str
class DuplicateCheck(BaseModel):
    folder: str = ""
    filenames: List[str] = Field(default_factory=list, max_length=1000)

def next_position(db: Session, playlist_id: int, table=playlist_media) -> int:
    current = db.query(func.max(table.c.position)).filter(
        table.c.playlist_id == playlist_id
    ).scalar()
    return 0 if current is None else current + 1

def append_to_playlist(db: Session, playlist_id: int, media_id: int, table=playlist_media) -> bool:
    """Add media to the end of a channel's video list (or audio list when
    table=playlist_audio). Returns False if it was already there."""
    exists = db.execute(
        table.select().where(
            (table.c.playlist_id == playlist_id) & (table.c.media_id == media_id)
        )
    ).first()
    if exists:
        return False
    db.execute(
        table.insert().values(
            playlist_id=playlist_id,
            media_id=media_id,
            position=next_position(db, playlist_id, table)
        )
    )
    return True

def reorder_list(db: Session, playlist_id: int, media_ids: list[int], table, what: str):
    """Only reorder what is already on the list; never add or drop items here."""
    current = {r[0] for r in db.execute(
        table.select().with_only_columns(table.c.media_id)
        .where(table.c.playlist_id == playlist_id))}
    if len(media_ids) != len(set(media_ids)) or set(media_ids) != current:
        raise HTTPException(status_code=400,
                            detail=f"Reorder list must contain exactly the channel's current {what}")
    # One transaction: delete + re-insert succeed together or not at all.
    try:
        db.execute(table.delete().where(table.c.playlist_id == playlist_id))
        if media_ids:
            db.execute(table.insert(), [
                {"playlist_id": playlist_id, "media_id": mid, "position": pos}
                for pos, mid in enumerate(media_ids)])
        db.commit()
    except Exception:
        db.rollback()
        log.exception("Reorder failed for channel %s; rolled back", playlist_id)
        raise HTTPException(status_code=500, detail="Reorder failed; order unchanged")

def restart_if_running(db: Session, playlist: Playlist):
    """Apply a mode change to a channel that is on air."""
    if playlist.stream_running:
        try:
            start_channel(playlist.id)
        except ValueError as e:
            # Not enough media for the new mode yet; stop rather than keep the old mix.
            stop_playlist_stream(playlist.id)
            playlist.stream_running = False
            db.commit()
            log.warning("Channel %s stopped after mode change: %s", playlist.id, e)

@app.get("/")
async def root():
    return FileResponse("app/static/landing.html")

@app.get("/health")
async def health():
    return {"status": "ok"}

def _login_page(error: str | None = None, next_url: str = "/admin", retry_after: int | None = None) -> HTMLResponse:
    path = os.path.join(os.path.dirname(__file__), "static", "login.html")
    with open(path, encoding="utf-8") as fh:
        html = fh.read()
    if error:
        msg = error
        if retry_after is not None:
            minutes = max(1, (retry_after + 59) // 60)
            msg = f"{error} Try again in about {minutes} minute{'s' if minutes != 1 else ''}."
        banner = f'<p class="error">{msg}</p>'
    else:
        banner = ""
    html = html.replace("<!--ERROR-->", banner)
    html = html.replace("{{NEXT}}", html_lib.escape(next_url, quote=True))
    status_code = 429 if retry_after is not None else 200
    headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
    return HTMLResponse(html, status_code=status_code, headers=headers)

@app.get("/login")
async def login_page(request: Request, next: str = "/admin"):
    next_url = _safe_next(next)
    if _user_from_session_cookie(request):
        return RedirectResponse(next_url, status_code=303)
    ip = _client_ip(request)
    locked, retry_after = _lockout_status(ip)
    if locked:
        return _login_page("Too many failed logins.", next_url, retry_after)
    return _login_page(None, next_url)

@app.post("/login")
async def login_submit(request: Request, username: str = Form(""), password: str = Form(""),
                       next: str = Form("/admin")):
    next_url = _safe_next(next)
    ip = _client_ip(request)
    locked, retry_after = _lockout_status(ip)
    if locked:
        return _login_page("Too many failed logins.", next_url, retry_after)
    if _check_password(username, password):
        _clear_failed_logins(ip)
        response = RedirectResponse(next_url, status_code=303)
        _set_session_cookie(response, ADMIN_USERNAME)
        return response
    _record_failed_login(ip)
    locked, retry_after = _lockout_status(ip)
    if locked:
        return _login_page("Too many failed logins.", next_url, retry_after)
    return _login_page("Incorrect username or password.", next_url)

@app.api_route("/logout", methods=["GET", "POST"])
async def logout():
    response = RedirectResponse("/login", status_code=303)
    _clear_session_cookie(response)
    return response

@app.get("/admin")
async def admin_page(request: Request, credentials: HTTPBasicCredentials | None = Depends(security)):
    # Redirect browsers to the login form instead of a 401 (which could prompt a popup).
    # Basic still works here so a script can fetch the page if it needs to.
    ip = _client_ip(request)
    locked, retry_after = _lockout_status(ip)
    if locked:
        raise HTTPException(status_code=429, detail="Too many failed logins. Try again later.",
                            headers={"Retry-After": str(retry_after)})
    if _user_from_session_cookie(request):
        return FileResponse("app/static/index.html")
    if credentials is not None:
        if _check_password(credentials.username, credentials.password):
            _clear_failed_logins(ip)
            return FileResponse("app/static/index.html")
        _record_failed_login(ip)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="Incorrect username or password")
    next_url = quote(_safe_next(request.url.path), safe="/")
    return RedirectResponse(f"/login?next={next_url}", status_code=303)

@app.post("/upload")
async def upload_video(
    file: UploadFile = File(...),
    folder: str = Form(""),
    db: Session = Depends(get_db),
    username: str = Depends(verify_admin)
):
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Only MP4, MOV, MKV, WebM and GIF video files, "
                            "or MP3, M4A, AAC, FLAC, WAV and OGG audio files are allowed")
    kind = "audio" if ext in AUDIO_EXTENSIONS else "video"
    file_id = str(uuid.uuid4())
    unique_name = f"{file_id}.mka" if kind == "audio" else f"{file_id}.mp4"  # converted station file
    upload_name = f"{file_id}.original{ext}"    # as uploaded; removed after conversion unless kept
    folder_name = clean_folder_name(folder)
    folder_dir = os.path.join(MEDIA_PATH, folder_name)
    os.makedirs(folder_dir, exist_ok=True)
    file_location = os.path.join(folder_dir, upload_name)
    converted_location = os.path.join(folder_dir, unique_name)

    written = 0
    try:
        with open(file_location, "wb") as buffer:
            while chunk := await file.read(CHUNK_SIZE):
                written += len(chunk)
                if written > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail=f"File is larger than {MAX_UPLOAD_BYTES // (1024*1024)} MB")
                buffer.write(chunk)
        duration = probe_media(file_location, kind)["duration"]
    except ValueError as e:
        os.remove(file_location)
        raise HTTPException(status_code=400, detail=f"Rejected: {e}")
    except BaseException:
        if os.path.exists(file_location):
            os.remove(file_location)
        raise

    conform = None
    if kind == "video":
        # Same decision the converter makes; reported so the admin page can warn
        # about files that did not match the station spec and will be re-encoded.
        # The preview is best-effort and time-budgeted: a timeout or crash must
        # not 500 the request, delete the upload, or skip the convert queue.
        try:
            conform = ingest_preview(file_location)
        except Exception:
            log.warning("Upload preview failed for %s; file still queued",
                        file.filename, exc_info=True)
            conform = None

    media = Media(
        filename=unique_name,
        original_filename=file.filename,
        title=file.filename,
        filepath=converted_location,
        original_path=file_location,
        folder=folder_name,
        kind=kind,
        duration=duration,
        status="pending",
    )
    db.add(media)
    db.commit()
    db.refresh(media)
    converter.enqueue(media.id)

    return {
        "id": media.id,
        "filename": media.original_filename,
        "folder": media.folder,
        "kind": media.kind,
        "status": media.status,
        "duration": media.duration,
        "conform": conform,
    }

@app.post("/media/{media_id}/convert")
async def reconvert_media(media_id: int, db: Session = Depends(get_db),
                          username: str = Depends(verify_admin)):
    """Retry a failed conversion (the original upload is kept until conversion succeeds)."""
    media = db.query(Media).filter(Media.id == media_id).first()
    if not media:
        raise HTTPException(status_code=404, detail="Media not found")
    if media.status in ("pending", "converting"):
        raise HTTPException(status_code=409, detail="Already converting")
    if not media.original_path or not os.path.exists(media.original_path):
        raise HTTPException(status_code=400, detail="Original upload is not available to convert again")
    media.status, media.error = "pending", None
    media.outcome = media.changes = media.spec_stamp = media.note = None
    media.duplicate_of = media.duplicate_name = None
    media.duplicate_ok = False
    db.commit()
    converter.enqueue(media.id)
    return media_public(media)

@app.post("/media/{media_id}/keep")
async def keep_duplicate(media_id: int, db: Session = Depends(get_db),
                         username: str = Depends(verify_admin)):
    """"Keep anyway": the admin has seen the possible-duplicate flag and wants the video."""
    media = db.query(Media).filter(Media.id == media_id).first()
    if not media:
        raise HTTPException(status_code=404, detail="Media not found")
    if not media.duplicate_of:
        raise HTTPException(status_code=400, detail="This video is not flagged as a duplicate")
    media.duplicate_ok = True
    db.commit()
    log.info("Media %s kept by %s although it matches media %s", media.id, username, media.duplicate_of)
    return media_public(media)

MEDIA_SORTS = ("oldest", "newest", "title")
MEDIA_KINDS = ("video", "audio")
VOCALS_FILTERS = ("vocals", "instrumental", "untagged")

def _like_escape(v: str) -> str:
    return v.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

@app.get("/media")
async def list_media(folder: str | None = None, page: int | None = None,
                     page_size: int = 25, q: str | None = None, sort: str = "oldest",
                     kind: str | None = None, vocals: str | None = None,
                     enabled: bool | None = None,
                     db: Session = Depends(get_db),
                     username: str = Depends(verify_admin)):
    """Without `page`: the full list (as before). With `page` (1-based):
    {"items", "total", "page", "pages", "page_size"}.
    `q` filters by file name or title (case-insensitive, anywhere in the name);
    `sort` is "oldest" (by ID, the default), "newest" (highest ID first) or "title";
    `kind` is "video" or "audio"; `vocals` is "vocals", "instrumental" or
    "untagged"; `enabled` true/false filters on enabled tracks."""
    if sort not in MEDIA_SORTS:
        raise HTTPException(status_code=400, detail="sort must be oldest, newest or title")
    if kind and kind not in MEDIA_KINDS:
        raise HTTPException(status_code=400, detail="kind must be video or audio")
    if vocals and vocals not in VOCALS_FILTERS:
        raise HTTPException(status_code=400, detail="vocals must be vocals, instrumental or untagged")
    query = db.query(Media)
    if folder:
        query = query.filter(Media.folder == clean_folder_name(folder))
    if kind == "video":
        query = query.filter((Media.kind == "video") | Media.kind.is_(None))
    elif kind == "audio":
        query = query.filter(Media.kind == "audio")
    if vocals == "untagged":
        query = query.filter(Media.vocals.is_(None))
    elif vocals:
        query = query.filter(Media.vocals == vocals)
    if enabled is True:
        query = query.filter(Media.enabled.isnot(False))
    elif enabled is False:
        query = query.filter(Media.enabled.is_(False))
    q = (q or "").strip()[:200]
    if q:
        pattern = f"%{_like_escape(q)}%"
        query = query.filter(Media.original_filename.ilike(pattern, escape="\\")
                             | Media.title.ilike(pattern, escape="\\"))
    if sort == "title":
        query = query.order_by(func.lower(func.coalesce(Media.title, Media.original_filename)),
                               Media.id)
    else:
        query = query.order_by(Media.id.desc() if sort == "newest" else Media.id)
    if page is None:
        return [media_public(m) for m in query.all()]
    page_size = max(1, min(page_size, 200))
    total = query.count()
    pages = max(1, -(-total // page_size))
    page = max(1, min(page, pages))
    items = query.offset((page - 1) * page_size).limit(page_size).all()
    return {"items": [media_public(m) for m in items], "total": total, "page": page,
            "pages": pages, "page_size": page_size}

def _empty_folder_dirs() -> set[str]:
    """Folders made with "Create folder" (or emptied) exist only as a directory
    under MEDIA_PATH. Only names that are valid folder names count."""
    try:
        names = os.listdir(MEDIA_PATH)
    except OSError:
        return set()
    return {n for n in names if os.path.isdir(os.path.join(MEDIA_PATH, n))
            and clean_folder_name(n) == n}

@app.get("/media/folders")
async def list_folders(db: Session = Depends(get_db), username: str = Depends(verify_admin)):
    counts = dict(db.query(Media.folder, func.count(Media.id)).group_by(Media.folder).all())
    busy = dict(db.query(Media.folder, func.count(Media.id)).filter(
        Media.status.in_(("pending", "converting"))).group_by(Media.folder).all())
    names = sorted(set(counts) | _empty_folder_dirs(), key=lambda n: n.lower())
    return [{"name": n, "count": counts.get(n, 0), "converting": busy.get(n, 0)} for n in names]

@app.post("/media/folders")
async def create_folder(data: FolderRequest, username: str = Depends(verify_admin)):
    """Create an empty media folder (a directory under MEDIA_PATH), so it shows in
    the folder pickers before anything is uploaded to it."""
    if not data.folder.strip() or clean_folder_name(data.folder) != re.sub(r"\s+", " ", data.folder.strip()):
        raise HTTPException(status_code=400, detail="Folder names can use letters, numbers, spaces, - and _ "
                            "(up to 64 characters)")
    name = clean_folder_name(data.folder)
    path = os.path.join(MEDIA_PATH, name)
    existed = os.path.isdir(path)
    os.makedirs(path, exist_ok=True)
    return {"name": name, "created": not existed}

def find_duplicates(db: Session, folder: str, filenames: list[str]) -> list[dict]:
    """Uploads whose file name (case-insensitive) is already in `folder`."""
    wanted = {f.strip().lower(): f for f in filenames if f and f.strip()}
    if not wanted:
        return []
    rows = db.query(Media.id, Media.original_filename).filter(
        Media.folder == folder,
        func.lower(Media.original_filename).in_(list(wanted))).order_by(Media.id).all()
    found: dict[str, list[int]] = {}
    for mid, name in rows:
        found.setdefault(name.lower(), []).append(mid)
    return [{"filename": wanted[k], "ids": found[k]} for k in wanted if k in found]

@app.post("/media/duplicates")
async def check_duplicates(data: DuplicateCheck, db: Session = Depends(get_db),
                           username: str = Depends(verify_admin)):
    """Before uploading: which of these file names already exist in the target folder."""
    folder = clean_folder_name(data.folder)
    return {"folder": folder, "duplicates": find_duplicates(db, folder, data.filenames)}

@app.put("/media/{media_id}")
async def update_media(
    media_id: int,
    data: MediaUpdate,
    db: Session = Depends(get_db),
    username: str = Depends(verify_admin)
):
    # Moving only changes the folder label. The file stays where it is on disk,
    # so channels that are streaming it keep working.
    media = db.query(Media).filter(Media.id == media_id).first()
    if not media:
        raise HTTPException(status_code=404, detail="Media not found")
    if data.folder is not None:
        media.folder = clean_folder_name(data.folder)
    if data.title is not None and data.title.strip():
        media.title = data.title.strip()
    if data.enabled is not None:
        # Disabled tracks stay in the library and on channel lists but are skipped
        # in rotation from the next song block.
        media.enabled = data.enabled
    if data.vocals is not None:
        media.vocals = data.vocals or None
    db.commit()
    db.refresh(media)
    return media_public(media)

@app.post("/playlists")
async def create_playlist(
    playlist: PlaylistCreate,
    db: Session = Depends(get_db),
    username: str = Depends(verify_admin)
):
    db_playlist = Playlist(name=playlist.name, description=playlist.description, mode=playlist.mode,
                           filler_folder=clean_folder_name(playlist.filler_folder)
                           if playlist.filler_folder else None,
                           filler_minutes=playlist.filler_minutes,
                           show_overlay=playlist.show_overlay,
                           audio_folder=clean_folder_name(playlist.audio_folder)
                           if playlist.audio_folder and playlist.audio_folder.strip() else None,
                           audio_shuffle=playlist.audio_shuffle,
                           repeat_gap_tracks=playlist.repeat_gap_tracks,
                           repeat_gap_minutes=playlist.repeat_gap_minutes,
                           engine=playlist.engine or None)
    db.add(db_playlist)
    db.commit()
    db.refresh(db_playlist)
    return playlist_public(db_playlist)

@app.get("/playlists")
async def list_playlists(db: Session = Depends(get_db)):
    return [playlist_public(p) for p in db.query(Playlist).order_by(Playlist.id).all()]
@app.post("/playlists/{playlist_id}/media/{media_id}")
async def add_media_to_playlist(
    playlist_id: int,
    media_id: int,
    db: Session = Depends(get_db),
    username: str = Depends(verify_admin)
):
    playlist = db.query(Playlist).filter(Playlist.id == playlist_id).first()
    media = db.query(Media).filter(Media.id == media_id).first()

    if not playlist or not media:
        raise HTTPException(status_code=404, detail="Playlist or Media not found")
    if (media.kind or "video") != "video":
        raise HTTPException(status_code=400, detail="That is an audio track. Add it to a separate-audio "
                            "channel's audio playlist instead.")
    if media.status != "ready":
        raise HTTPException(status_code=409, detail=f"This video is not ready yet (status: {media.status})")

    append_to_playlist(db, playlist_id, media_id)
    db.commit()

    return {"status": "added", "playlist_id": playlist_id, "media_id": media_id}

@app.delete("/playlists/{playlist_id}/media/{media_id}")
async def remove_media_from_playlist(
    playlist_id: int,
    media_id: int,
    db: Session = Depends(get_db),
    username: str = Depends(verify_admin)
):
    # Takes the video off this channel only. The file stays in the media library.
    result = db.execute(
        playlist_media.delete().where(
            (playlist_media.c.playlist_id == playlist_id) & (playlist_media.c.media_id == media_id)
        )
    )
    db.commit()
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="That video is not in this channel")
    return {"status": "removed", "playlist_id": playlist_id, "media_id": media_id}

@app.post("/playlists/{playlist_id}/folder")
async def add_folder_to_playlist(
    playlist_id: int,
    data: FolderRequest,
    db: Session = Depends(get_db),
    username: str = Depends(verify_admin)
):
    playlist = db.query(Playlist).filter(Playlist.id == playlist_id).first()
    if not playlist:
        raise HTTPException(status_code=404, detail="Playlist not found")
    folder_name = clean_folder_name(data.folder)
    all_items = db.query(Media).filter(Media.folder == folder_name,
                                       Media.kind == "video").order_by(Media.id).all()
    if not all_items:
        raise HTTPException(status_code=404, detail="Folder has no videos or does not exist")
    media_items = [m for m in all_items if m.status == "ready"]
    added = [m.id for m in media_items if append_to_playlist(db, playlist_id, m.id)]
    db.commit()
    return {"status": "added", "playlist_id": playlist_id, "folder": folder_name, "added": added,
            "skipped": len(media_items) - len(added),
            "not_ready": len(all_items) - len(media_items)}

@app.get("/playlists/{playlist_id}")
async def get_playlist(playlist_id: int, db: Session = Depends(get_db)):
    playlist = db.query(Playlist).filter(Playlist.id == playlist_id).first()
    if not playlist:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return playlist_public(playlist)

@app.get("/channel/{channel_id}")
async def channel_page(channel_id: int):
    return FileResponse("app/static/player.html")

@app.post("/playlists/{playlist_id}/start")
async def start_stream(
    playlist_id: int,
    db: Session = Depends(get_db),
    username: str = Depends(verify_admin)
):
    playlist = db.query(Playlist).filter(Playlist.id == playlist_id).first()
    if not playlist:
        raise HTTPException(status_code=404, detail="Playlist not found")

    try:
        start_channel(playlist_id)
        playlist.stream_running = True
        db.commit()
        return {
            "status": "started",
            "playlist_id": playlist_id,
            "stream_url": f"/hls/playlist_{playlist_id}/index.m3u8"
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except OSError as e:
        log.exception("Could not start channel %s", playlist_id)
        raise HTTPException(status_code=500, detail=f"Could not start stream: {e}")

@app.post("/playlists/{playlist_id}/stop")
async def stop_stream(
    playlist_id: int,
    db: Session = Depends(get_db),
    username: str = Depends(verify_admin)
):
    stop_playlist_stream(playlist_id)
    playlist = db.query(Playlist).filter(Playlist.id == playlist_id).first()
    if playlist:
        playlist.stream_running = False
        db.commit()
    return {"status": "stopped", "playlist_id": playlist_id}


@app.get("/playlists/{playlist_id}/status")
async def get_stream_status(playlist_id: int, lines: int = 50,
                            db: Session = Depends(get_db),
                            username: str = Depends(verify_admin)):
    playlist = db.query(Playlist).filter(Playlist.id == playlist_id).first()
    if not playlist:
        raise HTTPException(status_code=404, detail="Playlist not found")
    lines = max(1, min(lines, 500))
    return {"playlist_id": playlist_id, "should_run": bool(playlist.stream_running),
            **stream_status(playlist_id), "log": read_log_tail(playlist_id, lines)}

@app.delete("/media/{media_id}")
async def delete_media(
    media_id: int,
    db: Session = Depends(get_db),
    username: str = Depends(verify_admin)
):
    media = db.query(Media).filter(Media.id == media_id).first()
    if not media:
        raise HTTPException(status_code=404, detail="Media not found")

    # Delete the converted file, any kept original, and any file the backfill replaced
    for path in (media.filepath, media.original_path, media.replaced_path):
        try:
            if path and os.path.exists(path):
                os.remove(path)
        except OSError as e:
            log.warning("Error deleting file %s: %s", path, e)

    db.execute(playlist_media.delete().where(playlist_media.c.media_id == media_id))
    db.execute(playlist_audio.delete().where(playlist_audio.c.media_id == media_id))
    # Videos flagged as copies of this one no longer have anything to point at.
    db.query(Media).filter(Media.duplicate_of == media_id).update(
        {Media.duplicate_of: None, Media.duplicate_name: None}, synchronize_session=False)
    db.delete(media)
    db.commit()
    return {"status": "deleted", "media_id": media_id}


@app.delete("/playlists/{playlist_id}")
async def delete_playlist(
    playlist_id: int,
    db: Session = Depends(get_db),
    username: str = Depends(verify_admin)
):
    playlist = db.query(Playlist).filter(Playlist.id == playlist_id).first()
    if not playlist:
        raise HTTPException(status_code=404, detail="Playlist not found")

    # Stop the stream if it's running
    stop_playlist_stream(playlist_id)

    db.delete(playlist)
    db.commit()
    return {"status": "deleted", "playlist_id": playlist_id}
@app.get("/playlists/{playlist_id}/media")
async def get_playlist_media(playlist_id: int, db: Session = Depends(get_db),
                             username: str = Depends(verify_admin)):
    playlist = db.query(Playlist).filter(Playlist.id == playlist_id).first()
    if not playlist:
        raise HTTPException(status_code=404, detail="Playlist not found")
    
    return [
        {
            "id": m.id,
            "title": m.title or m.original_filename,
            "original_filename": m.original_filename,
            "folder": m.folder,
            "kind": m.kind or "video",
            "status": m.status
        }
        for m in playlist.media_items
    ]


@app.post("/playlists/{playlist_id}/reorder")
async def reorder_playlist(
    playlist_id: int,
    data: ReorderRequest,
    db: Session = Depends(get_db),
    username: str = Depends(verify_admin)
):
    playlist = db.query(Playlist).filter(Playlist.id == playlist_id).first()
    if not playlist:
        raise HTTPException(status_code=404, detail="Playlist not found")

    reorder_list(db, playlist_id, data.media_ids, playlist_media, "videos")
    return {"status": "reordered", "playlist_id": playlist_id}


# ---------- Audio playlist (separate_audio channels) ----------

def _audio_channel(db: Session, playlist_id: int) -> Playlist:
    playlist = db.query(Playlist).filter(Playlist.id == playlist_id).first()
    if not playlist:
        raise HTTPException(status_code=404, detail="Channel not found")
    return playlist

@app.get("/playlists/{playlist_id}/audio")
async def get_playlist_audio(playlist_id: int, db: Session = Depends(get_db),
                             username: str = Depends(verify_admin)):
    playlist = _audio_channel(db, playlist_id)
    return [{"id": m.id, "title": m.title or m.original_filename,
             "original_filename": m.original_filename, "folder": m.folder,
             "kind": m.kind, "duration": m.duration, "status": m.status,
             "enabled": m.enabled is not False, "vocals": m.vocals}
            for m in playlist.audio_items]

@app.get("/playlists/{playlist_id}/music")
async def get_playlist_music(playlist_id: int, db: Session = Depends(get_db),
                             username: str = Depends(verify_admin)):
    """What the channel's music actually is: the folder playlist (when set) or the
    hand-made list, with which tracks rotation will use."""
    playlist = _audio_channel(db, playlist_id)
    if playlist.audio_folder:
        items = db.query(Media).filter(Media.folder == playlist.audio_folder,
                                       Media.kind == "audio").order_by(Media.id).all()
    else:
        items = [m for m in playlist.audio_items if m.kind == "audio"]
    playing = {m.id for m in channel_music(db, playlist)}
    tracks = [{"id": m.id, "title": m.title or m.original_filename, "duration": m.duration,
               "status": m.status, "enabled": m.enabled is not False, "vocals": m.vocals,
               "in_rotation": m.id in playing} for m in items]
    return {"source": "folder" if playlist.audio_folder else "list",
            "folder": playlist.audio_folder, "tracks": tracks,
            "in_rotation": len(playing),
            "total_seconds": sum(t["duration"] or 0 for t in tracks if t["in_rotation"])}

# Registered before /audio/{media_id} so "reorder" is not read as a media id.
@app.post("/playlists/{playlist_id}/audio/reorder")
async def reorder_playlist_audio(playlist_id: int, data: ReorderRequest,
                                 db: Session = Depends(get_db),
                                 username: str = Depends(verify_admin)):
    _audio_channel(db, playlist_id)
    reorder_list(db, playlist_id, data.media_ids, playlist_audio, "audio tracks")
    return {"status": "reordered", "playlist_id": playlist_id}

@app.post("/playlists/{playlist_id}/audio/{media_id}")
async def add_audio_to_playlist(playlist_id: int, media_id: int, db: Session = Depends(get_db),
                                username: str = Depends(verify_admin)):
    playlist = _audio_channel(db, playlist_id)
    if playlist.mode not in ("separate_audio", "mixed"):
        raise HTTPException(status_code=400, detail="This channel plays each video's own sound. "
                            "Switch it to separate audio or mixed mode to give it an audio playlist.")
    media = db.query(Media).filter(Media.id == media_id).first()
    if not media:
        raise HTTPException(status_code=404, detail="Media not found")
    if media.kind != "audio":
        raise HTTPException(status_code=400, detail="Only audio tracks can go in the audio playlist")
    if media.status != "ready":
        raise HTTPException(status_code=409, detail=f"This track is not ready yet (status: {media.status})")
    append_to_playlist(db, playlist_id, media_id, playlist_audio)
    db.commit()
    return {"status": "added", "playlist_id": playlist_id, "media_id": media_id}

@app.delete("/playlists/{playlist_id}/audio/{media_id}")
async def remove_audio_from_playlist(playlist_id: int, media_id: int, db: Session = Depends(get_db),
                                     username: str = Depends(verify_admin)):
    result = db.execute(playlist_audio.delete().where(
        (playlist_audio.c.playlist_id == playlist_id) & (playlist_audio.c.media_id == media_id)))
    db.commit()
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="That track is not in this channel's audio playlist")
    return {"status": "removed", "playlist_id": playlist_id, "media_id": media_id}

@app.post("/playlists/{playlist_id}/audio-folder")
async def add_audio_folder_to_playlist(playlist_id: int, data: FolderRequest,
                                       db: Session = Depends(get_db),
                                       username: str = Depends(verify_admin)):
    playlist = _audio_channel(db, playlist_id)
    if playlist.mode not in ("separate_audio", "mixed"):
        raise HTTPException(status_code=400, detail="This channel has no audio playlist (standard mode)")
    folder_name = clean_folder_name(data.folder)
    all_items = db.query(Media).filter(Media.folder == folder_name,
                                       Media.kind == "audio").order_by(Media.id).all()
    if not all_items:
        raise HTTPException(status_code=404, detail="Folder has no audio tracks or does not exist")
    ready = [m for m in all_items if m.status == "ready"]
    added = [m.id for m in ready if append_to_playlist(db, playlist_id, m.id, playlist_audio)]
    db.commit()
    return {"status": "added", "playlist_id": playlist_id, "folder": folder_name, "added": added,
            "skipped": len(ready) - len(added), "not_ready": len(all_items) - len(ready)}

@app.get("/settings")
async def get_settings(db: Session = Depends(get_db)):
    settings = db.query(Settings).first()
    if not settings:
        settings = Settings(station_name="RezTV")
        db.add(settings)
        db.commit()
        db.refresh(settings)
    return {"station_name": settings.station_name}


@app.post("/settings")
async def update_settings(
    data: SettingsUpdate,
    db: Session = Depends(get_db),
    username: str = Depends(verify_admin)
):
    settings = db.query(Settings).first()
    if not settings:
        settings = Settings()
        db.add(settings)
    
    if data.station_name is not None:
        settings.station_name = data.station_name
    
    db.commit()
    return {"station_name": settings.station_name}


@app.put("/playlists/{playlist_id}")
async def rename_playlist(
    playlist_id: int,
    data: PlaylistUpdate,
    db: Session = Depends(get_db),
    username: str = Depends(verify_admin)
):
    playlist = db.query(Playlist).filter(Playlist.id == playlist_id).first()
    if not playlist:
        raise HTTPException(status_code=404, detail="Channel not found")
    
    if data.name is not None:
        playlist.name = data.name
    if data.description is not None:
        playlist.description = data.description.strip() or None
    mode_changed = data.mode is not None and data.mode != (playlist.mode or "standard")
    filler_changed = False
    if data.filler_folder is not None:
        new_folder = clean_folder_name(data.filler_folder) if data.filler_folder.strip() else None
        if new_folder != playlist.filler_folder:
            playlist.filler_folder = new_folder
            filler_changed = True
    if data.filler_minutes is not None and data.filler_minutes != playlist.filler_minutes:
        playlist.filler_minutes = data.filler_minutes
        filler_changed = True
    if data.show_overlay is not None and data.show_overlay != (playlist.show_overlay is not False):
        playlist.show_overlay = data.show_overlay
        # Takes effect on the next block (mixed) or restart; restart separate-audio now.
        filler_changed = filler_changed or playlist.mode == "separate_audio"
    # Music source and rotation settings apply from the next song block / session,
    # so changing them never cuts off the song that is playing.
    if data.audio_folder is not None:
        playlist.audio_folder = (clean_folder_name(data.audio_folder)
                                 if data.audio_folder.strip() else None)
    if data.audio_shuffle is not None:
        playlist.audio_shuffle = data.audio_shuffle
    if data.repeat_gap_tracks is not None:
        playlist.repeat_gap_tracks = data.repeat_gap_tracks
    if data.repeat_gap_minutes is not None:
        playlist.repeat_gap_minutes = data.repeat_gap_minutes
    engine_changed = False
    if data.engine is not None and (data.engine or None) != playlist.engine:
        playlist.engine = data.engine or None
        engine_changed = playlist.mode == "standard"
    if mode_changed:
        # The audio playlist is kept when switching back to standard, so switching
        # modes back and forth never loses work.
        playlist.mode = data.mode
    db.commit()
    db.refresh(playlist)
    if mode_changed or engine_changed or (filler_changed and playlist.mode in ("mixed", "separate_audio")):
        restart_if_running(db, playlist)
    return playlist_public(playlist)


# ---------- Play history and durations ----------

@app.get("/history")
async def play_history(playlist_id: int | None = None, limit: int = 100,
                       db: Session = Depends(get_db), username: str = Depends(verify_admin)):
    """The most recent music plays (newest first), optionally for one channel."""
    limit = max(1, min(limit, 500))
    q = db.query(PlayHistory)
    if playlist_id is not None:
        q = q.filter(PlayHistory.playlist_id == playlist_id)
    rows = q.order_by(PlayHistory.started_at.desc(), PlayHistory.id.desc()).limit(limit).all()
    names = dict(db.query(Playlist.id, Playlist.name).all())
    def iso(dt):
        return datetime.fromtimestamp(_epoch(dt), timezone.utc).isoformat() if dt else None
    return [{"id": r.id, "playlist_id": r.playlist_id, "channel": names.get(r.playlist_id),
             "media_id": r.media_id, "title": r.title, "mode": r.mode,
             "started_at": iso(r.started_at), "ended_at": iso(r.ended_at),
             "planned_seconds": r.planned_seconds, "played_seconds": r.played_seconds,
             "outcome": r.outcome, "reason": r.reason} for r in rows]


_remeasure_state: dict = {"running": False, "result": None, "finished_at": None}
_remeasure_lock = threading.Lock()


class RemeasureRequest(BaseModel):
    all: bool = False   # False: only tracks never measured; True: every ready audio track


@app.post("/media/remeasure-durations", status_code=202)
def start_remeasure(data: RemeasureRequest | None = None, username: str = Depends(verify_admin)):
    """Re-measure audio durations from the converted files, in the background
    (poll GET /media/remeasure-durations)."""
    data = data or RemeasureRequest()
    with _remeasure_lock:
        if _remeasure_state["running"]:
            raise HTTPException(status_code=409, detail="Already measuring durations")
        _remeasure_state.update(running=True, result=None, finished_at=None)

    def run():
        try:
            result = remeasure_durations(only_unmeasured=not data.all)
        except Exception as e:
            log.exception("Re-measuring durations failed")
            result = {"error": str(e)}
        with _remeasure_lock:
            _remeasure_state.update(running=False, result=result,
                                    finished_at=datetime.now(timezone.utc).isoformat())
    threading.Thread(target=run, daemon=True, name="remeasure").start()
    return dict(_remeasure_state)


@app.get("/media/remeasure-durations")
async def remeasure_status(db: Session = Depends(get_db), username: str = Depends(verify_admin)):
    unmeasured = db.query(func.count(Media.id)).filter(
        Media.kind == "audio", Media.status == "ready", Media.duration_source.is_(None)).scalar()
    with _remeasure_lock:
        return {**_remeasure_state, "unmeasured": unmeasured}


# ---------- Library backfill (opt-in; see services/backfill.py) ----------
from app.services import backfill as backfill_svc
from app.services import policies as policies_svc


class BackfillRequest(BaseModel):
    dry_run: bool = True          # the safe default: report only
    stamp_only: bool = False
    limit: int | None = None
    max_minutes: float | None = None
    not_before_hour: int | None = None

    @field_validator("limit")
    @classmethod
    def _limit(cls, v):
        if v is not None and v < 1:
            raise ValueError("limit must be at least 1")
        return v

    @field_validator("max_minutes")
    @classmethod
    def _minutes(cls, v):
        if v is not None and not 0 < v <= 1440:
            raise ValueError("max_minutes must be between 0 and 1440")
        return v

    @field_validator("not_before_hour")
    @classmethod
    def _hour(cls, v):
        if v is not None and not 0 <= v <= 23:
            raise ValueError("not_before_hour must be 0-23")
        return v


@app.post("/media/backfill", status_code=202)
def start_backfill(data: BackfillRequest | None = None, username: str = Depends(verify_admin)):
    """Start the library backfill in the background (poll GET /media/backfill). One file
    at a time at the lowest CPU priority; never before the cleanup hour (5 AM Eastern by
    default) unless it is a dry run. Never started by anything but this call."""
    data = data or BackfillRequest()
    if backfill_svc.PROGRESS.snapshot()["running"]:
        raise HTTPException(status_code=409, detail="A backfill is already running")
    if not data.dry_run and not policies_svc.cleanup_window_open(hour=data.not_before_hour):
        raise HTTPException(status_code=409, detail=(
            f"Not before {policies_svc.CLEANUP_NOT_BEFORE_HOUR if data.not_before_hour is None else data.not_before_hour}:00 "
            f"{policies_svc.CLEANUP_TIMEZONE}. Try a dry run now, or run it later."))
    def work():
        try:
            backfill_svc.run(SessionLocal, Media, MEDIA_PATH, dry_run=data.dry_run,
                             stamp_only=data.stamp_only, limit=data.limit,
                             max_minutes=data.max_minutes, not_before_hour=data.not_before_hour)
        except backfill_svc.BackfillBusy:
            backfill_svc.PROGRESS.add("not started: a backfill is already running")
        except Exception:
            log.exception("Library backfill failed")
            backfill_svc.PROGRESS.add("failed: see the server log")
    threading.Thread(target=work, daemon=True, name="backfill").start()
    return {"started": True}


@app.get("/media/backfill")
def backfill_status(db: Session = Depends(get_db), username: str = Depends(verify_admin)):
    return {**backfill_svc.PROGRESS.snapshot(), "library": backfill_svc.counts(db, Media)}


@app.post("/media/backfill/stop")
def stop_backfill(username: str = Depends(verify_admin)):
    """Stop after the file in progress."""
    backfill_svc.PROGRESS.stop_requested = True
    return {"stopping": backfill_svc.PROGRESS.snapshot()["running"]}


# ---------- Station backups ----------
from app.services import backup as backup_svc


def _settings_row(db: Session) -> Settings:
    settings = db.query(Settings).first()
    if not settings:
        settings = Settings(station_name="RezTV")
        db.add(settings)
        db.commit()
        db.refresh(settings)
    return settings


def _backup_config() -> dict:
    db = SessionLocal()
    try:
        s = db.query(Settings).first()
        if not s:
            return {"interval_hours": 0, "keep": 7, "include_media": True}
        return {"interval_hours": s.backup_interval_hours or 0, "keep": s.backup_keep or 7,
                "include_media": s.backup_include_media is not False}
    finally:
        db.close()


def _scheduled_backup(cfg: dict):
    backup_svc.create_backup(engine, Base.metadata, MEDIA_PATH,
                             include_media=cfg.get("include_media", True), label="auto")


backup_scheduler = backup_svc.Scheduler(_backup_config, _scheduled_backup)


class BackupSettingsUpdate(BaseModel):
    model_config = {"extra": "forbid"}
    interval_hours: int | None = Field(default=None, ge=0, le=24 * 30)
    keep: int | None = Field(default=None, ge=1, le=100)
    include_media: bool | None = None


class BackupRequest(BaseModel):
    include_media: bool = True


class RestoreRequest(BaseModel):
    name: str
    confirm: str  # must equal name; the admin page asks the user to type/confirm it


@app.get("/backups")
async def get_backups(username: str = Depends(verify_admin)):
    return {"backups": backup_svc.list_backups(), "settings": _backup_config(),
            "last_error": backup_scheduler.last_error, "backup_path": backup_svc.BACKUP_PATH,
            "job": backup_svc.current_job(), "busy": backup_svc.busy()}


@app.put("/backups/settings")
async def update_backup_settings(data: BackupSettingsUpdate, db: Session = Depends(get_db),
                                 username: str = Depends(verify_admin)):
    s = _settings_row(db)
    if data.interval_hours is not None:
        s.backup_interval_hours = data.interval_hours
    if data.keep is not None:
        s.backup_keep = data.keep
    if data.include_media is not None:
        s.backup_include_media = data.include_media
    db.commit()
    return _backup_config()


@app.post("/backups", status_code=202)
def backup_now(data: BackupRequest | None = None, username: str = Depends(verify_admin)):
    """Starts the backup in the background and returns the job at once; poll
    GET /backups/jobs/{id} for progress and the result. A backup with media can
    run far longer than a proxy's read timeout, so the request never waits for it."""
    data = data or BackupRequest()
    try:
        job = backup_svc.start_backup_job(engine, Base.metadata, MEDIA_PATH,
                                          include_media=data.include_media)
    except backup_svc.BusyError as e:
        raise HTTPException(status_code=409, detail=f"{e}. Wait for it to finish and try again.")
    return {"job": job}


@app.get("/backups/jobs/{job_id}")
async def backup_job_status(job_id: str, username: str = Depends(verify_admin)):
    job = backup_svc.current_job()
    if not job or job["id"] != job_id:
        raise HTTPException(status_code=404, detail="Backup job not found (the server may have restarted)")
    return job


@app.get("/backups/{name}/download")
async def download_backup(name: str, username: str = Depends(verify_admin)):
    # resolve() only accepts reztv-backup-*.tar.gz names inside BACKUP_PATH.
    # FileResponse streams the file in chunks, so multi-GB backups never sit in memory.
    try:
        path = backup_svc.resolve(name)
    except (ValueError, FileNotFoundError):
        raise HTTPException(status_code=404, detail="Backup not found")
    return FileResponse(path, media_type="application/gzip", filename=path.name)


@app.delete("/backups/{name}")
async def delete_backup(name: str, username: str = Depends(verify_admin)):
    try:
        backup_svc.resolve(name).unlink()
    except (ValueError, FileNotFoundError):
        raise HTTPException(status_code=404, detail="Backup not found")
    return {"status": "deleted", "name": name}


@app.post("/backups/restore")
def restore_backup(data: RestoreRequest, username: str = Depends(verify_admin)):
    if data.confirm != data.name:
        raise HTTPException(status_code=400, detail="Confirmation does not match the backup name")
    try:
        backup_svc.resolve(data.name)
    except (ValueError, FileNotFoundError):
        raise HTTPException(status_code=404, detail="Backup not found")
    if backup_svc.busy():
        raise HTTPException(status_code=409, detail="A backup or restore is already running. "
                            "Wait for it to finish and try again.")
    # Safety net: save the current database first (small, no media).
    safety = backup_svc.create_backup(engine, Base.metadata, MEDIA_PATH,
                                      include_media=False, label="pre-restore")
    stop_all()
    try:
        result = backup_svc.restore_backup(engine, Base.metadata, MEDIA_PATH, data.name)
    except Exception as e:
        log.exception("Restore failed")
        resume_streams()
        raise HTTPException(status_code=500, detail=f"Restore failed: {e}. "
                            f"Current state was saved as {safety['name']}.")
    resume_streams()  # channels marked on air in the restored backup come back
    return {**result, "safety_backup": safety["name"]}
