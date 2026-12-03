"""Upload policies: duplicate flag with Keep anyway, originals kept 14 days, cleanup safety."""
import base64
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

_TMP = tempfile.mkdtemp(prefix="reztv-policies-test-")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TMP}/test.db")
os.environ.setdefault("ADMIN_PASSWORD", "test-password")
os.environ.setdefault("SESSION_SECRET", "test-session-secret")
os.environ.setdefault("MEDIA_PATH", f"{_TMP}/media")
os.environ.setdefault("HLS_PATH", f"{_TMP}/hls")
os.environ.setdefault("LOG_PATH", f"{_TMP}/logs")
os.environ.setdefault("BACKUP_PATH", f"{_TMP}/backups")

from fastapi.testclient import TestClient  # noqa: E402

from app import main  # noqa: E402
from app.models.media import Media  # noqa: E402
from app.services import convert, policies  # noqa: E402

AUTH = {"Authorization": "Basic " + base64.b64encode(
    f"{main.ADMIN_USERNAME}:{main.ADMIN_PASSWORD}".encode()).decode()}
DAY = 86400
UUID = "0b9e1c2a-3d4f-4a5b-8c6d-7e8f9a0b1c2d"


@pytest.fixture
def db():
    d = main.SessionLocal()
    d.query(Media).delete()
    d.commit()
    yield d
    d.query(Media).delete()
    d.commit()
    d.close()


@pytest.fixture
def client(monkeypatch, db):
    monkeypatch.setattr(main.converter, "enqueue", lambda mid: None)
    return TestClient(main.app)


def row(db, **kw):
    kw.setdefault("filename", "x.mp4")
    kw.setdefault("original_filename", kw["filename"])
    kw.setdefault("filepath", "/nonexistent/x.mp4")
    kw.setdefault("folder", "Programs")
    kw.setdefault("status", "ready")
    m = Media(**kw)
    db.add(m)
    db.commit()
    return m


# ---- duplicate flag --------------------------------------------------------
def test_keep_anyway_clears_the_flag(client, db):
    first = row(db, filename="a.mp4")
    dup = row(db, filename="b.mp4", duplicate_of=first.id, duplicate_name="a.mp4")
    listed = {m["id"]: m for m in client.get("/media", headers=AUTH).json()}
    assert listed[dup.id]["duplicate"] == {"of": first.id, "name": "a.mp4"}
    assert listed[first.id]["duplicate"] is None
    r = client.post(f"/media/{dup.id}/keep", headers=AUTH)
    assert r.status_code == 200 and r.json()["duplicate"] is None
    db.expire_all()
    assert db.get(Media, dup.id).duplicate_ok is True       # still points at the match, now accepted
    assert db.get(Media, dup.id).status == "ready"


def test_keep_anyway_needs_admin_and_a_flag(client, db):
    first = row(db, filename="a.mp4")
    assert client.post(f"/media/{first.id}/keep", headers=AUTH).status_code == 400   # not flagged
    assert client.post(f"/media/{first.id}/keep").status_code == 401                 # no login
    assert client.post("/media/99999/keep", headers=AUTH).status_code == 404


def test_removing_a_flagged_copy_or_its_match(client, db):
    first = row(db, filename="a.mp4")
    dup = row(db, filename="b.mp4", duplicate_of=first.id, duplicate_name="a.mp4")
    assert client.delete(f"/media/{first.id}", headers=AUTH).status_code == 200
    db.expire_all()
    assert db.get(Media, dup.id).duplicate_of is None        # nothing left to point at
    assert client.delete(f"/media/{dup.id}", headers=AUTH).status_code == 200
    assert db.query(Media).count() == 0


def test_retry_clears_the_old_flag_and_note(client, db, tmp_path):
    src = tmp_path / f"{UUID}.original.mp4"
    src.write_bytes(b"x")
    m = row(db, status="failed", original_path=str(src), duplicate_of=1, duplicate_name="a",
            duplicate_ok=True, note="old note")
    r = client.post(f"/media/{m.id}/convert", headers=AUTH)
    assert r.status_code == 200
    db.expire_all()
    m = db.get(Media, m.id)
    assert m.duplicate_of is None and m.duplicate_ok is False and m.note is None


# ---- originals: keep, then sweep -------------------------------------------
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")


def _clip(path):
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", f"testsrc=size={convert.WIDTH}x{convert.HEIGHT}:rate=30",
                    "-f", "lavfi", "-i", "sine=sample_rate=44100", "-ac", "2", "-c:a", "aac",
                    "-t", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)], check=True)


def _convert(db, tmp_path, days, monkeypatch):
    monkeypatch.setattr(convert, "KEEP_ORIGINALS_DAYS", days)
    src = tmp_path / f"{UUID}.original.mp4"
    _clip(src)
    m = row(db, status="pending", filepath=str(tmp_path / f"{UUID}.mp4"), original_path=str(src))
    convert.Converter(main.SessionLocal, Media).convert(m.id)
    db.expire_all()
    return db.get(Media, m.id), src


@needs_ffmpeg
def test_original_is_kept_14_days_by_default(db, tmp_path, monkeypatch):
    assert convert.KEEP_ORIGINALS_DAYS == 14
    t0 = time.time()
    m, src = _convert(db, tmp_path, 14, monkeypatch)
    assert m.status == "ready" and src.exists() and m.original_path == str(src)
    assert t0 + 14 * DAY - 5 <= m.original_expires <= time.time() + 14 * DAY + 5
    assert main.media_public(m)["original_expires"] == m.original_expires


@needs_ffmpeg
def test_zero_days_removes_the_original_at_once(db, tmp_path, monkeypatch):
    m, src = _convert(db, tmp_path, 0, monkeypatch)
    assert m.status == "ready" and not src.exists()
    assert m.original_path is None and m.original_expires is None


def _original(root, folder="Programs", name=f"{UUID}.original.mp4"):
    d = root / folder
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_bytes(b"original")
    return p


def test_sweep_removes_only_expired_originals(db, tmp_path):
    now = time.time()
    old, new, legacy = (_original(tmp_path, name=f"{uuid.uuid4()}.original.mp4") for _ in range(3))
    conv_old = tmp_path / "Programs" / "old.mp4"
    conv_old.write_bytes(b"converted")
    a = row(db, filename="a", original_path=str(old), original_expires=now - 1, filepath=str(conv_old))
    b = row(db, filename="b", original_path=str(new), original_expires=now + DAY)
    c = row(db, filename="c", original_path=str(legacy), original_expires=None)   # before this policy
    out = policies.sweep_originals(main.SessionLocal, Media, str(tmp_path), now=now)
    assert out["removed"] == 1
    assert not old.exists() and new.exists() and legacy.exists()
    assert conv_old.exists()                                   # the converted file is never touched
    db.expire_all()
    assert db.get(Media, a.id).original_path is None and db.get(Media, a.id).original_expires is None
    assert db.get(Media, b.id).original_path == str(new)
    assert db.get(Media, c.id).original_path == str(legacy)
    # a day later, the second one goes too
    policies.sweep_originals(main.SessionLocal, Media, str(tmp_path), now=now + DAY + 1)
    assert not new.exists() and legacy.exists()


def test_sweep_never_touches_files_outside_the_media_directory(db, tmp_path):
    media_root = tmp_path / "media"
    media_root.mkdir()
    outside = _original(tmp_path / "elsewhere")
    inside_wrong_name = _original(media_root, name="holiday.mp4")
    converted = _original(media_root, name=f"{UUID}.mp4")
    traversal = f"{media_root}/Programs/../../elsewhere/Programs/{UUID}.original.mp4"
    os.makedirs(media_root / "Programs", exist_ok=True)
    link_target = _original(tmp_path / "private", name=f"{UUID}.original.mp4")
    link = media_root / "Programs" / f"{uuid.uuid4()}.original.mp4"
    os.symlink(link_target, link)
    past = time.time() - 1
    rows = [row(db, filename=str(i), original_path=p, original_expires=past)
            for i, p in enumerate([str(outside), str(inside_wrong_name), traversal, str(link)])]
    same = row(db, filename="same", original_path=str(converted), filepath=str(converted),
               original_expires=past)
    out = policies.sweep_originals(main.SessionLocal, Media, str(media_root))
    assert out["removed"] == 0 and out["skipped"] == 5
    for p in (outside, inside_wrong_name, converted, link_target):
        assert p.exists()
    db.expire_all()
    assert all(db.get(Media, r.id).original_expires is None for r in rows + [same])  # stop retrying


def test_sweep_ignores_originals_of_files_that_are_not_ready(db, tmp_path):
    p = _original(tmp_path)
    row(db, status="failed", original_path=str(p), original_expires=time.time() - 1)
    assert policies.sweep_originals(main.SessionLocal, Media, str(tmp_path))["checked"] == 0
    assert p.exists()                                           # kept so Retry still works


def test_cleanup_window_is_closed_before_5_am_eastern():
    et = ZoneInfo("America/New_York")
    assert policies.cleanup_window_open(datetime(2026, 12, 3, 4, 59, tzinfo=et)) is False
    assert policies.cleanup_window_open(datetime(2026, 12, 3, 0, 30, tzinfo=et)) is False
    assert policies.cleanup_window_open(datetime(2026, 12, 3, 5, 0, tzinfo=et)) is True
    assert policies.cleanup_window_open(datetime(2026, 12, 3, 23, 0, tzinfo=et)) is True
    # 09:30 UTC is 04:30 in New York in December: still closed
    assert policies.cleanup_window_open(datetime(2026, 12, 3, 9, 30, tzinfo=ZoneInfo("UTC"))) is False


def test_converter_sweeps_only_in_the_window_and_once_an_hour(monkeypatch):
    calls = []
    monkeypatch.setattr(policies, "sweep_originals", lambda *a, **k: calls.append(1) or {})
    conv = convert.Converter(main.SessionLocal, Media)
    monkeypatch.setattr(policies, "cleanup_window_open", lambda now=None: False)
    conv._maybe_sweep()
    assert calls == []                                          # before 5 AM: nothing runs
    monkeypatch.setattr(policies, "cleanup_window_open", lambda now=None: True)
    conv._maybe_sweep()
    conv._maybe_sweep()
    assert calls == [1]                                         # then at most once an hour


def test_startup_does_not_queue_or_convert_ready_library_files(db, monkeypatch):
    ready = row(db, filename="old.mp4", status="ready")
    pending = row(db, filename="new.mp4", status="pending")
    conv = convert.Converter(main.SessionLocal, Media)
    monkeypatch.setattr(conv, "_run", lambda: None)             # no worker thread work
    conv.start()
    queued = list(conv.q.queue)
    assert queued == [pending.id] and ready.id not in queued
    db.expire_all()
    assert db.get(Media, ready.id).source_hash is None and db.get(Media, ready.id).video_hash is None
