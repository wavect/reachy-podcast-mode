"""Apply the playback hooks to the installed Conversation App without replacing its environment."""

import os
import re
import sys
import json
import base64
import shutil
import hashlib
import zipfile
import tempfile
import subprocess
from pathlib import Path


PACKAGE = "reachy_mini_conversation_app"
APP = "reachy_podcast_mode"
VERSION = "1.2.0"


def instrument(source: str) -> str:
    """Recognize the SDK playback paths in supported upstream versions, or fail closed."""
    if "PodcastTap" in source:
        raise ValueError("Use the official Conversation App as the base for installation")
    if "sample_rate, audio_data = handler_output" in source and "input_sample_rate, audio_data" not in source:
        rate = "sample_rate"
    else:
        rate = "self._robot.media.get_output_audio_samplerate()"
    hooks = {
        "self._stop_event = asyncio.Event()": "self._podcast = PodcastTap()",
        "self._robot.media.start_playing()": "self._podcast.open()",
        "self._robot.media.push_audio_sample(audio_frame)": f"self._podcast.push(audio_frame, {rate})",
        "self._robot.media.push_audio_sample(chunk)": "self._podcast.push(chunk, sample_rate, self._playback_clock)",
    }
    if "self._tool_deps.camera_enabled" in source:
        hooks["self._stop_event = asyncio.Event()"] = (
            "self._podcast = PodcastTap(camera_enabled=lambda: bool(self._tool_deps and self._tool_deps.camera_enabled))"
        )
    for line, hook in hooks.items():
        if line.endswith("(chunk)") and line not in source:
            continue
        if source.count(line) != 1:
            raise ValueError(f"Unsupported console.py ({line})")
        source = re.sub(r"^( +)" + re.escape(line) + "$", r"\g<0>\n\1" + hook, source, flags=re.M)
    if source.count("self._podcast.push(") != source.count(".push_audio_sample("):
        raise ValueError("Unrecognized playback path")
    runner = "        asyncio.run(runner())"
    shutdown = '            logger.debug(f"Error stopping playback (may already be stopped): {e}")'
    if source.count(runner) != 1 or source.count(shutdown) != 1:
        raise ValueError("Unsupported stream lifecycle")
    source = source.replace(
        runner, "        try:\n    " + runner + "\n        finally:\n            self._podcast.close()"
    )
    source = source.replace(shutdown, shutdown + "\n        finally:\n            self._podcast.close()")
    anchor = (
        "self._playback_clock = 0.0\n"
        if "self._playback_clock = 0.0\n" in source
        else 'logger.info("User intervention: flushing player queue")\n'
    )
    flush = source.index("def clear_audio_queue(")
    position = source.index(anchor, flush)
    indent = source[source.rfind("\n", 0, position) + 1 : position]
    source = source[:position] + "self._podcast.flush()\n" + indent + source[position:]
    source = source.replace(
        "from reachy_mini_conversation_app.config import",
        "from reachy_podcast_mode.podcast import PodcastTap\nfrom reachy_mini_conversation_app.config import",
        1,
    )
    if "import PodcastTap" not in source or any(hook not in source for line, hook in hooks.items() if line in source):
        raise ValueError("Unsupported imports or lifecycle")
    source = source.replace("Path(__file__).parent", 'Path(__file__).parent.parent / "reachy_mini_conversation_app"')
    # The desktop client probes the root with HEAD before it opens the webview.
    source = source.replace('@settings_app.get("/")', '@settings_app.api_route("/", methods=["GET", "HEAD"])')
    compile(source, "console.py", "exec")
    return source


def build_wheel(package: Path, modules: dict[str, str], directory: Path) -> Path:
    """Build a local dashboard entry point sharing the installed settings and backend."""
    console = instrument((package / "console.py").read_text())
    main = (package / "main.py").read_text()
    if (
        "from reachy_mini_conversation_app.console import LocalStream" not in main
        or "self._get_instance_path().parent" not in main
    ):
        raise ValueError("Unrecognized Conversation App entry point")
    main = main.replace("from reachy_mini_conversation_app.console import", "from reachy_podcast_mode.console import")
    main = main.replace(
        "self._get_instance_path().parent", "self._get_instance_path().parent.parent / 'reachy_mini_conversation_app'"
    )
    main = main.replace(
        "os.path.dirname(os.path.abspath(__file__))",
        "os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'reachy_mini_conversation_app')",
    )
    # The SDK starts serving HTTP before run() connects the conversation backend.
    # LocalStream removes the temporary route when it mounts the full UI.
    init = "        super().__init__(*args, **kwargs)"
    if "    def __init__(" not in main:
        run = "    def run(self, reachy_mini:"
        main = main.replace(run, "    def __init__(self, *args, **kwargs):\n" + init + "\n\n" + run, 1)
    if main.count(init) != 1 or "_detach_framework_root_routes(settings_app)" not in console:
        raise ValueError("Unrecognized dashboard startup sequence")
    main = main.replace(
        init,
        init + "\n"
        "        if self.settings_app is not None:\n"
        "            from reachy_podcast_mode.podcast import startup_page\n"
        '            self.settings_app.add_api_route("/", startup_page, methods=["GET", "HEAD"], include_in_schema=False)',
    )
    factory = "from reachy_mini_conversation_app.huggingface_realtime import HuggingFaceRealtimeHandler"
    supports_agenda = (
        factory in main
        and "async def _refresh_instructions(" in console
        and "        self.handler = handler\n" in console
        and "agenda" in modules
    )
    if supports_agenda:
        main = main.replace(factory, "from reachy_podcast_mode.podcast_agenda import PodcastHandler")
        main = main.replace("return HuggingFaceRealtimeHandler(", "return PodcastHandler(")
        if "return PodcastHandler(" not in main:
            raise ValueError("Unrecognized conversation handler factory")
        console = console.replace(
            "        self.handler = handler\n",
            "        self.handler = handler\n"
            "        handler.read_agenda = lambda: self._podcast.agenda\n"
            "        self._podcast.refresh = self._refresh_instructions\n",
            1,
        )
    root = "def _root() -> FileResponse:\n            return FileResponse(str(index_file))"
    if console.count(root) != 1:
        raise ValueError("Unrecognized Conversation App dashboard route")
    console = console.replace(
        root,
        "def _root() -> Response:\n"
        "            from reachy_podcast_mode.podcast import dashboard_page\n"
        "            return dashboard_page(index_file)",
    )
    info = f"{APP}-{VERSION}.dist-info"
    files = {
        f"{APP}/__init__.py": '"""Reachy Podcast Mode."""',
        f"{APP}/main.py": main,
        f"{APP}/console.py": console,
        f"{APP}/podcast.py": modules["podcast"],
        f"{APP}/desktop.html": modules["desktop"],
        f"{APP}/podcast_camera.py": modules["camera"],
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {APP}\nVersion: {VERSION}\nRequires-Dist: reachy-mini-conversation-app\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: reachy-podcast-mode\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        f"{info}/entry_points.txt": f"[reachy_mini_apps]\n{APP} = {APP}.main:ReachyMiniConversationApp\n",
    }
    if supports_agenda:
        files[f"{APP}/podcast_agenda.py"] = modules["agenda"]
    wheel = directory / f"{APP}-{VERSION}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        records = []
        for name, text in files.items():
            if name.endswith(".py"):
                compile(text, name, "exec")
            payload = text.encode()
            checksum = base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).decode().rstrip("=")
            records.append(f"{name},sha256={checksum},{len(payload)}")
            archive.writestr(name, payload)
        archive.writestr(f"{info}/RECORD", "\n".join([*records, f"{info}/RECORD,,", ""]))
    return wheel


def deploy(package: Path, modules: dict[str, str], remove: bool) -> None:
    """Install or remove only the separate podcast package, offline."""
    interpreter = package.parents[3] / "bin/python"
    if package.name != PACKAGE or not interpreter.is_file():
        raise ValueError("Expected the Conversation App in apps_venv/lib/pythonX.Y/site-packages")
    uv = shutil.which("uv") or ("/opt/uv/uv" if Path("/opt/uv/uv").is_file() else str(Path.home() / ".local/bin/uv"))
    with tempfile.TemporaryDirectory() as work:
        if remove:
            operation = ["uninstall", APP]
        else:
            wheel = build_wheel(package, modules, Path(work))
            operation = ["install", "--no-index", "--no-deps", "--force-reinstall", str(wheel)]
        if os.access(uv, os.X_OK):
            command = [uv, "pip", *operation, "--python", str(interpreter), "--offline"]
        else:
            command = [str(interpreter), "-m", "pip", "--disable-pip-version-check", *operation]
            if remove:
                command.append("-y")
        subprocess.run(command, check=True)
    check = "from importlib.metadata import entry_points; print(len(entry_points(group='reachy_mini_apps', name='reachy_podcast_mode')))"
    count = subprocess.check_output([str(interpreter), "-c", check], text=True).strip()
    if count != ("0" if remove else "1"):
        raise RuntimeError("Unexpected dashboard registration")


if __name__ == "__main__":
    home = Path.home()
    root = home / ".local/share/reachy-podcast"
    if (root / "active").exists() and not (root / (root / "active").read_text() / "done").exists():
        sys.exit("Podcast recording in progress. Stop or recover the session before installing.")
    if len(sys.argv) > 2:
        packages = [Path(sys.argv[2]).expanduser()]
    elif (Path("/venvs/apps_venv") / "lib").is_dir():
        # Wireless OS keeps a second, inactive copy under /restore.
        packages = list(Path("/venvs/apps_venv/lib").glob(f"python*/site-packages/{PACKAGE}"))
    else:
        packages = []
        for parent, directories, _ in os.walk(home):
            if "apps_venv" in directories:
                packages.extend((Path(parent) / "apps_venv").glob(f"lib/python*/site-packages/{PACKAGE}"))
            directories[:] = [
                name
                for name in directories
                if name not in {".cache", ".git", "apps_venv", "node_modules", "site-packages"}
            ]
    if len(packages) != 1:
        sys.exit(f"Expected one Conversation App under apps_venv, found {packages}. Pass the package path explicitly.")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    deploy(packages[0], json.load(sys.stdin), sys.argv[1] == "remove")
    print("OK", APP, "Refresh the dashboard.")
