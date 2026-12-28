"""Integration tests for the owner-only recording handoff."""

import os
import json
import time
import wave
from pathlib import Path

import numpy as np
import pytest

from studio.link import Link
from studio.remote import control
from studio.install import build_wheel
from studio.recorder import Recorder, finish
from reachy_mini_conversation_app.podcast import PodcastTap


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
def test_interrupted_transfer_and_video_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
        (root / episode / "Reachy.mp4").write_bytes(b"synthetic-video-payload")
        (root / episode / "video-ready").touch()
        control(root, "stop", episode)
        link = Link("unused")
        link.ssh = ["sh", "-c"]
        with pytest.raises(OSError, match="Unvollständige"):
            link.download(episode, tmp_path / "Reachy.wav", "invalid")
        assert (root / episode / "Reachy.wav").exists()
        assert not (tmp_path / "Reachy.wav").exists()
        _, warning = finish(link, tmp_path)
        assert not warning
        assert (tmp_path / "Reachy.mp4").read_bytes() == b"synthetic-video-payload"
        assert not (root / episode).exists()
    finally:
        tap.close()
