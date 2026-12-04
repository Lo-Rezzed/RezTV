"""Library backfill: stamp in place, replace beside the old file, duplicates, resume,
limits, rollback, cleanup, admin API and command line. Needs ffmpeg; the clips are
generated test patterns."""
import base64
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time

import pytest

_TMP = tempfile.mkdtemp(prefix="reztv-backfill-test-")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TMP}/test.db")
os.environ.setdefault("ADMIN_PASSWORD", "test-password")
os.environ.setdefault("SESSION_SECRET", "test-session-secret")
os.environ.setdefault("MEDIA_PATH", f"{_TMP}/media")
os.environ.setdefault("HLS_PATH", f"{_TMP}/hls")
os.environ.setdefault("LOG_PATH", f"{_TMP}/logs")
os.environ.setdefault("BACKUP_PATH", f"{_TMP}/backups")

from fastapi.testclient import TestClient  # noqa: E402

from app import backfill as cli  # noqa: E402
from app import main  # noqa: E402
from app.models.media import Media  # noqa: E402
from app.services import backfill, convert, ingest, policies  # noqa: E402

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")

AUTH = {"Authorization": "Basic " + base64.b64encode(
    f"{main.ADMIN_USERNAME}:{main.ADMIN_PASSWORD}".encode()).decode()}
DAY = 86400
FILLER, PROGRAMS = "Archillite-Filler", "Programs"
KF = convert.keyframe_interval()
GOP = convert.FPS * KF
IDLE = lambda: (0.0, 0.0, 0.0)  # noqa: E731
GOOD_V = ["-c:v", "libx264", "-preset", "veryfast", "-profile:v", "high", "-level:v", "3.1",
          "-pix_fmt", "yuv420p", "-g", str(GOP),
          "-keyint_min", str(GOP), "-sc_threshold", "0",
          "-force_key_frames", f"expr:gte(t,n_forced*{KF})"]
GOOD_A = ["-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"]
ONE_KF = ["-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-g", "999",
          "-keyint_min", "999", "-sc_threshold", "0"]


def _ff(secs, hue, vargs, out, frames=None):
    args = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y", "-threads", "2",
            "-f", "lavfi", "-i", f"testsrc2=size={convert.WIDTH}x{convert.HEIGHT}:rate={convert.FPS}:"
                                 f"duration={secs},hue=h={hue}",
            "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={secs}"]
    if frames:
        args += ["-frames:v", str(frames), "-shortest"]
    subprocess.run(args + vargs + GOOD_A + ["-movflags", "+faststart", str(out)], check=True)


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    d = tmp_path_factory.mktemp("backfill-clips")
    c = {"onspec": d / "onspec.mp4", "offgrid": d / "offgrid.mp4", "f239": d / "f239.mp4",
         "six": d / "six.mp4", "corrupt": d / "corrupt.mp4", "lvl32": d / "lvl32.mp4"}
    _ff(8, 200, [a if a != "3.1" else "3.2" for a in GOOD_V], c["lvl32"])   # right in every way but the level
    _ff(8, 0, GOOD_V, c["onspec"])
    _ff(8, 40, ONE_KF, c["offgrid"])
    _ff(8, 80, GOOD_V, c["f239"], frames=239)
    _ff(6, 120, GOOD_V, c["six"])
    _ff(8, 160, GOOD_V, c["corrupt"])
    b = bytearray(c["corrupt"].read_bytes())
    b[len(b) // 2:len(b) // 2 + 8192] = os.urandom(8192)
    c["corrupt"].write_bytes(bytes(b))
    return c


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
def lib(tmp_path, db):
    """A media directory with an add() helper that copies a clip in as a ready video."""
    root = tmp_path / "media"
    root.mkdir()

    class Lib:
        pass
    L = Lib()
    L.root = str(root)

    def add(clip, folder=PROGRAMS, name=None, **kw):
        folder_dir = root / folder
        folder_dir.mkdir(exist_ok=True)
        name = name or f"{len(list(folder_dir.iterdir())):04d}-{os.urandom(3).hex()}.mp4"
        path = folder_dir / name
        shutil.copy(clip, path)
        fields = dict(filename=name, original_filename=name, filepath=str(path), folder=folder,
                      status="ready", kind="video", duration=8.0)
        fields.update(kw)
        m = Media(**fields)
        db.add(m)
        db.commit()
        db.refresh(m)
        return m

    L.add = add
    return L


def sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


def run(lib, **kw):
    kw.setdefault("sleep_seconds", 0)
    kw.setdefault("not_before_hour", 0)
    kw.setdefault("load_fn", IDLE)
    return backfill.run(main.SessionLocal, Media, lib.root, **kw)


def fresh(db, m):
    db.expire_all()
    return db.query(Media).filter(Media.id == m.id).first()


def tree(root, lock=False):
    """Every file under root (the run's own lock file is left out unless lock=True)."""
    return sorted(os.path.relpath(os.path.join(d, f), root)
                  for d, _, fs in os.walk(root) for f in fs if lock or f != ".backfill.lock")


# ---------------------------------------------------------------- planning
def test_plan_file_classifies_each_clip(clips):
    assert backfill.plan_file(str(clips["onspec"]), PROGRAMS)["action"] == "stamp"
    off = backfill.plan_file(str(clips["offgrid"]), PROGRAMS)
    assert off["action"] == "reencode" and off["labels"]
    pad = backfill.plan_file(str(clips["f239"]), FILLER)
    assert pad["action"] == "reencode" and pad["target"] == 240
    six = backfill.plan_file(str(clips["six"]), FILLER)
    assert six["action"] == "stamp" and "whole number" in six["note"]
    assert backfill.plan_file(str(clips["f239"]), PROGRAMS)["action"] == "stamp"  # not Filler: no pad
    lvl = backfill.plan_file(str(clips["lvl32"]), PROGRAMS)
    assert lvl["action"] == "reencode" and lvl["labels"] == ["H.264 High@3.2 to High@3.1"]
    assert backfill.plan_file(str(clips["corrupt"]), PROGRAMS)["action"] in ("stamp", "reencode", "unreadable")


# ---------------------------------------------------------------- stamp in place
def test_passing_file_is_stamped_in_place_without_a_rewrite(lib, clips, db):
    m = lib.add(clips["onspec"])
    before, path = sha(m.filepath), m.filepath
    s = run(lib)
    m = fresh(db, m)
    assert s["counts"] == {"stamped": 1}
    assert m.filepath == path and sha(path) == before          # same file, same bytes
    assert tree(lib.root) == [os.path.relpath(path, lib.root)]  # nothing added
    assert m.spec_stamp == ingest.spec_stamp() and m.outcome == "passed"
    assert m.video_hash and m.video_hash == m.source_hash
    assert m.replaced_path is None and m.backfilled_at and m.backfill_error is None
    assert main.media_public(m)["verified"] is True


def test_hash_matches_the_normalizer_hash(lib, clips, db):
    m = lib.add(clips["onspec"])
    run(lib)
    assert fresh(db, m).video_hash == ingest.decode_and_hash(str(clips["onspec"]))["hash"]


def test_non_multiple_filler_keeps_its_soft_note_and_is_stamped_in_place(lib, clips, db):
    m = lib.add(clips["six"], folder=FILLER)
    before = sha(m.filepath)
    run(lib)
    m = fresh(db, m)
    assert sha(m.filepath) == before and m.spec_stamp == ingest.spec_stamp()
    assert m.note and "whole number" in m.note and m.replaced_path is None


# ---------------------------------------------------------------- replace beside the old file
def test_off_spec_file_gets_a_new_file_and_the_old_one_is_kept(lib, clips, db):
    m = lib.add(clips["offgrid"])
    old = m.filepath
    before = sha(old)
    t0 = time.time()
    s = run(lib)
    m = fresh(db, m)
    assert s["counts"] == {"replaced": 1}
    assert m.filepath != old and os.path.dirname(m.filepath) == os.path.dirname(old)
    assert os.path.isfile(old) and sha(old) == before          # the old file is untouched
    assert m.replaced_path == old
    assert abs(m.replaced_expires - (t0 + 14 * DAY)) < 120
    assert not [f for f in tree(lib.root) if f.endswith(".part.mp4")]
    assert m.outcome == "normalized" and json.loads(m.changes)
    assert m.spec_stamp == ingest.spec_stamp() and m.video_hash and m.source_hash
    assert ingest.check(ingest.inspect_video(m.filepath)) == []   # the new file is on spec
    assert m.duration and m.duration_source == "measured"
    assert m.source_hash == ingest.decode_and_hash(old)["hash"]


def test_filler_off_by_a_few_frames_is_padded_to_a_whole_segment(lib, clips, db):
    m = lib.add(clips["f239"], folder=FILLER)
    run(lib)
    m = fresh(db, m)
    assert m.replaced_path and ingest.inspect_video(m.filepath)["frames"] == 240
    assert m.note is None


def test_a_failed_encode_leaves_the_old_file_and_row_alone(lib, clips, db, monkeypatch):
    m = lib.add(clips["offgrid"])
    old, before = m.filepath, tree(lib.root)
    monkeypatch.setattr(convert, "build_command", lambda *a, **k: ["false"])
    s = run(lib)
    m = fresh(db, m)
    assert s["counts"] == {"failed": 1}
    assert m.filepath == old and m.spec_stamp is None and m.replaced_path is None
    assert m.backfill_error and tree(lib.root) == before        # no leftovers, no part file


def test_a_row_changed_while_it_converts_does_not_get_the_new_file(lib, clips, db, monkeypatch):
    m = lib.add(clips["offgrid"])
    real = ingest.process

    def process_then_repoint(*a, **k):
        r = real(*a, **k)
        d = main.SessionLocal()
        d.query(Media).filter(Media.id == m.id).update({"filepath": "/elsewhere.mp4"})
        d.commit()
        d.close()
        return r
    monkeypatch.setattr(ingest, "process", process_then_repoint)
    s = run(lib)
    assert s["counts"] == {"gone": 1}
    assert not [f for f in tree(lib.root) if ".bf" in f]        # the new file was removed
    assert os.path.isfile(m.filepath)


# ---------------------------------------------------------------- duplicates, failures, resume
def test_duplicates_get_only_the_admin_flag(lib, clips, db):
    a = lib.add(clips["onspec"], name="a.mp4")
    b = lib.add(clips["onspec"], folder="Other", name="b.mp4")
    c = lib.add(clips["six"], folder=FILLER)
    run(lib)
    a, b, c = fresh(db, a), fresh(db, b), fresh(db, c)
    assert a.duplicate_of is None
    assert b.duplicate_of == a.id and b.duplicate_name == "a.mp4" and not b.duplicate_ok
    assert c.duplicate_of is None
    assert a.status == b.status == "ready" and os.path.isfile(a.filepath) and os.path.isfile(b.filepath)
    assert main.media_public(b)["duplicate"] == {"of": a.id, "name": "a.mp4"}


def test_keep_anyway_is_respected(lib, clips, db):
    a = lib.add(clips["onspec"], name="a.mp4")
    b = lib.add(clips["onspec"], name="b.mp4", duplicate_ok=True)
    run(lib)
    assert fresh(db, b).duplicate_of is None and fresh(db, a).duplicate_of is None


def test_unreadable_files_are_marked_and_skipped_until_retried(lib, clips, db):
    bad = lib.add(clips["onspec"], name="bad.mp4")
    open(bad.filepath, "wb").write(b"not a video")
    good = lib.add(clips["onspec"], name="good.mp4")
    missing = lib.add(clips["onspec"], name="gone.mp4")
    os.remove(missing.filepath)
    s = run(lib)
    assert s["counts"]["stamped"] == 1 and s["counts"]["failed"] == 2
    assert fresh(db, bad).backfill_error and fresh(db, missing).backfill_error == "file is missing"
    assert open(bad.filepath, "rb").read() == b"not a video"     # left exactly as it was
    assert fresh(db, good).spec_stamp
    again = run(lib)                                              # failed files are skipped
    assert again["total"] == 0
    assert run(lib, retry_failed=True)["total"] == 2


def test_resume_continues_with_what_is_left(lib, clips, db):
    ms = [lib.add(clips["onspec"], folder=f"F{i}", name=f"c{i}.mp4") for i in range(3)]
    first = run(lib, limit=2)
    assert first["counts"]["stamped"] == 2 and first["total"] == 2
    second = run(lib)
    assert second["total"] == 1 and second["counts"]["stamped"] == 1   # same picture: also flagged
    assert run(lib)["total"] == 0
    assert all(fresh(db, m).spec_stamp for m in ms)


def test_a_stamp_for_an_older_spec_is_redone(lib, clips, db):
    m = lib.add(clips["onspec"], spec_stamp="1x1@1/kf1/v0", video_hash="abc")
    assert run(lib)["counts"] == {"stamped": 1}
    assert fresh(db, m).spec_stamp == ingest.spec_stamp()


def test_a_stamped_file_with_no_hash_only_gets_the_hash(lib, clips, db):
    m = lib.add(clips["onspec"], spec_stamp=ingest.spec_stamp())
    assert run(lib)["counts"] == {"stamped": 1}
    assert fresh(db, m).video_hash


def test_music_and_unready_files_are_out_of_scope(lib, clips, db):
    a = lib.add(clips["onspec"], kind="audio")
    lib.add(clips["onspec"], status="failed")
    assert run(lib)["total"] == 0
    assert fresh(db, a).spec_stamp is None


# ---------------------------------------------------------------- options
def test_stamp_only_never_re_encodes(lib, clips, db):
    ok = lib.add(clips["onspec"])
    off = lib.add(clips["offgrid"])
    before = tree(lib.root)
    s = run(lib, stamp_only=True)
    assert s["counts"] == {"stamped": 1, "skipped": 1}
    assert fresh(db, ok).spec_stamp and not fresh(db, off).spec_stamp
    assert tree(lib.root) == before and fresh(db, off).backfill_error is None


def test_dry_run_changes_nothing_at_all(lib, clips, db):
    ms = [lib.add(clips["onspec"]), lib.add(clips["offgrid"]),
          lib.add(clips["f239"], folder=FILLER), lib.add(clips["six"], folder=FILLER)]
    files = tree(lib.root, lock=True)
    snap = [(m.id, m.filepath, m.spec_stamp, m.video_hash) for m in ms]
    s = run(lib, dry_run=True)
    assert s["counts"] == {"would stamp": 2, "would replace": 2}
    assert tree(lib.root, lock=True) == files       # no file, no lock file
    db.expire_all()
    assert [(m.id, m.filepath, m.spec_stamp, m.video_hash) for m in db.query(Media).order_by(Media.id)] == snap
    assert not any(m.backfilled_at or m.backfill_error for m in db.query(Media))
    assert run(lib, dry_run=True, stamp_only=True)["counts"] == {"would stamp": 2, "would skip": 2}


def test_limit_and_max_minutes_stop_the_run(lib, clips, db, monkeypatch):
    for i in range(5):
        lib.add(clips["onspec"], folder=f"F{i}", name=f"c{i}.mp4", duration=0.1)
    real = backfill.process_one

    def slow(*a, **k):
        time.sleep(0.25)
        return real(*a, **k)
    monkeypatch.setattr(backfill, "process_one", slow)
    s = run(lib, max_minutes=0.01)                  # 0.6 s: a few files, not all five
    assert s["stopped_because"] == "time limit reached"
    assert 1 <= s["counts"]["stamped"] < 5
    assert run(lib, limit=1)["counts"]["stamped"] == 1


def test_a_long_file_waits_for_a_run_with_enough_time(lib, clips, db):
    m = lib.add(clips["onspec"])
    m.duration = 3600.0
    db.commit()
    s = run(lib, max_minutes=1)
    assert s["counts"] == {"deferred": 1} and fresh(db, m).spec_stamp is None


def test_a_real_run_waits_for_the_allowed_hour(lib, clips, db):
    m = lib.add(clips["onspec"])
    s = run(lib, not_before_hour=25)                # never open
    assert "not started" in s["stopped_because"] and not s["counts"]
    assert fresh(db, m).spec_stamp is None
    assert run(lib, not_before_hour=25, dry_run=True)["counts"] == {"would stamp": 1}
    assert policies.cleanup_window_open(hour=0) and not policies.cleanup_window_open(hour=25)


def test_the_default_hour_is_5_am_eastern():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    assert not policies.cleanup_window_open(datetime(2026, 1, 6, 4, 59, tzinfo=et))
    assert policies.cleanup_window_open(datetime(2026, 1, 6, 5, 0, tzinfo=et))


def test_it_waits_while_an_upload_is_converting_or_the_machine_is_busy(lib, clips, db, monkeypatch):
    m = lib.add(clips["onspec"])
    lib.add(clips["onspec"], status="converting", name="up.mp4")
    monkeypatch.setattr(backfill, "LOAD_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(backfill, "LOAD_PATIENCE_SECONDS", 0.02)
    s = run(lib)
    assert "an upload is converting" in s["stopped_because"] and fresh(db, m).spec_stamp is None
    db.query(Media).filter(Media.status == "converting").delete()
    db.commit()
    s = run(lib, load_fn=lambda: (99.0, 99.0, 99.0))
    assert "machine busy" in s["stopped_because"] and fresh(db, m).spec_stamp is None
    assert run(lib)["counts"] == {"stamped": 1}


def test_only_one_backfill_runs_at_a_time(lib, clips, db):
    lib.add(clips["onspec"])
    with backfill.single_flight(lib.root):
        with pytest.raises(backfill.BackfillBusy):
            run(lib)
    assert run(lib)["counts"] == {"stamped": 1}


def test_stop_request_ends_the_run_after_the_current_file(lib, clips, db, monkeypatch):
    for i in range(3):
        lib.add(clips["onspec"], folder=f"F{i}", name=f"c{i}.mp4")
    real = backfill.process_one

    def stop_after_first(*a, **k):
        r = real(*a, **k)
        backfill.PROGRESS.stop_requested = True
        return r
    monkeypatch.setattr(backfill, "process_one", stop_after_first)
    s = run(lib)
    assert s["stopped_because"] == "stopped" and s["counts"] == {"stamped": 1}


# ---------------------------------------------------------------- rollback and cleanup
def test_rollback_puts_the_old_file_back_and_clears_the_stamps(lib, clips, db):
    ok = lib.add(clips["onspec"])
    off = lib.add(clips["offgrid"])
    off_old = off.filepath
    run(lib)
    off_new = fresh(db, off).filepath
    assert off_new != off_old
    dry = backfill.rollback(main.SessionLocal, Media, dry_run=True)
    assert dry["restored"] == 1 and dry["unstamped"] == 1 and fresh(db, ok).spec_stamp
    out = backfill.rollback(main.SessionLocal, Media)
    assert out == {"restored": 1, "unstamped": 1, "missing_original": [], "dry_run": False}
    ok, off2 = fresh(db, ok), fresh(db, off)
    assert off2.filepath == off_old and off2.spec_stamp is None and off2.outcome is None
    assert off2.replaced_path == off_new and os.path.isfile(off_new) and os.path.isfile(off_old)
    assert off2.video_hash == off2.source_hash and off2.backfilled_at is None
    assert ok.spec_stamp is None and ok.video_hash                    # hash is kept
    assert backfill.todo_query(db, Media).count() == 2                # back to live encode
    assert backfill.rollback(main.SessionLocal, Media)["restored"] == 0


def test_a_row_still_holding_a_replaced_file_is_not_replaced_again(lib, clips, db):
    off = lib.add(clips["offgrid"])
    run(lib)
    backfill.rollback(main.SessionLocal, Media)                 # old file back; new one is "replaced"
    kept = fresh(db, off).replaced_path
    s = run(lib)
    m = fresh(db, off)
    assert s["counts"] == {"failed": 1} and "still kept" in m.backfill_error
    assert m.replaced_path == kept and os.path.isfile(kept) and m.spec_stamp is None
    policies.sweep_originals(main.SessionLocal, Media, lib.root, now=time.time() + 15 * DAY)
    assert not os.path.exists(kept)
    assert run(lib, retry_failed=True)["counts"] == {"replaced": 1}   # now it can go again


def test_rollback_reports_a_missing_original_and_changes_nothing(lib, clips, db):
    off = lib.add(clips["offgrid"])
    run(lib)
    os.remove(off.filepath)
    out = backfill.rollback(main.SessionLocal, Media)
    assert out["missing_original"] == [off.id] and fresh(db, off).spec_stamp


def test_cleanup_removes_a_replaced_file_only_after_14_days(lib, clips, db):
    off = lib.add(clips["offgrid"])
    old = off.filepath
    run(lib)
    kw = dict(session_factory=main.SessionLocal, media_model=Media, media_root=lib.root)
    assert policies.sweep_originals(**kw)["removed"] == 0 and os.path.isfile(old)
    out = policies.sweep_originals(now=time.time() + 15 * DAY, **kw)
    m = fresh(db, off)
    assert out["removed"] == 1 and not os.path.exists(old)
    assert m.replaced_path is None and os.path.isfile(m.filepath) and m.spec_stamp


def test_cleanup_never_removes_a_file_a_row_still_plays(lib, clips, db):
    a, b = lib.add(clips["onspec"], name="a.mp4"), lib.add(clips["onspec"], name="b.mp4")
    b.replaced_path, b.replaced_expires = a.filepath, time.time() - 1   # points at a's live file
    db.commit()
    out = policies.sweep_originals(main.SessionLocal, Media, lib.root)
    assert out["skipped"] == 1 and os.path.isfile(a.filepath) and fresh(db, b).replaced_path


def test_cleanup_ignores_replaced_files_outside_the_media_directory(lib, clips, db, tmp_path):
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"x")
    m = lib.add(clips["onspec"])
    m.replaced_path, m.replaced_expires = str(outside), time.time() - 1
    db.commit()
    assert policies.sweep_originals(main.SessionLocal, Media, lib.root)["skipped"] == 1
    assert outside.exists()


# ---------------------------------------------------------------- admin API and CLI
@pytest.fixture
def client(db, lib, monkeypatch):
    monkeypatch.setattr(main, "MEDIA_PATH", lib.root)
    monkeypatch.setattr(backfill, "SLEEP_SECONDS", 0)
    monkeypatch.setattr(main.converter, "enqueue", lambda mid: None)
    backfill.PROGRESS.reset()
    return TestClient(main.app)


def wait_done(client, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        d = client.get("/media/backfill", headers=AUTH).json()
        if not d["running"] and d["finished_at"]:
            return d
        time.sleep(0.2)
    raise AssertionError("backfill did not finish")


def test_admin_api_needs_a_login(client):
    assert client.get("/media/backfill").status_code == 401
    assert client.post("/media/backfill", json={}).status_code == 401
    assert client.post("/media/backfill/stop").status_code == 401


def test_admin_dry_run_reports_and_changes_nothing(client, lib, clips, db):
    m = lib.add(clips["onspec"])
    r = client.post("/media/backfill", json={}, headers=AUTH)          # default is a dry run
    assert r.status_code == 202
    d = wait_done(client)
    assert d["options"]["dry_run"] and d["counts"] == {"would stamp": 1}
    assert d["library"]["videos"] == 1 and d["library"]["todo"] == 1
    assert fresh(db, m).spec_stamp is None


def test_admin_real_run_stamps_and_the_media_list_shows_it_verified(client, lib, clips, db, monkeypatch):
    monkeypatch.setattr(policies, "cleanup_window_open", lambda *a, **k: True)
    m = lib.add(clips["onspec"])
    assert client.post("/media/backfill", json={"dry_run": False, "stamp_only": True},
                       headers=AUTH).status_code == 202
    d = wait_done(client)
    assert d["counts"] == {"stamped": 1} and d["library"]["verified"] == 1
    assert fresh(db, m).spec_stamp == ingest.spec_stamp()


def test_admin_real_run_is_refused_before_the_allowed_hour(client, lib, clips, monkeypatch):
    lib.add(clips["onspec"])
    monkeypatch.setattr(policies, "cleanup_window_open", lambda *a, **k: False)
    r = client.post("/media/backfill", json={"dry_run": False}, headers=AUTH)
    assert r.status_code == 409 and "Not before" in r.json()["detail"]
    assert client.post("/media/backfill", json={"dry_run": True}, headers=AUTH).status_code == 202
    wait_done(client)


def test_admin_api_validates_options(client):
    for bad in ({"limit": 0}, {"max_minutes": 0}, {"not_before_hour": 24}, {"limit": "x"}):
        assert client.post("/media/backfill", json=bad, headers=AUTH).status_code == 422


def test_media_list_never_shows_server_paths_for_the_new_columns(client, lib, clips, db):
    m = lib.add(clips["offgrid"])
    run(lib)
    body = json.dumps(main.media_public(fresh(db, m)), default=str)
    assert "bf1" not in body and lib.root not in body


def test_deleting_a_media_row_removes_the_replaced_file_too(client, lib, clips, db):
    m = lib.add(clips["offgrid"])
    old = m.filepath
    run(lib)
    new = fresh(db, m).filepath
    assert client.delete(f"/media/{m.id}", headers=AUTH).status_code == 200
    assert not os.path.exists(old) and not os.path.exists(new)


def test_cli_dry_run_and_options(lib, clips, db, capsys, monkeypatch):
    monkeypatch.setenv("MEDIA_PATH", lib.root)
    monkeypatch.setattr(backfill, "SLEEP_SECONDS", 0)
    lib.add(clips["onspec"])
    assert cli.main(["--dry-run", "--json"]) == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert json.loads(out[-1])["counts"] == {"would stamp": 1}
    assert cli.main(["--not-before-hour", "24"]) == 64
    assert cli.main(["--limit", "0"]) == 64
    monkeypatch.setattr(policies, "cleanup_window_open", lambda *a, **k: False)
    assert cli.main(["--stamp-only"]) == 3                               # before the allowed hour
    monkeypatch.setattr(policies, "cleanup_window_open", lambda *a, **k: True)
    monkeypatch.setattr(backfill.os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    assert cli.main(["--stamp-only", "--limit", "1", "--max-minutes", "5"]) == 0
    assert "stamped" in capsys.readouterr().out
    assert cli.main(["--rollback", "--dry-run"]) == 0
    assert cli.main(["--rollback", "--id", "999999"]) == 0
    with backfill.single_flight(lib.root):
        assert cli.main(["--stamp-only"]) == 2


def test_cli_exit_status_is_1_when_a_file_failed(lib, clips, db, monkeypatch):
    monkeypatch.setenv("MEDIA_PATH", lib.root)
    monkeypatch.setattr(backfill, "SLEEP_SECONDS", 0)
    monkeypatch.setattr(policies, "cleanup_window_open", lambda *a, **k: True)
    monkeypatch.setattr(backfill.os, "getloadavg", lambda: (0.0, 0.0, 0.0))
    m = lib.add(clips["onspec"])
    os.remove(m.filepath)
    assert cli.main([]) == 1


def test_nothing_runs_at_startup_or_on_import():
    import inspect
    src = inspect.getsource(main.lifespan) + inspect.getsource(main.upload_video)
    assert "backfill" not in src


# ---------------------------------------------------------------- profile and level (High @ 3.1)
def test_stamp_only_takes_only_true_high_3_1_files(lib, clips, db):
    ok = lib.add(clips["onspec"])
    lvl = lib.add(clips["lvl32"])
    before = sha(lvl.filepath)
    s = run(lib, stamp_only=True)
    assert s["counts"] == {"stamped": 1, "skipped": 1}
    assert fresh(db, ok).spec_stamp and fresh(db, lvl).spec_stamp is None
    assert sha(lvl.filepath) == before and fresh(db, lvl).backfill_error is None


def test_a_level_3_2_file_is_reencoded_to_high_3_1_beside_the_old_one(lib, clips, db):
    lvl = lib.add(clips["lvl32"])
    old = lvl.filepath
    before = sha(old)
    assert run(lib, dry_run=True)["counts"] == {"would replace": 1}
    s = run(lib)
    m = fresh(db, lvl)
    assert s["counts"] == {"replaced": 1}
    assert m.filepath != old and m.replaced_path == old and sha(old) == before
    info = ingest.inspect_video(m.filepath)
    assert (info["profile"], info["level"]) == ("High", 31) and ingest.check(info) == []
    assert json.loads(m.changes) == ["H.264 High@3.2 to High@3.1"] and m.outcome == "normalized"
    assert m.spec_stamp == ingest.spec_stamp()


def test_a_file_stamped_for_the_old_spec_format_is_looked_at_again(lib, clips, db):
    m = lib.add(clips["lvl32"], spec_stamp="1280x720@30/kf2/v1", video_hash="abc")
    assert backfill.todo_query(db, Media).count() == 1       # the old "v1" stamp no longer counts
    assert run(lib)["counts"] == {"replaced": 1}
