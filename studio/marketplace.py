"""Stage a standalone Reachy community Space from an allowlist of public source files."""

import sys
import shutil
import zipfile
import tempfile
import subprocess
from pathlib import Path

from .install import APP, PACKAGE, build_wheel


ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = "v1.3.1"


def stage(target: Path) -> None:
    """Generate the same playback hooks as the local installer using a known upstream release."""
    source = ROOT / "src" / PACKAGE
    modules = {"podcast": (source / "podcast.py").read_text(), "camera": (source / "podcast_camera.py").read_text()}
    modules["desktop"] = (ROOT / "studio/desktop.html").read_text()
    modules["agenda"] = (source / "podcast_agenda.py").read_text()
    with tempfile.TemporaryDirectory() as work:
        base = Path(work)
        for name in ("main.py", "console.py"):
            (base / name).write_bytes(
                subprocess.check_output(["git", "show", f"{UPSTREAM}:src/{PACKAGE}/{name}"], cwd=ROOT)
            )
        wheel = build_wheel(base, modules, base)
        target.mkdir(parents=True, exist_ok=False)
        package = target / APP
        package.mkdir()
        with zipfile.ZipFile(wheel) as archive:
            (package / "desktop.html").write_bytes(archive.read(f"{APP}/desktop.html"))
            for name in ("main.py", "console.py", "podcast.py", "podcast_camera.py", "podcast_agenda.py"):
                code = archive.read(f"{APP}/{name}").decode()
                if name == "main.py":
                    code = code.replace("ReachyMiniConversationApp", "ReachyPodcastMode")
                if name in ("main.py", "console.py"):
                    code = "# Modified by Wavect for Reachy Podcast Mode. Based on Pollen Robotics v1.3.1.\n" + code
                compile(code, name, "exec")
                (package / name).write_text(code)
    for name in ("index.html", "style.css", "pyproject.toml"):
        shutil.copyfile(ROOT / "studio/space" / name, target / name)
    shutil.copyfile(ROOT / "studio/space/compatibility.py", package / "__init__.py")
    shutil.copyfile(ROOT / "LICENSE", target / "LICENSE")
    instructions = (ROOT / "README.md").read_text().split("\nTo take upstream changes", 1)[0]
    (target / "README.md").write_text(instructions)


if __name__ == "__main__":
    stage(Path(sys.argv[1]))
