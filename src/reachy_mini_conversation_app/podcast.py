"""Opt-in digital playback capture on Reachy Mini Wireless."""

import os
import re
import sys
import json
import time
import queue
import shutil
import struct
import asyncio
import logging
import threading
import subprocess
from typing import Any, BinaryIO
from pathlib import Path
from collections.abc import Callable, Coroutine

import numpy as np
from numpy.typing import NDArray
from fastapi.responses import HTMLResponse


if sys.platform != "win32":
    import fcntl


logger = logging.getLogger(__name__)


_HEADER = struct.Struct("<4sI4s4sIHHIIHH4sI")


def dashboard_page(index_file: Path) -> HTMLResponse:
    """Add the studio to the shared conversation shell without modifying the installed app."""
    shell = index_file.read_text(encoding="utf-8")
    actions = '<div class="app-shell__actions">'
    panel = Path(__file__).with_name("desktop.html").read_text(encoding="utf-8")
    if actions not in shell:
        logger.warning("Conversation header changed, placing studio before the main view")
        actions = "<body>"
    return HTMLResponse(shell.replace(actions, actions + panel, 1), headers={"Cache-Control": "no-store"})


async def startup_page() -> HTMLResponse:
    """Let early dashboard requests retry the same URL until the conversation UI takes over."""
    return HTMLResponse(
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta http-equiv="refresh" content="1"><title>Reachy Podcast Mode</title>'
        "<style>body{background:#1e1e1e;color:#eee;font:16px system-ui;margin:2rem}</style>"
        '<p role="status">Starting Reachy Podcast Mode…</p></html>',
        headers={"Cache-Control": "no-store"},
    )


class _Timeline:
    """Seekable mono PCM with a playable checkpoint even if the app is killed."""

    def __init__(self, stream: BinaryIO, start: float) -> None:
        self.stream = stream
        self.start = start
        self.rate = 0
        self.new_cue = True
        self.peak = 0.0
        self.checkpoint()

    def checkpoint(self, stop: float | None = None) -> None:
        """Publish the current length without moving the next playback position."""
        rate = self.rate or 16000
        position = max(_HEADER.size, self.stream.tell())
        size = position - _HEADER.size
        if stop is not None:
            size = max(0, round((stop - self.start) * rate)) * 2
            self.stream.truncate(_HEADER.size + size)
        header = _HEADER.pack(b"RIFF", size + 36, b"WAVE", b"fmt ", 16, 1, 1, rate, rate * 2, 2, 16, b"data", size)
        self.stream.seek(0)
        self.stream.write(header)
        self.stream.seek(position)
        self.stream.flush()
        if stop is not None:
            os.fsync(self.stream.fileno())

    def append(self, stamp: float, hz: int, pcm: bytes) -> None:
        """Follow SDK cue boundaries and discard playback cut off by an interruption."""
        if not pcm:
            self.new_cue = True
            end = _HEADER.size + max(0, round((stamp - self.start) * self.rate)) * 2
            if self.stream.tell() > end:
                self.stream.seek(end)
                self.stream.truncate()
                self.checkpoint()
            return
        if hz <= 0 or (self.rate and self.rate != hz):
            raise ValueError("Unexpected playback sample rate")
        if not self.rate:
            self.rate = hz
            self.checkpoint()
        position = _HEADER.size + max(0, round((stamp - self.start) * hz)) * 2
        # The SDK keeps subsequent buffers contiguous across up to 200 ms of jitter.
        gap = position - self.stream.tell()
        if gap > 0 and (self.new_cue or gap > hz * 0.2 * 2):
            self.stream.seek(position)
        self.stream.flush()
        samples = np.frombuffer(pcm, "<f4")
        self.peak = max(self.peak, float(np.max(np.abs(samples))))
        self.stream.write(np.rint(samples * 32768).clip(-32768, 32767).astype("<i2").tobytes())
        if self.new_cue:
            self.checkpoint()
        self.new_cue = False


class PodcastTap:
    """Write submitted playback on a monotonic timeline outside the media loop."""

    def __init__(self, root: Path | None = None, camera_enabled: Callable[[], bool] | None = None) -> None:
        """Use a private control directory shared with the SSH controller."""
        self.agenda = ""
        self.refresh: Callable[[], Coroutine[Any, Any, bool]] | None = None
        self.camera_enabled = camera_enabled
        self.root = root or Path.home() / ".local/share/reachy-podcast"
        self._closed = threading.Event()
        self._worker: threading.Thread | None = None
        self._frames: queue.Queue[tuple[float, int, bytes]] | None = None
        self._overflow = False

    def open(self) -> None:
        """Watch for recording requests from the SSH session."""
        if self._worker and self._worker.is_alive():
            return
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.refresh is not None:
                (self.root / "agenda-supported").touch()
        except OSError:
            logger.exception("Cannot prepare recording storage. Conversation will continue.")
            return
        self._closed.clear()
        self._worker = threading.Thread(target=self._watch, daemon=True, name="podcast-writer")
        self._worker.start()

    def close(self) -> None:
        """Finalize pending audio when the conversation ends."""
        self._closed.set()
        if self._worker:
            self._worker.join(timeout=6)
        if self.refresh is not None:
            try:
                (self.root / "agenda-supported").unlink(missing_ok=True)
            except OSError:
                logger.warning("Cannot remove the agenda capability marker")

    def push(self, samples: NDArray[np.float32], rate: int, scheduled: float | None = None) -> None:
        """Copy only buffers actually submitted to the SDK."""
        frames = self._frames
        if frames is not None:
            try:
                stamp = scheduled if scheduled is not None else time.monotonic()
                # Bound queued audio to 8 MiB even when the backend emits large unpaced replies.
                for offset in range(0, samples.size, 8192):
                    block = samples[offset : offset + 8192].astype("<f4", copy=False)
                    frames.put_nowait((stamp + offset / max(1, rate), rate, block.tobytes()))
            except queue.Full:
                self._overflow = True

    def flush(self) -> None:
        """Discard queued speech beyond the interruption time."""
        frames = self._frames
        if frames is not None:
            try:
                frames.put_nowait((time.monotonic(), 0, b""))
            except queue.Full:
                self._overflow = True

    def _watch(self) -> None:
        active = self.root / "active"
        while not self._closed.wait(0.08):
            try:
                if not active.exists():
                    continue
                episode = active.read_text()
                if not re.fullmatch("[a-f0-9]{32}", episode):
                    continue
                folder = self.root / episode
                if (
                    not (folder / "Reachy.wav").exists()
                    and not (folder / "done").exists()
                    and not (folder / "agenda-error").exists()
                    and time.time() - active.stat().st_mtime < 90
                ):
                    with (folder / "request").open("rb") as request:
                        if sys.platform != "win32":
                            fcntl.flock(request, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        if not (folder / "Reachy.wav").exists() and os.fstat(request.fileno()).st_nlink > 1:
                            self._take(folder)
            except FileNotFoundError:
                # The controller can cancel a pending request between exists() and read_text().
                continue
            except OSError:
                logger.exception("Podcast storage unavailable")
                self._closed.wait(1)

    def _refresh_agenda(self) -> bool:
        if self.refresh is None:
            return False

        async def update() -> bool:
            assert self.refresh is not None
            return await asyncio.wait_for(self.refresh(), timeout=3)

        try:
            return asyncio.run(update())
        except Exception as exc:
            # Provider exceptions can contain the prompt.
            logger.warning("Episode instructions update failed (%s)", type(exc).__name__)
            return False

    def _take(self, folder: Path) -> None:
        brief = folder / "agenda"
        try:
            if brief.exists():
                self.agenda = brief.read_text(encoding="utf-8")
                brief.unlink()
                if not self._refresh_agenda():
                    self.agenda = ""
                    self._refresh_agenda()
                    (folder / "agenda-error").touch()
                    return
                if (folder / "request").stat().st_nlink < 2:
                    return
                (folder / "agenda-ready").touch()
            self._record(folder)
        finally:
            if self.agenda:
                self.agenda = ""
                if not self._refresh_agenda():
                    (folder / "agenda-warning").touch()
        (folder / "summary").replace(folder / "done")

    def _record(self, folder: Path) -> None:
        frames: queue.Queue[tuple[float, int, bytes]] = queue.Queue(maxsize=256)
        self._overflow = False
        timeline: _Timeline | None = None
        error = ""
        start = time.monotonic()
        video = folder / "video"
        camera: subprocess.Popen[bytes] | None = None
        try:
            if shutil.disk_usage(folder).free < 256 * 1024**2:
                raise OSError("Less than 256 MiB available on Reachy")
            with (folder / "Reachy.wav").open("xb") as voice:
                timeline = _Timeline(voice, start)
                self._frames = frames
                (folder / "starting").write_text(str(start))
                (folder / "starting").replace(folder / "ready")
                if video.exists():
                    if self.camera_enabled and self.camera_enabled():
                        try:
                            env = os.environ.copy()
                            # The bundle's .pth sets these single-file paths on every Python startup.
                            if "gstreamer_libs" in sys.modules:
                                env.pop("GST_REGISTRY_1_0", None)
                                env.pop("GST_PLUGIN_SCANNER_1_0", None)
                            camera = subprocess.Popen(
                                [sys.executable, str(Path(__file__).with_name("podcast_camera.py")), str(folder)],
                                env=env,
                            )
                        except OSError:
                            logger.exception("Could not start camera capture")
                    else:
                        logger.warning("Camera is disabled or unsupported")
                check = storage_check = start
                checkpoint = start + 3
                stopped = start
                while True:
                    now = time.monotonic()
                    if self._frames is not None and now >= check:
                        check = now + 0.1
                        stopped = now
                        if camera and self.camera_enabled and not self.camera_enabled() and video.exists():
                            video.unlink(missing_ok=True)
                            logger.info("Camera disabled during podcast recording")
                        try:
                            lease = (folder / "request").stat()
                            age = time.time() - lease.st_mtime
                            linked = lease.st_nlink > 1
                        except FileNotFoundError:
                            linked, age = False, 0
                        if not linked:
                            stop_file = folder / "stop-time"
                            if stop_file.exists():
                                try:
                                    stamp = float(stop_file.read_text())
                                    if start <= stamp <= now:
                                        stopped = stamp
                                except (ValueError, OSError) as exc:
                                    logger.warning("Cannot read requested stop time: %s", exc)
                            self._frames = None
                        elif self._closed.is_set():
                            error = "Conversation App beendet."
                            self._frames = None
                        elif age > 90 or now - start > 14400:
                            error = "Recording lease expired"
                            self._frames = None
                        elif self._overflow or (
                            now >= storage_check and shutil.disk_usage(folder).free < 128 * 1024**2
                        ):
                            error = "Recorder overloaded or disk nearly full"
                            self._frames = None
                        if now >= storage_check:
                            storage_check = now + 2
                        if now >= checkpoint:
                            checkpoint = now + 3
                            timeline.checkpoint()
                    if self._frames is None and frames.empty():
                        break
                    try:
                        stamp, hz, pcm = frames.get(timeout=0.05)
                    except queue.Empty:
                        continue
                    try:
                        timeline.append(stamp, hz, pcm)
                    except ValueError as exc:
                        error = str(exc)
                        self._frames = None
                        stopped = time.monotonic()
                        break

                timeline.checkpoint(stopped)
        except OSError as exc:
            logger.exception("Podcast capture failed")
            error = str(exc)
        finally:
            self._frames = None
        if camera:
            video.unlink(missing_ok=True)
            try:
                camera.wait(timeout=5)
            except subprocess.TimeoutExpired:
                camera.kill()
                camera.wait()
                logger.warning("Camera finalization timed out")
        summary = {
            "start": start,
            "rate": (timeline.rate or 16000) if timeline else 0,
            "end": time.monotonic(),
            "error": error,
            "peak": timeline.peak if timeline else 0.0,
        }
        (folder / "summary").write_text(json.dumps(summary))
