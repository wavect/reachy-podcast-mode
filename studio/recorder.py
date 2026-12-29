"""Control a single recording on the Pi and recover interrupted downloads."""

import os
import json
import time
import uuid
import wave
import shutil
import struct
import hashlib
import logging
import threading
import subprocess
from pathlib import Path
from datetime import datetime

from .link import Link


logger = logging.getLogger(__name__)


def _repair_header(target: Path) -> None:
    # Only repair the checksum-verified local copy. The Pi original is retained.
    size = target.stat().st_size - 44
    if not 0 <= size <= 0xFFFFFFFF - 36:
        raise ValueError("Ungültige WAV-Länge")
    size -= size % 2
    with target.open("r+b") as stream:
        header = stream.read(44)
        if header[:4] != b"RIFF" or header[8:16] != b"WAVEfmt " or header[36:40] != b"data":
            raise ValueError("Unbekannter WAV-Header")
        stream.truncate(44 + size)
        stream.seek(4)
        stream.write(struct.pack("<I", size + 36))
        stream.seek(40)
        stream.write(struct.pack("<I", size))
        stream.flush()
        os.fsync(stream.fileno())


def _check_video(path: Path) -> None:
    # A matching transport checksum does not guarantee that the encoder finished the MP4.
    boxes = set()
    length = path.stat().st_size
    with path.open("rb") as stream:
        while stream.tell() < length:
            start = stream.tell()
            header = stream.read(8)
            if len(header) < 8:
                raise ValueError("Unvollständiger MP4-Header")
            size, kind = struct.unpack(">I4s", header)
            if size == 1:
                size = int.from_bytes(stream.read(8), "big")
            elif size == 0:
                size = length - start
            if size < stream.tell() - start or start + size > length:
                raise ValueError("Unvollständiges MP4")
            if start + size > stream.tell():
                boxes.add(kind)
            stream.seek(start + size)
    if not {b"ftyp", b"moov", b"mdat"} <= boxes:
        raise ValueError("Kein vollständiges MP4")
    probe = shutil.which("ffprobe")
    if probe:
        result = subprocess.run(
            [
                probe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_name,width,height",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            timeout=30,
            check=True,
        )
        streams = json.loads(result.stdout).get("streams", [])
        if (
            not streams
            or streams[0].get("codec_name") != "h264"
            or not streams[0].get("width")
            or not streams[0].get("height")
        ):
            raise ValueError("Keine lesbare H.264-Spur")


def finish(link: Link, folder: Path) -> tuple[float, str]:
    """Retry a stopped episode without touching any other take."""
    marker = folder / "session.json"
    session = json.loads(marker.read_text())
    episode = session["id"]
    report = link.control("stop", episode)
    target = folder / "Reachy.wav"
    if set(report["checksums"]) not in ({"Reachy.wav"}, {"Reachy.wav", "Reachy.mp4"}):
        raise ValueError("Unexpected episode contents")
    digest = report["checksums"]["Reachy.wav"]
    if report.get("recover") and session.get("source") == digest and target.is_file():
        with target.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != session.get("repaired"):
                raise FileExistsError("Die wiederhergestellte Audiospur wurde lokal geändert.")
    else:
        link.download(episode, target, digest)
        if report.get("recover"):
            _repair_header(target)
            with target.open("rb") as stream:
                session.update(source=digest, repaired=hashlib.file_digest(stream, "sha256").hexdigest())
            staging = marker.with_suffix(".tmp")
            staging.write_text(json.dumps(session))
            staging.replace(marker)
    with wave.open(str(target), "rb") as wav:
        if wav.getnchannels() != 1 or wav.getsampwidth() != 2 or wav.getframerate() != report["rate"]:
            raise ValueError("Unerwartetes WAV-Format. Die Kopie auf Reachy bleibt erhalten.")
        if target.stat().st_size != 44 + wav.getnframes() * 2:
            raise ValueError("Unvollständige Aufnahme. Die Kopie auf Reachy bleibt erhalten.")
        duration = wav.getnframes() / wav.getframerate()
    warning = report["error"]
    if not warning and not report["peak"]:
        warning = "Keine Sprachausgabe erkannt. Reachy.wav enthält nur Stille."
    camera_warning = report.get("camera_warning", "")
    if "Reachy.mp4" in report["checksums"]:
        video = folder / "Reachy.mp4"
        link.download(episode, video, report["checksums"][video.name])
        try:
            _check_video(video)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            logger.warning("Video check failed: %s", exc)
            return duration, f"{warning} Video nicht bestätigt. Original bleibt auf Reachy.".strip()
    if not warning and not report.get("partial_video"):
        try:
            link.control("clean", episode)
            marker.unlink()
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            logger.warning("Could not remove the verified Pi copy: %s", exc)
            warning = "WAV gespeichert. Aufräumen der temporären Dateien fehlgeschlagen."
    return duration, " ".join(filter(None, [warning, camera_warning, report.get("agenda_warning", "")]))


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

    def command(self, action: str, video: bool = False, agenda: str = "") -> None:
        """Serialize browser controls and run blocking work in the background."""
        if not isinstance(agenda, str) or len(agenda) > 6000:
            raise ValueError("Die Agenda darf höchstens 6000 Zeichen enthalten.")
        agenda.encode("utf-8")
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
            self.thread = threading.Thread(target=target, args=(agenda.strip(),) if action == "start" else ())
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
            note = "Reachy.wav ist auf dem Mac. " if (self.folder / "Reachy.wav").exists() else ""
            self.message = f"{note}Export fehlgeschlagen. Verbindung prüfen und Export wiederholen. {exc}"
            self.phase = "retry"

    def _record(self, agenda: str) -> None:
        episode = uuid.uuid4().hex
        self.folder = None
        try:
            self.output.mkdir(mode=0o700, parents=True, exist_ok=True)
            folder = self.output / (datetime.now().strftime("%Y-%m-%d_%H-%M-%S_") + episode[:6])
            folder.mkdir(mode=0o700)
            marker = folder / "session.json"
            marker.write_text(json.dumps({"id": episode}))
            self.folder = folder
            try:
                reply = self.link.control("start-video" if self.video else "start", episode, agenda)
            except (subprocess.TimeoutExpired, ConnectionError, json.JSONDecodeError):
                # If only the acknowledgement was lost, reattach to this exact take.
                reply = self.link.control("heartbeat", episode)
        except Exception as exc:
            logger.exception("Recording failed")
            self.message = f"Reachy nicht bereit. WLAN, SSH und Podcast Mode prüfen. {exc}"
            self.phase = "error"
            return
        self.started = time.monotonic() - reply["elapsed"]
        self.message = "Agenda übermittelt." if agenda else ""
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
