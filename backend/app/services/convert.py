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
from fractions import Fraction
import subprocess
import threading

log = logging.getLogger("reztv.convert")

FFMPEG_BIN = os.getenv("FFMPEG_BIN", "ffmpeg")
FFPROBE_BIN = os.getenv("FFPROBE_BIN", "ffprobe")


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
KEEP_ORIGINALS = _bool("KEEP_ORIGINALS", False)
CONVERT_PRESET = os.getenv("CONVERT_PRESET", "veryfast")
CONVERT_CRF = os.getenv("CONVERT_CRF", "20")
CONVERT_TIMEOUT = int(os.getenv("CONVERT_TIMEOUT_SECONDS", "21600"))  # 6 hours
# Uploads that already match the station format (MP4, H.264 yuv420p, AAC, station
# size and a constant frame rate of exactly STATION_FPS) are only remuxed (stream
# copy + faststart), not re-encoded. Anything else (29.97 fps, variable frame rate,
# other sizes...) is re-encoded to the station spec.
SKIP_MATCHING = _bool("CONVERT_SKIP_MATCHING", True)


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


def build_audio_fix_command(src: str, dst: str, info: dict) -> list[str]:
    """Picture already matches: copy it, and only (re)make the sound track
    (resample/normalize, or add silence when there is none). Takes seconds."""
    cmd = [FFMPEG_BIN, "-hide_banner", "-loglevel", "error", "-y", "-i", src]
    if not info["has_audio"]:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
    cmd += ["-map", "0:v:0", "-map", "0:a:0" if info["has_audio"] else "1:a:0", "-c:v", "copy"]
    if info["has_audio"] and LOUDNORM:
        cmd += ["-af", f"loudnorm=I={LOUDNORM_TARGET}:TP=-1.5:LRA=11,aresample=44100"]
    cmd += ["-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2", "-sn", "-dn",
            "-movflags", "+faststart"]
    if not info["has_audio"]:
        cmd += ["-shortest"]
    return cmd + [dst]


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


def build_command(src: str, dst: str, info: dict, is_gif: bool) -> list[str]:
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
    vf = (f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease:flags=lanczos,"
          f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,"
          f"fps={FPS},format=yuv420p")
    cmd += ["-map", "0:v:0", "-map", "0:a:0" if has_audio else "1:a:0", "-vf", vf]
    if has_audio and LOUDNORM:
        cmd += ["-af", f"loudnorm=I={LOUDNORM_TARGET}:TP=-1.5:LRA=11,aresample=44100"]
    cmd += ["-c:v", "libx264", "-preset", CONVERT_PRESET, "-crf", str(CONVERT_CRF),
            "-profile:v", "high", "-pix_fmt", "yuv420p",
            "-g", str(FPS * 2), "-keyint_min", str(FPS * 2), "-sc_threshold", "0",
            "-fps_mode", "cfr",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
            "-movflags", "+faststart"]
    if is_gif and loops == -1:
        cmd += ["-t", str(GIF_MIN_SECONDS)]
    if not has_audio:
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

    def start(self):
        with self._lock:
            if self._started:
                return
            self._started = True
        threading.Thread(target=self._run, daemon=True, name="converter").start()
        # Re-queue anything interrupted by a restart.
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
            mid = self.q.get()
            try:
                self.convert(mid)
            except Exception:
                log.exception("Conversion crashed for media %s", mid)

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
                    "kind": getattr(m, "kind", None) or "video"}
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
        try:
            info = probe(src, kind)
            if kind == "audio":
                cmd = build_audio_command(src, tmp)
            else:
                is_gif = src.lower().endswith(".gif")
                plan = conform_plan(probe_streams(src) if SKIP_MATCHING else {}, src)
                if plan["action"] == "remux":
                    log.info("Media %s already matches station format; remuxing only", mid)
                    cmd = build_remux_command(src, tmp)
                elif plan["action"] == "audio_fix":
                    log.info("Media %s picture matches station format; copying video, "
                             "converting audio only: %s", mid, plan["reason"])
                    cmd = build_audio_fix_command(src, tmp, info)
                else:
                    log.info("Media %s needs re-encode: %s", mid, plan["reason"])
                    cmd = build_command(src, tmp, info, is_gif)
            log.info("Converting media %s: %s", mid, " ".join(cmd))
            r = subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                               timeout=CONVERT_TIMEOUT)
            if r.returncode != 0:
                raise ValueError((r.stderr or "ffmpeg failed").strip()[-500:])
            out = probe(tmp, kind)
            if kind == "audio":
                out["duration"] = measure_duration(tmp, "audio") or out["duration"]
            os.replace(tmp, dst)
        except (ValueError, OSError, subprocess.TimeoutExpired) as e:
            if os.path.exists(tmp):
                os.remove(tmp)
            log.warning("Conversion failed for media %s: %s", mid, e)
            self._set(mid, status="failed", error=str(e)[:500])
            return
        keep = KEEP_ORIGINALS
        if not keep:
            try:
                os.remove(src)
            except OSError as e:
                log.warning("Could not remove original %s: %s", src, e)
        if self._set(mid, status="ready", error=None, duration=out["duration"],
                     duration_source="measured" if out["duration"] else None,
                     original_path=src if keep else None) is None:
            # Deleted while converting: clean up the result too.
            for p in (dst, src):
                if p and os.path.exists(p):
                    os.remove(p)
        log.info("Media %s ready (%.1fs)", mid, out["duration"] or 0)
