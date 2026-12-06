from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
import serial

from rustyfarian_bench import runner, serial_lines, ui
from rustyfarian_bench.config import BenchConfig, Board, ResetMode, Scenario, Step
from rustyfarian_bench.device import Device
from rustyfarian_bench.identity import BoardIdentity, Resolver
from rustyfarian_bench.serial_lines import DOWNLOAD_HINT, SerialLines, download_hint
from rustyfarian_bench.steps import StepResult, run_step

from .fakes import FakeSerialWorld, ListedPort, ScriptItem, shrink_sleep, wait_until

PORT = "/dev/fake-port"

ROM_DOWNLOAD = "rst:0x15 (USB_UART_CHIP_RESET),boot:0x10 (DOWNLOAD(USB/UART0))"
ROM_FLASH = "rst:0x15 (USB_UART_CHIP_RESET),boot:0x18 (SPI_FAST_FLASH_BOOT)"


def test_download_boot_line_yields_hint() -> None:
    assert download_hint(ROM_DOWNLOAD) == DOWNLOAD_HINT


def test_waiting_for_download_yields_hint() -> None:
    assert download_hint("waiting for download") == DOWNLOAD_HINT


def test_normal_boot_and_app_lines_yield_nothing() -> None:
    assert download_hint(ROM_FLASH) is None
    assert download_hint("B3F button ready on GPIO 41 — press to test.") is None
    assert download_hint("") is None


def make(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    world: FakeSerialWorld,
    reset: ResetMode = "none",
) -> SerialLines:
    shrink_sleep(monkeypatch)
    world.install(monkeypatch)
    if not world.default_present:
        # A port that may not be there must not make entering wait out a whole pulse.
        monkeypatch.setattr(serial_lines, "PULSE_WAIT", 0.5)
    return SerialLines(PORT, tmp_path / "run.log", echo=False, reset=reset)


def lines_of(sl: SerialLines, n: int) -> list[str | None]:
    return [sl.get(2.0) for _ in range(n)]


def gate_then(gate: threading.Event, *rest: ScriptItem) -> list[ScriptItem]:
    """Script that holds the reader until the test has taken its t0."""

    def hold() -> None:
        gate.wait(2.0)

    return [hold, *rest]


def test_chunks_and_crlf_are_split_into_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = FakeSerialWorld([b"ab", b"c\r\nde", b"f\n"])
    with make(tmp_path, monkeypatch, world) as sl:
        assert lines_of(sl, 2) == ["abc", "def"]
    assert (tmp_path / "run.log").read_text(encoding="utf-8") == "abc\ndef\n"


def test_partial_line_is_dropped_on_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = FakeSerialWorld([b"x\npar", serial.SerialException("gone")], [b"b\n"])
    with make(tmp_path, monkeypatch, world) as sl:
        assert lines_of(sl, 2) == ["x", "b"]


def test_hard_reset_runs_once_across_reconnects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = FakeSerialWorld([serial.SerialException("re-enumerated")], [])
    with make(tmp_path, monkeypatch, world, reset="rts"):
        assert wait_until(world.exhausted.is_set)
    pulses = [sum(e == "rts=True" for e in s.events) for s in world.opened]
    assert pulses[0] == 1
    assert sum(pulses) == 1
    assert len(world.opened) >= 2


def test_enter_waits_for_first_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world = FakeSerialWorld([b"hello\n"], present=False)
    timer = threading.Timer(0.1, world.paths.add, args=(PORT,))
    sl = make(tmp_path, monkeypatch, world)
    timer.start()
    try:
        with sl:
            assert len(world.opened) == 1  # the first step cannot race the reader
    finally:
        timer.join()


def test_never_opening_counts_as_lost(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(serial_lines, "FIRST_OPEN_WAIT", 0.2)
    world = FakeSerialWorld(present=False)
    with make(tmp_path, monkeypatch, world) as sl:
        assert sl.link_lost_since(time.monotonic())
    assert not world.opened


def test_reset_reenumeration_within_grace_is_not_a_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = FakeSerialWorld([serial.SerialException("re-enumerated")], [b"banner\n"])
    with make(tmp_path, monkeypatch, world, reset="rts") as sl:
        t0 = time.monotonic()
        assert sl.get(2.0) == "banner"
        assert not sl.link_lost_since(t0)


def unplug(world: FakeSerialWorld) -> ScriptItem:
    def go() -> None:
        world.paths.discard(PORT)
        raise serial.SerialException("re-enumerating")

    return go


def test_reset_reenumeration_still_open_within_grace_is_not_a_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = FakeSerialWorld(present=False)
    world.paths.add(PORT)
    world.scripts.append([unplug(world)])
    with make(tmp_path, monkeypatch, world, reset="rts") as sl:
        t0 = time.monotonic()
        assert wait_until(lambda: PORT not in world.paths)
        assert not sl.link_lost_since(t0)  # port still gone, but inside the reset's grace


def test_reset_outage_still_open_after_grace_is_a_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(serial_lines, "RESET_GRACE", 0.05)
    world = FakeSerialWorld(present=False)
    world.paths.add(PORT)
    world.scripts.append([unplug(world)])
    with make(tmp_path, monkeypatch, world, reset="rts") as sl:
        t0 = time.monotonic()
        assert wait_until(lambda: sl.link_lost_since(t0))  # the board never came back


def test_loss_after_grace_is_counted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(serial_lines, "RESET_GRACE", 0.05)

    # time.sleep is shrunk by make(), so wait on an event for a real 0.2 s
    def pause() -> None:
        threading.Event().wait(0.2)

    world = FakeSerialWorld([pause, serial.SerialException("unplugged")], [])
    with make(tmp_path, monkeypatch, world, reset="rts") as sl:
        t0 = time.monotonic()
        assert wait_until(world.exhausted.is_set)
        assert sl.link_lost_since(t0)
        assert not sl.link_lost_since(time.monotonic())  # recovered: later windows are clean


@pytest.mark.parametrize("exc", [serial.SerialException("x"), OSError(5, "EIO")])
def test_read_error_is_a_loss_and_reader_reconnects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: BaseException
) -> None:
    gate = threading.Event()
    world = FakeSerialWorld(gate_then(gate, b"a\n", exc), [b"b\n"])
    with make(tmp_path, monkeypatch, world) as sl:
        t0 = time.monotonic()
        gate.set()
        assert lines_of(sl, 2) == ["a", "b"]
        assert sl.link_lost_since(t0)
        assert not sl.link_lost_since(time.monotonic())


@pytest.mark.parametrize("exc", [serial.SerialException("busy"), OSError(16, "EBUSY")])
def test_open_error_is_a_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: BaseException
) -> None:
    gate = threading.Event()
    world = FakeSerialWorld(gate_then(gate, serial.SerialException("gone")), exc, [b"b\n"])
    with make(tmp_path, monkeypatch, world) as sl:
        t0 = time.monotonic()
        gate.set()
        assert sl.get(2.0) == "b"
        assert sl.link_lost_since(t0)


def test_empty_read_with_vanished_path_is_a_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # macOS keeps returning b"" from a vanished tty instead of raising.
    gate = threading.Event()
    world = FakeSerialWorld(gate_then(gate, lambda: world.paths.discard(PORT)), present=False)
    world.paths.add(PORT)
    with make(tmp_path, monkeypatch, world) as sl:
        t0 = time.monotonic()
        assert not sl.link_lost_since(t0)
        gate.set()
        assert wait_until(lambda: sl.link_lost_since(t0))


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_reader_crash_marks_link_lost(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = threading.Event()
    world = FakeSerialWorld(gate_then(gate, ValueError("boom")))
    with make(tmp_path, monkeypatch, world) as sl:
        t0 = time.monotonic()
        gate.set()
        assert wait_until(lambda: sl.link_lost_since(t0))


def test_exit_joins_thread_and_is_not_a_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = FakeSerialWorld([b"a\n"])
    sl = make(tmp_path, monkeypatch, world)
    with sl:
        t0 = time.monotonic()
        assert sl.get(2.0) == "a"
    assert not sl._thread.is_alive()
    assert not sl.link_lost_since(t0)


@pytest.mark.parametrize("mode", ["rts", "none"])
def test_opening_never_holds_an_esp_in_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: ResetMode
) -> None:
    # RTS high with DTR low resets a USB-Serial-JTAG chip (and EN on auto-reset bridges);
    # a reopen after re-enumeration, e.g. a deep-sleep wake, must not pass through it.
    world = FakeSerialWorld([serial.SerialException("re-enumerated")], [])
    with make(tmp_path, monkeypatch, world, reset=mode):
        assert wait_until(world.exhausted.is_set)
    assert len(world.opened) >= 2
    for s in world.opened:
        assert (False, True) not in s.open_lines


@pytest.mark.parametrize(
    ("mode", "toggled", "untouched"),
    [("dtr", "dtr=True", "rts=True"), ("rts", "rts=True", "dtr=True"), ("none", None, "dtr=True")],
)
def test_reset_mode_picks_the_line_that_pulses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: ResetMode,
    toggled: str | None,
    untouched: str,
) -> None:
    world = FakeSerialWorld([])
    with make(tmp_path, monkeypatch, world, reset=mode):
        assert wait_until(world.exhausted.is_set)
    events = world.opened[0].events
    if mode == "dtr":  # DTR is that board's reset line: never raised just to open
        assert events[0] == "open dtr=False rts=False"
        after_open = events[1:]
    else:
        assert events[:2] == ["open dtr=True rts=False", "dtr=False"]
        after_open = events[2:]
    assert untouched not in after_open
    if toggled:
        assert after_open.count(toggled) == 1
    else:
        assert not any(e.startswith(("dtr=", "rts=")) for e in after_open)


def test_a_dtr_reset_board_gets_dtr_only_for_its_reset_pulse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # On an Arduino-style bridge, raising DTR is the reset: the open and a reopen after
    # re-enumeration must not raise it; only the startup pulse does.
    world = FakeSerialWorld([serial.SerialException("re-enumerated")], [])
    with make(tmp_path, monkeypatch, world, reset="dtr"):
        assert wait_until(world.exhausted.is_set)
    assert [s.dtr_raised_by_reader for s in world.opened[:2]] == [1, 0]


def test_none_sends_no_pulse_but_keeps_the_esp_safe_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A known limitation, pinned: "none" opens like an ESP, raising DTR once before the
    # open. That can reset a DTR auto-reset board, which belongs on reset = "dtr".
    world = FakeSerialWorld([serial.SerialException("re-enumerated")], [])
    with make(tmp_path, monkeypatch, world, reset="none"):
        assert wait_until(world.exhausted.is_set)
    for s in world.opened[:2]:
        assert s.dtr_raised_by_reader == 1  # the open's own, no pulse
        assert s.open_lines[1:] == [(True, True), (True, False)]
        assert "rts=True" not in s.events


# --- the startup reset's boot banner (bug 002) ---------------------------------------------

BANNER = "ESP-ROM:esp32c3-api1-20210207\nrst:0x1 (POWERON),boot:0x8 (SPI_FAST_FLASH_BOOT)\n"
SECOND_BOOT = "rst:0x3 (RTC_SW_SYS_RST),boot:0x8 (SPI_FAST_FLASH_BOOT)\n"
REBOOT = "rst:0x|ESP-ROM:"


def boot_timing(monkeypatch: pytest.MonkeyPatch, quiet: float = 0.3, settle: float = 2.0) -> None:
    # Small, but ten times the 30 ms the fake boot takes to print its banner, so a busy CI
    # runner does not end the quiet time before the banner arrives.
    monkeypatch.setattr(serial_lines, "BOOT_QUIET", quiet, raising=False)
    monkeypatch.setattr(serial_lines, "BOOT_SETTLE", settle, raising=False)


def after(seconds: float) -> ScriptItem:
    """A script item that takes `seconds` of real time (time.sleep is shrunk by make())."""

    def wait() -> None:
        threading.Event().wait(seconds)

    return wait


def watch(sl: SerialLines, reject: str | None = REBOOT, seconds: float = 0.2) -> StepResult:
    """The first step of a run: a watch-only window, as the runner starts it."""
    step = Step(say="watch", duration=seconds, reject=reject, arm=False)
    return run_step(step, sl, lambda question: True)


def test_a_first_window_ignores_the_banner_of_the_startup_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    boot_timing(monkeypatch)
    # The banner comes a moment after the pulse, as the chip needs to boot.
    world = FakeSerialWorld([after(0.03), BANNER.encode(), b"app ready\n"])
    with make(tmp_path, monkeypatch, world, reset="rts") as sl:
        result = watch(sl)
    assert result.ok, result.detail


def test_a_second_reboot_inside_the_first_window_still_fails_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    boot_timing(monkeypatch)
    gate = threading.Event()
    # The window's own reboot follows the startup banner, but only once the test lets it.

    def hold() -> None:
        gate.wait(2.0)

    world = FakeSerialWorld([after(0.03), BANNER.encode(), hold, SECOND_BOOT.encode()])
    with make(tmp_path, monkeypatch, world, reset="rts") as sl:
        timer = threading.Timer(0.05, gate.set)
        timer.start()
        result = watch(sl, seconds=0.5)
        timer.join()
    assert not result.ok
    assert "RTC_SW_SYS_RST" in result.detail  # the second boot, not the startup banner
    assert "POWERON" not in result.detail


def test_an_attended_watch_that_is_the_first_step_passes_on_a_reset_board(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    boot_timing(monkeypatch)
    board = Board("c3", "esp32c3", "C3", reset="rts")
    steps = (
        Step(say="boot", expect=("app ready",), arm=False),  # skipped by --attended
        Step(say="wave", duration=0.2, reject=REBOOT, attended=True),
    )
    scenario = Scenario("chk", board, ("ex",), steps, tmp_path / "chk.toml")
    cfg = BenchConfig(tmp_path / "bench", ("true",), ("true",), {"c3": board}, (scenario,))
    world = FakeSerialWorld([after(0.03), BANNER.encode(), b"app ready\n"])
    shrink_sleep(monkeypatch)
    world.install(monkeypatch)

    def real_lines(port: str, log: Path, **kw: object) -> SerialLines:
        # The real reader over the fake port; only the echo is switched off.
        return SerialLines(port, log, baud=board.baud, echo=False, reset=board.reset)

    monkeypatch.setattr(runner, "_run", lambda *a, **k: True)
    monkeypatch.setattr(runner, "SerialLines", real_lines)
    monkeypatch.setattr(
        runner.Session, "_device_for", lambda self, s: Device("/dev/x", "esp32c3", None)
    )
    opts = runner.Options(repo=tmp_path, assume_yes=True, mode="attended")

    result = runner.Session(cfg, opts).run_example(scenario, "ex")

    assert [s.say for s in result.steps] == ["wave"]
    assert result.steps[0].ok, result.steps[0].detail
    assert result.verdict == "pass"


def test_an_expect_step_that_is_first_still_sees_the_startup_banner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Guard: entering must not drain, or a boot-banner check would never match.
    boot_timing(monkeypatch)
    world = FakeSerialWorld([after(0.03), BANNER.encode(), b"app ready\n"])
    with make(tmp_path, monkeypatch, world, reset="rts") as sl:
        step = Step(say="boot", expect=("rst:0x1", "app ready"), timeout=1.0, arm=False)
        result = run_step(step, sl, lambda question: True)
    assert result.ok, result.detail


def test_a_board_without_reset_adds_no_wait_on_entering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Guard: with reset = "none" there is no boot to wait for, however long the quiet time.
    boot_timing(monkeypatch, quiet=5.0, settle=5.0)
    world = FakeSerialWorld([b"app ready\n"])
    t0 = time.monotonic()
    with make(tmp_path, monkeypatch, world, reset="none") as sl:
        assert time.monotonic() - t0 < 1.0
        assert sl.get(2.0) == "app ready"
    assert not any(e.startswith("rts=") for e in world.opened[0].events)


def test_entering_does_not_return_before_the_startup_pulse_has_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    boot_timing(monkeypatch)
    world = FakeSerialWorld([])
    sl = make(tmp_path, monkeypatch, world, reset="rts")
    # A pulse that takes 0.1 s of real time (make() shrank every sleep to a millisecond).
    monkeypatch.setattr(
        "rustyfarian_bench.serial_lines.time.sleep", lambda s: threading.Event().wait(0.05)
    )
    with sl:
        # The pulse ends by letting RTS go; nothing after it touches the lines.
        assert world.opened[0].events[-2:] == ["rts=True", "rts=False"]


def test_a_pulse_that_never_finishes_does_not_hang_entering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Guard: the wait for the pulse is bounded by PULSE_WAIT.
    boot_timing(monkeypatch)
    release = threading.Event()
    world = FakeSerialWorld([])
    sl = make(tmp_path, monkeypatch, world, reset="rts")
    monkeypatch.setattr(serial_lines, "PULSE_WAIT", 0.2)
    monkeypatch.setattr("rustyfarian_bench.serial_lines.time.sleep", lambda s: release.wait(5.0))
    t0 = time.monotonic()
    try:
        with sl:
            assert time.monotonic() - t0 < 1.5
            # Let the stuck reader finish its pulse so leaving does not wait out the join grace.
            release.set()
    finally:
        release.set()


def test_a_banner_after_the_port_re_enumerated_is_still_not_in_the_first_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Native USB: the port vanishes right after the pulse for longer than the quiet time,
    # then returns, and the banner is printed on the second open.
    boot_timing(monkeypatch)
    world = FakeSerialWorld(present=False)
    world.paths.add(PORT)
    world.scripts.append([unplug(world)])
    world.scripts.append([after(0.03), BANNER.encode(), b"app ready\n"])
    back = threading.Timer(0.15, world.paths.add, args=(PORT,))
    back.start()
    try:
        with make(tmp_path, monkeypatch, world, reset="rts") as sl:
            result = watch(sl)
    finally:
        back.join()
    assert len(world.opened) >= 2
    assert result.ok, result.detail


# -- hub steps: expected outages and following the port ------------------------------------------


def lost_world(gate: threading.Event, *then: list[ScriptItem]) -> FakeSerialWorld:
    """A world whose port vanishes once the test opens `gate`; `then` are the later opens."""
    world = FakeSerialWorld(present=False)
    world.paths.add(PORT)
    world.scripts.extend([gate_then(gate, unplug(world)), *then])
    return world


def link_is_down(sl: SerialLines) -> bool:
    return sl._outages[-1][1] is None


def test_an_expected_outage_is_not_a_lost_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = threading.Event()
    with make(tmp_path, monkeypatch, lost_world(gate)) as sl:
        t0 = time.monotonic()
        sl.set_expected_outage(True)
        gate.set()
        assert wait_until(lambda: link_is_down(sl))
        assert not sl.link_lost_since(t0)


def test_the_same_outage_unexpected_is_a_lost_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = threading.Event()
    with make(tmp_path, monkeypatch, lost_world(gate)) as sl:
        t0 = time.monotonic()
        gate.set()
        assert wait_until(lambda: sl.link_lost_since(t0))


def test_ending_the_expected_outage_starts_the_grace_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(serial_lines, "RESET_GRACE", 0.3)
    gate = threading.Event()
    with make(tmp_path, monkeypatch, lost_world(gate)) as sl:
        t0 = time.monotonic()
        sl.set_expected_outage(True)
        gate.set()
        assert wait_until(lambda: link_is_down(sl))
        sl.set_expected_outage(False)
        assert not sl.link_lost_since(t0)  # still booting: inside the grace
        assert wait_until(lambda: sl.link_lost_since(t0))  # the board never came back


def test_a_board_back_inside_the_grace_is_not_a_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(serial_lines, "RESET_GRACE", 5.0)
    gate = threading.Event()
    world = lost_world(gate, [b"boot\n"])
    with make(tmp_path, monkeypatch, world) as sl:
        t0 = time.monotonic()
        sl.set_expected_outage(True)
        gate.set()
        assert wait_until(lambda: link_is_down(sl))
        sl.set_expected_outage(False)
        world.paths.add(PORT)  # the board is powered again
        assert sl.get(2.0) == "boot"
        assert not sl.link_lost_since(t0)


def test_ending_the_expected_outage_drops_the_lines_queued_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = threading.Event()
    world = FakeSerialWorld(gate_then(gate, b"old\n"))
    with make(tmp_path, monkeypatch, world) as sl:
        gate.set()
        assert wait_until(lambda: not sl._queue.empty())
        sl.set_expected_outage(True)
        sl.set_expected_outage(False)
        assert sl.get(0.05) is None


def test_ending_the_expected_outage_without_drain_keeps_the_queued_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = threading.Event()
    world = FakeSerialWorld(gate_then(gate, b"banner\n"))
    with make(tmp_path, monkeypatch, world) as sl:
        gate.set()
        assert wait_until(lambda: not sl._queue.empty())
        sl.set_expected_outage(True)
        sl.set_expected_outage(False, drain=False)
        assert sl.get(2.0) == "banner"


def test_ending_the_expected_outage_without_drain_still_starts_the_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(serial_lines, "RESET_GRACE", 0.3)
    gate = threading.Event()
    with make(tmp_path, monkeypatch, lost_world(gate)) as sl:
        t0 = time.monotonic()
        sl.set_expected_outage(True)
        gate.set()
        assert wait_until(lambda: link_is_down(sl))
        sl.set_expected_outage(False, drain=False)
        assert not sl.link_lost_since(t0)  # inside the grace
        assert wait_until(lambda: sl.link_lost_since(t0))  # the board never came back


NEW_PORT = "/dev/fake-port-moved"
BOARD_LOCATION = "1-1.1"


class ScriptedIdentity(Resolver):
    """An identity that answers `follow()` from a function and trusts the names `trusted` allows."""

    def __init__(
        self,
        follow_to: Callable[[], str | None],
        trusted: Callable[[str], bool] = lambda tty: True,
    ) -> None:
        super().__init__(BoardIdentity("s3", "esp32s3", location=BOARD_LOCATION))
        self._follow_to = follow_to
        self._trusted = trusted

    def follow(self) -> str | None:
        return self._follow_to()

    def trust(self, tty: str) -> bool:
        return self._trusted(tty)


def following(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    world: FakeSerialWorld,
    resolver: Callable[[], str | None] | None,
    trusted: Callable[[str], bool] = lambda tty: True,
) -> SerialLines:
    """A reader whose port never exists; `PORT_FOLLOW_AFTER` is shortened for the test.

    `resolver` is what the board's identity answers to `follow()`; None gives no identity.
    """
    shrink_sleep(monkeypatch)
    world.install(monkeypatch)
    monkeypatch.setattr(serial_lines, "PORT_FOLLOW_AFTER", 0.3)
    monkeypatch.setattr(serial_lines, "FIRST_OPEN_WAIT", 0.05)
    identity = None if resolver is None else ScriptedIdentity(resolver, trusted)
    return SerialLines(PORT, tmp_path / "run.log", echo=False, reset="none", identity=identity)


def test_the_port_is_followed_after_a_short_while_not_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = FakeSerialWorld([b"moved\n"], present=False)
    world.paths.add(NEW_PORT)
    asked: list[float] = []
    infos: list[str] = []
    monkeypatch.setattr(ui, "info", infos.append)

    def resolver() -> str | None:
        asked.append(time.monotonic())
        return NEW_PORT

    t_start = time.monotonic()
    with following(tmp_path, monkeypatch, world, resolver) as sl:
        assert asked == []  # not asked while the port has only just gone
        assert sl.get(3.0) == "moved"
    assert min(asked) - t_start >= 0.3
    assert world.opened[0].port == NEW_PORT
    assert f"port moved: {PORT} → {NEW_PORT}" in infos


def test_a_resolver_answer_that_does_not_exist_is_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = FakeSerialWorld(present=False)
    asked: list[int] = []

    def resolver() -> str | None:
        asked.append(1)
        return "/dev/fake-ghost"

    with following(tmp_path, monkeypatch, world, resolver):
        assert wait_until(lambda: bool(asked))
    assert world.opened == []


def test_a_resolver_that_finds_nothing_leaves_the_reader_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = FakeSerialWorld(present=False)
    asked: list[int] = []

    def resolver() -> str | None:
        asked.append(1)
        return None

    with following(tmp_path, monkeypatch, world, resolver) as sl:
        assert wait_until(lambda: bool(asked))
        assert sl.port == PORT
    assert world.opened == []


def test_without_a_resolver_the_port_is_never_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = FakeSerialWorld([b"moved\n"], present=False)
    world.paths.add(NEW_PORT)
    with following(tmp_path, monkeypatch, world, None) as sl:
        threading.Event().wait(0.5)  # well past the follow time
        assert sl.port == PORT
    assert world.opened == []


def test_a_port_that_comes_back_under_its_own_name_stays_while_the_resolver_names_a_ghost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = FakeSerialWorld([b"home\n"], present=False)
    timer = threading.Timer(0.1, world.paths.add, args=(PORT,))
    sl = following(tmp_path, monkeypatch, world, lambda: NEW_PORT)  # NEW_PORT does not exist
    timer.start()
    try:
        with sl:
            assert sl.get(2.0) == "home"
    finally:
        timer.join()
    assert world.opened[0].port == PORT


def test_the_follow_time_is_three_seconds() -> None:
    assert serial_lines.PORT_FOLLOW_AFTER == 3.0


def test_the_port_is_followed_even_when_the_old_name_still_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a freed name may belong to another board by now: the resolver knows where this one is
    world = FakeSerialWorld([b"moved\n"], present=False)
    world.paths.update({PORT, NEW_PORT})
    infos: list[str] = []
    monkeypatch.setattr(ui, "info", infos.append)

    # the old name exists, but the identity says it is no longer the board's
    with following(tmp_path, monkeypatch, world, lambda: NEW_PORT, lambda tty: tty != PORT) as sl:
        assert sl.get(3.0) == "moved"
        assert sl.current_port == NEW_PORT
    assert world.opened[0].port == NEW_PORT
    assert f"port moved: {PORT} → {NEW_PORT}" in infos


def test_a_resolver_that_names_the_same_board_twin_does_not_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = FakeSerialWorld([b"here\n"], present=False)
    world.paths.add(PORT)

    with following(tmp_path, monkeypatch, world, lambda: PORT) as sl:
        assert sl.get(3.0) == "here"
        assert sl.current_port == PORT
    assert world.opened[0].port == PORT


def located(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    world: FakeSerialWorld,
    where: dict[str, str | None],
    lister_calls: list[int] | None = None,
    stat: Callable[[str], os.stat_result] | None = None,
) -> SerialLines:
    """A reader for PORT whose board sits at BOARD_LOCATION; `where` says what each tty is on now.

    The identity lists ports from `where` (a tty missing from it, or with no location, is not
    listed), counting each listing in `lister_calls`.
    """
    shrink_sleep(monkeypatch)
    world.install(monkeypatch)
    monkeypatch.setattr(serial_lines, "FIRST_OPEN_WAIT", 0.05)
    monkeypatch.setattr(serial_lines, "_FOLLOW_EVERY", 0.2)  # the real 1 s would slow the test

    def lister() -> list[ListedPort]:
        if lister_calls is not None:
            lister_calls.append(1)
        return [ListedPort(p, location=loc) for p, loc in where.items() if loc]

    ident = BoardIdentity("s3", "esp32s3", location=BOARD_LOCATION, tty=PORT, confirmed=True)
    resolver = Resolver(ident, lister=lister, sleep=lambda s: None)
    if stat is None:
        return SerialLines(PORT, tmp_path / "run.log", echo=False, reset="none", identity=resolver)
    return SerialLines(
        PORT, tmp_path / "run.log", echo=False, reset="none", identity=resolver, stat=stat
    )


def _node_stat(node: list[int]) -> Callable[[str], os.stat_result]:
    """A `stat` whose device node is `node[0]`; edit the list to swap the node under the name."""

    def stat(path: str) -> os.stat_result:
        return cast("os.stat_result", SimpleNamespace(st_dev=1, st_ino=node[0]))

    return stat


def test_a_port_that_keeps_failing_to_open_is_trusted_by_its_node_not_listed_every_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every open fails at once and sleeps are shrunk to ~1 ms: without reusing the answer for
    # the same device node the USB ports would be listed on every one of these attempts.
    world = FakeSerialWorld(*[serial.SerialException("busy")] * 2000, present=False)
    world.paths.add(PORT)
    listings: list[int] = []
    stat = _node_stat([42])

    with located(tmp_path, monkeypatch, world, {PORT: BOARD_LOCATION}, listings, stat):
        assert wait_until(lambda: len(world.opened) >= 30)  # it keeps retrying
    assert 1 <= len(listings) <= 3


def test_a_port_that_keeps_failing_to_open_without_a_readable_node_is_asked_every_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # no node to recognise the name by: a True answer is never reused
    world = FakeSerialWorld(*[serial.SerialException("busy")] * 2000, present=False)
    world.paths.add(PORT)
    listings: list[int] = []

    def no_stat(path: str) -> os.stat_result:
        raise FileNotFoundError(path)

    with located(tmp_path, monkeypatch, world, {PORT: BOARD_LOCATION}, listings, no_stat):
        assert wait_until(lambda: len(world.opened) >= 30)
        opened = len(world.opened)
    assert len(listings) >= opened


def test_a_node_replaced_under_the_same_name_is_trusted_afresh_and_not_opened_if_foreign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = FakeSerialWorld(*[serial.SerialException("busy")] * 5000, present=False)
    world.paths.add(PORT)
    where: dict[str, str | None] = {PORT: BOARD_LOCATION}
    listings: list[int] = []
    node = [42]

    with located(tmp_path, monkeypatch, world, where, listings, _node_stat(node)):
        assert wait_until(lambda: len(world.opened) >= 10)  # trusted, and failing to open
        before = len(listings)
        where[PORT] = "1-1.9"  # another board takes the name ...
        node[0] = 43  # ... as a new device node
        assert wait_until(lambda: len(listings) > before)  # the identity was asked again
        threading.Event().wait(0.1)  # let an attempt already under way finish
        opened = len(world.opened)
        threading.Event().wait(0.3)
        assert len(world.opened) == opened  # no further open of the other board's tty


def test_a_name_taken_by_another_board_is_not_opened_until_the_boards_own_tty_is_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = FakeSerialWorld([b"mine\n"], present=False)
    world.paths.update({PORT, NEW_PORT})
    where: dict[str, str | None] = {PORT: "1-1.9"}  # PORT is another board's; ours is not listed
    listings: list[int] = []
    infos: list[str] = []
    monkeypatch.setattr(ui, "info", infos.append)
    sl = located(tmp_path, monkeypatch, world, where, listings)
    with sl:
        assert wait_until(lambda: len(listings) >= 2)  # it keeps asking, and waiting
        assert world.opened == []  # it did not open the other board's port
        assert sl.current_port == PORT

        where[NEW_PORT] = BOARD_LOCATION  # the board shows up under its own tty
        assert sl.get(3.0) == "mine"
        assert sl.current_port == NEW_PORT
    assert [w.port for w in world.opened] == [NEW_PORT]
    assert f"port moved: {PORT} → {NEW_PORT}" in infos


# -- one identity per board: the reader never opens a tty that is not the board's ---------------


def test_a_name_that_returns_on_another_board_is_not_opened_in_its_first_moments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The board's tty goes and, within a second, its name is back: on another board. A trust
    # answer remembered from before the loss must not let the reader open (and reset) it.
    where: dict[str, str | None] = {PORT: BOARD_LOCATION}
    world = FakeSerialWorld(present=False)
    world.paths.add(PORT)

    def vanish() -> None:
        world.paths.discard(PORT)
        where[PORT] = "1-1.9"  # another board takes the name

    world.scripts.append([vanish])
    with located(tmp_path, monkeypatch, world, where) as sl:
        assert wait_until(lambda: link_is_down(sl))
        world.paths.add(PORT)  # the name is listed again, on the other board
        assert not wait_until(lambda: len(world.opened) >= 2, 0.3)
    assert [w.port for w in world.opened] == [PORT]  # only the first, genuine open


def test_wait_connected_is_false_for_a_board_that_never_returns_once_the_grace_is_over(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(serial_lines, "RESET_GRACE", 0.3)
    gate = threading.Event()
    with make(tmp_path, monkeypatch, lost_world(gate)) as sl:
        sl.set_expected_outage(True)
        gate.set()
        assert wait_until(lambda: link_is_down(sl))
        sl.set_expected_outage(False)
        started = time.monotonic()

        assert not sl.wait_connected()
        assert time.monotonic() - started <= 0.3 + 0.25  # the grace, not longer


def test_wait_connected_is_true_once_the_board_returns_inside_the_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(serial_lines, "RESET_GRACE", 5.0)
    gate = threading.Event()
    world = lost_world(gate, [b"boot\n"])
    with make(tmp_path, monkeypatch, world) as sl:
        sl.set_expected_outage(True)
        gate.set()
        assert wait_until(lambda: link_is_down(sl))
        sl.set_expected_outage(False)
        threading.Timer(0.1, world.paths.add, [PORT]).start()  # the board is powered again

        assert sl.wait_connected()


def test_wait_connected_is_true_at_once_while_an_outage_is_expected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(serial_lines, "RESET_GRACE", 5.0)
    gate = threading.Event()
    with make(tmp_path, monkeypatch, lost_world(gate)) as sl:
        sl.set_expected_outage(True)
        gate.set()
        assert wait_until(lambda: link_is_down(sl))
        started = time.monotonic()

        assert sl.wait_connected()
        assert time.monotonic() - started < 0.2
