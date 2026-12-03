"""Copy playout for Standard channels: mode selection, fallback, and real ffmpeg HLS output.
Pictures are generated test patterns, no real media."""
import base64
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

_TMP = tempfile.mkdtemp(prefix="reztv-playout-test-")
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
from app.models.playlist import Playlist  # noqa: E402
from app.services import hls  # noqa: E402

AUTH = {"Authorization": "Basic " + base64.b64encode(
    f"{main.ADMIN_USERNAME}:{main.ADMIN_PASSWORD}".encode()).decode()}
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")


def src(files, stamped, engine="", **kw):
    return hls._normalize_source({"mode": "standard", "video": files,
                                  "video_stamped": stamped, "engine": engine, **kw})


def kinds(runs):
    return [(r["engine"], r["files"]) for r in runs]


# ---- mode selection --------------------------------------------------------
def test_all_stamped_is_one_copy_run_that_loops():
    runs = hls.plan_runs(src(["a", "b"], [True, True]), "auto")
    assert kinds(runs) == [("copy", ["a", "b"])]
    assert runs[0]["fallbacks"] == []


def test_all_unstamped_is_one_encode_run_and_every_file_is_noted():
    runs = hls.plan_runs(src(["a", "b"], [False, False]), "auto")
    assert kinds(runs) == [("encode", ["a", "b"])]
    assert [f for f, _ in runs[0]["fallbacks"]] == ["a", "b"]


def test_mixed_list_splits_into_runs_only_where_the_kind_changes():
    runs = hls.plan_runs(src(list("abcde"), [True, True, False, False, True]), "auto")
    assert kinds(runs) == [("copy", ["a", "b"]), ("encode", ["c", "d"]), ("copy", ["e"])]
    assert [f for f, _ in runs[1]["fallbacks"]] == ["c", "d"]


def test_encode_mode_never_copies_and_has_no_fallback_noise():
    runs = hls.plan_runs(src(["a", "b"], [True, True]), "encode")
    assert kinds(runs) == [("encode", ["a", "b"])] and runs[0]["fallbacks"] == []


def test_copy_mode_still_encodes_what_cannot_be_copied():
    runs = hls.plan_runs(src(["a", "b"], [True, False]), "copy")
    assert kinds(runs) == [("copy", ["a"]), ("encode", ["b"])]


def test_list_without_stamp_info_is_encoded_as_before():
    # A plain list (older callers, tests) carries no stamps: nothing is copied.
    s = hls._normalize_source(["a", "b"])
    assert kinds(hls.plan_runs(s, "auto")) == [("encode", ["a", "b"])]
    # A short stamp list never reads past its end.
    assert kinds(hls.plan_runs(src(["a", "b"], [True]), "auto")) == [("copy", ["a"]), ("encode", ["b"])]


def test_files_that_failed_to_copy_are_encoded():
    runs = hls.plan_runs(src(["a", "b"], [True, True]), "auto", blocked={"b"})
    assert kinds(runs) == [("copy", ["a"]), ("encode", ["b"])]
    assert runs[1]["fallbacks"] == [("b", "copy failed earlier")]


def test_empty_list_has_no_runs():
    assert hls.plan_runs(src([], []), "auto") == []


def test_channel_setting_beats_station_default(monkeypatch):
    monkeypatch.delenv("STREAM_ENGINE", raising=False)
    assert hls.effective_engine(src(["a"], [True])) == "encode"        # the default is encode
    monkeypatch.setenv("STREAM_ENGINE", "auto")
    assert hls.effective_engine(src(["a"], [True])) == "auto"
    monkeypatch.setenv("STREAM_ENGINE", "encode")
    assert hls.effective_engine(src(["a"], [True])) == "encode"
    assert hls.effective_engine(src(["a"], [True], engine="copy")) == "copy"
    assert hls.effective_engine(src(["a"], [True], engine="bogus")) == "encode"
    monkeypatch.setenv("STREAM_ENGINE", "nonsense")
    assert hls.station_engine() == "encode"                           # unknown value: the safe mode
    monkeypatch.setenv("STREAM_ENGINE", "")
    assert hls.station_engine() == "encode"


def test_copy_command_copies_and_matches_the_encode_output_options(tmp_path):
    cp = hls._build_copy_cmd(tmp_path / "l.txt", tmp_path, tmp_path / "i.m3u8")
    en = hls._build_standard_encode_cmd(tmp_path / "l.txt", tmp_path, tmp_path / "i.m3u8")
    assert cp[cp.index("-c") + 1] == "copy"
    assert "libx264" not in cp and "-af" not in cp and "-vf" not in cp
    assert cp[cp.index("-stream_loop") + 1] == "-1"
    assert hls._build_copy_cmd(tmp_path / "l.txt", tmp_path, tmp_path / "i.m3u8",
                               loop=False)[cp.index("-stream_loop") + 1] == "0"
    # Same HLS muxer options, so copy and encode runs can follow each other.
    tail = hls._hls_out(tmp_path, tmp_path / "i.m3u8")
    assert cp[-len(tail):] == tail and en[-len(tail):] == tail
    assert cp[cp.index("-hls_time") + 1] == str(hls.hls_time()) == "4"


# ---- Mixed, separate-audio and overlay are byte-for-byte what they were before PR 4 ----
PRE_PR4_VIDEO_OUT = [
    "-vf", "fps=30,format=yuv420p",
    "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
    "-profile:v", "main", "-crf", "22", "-g", "60", "-keyint_min", "60",
    "-sc_threshold", "0", "-force_key_frames", "expr:gte(t,n_forced*2)",
    "-vsync", "cfr",
]
PRE_PR4_AUDIO_OUT = ["-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"]


def _pre_pr4_hls_out(d):
    return ["-f", "hls", "-hls_time", "4", "-hls_list_size", "10",
            "-hls_flags", "delete_segments+append_list+omit_endlist+independent_segments+discont_start",
            "-hls_segment_filename", str(d / "segment_%03d.ts"), str(d / "i.m3u8")]


def test_mixed_program_slot_command_is_unchanged_since_before_pr4(tmp_path):
    expected = (["ffmpeg", "-hide_banner", "-loglevel", "warning", "-re", "-f", "concat", "-safe", "0",
                 "-stream_loop", "0", "-i", str(tmp_path / "l.txt")]
                + PRE_PR4_VIDEO_OUT + ["-af", "aresample=44100"] + PRE_PR4_AUDIO_OUT
                + _pre_pr4_hls_out(tmp_path))
    got = hls._build_cmd(tmp_path / "l.txt", tmp_path, tmp_path / "i.m3u8", loop=False)
    assert got == expected
    assert "high" not in got and "-level:v" not in got
    assert hls._build_cmd(tmp_path / "l.txt", tmp_path, tmp_path / "i.m3u8")[
        got.index("-stream_loop") + 1] == "-1"
    # The Standard live encode is a different builder with the normalizer's arguments.
    std = hls._build_standard_encode_cmd(tmp_path / "l.txt", tmp_path, tmp_path / "i.m3u8", loop=False)
    assert std != got and _opt(std, "-profile:v") == "high" and _opt(got, "-profile:v") == "main"
    assert "-tune" not in std and _opt(got, "-tune") == "zerolatency"


def test_mixed_channel_program_slot_uses_the_unchanged_builder(tmp_path, monkeypatch):
    ch, _, _ = _channel(tmp_path, monkeypatch, 9190, {"mode": "mixed", "video": ["/m/a.mp4"]})
    ch.phase, ch.program_idx = "program", 0
    cmd = ch._prepare({"mode": "mixed", "video": ["/m/a.mp4"]})
    assert cmd[cmd.index("-profile:v") + 1] == "main" and "-tune" in cmd and "-level:v" not in cmd
    assert cmd[cmd.index("-stream_loop") + 1] == "0"          # a program slot plays once


def test_separate_audio_command_is_unchanged_since_before_pr4(tmp_path, monkeypatch):
    v, a = tmp_path / "v.txt", tmp_path / "a.txt"
    monkeypatch.setattr(hls, "STREAM_AUDIO_LOUDNORM", False)
    expected = (["ffmpeg", "-hide_banner", "-loglevel", "warning",
                 "-re", "-f", "concat", "-safe", "0", "-stream_loop", "-1", "-i", str(v),
                 "-re", "-f", "concat", "-safe", "0", "-i", str(a),
                 "-map", "0:v:0", "-map", "1:a:0"]
                + PRE_PR4_VIDEO_OUT + ["-af", "aresample=44100"] + PRE_PR4_AUDIO_OUT
                + ["-shortest", "-shortest_buf_duration", "1"] + _pre_pr4_hls_out(tmp_path))
    assert hls._build_separate_audio_cmd(v, a, tmp_path, tmp_path / "i.m3u8") == expected
    # With loudness leveling, a duration cap and an overlay: only the documented pieces change.
    monkeypatch.setattr(hls, "STREAM_AUDIO_LOUDNORM", True)
    ov = (tmp_path / "id.txt", tmp_path / "song.txt")
    cmd = hls._build_separate_audio_cmd(v, a, tmp_path, tmp_path / "i.m3u8", duration=60, overlay=ov)
    assert _opt(cmd, "-af").endswith(",aresample=44100") and "loudnorm=" in _opt(cmd, "-af")
    assert _opt(cmd, "-profile:v") == "main" and _opt(cmd, "-tune") == "zerolatency"
    assert "-level:v" not in cmd and _opt(cmd, "-t") == "60"
    assert _opt(cmd, "-vf") == f"fps=30,format=yuv420p,{hls.drawtext_filters(*ov)}"


# ---- live encode matches the normalizer ------------------------------------
def _opt(cmd, flag):
    return cmd[cmd.index(flag) + 1] if flag in cmd else None


def test_standard_encode_args_match_the_normalizer_target():
    """One source of truth: Standard live encode uses convert.station_* helpers,
    the same ones the normalizer's build_command uses. Overlay encode is unchanged."""
    from app.services import convert as C
    vf, x264, audio = hls._standard_encode_parts()
    assert (vf, x264, audio) == (C.station_vfilter(), C.station_x264_args(),
                                 C.station_audio_codec_args())
    # The normalizer command is those same args (plus upload-only mapping / loudnorm).
    norm = C.build_command("a.mp4", "b.mp4", {"has_audio": True}, False, "Filler")
    assert _opt(norm, "-vf") == vf
    assert norm[norm.index("-c:v"):norm.index("-af")] == x264
    assert audio == ["-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"]
    assert all(a in norm for a in audio)
    # Pinned so a copy of a normalized file and a live-encoded one agree at a join.
    assert _opt(x264, "-profile:v") == "high" and _opt(x264, "-level:v") == "3.1"
    assert _opt(x264, "-pix_fmt") == "yuv420p" and "setsar=1" in vf
    assert "-flags" in x264 and x264[x264.index("-flags") + 1] == "+cgop"
    # Overlay / separate-audio still use the previous Main + zerolatency path.
    assert _opt(hls._VIDEO_OUT, "-profile:v") == "main"
    assert "-tune" in hls._VIDEO_OUT and hls._VIDEO_OUT[hls._VIDEO_OUT.index("-tune") + 1] == "zerolatency"


@needs_ffmpeg
def test_copy_and_live_encode_segments_agree_on_the_spec(tmp_path):
    """A normalized file copied into HLS and the same source live-encoded into HLS
    have the same profile, level, pixels, SAR and audio. Only timestamps may differ."""
    from app.services import convert as C, ingest
    src = tmp_path / "src.mp4"
    # Slightly off-spec (no forced 2 s keyframes) so live encode has real work to do.
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=4",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=4",
         "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
         "-shortest", str(src)], check=True)
    norm = tmp_path / "norm.mp4"
    res = ingest.process(str(src), str(norm), "Programs")
    assert res["outcome"] in ("passed", "normalized") and res["stamp"] == ingest.spec_stamp()

    def hls_out(name, cmd_builder, inputs):
        d = tmp_path / name
        d.mkdir()
        lst = d / "list.txt"
        lst.write_text("".join(f"file '{p}'\n" for p in inputs))
        subprocess.run(cmd_builder(lst, d, d / "i.m3u8", loop=False),
                       check=True, capture_output=True)
        return d / "segment_000.ts"

    copied = hls_out("copy", hls._build_copy_cmd, [norm])
    encoded = hls_out("enc", hls._build_standard_encode_cmd, [src])

    def facts(path):
        raw = subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=codec_type,codec_name,profile,level,pix_fmt,sample_aspect_ratio,"
             "width,height,avg_frame_rate,sample_rate,channels,channel_layout",
             "-of", "json", str(path)])
        import json
        streams = {s["codec_type"]: s for s in json.loads(raw)["streams"]}
        v, a = streams["video"], streams["audio"]
        return {
            "v": (v["codec_name"], v["profile"], str(v["level"]), v["pix_fmt"],
                  v["sample_aspect_ratio"], v["width"], v["height"], v["avg_frame_rate"]),
            "a": (a["codec_name"], a.get("profile"), str(a["sample_rate"]),
                  str(a["channels"]), a.get("channel_layout") or "stereo"),
        }
    assert facts(copied) == facts(encoded)
    assert facts(copied)["v"] == ("h264", "High", "31", "yuv420p", "1:1",
                                  C.WIDTH, C.HEIGHT, "30/1")
    assert facts(copied)["a"][:4] == ("aac", "LC", "44100", "2")


# ---- channel setting and stamps from the database ---------------------------

@pytest.fixture
def db():
    d = main.SessionLocal()
    for m in (Media, Playlist):
        d.query(m).delete()
    d.commit()
    yield d
    for m in (Media, Playlist):
        d.query(m).delete()
    d.commit()
    d.close()


def _media(db, tmp_path, name, stamp, status="ready", exists=True):
    p = tmp_path / name
    if exists:
        p.write_bytes(b"x")
    m = Media(filename=name, original_filename=name, filepath=str(p), folder="Programs",
              status=status, spec_stamp=stamp)
    db.add(m)
    db.commit()
    return m


def test_loader_marks_only_files_stamped_with_the_current_spec(db, tmp_path):
    now = main.ingest_spec_stamp()
    good = _media(db, tmp_path, "good.mp4", now)
    old = _media(db, tmp_path, "old.mp4", "someone-elses-spec")
    none = _media(db, tmp_path, "none.mp4", None)
    gone = _media(db, tmp_path, "gone.mp4", now, exists=False)
    p = Playlist(name="c", mode="standard", engine="copy")
    p.media_items = [good, old, none, gone]
    db.add(p)
    db.commit()
    got = main.playlist_files_loader(p.id)()
    assert got["engine"] == "copy"
    assert got["video_stamped"] == [True, False, False, False]
    assert [os.path.basename(f) for f in got["video"]] == ["good.mp4", "old.mp4", "none.mp4", "gone.mp4"]


def test_engine_setting_api(db, monkeypatch):
    monkeypatch.setattr(main, "restart_if_running", lambda db, p: None)
    monkeypatch.delenv("STREAM_ENGINE", raising=False)
    c = TestClient(main.app)
    made = c.post("/playlists", headers=AUTH, json={"name": "Ch"}).json()
    assert made["engine"] is None and made["engine_effective"] == "encode"
    r = c.put(f"/playlists/{made['id']}", headers=AUTH, json={"engine": "encode"}).json()
    assert r["engine"] == "encode" and r["engine_effective"] == "encode"
    assert c.put(f"/playlists/{made['id']}", headers=AUTH, json={"engine": "turbo"}).status_code == 422
    assert c.post("/playlists", headers=AUTH, json={"name": "Bad", "engine": "turbo"}).status_code == 422
    r = c.put(f"/playlists/{made['id']}", headers=AUTH, json={"engine": ""}).json()
    assert r["engine"] is None and r["engine_effective"] == "encode"


def test_changing_engine_restarts_a_standard_channel_that_is_on_air(db, monkeypatch):
    seen = []
    monkeypatch.setattr(main, "restart_if_running", lambda db, p: seen.append(p.id))
    c = TestClient(main.app)
    pid = c.post("/playlists", headers=AUTH, json={"name": "Ch"}).json()["id"]
    c.put(f"/playlists/{pid}", headers=AUTH, json={"engine": "copy"})
    c.put(f"/playlists/{pid}", headers=AUTH, json={"engine": "copy"})     # no change, no restart
    assert seen == [pid]


# ---- real ffmpeg: HLS output of copy runs and the fallback ------------------
def _clip(path, secs=8, hue=0, size="320x240", level="3.1"):
    """A station-format clip: keyframe every 2 s, AAC 44.1k stereo, faststart."""
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y",
         "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=30:duration={secs},hue=h={hue}",
         "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={secs}",
         "-c:v", "libx264", "-preset", "veryfast", "-profile:v", "high", "-level:v", level, "-pix_fmt", "yuv420p", "-g", "60",
         "-keyint_min", "60", "-sc_threshold", "0", "-force_key_frames", "expr:gte(t,n_forced*2)",
         "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2", "-shortest",
         "-movflags", "+faststart", str(path)], check=True)


def _durations(m3u8: Path) -> list[float]:
    return [float(x) for x in re.findall(r"#EXTINF:([\d.]+)", m3u8.read_text())]


def _wait(cond, timeout):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.25)
    return False


def _channel(tmp_path, monkeypatch, pid, source):
    monkeypatch.setattr(hls, "HLS_PATH", str(tmp_path / "hls"))
    monkeypatch.setattr(hls, "LOG_PATH", str(tmp_path / "logs"))
    return hls._Channel(pid, lambda: source), tmp_path / "hls" / f"playlist_{pid}" / "index.m3u8", \
        tmp_path / "logs" / f"channel_{pid}.log"


@needs_ffmpeg
def test_copy_run_makes_aligned_segments_without_encoding(tmp_path, monkeypatch):
    a, b = tmp_path / "a.mp4", tmp_path / "b.mp4"
    _clip(a, hue=0)
    _clip(b, hue=90)
    ch, m3u8, log = _channel(tmp_path, monkeypatch, 9101,
                             src([str(a), str(b)], [True, True], engine="auto"))
    ch.start()
    try:
        assert _wait(lambda: m3u8.exists() and len(_durations(m3u8)) >= 4, 40)
        body = m3u8.read_text()       # read while on air: stopping ffmpeg can cut a write short
    finally:
        ch.stop()
    assert ch.run_engine == "copy" and ch.runs_n == 1
    text = log.read_text()
    assert "this run: copy (2 files)" in text and "Live encode" not in text
    durs = [float(x) for x in re.findall(r"#EXTINF:([\d.]+)", body)]
    # 8 s clips with a keyframe every 2 s cut into exact 4 s segments (a copy cannot cut elsewhere).
    assert all(abs(d - 4.0) < 0.1 for d in durs[:4]), durs
    # One ffmpeg plays both clips: only the start-of-run marker, no break at the clip join.
    assert "#EXT-X-DISCONTINUITY" not in body.split("segment_000.ts", 1)[1], body


@needs_ffmpeg
def test_stamped_then_unstamped_clip_switch_engines_on_one_playlist(tmp_path, monkeypatch):
    a, b = tmp_path / "a.mp4", tmp_path / "b.mp4"
    _clip(a, secs=4, hue=0)
    _clip(b, secs=4, hue=90)
    ch, m3u8, log = _channel(tmp_path, monkeypatch, 9102,
                             src([str(a), str(b)], [True, False], engine="auto"))
    ch.start()
    try:
        assert _wait(lambda: "Live encode for b.mp4" in (log.read_text() if log.exists() else ""), 30)
        assert _wait(lambda: log.exists() and log.read_text().count("starting ffmpeg") >= 3, 40)
        body = m3u8.read_text()
    finally:
        ch.stop()
    text = log.read_text()
    assert ch.runs_n == 2
    assert "this run: copy (1 files)" in text and "this run: encode (1 files)" in text
    assert "Live encode for b.mp4: not stamped with the current station spec" in text
    assert "#EXT-X-DISCONTINUITY" in body            # the join is marked, the playlist carries on
    seqs = [int(x) for x in re.findall(r"segment_(\d+)\.ts", body)]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)    # numbering continues, no restarts at 0


@needs_ffmpeg
def test_failed_copy_falls_back_to_live_encode(tmp_path, monkeypatch):
    a = tmp_path / "a.mp4"
    _clip(a, secs=4)
    monkeypatch.setattr(hls, "_build_copy_cmd",
                        lambda *args, **kw: [hls.FFMPEG_BIN, "-v", "quiet", "-i", "/nonexistent.mp4",
                                             "-f", "null", "-"])
    ch, m3u8, log = _channel(tmp_path, monkeypatch, 9103, src([str(a)], [True], engine="auto"))
    ch.start()
    try:
        assert _wait(lambda: m3u8.exists() and len(_durations(m3u8)) >= 1, 40)
    finally:
        ch.stop()
    text = log.read_text()
    assert "Copy failed" in text and "use live encode" in text
    assert "this run: encode (1 files)" in text
    assert ch.copy_blocked == {str(a)}


@needs_ffmpeg
def test_copy_mode_retries_copy_instead_of_switching_to_encode(tmp_path, monkeypatch):
    a = tmp_path / "a.mp4"
    _clip(a, secs=4)
    monkeypatch.setattr(hls, "_build_copy_cmd",
                        lambda *args, **kw: [hls.FFMPEG_BIN, "-v", "quiet", "-i", "/nonexistent.mp4",
                                             "-f", "null", "-"])
    monkeypatch.setattr(hls, "BACKOFF_START", 0.2)
    ch, m3u8, log = _channel(tmp_path, monkeypatch, 9104, src([str(a)], [True], engine="copy"))
    ch.start()
    try:
        assert _wait(lambda: log.exists() and log.read_text().count("starting ffmpeg") >= 3, 20)
    finally:
        ch.stop()
    assert ch.copy_blocked == set() and "this run: encode" not in log.read_text()


# ---- a stamp is not enough: the file's real profile/level must be High @ 3.1 -------
@needs_ffmpeg
def test_stamped_file_at_the_wrong_level_is_refused_for_copy(tmp_path):
    good, bad = tmp_path / "good.mp4", tmp_path / "bad.mp4"
    _clip(good, secs=2)
    _clip(bad, secs=2, level="3.2")
    assert hls.copy_unfit_reason(str(good)) is None
    assert hls.copy_unfit_reason(str(bad)) == "H.264 High@3.2 (station High@3.1)"
    assert hls.copy_unfit_reason(str(tmp_path / "missing.mp4")) == "file is missing"
    vetted = hls.vet_stamped(src([str(good), str(bad)], [True, True]))
    assert vetted["video_stamped"] == [True, False] and vetted["video_unfit"] == {1: "H.264 High@3.2 (station High@3.1)"}
    runs = hls.plan_runs(vetted, "auto")
    assert kinds(runs) == [("copy", [str(good)]), ("encode", [str(bad)])]
    assert runs[1]["fallbacks"] == [(str(bad), "H.264 High@3.2 (station High@3.1)")]
    # Unstamped files are not probed at all, and the original src is not modified.
    original = src([str(good), str(bad)], [True, False])
    assert hls.vet_stamped(original)["video_unfit"] == {} and original["video_stamped"] == [True, False]


@needs_ffmpeg
def test_channel_live_encodes_a_stamped_file_whose_level_is_wrong(tmp_path, monkeypatch):
    a, b = tmp_path / "a.mp4", tmp_path / "b.mp4"
    _clip(a, secs=4, hue=0)
    _clip(b, secs=4, hue=90, level="3.2")
    ch, m3u8, log = _channel(tmp_path, monkeypatch, 9103,
                             src([str(a), str(b)], [True, True], engine="auto"))
    ch.start()
    try:
        assert _wait(lambda: "Live encode for b.mp4" in (log.read_text() if log.exists() else ""), 30)
        assert _wait(lambda: m3u8.exists() and len(_durations(m3u8)) >= 2, 40)
    finally:
        ch.stop()
    text = log.read_text()
    assert ch.runs_n == 2 and "Live encode for b.mp4: H.264 High@3.2 (station High@3.1)" in text
    assert "Live encode for a.mp4" not in text and "this run: copy (1 files)" in text


@needs_ffmpeg
def test_copy_mode_also_refuses_it_and_encode_mode_never_probes(tmp_path, monkeypatch):
    bad = tmp_path / "bad.mp4"
    _clip(bad, secs=2, level="3.2")
    ch, _, _ = _channel(tmp_path, monkeypatch, 9104, src([str(bad)], [True], engine="copy"))
    cmd = ch._prepare(src([str(bad)], [True], engine="copy"))
    assert ch.run_engine == "encode"
    monkeypatch.setattr(hls, "copy_unfit_reason", lambda p: (_ for _ in ()).throw(AssertionError("probed")))
    ch2, _, _ = _channel(tmp_path, monkeypatch, 9105, src([str(bad)], [True], engine="encode"))
    ch2._prepare(src([str(bad)], [True], engine="encode"))
    assert ch2.run_engine == "encode"


def test_a_plain_first_start_is_encode_in_code_compose_and_env_example():
    import os
    root = Path(__file__).resolve().parents[2]
    for name, needle in (("docker-compose.yml", "STREAM_ENGINE: ${STREAM_ENGINE:-encode}"),
                         (".env.example", "# STREAM_ENGINE=encode")):
        f = root / name
        if f.exists():
            assert needle in f.read_text(), name
