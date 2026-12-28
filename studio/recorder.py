"""Control a single recording on the Pi and recover interrupted downloads."""

import json
import time
import uuid
import wave
import logging
import threading
import subprocess
from pathlib import Path
from datetime import datetime

from .link import Link


logger = logging.getLogger(__name__)


def finish(link: Link, folder: Path) -> tuple[float, str]:
    """Retry a stopped episode without touching any other take."""
    marker = folder / "session.json"
    episode = json.loads(marker.read_text())["id"]
    report = link.control("stop", episode)
    target = folder / "Reachy.wav"
    if set(report["checksums"]) not in ({"Reachy.wav"}, {"Reachy.wav", "Reachy.mp4"}):
        raise ValueError("Unexpected episode contents")
    for name, digest in report["checksums"].items():
        link.download(episode, folder / name, digest)
    with wave.open(str(target), "rb") as wav:
        if wav.getnchannels() != 1 or wav.getsampwidth() != 2 or wav.getframerate() != report["rate"]:
            raise ValueError("Unerwartetes WAV-Format. Die Kopie auf Reachy bleibt erhalten.")
        if target.stat().st_size != 44 + wav.getnframes() * 2:
            raise ValueError("Unvollständige Aufnahme. Die Kopie auf Reachy bleibt erhalten.")
        duration = wav.getnframes() / wav.getframerate()
    warning = report["error"]
    if not report["peak"] and not warning:
        warning = "Keine Sprachausgabe erkannt. Reachy.wav enthält nur Stille."
    camera_warning = report.get("camera_warning", "")
    if not warning and not report.get("partial_video"):
        try:
            link.control("clean", episode)
            marker.unlink()
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            logger.warning("Could not remove the verified Pi copy: %s", exc)
            warning = "WAV gespeichert. Aufräumen der temporären Dateien fehlgeschlagen."
    return duration, " ".join(filter(None, [warning, camera_warning]))


class Recorder:
    """Keep control of a take independently of browser refreshes."""

    def __init__(self, link: Link, output: Path) -> None:
        """Initialize idle state without accessing the robot."""
        self.link = link
        self.output = output
        self.folder: Path | None = None
        self.phase = "idle"
        self.message = ""
        self.video = False
        self.size = 0
        self.started = 0.0
        self._duration = 0.0
        self.cancel = threading.Event()
        self.thread: threading.Thread | None = None
        self.lock = threading.Lock()

    @property
    def duration(self) -> float:
        """Show elapsed Pi time between status checks."""
        return time.monotonic() - self.started if self.phase == "recording" else self._duration

    def command(self, action: str, video: bool = False) -> None:
        """Serialize browser controls and run blocking work in the background."""
        with self.lock:
            if action == "stop" and self.phase == "recording":
                self.cancel.set()
                return
            if self.thread and self.thread.is_alive():
                raise RuntimeError("Das Studio ist gerade beschäftigt.")
            if action == "start" and self.phase != "retry":
                self.video = video
                self.size = self._duration = 0
                self.cancel.clear()
                self.phase = "connecting"
                target = self._record
            elif action == "retry" and self.phase == "retry":
                self.phase = "exporting"
                target = self._deliver
            else:
                raise ValueError("Ungültige Aktion")
            self.message = ""
            self.thread = threading.Thread(target=target)
            self.thread.start()

    def _deliver(self) -> None:
        assert self.folder
        self.phase = "exporting"
        try:
            self._duration, warning = finish(self.link, self.folder)
            self.size = (self.folder / "Reachy.wav").stat().st_size
            success = (
                "Reachy.wav und Reachy.mp4 gespeichert."
                if (self.folder / "Reachy.mp4").exists()
                else "Reachy.wav gespeichert."
            )
            self.message = f"{success} {warning}".strip()
            self.phase = "warning" if warning else "done"
        except Exception as exc:
            logger.exception("Export failed")
            self.message = f"Übertragung fehlgeschlagen. Verbindung prüfen und Export wiederholen. {exc}"
            self.phase = "retry"

    def _record(self) -> None:
        episode = uuid.uuid4().hex
        self.folder = None
        try:
            self.output.mkdir(mode=0o700, parents=True, exist_ok=True)
            folder = self.output / (datetime.now().strftime("%Y-%m-%d_%H-%M-%S_") + episode[:6])
            folder.mkdir(mode=0o700)
            marker = folder / "session.json"
            marker.write_text(json.dumps({"id": episode}))
            self.folder = folder
            reply = self.link.control("start-video" if self.video else "start", episode)
        except Exception as exc:
            logger.exception("Recording failed")
            self.message = f"Reachy nicht bereit. WLAN, SSH und Podcast Mode prüfen. {exc}"
            self.phase = "error"
            return
        self.started = time.monotonic() - reply["elapsed"]
        self.phase = "recording"
        last_contact = time.monotonic()
        while not self.cancel.wait(10):
            try:
                status = self.link.control("heartbeat", episode)
                last_contact = time.monotonic()
                self.size = status["bytes"]
                self.started = time.monotonic() - status["elapsed"]
                self.message = status["warning"]
                if self.video and not status["camera"] and not self.message:
                    self.message = "Noch kein Video erkannt. Audio läuft weiter."
            except Exception as exc:
                logger.warning("No recorder status: %s", exc)
                self.message = "Verbindung unterbrochen. Reachy stoppt nach 90 Sekunden ohne Kontakt."
                if time.monotonic() - last_contact >= 90 or "ended early" in str(exc):
                    break
        self._duration = self.duration
        self._deliver()
