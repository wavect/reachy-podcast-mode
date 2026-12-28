"""Opt-in digital playback capture on Reachy Mini Wireless."""

import re
import sys
import json
import time
import queue
import shutil
import struct
import logging
import threading
import subprocess
from pathlib import Path
from collections.abc import Callable

import numpy as np
from numpy.typing import NDArray


logger = logging.getLogger(__name__)


class PodcastTap:
    """Write submitted playback on a monotonic timeline outside the media loop."""

    def __init__(self, root: Path | None = None, camera_enabled: Callable[[], bool] | None = None) -> None:
        """Only the local installer creates the control directory."""
        self.camera_enabled = camera_enabled
        self.root = root or Path.home() / ".local/share/reachy-podcast"
        self._closed = threading.Event()
        self._worker: threading.Thread | None = None
        self._frames: queue.Queue[tuple[float, int, bytes]] | None = None
        self._overflow = False

    def open(self) -> None:
        """Watch for recording requests from the SSH session."""
        if not self.root.is_dir() or (self._worker and self._worker.is_alive()):
            return
        self._closed.clear()
        self._worker = threading.Thread(target=self._watch, daemon=True, name="podcast-writer")
        self._worker.start()

    def close(self) -> None:
        """Finalize pending audio when the conversation ends."""
        self._closed.set()
        if self._worker:
            self._worker.join(timeout=6)

    def push(self, samples: NDArray[np.float32], rate: int, scheduled: float | None = None) -> None:
        """Copy only buffers actually submitted to the SDK."""
        frames = self._frames
        if frames is not None:
            try:
                frames.put_nowait((scheduled or time.monotonic(), rate, samples.astype("<f4", copy=False).tobytes()))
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
                if not (folder / "done").exists() and time.time() - active.stat().st_mtime < 90:
                    self._record(folder, active)
            except FileNotFoundError:
                # The controller can cancel a pending request between exists() and read_text().
                continue
            except OSError:
                logger.exception("Podcast storage unavailable")
                self._closed.wait(1)

    def _record(self, folder: Path, active: Path) -> None:
        frames: queue.Queue[tuple[float, int, bytes]] = queue.Queue(maxsize=512)
        self._overflow = False
        rate = 0
        error = ""
        start = time.monotonic()
        peak = 0.0
        video = folder / "video"
        camera: subprocess.Popen[bytes] | None = None
        try:
            if shutil.disk_usage(folder).free < 256 * 1024**2:
                raise OSError("Less than 256 MiB available on Reachy")
            with (folder / "Reachy.wav").open("xb") as voice:
                voice.write(bytes(44))
                self._frames = frames
                (folder / "starting").write_text(str(start))
                (folder / "starting").replace(folder / "ready")
                if video.exists():
                    if self.camera_enabled and self.camera_enabled():
                        try:
                            camera = subprocess.Popen(
                                [sys.executable, str(Path(__file__).with_name("podcast_camera.py")), str(folder)]
                            )
                        except OSError:
                            logger.exception("Could not start camera capture")
                    else:
                        logger.warning("Camera is disabled or unsupported")
                new_cue = True
                check = start
                while True:
                    now = time.monotonic()
                    if self._frames is not None and now >= check:
                        check = now + 0.1
                        if camera and self.camera_enabled and not self.camera_enabled() and video.exists():
                            video.unlink(missing_ok=True)
                        try:
                            owner = active.read_text()
                            age = time.time() - active.stat().st_mtime
                        except FileNotFoundError:
                            owner, age = "", 0
                        if owner != folder.name:
                            self._frames = None
                        elif self._closed.is_set():
                            error = "Conversation App beendet."
                            self._frames = None
                        elif age > 90 or now - start > 14400:
                            error = "Recording lease expired"
                            self._frames = None
                        elif self._overflow or shutil.disk_usage(folder).free < 128 * 1024**2:
                            error = "Recorder overloaded or disk nearly full"
                            self._frames = None
                    if self._frames is None and frames.empty():
                        break
                    try:
                        stamp, hz, pcm = frames.get(timeout=0.05)
                    except queue.Empty:
                        continue
                    if not pcm:
                        new_cue = True
                        end = 44 + max(0, round((stamp - start) * rate)) * 2
                        if voice.tell() > end:
                            voice.seek(end)
                            voice.truncate()
                        continue
                    if hz <= 0 or (rate and rate != hz):
                        error = "Unexpected playback sample rate"
                        self._frames = None
                        break
                    rate = hz
                    position = 44 + max(0, round((stamp - start) * rate)) * 2
                    # The SDK keeps subsequent buffers contiguous across up to 200 ms of jitter.
                    if position > voice.tell() and (new_cue or position - voice.tell() > rate * 0.2 * 2):
                        voice.seek(position)
                    samples = np.frombuffer(pcm, "<f4")
                    peak = max(peak, float(np.max(np.abs(samples))))
                    voice.write(np.rint(samples * 32768).clip(-32768, 32767).astype("<i2").tobytes())
                    new_cue = False

                # Seeking over pauses and truncating interrupted speech requires a seekable PCM stream.
                rate = rate or 16000
                size = round((time.monotonic() - start) * rate) * 2
                voice.truncate(44 + size)
                voice.seek(0)
                voice.write(
                    struct.pack(
                        "<4sI4s4sIHHIIHH4sI",
                        b"RIFF",
                        size + 36,
                        b"WAVE",
                        b"fmt ",
                        16,
                        1,
                        1,
                        rate,
                        rate * 2,
                        2,
                        16,
                        b"data",
                        size,
                    )
                )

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
        summary = {"start": start, "rate": rate, "end": time.monotonic(), "error": error, "peak": peak}
        (folder / "summary").write_text(json.dumps(summary))
        (folder / "summary").replace(folder / "done")
