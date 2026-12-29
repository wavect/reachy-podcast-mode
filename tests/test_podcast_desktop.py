"""Desktop conversation shell and Mac controller integration."""

import threading
import subprocess
from pathlib import Path
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from studio import __main__ as studio
from studio.link import STUDIO, Link
from studio.recorder import Recorder
from reachy_mini_conversation_app import podcast


def test_dashboard_adds_studio_without_touching_shared_index(monkeypatch: pytest.MonkeyPatch) -> None:
    """The conversation shell stays intact on disk and contains a single studio button in memory."""
    index = Path(podcast.__file__).parent / "static/index.html"
    original = index.read_bytes()
    monkeypatch.setattr(podcast, "__file__", str(STUDIO / "podcast.py"))
    page = podcast.dashboard_page(index)
    assert page.status_code == 200
    assert bytes(page.body).count(b'id="podcast-open"') == 1
    assert b'id="podcast-studio"' in bytes(page.body)
    assert b'data-action="open-tools"' in bytes(page.body)
    assert b"/static/js/main.js" in bytes(page.body)
    assert index.read_bytes() == original


def test_only_configured_dashboard_can_embed_studio(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Embedding grants neither cross-origin recording commands nor general framing of localhost."""
    link = Link("robot")
    recorder = Recorder(link, tmp_path)
    address = "http://192.0.2.5:7860"
    monkeypatch.setattr(
        subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, stdout="hostname 192.0.2.5\n")
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), studio.BaseHTTPRequestHandler)
    monkeypatch.setattr(studio, "ThreadingHTTPServer", lambda addr, handler: _configure(server, handler))
    origin = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=studio.serve, args=(recorder, server.server_port, False), daemon=True)
    thread.start()
    try:
        for path, parents in [("/", "'none'"), ("/status", "'none'"), ("/embedded", address + " tauri://localhost")]:
            with urlopen(origin + path, timeout=3) as response:
                assert response.headers["Content-Security-Policy"].endswith("frame-ancestors " + parents)
                if path == "/embedded":
                    assert b"reachy-studio-ready" in response.read()
        with pytest.raises(HTTPError) as error:
            urlopen(Request(origin + "/control", data=b'{"action":"start"}', headers={"Origin": address}), timeout=3)
        assert error.value.code == 403
        assert recorder.phase == "idle"
        monkeypatch.setattr(link, "dashboard_origins", lambda: [])
        with urlopen(origin + "/embedded", timeout=3) as response:
            assert response.headers["Content-Security-Policy"].endswith("frame-ancestors 'none'")
    finally:
        server.shutdown()
        thread.join(timeout=3)


def _configure(server: ThreadingHTTPServer, handler: type[studio.BaseHTTPRequestHandler]) -> ThreadingHTTPServer:
    server.RequestHandlerClass = handler
    return server


def test_hardware_start_uses_studio_draft_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A button can start the prepared take without duplicating or retaining its agenda."""
    recorder = Recorder(Link("robot"), tmp_path)
    starts: list[tuple[str, bool, str]] = []

    def capture(action: str, video: bool, agenda: str) -> None:
        starts.append((action, video, agenda))

    monkeypatch.setattr(recorder, "command", capture)
    server = ThreadingHTTPServer(("127.0.0.1", 0), studio.BaseHTTPRequestHandler)
    monkeypatch.setattr(studio, "ThreadingHTTPServer", lambda addr, handler: _configure(server, handler))
    origin = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=studio.serve, args=(recorder, server.server_port, False), daemon=True)
    thread.start()

    def post(body: bytes) -> bytes:
        with urlopen(Request(origin + "/control", data=body, headers={"Origin": origin}), timeout=3) as response:
            return response.read()

    try:
        draft = b'{"action":"draft","revision":0,"agenda":"Interview","video":true}'
        assert b"Interview" in post(draft)
        with pytest.raises(HTTPError):
            post(draft)
        assert not starts
        post(b'{"action":"start"}')
        assert starts == [("start", True, "Interview")]
        recorder.phase = "done"
        post(b'{"action":"start"}')
        assert starts[-1] == ("start", False, "")
    finally:
        server.shutdown()
        thread.join(timeout=3)
