"""SSH transport for the studio."""

import os
import re
import json
import shlex
import socket
import hashlib
import ipaddress
import subprocess
from pathlib import Path


STUDIO = Path(__file__).resolve().parent


class Link:
    """Use an existing, trusted SSH host without copying credentials."""

    def __init__(self, host: str) -> None:
        """Keep host and script arguments separate from shell input."""
        self.ssh = [
            "ssh",
            "-T",
            "-oBatchMode=yes",
            "-oConnectTimeout=5",
            "-oServerAliveInterval=10",
            "-oServerAliveCountMax=3",
            "--",
            host,
        ]
        self.remote = (STUDIO / "remote.py").read_text()

    def dashboard_origins(self) -> list[str]:
        """Restrict embedding to the configured robot's conversation port."""
        result = subprocess.run(
            ["ssh", "-G", "--", self.ssh[-1]],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        host = next((line[9:] for line in result.stdout.splitlines() if line.startswith("hostname ")), "")
        if not host or not re.fullmatch(r"[a-zA-Z0-9.:-]+", host):
            return []
        names = {host.lower()} if ":" not in host else set()
        for address in socket.getaddrinfo(host, 7860, type=socket.SOCK_STREAM):
            ip = ipaddress.ip_address(address[4][0])
            names.add(f"[{ip}]" if ip.version == 6 else str(ip))
        return [f"http://{name}:7860" for name in sorted(names)]

    def install(self, action: str, package: str | None) -> None:
        """Send just the installer and the capture module."""
        script = (STUDIO / "install.py").read_text()
        module = STUDIO.parent / "src/reachy_mini_conversation_app/podcast.py"
        args = ["python3", "-c", script, action]
        if package:
            args.append(package)
        subprocess.run(
            [*self.ssh, shlex.join(args)],
            input=json.dumps(
                {
                    "podcast": module.read_text(),
                    "camera": module.with_name("podcast_camera.py").read_text(),
                    "agenda": module.with_name("podcast_agenda.py").read_text(),
                    "desktop": (STUDIO / "desktop.html").read_text(),
                }
            ).encode(),
            check=True,
            timeout=120,
        )

    def control(self, action: str, episode: str, agenda: str = "") -> dict:
        """Exchange a single request and a JSON response."""
        command = shlex.join(["python3", "-c", self.remote, action, episode])
        result = subprocess.run(
            [*self.ssh, command],
            input=agenda,
            capture_output=True,
            timeout=300 if action == "stop" else 15,
            text=True,
            encoding="utf-8",
        )
        if result.returncode == 255:
            raise ConnectionError(result.stderr.strip() or "SSH failed")
        if result.returncode:
            raise RuntimeError(result.stderr.strip().splitlines()[-1] if result.stderr.strip() else "SSH failed")
        return json.loads(result.stdout)

    def download(self, episode: str, target: Path, expected: str) -> None:
        """Replace the local copy only after verifying the full transfer."""
        if not re.fullmatch("[a-f0-9]{32}", episode):
            raise ValueError("Invalid episode")
        if target.name not in ("Reachy.wav", "Reachy.mp4"):
            raise ValueError("Invalid media filename")
        if target.exists():
            with target.open("rb") as existing:
                if hashlib.file_digest(existing, "sha256").hexdigest() == expected:
                    return
            raise FileExistsError(f"{target.name} wurde lokal geändert. Bitte vor dem Wiederholen umbenennen.")
        partial = target.with_suffix(target.suffix + ".partial")
        if partial.is_symlink():
            raise ValueError("Invalid partial file")
        with partial.open("ab") as stream:
            offset = stream.tell()
            remote = f"~/.local/share/reachy-podcast/{episode}/{target.name}"
            subprocess.run(
                [*self.ssh, f"tail -c +{offset + 1} {remote}"],
                stdout=stream,
                check=True,
                timeout=3600,
            )
            os.fsync(stream.fileno())
        with partial.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != expected:
            partial.unlink()
            raise OSError("Unvollständige Übertragung. Export erneut versuchen.")
        partial.replace(target)
