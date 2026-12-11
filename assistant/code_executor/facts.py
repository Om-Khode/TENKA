"""facts.py — System numbers a sandboxed script cannot read for itself.

TENKA reads them and leaves them as a file in the run's scratch folder.
"""

import json
import logging
import shutil
import time
from pathlib import Path

import psutil

logger = logging.getLogger("code_executor")


def speakers():
    """The default speakers' volume control, in TENKA's own process."""
    import comtypes
    from pycaw.pycaw import AudioUtilities

    try:
        comtypes.CoInitialize()  # this may be a thread that has not used COM yet
    except OSError:  # it already has, in its own way
        pass
    return AudioUtilities.GetSpeakers().EndpointVolume


def _volume_percent() -> int:
    return round(speakers().GetMasterVolumeLevelScalar() * 100)


def _battery_percent() -> int | None:
    battery = psutil.sensors_battery()
    return None if battery is None else round(battery.percent)


def _drives() -> list[dict]:
    drives = []
    for partition in psutil.disk_partitions():
        try:
            usage = shutil.disk_usage(partition.mountpoint)
        except OSError:  # an empty card reader, say
            continue
        drives.append({"root": partition.mountpoint, "free_bytes": usage.free,
                       "total_bytes": usage.total})
    return drives


def _processes() -> list[str]:
    names = {p.info["name"] for p in psutil.process_iter(["name"])}
    return sorted((n for n in names if n), key=str.lower)


def _or_nothing(name: str, read):
    try:
        return read()
    except Exception as e:  # one unreadable number must not lose the others
        logger.debug(f"[CODE] Could not read {name}: {e}")
        return None


def write_facts(path: Path) -> None:
    readers = {
        "memory_percent": lambda: psutil.virtual_memory().percent,
        "cpu_percent": lambda: psutil.cpu_percent(interval=0.1),
        "battery_percent": _battery_percent,
        "uptime_seconds": lambda: int(time.time() - psutil.boot_time()),
        "volume_percent": _volume_percent,
        "drives": _drives,
        "processes": _processes,
    }
    found = {name: _or_nothing(name, read) for name, read in readers.items()}
    path.write_text(json.dumps(found), encoding="utf-8")
