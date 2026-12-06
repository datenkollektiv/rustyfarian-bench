"""`HubSteps`: one example's use of the SmartUSBHub, driven by a FakeHub and a map in `tmp_path`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from rustyfarian_bench import device, hub_map
from rustyfarian_bench.config import CurrentBounds, Step
from rustyfarian_bench.hub import HubError, SmartUSBHub
from rustyfarian_bench.hub_map import HubMap
from rustyfarian_bench.hubsteps import CurrentSampler, HubSteps

from .fakes import HUB_PORT, FakeHub, HubLines, ListedPort, forbid_real_serial, hub_frame

SERIAL = "2B98BDDFC1ECABCD"
MAPPED = {1: "1-1.1", 2: "1-1.2", 3: "1-1.3", 4: "1-1.4"}


@pytest.fixture(autouse=True)
def _no_real_serial(monkeypatch: pytest.MonkeyPatch) -> None:
    forbid_real_serial(monkeypatch)


@pytest.fixture
def fake() -> FakeHub:
    return FakeHub()


def port_of(fake: FakeHub, ch: int) -> str:
    return fake.devices[ch][0].device


def make(
    tmp_path: Path,
    fake: FakeHub,
    ch: int = 1,
    *,
    channels: dict[int, str | None] | None = None,
    hub_serial: str = SERIAL,
    with_map: bool = True,
    port: str | None = None,
    lister: Any = None,
    sampler: Any = None,
) -> HubSteps:
    path = tmp_path / "hub-map.toml"
    if with_map:
        hub_map.save(path, HubMap(hub_serial, channels if channels is not None else dict(MAPPED)))
    return HubSteps(
        port if port is not None else port_of(fake, ch),
        map_path=path,
        lister=lister or fake.lister,
        opener=lambda p: SmartUSBHub(p, opener=fake.opener, clock=fake.clock),
        sleep=fake.sleep,
        sampler=sampler,
    )


def lines_for(fake: FakeHub) -> HubLines:
    return HubLines(events=fake.events)


def power_on(ch: int) -> bytes:
    return hub_frame(0x01, 1 << (ch - 1), 1)


def data_on(ch: int) -> bytes:
    return hub_frame(0x05, 1 << (ch - 1), 1)


# -- device.location_of / port_at ---------------------------------------------------------------


def listed(device_name: str, location: str | None = "1-1.1") -> ListedPort:
    return ListedPort(device_name, 0x303A, 0x1001, "AA", location)


def test_location_of_a_listed_port() -> None:
    lister = lambda: [listed("/dev/cu.usbmodem1", "1-1.2"), listed("/dev/cu.usbmodem2", "1-1.3")]  # noqa: E731

    assert device.location_of("/dev/cu.usbmodem2", lister) == "1-1.3"


@pytest.mark.parametrize(
    ("asked", "listed_as"),
    [
        ("/dev/cu.usbmodem1", "/dev/tty.usbmodem1"),
        ("/dev/tty.usbmodem1", "/dev/cu.usbmodem1"),
    ],
)
def test_location_of_finds_the_tty_cu_twin(asked: str, listed_as: str) -> None:
    assert device.location_of(asked, lambda: [listed(listed_as, "1-1.4")]) == "1-1.4"


def test_location_of_an_unlisted_port_is_none() -> None:
    assert device.location_of("/dev/cu.nothing", lambda: [listed("/dev/cu.usbmodem1")]) is None


def test_location_of_a_port_without_a_location_is_none() -> None:
    assert device.location_of("/dev/cu.x", lambda: [listed("/dev/cu.x", None)]) is None


def test_port_at_prefers_cu_and_ignores_the_hub() -> None:
    ports = [
        listed("/dev/tty.usbmodem1", "1-1.1"),
        listed("/dev/cu.usbmodem1", "1-1.1"),
        ListedPort("/dev/cu.usbmodem-hub", 0x1A86, 0xFE0C, SERIAL, "1-1.1"),
        listed("/dev/cu.usbmodem9", "1-1.2"),
    ]

    assert device.port_at("1-1.1", lambda: ports) == "/dev/cu.usbmodem1"
    assert device.port_at("1-1.5", lambda: ports) is None


@pytest.mark.parametrize(
    ("asked", "listed_as"),
    [
        ("1-1.3", "1-1.3:1.0"),
        ("1-1.3:1.0", "1-1.3"),
        ("1-1.3:1.0", "1-1.3:1.0"),
        ("1-1.3", "1-1.3"),
    ],
    ids=["bare-for-bridge", "bridge-for-bare", "both-bridge", "both-bare"],
)
def test_port_at_matches_a_location_with_or_without_the_interface_suffix(
    asked: str, listed_as: str
) -> None:
    ports = [listed("/dev/ttyUSB0", listed_as), listed("/dev/ttyUSB1", "1-1.4:1.0")]

    assert device.port_at(asked, lambda: ports) == "/dev/ttyUSB0"


def test_port_at_does_not_confuse_one_port_with_a_longer_one() -> None:
    assert device.port_at("1-1.3", lambda: [listed("/dev/ttyUSB0", "1-1.30:1.0")]) is None


# -- apply --------------------------------------------------------------------------------------


def test_nothing_is_opened_until_the_first_hub_step(tmp_path: Path, fake: FakeHub) -> None:
    steps = make(tmp_path, fake)

    assert steps.location == "1-1.1"
    assert steps.touched == set()
    assert fake.opened == []
    assert fake.requests == []


def test_a_power_cycle_cuts_waits_restores_and_marks_the_outage(
    tmp_path: Path, fake: FakeHub
) -> None:
    steps, lines = make(tmp_path, fake), lines_for(fake)

    record = steps.apply(Step(say="c", power="cycle", expect=("x",)), lines)

    assert record == {"channel": 1, "power": "cycle", "data": None}
    assert steps.last_record == record
    assert steps.touched == {1}
    assert fake.events == [
        "outage on",
        "power 1 off",
        "sleep 2",
        "drain",  # before the power-on, never after it
        "power 1 on",
        "outage off",
    ]
    assert fake.sleeps == [2.0]
    assert fake.opened[0][0] == HUB_PORT.device


def test_a_cycle_waits_for_its_own_off_time(tmp_path: Path, fake: FakeHub) -> None:
    make(tmp_path, fake).apply(
        Step(say="c", power="cycle", power_off_s=0.5, expect=("x",)), lines_for(fake)
    )

    assert fake.sleeps == [0.5]


def test_power_off_then_on(tmp_path: Path, fake: FakeHub) -> None:
    steps, lines = make(tmp_path, fake), lines_for(fake)

    off = steps.apply(Step(say="o", power="off", duration=1), lines)
    assert fake.power[1] is False
    assert lines.outage_calls == [True]
    assert off == {"channel": 1, "power": "off", "data": None}

    on = steps.apply(Step(say="o", power="on", expect=("x",)), lines)
    assert fake.power[1] is True
    assert lines.outage_calls == [True, False]
    assert on == {"channel": 1, "power": "on", "data": None}
    assert fake.events == ["outage on", "power 1 off", "drain", "power 1 on", "outage off"]


def test_data_off_then_on(tmp_path: Path, fake: FakeHub) -> None:
    steps, lines = make(tmp_path, fake), lines_for(fake)

    off = steps.apply(Step(say="o", data="off", duration=1), lines)
    assert fake.data[1] is False
    assert fake.power[1] is True  # only the data lines were cut
    assert lines.outage_calls == [True]
    assert off == {"channel": 1, "power": None, "data": "off"}

    steps.apply(Step(say="o", data="on", expect=("x",)), lines)
    assert fake.data[1] is True
    assert lines.outage_calls == [True, False]


@pytest.mark.parametrize("ch", [1, 2, 3, 4])
def test_the_channel_follows_the_boards_usb_location(
    tmp_path: Path, fake: FakeHub, ch: int
) -> None:
    steps = make(tmp_path, fake, ch)

    record = steps.apply(Step(say="o", power="off", duration=1), lines_for(fake))

    assert record["channel"] == ch
    assert [c for c, on in fake.power.items() if not on] == [ch]


def test_the_hub_is_opened_once_for_several_steps(tmp_path: Path, fake: FakeHub) -> None:
    steps, lines = make(tmp_path, fake), lines_for(fake)

    steps.apply(Step(say="a", power="off", duration=1), lines)
    steps.apply(Step(say="b", power="on", expect=("x",)), lines)

    assert len(fake.opened) == 1


# -- apply: failures ----------------------------------------------------------------------------


def test_no_hub_attached(tmp_path: Path, fake: FakeHub) -> None:
    others = lambda: [p for p in fake.lister() if p is not HUB_PORT]  # noqa: E731
    steps = make(tmp_path, fake, lister=others)

    with pytest.raises(HubError, match="no SmartUSBHub attached"):
        steps.apply(Step(say="c", power="cycle", expect=("x",)), lines_for(fake))

    assert steps.last_record == {"channel": None, "power": "cycle", "data": None}
    assert fake.requests == []


def test_no_hub_map(tmp_path: Path, fake: FakeHub) -> None:
    steps = make(tmp_path, fake, with_map=False)

    with pytest.raises(HubError, match="no hub map at") as exc:
        steps.apply(Step(say="c", power="cycle", expect=("x",)), lines_for(fake))

    assert str(tmp_path / "hub-map.toml") in str(exc.value)
    assert steps.last_record == {"channel": None, "power": "cycle", "data": None}
    assert fake.requests == []


def test_a_map_of_another_hub(tmp_path: Path, fake: FakeHub) -> None:
    steps = make(tmp_path, fake, hub_serial="OTHERHUB")

    with pytest.raises(HubError, match="hub map is for hub"):
        steps.apply(Step(say="c", power="cycle", expect=("x",)), lines_for(fake))

    assert fake.requests == []


def test_a_board_on_an_unmapped_channel(tmp_path: Path, fake: FakeHub) -> None:
    steps = make(tmp_path, fake, 2, channels={1: "1-1.1", 2: None, 3: None, 4: None})

    with pytest.raises(HubError, match="is on no hub channel") as exc:
        steps.apply(Step(say="c", power="cycle", expect=("x",)), lines_for(fake))

    assert port_of(fake, 2) in str(exc.value)
    assert "1-1.2" in str(exc.value)
    assert fake.requests == []


def test_a_port_that_is_not_listed(tmp_path: Path, fake: FakeHub) -> None:
    steps = make(tmp_path, fake, port="/dev/cu.nothing")

    with pytest.raises(HubError, match="is on no hub channel") as exc:
        steps.apply(Step(say="c", power="cycle", expect=("x",)), lines_for(fake))

    assert "/dev/cu.nothing" in str(exc.value)
    assert steps.location is None


def test_a_hub_held_by_another_process(tmp_path: Path, fake: FakeHub) -> None:
    fake.busy = True
    steps = make(tmp_path, fake)

    with pytest.raises(HubError, match="another process"):
        steps.apply(Step(say="c", power="cycle", expect=("x",)), lines_for(fake))

    assert fake.power[1] is True


def test_a_silent_hub(tmp_path: Path, fake: FakeHub) -> None:
    fake.silent = True
    steps = make(tmp_path, fake)

    with pytest.raises(HubError, match="did not answer"):
        steps.apply(Step(say="c", data="off", duration=1), lines_for(fake))

    assert steps.last_record == {"channel": 1, "power": None, "data": "off"}


# -- restore ------------------------------------------------------------------------------------


def test_restore_without_a_hub_step_touches_nothing(tmp_path: Path, fake: FakeHub) -> None:
    steps = make(tmp_path, fake)

    assert steps.restore() == []
    assert fake.opened == []
    assert fake.requests == []


def test_restore_puts_power_and_data_back_and_closes_the_hub(tmp_path: Path, fake: FakeHub) -> None:
    steps, lines = make(tmp_path, fake, 2), lines_for(fake)
    steps.apply(Step(say="a", power="off", duration=1), lines)
    assert fake.power[2] is False

    assert steps.restore() == []

    assert fake.power == dict.fromkeys((1, 2, 3, 4), True)
    assert fake.data == dict.fromkeys((1, 2, 3, 4), True)
    assert fake.closed == 1
    assert fake.requests.index(power_on(2)) < fake.requests.index(data_on(2))


def test_restore_switches_a_touched_channel_once_however_often_it_was_cut(
    tmp_path: Path, fake: FakeHub
) -> None:
    steps, lines = make(tmp_path, fake), lines_for(fake)
    steps.apply(Step(say="a", power="off", duration=1), lines)
    steps.apply(Step(say="b", power="off", duration=1), lines)

    steps.restore()

    assert fake.requests.count(power_on(1)) == 1
    assert fake.requests.count(data_on(1)) == 1


def test_restore_after_a_failed_action_still_restores_the_channel(
    tmp_path: Path, fake: FakeHub
) -> None:
    steps = make(tmp_path, fake)
    fake.silent_requests = 2  # the data-off request gets no answer on either attempt
    with pytest.raises(HubError):
        steps.apply(Step(say="a", data="off", duration=1), lines_for(fake))
    assert steps.touched == {1}

    assert steps.restore() == []

    assert data_on(1) in fake.requests
    assert power_on(1) in fake.requests


def test_a_restore_the_hub_cannot_answer_warns_and_does_not_raise(
    tmp_path: Path, fake: FakeHub
) -> None:
    steps = make(tmp_path, fake)
    steps.apply(Step(say="a", power="off", duration=1), lines_for(fake))
    fake.silent = True

    warnings = steps.restore()

    assert warnings
    assert all(isinstance(w, str) and "1" in w for w in warnings)
    assert fake.closed == 1
    assert fake.power[1] is False  # the bench says so instead of pretending


def test_close_is_idempotent(tmp_path: Path, fake: FakeHub) -> None:
    steps = make(tmp_path, fake)
    steps.close()  # never opened

    steps.apply(Step(say="a", data="off", duration=1), lines_for(fake))
    steps.close()
    steps.close()

    assert fake.closed == 1


class FlakyHub(SmartUSBHub):
    """A hub whose `set_power` fails for some channels (a HubError, or a Ctrl-C)."""

    broken: dict[int, BaseException] = {}  # noqa: RUF012

    def set_power(self, ch: int, on: bool) -> None:
        if ch in self.broken:
            raise self.broken[ch]
        super().set_power(ch, on)


def flaky(
    tmp_path: Path, fake: FakeHub, broken: dict[int, BaseException]
) -> tuple[HubSteps, list[FlakyHub]]:
    made: list[FlakyHub] = []

    def opener(p: str) -> SmartUSBHub:
        hub = FlakyHub(p, opener=fake.opener, clock=fake.clock)
        hub.broken = broken
        made.append(hub)
        return hub

    steps = make(tmp_path, fake)
    steps.opener = opener
    steps.apply(Step(say="a", data="off", duration=1), lines_for(fake))
    steps.touched.update({2, 3})  # as if steps on other channels had run
    return steps, made


def test_restore_goes_on_with_the_other_channels_after_one_fails(
    tmp_path: Path, fake: FakeHub
) -> None:
    steps, _ = flaky(tmp_path, fake, {2: HubError("channel 2 is stuck")})

    warnings = steps.restore()

    assert len(warnings) == 1
    assert "channel 2" in warnings[0]
    assert power_on(1) in fake.requests
    assert power_on(3) in fake.requests
    assert data_on(2) in fake.requests  # only its power failed
    assert data_on(3) in fake.requests
    assert fake.closed == 1


def test_a_ctrl_c_during_restore_still_closes_the_hub(tmp_path: Path, fake: FakeHub) -> None:
    steps, _ = flaky(tmp_path, fake, {1: KeyboardInterrupt()})

    with pytest.raises(KeyboardInterrupt):
        steps.restore()

    assert fake.closed == 1
    steps.close()  # and closing again is harmless
    assert fake.closed == 1


@pytest.mark.parametrize(
    "module", ["hub_map", "hubsteps", "runner", "remote", "status", "cli", "serial_lines"]
)
def test_every_module_imports_first_in_a_fresh_interpreter(module: str, tmp_path: Path) -> None:
    # An import cycle only shows when its first member is imported first.
    import subprocess
    import sys

    done = subprocess.run(
        [sys.executable, "-I", "-c", f"import rustyfarian_bench.{module}"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert done.returncode == 0, done.stderr


# -- open_channel and the `hub` property ---------------------------------------------------------

SAMPLED = Step(say="draw", duration=1.0, current=CurrentBounds(min_ma=60))


def test_open_channel_resolves_opens_and_switches_nothing(tmp_path: Path, fake: FakeHub) -> None:
    steps = make(tmp_path, fake, ch=3)

    record = steps.open_channel(SAMPLED)

    assert record == {"channel": 3, "power": None, "data": None}
    assert steps.last_record == record
    assert steps.touched == set()  # nothing to put back
    assert len(fake.opened) == 1
    assert fake.requests == []  # opening the hub writes nothing
    assert isinstance(steps.hub, SmartUSBHub)


def test_open_channel_then_restore_only_closes(tmp_path: Path, fake: FakeHub) -> None:
    steps = make(tmp_path, fake)
    steps.open_channel(SAMPLED)

    assert steps.restore() == []

    assert fake.requests == []
    assert fake.closed == 1


def test_open_channel_after_apply_keeps_the_touched_set(tmp_path: Path, fake: FakeHub) -> None:
    steps, lines = make(tmp_path, fake), lines_for(fake)
    steps.apply(Step(say="cut", data="off", duration=0.1), lines)

    steps.open_channel(SAMPLED)

    assert steps.touched == {1}
    assert len(fake.opened) == 1  # the same hub


def test_hub_is_the_open_hub_after_apply(tmp_path: Path, fake: FakeHub) -> None:
    steps, lines = make(tmp_path, fake), lines_for(fake)
    steps.apply(Step(say="p", power="on", expect=("x",)), lines)

    assert isinstance(steps.hub, SmartUSBHub)


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({"with_map": False}, "no hub map at"),
        ({"channels": {1: None, 2: "1-1.2", 3: "1-1.3", 4: "1-1.4"}}, "is on no hub channel"),
    ],
    ids=["no-map", "unmapped"],
)
def test_open_channel_fails_like_apply_and_records_first(
    tmp_path: Path, fake: FakeHub, kw: dict[str, Any], reason: str
) -> None:
    steps = make(tmp_path, fake, **kw)

    with pytest.raises(HubError, match=reason):
        steps.open_channel(SAMPLED)

    assert steps.last_record is not None
    assert steps.last_record["power"] is None
    assert steps.touched == set()


def test_open_channel_without_a_hub_attached_is_a_hub_error(tmp_path: Path, fake: FakeHub) -> None:
    steps = make(tmp_path, fake, lister=lambda: [p for p in fake.lister() if p is not HUB_PORT])

    with pytest.raises(HubError, match="no SmartUSBHub"):
        steps.open_channel(SAMPLED)


def test_open_channel_with_a_busy_hub_is_a_hub_error(tmp_path: Path, fake: FakeHub) -> None:
    fake.busy = True
    steps = make(tmp_path, fake)

    with pytest.raises(HubError, match="another process"):
        steps.open_channel(SAMPLED)

    assert steps.last_record == {"channel": 1, "power": None, "data": None}


def test_new_sampler_uses_the_injected_factory_with_the_hub_and_channel(
    tmp_path: Path, fake: FakeHub
) -> None:
    made: list[tuple[SmartUSBHub, int]] = []

    def factory(hub: SmartUSBHub, ch: int) -> CurrentSampler:
        made.append((hub, ch))
        return CurrentSampler(hub, ch)

    steps = make(tmp_path, fake, ch=3, sampler=factory)
    steps.open_channel(SAMPLED)

    sampler = steps.new_sampler()

    assert made == [(steps.hub, 3)]
    assert (sampler.hub, sampler.ch) == (steps.hub, 3)


# -- review fixes: drain before the power-on, independent power and data cuts ---------------------


class Boots(FakeHub):
    """A hub whose switching a channel on makes the board print `line` at once."""

    def __init__(self, lines: HubLines, line: str = "post-on") -> None:
        super().__init__()
        self.lines = lines
        self.line = line

    def react(self, request: bytes) -> bytes:
        if request[2] in (0x01, 0x05) and request[4] == 1:
            self.lines.queue.append(self.line)
        return super().react(request)


def boots(tmp_path: Path) -> tuple[HubSteps, HubLines, Boots]:
    lines = HubLines()
    fake = Boots(lines)
    lines.events = fake.events
    return make(tmp_path, fake), lines, fake


@pytest.mark.parametrize(
    "step",
    [
        Step(say="c", power="cycle", expect=("x",)),
        Step(say="on", power="on", expect=("x",)),
        Step(say="on", data="on", expect=("x",)),
    ],
    ids=["cycle", "power-on", "data-on"],
)
def test_a_line_after_the_switch_on_survives_and_one_before_is_dropped(
    tmp_path: Path, step: Step
) -> None:
    steps, lines, _ = boots(tmp_path)
    lines.queue.append("pre-on")

    steps.apply(step, lines)

    assert list(lines.queue) == ["post-on"]


def test_power_on_drains_before_the_switch_and_ends_the_outage_without_drain(
    tmp_path: Path, fake: FakeHub
) -> None:
    steps, lines = make(tmp_path, fake), lines_for(fake)
    steps.apply(Step(say="o", power="off", duration=1), lines)
    lines.queue.append("old")
    lines.drained = 0

    steps.apply(Step(say="o", power="on", expect=("x",)), lines)

    assert lines.drained == 1  # only the drain before the power-on; the outage end adds none
    assert fake.events[-3:] == ["drain", "power 1 on", "outage off"]


def test_data_off_then_power_cycle_leaves_the_outage_on_until_data_is_back(
    tmp_path: Path, fake: FakeHub
) -> None:
    steps, lines = make(tmp_path, fake), lines_for(fake)
    steps.apply(Step(say="d", data="off", duration=1), lines)

    steps.apply(Step(say="c", power="cycle", duration=1), lines)

    assert lines.outage is True  # the data lines are still cut
    assert lines.outage_calls[-1] is True
    assert steps.cuts == {"data"}

    steps.apply(Step(say="d", data="on", expect=("x",)), lines)

    assert lines.outage is False
    assert steps.cuts == set()


def test_power_off_data_off_power_on_keeps_the_outage_until_data_on(
    tmp_path: Path, fake: FakeHub
) -> None:
    steps, lines = make(tmp_path, fake), lines_for(fake)
    steps.apply(Step(say="p", power="off", duration=1), lines)
    steps.apply(Step(say="d", data="off", duration=1), lines)

    steps.apply(Step(say="p", power="on", expect=("x",)), lines)
    assert lines.outage is True
    assert steps.cuts == {"data"}

    steps.apply(Step(say="d", data="on", expect=("x",)), lines)
    assert lines.outage is False


def test_a_hub_error_leaves_the_outage_as_it_was_before_the_failed_action(
    tmp_path: Path, fake: FakeHub
) -> None:
    steps, lines = make(tmp_path, fake), lines_for(fake)
    steps.apply(Step(say="d", data="off", duration=1), lines)
    fake.silent = True  # the power-off request gets no answer

    with pytest.raises(HubError):
        steps.apply(Step(say="p", power="off", duration=1), lines)

    assert lines.outage is True  # the data cut remains
    assert steps.cuts == {"data"}


def test_a_hub_error_with_no_cut_before_it_ends_the_outage(tmp_path: Path, fake: FakeHub) -> None:
    steps, lines = make(tmp_path, fake), lines_for(fake)
    fake.silent = True

    with pytest.raises(HubError):
        steps.apply(Step(say="p", power="off", duration=1), lines)

    assert lines.outage is False
    assert steps.cuts == set()


def test_a_hub_error_drops_the_lines_queued_before_it(tmp_path: Path, fake: FakeHub) -> None:
    # the switch may or may not have happened: an earlier line must not satisfy a later expect
    steps, lines = make(tmp_path, fake), lines_for(fake)
    lines.queue.append("from before the failed switch")
    fake.silent = True

    with pytest.raises(HubError):
        steps.apply(Step(say="p", power="off", duration=1), lines)

    assert list(lines.queue) == []


def test_a_failing_drain_before_power_on_warns_and_the_power_still_comes_on(
    tmp_path: Path, fake: FakeHub, capsys: pytest.CaptureFixture[str]
) -> None:
    steps, lines = make(tmp_path, fake), lines_for(fake)

    def broken() -> None:
        raise OSError("queue gone")

    lines.drain = broken  # type: ignore[method-assign]
    steps.apply(Step(say="c", power="cycle", expect=("x",)), lines)

    seen = capsys.readouterr()
    assert "could not drop the queued serial lines" in seen.out + seen.err
    assert fake.power[1] is True


def test_restore_empties_the_cuts(tmp_path: Path, fake: FakeHub) -> None:
    steps, lines = make(tmp_path, fake), lines_for(fake)
    steps.apply(Step(say="p", power="off", duration=1), lines)
    steps.apply(Step(say="d", data="off", duration=1), lines)

    steps.restore()

    assert steps.cuts == set()
