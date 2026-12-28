"""Small SSH command for the Pi. Only Python's standard library is needed."""

import os
import re
import sys
import json
import time
import shutil
import hashlib
from pathlib import Path


def control(root: Path, action: str, episode: str) -> dict[str, object]:
    """Coordinate the owner-only capture directory with the running app."""
    if not re.fullmatch("[0-9a-f]{32}", episode):
        raise ValueError("Invalid episode")
    folder = root / episode
    active = root / "active"
    done = folder / "done"
    if action in ("start", "start-video"):
        folder.mkdir(mode=0o700)
        if action == "start-video":
            (folder / "video").touch()
            (folder / "requested").touch()
        request = folder / "request"
        request.write_text(episode)
        if active.exists() and time.time() - active.stat().st_mtime > 95:
            active.unlink()
        os.link(request, active)
        for _ in range(60):
            if done.exists():
                break
            if (folder / "ready").exists() and (folder / "ready").stat().st_size:
                return {"elapsed": time.monotonic() - float((folder / "ready").read_text())}
            time.sleep(0.05)
        active.unlink(missing_ok=True)
        if done.exists():
            raise RuntimeError(json.loads(done.read_text())["error"])
        raise RuntimeError("Bitte reachy_podcast_mode im Dashboard starten.")
    if action == "heartbeat":
        if not active.exists() or active.read_text() != episode or done.exists():
            raise RuntimeError("Reachy recording ended early")
        os.utime(active)
        return {
            "bytes": (folder / "Reachy.wav").stat().st_size,
            "camera": (folder / "Reachy.mp4").exists() and (folder / "Reachy.mp4").stat().st_size > 1024,
            "warning": (folder / "video-warning").read_text() if (folder / "video-warning").exists() else "",
            "elapsed": time.monotonic() - float((folder / "ready").read_text()),
        }
    if action == "stop":
        if active.exists() and active.read_text() == episode:
            active.unlink()
        for _ in range(180):
            if done.exists():
                report = json.loads(done.read_text())
                checksums = {}
                files = ["Reachy.wav"]
                if (folder / "video-ready").exists():
                    files.append("Reachy.mp4")
                for name in files:
                    digest = hashlib.sha256()
                    with (folder / name).open("rb") as stream:
                        for part in iter(lambda: stream.read(1024**2), b""):
                            digest.update(part)
                    checksums[name] = digest.hexdigest()
                report["partial_video"] = (folder / "Reachy.mp4").exists() and len(files) == 1
                warning = folder / "video-warning"
                if warning.exists():
                    report["camera_warning"] = warning.read_text()
                elif (folder / "requested").exists() and len(files) == 1:
                    report["camera_warning"] = "Kein Video. Kamera-Einstellung und Hardware-Encoder prüfen."
                return {**report, "checksums": checksums}
            time.sleep(0.05)
        raise RuntimeError("Recording not finalized. Recover Reachy.wav from the Pi.")
    if action == "clean" and done.exists():
        shutil.rmtree(folder)
        return {"deleted": True}
    raise ValueError("Invalid operation")


if __name__ == "__main__":
    root = Path.home() / ".local/share/reachy-podcast"
    if not root.is_dir():
        sys.exit("Install Podcast Mode on Reachy first.")
    print(json.dumps(control(root, sys.argv[1], sys.argv[2])))
