"""Ingest normalizer: check an upload against the station spec, bring it to spec, and
verify the result before it is stamped as ready.

Pipeline for each uploaded video (run by the converter, one file at a time):

1. probe    streams, container, and every video packet (frame count, keyframes, timing)
2. decode   one full decode of the upload, which also hashes the decoded picture so a
            re-wrapped copy of the same video is recognized as a duplicate
3. decide   compare with the station spec and pick the cheapest fix:
            remux (stream copy), audio (copy the picture, rebuild the sound) or full
4. encode   only if the plan needs it (command builders live in convert.py)
5. verify   probe the result with the same checks. Anything still off is rejected and
            the upload is kept; nothing is stamped as verified unless it passes.

A file that decodes with warnings is not rejected: it is re-encoded, then checked.
It is rejected only if it cannot be decoded at all, or if the re-encoded result
fails the check. If the keyframe listing fails or returns no frames, the file is
re-encoded (never remuxed or stamped).

Outcomes: "passed" (already on spec, only copied), "normalized" (changed, with a list
of human-readable changes) or "rejected" (unreadable, cannot be decoded, or the
result would not verify). A video whose decoded picture matches one already in the
library is never rejected for it: it is accepted and flagged (see "duplicate" in the
result), and the admin can Keep anyway or remove it. Length is never a reason to
reject a clip; see policies.py for the small silent Filler length fix.

The spec includes the H.264 profile and level (High @ 3.1): a file at any other profile
or level is re-encoded, never stamped as it is.

The spec comes from the same settings as the converter (STATION_RESOLUTION,
STATION_FPS, STATION_HLS_TIME and the CONVERT_* variables); see convert.py.
"""
import hashlib
import logging
import os
import re
import shutil
import struct
import subprocess
from fractions import Fraction

from app.services import convert as C
from app.services import policies

log = logging.getLogger("reztv.ingest")

THREADS = int(os.getenv("CONVERT_THREADS", "2"))
NICE = int(os.getenv("CONVERT_NICE", "19"))
AUDIO_LENGTH_TOLERANCE = 0.1   # seconds the sound may differ from the picture
# Upload-page preview budget. A long program must not stall the admin request;
# if this elapses, the upload is still saved and queued with an empty conform note.
PREVIEW_TIMEOUT = int(os.getenv("INGEST_PREVIEW_TIMEOUT", "15"))
PACKET_TIMEOUT = 600


def spec_stamp() -> str:
    """Identifies the station spec a file was verified against. When any part of it
    changes (size, frame rate, keyframe spacing), older stamps no longer match."""
    return (f"{C.WIDTH}x{C.HEIGHT}@{C.FPS}/kf{C.keyframe_interval()}"
            f"/{C.X264_PROFILE}{C.X264_LEVEL}/v2")


def _run(cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
    """Run a command at low CPU priority (CONVERT_NICE, default 19) so the live
    streams keep their headroom while a file is checked or converted."""
    if NICE and shutil.which("nice"):
        cmd = ["nice", "-n", str(NICE)] + cmd
    return subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                          timeout=timeout)


# ---------------------------------------------------------------- probe
def _mp4_box_order(path: str) -> list[str]:
    """Top-level MP4 box types in file order (a cheap check for the index position)."""
    order: list[str] = []
    try:
        total = os.path.getsize(path)
        with open(path, "rb") as f:
            pos = 0
            while pos + 8 <= total and len(order) < 64:
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                size, typ = struct.unpack(">I4s", hdr)
                if size == 1:
                    size = struct.unpack(">Q", f.read(8))[0]
                elif size == 0:
                    size = total - pos
                if size < 8:
                    break
                order.append(typ.decode("latin-1"))
                pos += size
    except OSError:
        pass
    return order


def faststart_ok(path: str) -> bool:
    order = _mp4_box_order(path)
    return "moov" in order and "mdat" in order and order.index("moov") < order.index("mdat")


def inspect_video(path: str, packet_timeout: int = PACKET_TIMEOUT,
                  raise_on_packet_timeout: bool = False) -> dict:
    """Facts the checks need. {"error": reason} if the file is not a readable video.

    `packets_ok` is False when the video-packet listing fails, times out, or
    returns no frames; the caller must then re-encode, never remux and stamp.
    When `raise_on_packet_timeout` is set (the upload preview), a timeout is
    raised so the request can give up quickly without failing the upload.
    """
    details = C.probe_streams(path)
    if not details:
        return {"error": "not a readable video file"}
    streams = details.get("streams") or []
    vids = [s for s in streams if s.get("codec_type") == "video"
            and not (s.get("disposition") or {}).get("attached_pic")]
    auds = [s for s in streams if s.get("codec_type") == "audio"]
    if not vids:
        return {"error": "no video stream"}
    v = vids[0]
    fmt = details.get("format") or {}
    info = {
        "format": fmt.get("format_name", ""),
        "duration": float(fmt.get("duration") or 0) or None,
        "codec": v.get("codec_name"), "pix_fmt": v.get("pix_fmt"),
        "profile": v.get("profile"), "level": v.get("level"),
        "width": v.get("width"), "height": v.get("height"),
        "sar": v.get("sample_aspect_ratio") or "1:1",
        "r_rate": v.get("r_frame_rate"), "avg_rate": v.get("avg_frame_rate"),
        "video_streams": len(vids), "audio_streams": len(auds), "audio": None,
        "faststart": faststart_ok(path),
    }
    if auds:
        a = auds[0]
        info["audio"] = {"codec": a.get("codec_name"),
                         "sample_rate": int(a.get("sample_rate") or 0),
                         "channels": int(a.get("channels") or 0),
                         "duration": float(a.get("duration") or 0) or None}
    pkt_cmd = [C.FFPROBE_BIN, "-v", "error", "-select_streams", "v:0", "-show_entries",
               "packet=pts_time,flags", "-of", "csv=p=0", path]
    try:
        r = _run(pkt_cmd, packet_timeout)
    except subprocess.TimeoutExpired:
        if raise_on_packet_timeout:
            raise
        r = None
    pts, keys = [], []
    if r is not None and r.returncode == 0:
        for line in r.stdout.splitlines():
            parts = line.strip().split(",")
            try:
                t = float(parts[0])
            except (ValueError, IndexError):
                continue
            pts.append(t)
            if len(parts) > 1 and "K" in parts[1]:
                keys.append(t)
        pts.sort()
        keys.sort()
    info["frames"] = len(pts)
    info["keyframes"] = keys
    info["first_pts"] = pts[0] if pts else None
    info["packets_ok"] = r is not None and r.returncode == 0 and bool(pts)
    deltas = sorted(b - a for a, b in zip(pts, pts[1:]))
    med = deltas[len(deltas) // 2] if deltas else 0
    info["vfr_frames"] = sum(1 for x in deltas if abs(x - med) > 0.006) if deltas else 0
    return info


def decode_and_hash(path: str) -> dict:
    """Decode every video and audio stream and hash the decoded picture, so a
    re-wrapped copy still has the same hash.

    `decoded` is True when ffmpeg exits 0 (the file can be read). Harmless
    warnings on stderr do not count as failure; the caller should re-encode
    those rather than reject. Only a non-zero exit means the source cannot be
    decoded at all.
    """
    r = _run([C.FFMPEG_BIN, "-hide_banner", "-nostdin", "-v", "error", "-threads", str(THREADS),
              "-i", path, "-map", "0:v:0", "-map", "0:a?", "-f", "null", "-",
              "-map", "0:v:0", "-f", "hash", "-hash", "sha256", "-"], C.CONVERT_TIMEOUT)
    name = os.path.basename(path)
    errs = [re.sub(r" @ 0x[0-9a-f]+", "", ln.replace(path, name))
            for ln in r.stderr.splitlines() if ln.strip()]
    digest = None
    for ln in r.stdout.splitlines():
        if ln.startswith("SHA256="):
            digest = ln.split("=", 1)[1].strip()
    decoded = r.returncode == 0
    return {"decoded": decoded, "ok": decoded,  # ok kept as an alias of decoded
            "warnings": errs[:5] if decoded and errs else [],
            "errors": [] if decoded else errs[:5],
            "error_count": 0 if decoded else len(errs),
            "hash": digest}


# ---------------------------------------------------------------- decide
def _picture_seconds(info: dict) -> float:
    """Playing time of the picture, from its frame count and rate."""
    frames = info.get("frames") or 0
    rate = C._exact_rate(info.get("avg_rate")) or C._exact_rate(info.get("r_rate"))
    if frames and rate and not info.get("vfr_frames"):
        return frames / float(rate)
    return info.get("duration") or (frames / C.FPS if frames else 0.0)


def check(info: dict) -> list[dict]:
    """What differs from the station spec. Each finding has a `fix` (remux | audio |
    video) and a plain-words `label` for the change list."""
    findings: list[dict] = []

    def add(fix, label):
        findings.append({"fix": fix, "label": label})

    fps, kf = C.FPS, C.keyframe_interval()
    if not set((info.get("format") or "").split(",")) & {"mp4", "mov"}:
        add("remux", f"rewrapped {info.get('format') or '?'} to MP4")
    if info["video_streams"] > 1:
        add("remux", "kept the first video stream only")
    if info["codec"] != "h264":
        add("video", f"{info['codec']} to H.264")
    if info["pix_fmt"] != "yuv420p":
        add("video", f"{info['pix_fmt']} to yuv420p")
    pl = (C.profile_level_problem(info.get("profile"), info.get("level"))
          if info["codec"] == "h264" else None)
    if pl:
        add("video", f"{pl.split(' (')[0]} to High@{C.X264_LEVEL}")
    w, h = info["width"], info["height"]
    if (w, h) != (C.WIDTH, C.HEIGHT):
        add("video", f"{w}x{h} to {C.WIDTH}x{C.HEIGHT}")
        src_ar, dst_ar = Fraction(w, h), Fraction(C.WIDTH, C.HEIGHT)
        if src_ar > dst_ar:
            add("video", "letterboxed (no crop)")
        elif src_ar < dst_ar:
            add("video", "pillarboxed (no crop)")
    if info["sar"] not in ("1:1", "0:1", "N/A", ""):
        add("video", f"square pixels (was {info['sar']})")
    r, avg = C._exact_rate(info["r_rate"]), C._exact_rate(info["avg_rate"])
    vfr = info.get("vfr_frames", 0)
    if not (r == fps and avg == fps and vfr == 0):
        if r is not None and avg is not None and (r != avg or vfr):
            add("video", f"variable to constant {fps} fps")
        elif (avg or r) and abs(float(avg or r) - 29.97) < 0.01:
            add("video", f"29.97 to {fps} fps")
        else:
            add("video", f"{float(avg or r or 0):.2f} to {fps} fps")
    # Keyframes: one at every multiple of the interval, so each segment starts on one.
    # Fail closed: a failed or empty packet listing must not be remuxed or stamped.
    keys, frames = info["keyframes"], info["frames"]
    dur_v = _picture_seconds(info)
    t0 = info.get("first_pts") or 0.0
    half = 0.5 / fps
    if not info.get("packets_ok") or not frames:
        add("video", "could not confirm keyframes")
    else:
        rel = [k - t0 for k in keys]
        missing = [n * kf for n in range(int((dur_v - half) // kf) + 1)
                   if not any(abs(k - n * kf) <= half for k in rel)]
        gaps = [b - a for a, b in zip(rel, rel[1:] + [dur_v])]
        if not keys or missing or (gaps and max(gaps) > kf + half):
            add("video", f"keyframes every {kf:g}s")
    a = info.get("audio")
    if not a:
        add("audio", "added silent audio")
    else:
        if (a["codec"], a["sample_rate"], a["channels"]) != ("aac", 44100, 2):
            ch = {1: "mono", 2: "stereo"}.get(a["channels"], f"{a['channels']} ch")
            add("audio", f"audio {a['codec']} {a['sample_rate'] / 1000:g} kHz {ch} "
                         "to AAC 44.1 kHz stereo")
        if a.get("duration") and abs(a["duration"] - dur_v) > AUDIO_LENGTH_TOLERANCE:
            verb = "padded" if a["duration"] < dur_v else "trimmed"
            add("audio", f"audio {verb} to picture length ({a['duration']:.2f}s to {dur_v:.2f}s)")
    if info["audio_streams"] > 1:
        add("audio", "kept the first audio track only")
    if not info["faststart"]:
        add("remux", "index moved to the front (faststart)")
    return findings


def plan_from(findings: list[dict], skip_matching: bool) -> str:
    """"remux" (nothing to change; stream copy), "audio" or "full"."""
    if not skip_matching:
        return "full"
    fixes = {f["fix"] for f in findings}
    if "video" in fixes:
        return "full"
    if "audio" in fixes:
        return "audio"
    return "remux"


def _labels(findings: list[dict]) -> list[str]:
    out: list[str] = []
    for f in findings:
        if f["label"] not in out:
            out.append(f["label"])
    return out


def preview(path: str, timeout: int | None = None) -> dict:
    """Quick look at an upload (no decode): what the converter will do with it, in
    the shape conform_plan() reports. `converted` is True when the picture is
    re-encoded. Uses INGEST_PREVIEW_TIMEOUT (default 15 s) and raises
    subprocess.TimeoutExpired if the packet listing exceeds it, so the upload
    request can give up without failing the upload."""
    budget = PREVIEW_TIMEOUT if timeout is None else timeout
    info = inspect_video(path, packet_timeout=budget, raise_on_packet_timeout=True)
    if "error" in info:
        return C.conform_plan(C.probe_streams(path), path)
    findings = check(info)
    plan = plan_from(findings, C.SKIP_MATCHING)
    if not C.SKIP_MATCHING:
        return {"action": "reencode", "converted": True,
                "reason": "skip disabled (CONVERT_SKIP_MATCHING=false)"}
    labels = _labels(findings)
    return {"action": {"remux": "remux", "audio": "audio_fix", "full": "reencode"}[plan],
            "converted": plan == "full",
            "reason": "; ".join(labels) or "matches station format"}


# ---------------------------------------------------------------- run
def _result(**kw) -> dict:
    base = {"outcome": None, "changes": [], "reason": None, "source_hash": None,
            "video_hash": None, "stamp": None, "plan": None, "duplicate": None, "note": None}
    base.update(kw)
    return base


def process(src: str, tmp: str, folder: str | None, is_gif: bool = False,
            find_duplicate=None) -> dict:
    """Normalize one video from `src` into `tmp` (an .mp4 path, written only when the
    result verifies). `find_duplicate(hash)` returns the name of a library file with the
    same decoded picture, or None. Returns outcome / changes / reason / hashes / stamp /
    duplicate / note;
    on "rejected" nothing is left at `tmp`."""
    info = inspect_video(src)
    if "error" in info:
        return _result(outcome="rejected", reason=f"not a readable video ({info['error']})")
    dec = decode_and_hash(src)
    if not dec["decoded"]:
        first = dec["errors"][0] if dec["errors"] else "ffmpeg exit code"
        return _result(outcome="rejected",
                       reason=f"failed full decode ({dec['error_count']} errors: {first})")
    src_hash = dec["hash"]
    # A copy of something already in the library is flagged, never refused.
    duplicate = find_duplicate(src_hash) if src_hash and find_duplicate else None

    if is_gif:
        findings = [{"fix": "video", "label": "GIF converted to video"}]
    else:
        findings = check(info)
    if dec.get("warnings") and not is_gif:
        findings.append({"fix": "video", "label": "re-encoded after decode warnings"})
    plan = "full" if is_gif else plan_from(findings, C.SKIP_MATCHING)
    # Filler length: a silent fix of up to 15 frames to a whole number of segments,
    # or a soft note for anything further off. Never a reason to reject.
    frames_now = round(_picture_seconds(info) * C.FPS) if info["frames"] and not is_gif else 0
    lp = policies.length_policy(frames_now, folder)
    target = lp["target"]
    if target:
        plan = "full"
        log.info("Filler length fix: %d to %d frames", frames_now, target)
    if not C.SKIP_MATCHING and not is_gif:
        findings = findings or [{"fix": "video", "label": "re-encoded (CONVERT_SKIP_MATCHING=false)"}]
    length = None
    if not is_gif:
        # Keep the source's length: a whole number of station frames, never padded,
        # trimmed or stretched (the sound is cut or padded to match the picture).
        length = (target or frames_now) / C.FPS if info["frames"] else None
    audio_info = {"has_audio": bool(info["audio"]), "duration": info["duration"]}
    if plan == "remux":
        cmd = C.build_remux_command(src, tmp)
    elif plan == "audio":
        cmd = C.build_audio_fix_command(src, tmp, audio_info, folder, length)
    else:
        pad = max(0, target - frames_now) if target else 0
        cmd = C.build_command(src, tmp, audio_info, is_gif, folder, length, pad_frames=pad)
    log.info("Normalizing: plan %s (%s)", plan,
             "; ".join(_labels(findings)) or "already on spec")
    r = _run(cmd, C.CONVERT_TIMEOUT)
    if r.returncode != 0:
        _discard(tmp)
        tail = (r.stderr or "ffmpeg failed").strip()[-200:]
        return _result(outcome="rejected", source_hash=src_hash, plan=plan,
                       reason=f"encoder failed: {tail}")

    # Verify the result with the same checks; fail closed.
    out = inspect_video(tmp)
    left = [out["error"]] if "error" in out else [f["label"] for f in check(out)]
    out_hash = src_hash
    if not left and target and out["frames"] != target:
        left = [f"length {out['frames']} frames, wanted {target}"]
    if not left and plan != "remux":
        odec = decode_and_hash(tmp)
        if not odec["decoded"]:
            left = ["output failed a decode check"] + odec["errors"][:1]
        out_hash = odec["hash"]
    if left:
        _discard(tmp)
        return _result(outcome="rejected", source_hash=src_hash, plan=plan,
                       reason="output still off spec: " + "; ".join(left))
    return _result(outcome="normalized" if findings else "passed",
                   changes=_labels(findings), source_hash=src_hash, video_hash=out_hash,
                   stamp=spec_stamp(), plan=plan, duplicate=duplicate, note=lp["note"])


def _discard(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass
