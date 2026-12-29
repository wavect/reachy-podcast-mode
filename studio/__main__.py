"""Run the browser console locally, install the tap, or retry a take."""

import sys
import json
import logging
import argparse
import subprocess
import webbrowser
from pathlib import Path
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

from .link import STUDIO, Link
from .recorder import Recorder, finish


def serve(recorder: Recorder, port: int, browser: bool) -> None:
    """Serve the local controller and allow its embedded view only on the configured robot."""
    origin = f"http://127.0.0.1:{port}"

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
            elif self.path in ("/", "/embedded"):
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
                recorder.command(request["action"], request.get("video") is True, request.get("agenda", ""))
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
