"""Background conversion of uploads to the RezTV station standard.

Every upload is re-encoded once, right after it is accepted, to one format so the
channel stream never meets a file it can't join: same size, frame rate, codecs and
audio layout. Settings come from environment variables (see .env.example).
"""
import json
import logging
import math
import os
import queue
import re
from fnmatch import fnmatch
from fractions import Fraction
import subprocess
import threading
import time

log = logging.getLogger("reztv.convert")

FFMPEG_BIN = os.getenv("FFMPEG_BIN", "ffmpeg")
FFPROBE_BIN = os.getenv("FFPROBE_BIN", "ffprobe")
SWEEP_CHECK_SECONDS = 600          # how often an idle converter looks at the clock
SWEEP_INTERVAL_SECONDS = 3600      # expired originals are swept at most this often


def _parse_resolution(value: str) -> tuple[int, int]:
    m = re.fullmatch(r"\s*(\d{2,5})\s*[xX:]\s*(\d{2,5})\s*", value or "")
    if not m:
        raise RuntimeError(f"STATION_RESOLUTION must look like 1280x720, got {value!r}")
    w, h = int(m.group(1)), int(m.group(2))
    if w % 2 or h % 2:
        raise RuntimeError("STATION_RESOLUTION width and height must be even numbers")
    return w, h


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


# Code default for new stations. An explicit STATION_RESOLUTION in the
# environment always wins, so existing 1080p installs are unchanged.
DEFAULT_RESOLUTION = "1280x720"
WIDTH, HEIGHT = _parse_resolution(os.getenv("STATION_RESOLUTION", DEFAULT_RESOLUTION))
FPS = int(os.getenv("STATION_FPS", "30"))
LOUDNORM = _bool("STATION_LOUDNORM", True)
LOUDNORM_TARGET = float(os.getenv("STATION_LOUDNORM_TARGET", "-16"))
GIF_MIN_SECONDS = float(os.getenv("GIF_MIN_SECONDS", "30"))
# The upload as the admin sent it is kept this many days after it is normalized,
# then removed by a light cleanup (see policies.sweep_originals). 0 = remove at once.
KEEP_ORIGINALS_DAYS = float(os.getenv("KEEP_ORIGINALS_DAYS", "14"))
CONVERT_PRESET = os.getenv("CONVERT_PRESET", "veryfast")
CONVERT_CRF = os.getenv("CONVERT_CRF", "20")
CONVERT_TIMEOUT = int(os.getenv("CONVERT_TIMEOUT_SECONDS", "21600"))  # 6 hours
# Caps bitrate spikes so viewers on slow links are not starved. 0 turns the cap off.
CONVERT_MAXRATE_KBPS = int(os.getenv("CONVERT_MAXRATE_KBPS", "4500"))
# Volume leveling is per folder: folders matching one of these patterns (comma
# separated, case-insensitive, "*" wildcard) are not leveled, e.g. ambient Filler.
LOUDNORM_OFF_FOLDERS = [p.strip().lower() for p in
                        os.getenv("LOUDNORM_OFF_FOLDERS", "*filler").split(",") if p.strip()]
# Uploads that already match the station format (MP4, H.264 yuv420p, AAC, station
# size and a constant frame rate of exactly STATION_FPS) are only remuxed (stream
# copy + faststart), not re-encoded. Anything else (29.97 fps, variable frame rate,
# other sizes...) is re-encoded to the station spec.
SKIP_MATCHING = _bool("CONVERT_SKIP_MATCHING", True)


def keyframe_interval() -> int:
    """Seconds between keyframes in station files. 2 s, so every segment of an even
    STATION_HLS_TIME (4 s by default) starts on a keyframe. An odd STATION_HLS_TIME
    gets 1 s keyframes, which divide any whole number of seconds."""
    from app.services.hls import hls_time
    return 2 if hls_time() % 2 == 0 else 1


def loudnorm_for(folder: str | None) -> bool:
    """Whether uploads into this folder get their volume evened out."""
    if not LOUDNORM:
        return False
    name = (folder or "").lower()
    return not any(fnmatch(name, pat) for pat in LOUDNORM_OFF_FOLDERS)


def probe(path: str, kind: str = "video") -> dict:
    """Return {'has_video', 'has_audio', 'duration'}; raise ValueError if unreadable.
    kind="video" needs a video stream; kind="audio" needs an audio stream."""
    try:
        r = subprocess.run([FFPROBE_BIN, "-v", "error",
                            "-show_entries", "stream=codec_type:format=duration",
                            "-of", "default=noprint_wrappers=1", path],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ValueError(f"could not check file: {e}")
    if r.returncode != 0:
        raise ValueError(f"not a readable {kind} file")
    has_video = "codec_type=video" in r.stdout
    has_audio = "codec_type=audio" in r.stdout
    if kind == "audio" and not has_audio:
        raise ValueError("not a readable audio file")
    if kind != "audio" and not has_video:
        raise ValueError("not a readable video file")
    m = re.search(r"duration=([0-9.]+)", r.stdout)
    return {"has_video": has_video, "has_audio": has_audio,
            "duration": float(m.group(1)) if m else None}


def measure_duration(path: str, kind: str = "audio") -> float | None:
    """Exact playing time of a station file, measured from its packets (first
    timestamp to the end of the last packet) instead of trusting header metadata,
    which can be wrong (VBR MP3s, odd tags). Falls back to the container duration.
    Song scheduling depends on this number, so it is always taken from the
    converted file, never from the upload."""
    stream = "a:0" if kind == "audio" else "v:0"
    try:
        r = subprocess.run([FFPROBE_BIN, "-v", "error", "-select_streams", stream,
                            "-show_entries", "packet=pts_time,duration_time",
                            "-of", "csv=p=0", path],
                           capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired):
        r = None
    first = end = None
    if r is not None and r.returncode == 0:
        for line in r.stdout.splitlines():
            parts = line.strip().split(",")
            try:
                pts = float(parts[0])
            except (ValueError, IndexError):
                continue
            try:
                dur = float(parts[1])
            except (ValueError, IndexError):
                dur = 0.0
            first = pts if first is None else min(first, pts)
            end = pts + dur if end is None else max(end, pts + dur)
    if first is not None and end is not None and end > first:
        return round(end - first, 3)
    try:
        return probe(path, kind)["duration"]
    except ValueError:
        return None


def _exact_rate(v) -> Fraction | None:
    """ffprobe rate string ("30/1", "30000/1001", "15360/512") as an exact fraction."""
    try:
        f = Fraction(str(v))
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return f if f > 0 else None


def frame_rate_problem(stream: dict) -> str | None:
    """None if the video stream is constant-frame-rate at exactly STATION_FPS.
    Both ffprobe rates must equal FPS/1: r_frame_rate (the base rate) and
    avg_frame_rate (frames / duration). 29.97 (30000/1001) fails, and so does a
    variable-frame-rate export, where the two rates differ."""
    r = _exact_rate(stream.get("r_frame_rate"))
    avg = _exact_rate(stream.get("avg_frame_rate"))
    if r == FPS and avg == FPS:
        return None
    if r is not None and avg is not None and r != avg:
        return (f"variable frame rate (r_frame_rate {stream.get('r_frame_rate')}, "
                f"avg_frame_rate {stream.get('avg_frame_rate')}; station {FPS} constant)")
    fps = avg or r
    return f"frame rate {float(fps):.3f} (station {FPS})" if fps else f"frame rate unknown (station {FPS})"


def probe_streams(path: str) -> dict:
    """Detailed ffprobe output (format + streams) as a dict; {} if it fails."""
    try:
        r = subprocess.run([FFPROBE_BIN, "-v", "error", "-show_format", "-show_streams",
                            "-of", "json", path], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if r.returncode != 0:
        return {}
    try:
        return json.loads(r.stdout or "{}")
    except ValueError:
        return {}



def _level_text(level) -> str:
    try:
        n = int(level)
    except (TypeError, ValueError):
        return "?"
    return "?" if n <= 0 else f"{n // 10}.{n % 10}"


def profile_level_problem(profile, level) -> str | None:
    """Why an H.264 stream's actual profile and level (as ffprobe reports them) are not
    the station's High @ 3.1, or None when they match. A copy of a file that is not
    High @ 3.1 would change the decoder setup at a join, so it is never stamped."""
    if str(profile or "") == X264_PROFILE.capitalize() and level == X264_LEVEL_IDC:
        return None
    return f"H.264 {profile or '?'}@{_level_text(level)} (station High@{X264_LEVEL})"


def station_match(details: dict, src: str) -> tuple[bool, str]:
    """Decide whether an upload already matches the station format.
    Returns (matches, reason); reason explains the first mismatch for the log."""
    v_ok, a_ok, why = station_check(details, src)
    return v_ok and a_ok, why


def station_check(details: dict, src: str) -> tuple[bool, bool, str]:
    """Returns (video_ok, audio_ok, reason). video_ok means the picture can be
    stream-copied; audio_ok means the sound can be copied too."""
    if src.lower().endswith(".gif"):
        return False, False, "GIF"
    fmt = (details.get("format") or {}).get("format_name") or ""
    if "mp4" not in fmt.split(",") and "mov" not in fmt.split(","):
        return False, False, f"container {fmt or 'unknown'}"
    if not src.lower().endswith((".mp4", ".m4v", ".mov")):
        return False, False, "not an .mp4/.mov file"
    streams = details.get("streams") or []
    vids = [s for s in streams if s.get("codec_type") == "video"
            and not (s.get("disposition") or {}).get("attached_pic")]
    auds = [s for s in streams if s.get("codec_type") == "audio"]
    if len(vids) != 1:
        return False, False, f"{len(vids)} video streams"
    v = vids[0]
    if v.get("codec_name") != "h264":
        return False, False, f"video codec {v.get('codec_name')}"
    if v.get("pix_fmt") != "yuv420p":
        return False, False, f"pixel format {v.get('pix_fmt')}"
    pl = profile_level_problem(v.get("profile"), v.get("level"))
    if pl:
        return False, False, pl
    if (v.get("width"), v.get("height")) != (WIDTH, HEIGHT):
        return False, False, f"size {v.get('width')}x{v.get('height')} (station {WIDTH}x{HEIGHT})"
    sar = v.get("sample_aspect_ratio")
    if sar not in (None, "", "1:1", "0:1", "N/A"):
        return False, False, f"sample aspect ratio {sar}"
    fps_problem = frame_rate_problem(v)
    if fps_problem:
        return False, False, fps_problem
    # The stream needs every file to have one stereo 44.1 kHz AAC track, the
    # layout the converter produces (silent videos get a silent track).
    if len(auds) != 1:
        return True, False, f"{len(auds)} audio streams"
    a = auds[0]
    if a.get("codec_name") != "aac":
        return True, False, f"audio codec {a.get('codec_name')}"
    if str(a.get("sample_rate")) != "44100" or int(a.get("channels") or 0) != 2:
        return True, False, f"audio {a.get('sample_rate')} Hz / {a.get('channels')} ch (station 44100 Hz stereo)"
    return True, True, "matches station format"


def conform_plan(details: dict, src: str, skip_matching: bool | None = None) -> dict:
    """How an uploaded video will be brought to the station spec.
    action: "remux" (already matches; stream copy only), "audio_fix" (picture
    matches; only the sound is converted) or "reencode" (picture converted to
    STATION_RESOLUTION, constant STATION_FPS, H.264 yuv420p). `converted` is True
    when the picture is re-encoded, i.e. the upload did not match the spec."""
    skip = SKIP_MATCHING if skip_matching is None else skip_matching
    if not skip:
        return {"action": "reencode", "converted": True,
                "reason": "skip disabled (CONVERT_SKIP_MATCHING=false)"}
    v_ok, a_ok, why = station_check(details, src)
    if v_ok and a_ok:
        return {"action": "remux", "converted": False, "reason": why}
    if v_ok:
        return {"action": "audio_fix", "converted": False, "reason": why}
    return {"action": "reencode", "converted": True, "reason": why}


def build_remux_command(src: str, dst: str) -> list[str]:
    """Stream copy into MP4 with the index at the front; no re-encode."""
    return [FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-y", "-i", src,
            "-map", "0:v:0", "-map", "0:a:0", "-c", "copy", "-sn", "-dn",
            "-movflags", "+faststart", dst]


def build_audio_fix_command(src: str, dst: str, info: dict, folder: str | None = None,
                            length: float | None = None) -> list[str]:
    """Picture already matches: copy it, and only (re)make the sound track
    (resample/normalize, or add silence when there is none). Takes seconds.
    With `length`, the sound is padded or cut to exactly the picture's length."""
    cmd = [FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-y", "-i", src]
    if not info["has_audio"]:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
    cmd += ["-map", "0:v:0", "-map", "0:a:0" if info["has_audio"] else "1:a:0", "-c:v", "copy"]
    cmd += _audio_args(info["has_audio"], folder, length)
    cmd += ["-sn", "-dn", "-movflags", "+faststart"]
    if not info["has_audio"] and length is None:
        cmd += ["-shortest"]
    return cmd + [dst]


# H.264 High @ level 3.1 is what the normalizer writes for the station picture
# (720p30 sits at the edge of 3.1). Live Standard-channel encode uses the same
# profile, level, pixels and sound so a copy/encode join differs only in timestamps.
X264_PROFILE = "high"
X264_LEVEL = "3.1"
X264_LEVEL_IDC = int(round(float(X264_LEVEL) * 10))      # ffprobe reports 3.1 as 31
AUDIO_RATE = 44100
AUDIO_BITRATE = "128k"
AUDIO_CHANNELS = 2


def station_vfilter(pad_frames: int = 0) -> str:
    """Scale and pad to the station size, square pixels, constant fps, yuv420p."""
    extra = (f",tpad=stop_mode=clone:stop_duration={pad_frames / FPS:.6f}"
             if pad_frames > 0 else "")
    return (f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease:flags=lanczos,"
            f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,"
            f"fps={FPS}{extra},format=yuv420p")


def station_x264_args() -> list[str]:
    """libx264 options shared by the normalizer and Standard-channel live encode."""
    kf = keyframe_interval()
    gop = FPS * kf
    args = ["-c:v", "libx264", "-preset", CONVERT_PRESET, "-crf", str(CONVERT_CRF),
            "-profile:v", X264_PROFILE, "-level:v", X264_LEVEL, "-pix_fmt", "yuv420p"]
    if CONVERT_MAXRATE_KBPS > 0:
        args += ["-maxrate", f"{CONVERT_MAXRATE_KBPS}k", "-bufsize", f"{CONVERT_MAXRATE_KBPS * 2}k"]
    args += ["-g", str(gop), "-keyint_min", str(gop), "-sc_threshold", "0",
             "-force_key_frames", f"expr:gte(t,n_forced*{kf})",
             "-flags", "+cgop", "-fps_mode", "cfr"]
    return args


def station_audio_codec_args() -> list[str]:
    """AAC 44.1 kHz stereo, same bitrate as the normalizer."""
    return ["-c:a", "aac", "-b:a", AUDIO_BITRATE, "-ar", str(AUDIO_RATE),
            "-ac", str(AUDIO_CHANNELS)]


def _audio_args(has_audio: bool, folder: str | None, length: float | None) -> list[str]:
    """Output sound settings shared by the full and audio-only conversions."""
    filters = []
    if has_audio and loudnorm_for(folder):
        filters.append(f"loudnorm=I={LOUDNORM_TARGET}:TP=-1.5:LRA=11")
    filters.append("aresample=44100:async=1:first_pts=0" if length is not None else "aresample=44100")
    if length is not None:
        filters.append("apad")   # a short sound track is padded; -t below cuts to the picture
    args = ["-af", ",".join(filters), *station_audio_codec_args()]
    if length is not None:
        args += ["-t", f"{length:.6f}"]
    return args


def build_audio_command(src: str, dst: str) -> list[str]:
    """Music for separate-audio channels: AAC, 44.1 kHz stereo, volume evened out.
    Cover art and other non-audio streams are dropped. Stored in Matroska (.mka):
    ffmpeg's looping concat input can't rewind a list of audio-only MP4/M4A files,
    but loops .mka cleanly."""
    cmd = [FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-y", "-i", src,
           "-map", "0:a:0", "-vn", "-sn", "-dn", "-map_metadata", "-1"]
    af = "aresample=44100"
    if LOUDNORM:
        af = f"loudnorm=I={LOUDNORM_TARGET}:TP=-1.5:LRA=11,aresample=44100"
    cmd += ["-af", af, "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2",
            "-f", "matroska", dst]
    return cmd


def build_command(src: str, dst: str, info: dict, is_gif: bool, folder: str | None = None,
                  length: float | None = None, pad_frames: int = 0) -> list[str]:
    """Full conversion to the station spec. Keyframes land exactly every
    keyframe_interval() seconds (forced, closed GOP, no scene-cut keyframes) so HLS
    segments start on a keyframe. `length` (seconds, a whole number of frames) pins
    the output to the source's length, with the sound padded or cut to match.
    `pad_frames` repeats the last picture that many frames (the Filler length fix)."""
    cmd = [FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-y"]
    loops = 0
    if is_gif:
        dur = info.get("duration") or 0
        loops = (math.ceil(GIF_MIN_SECONDS / dur) - 1) if dur > 0 else -1
        if loops > 0 or loops == -1:
            cmd += ["-stream_loop", str(loops)]
    cmd += ["-i", src]
    has_audio = info["has_audio"] and not is_gif
    if not has_audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
    cmd += ["-map", "0:v:0", "-map", "0:a:0" if has_audio else "1:a:0",
            "-vf", station_vfilter(pad_frames)]
    if length is not None and not is_gif:
        cmd += ["-frames:v", str(round(length * FPS))]
    cmd += station_x264_args()
    cmd += _audio_args(has_audio, folder, None if is_gif else length)
    cmd += ["-map_metadata", "-1", "-movflags", "+faststart"]
    if is_gif and loops == -1:
        cmd += ["-t", str(GIF_MIN_SECONDS)]
    if not has_audio and (length is None or is_gif):
        cmd += ["-shortest"]
    cmd += [dst]
    return cmd


class Converter:
    """One worker thread; converts one file at a time so the stream keeps CPU headroom."""

    def __init__(self, session_factory, media_model):
        self.session_factory = session_factory
        self.Media = media_model
        self.q: "queue.Queue[int]" = queue.Queue()
        self._started = False
        self._lock = threading.Lock()
        self._last_sweep = 0.0

    def start(self):
        with self._lock:
            if self._started:
                return
            self._started = True
        threading.Thread(target=self._run, daemon=True, name="converter").start()
        # Re-queue only uploads interrupted by a restart (still pending or
        # mid-convert). Ready library files are left alone; a later, separately
        # approved step will batch-normalize existing media.
        db = self.session_factory()
        try:
            for m in db.query(self.Media).filter(
                    self.Media.status.in_(["pending", "converting"])).order_by(self.Media.id):
                m.status = "pending"
                self.q.put(m.id)
            db.commit()
        finally:
            db.close()

    def enqueue(self, media_id: int):
        self.q.put(media_id)

    def _run(self):
        while True:
            try:
                mid = self.q.get(timeout=SWEEP_CHECK_SECONDS)
            except queue.Empty:
                self._maybe_sweep()      # idle: a good time for the light cleanup
                continue
            try:
                self.convert(mid)
            except Exception:
                log.exception("Conversion crashed for media %s", mid)
            self._maybe_sweep()

    def _maybe_sweep(self):
        """Remove expired originals at most once an hour, and never before the
        cleanup start hour (default 5 AM Eastern). Only the age check runs: nothing
        is converted or re-hashed."""
        from app.services import policies
        if time.time() - self._last_sweep < SWEEP_INTERVAL_SECONDS:
            return
        if not policies.cleanup_window_open():
            return
        self._last_sweep = time.time()
        try:
            policies.sweep_originals(self.session_factory, self.Media,
                                     os.getenv("MEDIA_PATH", "/app/media"))
        except Exception:
            log.exception("Cleanup of expired originals failed")

    def _set(self, mid, **fields):
        db = self.session_factory()
        try:
            m = db.query(self.Media).filter(self.Media.id == mid).first()
            if not m:
                return None
            for k, v in fields.items():
                setattr(m, k, v)
            db.commit()
            return {"src": m.original_path, "dst": m.filepath,
                    "kind": getattr(m, "kind", None) or "video", "folder": m.folder}
        finally:
            db.close()

    def _duplicate_of(self, mid: int, picture_hash: str) -> tuple[int, str] | None:
        """(id, name) of another library video with this decoded picture (station-wide)."""
        db = self.session_factory()
        try:
            m = db.query(self.Media).filter(
                self.Media.id != mid, self.Media.status == "ready",
                (self.Media.source_hash == picture_hash) | (self.Media.video_hash == picture_hash)
            ).order_by(self.Media.id).first()
            return (m.id, m.original_filename or m.filename) if m else None
        finally:
            db.close()

    def convert(self, mid: int):
        paths = self._set(mid, status="converting", error=None)
        if not paths:
            return  # deleted while waiting
        src, dst = paths["src"], paths["dst"]
        if not src or not os.path.exists(src):
            self._set(mid, status="failed", error="original upload is missing")
            return
        kind = paths["kind"]
        tmp = dst + (".part.mka" if kind == "audio" else ".part.mp4")
        result = None
        try:
            if kind == "audio":
                out = probe(src, kind)
                cmd = build_audio_command(src, tmp)
                log.info("Converting media %s: %s", mid, " ".join(cmd))
                r = subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                                   timeout=CONVERT_TIMEOUT)
                if r.returncode != 0:
                    raise ValueError((r.stderr or "ffmpeg failed").strip()[-500:])
                out = probe(tmp, kind)
                out["duration"] = measure_duration(tmp, "audio") or out["duration"]
            else:
                probe(src, kind)    # unreadable -> ValueError, shown as the failure reason
                from app.services import ingest
                result = ingest.process(
                    src, tmp, paths["folder"], is_gif=src.lower().endswith(".gif"),
                    find_duplicate=lambda h: self._duplicate_of(mid, h))
                if result["outcome"] == "rejected":
                    self._set(mid, status="failed", error=result["reason"][:500],
                              outcome="rejected", changes=None,
                              source_hash=result["source_hash"], video_hash=None,
                              spec_stamp=None, note=None, duplicate_of=None, duplicate_name=None)
                    log.warning("Media %s rejected: %s", mid, result["reason"])
                    return
                out = probe(tmp, kind)
            os.replace(tmp, dst)
        except (ValueError, OSError, subprocess.TimeoutExpired) as e:
            if os.path.exists(tmp):
                os.remove(tmp)
            log.warning("Conversion failed for media %s: %s", mid, e)
            self._set(mid, status="failed", error=str(e)[:500])
            return
        keep = KEEP_ORIGINALS_DAYS > 0
        expires = time.time() + KEEP_ORIGINALS_DAYS * 86400 if keep else None
        if not keep:
            try:
                os.remove(src)
            except OSError as e:
                log.warning("Could not remove original %s: %s", src, e)
        fields = {}
        if result is not None:
            dup = result.get("duplicate")
            fields = {"outcome": result["outcome"],
                      "changes": json.dumps(result["changes"]) if result["changes"] else None,
                      "source_hash": result["source_hash"], "video_hash": result["video_hash"],
                      "spec_stamp": result["stamp"], "note": result.get("note"),
                      "duplicate_of": dup[0] if dup else None,
                      "duplicate_name": dup[1] if dup else None, "duplicate_ok": False}
        if self._set(mid, status="ready", error=None, duration=out["duration"],
                     duration_source="measured" if out["duration"] else None,
                     original_path=src if keep else None, original_expires=expires,
                     **fields) is None:
            # Deleted while converting: clean up the result too.
            for p in (dst, src):
                if p and os.path.exists(p):
                    os.remove(p)
        log.info("Media %s ready (%.1fs)", mid, out["duration"] or 0)
