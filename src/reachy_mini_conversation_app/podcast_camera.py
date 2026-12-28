"""Optional low-priority capture of the daemon's shared camera on a Wireless Pi."""

import os
import sys
import time
import shutil
import logging
from pathlib import Path

import gi


gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402


def _overloaded(folder: Path) -> bool:
    temp = Path("/sys/class/thermal/thermal_zone0/temp")
    return (
        (temp.is_file() and int(temp.read_text()) >= 76000)
        or os.getloadavg()[0] > (os.cpu_count() or 1) * 0.9
        or shutil.disk_usage(folder).free < 512 * 1024**2
    )


def record(folder: Path) -> str:
    """Record without opening the physical camera or using a software encoder."""
    os.nice(12)
    feed = Path("/tmp/reachymini_camera_socket")
    if not feed.is_socket():
        return "Kein freigegebenes Kamerabild."
    if shutil.disk_usage(folder).free < 1024**3:
        return "Zu wenig Speicher für Video."
    if _overloaded(folder):
        return "Video wegen Last oder Temperatur deaktiviert."
    Gst.init(None)
    if not Gst.ElementFactory.find("unixfdsrc"):
        return "Das Kameramodul des Daemons fehlt."
    if not Gst.ElementFactory.find("v4l2h264enc"):
        return "Kein H.264-Hardware-Encoder verfügbar."
    pipeline = Gst.parse_launch(
        f"unixfdsrc socket-path={feed} ! queue max-size-buffers=2 leaky=downstream ! "
        "videorate drop-only=true max-rate=10 ! videoscale ! videoconvert ! "
        "video/x-raw,format=I420,width=640,height=360 ! "
        'v4l2h264enc extra-controls="controls,video_bitrate=1200000,h264_i_frame_period=10" ! '
        "h264parse ! mp4mux fragment-duration=1000 ! filesink name=output sync=false"
    )
    target = folder / "Reachy.mp4"
    pipeline.get_by_name("output").set_property("location", str(target))
    bus = pipeline.get_bus()
    active = folder.parent / "active"
    warning = ""
    last_growth = time.monotonic()
    next_check = last_growth + 2
    size = 0
    try:
        pipeline.set_state(Gst.State.PLAYING)
        while (folder / "video").exists():
            try:
                if active.read_text() != folder.name or time.time() - active.stat().st_mtime > 90:
                    break
            except FileNotFoundError:
                break
            if bus.timed_pop_filtered(Gst.SECOND // 4, Gst.MessageType.ERROR | Gst.MessageType.EOS):
                return "Kamera oder Hardware-Encoder nicht verfügbar."
            if os.getppid() == 1:
                break
            if target.exists() and target.stat().st_size > size:
                size = target.stat().st_size
                last_growth = time.monotonic()
            if time.monotonic() - last_growth > 10:
                warning = "Kein Videofortschritt."
                break
            if time.monotonic() >= next_check:
                next_check = time.monotonic() + 2
                if _overloaded(folder):
                    warning = "Video wegen Last, Temperatur oder Speicherplatz gestoppt."
                    break
        if not (folder / "video").exists() and active.exists() and not warning:
            warning = "Kamera während der Aufnahme deaktiviert."
        pipeline.send_event(Gst.Event.new_eos())
        message = bus.timed_pop_filtered(3 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
        if not message or message.type != Gst.MessageType.EOS or not target.exists() or target.stat().st_size < 1024:
            return "Video konnte nicht abgeschlossen werden."
        (folder / "video-ready").touch()
        return warning
    finally:
        pipeline.set_state(Gst.State.NULL)


if __name__ == "__main__":
    folder = Path(sys.argv[1])
    try:
        warning = record(folder)
    except Exception:
        logging.exception("Podcast camera pipeline failed")
        warning = "Kamerafehler. Die Audioaufnahme läuft unabhängig weiter."
    if warning:
        (folder / "video-warning").write_text(warning)
