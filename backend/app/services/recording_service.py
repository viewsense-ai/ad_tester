"""Eight-second silent MP4 viewport recording; no new browser or security overrides."""

import asyncio
import base64
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from contextlib import suppress

from app.errors import ApiError

MAX_RECORDING_BYTES = 12_000_000


def read_encoded_recording(output, width, height):
    final = run_ffmpeg(["-i", str(output)]).stderr.decode("utf-8", errors="replace")
    duration = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", final)
    seconds = sum(float(value) * factor for value, factor in zip(duration.groups(), (3600, 60, 1))) if duration else 0
    if not 7.96 <= seconds <= 8.08:
        raise ApiError(422, "INVALID_RECORDING", "The recording did not contain a complete eight-second clip.")
    if output.stat().st_size > MAX_RECORDING_BYTES:
        raise ApiError(413, "RECORDING_TOO_LARGE", "The recording exceeds 12 MB.")
    return output.read_bytes(), {"width": width + width % 2, "height": height + height % 2, "duration_seconds": seconds}


def jpeg_dimensions(data):
    if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        raise ValueError("Invalid JPEG frame")
    position = 2
    for _ in range(128):
        if position + 4 > len(data) or data[position] != 255:
            break
        while position < len(data) and data[position] == 255:
            position += 1
        if position >= len(data):
            break
        marker = data[position]
        position += 1
        length = int.from_bytes(data[position:position + 2], "big")
        if length < 2 or position + length > len(data):
            break
        if marker in (192, 194) and length >= 8:
            height = int.from_bytes(data[position + 3:position + 5], "big")
            width = int.from_bytes(data[position + 5:position + 7], "big")
            if 100 <= width <= 4096 and 100 <= height <= 2160 and width * height <= 8_000_000:
                return width, height
            break
        if marker in (217, 218):
            break
        position += length
    raise ValueError("Invalid JPEG dimensions")


def encode_screencast_frames(payload):
    """Encode timed frames from the extension's owned tab; never fetch client URLs."""
    try:
        if not isinstance(payload, dict):
            raise ValueError()
        duration = payload.get("duration_ms")
        frames = payload.get("frames")
        if not isinstance(duration, (int, float)) or not math.isfinite(duration) or not 8000 <= duration <= 12000:
            raise ValueError()
        if not isinstance(frames, list) or not 1 <= len(frames) <= 150:
            raise ValueError()
        decoded = []
        total = 0
        dimensions = None
        previous = -1
        for frame in frames:
            timestamp = frame["at_ms"]
            if (not isinstance(timestamp, (int, float)) or not math.isfinite(timestamp)
                    or timestamp < previous or timestamp < 0 or timestamp > duration):
                raise ValueError()
            encoded = frame["data"]
            if not isinstance(encoded, str) or len(encoded) > 1_000_000:
                raise ValueError()
            image = base64.b64decode(encoded, validate=True)
            size = jpeg_dimensions(image)
            if dimensions is not None and dimensions != size:
                raise ValueError()
            dimensions = size
            total += len(image)
            if total > MAX_RECORDING_BYTES:
                raise ValueError()
            decoded.append((timestamp, image))
            previous = timestamp
        if decoded[0][0] != 0:
            raise ValueError()
    except (ValueError, TypeError, KeyError):
        raise ApiError(422, "INVALID_RECORDING_FRAMES", "The automatic tab recording has invalid frames, dimensions, or timing.") from None

    with tempfile.TemporaryDirectory(prefix="viewsense-frames-") as directory:
        source, output = Path(directory) / "frames.mjpeg", Path(directory) / "capture.mp4"
        # Chrome sends frames when the tab changes. Repeat the last observed frame
        # during unchanged intervals, as a video encoder does for a still scene.
        index, written = 0, 0
        with source.open("wb") as stream:
            for tick in range(200):
                while index + 1 < len(decoded) and decoded[index + 1][0] <= tick * 40:
                    index += 1
                image = decoded[index][1]
                written += len(image)
                if written > 64_000_000:
                    raise ApiError(413, "RECORDING_TOO_LARGE", "The recording frame sequence exceeds its size limit.")
                stream.write(image)
        encoded = run_ffmpeg(["-xerror", "-protocol_whitelist", "file,pipe", "-f", "image2pipe", "-framerate", "25",
                              "-vcodec", "mjpeg", "-i", str(source), *mp4_options(), "-y", str(output)])
        if encoded.returncode or not output.is_file():
            raise ApiError(422, "INVALID_RECORDING", "Chrome's captured frames could not be encoded as video.")
        return read_encoded_recording(output, *dimensions)


def mp4_options():
    # H.264 and yuv420p play in normal browsers. Even dimensions are required by
    # this pixel format; padding at most one pixel keeps the captured image intact.
    return ["-t", "8", "-an", "-sn", "-dn", "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
            "-r", "25", "-movflags", "+faststart"]


def ffmpeg_executable():
    try:
        from imageio_ffmpeg import get_ffmpeg_exe
        return get_ffmpeg_exe()
    except (ImportError, RuntimeError):
        raise ApiError(503, "RECORDER_UNAVAILABLE", "Install backend requirements to enable MP4 recording.") from None


def run_ffmpeg(arguments):
    try:
        return subprocess.run([str(ffmpeg_executable()), "-hide_banner", "-nostdin", *arguments],
                              capture_output=True, timeout=20,
                              creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    except (OSError, subprocess.TimeoutExpired):
        raise ApiError(502, "RECORDING_FAILED", "The video encoder could not finish this recording.") from None


def normalize_recording(data):
    if not data or len(data) > MAX_RECORDING_BYTES or not data.startswith(b"\x1aE\xdf\xa3") or b"webm" not in data[:4096]:
        raise ApiError(422, "INVALID_RECORDING", "A bounded WebM recording is required.")
    with tempfile.TemporaryDirectory(prefix="viewsense-video-") as directory:
        source, output = Path(directory) / "source.webm", Path(directory) / "capture.mp4"
        source.write_bytes(data)
        probe = run_ffmpeg(["-f", "matroska", "-i", str(source)])
        description = probe.stderr.decode("utf-8", errors="replace")
        dimensions = re.search(r"Video:.*?\b(\d{2,5})x(\d{2,5})\b", description)
        if not dimensions:
            raise ApiError(422, "INVALID_RECORDING", "No decodable video track was recorded.")
        width, height = map(int, dimensions.groups())
        if width > 4096 or height > 2160 or width * height > 8_000_000:
            raise ApiError(422, "INVALID_RECORDING", "The recording dimensions exceed the capture limit.")
        # Playwright's temporary WebM is converted to the measured eight-second MP4.
        encoded = run_ffmpeg(["-xerror", "-protocol_whitelist", "file,pipe", "-f", "matroska", "-i", str(source),
                              "-map", "0:v:0", *mp4_options(), "-y", str(output)])
        if encoded.returncode or not output.is_file():
            raise ApiError(422, "INVALID_RECORDING", "The recorded video could not be decoded and saved.")
        return read_encoded_recording(output, width, height)


async def record_placement(page, candidate, diagnostics=None):
    diagnostics = diagnostics if diagnostics is not None else {}
    diagnostics.update(stage="target_check")
    initial = await candidate.state()
    signature = initial.get("signature")
    box = await candidate.element.bounding_box()
    frame = candidate.frame
    while box and frame.parent_frame:
        owner = await frame.frame_element()
        try:
            bounds = await owner.bounding_box()
            if bounds:
                top, bottom = min(box["y"], bounds["y"]), max(box["y"] + box["height"], bounds["y"] + bounds["height"])
                box = {**box, "y": top, "height": bottom - top}
        finally:
            await owner.dispose()
        frame = frame.parent_frame
    position = await page.evaluate("() => ({x:scrollX,y:scrollY,max:Math.max(0,document.documentElement.scrollHeight-innerHeight)})")
    # Keep the entire placement inside the viewport throughout the small motion.
    down = max(0, min(70, position["max"] - position["y"], (box or {}).get("y", 0) - 24))
    up = max(0, min(70, position["y"], (page.viewport_size or {}).get("height", 900) - ((box or {}).get("y", 900) + (box or {}).get("height", 0)) - 24))
    distance = down if down >= 8 else -up
    diagnostics.update(stage="recorder_start", scroll_distance_pixels=round(distance),
                       initial_scroll_y=round(position["y"]), viewport=page.viewport_size,
                       target_box=box)
    with tempfile.TemporaryDirectory(prefix="viewsense-capture-") as directory:
        output = Path(directory) / "recording.webm"
        started = False
        complete = False
        try:
            await page.screencast.start(path=str(output), fps=25, size=page.viewport_size, quality=85)
            started = True
            diagnostics["stage"] = "recording"
            start = time.monotonic()
            while True:
                elapsed = time.monotonic() - start
                if elapsed >= 8.2:
                    break
                if elapsed < 1:
                    amount = 0
                elif elapsed < 4:
                    amount = (1 - math.cos(math.pi * (elapsed - 1) / 3)) / 2
                elif elapsed < 7:
                    amount = (1 + math.cos(math.pi * (elapsed - 4) / 3)) / 2
                else:
                    amount = 0
                await page.evaluate("p => scrollTo({left:p.x,top:p.y,behavior:'instant'})",
                                    {"x": position["x"], "y": position["y"] + distance * amount})
                current = await candidate.state()
                if (not all(current.get(key) for key in ("identity", "visible", "media"))
                        or current.get("obstructed") or current.get("signature") != signature):
                    diagnostics.update(elapsed_seconds=round(elapsed, 2),
                                       target_state={key: bool(current.get(key)) for key in ("identity", "visible", "media", "obstructed")},
                                       signature_changed=current.get("signature") != signature)
                    raise ApiError(422, "RECORDING_TARGET_CHANGED", "The verified placement changed or left view during recording.")
                await asyncio.sleep(0.08)
            complete = True
            diagnostics["recording_seconds"] = round(time.monotonic() - start, 2)
        finally:
            if not complete:
                diagnostics["failed_stage"] = diagnostics["stage"]
            finalization_error = None
            if started:
                finalizing = time.monotonic()
                if complete:
                    diagnostics["stage"] = "finalizing"
                try:
                    await asyncio.wait_for(page.screencast.stop(), timeout=20)
                    diagnostics["recorder_stopped"] = True
                except TimeoutError:
                    diagnostics["recorder_stopped"] = False
                    finalization_error = ApiError(504, "RECORDING_FINALIZE_TIMEOUT", "The browser did not finish saving the recording in time.")
                except Exception:
                    diagnostics["recorder_stopped"] = False
                    finalization_error = ApiError(502, "RECORDING_FINALIZE_FAILED", "The browser could not finish saving the recording.")
                finally:
                    diagnostics["finalizing_seconds"] = round(time.monotonic() - finalizing, 2)
            with suppress(Exception):
                await page.evaluate("p => scrollTo({left:p.x,top:p.y,behavior:'instant'})", position)
            if complete and finalization_error:
                raise finalization_error
        diagnostics["stage"] = "encoding"
        diagnostics["raw_file_exists"] = output.is_file()
        if not output.is_file():
            raise ApiError(502, "RECORDING_FILE_MISSING", "The browser finished recording but did not produce a video file.")
        diagnostics["raw_size_bytes"] = output.stat().st_size
        encoding = time.monotonic()
        data, metadata = await asyncio.to_thread(normalize_recording, output.read_bytes())
        diagnostics["encoding_seconds"] = round(time.monotonic() - encoding, 2)
        metadata["scroll_distance_pixels"] = round(distance)
        diagnostics.update(stage="completed", duration_seconds=metadata["duration_seconds"])
        return data, metadata
