"""Suite-wide fixtures."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from rustyfarian_bench import serial_lines


@pytest.fixture(autouse=True)
def no_real_espflash(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A test that reaches the real `espflash` fails.

    Otherwise its outcome depends on the machine: where espflash is missing (CI) `device.probe`
    reads "no board", where it is installed it probes a real port. The runner turns exceptions
    into verdicts, so the call is also recorded and the test fails at teardown.
    Tests that fake `subprocess.run` themselves replace this guard.
    """
    real_run = subprocess.run
    reached: list[str] = []

    def run(argv: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(argv, (list, tuple)) and argv and Path(str(argv[0])).name == "espflash":
            reached.append(" ".join(map(str, argv)))
            raise AssertionError(f"a test ran the real espflash: {reached[-1]}")
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    yield
    assert not reached, f"a test ran the real espflash: {reached}"


@pytest.fixture(autouse=True)
def short_boot_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Entering a SerialLines that resets the board waits for the boot to settle (seconds in
    real life); keep that wait to milliseconds so every test that opens a fake port stays fast.
    Tests of the wait itself set their own values over these."""
    monkeypatch.setattr(serial_lines, "BOOT_QUIET", 0.02, raising=False)
    monkeypatch.setattr(serial_lines, "BOOT_SETTLE", 0.1, raising=False)
