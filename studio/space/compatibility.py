"""Check the robot's installed backend before importing the dashboard app."""

from importlib.metadata import PackageNotFoundError, version


try:
    installed = version("reachy-mini-conversation-app")
except PackageNotFoundError as exc:
    raise RuntimeError("Install and configure Conversation App 1.3.1 in the robot dashboard first.") from exc

if installed != "1.3.1":
    raise RuntimeError(
        f"Podcast Mode requires Conversation App 1.3.1, found {installed}. "
        "Use the version-adaptive installer at https://github.com/wavect/reachy-podcast-mode."
    )
