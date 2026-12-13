"""What the machine did while a trial ran (AIOS Subtask 23a; known issue
62): the power source, the lid, and how long the system slept.

A closed lid suspends a run that ``caffeinate -i`` was meant to keep
awake, and nothing in a trial's record said so. A sleep is measured, not
inferred: one clock goes on while the system sleeps and the other stops,
so their difference over a trial is the time asleep. The power source and
the lid are read at the trial's start and end (macOS; None elsewhere, and
None when the tool does not answer).
"""
import subprocess
import sys
import time
from typing import Any, Callable, Dict, Optional

DARWIN = sys.platform == "darwin"
# A difference under this is the clocks' own reading order, not a sleep.
SLEEP_FLOOR_SECONDS = 1.0


def _clock(name: str) -> Optional[float]:
    identifier = getattr(time, name, None)
    return None if identifier is None else time.clock_gettime(identifier)


def awake_seconds() -> Optional[float]:
    """A clock that stops while the system sleeps."""
    return _clock("CLOCK_UPTIME_RAW" if DARWIN else "CLOCK_MONOTONIC")


def elapsed_seconds() -> Optional[float]:
    """A clock that goes on while the system sleeps."""
    return _clock("CLOCK_MONOTONIC_RAW" if DARWIN else "CLOCK_BOOTTIME")


def _output(*command: str) -> str:
    try:
        return subprocess.run(command, capture_output=True, text=True,
                              timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def power_source(output: Callable[..., str] = _output) -> Optional[str]:
    """``"ac"``, ``"battery"``, or None when it cannot be read."""
    text = output("pmset", "-g", "ps")
    if "'AC Power'" in text:
        return "ac"
    return "battery" if "'Battery Power'" in text else None


def lid_closed(output: Callable[..., str] = _output) -> Optional[bool]:
    """Whether the laptop's lid is closed; None without one."""
    for line in output("ioreg", "-r", "-k", "AppleClamshellState", "-d",
                       "4").splitlines():
        if '"AppleClamshellState"' in line:
            return line.rstrip().endswith("Yes")
    return None


class Watch:
    """The machine over one trial: built at its start, ``stop()`` at its
    end gives the record."""

    def __init__(self, awake=awake_seconds, elapsed=elapsed_seconds,
                 power=power_source, lid=lid_closed):
        self._read = (awake, elapsed, power, lid)
        self.power, self.lid = power(), lid()
        self.awake, self.elapsed = awake(), elapsed()

    def stop(self) -> Dict[str, Any]:
        awake, elapsed, power, lid = self._read
        ran, passed = awake(), elapsed()
        slept = None
        if None not in (ran, passed, self.awake, self.elapsed):
            slept = (passed - self.elapsed) - (ran - self.awake)
            slept = round(slept, 1) if slept >= SLEEP_FLOOR_SECONDS else 0.0
        return {"platform": sys.platform, "power": [self.power, power()],
                "lid_closed": [self.lid, lid()], "slept_seconds": slept}


def problems(record: Optional[dict]) -> list:
    """Why a trial's record disqualifies it: a sleep, battery power or a
    closed lid. A trial without a record is named, and on a Mac so is one
    whose power source or lid could be read at neither end."""
    if not isinstance(record, dict):
        return ["no machine record"]
    found = []
    if record.get("slept_seconds") is None:
        found.append("sleep not measured")
    elif record["slept_seconds"] > 0:
        found.append(f"slept {record['slept_seconds']} s")
    if "battery" in (record.get("power") or []):
        found.append("on battery")
    if True in (record.get("lid_closed") or []):
        found.append("lid closed")
    if record.get("platform") == "darwin":
        found += [f"{name} not read" for name in ("power", "lid_closed")
                  if set(record.get(name) or [None]) == {None}]
    return found
