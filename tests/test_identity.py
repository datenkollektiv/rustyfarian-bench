"""`identity.Resolver`: which tty is the board's, from MAC and USB-location evidence.

Pure units: a fake port list (the resolver's `lister`), fake detection and probe functions and a
fake sleep. No threads, no board, no clock.
"""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from serial.tools import list_ports

from rustyfarian_bench import device, runner, ui
from rustyfarian_bench.config import Board, Step
from rustyfarian_bench.device import Device, NoBoardInTime, PortRequired
from rustyfarian_bench.identity import BoardIdentity, Resolver
from rustyfarian_bench.runner import Options, Session

from .fakes import FakeLines, ListedPort
from .test_runner import _session

A_MAC = "aa:bb:cc:dd:ee:01"
B_MAC = "aa:bb:cc:dd:ee:02"
HERE = "1-1.1"
ELSEWHERE = "1-1.2"
OLD = "/dev/cu.old"
NEW = "/dev/cu.new"
OTHER = "/dev/cu.other"

DETECTED = Board("s3", "esp32s3", "S3")
UNDETECTED = replace(DETECTED, detect=False)
BY_USB_ID = replace(UNDETECTED, usb_id="303a:1001")


@dataclass
class World:
    """The ttys that exist, each with its USB location; counts what the resolver asks of it."""

    ttys: dict[str, str | None] = field(default_factory=dict)
    hub_ttys: set[str] = field(default_factory=set)  # listed as a SmartUSBHub control port
    serials: dict[str, str] = field(default_factory=dict)  # per tty; the default is "AA"
    lister_calls: int = 0
    sleeps: list[float] = field(default_factory=list)
    now: float = 0.0  # the fake clock; every sleep advances it
    on_sleep: Callable[[], None] | None = None

    def lister(self) -> list[ListedPort]:
        self.lister_calls += 1
        return [
            ListedPort(t, *self._usb_id(t), self.serials.get(t, "AA"), loc)
            for t, loc in self.ttys.items()
        ]

    def _usb_id(self, tty: str) -> tuple[int, int]:
        return (0x1A86, 0xFE0C) if tty in self.hub_ttys else (0x303A, 0x1001)

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        if self.on_sleep is not None:
            self.on_sleep()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()
    real_exists = os.path.exists
    monkeypatch.setattr(
        os.path,
        "exists",
        lambda p: str(p) in w.ttys if str(p).startswith("/dev/cu.") else real_exists(p),
    )
    return w


@pytest.fixture
def infos(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    monkeypatch.setattr(ui, "info", seen.append)
    return seen


def make(
    world: World,
    *,
    board: Board = DETECTED,
    mac: str | None = None,
    location: str | None = None,
    tty: str | None = None,
    confirmed: bool = False,
) -> tuple[BoardIdentity, Resolver]:
    ident = BoardIdentity(
        board.key, board.chip, mac=mac, location=location, tty=tty, confirmed=confirmed
    )
    return ident, Resolver(
        ident,
        lister=world.lister,
        sleep=world.sleep,
        clock=world.clock,
        poll=0.1,
        usb_id=board.usb_id,
        usb_serial=board.usb_serial,
    )


def opts(port: str | None = None, timeout: float | None = 7.0) -> Options:
    return Options(repo=Path("."), port=port, detect_timeout=timeout, unique_board=False)


@dataclass
class Detection:
    """The functions `confirm` is given; each call is recorded."""

    probe_answers: dict[str, tuple[Device | None, str]] = field(default_factory=dict)
    probed: list[str] = field(default_factory=list)
    detect_answer: Device | Exception | None = None
    detected: list[tuple[Board, str | None]] = field(default_factory=list)
    usb_detected: list[Board] = field(default_factory=list)
    usb_answer: Device | Exception | None = None

    def probe(self, port: str) -> tuple[Device | None, str]:
        self.probed.append(port)
        return self.probe_answers.get(port, (None, "Error: no device found"))

    def detect(self, board: Board, port: str | None = None, *a: object, **k: object) -> Device:
        self.detected.append((board, port))
        return _answer(self.detect_answer)

    def detect_usb(self, board: Board, *a: object, **k: object) -> Device:
        self.usb_detected.append(board)
        return _answer(self.usb_answer)

    def run(self, r: Resolver, board: Board, options: Options) -> Device:
        return r.confirm(
            board, options, detect=self.detect, detect_usb=self.detect_usb, probe=self.probe
        )

    @property
    def untouched(self) -> bool:
        return not (self.probed or self.detected or self.usb_detected)


def _answer(answer: Device | Exception | None) -> Device:
    if isinstance(answer, Exception):
        raise answer
    assert answer is not None, "the test did not expect a detection"
    return answer


def seen(port: str, mac: str | None = A_MAC, chip: str = "esp32s3") -> tuple[Device, str]:
    return Device(port, chip, mac), ""


# -- confirm: step 1, a confirmed tty is reused ----------------------------------------------------


def test_a_confirmed_tty_without_a_location_is_reused_without_any_look(world: World) -> None:
    world.ttys[OLD] = None
    _ident, r = make(world, mac=A_MAC, tty=OLD, confirmed=True)
    d = Detection()

    got = d.run(r, DETECTED, opts())

    assert got == Device(OLD, "esp32s3", A_MAC)
    assert d.untouched
    assert world.lister_calls == 0  # nothing to compare a location with
    assert world.sleeps == []


def test_a_confirmed_tty_that_is_gone_is_not_reused(world: World) -> None:
    _ident, r = make(world, mac=A_MAC, tty=OLD, confirmed=True)  # OLD is not listed
    d = Detection(detect_answer=Device(NEW, "esp32s3", A_MAC))

    got = d.run(r, DETECTED, opts())

    assert got.port == NEW
    assert len(d.detected) == 1


def test_a_confirmed_tty_still_at_the_boards_location_is_reused(world: World) -> None:
    world.ttys[OLD] = HERE
    _ident, r = make(world, mac=A_MAC, location=HERE, tty=OLD, confirmed=True)
    d = Detection()

    assert d.run(r, DETECTED, opts()).port == OLD
    assert d.untouched  # reused: no probe


def test_a_confirmed_tty_that_moved_to_another_location_is_not_reused(world: World) -> None:
    # the name now belongs to another board; the board itself is back at HERE under a new name
    world.ttys.update({OLD: ELSEWHERE, NEW: HERE})
    _ident, r = make(world, mac=A_MAC, location=HERE, tty=OLD, confirmed=True)
    d = Detection(probe_answers={NEW: seen(NEW)})

    got = d.run(r, DETECTED, opts())

    assert got.port == NEW
    assert d.probed == [NEW]  # never the other board's tty


def test_an_unconfirmed_tty_is_never_reused_even_if_it_still_exists(world: World) -> None:
    world.ttys[OLD] = HERE
    _ident, r = make(world, mac=A_MAC, location=HERE, tty=OLD, confirmed=True)
    r.unconfirm()  # a hub switch happened
    d = Detection(probe_answers={OLD: seen(OLD)})

    d.run(r, DETECTED, opts())

    assert d.probed == [OLD]  # looked at again, by MAC


# -- confirm: step 2, the location is known --------------------------------------------------------


def test_the_port_option_is_used_while_it_sits_at_the_boards_location(
    world: World, infos: list[str]
) -> None:
    world.ttys.update({OLD: HERE, NEW: None})
    _ident, r = make(world, mac=A_MAC, location=HERE)
    d = Detection(probe_answers={OLD: seen(OLD)})

    got = d.run(r, DETECTED, opts(port=OLD))

    assert got.port == OLD
    assert d.probed == [OLD]
    assert not any("port moved" in line for line in infos)


@pytest.mark.parametrize("listed", [HERE, f"{HERE}:1.0"], ids=["bare", "with-interface"])
def test_a_location_with_an_interface_suffix_is_the_same_port(world: World, listed: str) -> None:
    world.ttys[OLD] = listed
    _ident, r = make(world, mac=A_MAC, location=HERE)
    d = Detection(probe_answers={OLD: seen(OLD)})

    assert d.run(r, DETECTED, opts(port=OLD)).port == OLD


def test_the_port_option_elsewhere_is_replaced_by_the_tty_at_the_location(
    world: World, infos: list[str]
) -> None:
    world.ttys.update({OLD: ELSEWHERE, NEW: HERE})  # --port names another board now
    _ident, r = make(world, mac=A_MAC, location=HERE)
    d = Detection(probe_answers={NEW: seen(NEW)})

    got = d.run(r, DETECTED, opts(port=OLD))

    assert got.port == NEW
    assert d.probed == [NEW]
    assert f"port moved: {OLD} → {NEW}" in infos


def test_a_port_option_that_is_gone_is_replaced_too(world: World, infos: list[str]) -> None:
    world.ttys[NEW] = HERE
    _ident, r = make(world, mac=A_MAC, location=HERE)
    d = Detection(probe_answers={NEW: seen(NEW)})

    assert d.run(r, DETECTED, opts(port=OLD)).port == NEW
    assert f"port moved: {OLD} → {NEW}" in infos


def test_without_a_port_option_the_tty_at_the_location_is_taken(
    world: World, infos: list[str]
) -> None:
    world.ttys[NEW] = HERE
    _ident, r = make(world, mac=A_MAC, location=HERE)
    d = Detection(probe_answers={NEW: seen(NEW)})

    assert d.run(r, DETECTED, opts()).port == NEW
    assert not any("port moved" in line for line in infos)


@pytest.mark.parametrize("board", [UNDETECTED, BY_USB_ID], ids=["plain", "usb"])
def test_an_absent_undetected_board_is_an_error_naming_the_board_and_the_location(
    world: World, board: Board
) -> None:
    world.ttys[OTHER] = ELSEWHERE  # another board of the same kind sits on another port
    _ident, r = make(world, board=board, location=HERE)
    d = Detection()

    with pytest.raises(PortRequired) as e:
        d.run(r, board, opts())

    assert board.name in str(e.value)
    assert HERE in str(e.value)
    assert d.untouched  # nothing was detected or flashed on the other board


def test_an_absent_detected_board_of_unknown_mac_is_waited_for_then_an_error(
    world: World,
) -> None:
    world.ttys[OTHER] = ELSEWHERE
    _ident, r = make(world, mac=None, location=HERE)
    d = Detection()

    with pytest.raises(PortRequired, match=HERE) as e:
        d.run(r, DETECTED, opts(timeout=0.5))

    assert "absent or not yet back" in str(e.value)
    assert d.untouched
    assert world.sleeps and sum(world.sleeps) <= 0.5 + 0.1


def test_a_macless_board_that_appears_at_its_location_in_time_is_accepted(
    world: World,
) -> None:
    world.ttys[OTHER] = ELSEWHERE
    ident, r = make(world, mac=None, location=HERE)
    d = Detection(probe_answers={NEW: seen(NEW, B_MAC)})

    def arrive() -> None:
        if len(world.sleeps) == 3:
            world.ttys[NEW] = HERE

    world.on_sleep = arrive
    got = d.run(r, DETECTED, opts(timeout=5.0))

    assert got == Device(NEW, "esp32s3", B_MAC)
    assert (ident.tty, ident.mac, ident.confirmed) == (NEW, B_MAC, True)
    assert d.detected == []


def test_a_macless_board_never_falls_back_to_open_detection(world: World) -> None:
    # the tty at the location is silent; a same-chip board B exists elsewhere (the trap)
    world.ttys[NEW] = HERE
    ident, r = make(world, mac=None, location=HERE)
    d = Detection(detect_answer=Device(OTHER, "esp32s3", B_MAC))

    with pytest.raises(PortRequired, match="cannot be confirmed without a MAC"):
        d.run(r, DETECTED, opts(port=OTHER, timeout=0.5))

    assert d.detected == []
    assert ident.mac is None and not ident.confirmed
    assert sum(world.sleeps) <= 0.5 + 0.1


def test_a_macless_board_with_the_wrong_chip_at_its_location_is_refused(world: World) -> None:
    world.ttys[NEW] = HERE
    ident, r = make(world, mac=None, location=HERE)
    d = Detection(probe_answers={NEW: seen(NEW, B_MAC, "esp32c3")})

    with pytest.raises(PortRequired, match="cannot be confirmed without a MAC"):
        d.run(r, DETECTED, opts(timeout=0.3))

    assert d.detected == []
    assert ident.mac is None and not ident.confirmed


def test_a_macless_board_whose_tty_answers_after_a_few_sleeps_is_accepted(
    world: World,
) -> None:
    world.ttys[NEW] = HERE
    ident, r = make(world, mac=None, location=HERE)
    d = Detection(detect_answer=Device(OTHER, "esp32s3", B_MAC))

    def answer() -> None:
        if len(world.sleeps) == 2:
            d.probe_answers[NEW] = seen(NEW, A_MAC)

    world.on_sleep = answer
    got = d.run(r, DETECTED, opts(timeout=5.0))

    assert got == Device(NEW, "esp32s3", A_MAC)
    assert d.detected == []
    assert (ident.mac, ident.confirmed) == (A_MAC, True)


def test_a_macless_board_with_a_busy_tty_keeps_waiting_and_warns_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    warned: list[str] = []
    monkeypatch.setattr(ui, "warn", warned.append)
    world.ttys[NEW] = HERE
    _ident, r = make(world, mac=None, location=HERE)
    d = Detection(probe_answers={NEW: (None, device.BUSY)})

    with pytest.raises(PortRequired, match="cannot be confirmed without a MAC"):
        d.run(r, DETECTED, opts(timeout=0.5))

    assert len(warned) == 1


def test_a_slow_probe_at_the_location_leaves_the_fallback_only_the_time_that_is_left(
    world: World,
) -> None:
    # review round 9: one deadline for the probe at the location and the MAC fallback
    world.ttys[NEW] = HERE
    _ident, r = make(world, mac=A_MAC, location=HERE)
    timeouts: list[object] = []

    def slow_probe(port: str) -> tuple[Device | None, str]:
        world.now += 0.15  # the probe outlasts the whole 0.1 s budget
        return seen(port, B_MAC)  # and it is another board

    def detect(board: Board, port: str | None = None, *a: object, **k: object) -> Device:
        timeouts.append(k.get("timeout"))
        raise device.NoBoardInTime("out of time")

    with pytest.raises(device.NoBoardInTime):
        r.confirm(DETECTED, opts(timeout=0.1), detect=detect, probe=slow_probe)

    assert timeouts == [0.0]  # no fresh timeout: `wait_for` starts no probe with 0 left


def test_a_macless_board_is_not_probed_after_its_deadline_when_listing_is_slow(
    world: World,
) -> None:
    # review round 9: the deadline is checked right before each probe, after the listing
    world.ttys[NEW] = HERE
    _ident, r = make(world, mac=None, location=HERE)
    probed_at: list[float] = []

    def slow_lister() -> list[ListedPort]:
        world.now += 0.04  # a slow USB enumeration
        return world.lister()

    def probe(port: str) -> tuple[Device | None, str]:
        probed_at.append(world.now)
        return None, "Error: no device found"

    r.lister = slow_lister
    with pytest.raises(PortRequired, match="cannot be confirmed without a MAC"):
        r.confirm(DETECTED, opts(timeout=0.25), probe=probe)

    assert probed_at and all(at < 0.25 for at in probed_at[1:])


def test_a_macless_board_is_never_probed_after_its_deadline(world: World) -> None:
    # review round 8: the board would answer from 0.3 s on; the deadline is 0.25 s
    world.ttys[NEW] = HERE
    _ident, r = make(world, mac=None, location=HERE)
    d = Detection()
    probed_at: list[float] = []
    real_probe = d.probe

    def probe(port: str) -> tuple[Device | None, str]:
        probed_at.append(world.now)
        return real_probe(port)

    def answer_late() -> None:
        if world.now >= 0.3 - 1e-9:
            d.probe_answers[NEW] = seen(NEW, A_MAC)

    d.probe = probe  # type: ignore[method-assign]
    world.on_sleep = answer_late
    with pytest.raises(PortRequired, match="cannot be confirmed without a MAC"):
        d.run(r, DETECTED, opts(timeout=0.25))

    assert probed_at and all(at < 0.25 for at in probed_at)


def test_a_macless_board_does_not_probe_a_wrong_chip_again_while_it_stays(world: World) -> None:
    # review round 8: as `wait_for`, a wrong chip is skipped until it goes (a probe resets it)
    world.ttys[NEW] = HERE
    _ident, r = make(world, mac=None, location=HERE)
    d = Detection(probe_answers={NEW: seen(NEW, B_MAC, "esp32c3")})

    with pytest.raises(PortRequired, match="esp32c3"):
        d.run(r, DETECTED, opts(timeout=0.5))

    assert d.probed == [NEW]


def test_a_macless_board_probes_a_wrong_chip_tty_again_once_it_was_gone(world: World) -> None:
    world.ttys[NEW] = HERE
    _ident, r = make(world, mac=None, location=HERE)
    d = Detection(probe_answers={NEW: seen(NEW, B_MAC, "esp32c3")})

    def swap() -> None:
        if len(world.sleeps) == 1:
            del world.ttys[NEW]  # unplugged ...
        elif len(world.sleeps) == 2:
            world.ttys[NEW] = HERE  # ... and the right board plugged in
            d.probe_answers[NEW] = seen(NEW, A_MAC)

    world.on_sleep = swap
    assert d.run(r, DETECTED, opts(timeout=1.0)).mac == A_MAC
    assert d.probed == [NEW, NEW]


def test_a_zero_timeout_starts_no_probe_at_the_location(world: World) -> None:
    # as `wait_for`: no probe starts at or after the deadline, the first one included
    world.ttys[NEW] = HERE
    _ident, r = make(world, mac=None, location=HERE)
    d = Detection(probe_answers={NEW: seen(NEW, A_MAC)})

    with pytest.raises(PortRequired, match="cannot be confirmed without a MAC"):
        d.run(r, DETECTED, opts(timeout=0.0))

    assert d.probed == []
    assert world.sleeps == []


def test_a_first_lookup_slower_than_the_timeout_starts_no_probe(world: World) -> None:
    # review round 9 follow-up: the first probe is no exception to the deadline
    world.ttys[NEW] = HERE
    _ident, r = make(world, mac=None, location=HERE)
    d = Detection(probe_answers={NEW: seen(NEW, A_MAC)})

    def slow_lister() -> list[ListedPort]:
        world.now += 0.3  # one enumeration outlasts the 0.25 s budget
        return world.lister()

    r.lister = slow_lister
    with pytest.raises(PortRequired, match="cannot be confirmed without a MAC"):
        d.run(r, DETECTED, opts(timeout=0.25))

    assert d.probed == []


def test_a_known_mac_board_is_not_probed_at_its_location_once_the_lookup_used_up_the_time(
    world: World,
) -> None:
    world.ttys[NEW] = HERE
    _ident, r = make(world, mac=A_MAC, location=HERE)
    d = Detection(probe_answers={NEW: seen(NEW, A_MAC)})
    timeouts: list[object] = []

    def slow_lister() -> list[ListedPort]:
        world.now += 0.3
        return world.lister()

    def detect(board: Board, port: str | None = None, *a: object, **k: object) -> Device:
        timeouts.append(k.get("timeout"))
        raise device.NoBoardInTime("no S3 (esp32s3) found within 0 s")

    r.lister = slow_lister
    with pytest.raises(device.NoBoardInTime, match=r"0\.25 s in all"):
        r.confirm(DETECTED, opts(timeout=0.25), detect=detect, probe=d.probe)

    assert d.probed == []
    assert timeouts == [0.0]


# -- check_before_flash ----------------------------------------------------------------------------

WITH_USB = replace(UNDETECTED, usb_id="303a:1001", usb_serial="AA")
LOOSE = replace(UNDETECTED, usb_id=None, usb_serial=None)


def test_check_before_flash_refuses_another_usb_serial(world: World) -> None:
    world.ttys[NEW] = None
    world.serials[NEW] = "BB"
    _ident, r = make(world, board=WITH_USB)
    with pytest.raises(PortRequired, match="nothing was flashed"):
        r.check_before_flash(WITH_USB, NEW)


def test_check_before_flash_refuses_another_vid_pid(world: World) -> None:
    world.ttys[NEW] = None
    other = replace(WITH_USB, usb_id="10c4:ea60")
    _ident, r = make(world, board=other)
    with pytest.raises(PortRequired):
        r.check_before_flash(other, NEW)


def test_check_before_flash_refuses_an_unlisted_port_when_a_usb_id_is_set(world: World) -> None:
    _ident, r = make(world, board=WITH_USB)
    with pytest.raises(PortRequired, match="not listed"):
        r.check_before_flash(WITH_USB, NEW)


def test_check_before_flash_fails_closed_when_the_listing_raises(world: World) -> None:
    _ident, r = make(world, board=WITH_USB)

    def boom() -> list[ListedPort]:
        raise OSError("no udev")

    r.lister = boom
    with pytest.raises(PortRequired, match="cannot list USB ports"):
        r.check_before_flash(WITH_USB, NEW)


@pytest.mark.parametrize("board", [WITH_USB, LOOSE], ids=["usb-id", "no-usb-id"])
def test_check_before_flash_refuses_the_hub_port(world: World, board: Board) -> None:
    world.ttys[NEW] = None
    world.hub_ttys.add(NEW)
    _ident, r = make(world, board=board)
    with pytest.raises(PortRequired, match="SmartUSBHub"):
        r.check_before_flash(board, NEW)


def test_check_before_flash_lets_an_unlisted_port_pass_without_a_usb_id(world: World) -> None:
    _ident, r = make(world, board=LOOSE)
    r.check_before_flash(LOOSE, NEW)


def test_check_before_flash_accepts_the_matching_port(world: World) -> None:
    world.ttys[NEW] = None
    _ident, r = make(world, board=WITH_USB)
    r.check_before_flash(WITH_USB, NEW)


def test_check_before_flash_lists_once_for_a_detected_board_and_skips_its_usb_identity(
    world: World,
) -> None:
    # review round 8: one listing for the hub check; the MAC, not the USB identity, is the proof
    _ident, r = make(world)
    r.check_before_flash(replace(DETECTED, usb_id="303a:1001"), NEW)  # NEW is not even listed
    assert world.lister_calls == 1


def test_check_before_flash_refuses_the_hub_port_for_a_detected_board(world: World) -> None:
    # review round 8: a cached detected board's tty may have become the hub's control port
    world.ttys[NEW] = None
    world.hub_ttys.add(NEW)
    _ident, r = make(world)
    with pytest.raises(PortRequired, match="SmartUSBHub"):
        r.check_before_flash(DETECTED, NEW)


@pytest.mark.parametrize("port", [None, OLD], ids=["no-port", "port-elsewhere"])
def test_an_absent_detected_board_is_waited_for_by_its_mac_never_taken_by_location(
    world: World, port: str | None
) -> None:
    world.ttys[OLD] = ELSEWHERE  # --port, if given, names another board's tty
    ident, r = make(world, mac=A_MAC, location=HERE)
    d = Detection(detect_answer=Device(NEW, "esp32s3", A_MAC))

    got = d.run(r, DETECTED, opts(port=port))

    assert got.port == NEW
    ((board, asked_port),) = d.detected
    assert board.mac == A_MAC  # only this board will do
    assert asked_port is None  # and the port option is no evidence
    assert d.probed == []
    assert ident.tty == NEW


def test_a_probe_that_finds_the_boards_mac_confirms_the_tty(world: World) -> None:
    world.ttys[NEW] = HERE
    ident, r = make(world, mac=A_MAC, location=HERE)
    d = Detection(probe_answers={NEW: seen(NEW)})

    got = d.run(r, DETECTED, opts())

    assert got == Device(NEW, "esp32s3", A_MAC)
    assert d.detected == []  # no second look needed
    assert (ident.tty, ident.confirmed, ident.mac) == (NEW, True, A_MAC)


def test_a_probe_that_finds_another_mac_falls_back_to_detection_by_the_pinned_mac(
    world: World,
) -> None:
    # another same-chip board took the board's place on its location: never accept it
    world.ttys.update({NEW: HERE, OTHER: ELSEWHERE})
    ident, r = make(world, mac=A_MAC, location=HERE)
    d = Detection(
        probe_answers={NEW: seen(NEW, B_MAC)}, detect_answer=Device(OTHER, "esp32s3", A_MAC)
    )

    got = d.run(r, DETECTED, opts())

    assert got.mac == A_MAC
    ((board, port),) = d.detected
    assert board.mac == A_MAC  # asked for the board by its MAC
    assert port is None  # the port option is no evidence here
    assert ident.tty == got.port


@pytest.mark.parametrize(
    "answer",
    [(None, "espflash board-info timed out"), seen("/dev/cu.new", A_MAC, "esp32c3")],
    ids=["no-answer", "wrong-chip"],
)
def test_a_probe_that_does_not_confirm_the_board_falls_back_to_detection(
    world: World, answer: tuple[Device | None, str]
) -> None:
    world.ttys[NEW] = HERE
    _ident, r = make(world, mac=A_MAC, location=HERE)
    d = Detection(probe_answers={NEW: answer}, detect_answer=Device(OTHER, "esp32s3", A_MAC))

    got = d.run(r, DETECTED, opts())

    assert got.port == OTHER
    assert [b.mac for b, _ in d.detected] == [A_MAC]


def test_a_failing_fallback_detection_propagates_and_confirms_nothing(world: World) -> None:
    world.ttys[NEW] = HERE
    ident, r = make(world, mac=A_MAC, location=HERE)
    d = Detection(probe_answers={NEW: seen(NEW, B_MAC)}, detect_answer=NoBoardInTime("nothing"))

    with pytest.raises(NoBoardInTime):
        d.run(r, DETECTED, opts())
    assert not ident.confirmed
    assert ident.mac == A_MAC  # the pin survives a failed detection


def test_a_detected_board_without_a_known_mac_takes_the_probed_one(world: World) -> None:
    world.ttys[NEW] = HERE
    ident, r = make(world, mac=None, location=HERE)
    d = Detection(probe_answers={NEW: seen(NEW, B_MAC)})

    got = d.run(r, DETECTED, opts())

    assert got.mac == B_MAC
    assert ident.mac == B_MAC


def test_an_undetected_board_takes_the_tty_at_the_location_without_probe_or_usb_scan(
    world: World,
) -> None:
    world.ttys.update({NEW: HERE, OTHER: ELSEWHERE})
    ident, r = make(world, board=BY_USB_ID, location=HERE)
    d = Detection()

    got = d.run(r, BY_USB_ID, opts())

    assert got == Device(NEW, "esp32s3", None)
    assert d.untouched  # never `detect_usb` while a location is known
    assert (ident.tty, ident.confirmed) == (NEW, True)


# -- confirm: step 3, no location yet: today's path ------------------------------------------------


def test_a_detected_board_without_a_location_is_detected_as_before(world: World) -> None:
    ident, r = make(world)
    d = Detection(detect_answer=Device(NEW, "esp32s3", A_MAC))

    got = d.run(r, DETECTED, opts(port=OLD))

    assert got.port == NEW
    ((board, port),) = d.detected
    assert board == DETECTED
    assert port == OLD  # the port option is a hard pin until a location is known
    assert world.lister_calls == 0
    assert world.sleeps == []
    assert (ident.tty, ident.mac, ident.confirmed) == (NEW, A_MAC, True)


def test_a_learned_mac_is_lower_case(world: World) -> None:
    ident, r = make(world)
    d = Detection(detect_answer=Device(NEW, "esp32s3", A_MAC.upper()))

    d.run(r, DETECTED, opts())

    assert ident.mac == A_MAC


def test_a_pinned_mac_is_asked_for_when_the_board_has_none_of_its_own(world: World) -> None:
    _ident, r = make(world, mac=A_MAC, tty=OLD, confirmed=True)
    r.unconfirm()  # a hub switch cut the board; no location is known
    d = Detection(detect_answer=Device(NEW, "esp32s3", A_MAC))

    d.run(r, DETECTED, opts())

    assert d.detected[0][0].mac == A_MAC


def test_the_pin_is_dropped_by_the_detection_that_used_it(world: World) -> None:
    _ident, r = make(world, mac=A_MAC, tty=OLD, confirmed=True)
    r.unconfirm()
    d = Detection(detect_answer=Device(NEW, "esp32s3", A_MAC))
    d.run(r, DETECTED, opts())

    r.note_missing()  # unconfirmed again, but by no hub switch
    d.run(r, DETECTED, opts())

    assert [b.mac for b, _ in d.detected] == [A_MAC, None]


def test_the_pin_survives_a_detection_that_fails(world: World) -> None:
    _ident, r = make(world, mac=A_MAC, tty=OLD, confirmed=True)
    r.unconfirm()
    d = Detection(detect_answer=NoBoardInTime("nothing"))
    with pytest.raises(NoBoardInTime):
        d.run(r, DETECTED, opts())
    d.detect_answer = Device(NEW, "esp32s3", A_MAC)

    d.run(r, DETECTED, opts())

    assert [b.mac for b, _ in d.detected] == [A_MAC, A_MAC]


def test_a_board_with_its_own_mac_keeps_it(world: World) -> None:
    _ident, r = make(world, mac=A_MAC)
    own = replace(DETECTED, mac=B_MAC)
    d = Detection(detect_answer=Device(NEW, "esp32s3", B_MAC))

    d.run(r, own, opts())

    assert d.detected[0][0].mac == B_MAC


def test_a_board_that_was_never_seen_is_detected_with_no_mac(world: World) -> None:
    _ident, r = make(world)
    d = Detection(detect_answer=Device(NEW, "esp32s3", A_MAC))

    d.run(r, DETECTED, opts())

    assert d.detected[0][0].mac is None


def test_the_options_reach_the_detection(world: World) -> None:
    _ident, r = make(world)
    seen_kw: list[dict[str, Any]] = []

    def detect(board: Board, port: str | None = None, *a: object, **k: object) -> Device:
        seen_kw.append({"port": port, "args": a, **k})
        return Device(NEW, "esp32s3", A_MAC)

    r.confirm(DETECTED, replace(opts(), unique_board=True), detect=detect)

    assert 7.0 in seen_kw[0]["args"] or seen_kw[0].get("timeout") == 7.0
    assert True in seen_kw[0]["args"] or seen_kw[0].get("unique") is True


def test_an_undetected_board_with_a_usb_id_is_found_by_it(world: World) -> None:
    ident, r = make(world, board=BY_USB_ID)
    d = Detection(usb_answer=Device(NEW, "esp32s3", None))

    got = d.run(r, BY_USB_ID, opts())

    assert got.port == NEW
    assert d.usb_detected == [BY_USB_ID]
    assert d.probed == [] and d.detected == []
    assert world.lister_calls == 0
    assert (ident.tty, ident.confirmed) == (NEW, True)


def test_an_undetected_board_with_a_port_option_uses_it_without_any_probe(world: World) -> None:
    """Only the one listing that rules out the hub control port; no identity check, no probe."""
    _ident, r = make(world, board=UNDETECTED)
    d = Detection()

    got = d.run(r, UNDETECTED, opts(port="/dev/cu.not-listed"))

    assert got == Device("/dev/cu.not-listed", "esp32s3", None)
    assert d.untouched
    assert world.lister_calls == 1  # the hub check


def test_an_undetected_board_with_a_port_at_the_hub_is_refused(world: World) -> None:
    hub = "/dev/cu.hub"
    world.ttys[hub] = "1-1"
    world.hub_ttys.add(hub)
    _ident, r = make(world, board=UNDETECTED)
    d = Detection()

    with pytest.raises(PortRequired, match="SmartUSBHub"):
        d.run(r, UNDETECTED, opts(port=hub))

    assert d.untouched


def test_a_learned_location_refuses_a_port_option_that_is_the_hub(world: World) -> None:
    hub = "/dev/cu.hub"
    world.ttys[hub] = HERE
    world.hub_ttys.add(hub)
    _ident, r = make(world, board=UNDETECTED, location=HERE)

    with pytest.raises(PortRequired, match="SmartUSBHub"):
        Detection().run(r, UNDETECTED, opts(port=hub))


def test_an_undetected_board_without_port_or_usb_id_needs_the_port_option(world: World) -> None:
    _ident, r = make(world, board=UNDETECTED)

    with pytest.raises(PortRequired):
        Detection().run(r, UNDETECTED, opts())


def test_an_ambiguous_usb_id_still_raises_its_own_error(world: World) -> None:
    _ident, r = make(world, board=BY_USB_ID)
    d = Detection(usb_answer=PortRequired("2 ports match USB 303a:1001"))

    with pytest.raises(PortRequired, match="2 ports match"):
        d.run(r, BY_USB_ID, opts())


# -- current_tty: hooks, prompts, teardown -----------------------------------------------------


def test_current_tty_with_a_location_is_the_tty_there_and_confirms_it(world: World) -> None:
    world.ttys[NEW] = HERE
    ident, r = make(world, location=HERE, tty=OLD, confirmed=False)

    assert r.current_tty(wait=True) == NEW
    assert world.sleeps == []  # found at once
    assert (ident.tty, ident.confirmed) == (NEW, True)


def test_current_tty_without_waiting_makes_one_look_and_no_sleep(world: World) -> None:
    ident, r = make(world, location=HERE, tty=OLD, confirmed=True)  # OLD is not listed

    assert r.current_tty(wait=False) is None
    assert world.sleeps == []
    assert world.lister_calls == 1
    assert ident.confirmed is False  # an old confirmation does not outlive the tty


def test_current_tty_waits_the_reset_grace_for_a_board_that_stays_away(world: World) -> None:
    ident, r = make(world, location=HERE, tty=OLD, confirmed=False)

    assert r.current_tty(wait=True) is None

    assert set(world.sleeps) == {0.1}
    assert abs(sum(world.sleeps) - device.RESET_GRACE) <= 0.15
    assert world.lister_calls == len(world.sleeps)
    assert ident.confirmed is False


def test_current_tty_returns_as_soon_as_the_board_shows_up(world: World) -> None:
    ident, r = make(world, location=HERE, tty=OLD, confirmed=False)

    def appear() -> None:
        if len(world.sleeps) == 3:
            world.ttys[NEW] = HERE

    world.on_sleep = appear

    assert r.current_tty(wait=True) == NEW
    assert world.sleeps == [0.1, 0.1, 0.1]
    assert (ident.tty, ident.confirmed) == (NEW, True)


def test_current_tty_sees_only_the_tty_at_the_location_not_a_listed_twin_of_another_port(
    world: World,
) -> None:
    world.ttys.update({OLD: ELSEWHERE, NEW: HERE})
    _ident, r = make(world, location=HERE, tty=OLD, confirmed=True)

    assert r.current_tty(wait=False) == NEW


def test_a_ctrl_c_while_waiting_leaves_the_identity_unconfirmed(world: World) -> None:
    world.ttys[OLD] = HERE
    ident, r = make(world, location=HERE, tty=OLD, confirmed=True)
    r.unconfirm()
    world.ttys.clear()  # the board is cut

    def interrupt() -> None:
        raise KeyboardInterrupt

    world.on_sleep = interrupt
    with pytest.raises(KeyboardInterrupt):
        r.current_tty(wait=True)

    assert ident.confirmed is False
    world.on_sleep = None
    assert r.current_tty(wait=False) is None  # teardown gets no stale name


@pytest.mark.parametrize("wait", [False, True])
def test_current_tty_without_a_location_is_the_confirmed_tty_and_looks_at_nothing(
    world: World, wait: bool
) -> None:
    _ident, r = make(world, tty=OLD, confirmed=True)

    assert r.current_tty(wait=wait) == OLD
    assert (world.lister_calls, world.sleeps) == (0, [])


@pytest.mark.parametrize("wait", [False, True])
def test_current_tty_without_a_location_is_nothing_while_unconfirmed(
    world: World, wait: bool
) -> None:
    _ident, r = make(world, tty=OLD, confirmed=False)

    assert r.current_tty(wait=wait) is None
    assert (world.lister_calls, world.sleeps) == (0, [])


# -- trust / follow / note_missing: the serial reader ------------------------------------------


@pytest.mark.parametrize("confirmed", [True, False])
def test_without_a_location_only_the_boards_own_tty_is_trusted(
    world: World, confirmed: bool
) -> None:
    _ident, r = make(world, tty=OLD, confirmed=confirmed)

    assert r.trust(OLD)
    assert not r.trust(OTHER)
    assert world.lister_calls == 0


def test_with_a_location_a_tty_is_trusted_by_where_it_sits(world: World) -> None:
    world.ttys.update({OLD: ELSEWHERE, NEW: HERE, "/dev/cu.if": f"{HERE}:1.0"})
    _ident, r = make(world, location=HERE, tty=OLD, confirmed=True)

    assert not r.trust(OLD)  # the board's old name, now another board's
    assert r.trust(NEW)
    assert r.trust("/dev/cu.if")  # the interface suffix does not matter
    assert not r.trust("/dev/cu.unlisted")


def test_a_true_answer_is_not_kept_across_a_missing_port(world: World) -> None:
    world.ttys[OLD] = HERE
    _ident, r = make(world, location=HERE, tty=OLD, confirmed=True)
    assert r.trust(OLD)

    del world.ttys[OLD]  # the port goes ...
    r.note_missing()
    world.ttys[OLD] = ELSEWHERE  # ... and its name returns on another board

    assert not r.trust(OLD)  # at once, however little time has passed


def test_note_missing_unconfirms_so_the_next_confirm_looks_again(world: World) -> None:
    world.ttys[OLD] = HERE  # the name is back at the right location by the time it is asked
    _ident, r = make(world, mac=A_MAC, location=HERE, tty=OLD, confirmed=True)
    r.note_missing()
    d = Detection(probe_answers={OLD: seen(OLD)})

    d.run(r, DETECTED, opts())

    assert d.probed == [OLD]  # not reused blindly


def test_without_a_location_the_own_tty_stays_trusted_after_note_missing(world: World) -> None:
    _ident, r = make(world, tty=OLD, confirmed=True)

    r.note_missing()

    assert r.trust(OLD)  # the reader's own port before any hub action
    assert r.current_tty(wait=False) is None  # but no command or prompt may use it


def test_follow_names_the_tty_at_the_location(world: World) -> None:
    _ident, r = make(world, location=HERE, tty=OLD, confirmed=False)
    assert r.follow() is None  # absent

    world.ttys[NEW] = HERE

    assert r.follow() == NEW


def test_follow_without_a_location_names_nothing_and_looks_at_nothing(world: World) -> None:
    world.ttys[NEW] = HERE
    _ident, r = make(world, tty=OLD, confirmed=True)

    assert r.follow() is None
    assert world.lister_calls == 0


def test_follow_leaves_the_confirmation_to_the_one_who_opens_the_tty(world: World) -> None:
    # asking where the board is does not make an unconfirmed board confirmed
    world.ttys[NEW] = HERE
    ident, r = make(world, location=HERE, tty=OLD, confirmed=False)

    r.follow()

    assert ident.confirmed is False


# -- transitions -------------------------------------------------------------------------------


def test_learn_location_keeps_the_port_path_form(world: World) -> None:
    ident, r = make(world)

    r.learn_location(f"{HERE}:1.0")

    assert ident.location == HERE


def test_learned_records_the_device_and_confirms_it(world: World) -> None:
    ident, r = make(world)

    r.learned(Device(NEW, "esp32s3", B_MAC.upper()))

    assert (ident.tty, ident.mac, ident.confirmed) == (NEW, B_MAC, True)


def test_learned_without_a_mac_keeps_a_known_one(world: World) -> None:
    ident, r = make(world, mac=A_MAC)

    r.learned(Device(NEW, "esp32s3", None))

    assert (ident.tty, ident.mac, ident.confirmed) == (NEW, A_MAC, True)


def test_unconfirm_clears_only_the_confirmation(world: World) -> None:
    ident, r = make(world, mac=A_MAC, location=HERE, tty=OLD, confirmed=True)

    r.unconfirm()

    assert (ident.confirmed, ident.tty, ident.mac, ident.location) == (False, OLD, A_MAC, HERE)


def test_two_boards_of_one_chip_keep_separate_identities(world: World) -> None:
    world.ttys.update({NEW: HERE, OTHER: ELSEWHERE})
    a, ra = make(world, board=DETECTED, mac=A_MAC, location=HERE)
    b, rb = make(world, board=replace(DETECTED, key="b"), mac=B_MAC, location=ELSEWHERE)
    d = Detection(probe_answers={NEW: seen(NEW, A_MAC), OTHER: seen(OTHER, B_MAC)})

    assert d.run(rb, DETECTED, opts()).mac == B_MAC
    assert d.run(ra, DETECTED, opts()).mac == A_MAC
    assert (a.mac, b.mac) == (A_MAC, B_MAC)  # B's detection did not overwrite A's pin
    assert (a.tty, b.tty) == (NEW, OTHER)


# -- the non-hub guard: a run without hub modifiers looks exactly as it did before --------------

GUARD_PORT = "/dev/cu.guard"
GUARD_MAC = "aa:bb:cc:dd:ee:ff"


@dataclass
class Spy:
    """Every call a non-hub run may make into the device layer, in order."""

    calls: list[tuple[Any, ...]] = field(default_factory=list)
    comports_calls: int = 0
    sleeps: list[float] = field(default_factory=list)


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> Iterator[Spy]:
    s = Spy()
    real_exists = os.path.exists
    monkeypatch.setattr(
        os.path,
        "exists",
        lambda p: True if str(p).startswith("/dev/cu.guard") else real_exists(p),
    )

    def comports() -> list[ListedPort]:
        s.comports_calls += 1
        return [ListedPort(GUARD_PORT, 0x303A, 0x1001, "AA", "1-1.1")]

    monkeypatch.setattr(list_ports, "comports", comports)

    def record(name: str, answer: Any) -> Callable[..., Any]:
        def call(*a: Any, **k: Any) -> Any:
            board = a[0]
            s.calls.append((name, board.key, *a[1:], *sorted(k.items())))
            return answer

        return call

    answer = Device(GUARD_PORT, "esp32s3", GUARD_MAC)
    monkeypatch.setattr(device, "wait_for", record("wait_for", answer))
    monkeypatch.setattr(
        device, "wait_for_usb", record("wait_for_usb", Device(GUARD_PORT, "esp32s3", None))
    )
    monkeypatch.setattr(device, "port_at", lambda *a, **k: s.calls.append(("port_at", *a)))
    monkeypatch.setattr(device, "location_of", lambda *a, **k: s.calls.append(("location_of", *a)))
    monkeypatch.setattr(time, "sleep", s.sleeps.append)
    yield s


def _non_hub_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, board: Board, port: str | None
) -> tuple[Session, Any]:
    real = Session._device_for
    session, scenario = _session(tmp_path, monkeypatch, FakeLines())
    monkeypatch.setattr(Session, "_device_for", real)
    session.opts = replace(session.opts, port=port)
    scenario = replace(scenario, board=board, steps=(Step(say="quiet", duration=0.01, arm=False),))
    return session, scenario


def test_a_detected_non_hub_run_detects_once_and_looks_at_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spy: Spy
) -> None:
    session, scenario = _non_hub_session(tmp_path, monkeypatch, DETECTED, GUARD_PORT)

    first = session.run_example(scenario, "ex")
    second = session.run_example(scenario, "ex")

    assert (first.verdict, second.verdict) == ("pass", "pass")
    assert spy.calls == [("wait_for", "s3", GUARD_PORT, ("timeout", None), ("unique", False))]
    assert spy.comports_calls == 2  # the hub check before each flash, nothing else
    assert spy.sleeps == []


def test_an_undetected_non_hub_run_with_a_usb_id_scans_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spy: Spy
) -> None:
    usb_ports: list[tuple[str, str | None]] = []

    def scan(usb_id: str, usb_serial: str | None = None) -> list[str]:
        usb_ports.append((usb_id, usb_serial))
        return [GUARD_PORT]

    carried: list[tuple[str, str, str | None]] = []

    def carries(port: str, usb_id: str, usb_serial: str | None = None, *a: object) -> bool:
        carried.append((port, usb_id, usb_serial))  # the pre-flash identity check
        return True

    monkeypatch.setattr(device, "usb_ports", scan)
    monkeypatch.setattr(device, "port_matches_usb", carries)
    session, scenario = _non_hub_session(tmp_path, monkeypatch, BY_USB_ID, None)

    first = session.run_example(scenario, "ex")
    second = session.run_example(scenario, "ex")

    assert (first.verdict, second.verdict) == ("pass", "pass")
    assert spy.calls == [("wait_for_usb", "s3", ("timeout", None))]
    assert usb_ports == [("303a:1001", None)]  # the one `_still_fits` check of the second run
    assert carried == [(GUARD_PORT, "303a:1001", None)] * 2  # once before each flash
    assert spy.comports_calls == 2  # the hub check before each flash
    assert spy.sleeps == []


def test_an_undetected_non_hub_run_with_a_port_only_checks_it_is_not_the_hub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spy: Spy
) -> None:
    """One listing rules out the hub control port; no location or port lookup, no waiting."""
    session, scenario = _non_hub_session(tmp_path, monkeypatch, UNDETECTED, GUARD_PORT)

    first = session.run_example(scenario, "ex")
    second = session.run_example(scenario, "ex")

    assert (first.verdict, second.verdict) == ("pass", "pass")
    assert (first.port, second.port) == (GUARD_PORT, GUARD_PORT)
    assert spy.calls == []
    # the hub check when the port is taken, and again before each flash
    assert spy.comports_calls == 3
    assert spy.sleeps == []


def test_a_non_hub_run_probes_with_espflash_exactly_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the real `wait_for` and `probe`, with only the process layer faked
    argvs: list[list[str]] = []
    comports: list[int] = []
    real_exists = os.path.exists
    monkeypatch.setattr(
        os.path,
        "exists",
        lambda p: True if str(p).startswith("/dev/cu.guard") else real_exists(p),
    )

    def listing() -> list[ListedPort]:
        comports.append(1)
        return [ListedPort(GUARD_PORT, 0x10C4, 0xEA60, "AA", "1-1.1")]

    def espflash(argv: list[str], *a: Any, **k: Any) -> Any:
        argvs.append(argv)
        text = f"Chip type: esp32s3 (revision v0.1)\nMAC address: {GUARD_MAC}\n"
        return SimpleNamespace(stdout=text, stderr="")

    monkeypatch.setattr(list_ports, "comports", listing)
    monkeypatch.setattr(subprocess, "run", espflash)
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    session, scenario = _non_hub_session(tmp_path, monkeypatch, DETECTED, None)
    monkeypatch.setattr(runner, "_run", lambda *a, **k: True)

    first = session.run_example(scenario, "ex")
    second = session.run_example(scenario, "ex")  # the cached board answers: no second probe

    assert (first.verdict, second.verdict) == ("pass", "pass")
    assert argvs == [["espflash", "board-info", "--port", GUARD_PORT, "--non-interactive"]]
    assert sleeps == []
    # `candidate_ports` once, `probe`'s check that the port is no hub, and the hub check
    # before each flash: nothing else lists
    assert len(comports) == 4


SAME_CHIP = (DETECTED, replace(DETECTED, key="b", name="B"), DETECTED)
OTHER_CHIP = (DETECTED, replace(DETECTED, key="c", chip="esp32c3", name="C"), DETECTED)


@pytest.mark.parametrize(
    ("boards", "detections", "ports"),
    [
        (SAME_CHIP, ["s3"], ["guard-s3"] * 3),
        (OTHER_CHIP, ["s3", "c", "s3"], ["guard-s3", "guard-c", "guard-s3"]),
    ],
    ids=["same-chip", "other-chip"],
)
def test_non_hub_boards_share_the_sessions_one_device_slot_as_before(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    boards: tuple[Board, ...],
    detections: list[str],
    ports: list[str],
) -> None:
    # 18a8eda: `session.device` is the last device of any board and is reused whenever it
    # still fits the next one (same chip, a MAC, the port exists); else the board is detected.
    real_exists = os.path.exists
    monkeypatch.setattr(
        os.path,
        "exists",
        lambda p: True if str(p).startswith("/dev/cu.guard") else real_exists(p),
    )
    asked: list[str] = []

    def wait_for(board: Board, *a: object, **k: object) -> Device:
        asked.append(board.key)
        return Device(f"/dev/cu.guard-{board.key}", device.normalize_chip(board.chip), GUARD_MAC)

    session, scenario = _non_hub_session(tmp_path, monkeypatch, DETECTED, None)
    monkeypatch.setattr(device, "wait_for", wait_for)

    got = [session.run_example(replace(scenario, board=b), "ex").port for b in boards]

    assert asked == detections
    assert got == [f"/dev/cu.{p}" for p in ports]


def test_a_bridge_listing_with_an_interface_suffix_is_found_by_current_tty_and_follow(
    world: World,
) -> None:
    world.ttys[NEW] = f"{HERE}:1.0"
    ident, r = make(world, location=HERE, tty=OLD, confirmed=False)

    assert r.follow() == NEW
    assert r.current_tty(wait=False) == NEW
    assert (ident.tty, ident.confirmed) == (NEW, True)


def test_forget_location_returns_the_identity_to_the_no_location_rules(world: World) -> None:
    world.ttys[OTHER] = HERE  # another board now sits where the board used to
    ident, r = make(world, location=HERE, tty=OLD, confirmed=True)

    r.forget_location()

    assert ident.location is None
    assert r.follow() is None
    assert r.current_tty(wait=False) == OLD  # the confirmed name, never the tty at the old place


# -- identity consistency: learned evidence follows the confirmed device ------------------------


def _detect_moving_the_board(world: World, found: Device, new_location: str | None) -> Any:
    """A detection that finds the board at `new_location` while another board sits at HERE."""

    def detect(board: Board, port: str | None = None, *a: object, **k: object) -> Device:
        world.ttys[OLD] = HERE  # another board took the location the board left
        world.ttys[found.port] = new_location
        return found

    return detect


def test_a_board_found_by_its_mac_at_another_location_takes_that_location_along(
    world: World,
) -> None:
    ident, r = make(world, mac=A_MAC, location=HERE, tty=OLD)  # nothing at HERE yet
    detect = _detect_moving_the_board(world, Device(NEW, "esp32s3", A_MAC), ELSEWHERE)

    got = r.confirm(DETECTED, opts(), detect=detect)

    assert got.port == NEW
    assert ident.location == ELSEWHERE
    assert r.current_tty(wait=False) == NEW  # not OLD, the other board at the old location
    assert r.trust(NEW)
    assert not r.trust(OLD)


def test_a_board_found_where_no_location_can_be_read_forgets_its_location(world: World) -> None:
    ident, r = make(world, mac=A_MAC, location=HERE, tty=OLD)
    detect = _detect_moving_the_board(world, Device(NEW, "esp32s3", A_MAC), None)

    r.confirm(DETECTED, opts(), detect=detect)

    assert ident.location is None
    assert r.current_tty(wait=False) == NEW  # the no-location path: by name, never OLD
    assert r.trust(NEW)
    assert not r.trust(OLD)


def test_a_board_found_at_its_own_location_keeps_it(world: World) -> None:
    world.ttys[NEW] = HERE
    ident, r = make(world, mac=A_MAC, location=HERE)
    d = Detection(probe_answers={NEW: seen(NEW)})

    d.run(r, DETECTED, opts())

    assert ident.location == HERE


# -- identity consistency: the configured USB identity is checked on every acceptance ----------

SERIAL_A = replace(BY_USB_ID, usb_serial="A")


def _undetected_at_here(world: World, serial: str, **kw: Any) -> tuple[BoardIdentity, Resolver]:
    world.ttys[OLD] = HERE
    world.serials[OLD] = serial
    return make(world, board=SERIAL_A, location=HERE, **kw)


@pytest.mark.parametrize("port", [None, OLD], ids=["by-location", "by-port-option"])
def test_another_serial_at_the_location_is_never_flashed(world: World, port: str | None) -> None:
    ident, r = _undetected_at_here(world, "B")
    d = Detection()

    with pytest.raises(PortRequired) as e:
        d.run(r, SERIAL_A, opts(port=port))

    assert "A" in str(e.value) and "B" in str(e.value)
    assert ident.confirmed is False


def test_a_cached_tty_now_listing_another_serial_is_not_reused(world: World) -> None:
    _ident, r = _undetected_at_here(world, "B", tty=OLD, confirmed=True)

    assert r.cached(SERIAL_A, opts()) is None
    with pytest.raises(PortRequired):
        Detection().run(r, SERIAL_A, opts())


def test_another_serial_at_the_location_is_not_the_boards_tty(world: World) -> None:
    _ident, r = _undetected_at_here(world, "B", tty=OLD, confirmed=True)

    assert r.current_tty(wait=False) is None
    assert r.trust(OLD) is False


def test_the_right_serial_at_the_location_is_flashed_and_trusted(world: World) -> None:
    ident, r = _undetected_at_here(world, "A")

    got = Detection().run(r, SERIAL_A, opts())

    assert got.port == OLD
    assert r.cached(SERIAL_A, opts()) == got
    assert r.current_tty(wait=False) == OLD
    assert r.trust(OLD)
    assert ident.location == HERE


# -- identity consistency 2: follow and sibling ttys honour the USB identity -------------------

FIRST = "/dev/cu.aaa"  # sorts before SECOND
SECOND = "/dev/cu.bbb"


def test_follow_does_not_follow_a_tty_with_another_serial(world: World) -> None:
    _ident, r = _undetected_at_here(world, "B", tty=OLD, confirmed=True)

    assert r.follow() is None


def test_follow_returns_the_tty_with_the_right_serial(world: World) -> None:
    _ident, r = _undetected_at_here(world, "A", tty=OLD, confirmed=True)

    assert r.follow() == OLD


def _two_ttys_at_here(world: World) -> tuple[BoardIdentity, Resolver]:
    """FIRST (alphabetically) carries another serial, SECOND the board's."""
    world.ttys.update({FIRST: HERE, SECOND: HERE})
    world.serials.update({FIRST: "B", SECOND: "A"})
    return make(world, board=SERIAL_A, location=HERE, tty=FIRST, confirmed=True)


def test_follow_picks_the_sibling_tty_that_matches(world: World) -> None:
    _ident, r = _two_ttys_at_here(world)

    assert r.follow() == SECOND


def test_current_tty_picks_the_sibling_tty_that_matches(world: World) -> None:
    _ident, r = _two_ttys_at_here(world)

    assert r.current_tty(wait=False) == SECOND


def test_the_tty_at_the_location_is_the_matching_sibling(world: World) -> None:
    ident, r = _two_ttys_at_here(world)
    ident.tty, ident.confirmed = None, False

    got = Detection().run(r, SERIAL_A, opts())

    assert got.port == SECOND


def test_an_empty_location_says_no_port_is_there(world: World) -> None:
    _ident, r = make(world, board=SERIAL_A, location=HERE)

    with pytest.raises(PortRequired) as e:
        Detection().run(r, SERIAL_A, opts())

    assert "no port at its USB location" in str(e.value)
