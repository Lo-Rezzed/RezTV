"""Ingest normalizer: 16 synthetic clips through probe, decode, decide, encode, verify.
Needs ffmpeg/ffprobe. Pictures are generated test patterns, no real media."""
import json
import os
import shutil
import subprocess
import tempfile

import pytest

_TMP = tempfile.mkdtemp(prefix="reztv-ingest-test-")
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TMP}/test.db")
os.environ.setdefault("ADMIN_PASSWORD", "test-password")
os.environ.setdefault("SESSION_SECRET", "test-session-secret")
os.environ.setdefault("MEDIA_PATH", f"{_TMP}/media")
os.environ.setdefault("HLS_PATH", f"{_TMP}/hls")
os.environ.setdefault("LOG_PATH", f"{_TMP}/logs")
os.environ.setdefault("BACKUP_PATH", f"{_TMP}/backups")

from app.services import convert, ingest  # noqa: E402

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")

W, H, FPS = convert.WIDTH, convert.HEIGHT, convert.FPS
KF = convert.keyframe_interval()
GOP = FPS * KF
EVEN = lambda n: max(2, int(n) // 2 * 2)  # noqa: E731
BIG = (W * 2, H * 2)
NARROW = (EVEN(H), EVEN(H))                # square: narrower than the station picture
WIDE = (W, EVEN(H // 2))                   # wider than the station picture

GOOD_V = ["-c:v", "libx264", "-preset", "veryfast", "-profile:v", "high", "-level:v", "3.1", "-pix_fmt", "yuv420p",
          "-g", str(GOP), "-keyint_min", str(GOP), "-sc_threshold", "0",
          "-force_key_frames", f"expr:gte(t,n_forced*{KF})"]
GOOD_A = ["-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"]
FASTSTART = ["-movflags", "+faststart"]


def _src(size=None, rate="30", secs=6, audio=True, ar=44100, hue=0):
    size = size or (W, H)
    # A hue shift gives each clip its own picture, so only a real copy is a duplicate.
    a = ["-f", "lavfi", "-i", f"testsrc2=size={size[0]}x{size[1]}:rate={rate}:"
         f"duration={secs},hue=h={hue}"]
    if audio:
        a += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={ar}:duration={secs}"]
    return a


def _ff(args, out):
    subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y", "-threads", "2"]
                   + args + [str(out)], check=True)


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    d = tmp_path_factory.mktemp("ingest-clips")
    c = {}

    def make(name, args):
        c[name] = d / name
        _ff(args, c[name])

    make("01_onspec.mp4", _src() + GOOD_V + GOOD_A + FASTSTART)
    make("02_ntsc_2997.mp4", _src(rate="30000/1001", hue=23) + GOOD_V + GOOD_A + FASTSTART)
    make("03_vfr.mp4", _src(hue=46) + ["-vf", "setpts='if(lt(N,60),N,N*1.5)/30/TB'",
                                       "-fps_mode", "vfr"] + GOOD_V + GOOD_A + FASTSTART)
    make("04_hd.mp4", _src(size=BIG, hue=69) + GOOD_V + GOOD_A + FASTSTART)
    make("05_narrow.mp4", _src(size=NARROW, hue=92) + GOOD_V + GOOD_A + FASTSTART)
    make("06_wide.mp4", _src(size=WIDE, hue=115) + GOOD_V + GOOD_A + FASTSTART)
    make("07_no_audio.mp4", _src(audio=False, hue=138) + GOOD_V + FASTSTART)
    make("08_239_frames.mp4", _src(secs=8, hue=161) + ["-frames:v", "239"] + GOOD_V + GOOD_A
         + ["-shortest"] + FASTSTART)
    make("09_one_keyframe.mp4", _src(hue=184) + ["-c:v", "libx264", "-preset", "veryfast",
                                                 "-profile:v", "high", "-level:v", "3.1",
                                                 "-pix_fmt", "yuv420p", "-g", "999",
                                                 "-keyint_min", "999", "-sc_threshold", "0"]
         + GOOD_A + FASTSTART)
    make("10_corrupt.mp4", _src(hue=207) + GOOD_V + GOOD_A + FASTSTART)
    b = bytearray(c["10_corrupt.mp4"].read_bytes())
    mid = len(b) // 2
    b[mid:mid + 8192] = os.urandom(8192)
    c["10_corrupt.mp4"].write_bytes(bytes(b))
    # Same picture as 01, re-wrapped with a new title: different bytes, same decode.
    make("11_duplicate_of_01.mp4", ["-i", str(c["01_onspec.mp4"]), "-c", "copy",
                                    "-metadata", "title=re-upload"] + FASTSTART)
    make("12_long_15s.mp4", _src(secs=15, hue=230) + GOOD_V + GOOD_A + FASTSTART)
    make("13_audio_48k_mono.mp4", _src(ar=48000, hue=253) + GOOD_V
         + ["-c:a", "aac", "-b:a", "96k", "-ar", "48000", "-ac", "1"] + FASTSTART)
    make("14_index_at_end.mp4", _src(hue=276) + GOOD_V + GOOD_A)   # no faststart
    c["15_not_a_video.mp4"] = d / "15_not_a_video.mp4"
    c["15_not_a_video.mp4"].write_text("this is a text file renamed to .mp4\n")
    make("17_245_frames.mp4", _src(secs=9, hue=322) + ["-frames:v", "245"] + GOOD_V + GOOD_A
         + ["-shortest"] + FASTSTART)
    make("18_224_frames.mp4", _src(secs=8, hue=345) + ["-frames:v", "224"] + GOOD_V + GOOD_A
         + ["-shortest"] + FASTSTART)
    make("16_236_frames.mp4", _src(secs=8, hue=299) + ["-frames:v", "236"] + GOOD_V + GOOD_A
         + ["-shortest"] + FASTSTART)
    return c


def run(src, tmp_path, folder="Programs", known=None):
    """Normalize one clip; `known` maps picture hash -> library name."""
    out = tmp_path / (src.stem + ".norm.mp4")
    res = ingest.process(str(src), str(out), folder,
                         find_duplicate=lambda h: (known or {}).get(h))
    res["path"] = out
    return res


def facts(path):
    """What the verified file really contains, read straight from ffprobe."""
    info = ingest.inspect_video(str(path))
    assert "error" not in info, info
    return info


def assert_on_spec(path):
    info = facts(path)
    assert (info["width"], info["height"]) == (W, H)
    assert info["codec"] == "h264" and info["pix_fmt"] == "yuv420p"
    assert convert._exact_rate(info["r_rate"]) == FPS
    assert convert._exact_rate(info["avg_rate"]) == FPS and info["vfr_frames"] == 0
    t0 = info["first_pts"] or 0
    idx = sorted(round((k - t0) * FPS) for k in info["keyframes"])
    assert idx == list(range(0, info["frames"], GOP)), idx
    a = info["audio"]
    assert a and (a["codec"], a["sample_rate"], a["channels"]) == ("aac", 44100, 2)
    assert info["faststart"]


CASES = [  # clip, expected outcome, text expected in the changes / reason
    ("01_onspec.mp4", "passed", ""),
    ("02_ntsc_2997.mp4", "normalized", "29.97 to 30 fps"),
    ("03_vfr.mp4", "normalized", "variable to constant 30 fps"),
    ("04_hd.mp4", "normalized", f"to {W}x{H}"),
    ("05_narrow.mp4", "normalized", "pillarboxed"),
    ("06_wide.mp4", "normalized", "letterboxed"),
    ("07_no_audio.mp4", "normalized", "added silent audio"),
    ("08_239_frames.mp4", "passed", ""),          # length is never a reason to change a clip
    ("09_one_keyframe.mp4", "normalized", f"keyframes every {KF}s"),
    ("12_long_15s.mp4", "passed", ""),
    ("13_audio_48k_mono.mp4", "normalized", "to AAC 44.1 kHz stereo"),
    ("14_index_at_end.mp4", "normalized", "faststart"),
    ("16_236_frames.mp4", "passed", ""),
]


@pytest.mark.parametrize("name,outcome,needle", CASES, ids=[c[0] for c in CASES])
def test_outcome_and_verified_output(clips, tmp_path, name, outcome, needle):
    res = run(clips[name], tmp_path)
    assert res["outcome"] == outcome, res
    assert needle in " | ".join(res["changes"])
    assert res["stamp"] == ingest.spec_stamp()
    assert_on_spec(res["path"])
    assert res["source_hash"] and res["video_hash"]


def test_frame_count_is_never_changed_or_rejected(clips, tmp_path):
    """Lo's rule: no hard length rule. These clips keep every frame they had."""
    for name, frames in (("08_239_frames.mp4", 239), ("16_236_frames.mp4", 236)):
        res = run(clips[name], tmp_path)
        assert res["outcome"] == "passed" and facts(res["path"])["frames"] == frames
    res = run(clips["12_long_15s.mp4"], tmp_path)
    assert facts(res["path"])["frames"] == 15 * FPS


def test_normalizing_keeps_the_source_length(clips, tmp_path):
    res = run(clips["02_ntsc_2997.mp4"], tmp_path)
    src = facts(clips["02_ntsc_2997.mp4"])
    out = facts(res["path"])
    assert abs(out["frames"] / FPS - src["frames"] / float(convert._exact_rate(src["avg_rate"]))) < 0.1


def test_corrupt_but_decodable_file_is_reencoded(clips, tmp_path):
    """A clip with damaged packets that ffmpeg still exits 0 on is re-encoded, not rejected."""
    res = run(clips["10_corrupt.mp4"], tmp_path)
    assert res["outcome"] == "normalized", res
    assert res["plan"] == "full"
    assert "re-encoded after decode warnings" in res["changes"]
    assert res["stamp"] == ingest.spec_stamp()
    assert_on_spec(res["path"])


def test_not_a_video_is_rejected(clips, tmp_path):
    res = run(clips["15_not_a_video.mp4"], tmp_path)
    assert res["outcome"] == "rejected" and "not a readable video" in res["reason"]


def test_rewrapped_copy_is_flagged_by_picture_not_bytes_and_still_accepted(clips, tmp_path):
    first = run(clips["01_onspec.mp4"], tmp_path)
    assert (clips["01_onspec.mp4"].read_bytes() != clips["11_duplicate_of_01.mp4"].read_bytes())
    known = {first["source_hash"]: (7, "01_onspec.mp4")}
    res = run(clips["11_duplicate_of_01.mp4"], tmp_path, known=known)
    assert res["outcome"] in ("passed", "normalized")          # never refused for being a copy
    assert res["duplicate"] == (7, "01_onspec.mp4")
    assert res["path"].exists() and res["stamp"] == ingest.spec_stamp()


def test_different_picture_is_not_a_duplicate(clips, tmp_path):
    first = run(clips["01_onspec.mp4"], tmp_path)
    res = run(clips["02_ntsc_2997.mp4"], tmp_path, known={first["source_hash"]: (7, "01_onspec.mp4")})
    assert res["outcome"] == "normalized" and res["duplicate"] is None


def test_sparse_keyframes_are_not_remuxed(clips, tmp_path):
    """A clip with one keyframe matches every header check, but would break 4 s segments."""
    info = facts(clips["09_one_keyframe.mp4"])
    assert not [f for f in ingest.check(info) if f["fix"] == "video" and "keyframes" not in f["label"]]
    res = run(clips["09_one_keyframe.mp4"], tmp_path)
    assert res["plan"] == "full"


def test_upload_preview_matches_what_the_converter_will_do(clips):
    assert ingest.preview(str(clips["01_onspec.mp4"]))["action"] == "remux"
    assert ingest.preview(str(clips["13_audio_48k_mono.mp4"]))["action"] == "audio_fix"
    sparse = ingest.preview(str(clips["09_one_keyframe.mp4"]))
    assert sparse["action"] == "reencode" and sparse["converted"]
    assert f"keyframes every {KF}s" in sparse["reason"]
    assert ingest.preview(str(clips["15_not_a_video.mp4"]))["action"] == "reencode"


def test_plans_use_the_cheapest_fix(clips, tmp_path):
    assert run(clips["01_onspec.mp4"], tmp_path)["plan"] == "remux"
    assert run(clips["14_index_at_end.mp4"], tmp_path)["plan"] == "remux"
    assert run(clips["13_audio_48k_mono.mp4"], tmp_path)["plan"] == "audio"
    assert run(clips["07_no_audio.mp4"], tmp_path)["plan"] == "audio"
    assert run(clips["04_hd.mp4"], tmp_path)["plan"] == "full"


def test_skip_matching_off_reencodes_everything(clips, tmp_path, monkeypatch):
    monkeypatch.setattr(convert, "SKIP_MATCHING", False)
    res = run(clips["01_onspec.mp4"], tmp_path)
    assert res["plan"] == "full" and res["outcome"] == "normalized"
    assert_on_spec(res["path"])


def test_verify_fails_closed(clips, tmp_path, monkeypatch):
    """If the result would not match the spec, nothing is stamped or left behind."""
    monkeypatch.setattr(ingest, "check", lambda info: [{"fix": "video", "label": "always off spec"}])
    res = run(clips["01_onspec.mp4"], tmp_path)
    assert res["outcome"] == "rejected" and "output still off spec" in res["reason"]
    assert res["stamp"] is None and not res["path"].exists()


def test_keyframe_interval_follows_segment_length(monkeypatch):
    monkeypatch.setenv("STATION_HLS_TIME", "4")
    assert convert.keyframe_interval() == 2
    monkeypatch.setenv("STATION_HLS_TIME", "6")
    assert convert.keyframe_interval() == 2
    monkeypatch.setenv("STATION_HLS_TIME", "5")
    assert convert.keyframe_interval() == 1


def test_stamp_changes_with_the_spec(monkeypatch):
    before = ingest.spec_stamp()
    monkeypatch.setattr(convert, "WIDTH", convert.WIDTH + 2)
    assert ingest.spec_stamp() != before


@pytest.mark.parametrize("folder,leveled", [("Programs", True), ("Filler", False),
                                            ("Archillite-Filler", False), ("filler-2", True)])
def test_volume_leveling_is_per_folder(folder, leveled):
    assert convert.loudnorm_for(folder) is leveled


def test_filler_folder_gets_no_loudnorm_in_the_command():
    info = {"has_audio": True, "duration": 6.0}
    assert "loudnorm" not in " ".join(convert.build_command("a.mp4", "b.mp4", info, False, "Filler"))
    assert "loudnorm" in " ".join(convert.build_command("a.mp4", "b.mp4", info, False, "Programs"))


def test_encode_command_forces_closed_gop_keyframes():
    cmd = " ".join(convert.build_command("a.mp4", "b.mp4", {"has_audio": True}, False))
    assert f"-force_key_frames expr:gte(t,n_forced*{KF})" in cmd
    assert "+cgop" in cmd and f"-g {GOP}" in cmd and "-sc_threshold 0" in cmd


# ---- through the Converter and the database --------------------------------
def test_converter_stamps_ready_files_and_flags_copies(clips, tmp_path, monkeypatch):
    from app import main
    from app.models.media import Media
    monkeypatch.setattr(convert, "KEEP_ORIGINALS_DAYS", 0)
    db = main.SessionLocal()
    db.query(Media).delete()
    db.commit()
    ids = {}
    for name in ("04_hd.mp4", "01_onspec.mp4", "11_duplicate_of_01.mp4", "10_corrupt.mp4"):
        src = tmp_path / f"{name}.original.mp4"
        shutil.copy(clips[name], src)
        m = Media(filename=name, original_filename=name, title=name, folder="Programs",
                  filepath=str(tmp_path / f"{name}.station.mp4"), original_path=str(src),
                  kind="video", status="pending")
        db.add(m)
        db.commit()
        ids[name] = m.id
    conv = convert.Converter(main.SessionLocal, Media)
    for mid in ids.values():
        conv.convert(mid)
    db.expire_all()
    get = lambda n: db.get(Media, ids[n])  # noqa: E731
    hd, ok, dup, damaged = (get(n) for n in ("04_hd.mp4", "01_onspec.mp4",
                                             "11_duplicate_of_01.mp4", "10_corrupt.mp4"))
    assert hd.status == "ready" and hd.outcome == "normalized" and hd.spec_stamp == ingest.spec_stamp()
    assert any("to " in c for c in json.loads(hd.changes))
    assert ok.status == "ready" and ok.outcome == "passed" and ok.changes is None
    assert main.media_public(hd)["verified"] is True
    assert main.media_public(hd)["outcome"] == "normalized"
    # A copy is accepted and flagged, pointing at the first one; it is not refused.
    assert dup.status == "ready" and dup.duplicate_of == ok.id and not dup.duplicate_ok
    assert main.media_public(dup)["duplicate"] == {"of": ok.id, "name": ok.original_filename}
    assert main.media_public(ok)["duplicate"] is None
    # Damaged packets that ffmpeg still exits 0 on are re-encoded, not rejected.
    assert damaged.status == "ready" and damaged.outcome == "normalized"
    assert "re-encoded after decode warnings" in json.loads(damaged.changes)
    assert_on_spec(hd.filepath)
    assert_on_spec(damaged.filepath)
    db.query(Media).delete()
    db.commit()
    db.close()


# ---- review fixes: warnings, decode failure, keyframe listing ---------------
def test_decode_warnings_are_reencoded_not_rejected(clips, tmp_path, monkeypatch):
    """Harmless ffmpeg warnings must not reject; the file is re-encoded and verified."""
    real = ingest.decode_and_hash
    calls = {"n": 0}

    def fake(path):
        calls["n"] += 1
        d = real(path)
        if calls["n"] == 1:
            d = dict(d)
            d["warnings"] = ["deprecated pixel format used, making unused"]
            d["errors"] = []
            d["error_count"] = 0
            d["decoded"] = d["ok"] = True
        return d

    monkeypatch.setattr(ingest, "decode_and_hash", fake)
    res = run(clips["01_onspec.mp4"], tmp_path)
    assert res["outcome"] == "normalized", res
    assert res["plan"] == "full"
    assert "re-encoded after decode warnings" in res["changes"]
    assert res["stamp"] == ingest.spec_stamp()
    assert_on_spec(res["path"])


def test_total_decode_failure_is_rejected(clips, tmp_path, monkeypatch):
    monkeypatch.setattr(ingest, "decode_and_hash",
                        lambda path: {"decoded": False, "ok": False, "warnings": [],
                                      "errors": ["error while decoding MB 0"],
                                      "error_count": 1, "hash": None})
    res = run(clips["01_onspec.mp4"], tmp_path)
    assert res["outcome"] == "rejected" and "failed full decode" in res["reason"]
    assert res["stamp"] is None and not res["path"].exists()


@pytest.mark.parametrize("mode", ["failed", "empty"])
def test_failed_or_empty_keyframe_listing_forces_reencode(clips, tmp_path, monkeypatch, mode):
    """A failed or empty packet listing must never be remuxed or stamped as-is."""
    real_run = ingest._run
    seen = {"packets": 0}

    def fake(cmd, timeout):
        if "packet=pts_time,flags" in " ".join(str(c) for c in cmd):
            seen["packets"] += 1
            if seen["packets"] == 1:   # source only; the verified output uses the real listing
                class R:
                    returncode = 1 if mode == "failed" else 0
                    stdout = ""
                    stderr = "ffprobe failed" if mode == "failed" else ""
                return R()
        return real_run(cmd, timeout)

    monkeypatch.setattr(ingest, "_run", fake)
    info = ingest.inspect_video(str(clips["01_onspec.mp4"]))
    assert info["packets_ok"] is False and info["frames"] == 0
    assert ingest.plan_from(ingest.check(info), True) == "full"
    assert any(f["label"] == "could not confirm keyframes" for f in ingest.check(info))

    seen["packets"] = 0
    res = run(clips["01_onspec.mp4"], tmp_path)
    assert res["outcome"] == "normalized" and res["plan"] == "full", res
    assert "could not confirm keyframes" in res["changes"]
    assert res["stamp"] == ingest.spec_stamp()
    assert_on_spec(res["path"])


def test_preview_raises_on_packet_timeout(clips, monkeypatch):
    def boom(cmd, timeout):
        raise subprocess.TimeoutExpired(cmd, timeout)
    monkeypatch.setattr(ingest, "_run", boom)
    with pytest.raises(subprocess.TimeoutExpired):
        ingest.preview(str(clips["01_onspec.mp4"]))


# ---- filler length policy: silent fix up to 15 frames, soft note beyond, never a reject ----
FILLER = "Archillite-Filler"
SEG = convert.FPS * 4


@pytest.mark.parametrize("name,frames_in,frames_out", [
    ("08_239_frames.mp4", 239, SEG * 2),    # pad 1 frame (repeat the last picture)
    ("16_236_frames.mp4", 236, SEG * 2),    # pad 4
    ("17_245_frames.mp4", 245, SEG * 2),    # trim 5
])
def test_filler_clip_within_15_frames_is_silently_aligned(clips, tmp_path, name, frames_in, frames_out):
    assert facts(clips[name])["frames"] == frames_in
    res = run(clips[name], tmp_path, folder=FILLER)
    assert res["outcome"] == "passed" and res["changes"] == [] and res["note"] is None  # silent
    out = facts(res["path"])
    assert out["frames"] == frames_out
    assert abs(out["audio"]["duration"] - frames_out / FPS) < 0.1
    assert res["stamp"] == ingest.spec_stamp()
    assert_on_spec(res["path"])


@pytest.mark.parametrize("name,frames", [("18_224_frames.mp4", 224), ("12_long_15s.mp4", 450),
                                         ("01_onspec.mp4", 180)])
def test_filler_clip_further_off_plays_as_is_with_a_soft_note(clips, tmp_path, name, frames):
    res = run(clips[name], tmp_path, folder=FILLER)
    assert res["outcome"] == "passed"                       # never rejected or held for length
    assert facts(res["path"])["frames"] == frames           # not trimmed, padded or stretched
    assert res["note"] and "plays as it is" in res["note"]
    assert_on_spec(res["path"])


def test_aligned_filler_and_other_folders_are_left_alone(clips, tmp_path):
    res = run(clips["12_long_15s.mp4"], tmp_path, folder=FILLER)  # 450 frames: note only
    assert res["plan"] == "remux"
    for name, frames in (("08_239_frames.mp4", 239), ("17_245_frames.mp4", 245)):
        res = run(clips[name], tmp_path, folder="Programs")
        assert res["note"] is None and facts(res["path"])["frames"] == frames


def test_length_policy_numbers():
    from app.services import policies
    lp = lambda n, f=FILLER: policies.length_policy(n, f)  # noqa: E731
    assert lp(SEG * 2) == {"target": None, "note": None}
    assert lp(SEG * 2 - 15)["target"] == SEG * 2 and lp(SEG * 2 + 15)["target"] == SEG * 2
    assert lp(SEG * 2 - 16)["target"] is None and "plays as it is" in lp(SEG * 2 - 16)["note"]
    assert lp(SEG * 2 - 16)["note"]
    assert lp(SEG - 1)["target"] == SEG
    assert lp(0) == {"target": None, "note": None}
    assert policies.length_policy(SEG * 2 - 3, "Programs") == {"target": None, "note": None}


# ---- profile and level: High @ 3.1 only ------------------------------------------
def _clip_at_level(tmp_path, level, profile="high", name=None):
    out = tmp_path / (name or f"lvl{level}.mp4")
    args = _src() + [a for a in GOOD_V]
    args[args.index("-profile:v") + 1] = profile
    args[args.index("-level:v") + 1] = level
    _ff(args + GOOD_A + FASTSTART, out)
    return out


def test_spec_stamp_names_the_profile_and_level():
    assert ingest.spec_stamp() == f"{W}x{H}@{FPS}/kf{KF}/high3.1/v2"


def test_a_clip_at_level_3_2_is_reencoded_not_stamped_as_it_is(tmp_path):
    ok, off = _clip_at_level(tmp_path, "3.1"), _clip_at_level(tmp_path, "3.2")
    info = ingest.inspect_video(str(off))
    assert (info["profile"], info["level"]) == ("High", 32)
    labels = [f["label"] for f in ingest.check(info)]
    assert labels == ["H.264 High@3.2 to High@3.1"]
    assert ingest.check(ingest.inspect_video(str(ok))) == []
    res = ingest.process(str(off), str(tmp_path / "out.mp4"), "Programs")
    assert res["outcome"] == "normalized" and res["plan"] == "full"
    assert res["changes"] == ["H.264 High@3.2 to High@3.1"] and res["stamp"] == ingest.spec_stamp()
    out = ingest.inspect_video(str(tmp_path / "out.mp4"))
    assert (out["profile"], out["level"]) == ("High", 31) and ingest.check(out) == []
    res = ingest.process(str(ok), str(tmp_path / "ok.mp4"), "Programs")
    assert res["outcome"] == "passed" and res["plan"] == "remux"


def test_other_profiles_are_reencoded_too(tmp_path):
    main_p = _clip_at_level(tmp_path, "3.1", profile="main", name="main.mp4")
    labels = [f["label"] for f in ingest.check(ingest.inspect_video(str(main_p)))]
    assert labels == ["H.264 Main@3.1 to High@3.1"]
    assert ingest.preview(str(main_p))["converted"] is True
