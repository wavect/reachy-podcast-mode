"""Run the browser console locally, install the tap, or retry a take."""

import sys
import json
import logging
import argparse
import threading
import subprocess
import webbrowser
from pathlib import Path
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

from .link import STUDIO, Link
from .recorder import Recorder, finish


def serve(recorder: Recorder, port: int, browser: bool) -> None:
    """Serve the local controller and allow its embedded view only on the configured robot."""
    origin = f"http://127.0.0.1:{port}"

    draft_lock = threading.Lock()
    draft_agenda = ""
    draft_video = False
    revision = 0
    submitted = False

    class Handler(BaseHTTPRequestHandler):
        def reply(self, body: bytes, kind: str = "application/json", status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            ancestors = "'none'"
            if self.path == "/embedded" and status == 200:
                try:
                    # WebKit checks every ancestor. Reachy Mini Control wraps the
                    # robot dashboard in its own Tauri window on macOS.
                    dashboards = recorder.link.dashboard_origins()
                    if dashboards:
                        ancestors = " ".join([*dashboards, "tauri://localhost"])
                except (OSError, subprocess.SubprocessError) as exc:
                    logging.warning("Could not resolve Reachy dashboard for embedding: %s", exc)
            self.send_header(
                "Content-Security-Policy",
                f"default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors {ancestors}",
            )
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.headers.get("Host") != origin[7:]:
                self.send_error(403)
            elif self.path in ("/", "/embedded", "/rec-all"):
                self.reply((STUDIO / "index.html").read_bytes(), "text/html")
            elif self.path == "/status":
                self.reply(
                    json.dumps(
                        {
                            "phase": recorder.phase,
                            "message": recorder.message,
                            "size": recorder.size,
                            "video": recorder.video,
                            "duration": recorder.duration,
                            "folder": str(recorder.folder or recorder.output),
                        }
                    ).encode()
                )
            else:
                self.send_error(404)

        def do_POST(self) -> None:
            nonlocal draft_agenda, draft_video, revision, submitted
            if (
                self.headers.get("Origin") != origin
                or self.headers.get("Host") != origin[7:]
                or self.path != "/control"
            ):
                self.send_error(403)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 73728:
                    raise ValueError("Invalid request")
                request = json.loads(self.rfile.read(size))
                if not isinstance(request, dict):
                    raise ValueError("Invalid request")
                action = request["action"]
                with draft_lock:
                    if submitted and recorder.phase in ("done", "warning"):
                        draft_agenda, draft_video, submitted = "", False, False
                        revision += 1
                    if action == "draft":
                        if "agenda" in request:
                            if recorder.phase not in ("idle", "done", "warning", "error"):
                                raise RuntimeError("Das Studio ist gerade beschäftigt.")
                            if request.get("revision") != revision:
                                raise RuntimeError("Entwurf in einem anderen Fenster geändert. Bitte neu laden.")
                            agenda = request["agenda"]
                            if not isinstance(agenda, str) or len(agenda) > 6000:
                                raise ValueError("Die Agenda darf höchstens 6000 Zeichen enthalten.")
                            agenda.encode("utf-8")
                            draft_agenda, draft_video = agenda, request.get("video") is True
                            revision += 1
                        draft = {"agenda": draft_agenda, "video": draft_video, "revision": revision}
                        self.reply(json.dumps(draft).encode())
                        return
                    if action == "start":
                        # A hardware button sends just the action. The UI can also supply explicit values.
                        agenda = request.get("agenda", draft_agenda)
                        video = request.get("video", draft_video) is True
                        recorder.command("start", video, agenda)
                        draft_agenda, draft_video, submitted = agenda, video, True
                        revision += 1
                    else:
                        recorder.command(action)
                self.reply(b"{}")
            except (KeyError, TypeError, ValueError, RuntimeError) as exc:
                self.reply(json.dumps({"error": str(exc)}).encode(), status=400)

        def log_message(self, format: str, *args: object) -> None:
            logging.debug(format, *args)

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        print(origin, flush=True)
        if browser:
            webbrowser.open(origin)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            recorder.cancel.set()
            if recorder.thread:
                recorder.thread.join()


def main() -> None:
    """Parse local studio settings."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="reachy")
    parser.add_argument("--package", help="Path to installed Python package on Pi")
    parser.add_argument("--output", type=Path, default=STUDIO.parents[1] / "Episodes")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--install", action="store_true")
    action.add_argument("--remove", action="store_true")
    action.add_argument("--recover", type=Path)
    args = parser.parse_args()
    link = Link(args.host)
    if args.install or args.remove:
        link.install("install" if args.install else "remove", args.package)
    elif args.recover:
        print(finish(link, args.recover))
    else:
        serve(Recorder(link, args.output), args.port, not args.no_browser)


if __name__ == "__main__":
    sys.exit(main())
