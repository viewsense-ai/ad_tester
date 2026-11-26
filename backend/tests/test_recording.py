import asyncio
import base64
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from app.errors import ApiError
from app.services.recording_service import encode_screencast_frames, jpeg_dimensions, normalize_recording, record_placement


class RecordingTests(unittest.IsolatedAsyncioTestCase):
    def jpeg(self, width=320, height=240):
        # Minimal marker fixture tests validation only, without invoking a decoder.
        return b"\xff\xd8\xff\xc0\x00\x08\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big") + b"\x00\xff\xd9"

    def test_jpeg_dimensions_are_bounded(self):
        self.assertEqual(jpeg_dimensions(self.jpeg()), (320, 240))
        for image in (b"not-jpeg", self.jpeg(5000), self.jpeg(height=50), self.jpeg()[:-2]):
            with self.assertRaises(ValueError):
                jpeg_dimensions(image)

    def test_invalid_screencast_frames_are_rejected_before_encoding(self):
        frame = {"at_ms": 0, "data": base64.b64encode(self.jpeg()).decode()}
        other = {"at_ms": 1000, "data": base64.b64encode(self.jpeg(321)).decode()}
        invalid = [None, {}, {"duration_ms": 7999, "frames": [frame]},
                   {"duration_ms": float("nan"), "frames": [frame]},
                   {"duration_ms": 8400, "frames": []},
                   {"duration_ms": 8400, "frames": [frame] * 151},
                   {"duration_ms": 8400, "frames": [dict(frame, at_ms=1)]},
                   {"duration_ms": 8400, "frames": [frame, dict(frame, at_ms=-1)]},
                   {"duration_ms": 8400, "frames": [frame, dict(frame, at_ms=8401)]},
                   {"duration_ms": 8400, "frames": [frame, dict(frame, at_ms=float("inf"))]},
                   {"duration_ms": 8400, "frames": [frame, other]},
                   {"duration_ms": 8400, "frames": [dict(frame, data="invalid-base64")]},
                   {"duration_ms": 8400, "frames": [dict(frame, data="A" * 1_000_001)]}]
        for payload in invalid:
            with self.subTest(payload_type=type(payload).__name__):
                with self.assertRaises(ApiError) as caught, patch("app.services.recording_service.run_ffmpeg") as encoder:
                    encode_screencast_frames(payload)
                self.assertEqual(caught.exception.code, "INVALID_RECORDING_FRAMES")
                encoder.assert_not_called()

    def test_invalid_or_oversized_recording_is_rejected_before_encoding(self):
        for content in (b"", b"not-a-video", b"\x1aE\xdf\xa3webm" + b"x" * 12_000_000):
            with self.assertRaises(ApiError), patch("app.services.recording_service.run_ffmpeg") as encoder:
                normalize_recording(content)
            encoder.assert_not_called()

    async def fixture(self, later_state):
        original = {"identity": True, "visible": True, "media": True, "signature": "same-slot"}
        candidate = SimpleNamespace(
            state=AsyncMock(side_effect=[original, later_state]),
            frame=SimpleNamespace(parent_frame=None),
            element=SimpleNamespace(bounding_box=AsyncMock(return_value={"x": 10, "y": 200, "width": 300, "height": 250})),
        )
        output_paths = []

        async def start(**options):
            path = Path(options["path"])
            path.write_bytes(b"temporary recorder output")
            output_paths.append(path)

        position = {"x": 0, "y": 0, "max": 1000}
        page = SimpleNamespace(
            viewport_size={"width": 1440, "height": 900},
            screencast=SimpleNamespace(start=AsyncMock(side_effect=start), stop=AsyncMock()),
            evaluate=AsyncMock(side_effect=lambda script, *args: position if "max:" in script else None),
        )
        return page, candidate, output_paths, position

    async def test_changed_placement_discards_video_and_stops_recorder(self):
        page, candidate, paths, position = await self.fixture({"identity": True, "visible": True, "media": True, "signature": "other-slot"})
        with self.assertRaises(ApiError) as caught:
            await record_placement(page, candidate)
        self.assertEqual(caught.exception.code, "RECORDING_TARGET_CHANGED")
        page.screencast.stop.assert_awaited_once()
        self.assertEqual(page.evaluate.await_args.args[1], position)
        self.assertFalse(paths[0].exists())

    async def test_cancellation_stops_recording_and_restores_scroll(self):
        page, candidate, paths, position = await self.fixture(asyncio.CancelledError())
        with self.assertRaises(asyncio.CancelledError):
            await record_placement(page, candidate)
        page.screencast.stop.assert_awaited_once()
        self.assertEqual(page.evaluate.await_args.args[1], position)
        self.assertFalse(paths[0].exists())

    async def test_realistic_finalization_waits_for_video_file_before_encoding(self):
        page, candidate, paths, position = await self.fixture({})
        diagnostics = {}

        async def start(**options):
            paths.append(Path(options["path"]))

        async def stop():
            # Real publisher frames can take longer than the previous two-second cutoff.
            await asyncio.sleep(2.1)
            paths[0].write_bytes(b"finished-recorder-file")

        page.screencast.start = AsyncMock(side_effect=start)
        page.screencast.stop = AsyncMock(side_effect=stop)
        clock = SimpleNamespace(monotonic=Mock(side_effect=[0, 9, 9, 9, 12, 12, 12]))
        with patch("app.services.recording_service.time", clock), \
             patch("app.services.recording_service.normalize_recording", return_value=(b"validated-video", {"duration_seconds": 8})) as encode:
            content, metadata = await record_placement(page, candidate, diagnostics)
        encode.assert_called_once_with(b"finished-recorder-file")
        self.assertEqual(content, b"validated-video")
        self.assertEqual(metadata["duration_seconds"], 8)
        self.assertTrue(diagnostics["recorder_stopped"])
        self.assertEqual(diagnostics["finalizing_seconds"], 3)
        self.assertFalse(paths[0].exists())

    async def test_finalization_failure_is_not_hidden_as_a_missing_file(self):
        page, candidate, paths, position = await self.fixture({})
        page.screencast.stop = AsyncMock(side_effect=TimeoutError("private recorder details"))
        clock = SimpleNamespace(monotonic=Mock(side_effect=[0, 9, 9, 9, 12]))
        with patch("app.services.recording_service.time", clock), self.assertRaises(ApiError) as caught:
            await record_placement(page, candidate)
        self.assertEqual(caught.exception.code, "RECORDING_FINALIZE_TIMEOUT")
        self.assertNotIn("private", caught.exception.message)
        self.assertFalse(paths[0].exists())
