"""ffmpeg stream management with supervision, auto-restart and per-channel logs."""
import logging
import os
import random
import signal
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable

from app.services.overlay import OverlayTicker, drawtext_filters, item_at
from app.services.playtrack import PlayTracker
from app.services.rotation import plan_block, track_seconds

log = logging.getLogger("reztv.hls")

HLS_PATH = os.getenv("HLS_PATH", "/app/hls")
MEDIA_PATH = os.getenv("MEDIA_PATH", "/app/media")
LOG_PATH = os.getenv("LOG_PATH", "/app/logs")
LOG_MAX_BYTES = int(os.getenv("STREAM_LOG_MAX_KB", "1024")) * 1024
LOG_BACKUPS = 2
BACKOFF_START = float(os.getenv("STREAM_BACKOFF_START", "2"))
BACKOFF_MAX = float(os.getenv("STREAM_BACKOFF_MAX", "300"))
STABLE_SECONDS = float(os.getenv("STREAM_STABLE_SECONDS", "60"))
FFMPEG_BIN = os.getenv("FFMPEG_BIN", "ffmpeg")
# Separate-audio channels: even out music volume live as well (music is already
# normalized once on upload, so this is off by default; it costs a little CPU).
STREAM_AUDIO_LOUDNORM = os.getenv("STREAM_AUDIO_LOUDNORM", "false").strip().lower() in {
    "1", "true", "yes", "on"}
STREAM_LOUDNORM_TARGET = float(os.getenv("STATION_LOUDNORM_TARGET", "-16"))
# Separate-audio channels play music in sessions of whole songs of about this length;
# between sessions ffmpeg restarts on a song boundary and the HLS playlist continues.
AUDIO_SESSION_MINUTES = max(1.0, float(os.getenv("AUDIO_SESSION_MINUTES", "60")))
# Standard channels: how video is put on air (see plan_runs). A channel's own setting wins;
# this is the station default. auto = copy files already in station format, encode the rest.
ENGINES = ("auto", "copy", "encode")
COPY_BACKOFF_MAX = float(os.getenv("STREAM_COPY_BACKOFF_MAX", "30"))


def station_engine() -> str:
    """The station default playout mode (STREAM_ENGINE), read when used so tests can override it."""
    raw = os.getenv("STREAM_ENGINE", "encode").strip().lower() or "encode"
    if raw not in ENGINES:
        log.warning("STREAM_ENGINE=%r is not one of %s; using encode", raw, "/".join(ENGINES))
        return "encode"
    return raw


def effective_engine(src: dict) -> str:
    """A channel's own mode, else the station default."""
    own = (src.get("engine") or "").strip().lower()
    return own if own in ENGINES else station_engine()

# HLS segment length in seconds. Keyframes stay every 2 seconds (see _VIDEO_OUT).
# An explicit STATION_HLS_TIME in the environment always wins.
DEFAULT_HLS_TIME = 4
DEFAULT_KEYFRAME_INTERVAL = 2


def hls_time() -> int:
    """Seconds per HLS segment; read at command-build time so tests can override it."""
    raw = os.getenv("STATION_HLS_TIME", "").strip()
    if not raw:
        return DEFAULT_HLS_TIME
    try:
        value = int(raw)
    except ValueError:
        raise RuntimeError(f"STATION_HLS_TIME must be a whole number of seconds, got {raw!r}")
    if value < 1:
        raise RuntimeError("STATION_HLS_TIME must be at least 1")
    return value

# playlist_id -> _Channel
running_processes: dict[int, "_Channel"] = {}
_lock = threading.Lock()


def log_file(playlist_id: int) -> Path:
    return Path(LOG_PATH) / f"channel_{playlist_id}.log"


class _RotatingWriter:
    """Size-capped log file: channel_N.log, rotated to .1, .2."""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._f = open(path, "a", encoding="utf-8", errors="replace")

    def write(self, line: str):
        with self._lock:
            self._f.write(line if line.endswith("\n") else line + "\n")
            self._f.flush()
            if self._f.tell() >= LOG_MAX_BYTES:
                self._rotate()

    def _rotate(self):
        self._f.close()
        for i in range(LOG_BACKUPS, 0, -1):
            src = self.path if i == 1 else self.path.with_suffix(f".log.{i-1}")
            dst = self.path.with_suffix(f".log.{i}")
            if src.exists():
                os.replace(src, dst)
        self._f = open(self.path, "a", encoding="utf-8", errors="replace")

    def close(self):
        with self._lock:
            self._f.close()


_VIDEO_FILTER = "fps=30,format=yuv420p"
_VIDEO_OUT = [
    "-vf", _VIDEO_FILTER,
    "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
    "-profile:v", "main", "-crf", "22", "-g", "60", "-keyint_min", "60",
    "-sc_threshold", "0", "-force_key_frames", "expr:gte(t,n_forced*2)",
    "-vsync", "cfr",
]
_AUDIO_OUT = ["-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"]


def _hls_out(stream_dir: Path, output_m3u8: Path) -> list[str]:
    # append_list + discont_start: when a mixed channel switches between a program
    # and a filler block, the next ffmpeg continues the same playlist and segment
    # numbering and marks the join, so viewers keep watching across the switch.
    return [
        "-f", "hls", "-hls_time", str(hls_time()), "-hls_list_size", "10",
        "-hls_flags", "delete_segments+append_list+omit_endlist+independent_segments+discont_start",
        "-hls_segment_filename", str(stream_dir / "segment_%03d.ts"),
        str(output_m3u8),
    ]


def _standard_encode_parts() -> tuple[str, list[str], list[str]]:
    """Picture filter, x264 args and audio codec args for Standard-channel live
    encode. Taken from convert so they match the normalizer (High @ 3.1, same
    pixels and sound). Mixed, overlay and separate-audio use _VIDEO_OUT (Main,
    zerolatency) and are not changed."""
    from app.services import convert as C
    return C.station_vfilter(), C.station_x264_args(), C.station_audio_codec_args()


def _build_cmd(concat_file: Path, stream_dir: Path, output_m3u8: Path,
               loop: bool = True) -> list[str]:
    """Mixed-channel program slot: each video plays with its own sound.
    loop=False plays the list once and exits (a program slot on a mixed channel).
    Unchanged since before copy playout (Main profile, zerolatency); Standard
    channels use _build_standard_encode_cmd."""
    return [
        FFMPEG_BIN, "-hide_banner", "-loglevel", "warning",
        "-re", "-f", "concat", "-safe", "0", "-stream_loop", "-1" if loop else "0",
        "-i", str(concat_file),
        *_VIDEO_OUT,
        "-af", "aresample=44100",
        *_AUDIO_OUT,
        *_hls_out(stream_dir, output_m3u8),
    ]


def _build_standard_encode_cmd(concat_file: Path, stream_dir: Path, output_m3u8: Path,
                               loop: bool = True) -> list[str]:
    """Standard channel live encode: the same H.264 profile, level, pixels and audio as
    a normalized file, so a copy/encode join differs only in timestamps. Only Standard
    channels use this; Mixed, separate-audio and overlay keep the commands they had
    before copy playout (_build_cmd, _build_separate_audio_cmd)."""
    vf, x264, audio = _standard_encode_parts()
    return [
        FFMPEG_BIN, "-hide_banner", "-loglevel", "warning",
        "-re", "-f", "concat", "-safe", "0", "-stream_loop", "-1" if loop else "0",
        "-i", str(concat_file),
        "-vf", vf,
        *x264,
        "-af", "aresample=44100",
        *audio,
        *_hls_out(stream_dir, output_m3u8),
    ]


def _build_copy_cmd(concat_file: Path, stream_dir: Path, output_m3u8: Path,
                    loop: bool = True) -> list[str]:
    """Standard channel, files already in station format: no decoding or encoding, the
    video and sound are copied into the same HLS output as the encode path (same segment
    length, same playlist options), so the two can follow each other on one channel."""
    return [
        FFMPEG_BIN, "-hide_banner", "-loglevel", "warning",
        "-re", "-f", "concat", "-safe", "0", "-stream_loop", "-1" if loop else "0",
        "-i", str(concat_file),
        "-map", "0:v:0", "-map", "0:a:0", "-c", "copy",
        *_hls_out(stream_dir, output_m3u8),
    ]


_FIT_CACHE: dict = {}


def copy_unfit_reason(path: str) -> str | None:
    """Why a file that is stamped may still not be copied: its actual H.264 profile and
    level (read from the file, not from the database) are not the station's High @ 3.1.
    None means it is fine to copy. Cached per file version, so a channel restart does
    not probe the whole list again."""
    from app.services import convert as C
    try:
        st = os.stat(path)
    except OSError:
        return "file is missing"
    key = (path, st.st_mtime_ns, st.st_size)
    if key not in _FIT_CACHE:
        details = C.probe_streams(path)
        vids = [s for s in details.get("streams") or [] if s.get("codec_type") == "video"
                and not (s.get("disposition") or {}).get("attached_pic")]
        if len(_FIT_CACHE) > 5000:
            _FIT_CACHE.clear()
        _FIT_CACHE[key] = ("cannot read the video stream" if not vids else
                           C.profile_level_problem(vids[0].get("profile"), vids[0].get("level")))
    return _FIT_CACHE[key]


def vet_stamped(src: dict) -> dict:
    """A copy of `src` whose `video_stamped` is False for any stamped file whose real
    profile/level do not match the station (reason in `video_unfit`), so auto/copy
    live-encode it instead. Only stamped files are probed."""
    stamped = list(src.get("video_stamped") or [])
    unfit = {}
    for i, f in enumerate(src.get("video") or []):
        if i < len(stamped) and stamped[i]:
            why = copy_unfit_reason(f)
            if why:
                stamped[i] = False
                unfit[i] = why
    return {**src, "video_stamped": stamped, "video_unfit": unfit}


def plan_runs(src: dict, engine: str, blocked=()) -> list[dict]:
    """Split a standard channel's list into runs, in order. Each run is a stretch of
    neighbouring files that go on air the same way: {"engine": "copy"|"encode",
    "files": [...], "fallbacks": [(file, reason), ...]}.
    - encode: one run, every file live-encoded (the way channels always worked).
    - auto / copy: a file is copied only when it is stamped with the current station
      spec (src["video_stamped"]) and has not failed to copy earlier in this session
      (`blocked`, auto only); every other file is live-encoded, with the reason noted.
    A list that is all one kind is one run, so ffmpeg is not restarted. Only a change
    between kinds starts a new ffmpeg (the HLS playlist carries on, marked discontinuous)."""
    files = list(src["video"])
    if engine == "encode" or not files:
        return [{"engine": "encode", "files": files, "fallbacks": []}] if files else []
    stamped = list(src.get("video_stamped") or [])
    runs: list[dict] = []
    for i, f in enumerate(files):
        reason = None
        if not (i < len(stamped) and stamped[i]):
            reason = (src.get("video_unfit") or {}).get(i) or "not stamped with the current station spec"
        elif f in blocked:
            reason = "copy failed earlier"
        kind = "encode" if reason else "copy"
        if not runs or runs[-1]["engine"] != kind:
            runs.append({"engine": kind, "files": [], "fallbacks": []})
        runs[-1]["files"].append(f)
        if reason:
            runs[-1]["fallbacks"].append((f, reason))
    return runs


def _video_out(overlay: tuple[Path, Path] | None) -> list[str]:
    """Video encoder options; with overlay=(id_file, song_file) the media ID and
    song title are drawn on the picture."""
    if not overlay:
        return list(_VIDEO_OUT)
    out = list(_VIDEO_OUT)
    out[1] = f"{_VIDEO_FILTER},{drawtext_filters(*overlay)}"
    return out


def _build_separate_audio_cmd(video_concat: Path, audio_concat: Path,
                              stream_dir: Path, output_m3u8: Path,
                              duration: float | None = None,
                              overlay: tuple[Path, Path] | None = None,
                              audio_loop: bool = False) -> list[str]:
    """Separate-audio playback: two inputs read in real time. Picture comes from the
    video list (looped; its sound is dropped), sound from the audio list. The lists
    switch items independently, so a song keeps playing across video changes.

    The audio list holds whole songs and is played once (audio_loop=False): with
    -shortest, ffmpeg stops when the last song ends, so a block or session always
    ends on a song boundary and no song is cut off. (-shortest_buf_duration keeps
    ffmpeg from running ~10 s past the end of the music.) `duration` is only a
    hard cap and is not used for normal playback."""
    # Plain resample, no async= padding: the concat input already gives continuous
    # timestamps, and async=1 was measured to insert ~0.1 s dropouts on loop.
    af = "aresample=44100"
    if STREAM_AUDIO_LOUDNORM:
        af = f"loudnorm=I={STREAM_LOUDNORM_TARGET}:TP=-1.5:LRA=11,{af}"
    return [
        FFMPEG_BIN, "-hide_banner", "-loglevel", "warning",
        "-re", "-f", "concat", "-safe", "0", "-stream_loop", "-1",
        "-i", str(video_concat),
        "-re", "-f", "concat", "-safe", "0", *(["-stream_loop", "-1"] if audio_loop else []),
        "-i", str(audio_concat),
        "-map", "0:v:0", "-map", "1:a:0",
        *_video_out(overlay),
        "-af", af,
        *_AUDIO_OUT,
        *([] if audio_loop else ["-shortest", "-shortest_buf_duration", "1"]),
        *(["-t", f"{duration:.0f}"] if duration else []),
        *_hls_out(stream_dir, output_m3u8),
    ]


DEFAULT_FILLER_SECONDS = 30 * 60


def _normalize_source(src) -> dict:
    """get_files may return a plain list (standard channel) or
    {"mode": ..., "video": [...], "audio": [...]}."""
    if isinstance(src, dict):
        return {"mode": src.get("mode") or "standard",
                "video": list(src.get("video") or []),
                "audio": list(src.get("audio") or []),
                "filler": list(src.get("filler") or []),
                "filler_seconds": float(src.get("filler_seconds") or DEFAULT_FILLER_SECONDS),
                "overlay": bool(src.get("overlay", False)),
                # Standard channels: this channel's playout mode ("" = station default),
                # and per video file: stamped with the current station spec?
                "engine": str(src.get("engine") or ""),
                "video_stamped": [bool(x) for x in (src.get("video_stamped") or [])],
                # Optional per-file info ({"id", "title", "duration"}), same order as the lists.
                "video_meta": list(src.get("video_meta") or []),
                "audio_meta": list(src.get("audio_meta") or []),
                "filler_meta": list(src.get("filler_meta") or []),
                # Music rotation settings and recent plays (newest first), see rotation.py.
                "rotation": dict(src.get("rotation") or {}),
                "recent": list(src.get("recent") or [])}
    return {"mode": "standard", "video": list(src or []), "audio": [], "filler": [],
            "filler_seconds": DEFAULT_FILLER_SECONDS, "overlay": False,
            "engine": "", "video_stamped": [],
            "video_meta": [], "audio_meta": [], "filler_meta": [], "rotation": {}, "recent": []}


def _meta(src: dict, key: str, files: list[str]) -> list[dict]:
    meta = src.get(f"{key}_meta") or []
    return meta if len(meta) == len(src[key]) else [{"title": os.path.basename(f)} for f in files]


def _source_problem(src: dict) -> str | None:
    if src["mode"] == "mixed":
        if not src["video"] and not (src["filler"] and src["audio"]):
            return "Channel has no ready programs, and no filler clips plus music"
        return None
    if not src["video"]:
        return "Channel has no ready videos"
    if src["mode"] == "separate_audio" and not src["audio"]:
        return "Channel has no ready audio tracks"
    return None


def _has_filler(src: dict) -> bool:
    return bool(src["filler"] and src["audio"] and src["filler_seconds"] > 0)


def next_mixed_slot(src: dict, phase: str | None, program_idx: int) -> tuple[str, int]:
    """Mixed channel sequencing: program, filler block, program, filler block...
    phase is what just finished (None at start). Returns (next_phase, program_idx);
    program_idx is the program to play next. With no programs only filler plays,
    with no filler (or no music) programs play back to back."""
    has_programs, has_filler = bool(src["video"]), _has_filler(src)
    if phase == "program":
        program_idx += 1
        if has_filler:
            return "filler", program_idx
    elif phase is None and not has_programs:
        return "filler", program_idx
    if phase == "filler" and not has_programs:
        return "filler", program_idx
    return "program", program_idx % max(len(src["video"]), 1)


def plan_music(src: dict, target_seconds: float, now: float | None = None,
               rng: random.Random | None = None) -> list[dict]:
    """Whole songs for the next block/session: [{"id", "title", "duration", "path"}]."""
    pool = []
    for i, (path, meta) in enumerate(zip(src["audio"], _meta(src, "audio", src["audio"]))):
        pool.append({**meta, "id": meta.get("id", f"#{i}"), "path": path})
    rot = src.get("rotation") or {}
    return plan_block(pool, src.get("recent") or [], target_seconds,
                      shuffle=bool(rot.get("shuffle")),
                      gap_tracks=int(rot.get("gap_tracks", 10) or 0),
                      gap_minutes=int(rot.get("gap_minutes", 60) or 0),
                      now=time.time() if now is None else now, rng=rng)


def _write_concat(path: Path, files: list[str]):
    with open(path, "w") as f:
        for media in files:
            safe_path = media.replace("'", "'\\''")
            f.write(f"file '{safe_path}'\n")


class _HistoryTee:
    """Passes play events to the real recorder (database) and keeps the last few
    plays in memory, so rotation works even when no recorder is configured."""

    def __init__(self, recorder, keep: int = 200):
        self.recorder = recorder
        self.recent: deque = deque(maxlen=keep)   # newest first

    def started(self, playlist_id, song, mode, started_at):
        row = {"media_id": song.get("id"), "started_at": started_at, "outcome": "playing"}
        self.recent.appendleft(row)
        token = None
        if self.recorder:
            try:
                token = self.recorder.started(playlist_id, song, mode, started_at)
            except Exception:
                log.exception("Could not record play start")
        return (row, token)

    def finished(self, token, outcome, played_seconds, reason, ended_at):
        row, inner = token
        row["outcome"] = outcome
        if self.recorder and inner is not None:
            self.recorder.finished(inner, outcome, played_seconds, reason, ended_at)


class _Channel:
    def __init__(self, playlist_id: int, get_files: Callable[[], list[str]], recorder=None):
        self.playlist_id = playlist_id
        self.get_files = get_files
        self.history = _HistoryTee(recorder)   # play history (see playtrack.py)
        self.tracker: PlayTracker | None = None
        self.songs: list[dict] = []    # music planned for the current ffmpeg run
        self.video_next = 0            # separate-audio: clip to start the next session on
        self._video_plan: tuple[int, list[dict]] | None = None
        self.stop_event = threading.Event()
        self.process: subprocess.Popen | None = None
        self.restarts = 0
        self.last_exit: int | None = None
        self.logger = _RotatingWriter(log_file(playlist_id))
        self.phase: str | None = None   # mixed channels: "program" or "filler"
        self.program_idx = 0
        self.block = 0
        self.overlay: OverlayTicker | None = None
        # Standard channels (see plan_runs): which run is on air, how it is encoded,
        # and files whose copy run failed (live-encoded until the channel restarts).
        self.engine = "encode"
        self.run_idx = 0
        self.runs_n = 1
        self.run_engine = "encode"
        self.run_files: list[str] = []
        self.copy_blocked: set[str] = set()
        self._fresh = True             # clear old HLS files only on the first start
        self.thread = threading.Thread(target=self._supervise, daemon=True,
                                       name=f"stream-{playlist_id}")

    # --- process control ---
    def _prepare(self, src: dict) -> list[str]:
        stream_dir = Path(HLS_PATH) / f"playlist_{self.playlist_id}"
        stream_dir.mkdir(parents=True, exist_ok=True)
        if self._fresh:
            self._clear(stream_dir)
            self._fresh = False
        out = stream_dir / "index.m3u8"
        video_concat = stream_dir / "playlist.txt"
        if src["mode"] == "mixed":
            if self.phase == "filler":
                order = list(range(len(src["filler"])))
                random.shuffle(order)
                clips = [src["filler"][i] for i in order]
                clip_meta = [_meta(src, "filler", src["filler"])[i] for i in order]
                # Whole songs adding up to about the block length; the block ends
                # when the last song ends (never in the middle of a song).
                self.songs = plan_music(src, src["filler_seconds"])
                _write_concat(video_concat, clips)
                audio_concat = stream_dir / "audio.txt"
                _write_concat(audio_concat, [t["path"] for t in self.songs])
                return _build_separate_audio_cmd(
                    video_concat, audio_concat, stream_dir, out,
                    overlay=self._overlay(src, stream_dir, clip_meta, self.songs))
            _write_concat(video_concat, [src["video"][self.program_idx]])
            return _build_cmd(video_concat, stream_dir, out, loop=False)
        if src["mode"] == "separate_audio":
            # A session of whole songs (about AUDIO_SESSION_MINUTES); the video list
            # carries on from the clip after the one on screen when the last session ended.
            self.songs = plan_music(src, AUDIO_SESSION_MINUTES * 60)
            n = len(src["video"])
            k = self.video_next % n
            videos = src["video"][k:] + src["video"][:k]
            vmeta = _meta(src, "video", src["video"])
            vmeta = vmeta[k:] + vmeta[:k]
            self._video_plan = (k, vmeta)
            _write_concat(video_concat, videos)
            audio_concat = stream_dir / "audio.txt"
            _write_concat(audio_concat, [t["path"] for t in self.songs])
            return _build_separate_audio_cmd(
                video_concat, audio_concat, stream_dir, out,
                overlay=self._overlay(src, stream_dir, vmeta, self.songs))
        self.engine = effective_engine(src)
        if self.engine != "encode":
            src = vet_stamped(src)      # a stamp is not enough: the file itself must be High@3.1
        runs = plan_runs(src, self.engine, self.copy_blocked)
        self.runs_n = len(runs)
        run = runs[self.run_idx % len(runs)]
        self.run_engine, self.run_files = run["engine"], list(run["files"])
        self._log_plan(runs, run)
        _write_concat(video_concat, run["files"])
        build = _build_copy_cmd if run["engine"] == "copy" else _build_standard_encode_cmd
        # One run loops forever in one ffmpeg; several runs play one after the other.
        return build(video_concat, stream_dir, out, loop=len(runs) == 1)

    def _log_plan(self, runs: list[dict], run: dict):
        n_copy = sum(len(r["files"]) for r in runs if r["engine"] == "copy")
        n_all = sum(len(r["files"]) for r in runs)
        self.logger.write(f"Playout mode {self.engine}: {n_copy} of {n_all} files can be copied; "
                          f"this run: {run['engine']} ({len(run['files'])} files), "
                          f"run {self.run_idx % len(runs) + 1} of {len(runs)}")
        for f, reason in run["fallbacks"]:
            self.logger.write(f"Live encode for {os.path.basename(f)}: {reason}")
        fb = sum(len(r["fallbacks"]) for r in runs)
        if fb and self.engine != "encode":
            log.info("Channel %s: %d file(s) use live encode instead of copy (%s mode)",
                     self.playlist_id, fb, self.engine)

    def _music_run(self, src: dict) -> bool:
        return src["mode"] == "separate_audio" or (
            src["mode"] == "mixed" and self.phase == "filler")

    def _end_run(self, src: dict, completed: bool, reason: str | None, elapsed: float):
        """Close the play history for this ffmpeg run and remember where the video was."""
        if self.tracker:
            self.tracker.finish(completed, reason)
            self.tracker = None
        if src["mode"] == "separate_audio" and self._video_plan:
            k, vmeta = self._video_plan
            on_screen = item_at([m.get("duration") for m in vmeta], elapsed)
            self.video_next = k + on_screen + 1
            self._video_plan = None

    def _overlay(self, src: dict, stream_dir: Path, clips: list[dict],
                 songs: list[dict]) -> tuple[Path, Path] | None:
        """Set up the on-screen media ID / song title for this run (if enabled)."""
        if not src.get("overlay"):
            return None
        files = (stream_dir / "overlay_id.txt", stream_dir / "overlay_song.txt")
        self.overlay = OverlayTicker(files[0], files[1], clips, songs)
        return files

    def _stop_overlay(self):
        if self.overlay:
            self.overlay.stop()
            self.overlay = None

    @staticmethod
    def _clear(stream_dir: Path):
        for pattern in ("*.ts", "*.m3u8"):
            for f in stream_dir.glob(pattern):
                try:
                    f.unlink()
                except FileNotFoundError:
                    pass
                except OSError as e:
                    log.warning("Could not remove old HLS file %s: %s", f, e)

    def _spawn(self, src: dict):
        self._stop_overlay()
        self.songs = []
        cmd = self._prepare(src)
        planned = sum(track_seconds(t) for t in self.songs) / 60
        extra = (f", session of {len(self.songs)} songs ({planned:.1f} min)"
                 f" from {len(src['audio'])} audio tracks"
                 if src["mode"] == "separate_audio" else "")
        if src["mode"] == "mixed":
            extra = (f", now {self.phase} block #{self.block}"
                     f" ({len(src['filler'])} filler clips, {len(self.songs)} of"
                     f" {len(src['audio'])} tracks = {planned:.1f} min,"
                     f" target {src['filler_seconds'] / 60:g} min)" if self.phase == "filler"
                     else f", now program {self.program_idx + 1} of {len(src['video'])}")
        self.logger.write(f"=== {time.strftime('%Y-%m-%d %H:%M:%S')} starting ffmpeg "
                          f"(mode {src['mode']}: {len(src['video'])} videos{extra}, "
                          f"restart #{self.restarts}) ===")
        self.process = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, text=True, errors="replace",
            preexec_fn=os.setsid,
        )
        proc = self.process
        if self.overlay:
            self.overlay.start()
        if self.songs:
            self.tracker = PlayTracker(self.playlist_id, src["mode"], self.songs, self.history)
            self.tracker.start()
        threading.Thread(target=self._pump, args=(proc,), daemon=True).start()

    def _pump(self, proc: subprocess.Popen):
        for line in proc.stderr:
            self.logger.write(line.rstrip("\n"))

    def _kill(self):
        proc = self.process
        if not proc or proc.poll() is not None:
            return
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            proc.wait(timeout=10)
        except ProcessLookupError:
            pass
        except subprocess.TimeoutExpired:
            log.warning("ffmpeg for channel %s ignored SIGTERM, killing", self.playlist_id)
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except ProcessLookupError:
                pass

    def _supervise(self):
        backoff = BACKOFF_START
        while not self.stop_event.is_set():
            try:
                files = _normalize_source(self.get_files())
            except Exception:
                log.exception("Channel %s: could not load playlist", self.playlist_id)
                files = _normalize_source([])
            if not files["recent"]:
                # No stored history (no database recorder): use this run's own plays.
                files["recent"] = list(self.history.recent)
            problem = _source_problem(files)
            if problem:
                self.logger.write(f"{problem}; waiting before retry")
                self.stop_event.wait(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX)
                continue
            if files["mode"] == "mixed" and self.phase is None:
                self.phase, self.program_idx = next_mixed_slot(files, None, 0)
            elif files["mode"] == "mixed":
                # The lists may have changed since the last slot; stay in range.
                if self.phase == "program" and not files["video"]:
                    self.phase = "filler"
                elif self.phase == "filler" and not _has_filler(files):
                    self.phase = "program"
                self.program_idx %= max(len(files["video"]), 1)
            started = time.monotonic()
            try:
                self._spawn(files)
            except OSError as e:
                self.logger.write(f"Could not start ffmpeg: {e}")
                log.error("Channel %s: could not start ffmpeg: %s", self.playlist_id, e)
            else:
                while self.process.poll() is None and not self.stop_event.is_set():
                    if self.tracker:
                        self.tracker.tick()
                    self.stop_event.wait(1)
                if self.stop_event.is_set():
                    self._kill()
                    self._end_run(files, False, "channel stopped or restarted",
                                  time.monotonic() - started)
                    break
                self.last_exit = self.process.returncode
                self._end_run(files, self.last_exit == 0 and self._music_run(files),
                              f"ffmpeg exited with code {self.last_exit}",
                              time.monotonic() - started)
                if files["mode"] == "separate_audio" and self.last_exit == 0:
                    # Music session ended on a song boundary: start the next one now.
                    self.logger.write("Music session finished; starting the next one")
                    backoff = BACKOFF_START
                    continue
                if files["mode"] == "standard" and self.last_exit == 0 and self.runs_n > 1:
                    # A copy or encode run of a mixed list finished: the next kind follows.
                    self.run_idx += 1
                    self.logger.write("Run finished; starting the next one")
                    backoff = BACKOFF_START
                    continue
                if (files["mode"] == "standard" and self.last_exit != 0
                        and self.run_engine == "copy" and self.engine == "auto"):
                    # Copying failed: these files go on air by live encode instead.
                    self.copy_blocked.update(self.run_files)
                    self.logger.write(f"Copy failed (ffmpeg code {self.last_exit}); "
                                      f"{len(self.run_files)} file(s) use live encode "
                                      f"until the channel is restarted")
                    log.warning("Channel %s: copy playout failed, falling back to live encode "
                                "for %d file(s)", self.playlist_id, len(self.run_files))
                    backoff = BACKOFF_START
                if files["mode"] == "mixed" and self.last_exit == 0:
                    # Slot finished normally: go straight to the next one.
                    if self.phase == "filler":
                        self.block += 1
                    self.phase, self.program_idx = next_mixed_slot(
                        files, self.phase, self.program_idx)
                    self.logger.write(f"Slot finished; next: {self.phase}")
                    backoff = BACKOFF_START
                    continue
                msg = f"ffmpeg exited with code {self.last_exit}"
                self.logger.write(msg)
                log.warning("Channel %s: %s", self.playlist_id, msg)
            if time.monotonic() - started >= STABLE_SECONDS:
                backoff = BACKOFF_START
            self.restarts += 1
            self.logger.write(f"Restarting in {backoff:.0f}s")
            self.stop_event.wait(backoff)
            backoff = min(backoff * 2, COPY_BACKOFF_MAX if self.run_engine == "copy" else BACKOFF_MAX)
        self._kill()
        self._stop_overlay()
        self.logger.write(f"=== {time.strftime('%Y-%m-%d %H:%M:%S')} stopped ===")
        self.logger.close()

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self._kill()
        self.thread.join(timeout=15)


def start_playlist_stream(playlist_id: int, get_files: Callable[[], list[str]],
                          recorder=None) -> str:
    """Start (or restart) a supervised stream. get_files is called on every
    (re)start so playlist edits are picked up after a crash. recorder (optional)
    writes the play history."""
    problem = _source_problem(_normalize_source(get_files()))
    if problem:
        raise ValueError(problem)
    stop_playlist_stream(playlist_id)
    ch = _Channel(playlist_id, get_files, recorder)
    with _lock:
        running_processes[playlist_id] = ch
    ch.start()
    return str(Path(HLS_PATH) / f"playlist_{playlist_id}" / "index.m3u8")


def stop_playlist_stream(playlist_id: int):
    with _lock:
        ch = running_processes.pop(playlist_id, None)
    if ch:
        ch.stop()


def stream_status(playlist_id: int) -> dict:
    ch = running_processes.get(playlist_id)
    if not ch:
        return {"running": False}
    alive = ch.process is not None and ch.process.poll() is None
    tr = ch.tracker
    now_playing = (tr.songs[tr.idx].get("title") if tr and 0 <= tr.idx < len(tr.songs) else None)
    return {"running": True, "ffmpeg_alive": alive, "restarts": ch.restarts,
            "last_exit_code": ch.last_exit, "slot": ch.phase, "now_playing": now_playing,
            "engine": ch.engine, "run_engine": ch.run_engine,
            "copy_fallbacks": len(ch.copy_blocked)}


def read_log_tail(playlist_id: int, lines: int = 100) -> list[str]:
    path = log_file(playlist_id)
    if not path.exists():
        return []
    with open(path, encoding="utf-8", errors="replace") as f:
        return [l.rstrip("\n") for l in deque(f, maxlen=lines)]


def stop_all():
    for pid in list(running_processes):
        stop_playlist_stream(pid)
