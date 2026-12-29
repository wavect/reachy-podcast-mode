"""Integration tests for the owner-only recording handoff."""

import os
import sys
import json
import time
import wave
import shutil
import hashlib
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest

from studio.link import Link
from studio.remote import control
from studio.install import build_wheel
from studio.recorder import Recorder, finish
from reachy_mini_conversation_app.podcast import PodcastTap
from reachy_mini_conversation_app.podcast_agenda import PodcastHandler
from reachy_mini_conversation_app.tools.core_tools import ToolDependencies


def test_recording_preserves_pauses_and_interruptions(tmp_path: Path) -> None:
    """A later reply follows silence, with unplayed audio removed."""
    tap = PodcastTap(tmp_path)
    episode = "a" * 32
    tap.open()
    try:
        tap.push(np.ones(100, np.float32), 16000)
        control(tmp_path, "start", episode)
        start = float((tmp_path / episode / "ready").read_text())
        with pytest.raises(FileExistsError):
            control(tmp_path, "start", "b" * 32)
        tap.push(np.ones(32000, np.float32), 16000, start)
        tap.flush()
        tap.push(np.full(320, -0.5, np.float32), 16000, start + 0.4)
        tap.push(np.full(320, -0.25, np.float32), 16000, start + 0.425)
        time.sleep(0.5)
        report = control(tmp_path, "stop", episode)
        assert not report["error"]
        with wave.open(str(tmp_path / episode / "Reachy.wav"), "rb") as wav:
            assert (wav.getframerate(), wav.getsampwidth(), wav.getnchannels()) == (16000, 2, 1)
            voice = np.frombuffer(wav.readframes(wav.getnframes()), "<i2")
        assert voice.size >= 8000
        assert np.all(voice[3200:6400] == 0)
        assert np.all(voice[6400:6720] == -16384)
        assert np.all(voice[6720:7040] == -8192)
        assert np.all(voice[7040:] == 0)
        assert control(tmp_path, "stop", episode) == report
        control(tmp_path, "clean", episode)
        assert not (tmp_path / episode).exists()
    finally:
        tap.close()


def test_mac_disconnect_expires_capture(tmp_path: Path) -> None:
    """An abandoned lease cannot record the rest of the day."""
    tap = PodcastTap(tmp_path)
    tap.open()
    episode = "c" * 32
    try:
        control(tmp_path, "start", episode)
        os.utime(tmp_path / "active", (0, 0))
        deadline = time.monotonic() + 2
        while not (tmp_path / episode / "done").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert "expired" in str(control(tmp_path, "stop", episode)["error"])
    finally:
        tap.close()


def test_installer_refuses_unknown_console(tmp_path: Path) -> None:
    """Refuse a new layout before changing files."""
    console = tmp_path / "console.py"
    console.write_text("unrecognized = True")
    with pytest.raises(ValueError):
        build_wheel(tmp_path, {}, tmp_path)
    assert list(tmp_path.iterdir()) == [console]


@pytest.mark.skipif(os.name == "nt", reason="Mac SSH transport uses POSIX shell commands")
def test_studio_export_without_camera(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise the SSH payload in a local shell with video unavailable."""
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / ".local/share/reachy-podcast"
    root.mkdir(parents=True)
    tap = PodcastTap(root)
    link = Link("unused")
    link.ssh = ["sh", "-c"]
    recorder = Recorder(link, tmp_path / "episodes")
    tap.open()
    try:
        recorder.command("start", video=True)
        deadline = time.monotonic() + 5
        while recorder.phase == "connecting" and time.monotonic() < deadline:
            time.sleep(0.02)
        assert recorder.phase == "recording"
        tap.push(np.full(320, -0.25, np.float32), 16000)
        time.sleep(0.08)
        assert recorder.folder and recorder.thread
        assert not (recorder.folder / "Reachy.wav").exists()
        recorder.command("stop")
        recorder.thread.join(10)
        assert recorder.phase == "warning"
        assert "Kein Video" in recorder.message
        assert [p.name for p in recorder.folder.iterdir()] == ["Reachy.wav"]
        with wave.open(str(recorder.folder / "Reachy.wav"), "rb") as wav:
            assert np.min(np.frombuffer(wav.readframes(wav.getnframes()), "<i2")) == -8192
    finally:
        recorder.cancel.set()
        tap.close()


@pytest.mark.skipif(os.name == "nt", reason="Mac SSH transport uses POSIX shell commands")
@pytest.mark.parametrize("valid", [False, True])
def test_interrupted_transfer_and_video_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valid: bool) -> None:
    """A broken transfer leaves the Pi originals until both files verify."""
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / ".local/share/reachy-podcast"
    root.mkdir(parents=True)
    episode = "d" * 32
    (tmp_path / "session.json").write_text(json.dumps({"id": episode}))
    tap = PodcastTap(root)
    tap.open()
    try:
        control(root, "start", episode)
        tap.push(np.full(100, 0.1, np.float32), 16000)
        time.sleep(0.05)
        video = root / episode / "Reachy.mp4"
        if valid:
            if not shutil.which("ffmpeg"):
                pytest.skip("Optional ffmpeg generates a real fragmented MP4")
            subprocess.run(
                [
                    "ffmpeg",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=s=640x360:r=10",
                    "-t",
                    "2",
                    "-an",
                    "-c:v",
                    "libx264",
                    "-movflags",
                    "frag_keyframe+empty_moov",
                    "-g",
                    "10",
                    str(video),
                ],
                check=True,
            )
        else:
            video.write_bytes(b"synthetic-video-payload")
        content = video.read_bytes()
        (tmp_path / "Reachy.mp4.partial").write_bytes(content[: len(content) // 2])
        (root / episode / "video-ready").touch()
        control(root, "stop", episode)
        link = Link("unused")
        link.ssh = ["sh", "-c"]
        with pytest.raises(OSError, match="Unvollständige"):
            link.download(episode, tmp_path / "Reachy.wav", "invalid")
        assert (root / episode / "Reachy.wav").exists()
        assert not (tmp_path / "Reachy.wav").exists()
        _, warning = finish(link, tmp_path)
        assert (tmp_path / "Reachy.mp4").read_bytes() == content
        assert (tmp_path / "Reachy.wav").exists()
        if valid:
            assert not warning
            assert not (root / episode).exists()
        else:
            assert "Video nicht bestätigt" in warning
            assert video.exists()
    finally:
        tap.close()


@pytest.mark.skipif(os.name == "nt", reason="Recovery on the Pi uses POSIX file locks")
def test_recover_after_writer_crash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An abrupt exit must leave recoverable audio, including PCM beyond the last header update."""
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / ".local/share/reachy-podcast"
    root.mkdir(parents=True)
    episode = "e" * 32
    (tmp_path / "session.json").write_text(json.dumps({"id": episode}))
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).parents[1] / "src"))
    code = """
import os, time, sys
from pathlib import Path
import numpy as np
from reachy_mini_conversation_app.podcast import PodcastTap
tap = PodcastTap()
tap.open()
folder = tap.root / sys.argv[1]
while not (folder / "ready").exists():
    time.sleep(0.01)
for _ in range(24):
    tap.push(np.full(1024, 0.125, np.float32), 24000)
    time.sleep(0.01)
os._exit(3)
"""
    with subprocess.Popen([sys.executable, "-c", code, episode]) as process:
        try:
            control(root, "start", episode)
            assert process.wait(timeout=8) == 3
        finally:
            if process.poll() is None:
                process.kill()
    remote = root / episode / "Reachy.wav"
    original = remote.read_bytes()
    assert not (root / episode / "done").exists()
    with pytest.raises(RuntimeError, match="ended early"):
        control(root, "heartbeat", episode)
    link = Link("unused")
    link.ssh = ["sh", "-c"]
    _, warning = finish(link, tmp_path)
    assert "abgebrochen" in warning
    with wave.open(str(tmp_path / "Reachy.wav"), "rb") as wav:
        assert wav.getframerate() == 24000
        assert wav.getnframes() * 2 + 44 == len(original)
        assert wav.getnframes() > 8192
    assert remote.read_bytes() == original
    assert finish(link, tmp_path)[1] == warning


@pytest.mark.skipif(os.name == "nt", reason="Mac SSH transport uses POSIX shell commands")
def test_download_resumes_and_preserves_local_edits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A retry should request only the missing suffix and leave edited media alone."""
    monkeypatch.setenv("HOME", str(tmp_path))
    episode = "f" * 32
    folder = tmp_path / ".local/share/reachy-podcast" / episode
    folder.mkdir(parents=True)
    remote = folder / "Reachy.mp4"
    content = b"start" + b"middle" * 1000 + b"end"
    remote.write_bytes(content)
    expected = hashlib.sha256(content).hexdigest()
    local = tmp_path / "Reachy.mp4"
    (tmp_path / "Reachy.mp4.partial").write_bytes(content[:900])
    link = Link("unused")
    link.ssh = ["sh", "-c"]
    link.download(episode, local, expected)
    assert local.read_bytes() == content
    remote.unlink()
    link.download(episode, local, expected)
    local.write_bytes(b"local edit")
    with pytest.raises(FileExistsError):
        link.download(episode, local, expected)
    assert local.read_bytes() == b"local edit"


def test_full_pcm_range_is_bit_exact(tmp_path: Path) -> None:
    """All 65536 signed sample values survive conversion and queue splitting."""
    root = tmp_path
    episode = "1" * 32
    pcm = np.arange(-32768, 32768, dtype="<i2")
    tap = PodcastTap(root)
    tap.open()
    try:
        control(root, "start", episode)
        start = float((root / episode / "ready").read_text())
        tap.push(pcm.astype(np.float32) / 32768, 48000, start)
        time.sleep(1.42)
        control(root, "stop", episode)
        with wave.open(str(root / episode / "Reachy.wav"), "rb") as wav:
            assert wav.readframes(len(pcm)) == pcm.tobytes()
    finally:
        tap.close()


def test_camera_start_failure_isolated_from_audio(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing encoder process must leave the microphone-free WAV path usable."""
    tap = PodcastTap(tmp_path, camera_enabled=lambda: True)
    episode = "2" * 32
    settings = {}
    monkeypatch.setitem(sys.modules, "gstreamer_libs", sys)
    monkeypatch.setenv("GST_PLUGIN_SCANNER_1_0", "parent-scanner")
    monkeypatch.setenv("GST_REGISTRY_1_0", "parent-registry")

    def fail_camera(command: list[str], env: dict[str, str]) -> None:
        settings.update(env)
        raise OSError("Camera unavailable")

    monkeypatch.setattr(subprocess, "Popen", fail_camera)
    tap.open()
    try:
        control(tmp_path, "start-video", episode)
        tap.push(np.ones(150, np.float32) * 0.25, 16000)
        time.sleep(0.06)
        report = control(tmp_path, "stop", episode)
        assert not report["error"]
        assert report["peak"] == 0.25
        assert report["camera_warning"]
        assert settings and "GST_PLUGIN_SCANNER_1_0" not in settings and "GST_REGISTRY_1_0" not in settings
    finally:
        tap.close()


def test_dashboard_install_initializes_private_recording_directory(tmp_path: Path) -> None:
    """A Space install has no local installer to create the control directory."""
    root = tmp_path / "new" / "reachy-podcast"
    tap = PodcastTap(root)
    tap.open()
    try:
        assert root.is_dir()
        if os.name == "posix":
            assert root.stat().st_mode & 0o077 == 0
        assert not list(root.iterdir())
    finally:
        tap.close()


@pytest.mark.skipif(os.name == "nt", reason="Mac SSH transport uses POSIX shell commands")
def test_agenda_is_scoped_to_one_take(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Pass Unicode notes through stdin, reconnect and restore the active personality at stop."""
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / ".local/share/reachy-podcast"
    link = Link("unused")
    link.ssh = ["sh", "-c"]
    episode = "3" * 32
    brief = "Über Roboter 🤖\n" + "1. Was überrascht dich?\n" * 100 + "$(false)"
    tap = PodcastTap(root)
    handler = PodcastHandler(ToolDependencies(reachy_mini=MagicMock(), movement_manager=MagicMock()))
    handler.connection = MagicMock()
    update = AsyncMock()
    handler.connection.session.update = update
    handler.read_agenda = lambda: tap.agenda
    tap.refresh = handler.refresh_instructions
    original = handler._get_session_config([])["instructions"]
    tap.open()
    try:
        link.control("start", episode, brief)
        first = update.await_args.kwargs["session"]["instructions"]
        assert first.startswith(original) and first.endswith(brief)
        assert handler._get_session_config([])["instructions"] == first
        assert not (root / episode / "agenda").exists()
        tap.push(np.ones(400, np.float32), 16000)
        time.sleep(0.06)
        report = link.control("stop", episode)
        assert not report["error"] and not report.get("agenda_warning")
        assert update.await_args.kwargs["session"]["instructions"] == original
        assert handler._get_session_config([])["instructions"] == original
        assert tap.agenda == ""
        assert all(brief.encode() not in item.read_bytes() for item in (root / episode).iterdir())
        link.control("clean", episode)
    finally:
        tap.close()
    assert not list(root.iterdir())


def test_agenda_requires_live_session(tmp_path: Path) -> None:
    """Refuse an unsupported or disconnected session before recording any audio."""
    episode = "4" * 32
    with pytest.raises(RuntimeError, match="1.1.0"):
        control(tmp_path, "start", episode, "outline")
    tap = PodcastTap(tmp_path)
    tap.refresh = AsyncMock(return_value=False)
    tap.open()
    try:
        with pytest.raises(RuntimeError, match="Agenda nicht übernommen"):
            control(tmp_path, "start", episode, "outline")
        assert not (tmp_path / "active").exists()
        assert not (tmp_path / episode).exists()
        assert tap.agenda == ""
        with pytest.raises(ValueError, match="6000"):
            control(tmp_path, "start", episode, "a" * 6001)
    finally:
        tap.close()
