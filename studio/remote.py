"""Small SSH command for the Pi. Only Python's standard library is needed."""

import os
import re
import sys
import json
import time
import wave
import shutil
import hashlib
from pathlib import Path


if sys.platform != "win32":
    import fcntl


def _writer_running(folder: Path) -> bool:
    if sys.platform == "win32":
        return True
    with (folder / "request").open("rb") as request:
        try:
            fcntl.flock(request, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def _checksum(folder: Path, name: str) -> str:
    stat = (folder / name).stat()
    cache = folder / f"{name}.sha256"
    signature = f"{stat.st_size}-{stat.st_mtime_ns}"
    if cache.exists():
        version, _, cached = cache.read_text().partition(" ")
        if version == signature and re.fullmatch("[0-9a-f]{64}", cached):
            return cached
    digest = hashlib.sha256()
    with (folder / name).open("rb") as stream:
        for part in iter(lambda: stream.read(1024**2), b""):
            digest.update(part)
    checksum = digest.hexdigest()
    try:
        cache.write_text(f"{signature} {checksum}")
    except OSError as exc:
        print(f"Digest cache unavailable: {exc}", file=sys.stderr)
    return checksum


def _report(folder: Path) -> dict[str, object]:
    done = folder / "done"
    if done.exists():
        report = json.loads(done.read_text())
        if report["error"] and (folder / "Reachy.wav").is_file():
            report["recover"] = True
    else:
        with wave.open(str(folder / "Reachy.wav"), "rb") as voice:
            report = {
                "error": "App abgebrochen. Gerettete Audiospur auf Vollständigkeit prüfen.",
                "rate": voice.getframerate(),
                "recover": True,
            }
    checksums = {}
    files = ["Reachy.wav"]
    if (folder / "video-ready").exists() and (folder / "Reachy.mp4").is_file():
        files.append("Reachy.mp4")
    for name in files:
        try:
            checksums[name] = _checksum(folder, name)
        except OSError as exc:
            if name == "Reachy.wav":
                raise
            print(f"Video unavailable: {exc}", file=sys.stderr)
            report["camera_warning"] = "Video konnte nicht gelesen werden. Original bleibt auf Reachy."
    report["partial_video"] = (folder / "Reachy.mp4").exists() and "Reachy.mp4" not in checksums
    warning = folder / "video-warning"
    if warning.exists():
        report["camera_warning"] = warning.read_text()
    elif (folder / "requested").exists() and len(files) == 1:
        report["camera_warning"] = "Kein Video. Kamera-Einstellung und Hardware-Encoder prüfen."
    if (folder / "agenda-warning").exists():
        report["agenda_warning"] = "Agenda konnte nicht zurückgesetzt werden. Bitte Podcast Mode neu starten."
    return {**report, "checksums": checksums}


def control(root: Path, action: str, episode: str, agenda: str = "") -> dict[str, object]:
    """Coordinate the owner-only capture directory with the running app."""
    if not re.fullmatch("[0-9a-f]{32}", episode):
        raise ValueError("Invalid episode")
    folder = root / episode
    active = root / "active"
    done = folder / "done"
    if action in ("start", "start-video"):
        if len(agenda) > 6000:
            raise ValueError("Die Agenda darf höchstens 6000 Zeichen enthalten.")
        if agenda and not (root / "agenda-supported").is_file():
            raise RuntimeError("Für die Agenda bitte Podcast Mode ab 1.1.0 installieren und starten.")
        if active.exists():
            if time.time() - active.stat().st_mtime <= 95:
                raise FileExistsError("Eine andere Aufnahme läuft bereits.")
            active.unlink()
        folder.mkdir(mode=0o700)
        if action == "start-video":
            (folder / "video").touch()
            (folder / "requested").touch()
        request = folder / "request"
        request.write_text(episode)
        brief = folder / "agenda"
        try:
            if agenda:
                brief.write_text(agenda, encoding="utf-8")
            os.link(request, active)
            for _ in range(160 if agenda else 60):
                if done.exists() or (folder / "agenda-error").exists():
                    break
                if (folder / "ready").exists() and (folder / "ready").stat().st_size:
                    if agenda and not (folder / "agenda-ready").exists():
                        break
                    return {"elapsed": time.monotonic() - float((folder / "ready").read_text())}
                time.sleep(0.05)
            if active.exists() and active.read_text() == episode:
                active.unlink(missing_ok=True)
            if done.exists():
                raise RuntimeError(json.loads(done.read_text())["error"])
            if agenda:
                raise RuntimeError("Agenda nicht übernommen. Gesprächsverbindung prüfen und erneut starten.")
            raise RuntimeError("Bitte reachy_podcast_mode im Dashboard starten.")
        finally:
            brief.unlink(missing_ok=True)
            if (
                not (folder / "ready").exists()
                and not _writer_running(folder)
                and not (folder / "Reachy.wav").exists()
            ):
                shutil.rmtree(folder)
    if action == "heartbeat":
        if not active.exists() or active.read_text() != episode or done.exists() or not _writer_running(folder):
            raise RuntimeError("Reachy recording ended early")
        os.utime(folder / "request")
        return {
            "bytes": (folder / "Reachy.wav").stat().st_size,
            "camera": (folder / "Reachy.mp4").exists() and (folder / "Reachy.mp4").stat().st_size > 1024,
            "warning": (folder / "video-warning").read_text() if (folder / "video-warning").exists() else "",
            "elapsed": time.monotonic() - float((folder / "ready").read_text()),
        }
    if action == "stop":
        if active.exists() and active.read_text() == episode:
            try:
                (folder / "stop-time").write_text(str(time.monotonic()))
            except OSError as exc:
                print(f"Could not record stop time: {exc}", file=sys.stderr)
            active.unlink()
        for _ in range(180):
            if done.exists() or ((folder / "ready").exists() and not _writer_running(folder)):
                return _report(folder)
            time.sleep(0.05)
        raise RuntimeError("Reachy hat die Aufnahme noch nicht abgeschlossen.")
    if action == "clean" and done.exists():
        shutil.rmtree(folder)
        return {"deleted": True}
    raise ValueError("Invalid operation")


if __name__ == "__main__":
    root = Path.home() / ".local/share/reachy-podcast"
    if not root.is_dir():
        sys.exit("Install Podcast Mode on Reachy first.")
    brief_text = sys.stdin.buffer.read(24001).decode("utf-8") if sys.argv[1] in ("start", "start-video") else ""
    print(json.dumps(control(root, sys.argv[1], sys.argv[2], brief_text)))
