"""`power` and `data` steps in a run: a FakeHub, a HubLines and a map in `tmp_path`, no board."""

from __future__ import annotations

import os
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from serial.tools import list_ports

from rustyfarian_bench import device, hub_map, runner, serial_lines, ui
from rustyfarian_bench.config import Board, CurrentBounds, Scenario, Step
from rustyfarian_bench.device import Device
from rustyfarian_bench.hub import HubError, SmartUSBHub
from rustyfarian_bench.hub_map import HubMap
from rustyfarian_bench.hubsteps import HubSteps
from rustyfarian_bench.runner import ExampleResult

from .fakes import (
    HUB_PORT,
    FakeCommands,
    FakeHub,
    FakeProbeLines,
    FakeProbes,
    HubLines,
    ListedPort,
    Outcome,
    SyncSampler,
    failing,
    forbid_real_serial,
    hub_frame,
    leaked_threads,
)
from .test_runner import _rows, _session

SERIAL = "2B98BDDFC1ECABCD"
MAPPED = {1: "1-1.1", 2: "1-1.2", 3: "1-1.3", 4: "1-1.4"}

BOOT = ("boot: ready",)


@dataclass
class Rig:
    session: runner.Session
    scenario: Scenario
    fake: FakeHub
    lines: HubLines
    commands: FakeCommands
    hubs_built: list[str]
    serial_kw: list[dict[str, Any]]
    warns: list[str]
    infos: list[str]
    port: str
    samplers: list[SyncSampler] = field(default_factory=list)

    def run(self, *steps: Step) -> ExampleResult:
        return self.session.run_example(replace(self.scenario, steps=steps), "ex")


@pytest.fixture(autouse=True)
def _quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    forbid_real_serial(monkeypatch)


@pytest.fixture(autouse=True)
def _no_leaked_sampler_threads() -> Iterator[None]:
    before = set(threading.enumerate())
    yield
    assert leaked_threads(before) == []


def build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    ch: int = 1,
    after_on: tuple[str, ...] = BOOT,
    yes: bool = True,
    with_map: bool = True,
    with_hub: bool = True,
    unmapped: bool = False,
    native: bool = False,
    teardown: tuple[tuple[str, ...], ...] = (),
    samples: int = 8,
    logs_dir: bool = True,
    sampler_error: Exception | None = None,
    detect_again: bool = False,
) -> Rig:
    if logs_dir:  # the real reader makes it; a sampled step writes its CSV next to the log
        (tmp_path / "bench" / "s3" / "logs").mkdir(parents=True)
    fake = FakeHub()
    if native:
        fake.devices[ch] = [ListedPort("/dev/cu.usbmodem2101", 0x303A, 0x1001, "AA", f"1-1.{ch}")]
    port = fake.devices[ch][0].device
    lines = HubLines(after_on=after_on, events=fake.events)
    real_device_for = runner.Session._device_for
    session0, scenario = _session(tmp_path, monkeypatch, lines, yes=yes)
    if detect_again:  # the test fakes `device.wait_for`; the real cache rule runs
        monkeypatch.setattr(runner.Session, "_device_for", real_device_for)
    else:
        monkeypatch.setattr(
            runner.Session, "_device_for", lambda self, s: Device(port, "esp32s3", None)
        )
    serial_kw: list[dict[str, Any]] = []

    def serial_lines(p: str, log: Path, **kw: Any) -> HubLines:
        serial_kw.append(kw)
        return lines

    monkeypatch.setattr(runner, "SerialLines", serial_lines)

    map_path = tmp_path / "hub-map.toml"
    if with_map:
        channels: dict[int, str | None] = dict(MAPPED)
        if unmapped:
            channels[ch] = None
        hub_map.save(map_path, HubMap(SERIAL, channels))
    hubs_built: list[str] = []
    samplers: list[SyncSampler] = []

    def make_sampler(hub: SmartUSBHub, ch: int) -> SyncSampler:
        if sampler_error is not None:
            raise sampler_error
        samplers.append(SyncSampler(hub, ch, fake=fake, samples=samples))
        return samplers[-1]

    def lister() -> list[ListedPort]:
        ports = fake.lister()
        return ports if with_hub else [p for p in ports if p is not HUB_PORT]

    def open_hub(p: str) -> HubSteps:
        hubs_built.append(p)
        return HubSteps(
            p,
            map_path=map_path,
            lister=lister,
            opener=lambda hp: SmartUSBHub(hp, opener=fake.opener, clock=fake.clock),
            sleep=fake.sleep,
            sampler=make_sampler,
        )

    commands = FakeCommands(timeline=fake.events)
    session = runner.Session(session0.cfg, session0.opts, run_command=commands, open_hub=open_hub)
    warns: list[str] = []
    infos: list[str] = []
    monkeypatch.setattr(ui, "warn", warns.append)
    monkeypatch.setattr(ui, "info", infos.append)
    return Rig(
        session,
        replace(scenario, teardown=teardown),
        fake,
        lines,
        commands,
        hubs_built,
        serial_kw,
        warns,
        infos,
        port,
        samplers,
    )


def power_on(ch: int) -> bytes:
    return hub_frame(0x01, 1 << (ch - 1), 1)


def data_on(ch: int) -> bytes:
    return hub_frame(0x05, 1 << (ch - 1), 1)


CYCLE = Step(say="cold boot", power="cycle", expect=("boot",), timeout=1.0, arm=False)
OFF = Step(say="cut", power="off", duration=0.1, arm=False)
DATA_OFF = Step(say="cut data", data="off", duration=0.1, arm=False)


# -- what a hub step does -----------------------------------------------------------------------


def test_a_cycle_runs_off_wait_on_and_the_step_judges_the_new_boot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)

    result = rig.run(CYCLE)

    assert result.verdict == "pass"
    cycle = ["outage on", "power 1 off", "sleep 2", "drain", "power 1 on", "outage off"]
    assert rig.fake.events[:6] == cycle
    assert rig.fake.sleeps == [2.0]
    assert rig.lines.outage_calls == [True, False]
    assert result.steps[0].hub == {"channel": 1, "power": "cycle", "data": None}


def test_the_step_timeout_starts_after_the_power_came_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)
    sleep = rig.fake.sleep

    def slow_sleep(seconds: float) -> None:
        sleep(seconds)
        time.sleep(0.4)  # the cut takes longer (for real) than the step's timeout

    monkeypatch.setattr(rig.fake, "sleep", slow_sleep)

    result = rig.run(replace(CYCLE, timeout=0.3))

    assert result.verdict == "pass"


def test_power_off_then_on_with_a_boot_to_expect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)
    back = Step(say="back", power="on", expect=("boot",), timeout=1.0, arm=False)

    result = rig.run(OFF, back)

    assert result.verdict == "pass"
    # the first drain is the cut step's watch; the second is the power-on's, before the switch
    on = ["outage on", "power 1 off", "drain", "drain", "power 1 on", "outage off"]
    assert rig.fake.events[:6] == on
    assert [s.hub for s in result.steps] == [
        {"channel": 1, "power": "off", "data": None},
        {"channel": 1, "power": "on", "data": None},
    ]


def test_a_data_off_step_is_not_failed_by_the_lost_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)
    rig.lines.lost = True  # what a native-USB reader sees once the host lines are cut

    result = rig.run(DATA_OFF)

    assert result.verdict == "pass"
    assert rig.fake.data[1] is True  # restored afterwards
    assert result.steps[0].hub == {"channel": 1, "power": None, "data": "off"}


@pytest.mark.parametrize("ch", [1, 3])
def test_the_channel_comes_from_the_boards_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ch: int
) -> None:
    rig = build(tmp_path, monkeypatch, ch=ch)

    result = rig.run(OFF)

    assert result.steps[0].hub == {"channel": ch, "power": "off", "data": None}
    assert f"power {ch} off" in rig.fake.events
    assert rig.hubs_built == [rig.port]


def test_the_hub_acts_after_the_operator_pressed_enter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, yes=False)

    def enter(msg: str) -> None:
        rig.fake.events.append("enter")

    def enter_for(msg: str, seconds: float) -> float:
        rig.fake.events.append("enter")
        return seconds

    monkeypatch.setattr(ui, "ready", enter)
    monkeypatch.setattr(ui, "ready_duration", enter_for)

    rig.run(replace(CYCLE, arm=True))

    assert rig.fake.events[:4] == ["enter", "drain", "outage on", "power 1 off"]  # arm drains


# -- bench faults are errors --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({"with_hub": False}, "no SmartUSBHub attached"),
        ({"with_map": False}, "no hub map at"),
        ({"unmapped": True}, "is on no hub channel"),
    ],
    ids=["no-hub", "no-map", "unmapped"],
)
def test_a_bench_fault_is_an_error_verdict_and_never_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kw: dict[str, Any], reason: str
) -> None:
    rig = build(tmp_path, monkeypatch, yes=False, **kw)
    asked: list[str] = []
    monkeypatch.setattr(ui, "ready", lambda msg: None)

    def decline(question: str, default: bool = True) -> bool:
        asked.append(question)
        return False

    monkeypatch.setattr(ui, "ask", decline)
    monkeypatch.setattr(ui, "note", lambda q: "")

    result = rig.run(replace(CYCLE, arm=True), CYCLE)

    assert result.verdict == "error"
    assert len(result.steps) == 1  # the run stopped there
    step = result.steps[0]
    assert step.error
    assert not step.ok
    assert reason in step.detail
    assert step.hub is not None
    assert step.hub["power"] == "cycle"
    assert "Retry this step?" not in asked
    assert rig.fake.power[1] is True


def test_a_busy_hub_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = build(tmp_path, monkeypatch)
    rig.fake.busy = True

    result = rig.run(CYCLE)

    assert result.verdict == "error"
    assert "another process" in result.steps[0].detail
    assert result.steps[0].hub == {"channel": 1, "power": "cycle", "data": None}


def test_a_silent_hub_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = build(tmp_path, monkeypatch)
    rig.fake.silent = True

    result = rig.run(CYCLE)

    assert result.verdict == "error"
    assert "did not answer" in result.steps[0].detail
    assert result.steps[0].error


def test_an_error_names_its_reason_in_the_example_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, with_map=False)

    result = rig.run(CYCLE)

    assert "no hub map at" in result.detail


def test_an_optional_hub_step_that_errors_is_only_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, with_map=False)
    plain = Step(say="alive", expect=("boot",), timeout=0.1, arm=False)
    rig.lines.queue.extend(BOOT)

    result = rig.run(replace(CYCLE, optional=True), plain)

    step = result.steps[0]
    assert step.optional
    assert not step.ok
    assert step.hub is not None
    assert result.verdict == "pass"


def test_a_step_that_fails_for_the_firmware_is_retried_and_acts_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, yes=False, after_on=())
    answers = iter([True, False])  # Retry? yes, Retry? no
    monkeypatch.setattr(ui, "ask", lambda q, default=True: next(answers, False))
    monkeypatch.setattr(ui, "note", lambda q: "")

    result = rig.run(replace(CYCLE, timeout=0.1))

    assert result.verdict == "fail"
    assert rig.fake.events.count("power 1 off") == 2
    assert rig.fake.sleeps == [2.0, 2.0]


# -- restore ------------------------------------------------------------------------------------


def test_the_hub_is_restored_after_a_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = build(tmp_path, monkeypatch)

    result = rig.run(OFF)  # a scenario may end with the power off

    assert result.verdict == "pass"
    assert rig.fake.power[1] is True
    assert power_on(1) in rig.fake.requests
    assert data_on(1) in rig.fake.requests
    assert rig.fake.closed == 1


def test_the_hub_is_restored_after_a_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = build(tmp_path, monkeypatch)
    never = Step(say="never", expect=("never",), timeout=0.1, arm=False)

    result = rig.run(OFF, never)

    assert result.verdict == "fail"
    assert rig.fake.power[1] is True


def test_the_hub_is_restored_after_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)
    broken = Step(say="broken", expect=("(",), timeout=0.1, arm=False)  # not a regex

    result = rig.run(DATA_OFF, broken)

    assert result.verdict == "error"
    assert rig.fake.data[1] is True


def test_the_hub_is_restored_on_ctrl_c_before_the_teardown_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, teardown=(("cleanup",),))

    def interrupt() -> None:
        raise KeyboardInterrupt

    rig.lines.on_get = interrupt

    result = rig.run(OFF)

    assert result.verdict == "aborted"
    assert rig.session.stopped
    assert rig.fake.power[1] is True
    events = rig.fake.events
    assert events.index("power 1 on") < events.index("cleanup")


def test_the_hub_is_restored_before_the_teardown_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, teardown=(("cleanup",), ("again",)))

    rig.run(OFF)

    events = rig.fake.events
    assert events.index("power 1 on") < events.index("cleanup") < events.index("again")


def test_a_channel_is_restored_once_however_often_it_was_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)

    rig.run(OFF, OFF)

    assert rig.fake.requests.count(power_on(1)) == 1
    assert rig.fake.requests.count(data_on(1)) == 1


def test_a_restore_that_fails_is_a_warning_and_leaves_the_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)
    rig.lines.on_get = lambda: setattr(rig.fake, "silent", True)  # the hub dies mid-example

    result = rig.run(OFF)

    assert result.verdict == "pass"
    assert rig.warns
    assert any("restore" in w for w in rig.warns)
    assert "restore" in result.detail


def test_a_restore_that_switches_something_back_on_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)

    rig.run(OFF)

    assert any("restored channel 1" in i for i in rig.infos)


# -- scenarios without hub steps ----------------------------------------------------------------


def test_a_scenario_without_hub_steps_never_touches_the_hub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, with_map=False)
    rig.lines.queue.extend(BOOT)

    result = rig.run(Step(say="plain", expect=("boot",), timeout=0.5, arm=False))

    assert result.verdict == "pass"
    assert rig.hubs_built == []
    assert rig.fake.opened == []
    assert rig.fake.requests == []
    assert rig.serial_kw == [{"baud": 115_200, "reset": "rts"}]  # no resolver


def test_the_hub_is_built_only_when_a_selected_step_needs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)
    rig.session.opts.mode = "unattended"
    attended = replace(CYCLE, attended=True)
    rig.lines.queue.extend(BOOT)

    result = rig.run(attended, Step(say="plain", expect=("boot",), timeout=0.5, arm=False))

    assert result.verdict == "pass"
    assert rig.hubs_built == []
    assert rig.fake.requests == []


# -- following a native-USB board ---------------------------------------------------------------


def test_a_hub_example_gives_the_reader_a_resolver_for_the_boards_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, ch=2, native=True)
    asked: list[str] = []

    def port_at(location: str, *a: Any, **k: Any) -> str | None:
        asked.append(location)
        return "/dev/cu.usbmodem9999"

    monkeypatch.setattr(device, "port_at", port_at)

    rig.run(OFF)

    (kw,) = rig.serial_kw
    identity = kw["identity"]
    assert identity.follow() == "/dev/cu.usbmodem9999"
    assert set(asked) == {"1-1.2"}  # the restore looked for the board there too


def test_an_example_that_knows_no_location_has_no_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)
    monkeypatch.setattr(
        runner.Session, "_device_for", lambda self, s: Device("/dev/cu.unlisted", "esp32s3", None)
    )

    result = rig.run(OFF)

    assert result.verdict == "error"  # the port is on no channel
    assert rig.serial_kw[0].get("identity") is None


# -- results.jsonl ------------------------------------------------------------------------------


def test_results_carry_the_hub_block_only_on_hub_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, after_on=("boot: ready", "all good"))
    plain = Step(say="plain", expect=("all good",), timeout=0.5, arm=False)

    rig.run(CYCLE, plain)

    cycle_row, plain_row = cast("list[dict[str, Any]]", _rows(tmp_path)[0]["steps"])
    assert cycle_row["hub"] == {"channel": 1, "power": "cycle", "data": None}
    assert "hub" not in plain_row  # absent, not null
    assert "error" not in plain_row


def test_a_failed_action_is_recorded_with_its_hub_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, with_map=False)

    rig.run(CYCLE)

    (row,) = _rows(tmp_path)
    (step,) = cast("list[dict[str, Any]]", row["steps"])
    assert step["hub"] == {"channel": None, "power": "cycle", "data": None}
    assert step["error"] is True
    assert row["verdict"] == "error"


# -- order, followed ports, a second Ctrl-C -----------------------------------------------------


def test_the_hub_is_restored_before_the_reader_exits_and_before_the_teardown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, teardown=(("cleanup",),))

    rig.run(OFF)

    events = rig.fake.events
    assert events.index("power 1 on") < events.index("lines exit") < events.index("cleanup")


def test_a_followed_port_name_reaches_the_result_and_the_teardown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True, teardown=(("cleanup", "{port}"),))
    setattr(rig.lines, "current_port", "/dev/cu.usbmodem9999")  # noqa: B010
    _return_as(rig, "/dev/cu.usbmodem9999")  # the restore finds the board where the reader is

    result = rig.run(OFF)

    assert result.port == "/dev/cu.usbmodem9999"
    assert _rows(tmp_path)[0]["port"] == "/dev/cu.usbmodem9999"
    assert rig.commands.argvs == [["cleanup", "/dev/cu.usbmodem9999"]]


def test_a_run_without_hub_steps_keeps_the_port_it_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True)
    setattr(rig.lines, "current_port", "/dev/cu.usbmodem9999")  # noqa: B010
    rig.lines.queue.extend(BOOT)

    result = rig.run(Step(say="plain", expect=("boot",), timeout=0.5, arm=False))

    assert result.port == rig.port


def test_a_second_ctrl_c_in_the_abort_handling_still_leaves_the_power_on_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)

    def interrupt() -> None:
        raise KeyboardInterrupt

    def interrupt_again(msg: str) -> None:
        raise KeyboardInterrupt  # the operator's second Ctrl-C, while "aborted" is printed

    rig.lines.on_get = interrupt
    monkeypatch.setattr(ui, "warn", interrupt_again)

    with pytest.raises(KeyboardInterrupt):
        rig.run(OFF)

    assert rig.fake.power[1] is True
    assert rig.fake.requests.count(power_on(1)) == 1
    assert rig.fake.closed == 1


# -- the `current` modifier ---------------------------------------------------------------------

SAMPLED = Step(say="draw", duration=0.1, arm=False, current=CurrentBounds(min_ma=30, max_ma=120))
PLAIN = Step(say="alive", duration=0.05, arm=False)


def csv_files(tmp_path: Path) -> dict[str, list[str]]:
    """Every current CSV under the board's logs: its name (after the log stem) -> its lines."""
    found: dict[str, list[str]] = {}
    for path in sorted((tmp_path / "bench" / "s3" / "logs").glob("*.current*.csv")):
        found[path.name.split(".", 1)[1]] = path.read_text().splitlines()
    return found


def only_rows(lines: list[str]) -> list[list[str]]:
    return [line.split(",") for line in lines[1:]]


def test_a_duration_step_with_current_is_judged_on_the_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)
    rig.fake.ma[1] = 87

    result = rig.run(SAMPLED)

    assert result.verdict == "pass"
    (step,) = result.steps
    assert step.hub == {
        "channel": 1,
        "power": None,
        "data": None,
        "current": {"mean_ma": 87.0, "min_ma": 87, "max_ma": 87, "samples": 8},
    }
    assert rig.hubs_built == [rig.port]
    assert [r[2] for r in rig.fake.requests if r[2] in (0x01, 0x05)] == []  # nothing was switched
    assert rig.fake.closed == 1
    assert any("current mean 87.0 mA" in line for line in rig.infos)


def test_the_sampler_runs_between_the_switch_and_the_end_of_the_watch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)
    rig.fake.ma[1] = 87

    rig.run(replace(OFF, current=CurrentBounds(max_ma=120)))

    events = rig.fake.events
    assert events.index("power 1 off") < events.index("sampler start")
    assert events.index("sampler start") < events.index("sampler stop")
    assert events.index("sampler stop") < events.index("power 1 on")  # restored afterwards


def test_a_mean_out_of_bounds_fails_the_step_and_keeps_the_csv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)
    rig.fake.ma[1] = 200

    result = rig.run(SAMPLED)

    assert result.verdict == "fail"
    assert not result.steps[0].error
    assert "current mean 200.0 mA above max_ma 120" in result.steps[0].detail
    assert set(csv_files(tmp_path)) == {"current1.csv"}


def test_a_data_off_step_with_current_switches_and_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)
    rig.fake.ma[1] = 60
    rig.lines.lost = True

    result = rig.run(replace(DATA_OFF, current=CurrentBounds(min_ma=40)))

    assert result.verdict == "pass"
    hub = result.steps[0].hub
    assert hub is not None
    assert (hub["channel"], hub["power"], hub["data"]) == (1, None, "off")
    assert hub["current"]["samples"] == 8
    assert rig.fake.data[1] is True  # restored afterwards


def test_a_current_only_step_on_an_unmapped_channel_is_an_error_without_a_sampler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, unmapped=True)

    result = rig.run(SAMPLED)

    assert result.verdict == "error"
    step = result.steps[0]
    assert step.error
    assert "is on no hub channel" in step.detail
    assert step.hub is not None
    assert step.hub["power"] is None
    assert rig.samplers == []
    assert csv_files(tmp_path) == {}


@pytest.mark.parametrize(
    ("kw", "reason"),
    [({"with_hub": False}, "no SmartUSBHub attached"), ({"with_map": False}, "no hub map at")],
    ids=["no-hub", "no-map"],
)
def test_a_current_only_step_needs_the_hub_and_the_map(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kw: dict[str, Any], reason: str
) -> None:
    rig = build(tmp_path, monkeypatch, **kw)

    result = rig.run(SAMPLED)

    assert result.verdict == "error"
    assert reason in result.steps[0].detail
    assert rig.samplers == []


def test_an_error_in_the_window_is_an_error_and_the_hub_is_put_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)
    rig.fake.ma[1] = 60
    rig.fake.ma_script[1] = [60, 60, OSError("cable pulled")]

    result = rig.run(replace(OFF, current=CurrentBounds(max_ma=120)))

    assert result.verdict == "error"
    step = result.steps[0]
    assert step.error
    assert not step.ok
    assert "hub: " in step.detail
    assert "cable pulled" in step.detail
    assert step.hub is not None
    assert step.hub["current"]["samples"] == 2
    assert rig.fake.power[1] is True
    assert rig.fake.closed == 1
    assert len(csv_files(tmp_path)["current1.csv"]) == 3  # header and the two samples


def test_too_few_samples_are_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = build(tmp_path, monkeypatch, samples=3)
    rig.fake.ma[1] = 60

    result = rig.run(SAMPLED)

    assert result.verdict == "error"
    assert "current: only 3 samples in " in result.steps[0].detail


def test_a_retry_overwrites_the_csv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = build(tmp_path, monkeypatch, yes=False)
    rig.fake.ma_script[1] = [40] * 8  # the first attempt draws too little
    rig.fake.ma[1] = 90
    answers = iter([True, False])  # Retry? yes
    monkeypatch.setattr(ui, "ask", lambda q, default=True: next(answers, False))
    monkeypatch.setattr(ui, "note", lambda q: "")
    step = replace(SAMPLED, current=CurrentBounds(min_ma=60))

    result = rig.run(step)

    assert result.verdict == "pass"
    files = csv_files(tmp_path)
    assert set(files) == {"current1.csv"}
    assert {row[1] for row in only_rows(files["current1.csv"])} == {"90"}


def test_the_csv_is_named_after_the_step_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)
    rig.fake.ma[1] = 87

    rig.run(SAMPLED, PLAIN, SAMPLED)

    files = csv_files(tmp_path)
    assert set(files) == {"current1.csv", "current3.csv"}
    assert files["current1.csv"][0] == "t_s,current_ma,voltage_mv"
    assert len(files["current1.csv"]) == 1 + 8


def test_a_csv_that_cannot_be_written_is_a_warning_and_leaves_the_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, logs_dir=False)
    rig.fake.ma[1] = 87

    result = rig.run(SAMPLED)

    assert result.verdict == "pass"
    assert rig.warns
    assert any(w in result.steps[0].detail for w in rig.warns)
    assert result.steps[0].ok


def test_steps_without_current_touch_neither_the_hub_nor_a_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)
    before = set(threading.enumerate())

    result = rig.run(PLAIN, replace(PLAIN, say="again"))

    assert result.verdict == "pass"
    assert rig.hubs_built == []
    assert rig.samplers == []
    assert rig.fake.opened == []
    assert leaked_threads(before) == []
    assert all(s.hub is None for s in result.steps)
    assert csv_files(tmp_path) == {}


def test_the_rows_carry_current_only_inside_the_hub_of_sampled_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)
    rig.fake.ma[1] = 87

    rig.run(SAMPLED, PLAIN, replace(OFF))

    (row,) = _rows(tmp_path)
    sampled, plain, cut = cast("list[dict[str, Any]]", row["steps"])
    assert sampled["hub"]["current"] == {"mean_ma": 87.0, "min_ma": 87, "max_ma": 87, "samples": 8}
    assert "hub" not in plain
    assert "current" not in cut["hub"]
    assert cut["hub"] == {"channel": 1, "power": "off", "data": None}


def test_a_sampler_that_cannot_be_built_is_a_hub_error_like_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, sampler_error=HubError("no sampler today"))

    result = rig.run(SAMPLED)

    assert result.verdict == "error"
    step = result.steps[0]
    assert step.error
    assert not step.ok
    assert "hub: no sampler today" in step.detail
    assert rig.fake.closed == 1


def test_ctrl_c_inside_the_watch_still_saves_the_csv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)
    rig.fake.ma[1] = 87

    def interrupt() -> None:
        raise KeyboardInterrupt

    rig.lines.on_get = interrupt

    result = rig.run(SAMPLED)

    assert result.verdict == "aborted"
    assert len(csv_files(tmp_path)["current1.csv"]) == 1 + 8
    assert rig.fake.closed == 1


def test_an_unexpected_exception_in_the_watch_still_saves_the_csv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)
    rig.fake.ma[1] = 87

    def boom() -> None:
        raise RuntimeError("boom")

    rig.lines.on_get = boom

    result = rig.run(SAMPLED)

    assert result.verdict == "error"
    assert "boom" in result.detail
    assert len(csv_files(tmp_path)["current1.csv"]) == 1 + 8


def test_a_csv_write_failure_does_not_mask_the_original_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, logs_dir=False)
    rig.fake.ma[1] = 87

    def boom() -> None:
        raise RuntimeError("boom")

    rig.lines.on_get = boom

    result = rig.run(SAMPLED)

    assert result.verdict == "error"
    assert "boom" in result.detail


# -- review fixes: {port} follows the reader -----------------------------------------------------

MOVED = "/dev/cu.usbmodem9999"


def _follow_during_the_first_step(rig: Rig) -> Step:
    """A plain first step; the reader switches to MOVED while it reads."""

    def move() -> None:
        setattr(rig.lines, "current_port", MOVED)  # noqa: B010

    rig.lines.on_get = move
    rig.lines.queue.extend(BOOT)
    return Step(say="plain", expect=("boot",), timeout=0.5, arm=False)


def test_a_later_run_step_and_prompt_get_the_followed_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True)
    first = _follow_during_the_first_step(rig)
    later = Step(say="on {port}", run=("flash", "{port}"), arm=False)

    result = rig.run(first, later)

    assert rig.commands.argvs == [["flash", MOVED]]
    assert result.steps[1].say == f"on {MOVED}"


def test_a_later_probe_step_gets_the_followed_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True)
    first = _follow_during_the_first_step(rig)

    rig.run(first, Step(say="look", probe=("look", "{port}"), arm=False))

    assert f"$ look {MOVED}" in rig.infos  # a probe is not a logged command


def test_without_a_follow_the_run_step_gets_the_detected_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)

    rig.run(Step(say="on {port}", run=("flash", "{port}"), arm=False))

    assert rig.commands.argvs == [["flash", rig.port]]


# -- review round 2: no stale cache, {port} at the hook, no second drain -------------------


def _espflash_finds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """`espflash board-info` answers "no device" on every port, as it does for a free name.

    The probe at a learned location then fails, so detection falls back to `wait_for`.
    """
    real_run = subprocess.run

    def espflash(argv: list[str], *a: Any, **k: Any) -> Any:
        if argv[0] != "espflash":
            return real_run(argv, *a, **k)
        return SimpleNamespace(stdout="", stderr="Error: no device found")

    monkeypatch.setattr(subprocess, "run", espflash)


def _detections(monkeypatch: pytest.MonkeyPatch, port: str) -> list[str]:
    """Fake `device.wait_for` (each call is recorded) and trust the cache whenever it is asked.

    `_still_fits` answering yes models the worst case: the old port name still exists, and by
    now another board may hold it. Only the runner's own invalidation can force a new look.
    """
    calls: list[str] = []

    def wait_for(*a: object, **k: object) -> Device:
        calls.append("wait_for")
        return Device(port, "esp32s3", "aa:bb:cc:dd:ee:ff")

    monkeypatch.setattr(device, "wait_for", wait_for)
    monkeypatch.setattr(runner.Session, "_still_fits", lambda self, board, d: True)
    _espflash_finds_nothing(monkeypatch)
    return calls


QUIET = Step(say="quiet", duration=0.05, arm=False)


@pytest.mark.parametrize(
    ("first", "again"),
    [
        (CYCLE, True),
        (OFF, True),
        (DATA_OFF, True),
        (SAMPLED, False),
        (QUIET, False),
    ],
    ids=["power-cycle", "power-off", "data-off", "current-only", "no-hub-step"],
)
def test_a_board_the_hub_cut_is_detected_again_for_the_next_example(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: Step, again: bool
) -> None:
    rig = build(tmp_path, monkeypatch, detect_again=True)
    detections = _detections(monkeypatch, rig.port)

    rig.run(first)
    assert detections == ["wait_for"]
    rig.run(QUIET)

    assert len(detections) == (2 if again else 1)


def test_a_board_the_reader_followed_to_a_new_port_is_detected_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True, detect_again=True)
    detections = _detections(monkeypatch, rig.port)
    setattr(rig.lines, "current_port", MOVED)  # noqa: B010

    rig.run(SAMPLED)  # a hub example without any switch: only the move is left to notice
    rig.run(QUIET)

    assert len(detections) == 2


def test_a_hub_example_that_never_moved_keeps_the_cached_board(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True, detect_again=True)
    detections = _detections(monkeypatch, rig.port)
    setattr(rig.lines, "current_port", rig.port)  # noqa: B010

    rig.run(SAMPLED)
    rig.run(QUIET)

    assert len(detections) == 1


def _return_as(rig: Rig, *names: str, delay: float = 0.0) -> list[str]:
    """After each power-on the board comes back as the next of `names`, `delay` fake s later.

    The runner polls the hub's own port lister and sleeps on the hub's fake clock, so a wait
    costs nothing. The result lists the locations of the polls made after the first power-on.
    """
    pending = list(names)
    hidden_until = [0.0]
    react = rig.fake.react
    lister = rig.fake.lister
    polls: list[str] = []

    def react_and_reenumerate(request: bytes) -> bytes:
        out = react(request)
        if request == power_on(1) and pending:
            rig.fake.devices[1] = [ListedPort(pending.pop(0), 0x303A, 0x1001, "AA", "1-1.1")]
            hidden_until[0] = rig.fake.clock_now + delay
            polls.clear()
        return out

    def late_lister() -> list[ListedPort]:
        polls.append("poll")
        ports = lister()
        return ports if rig.fake.clock_now >= hidden_until[0] else [HUB_PORT]

    rig.fake.react = react_and_reenumerate  # type: ignore[method-assign]
    rig.fake.lister = late_lister  # type: ignore[method-assign]
    return polls


def _waited(rig: Rig) -> float:
    """Fake seconds spent in the runner's 0.1 s polling sleeps (the hub's own are other sizes)."""
    return sum(s for s in rig.fake.sleeps if s == 0.1)


HOOK_CYCLE = Step(
    say="cycle", power="cycle", run=("hook", "{port}"), expect=("boot",), timeout=1.0, arm=False
)
NEW_PORT = "/dev/cu.usbmodem9999"


def test_a_cycle_hook_gets_the_port_the_board_came_back_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True)
    _return_as(rig, NEW_PORT)

    result = rig.run(HOOK_CYCLE)

    assert result.verdict == "pass"
    assert rig.commands.argvs == [["hook", NEW_PORT]]
    assert _waited(rig) == 0  # it was there at once: nothing to wait for


def test_a_retried_cycle_hook_gets_the_port_of_the_new_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True, yes=False)
    _return_as(rig, NEW_PORT, "/dev/cu.usbmodem8888")
    rig.commands.outcomes.extend([failing(1), Outcome()])  # the hook fails once
    asked: list[str] = []

    def ask(question: str, default: bool = True) -> bool:
        asked.append(question)
        return question == "Retry this step?" and asked.count(question) == 1

    monkeypatch.setattr(ui, "ask", ask)
    monkeypatch.setattr(ui, "note", lambda q: "")

    result = rig.run(HOOK_CYCLE)

    assert asked == ["Retry this step?"]
    assert result.verdict == "pass"
    assert rig.commands.argvs == [["hook", NEW_PORT], ["hook", "/dev/cu.usbmodem8888"]]


def test_a_cycle_hook_waits_for_a_port_that_appears_late(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True)
    _return_as(rig, NEW_PORT, delay=0.5)

    result = rig.run(HOOK_CYCLE)

    assert result.verdict == "pass"
    assert rig.commands.argvs == [["hook", NEW_PORT]]
    assert 0.4 <= _waited(rig) <= 0.7


def test_a_cycle_hook_whose_port_does_not_return_fails_the_step_without_starting_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True)
    _return_as(rig, NEW_PORT, delay=1e9)  # it does not come back
    setattr(rig.lines, "current_port", MOVED)  # noqa: B010

    result = rig.run(HOOK_CYCLE)

    assert result.verdict == "fail"
    assert "did not return" in result.steps[0].detail
    assert rig.commands.argvs == []  # no command was spawned
    # one grace for the hook, one more for the restore's own look for the board
    assert abs(_waited(rig) - 2 * serial_lines.RESET_GRACE) <= 0.3


def test_a_hook_without_a_port_placeholder_does_not_wait_for_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True)
    _return_as(rig, NEW_PORT, delay=1e9)

    result = rig.run(replace(HOOK_CYCLE, run=("hook", "now")))

    assert result.verdict == "pass"
    assert rig.commands.argvs == [["hook", "now"]]
    assert abs(_waited(rig) - serial_lines.RESET_GRACE) <= 0.15  # only the restore waits


def test_outside_a_hub_example_the_hook_port_is_the_readers_current_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True)
    polls = _return_as(rig, NEW_PORT)
    setattr(rig.lines, "current_port", MOVED)  # noqa: B010

    rig.run(Step(say="flash", run=("hook", "{port}"), arm=False))

    assert rig.commands.argvs == [["hook", MOVED]]
    assert polls == []
    assert rig.fake.sleeps == []


def test_a_panic_printed_as_the_power_returns_fails_a_cycle_with_a_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, after_on=("PANIC: boot",))
    step = Step(say="cycle", power="cycle", run=("hook",), duration=0.2, reject="PANIC", arm=False)

    result = rig.run(step)

    assert result.verdict == "fail"
    assert "PANIC" in result.steps[0].detail
    assert rig.commands.argvs == [["hook"]]  # the hook still ran; its output was judged


def test_a_panic_after_a_power_on_fails_a_probe_with_serial_reject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, after_on=("PANIC: boot",))
    rig.session.open_probe = cast("Any", FakeProbes(FakeProbeLines("online")))
    step = Step(
        say="back",
        power="on",
        probe=("watch",),
        expect=("online",),
        timeout=0.5,
        serial_reject="PANIC",
        arm=False,
    )

    result = rig.run(step)

    assert result.verdict == "fail"
    assert result.steps[0].detail.startswith("rejected serial line: ")


def test_a_run_step_without_a_power_on_still_drains_before_its_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)
    rig.lines.queue.extend(["PANIC: left over"])
    step = Step(say="cut", power="off", run=("hook",), duration=0.1, reject="PANIC", arm=False)

    result = rig.run(step)

    assert result.verdict == "pass"  # the backlog was dropped, not judged
    events = rig.fake.events
    assert events[events.index("hook") - 1] == "drain"


def test_a_probe_with_serial_reject_and_no_power_on_still_drains_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch)
    rig.session.open_probe = cast("Any", FakeProbes(FakeProbeLines("online")))
    rig.lines.queue.extend(["PANIC: left over"])
    step = Step(
        say="cut",
        power="off",
        probe=("watch",),
        expect=("online",),
        timeout=0.5,
        serial_reject="PANIC",
        arm=False,
    )

    result = rig.run(step)

    assert result.verdict == "pass"


# -- review round 3: the pinned MAC, the port after the restore ---------------------------------


def test_the_teardown_and_the_result_get_the_port_the_restore_brought_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True, teardown=(("cleanup", "{port}"),))
    _return_as(rig, NEW_PORT)

    result = rig.run(OFF)

    assert result.port == NEW_PORT
    assert _rows(tmp_path)[0]["port"] == NEW_PORT
    assert rig.commands.argvs == [["cleanup", NEW_PORT]]
    assert "did not return" not in result.detail


def test_an_unconfirmed_port_after_the_restore_skips_the_port_teardown_and_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(
        tmp_path,
        monkeypatch,
        native=True,
        teardown=(("cleanup", "{port}"), ("cleanup", "now"), ("more", "{port}")),
    )
    _return_as(rig, NEW_PORT, delay=1e9)

    result = rig.run(OFF)

    assert result.verdict == "pass"  # a skipped command is a warning, never a verdict
    assert rig.commands.argvs == [["cleanup", "now"]]  # the port-free one still ran
    assert "did not return after the restore" in result.detail
    assert "teardown command skipped: the board's port was not confirmed" in result.detail
    assert "cleanup" in result.detail.split("teardown command skipped")[1]
    assert any("teardown command skipped" in w for w in rig.warns)


def test_a_confirmed_port_after_the_restore_runs_every_teardown_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(
        tmp_path, monkeypatch, native=True, teardown=(("cleanup", "{port}"), ("cleanup", "now"))
    )
    _return_as(rig, NEW_PORT)

    result = rig.run(OFF)

    assert rig.commands.argvs == [["cleanup", NEW_PORT], ["cleanup", "now"]]
    assert "skipped" not in result.detail


A_MAC = "aa:bb:cc:dd:ee:01"
B_MAC = "aa:bb:cc:dd:ee:02"


def _real_detection(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Run the real `wait_for` against the hub fake's port list; espflash answers by port.

    Returns the MAC each port answers with (edit it to swap boards). Channel 1 holds board A
    and channel 2 board B, both the same chip.
    """
    macs = {"/dev/cu.usbserial-1": A_MAC, "/dev/cu.usbserial-2": B_MAC}
    monkeypatch.setattr(list_ports, "comports", lambda: rig.fake.lister())
    real_exists = os.path.exists
    monkeypatch.setattr(
        os.path,
        "exists",
        lambda p: True if str(p).startswith("/dev/cu.") else real_exists(p),
    )
    real_run = subprocess.run

    def espflash(argv: list[str], *a: Any, **k: Any) -> Any:
        if argv[0] != "espflash":
            return real_run(argv, *a, **k)
        if argv[3] not in macs:  # a port with no board behind it
            return SimpleNamespace(stdout="", stderr="Error: no device found")
        text = f"Chip type: esp32s3 (revision v0.1)\nMAC address: {macs[argv[3]]}\n"
        return SimpleNamespace(stdout=text, stderr="")

    monkeypatch.setattr(subprocess, "run", espflash)
    return macs


def test_a_cut_board_is_found_again_by_its_mac_not_by_its_old_port_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, detect_again=True)
    macs = _real_detection(rig, monkeypatch)
    old = "/dev/cu.usbserial-1"
    react = rig.fake.react

    def swap_names_on_power_on(request: bytes) -> bytes:
        out = react(request)
        if request == power_on(1):  # A returns under a new name; B takes A's old one
            a = ListedPort("/dev/cu.usbserial-9", 0x10C4, 0xEA60, "0001", "1-1.1")
            b = ListedPort(old, 0x10C4, 0xEA60, "0002", "1-1.2")
            rig.fake.devices[1], rig.fake.devices[2] = [a], [b]
            macs.update({"/dev/cu.usbserial-9": A_MAC, old: B_MAC})
            macs.pop("/dev/cu.usbserial-2", None)
        return out

    rig.fake.react = swap_names_on_power_on  # type: ignore[method-assign]

    first = rig.run(CYCLE)
    second = rig.run(QUIET)

    assert first.mac == A_MAC
    assert first.port == "/dev/cu.usbserial-9"  # the restore found it under its new name
    assert (second.mac, second.port) == (A_MAC, "/dev/cu.usbserial-9")
    assert rig.session.device is not None
    assert rig.session.device.mac == A_MAC


def _spied_detections(
    monkeypatch: pytest.MonkeyPatch, port: str, *macs: str | None
) -> list[str | None]:
    """Fake `wait_for` answering with each of `macs` in turn; the result lists the `mac` of the
    board it was asked to find each time."""
    asked: list[str | None] = []
    answers = list(macs)

    def wait_for(board: Any, *a: object, **k: object) -> Device:
        asked.append(board.mac)
        return Device(port, "esp32s3", answers.pop(0))

    monkeypatch.setattr(device, "wait_for", wait_for)
    monkeypatch.setattr(runner.Session, "_still_fits", lambda self, board, d: True)
    _espflash_finds_nothing(monkeypatch)
    return asked


def test_a_pin_outlives_a_detection_that_answers_without_a_mac(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, detect_again=True)
    asked = _spied_detections(monkeypatch, rig.port, A_MAC, None, None)

    rig.run(CYCLE)  # detects (nothing pinned), then pins A
    rig.run(CYCLE)  # detects A; the board answers without a MAC: the identity keeps A's
    rig.run(QUIET)  # the second cut pinned A again

    assert asked == [None, A_MAC, A_MAC]


def test_a_board_with_its_own_mac_keeps_it_across_a_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, detect_again=True)
    rig.scenario = replace(rig.scenario, board=replace(rig.scenario.board, mac=B_MAC))
    asked = _spied_detections(monkeypatch, rig.port, A_MAC, A_MAC)

    rig.run(CYCLE)
    rig.run(QUIET)

    assert asked == [B_MAC, B_MAC]  # never the MAC of whatever answered


def test_the_pin_survives_a_detection_that_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, detect_again=True)
    asked: list[str | None] = []
    outcomes: list[Device | Exception] = [
        Device(rig.port, "esp32s3", A_MAC),
        device.NoBoardInTime("no S3 (esp32s3) found within 1 s"),
        Device(rig.port, "esp32s3", A_MAC),
    ]

    def wait_for(board: Any, *a: object, **k: object) -> Device:
        asked.append(board.mac)
        out = outcomes.pop(0)
        if isinstance(out, Exception):
            raise out
        return out

    monkeypatch.setattr(device, "wait_for", wait_for)
    monkeypatch.setattr(runner.Session, "_still_fits", lambda self, board, d: True)
    _espflash_finds_nothing(monkeypatch)

    rig.run(CYCLE)  # detects, then the cut pins A
    failed = rig.run(QUIET)  # the board does not show up in time
    rig.run(QUIET)  # the next try still wants A

    assert failed.verdict == "error"
    assert asked == [None, A_MAC, A_MAC]


def test_another_board_is_detected_without_the_pin_of_the_last_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, detect_again=True)
    other_port = "/dev/cu.other"
    asked: list[tuple[str, str | None]] = []

    def wait_for(board: Any, *a: object, **k: object) -> Device:
        asked.append((board.key, board.mac))
        return Device(rig.port if board.key == "s3" else other_port, "esp32s3", A_MAC)

    monkeypatch.setattr(device, "wait_for", wait_for)
    monkeypatch.setattr(
        runner.Session,
        "_still_fits",
        lambda self, board, d: d.port == (rig.port if board.key == "s3" else other_port),
    )
    _espflash_finds_nothing(monkeypatch)
    board_b = Board("b", "esp32s3", "B")

    rig.run(CYCLE)  # board A: detected, cut, pinned
    rig.session.run_example(replace(rig.scenario, board=board_b, steps=(QUIET,)), "ex")
    rig.run(QUIET)  # A again

    assert asked == [("s3", None), ("b", None), ("s3", A_MAC)]


def test_ctrl_c_while_waiting_for_the_port_after_the_restore_still_drops_the_cache_and_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True, detect_again=True)
    asked: list[str | None] = []

    def wait_for(board: Any, *a: object, **k: object) -> Device:
        asked.append(board.mac)
        return Device(rig.port, "esp32s3", A_MAC)

    monkeypatch.setattr(device, "wait_for", wait_for)
    monkeypatch.setattr(runner.Session, "_still_fits", lambda self, board, d: True)
    _listings_from_the_fake(rig, monkeypatch)
    _return_as(rig, NEW_PORT, delay=1e9)  # the wait after the restore has to poll
    sleep = rig.fake.sleep

    def interrupt_the_poll(seconds: float) -> None:
        if seconds == 0.1:
            raise KeyboardInterrupt
        sleep(seconds)

    monkeypatch.setattr(rig.fake, "sleep", interrupt_the_poll)

    result = rig.run(OFF)
    monkeypatch.setattr(rig.fake, "sleep", sleep)
    rig.run(QUIET)

    assert result.verdict == "aborted"
    assert rig.session.stopped
    assert asked == [None, A_MAC]  # the board was looked for again, by its MAC


def _hide_the_board_once_the_first_step_runs(rig: Rig) -> None:
    """From the first step's watch on the board's tty is not listed: a wait can only fail.

    (The hub has to see it first, to learn the board's USB location.)
    """
    lister = rig.fake.lister
    hidden = [False]

    def on_get() -> None:
        hidden[0] = True

    rig.lines.on_get = on_get
    rig.fake.lister = lambda: [HUB_PORT] if hidden[0] else lister()  # type: ignore[method-assign]


HOOK_WATCH = Step(say="hook", run=("hook", "{port}"), duration=0.05, arm=False)


def test_with_the_data_lines_cut_a_port_hook_fails_at_once_and_is_not_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True)
    setattr(rig.lines, "current_port", MOVED)  # noqa: B010
    _hide_the_board_once_the_first_step_runs(rig)

    result = rig.run(replace(DATA_OFF, duration=0.05), HOOK_WATCH)

    assert not result.steps[1].ok
    assert not result.steps[1].error  # a fail, not a bench error
    assert "did not return" in result.steps[1].detail
    assert rig.commands.argvs == []  # never the reader's port as a stand-in
    assert abs(_waited(rig) - serial_lines.RESET_GRACE) <= 0.15  # only the restore waits


def test_a_port_probe_with_the_power_cut_fails_at_once_and_is_not_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True)
    opened = FakeProbes(FakeProbeLines("online"))
    rig.session.open_probe = cast("Any", opened)
    setattr(rig.lines, "current_port", MOVED)  # noqa: B010
    _hide_the_board_once_the_first_step_runs(rig)
    probe = Step(say="probe", probe=("watch", "{port}"), expect=("online",), timeout=0.5, arm=False)

    result = rig.run(replace(OFF, duration=0.05), probe)

    assert not result.steps[1].ok
    assert "did not return" in result.steps[1].detail
    assert "not started" in result.steps[1].detail
    assert opened.calls == []  # the probe was never launched
    assert abs(_waited(rig) - serial_lines.RESET_GRACE) <= 0.15


def test_once_the_data_lines_are_back_the_hook_port_is_waited_for_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True)
    _hide_the_board_once_the_first_step_runs(rig)

    result = rig.run(DATA_OFF, replace(HOOK_WATCH, data="on"))

    assert result.steps[0].ok
    assert not result.steps[1].ok
    assert "did not return" in result.steps[1].detail
    assert rig.commands.argvs == []


# -- review round 5: only a confirmed port gets a command or a flash ----------------------------


def _listings_from_the_fake(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """`device.location_of` and `port_at` look at the hub fake's (live) port list."""
    real_location_of, real_port_at = device.location_of, device.port_at
    monkeypatch.setattr(
        device, "location_of", lambda port, lister=None: real_location_of(port, rig.fake.lister)
    )
    monkeypatch.setattr(
        device,
        "port_at",
        lambda loc, lister=None, **kw: real_port_at(loc, rig.fake.lister, **kw),
    )


def _flashes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """Record every build/flash command the runner starts, with its port (they all succeed)."""
    calls: list[tuple[str, ...]] = []

    def record(cmd: tuple[str, ...], repo: Path, **subst: str) -> bool:
        calls.append((*cmd, f"port={subst.get('port')}"))
        return True

    monkeypatch.setattr(runner, "_run", record)
    return calls


def _undetected_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, port: str | None) -> Rig:
    rig = build(tmp_path, monkeypatch, native=True, detect_again=True)
    _listings_from_the_fake(rig, monkeypatch)
    board = replace(rig.scenario.board, detect=False)
    rig.scenario = replace(rig.scenario, board=board)
    rig.session.opts = replace(rig.session.opts, port=port, build=False)  # only flashes are seen
    return rig


def test_an_undetected_board_whose_port_name_went_to_another_board_runs_on_its_own_tty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `--port` is a starting hint: once the location is learned the board's tty there wins
    rig = _undetected_rig(tmp_path, monkeypatch, "/dev/cu.usbmodem2101")
    _return_as(rig, NEW_PORT)
    flashes = _flashes(monkeypatch)

    first = rig.run(CYCLE)
    # the old name now belongs to the board on channel 2
    rig.fake.devices[2] = [ListedPort("/dev/cu.usbmodem2101", 0x303A, 0x1001, "BB", "1-1.2")]
    flashes.clear()
    second = rig.run(QUIET)

    assert first.verdict == "pass"
    assert second.verdict == "pass"
    assert second.port == NEW_PORT
    assert [f[-1] for f in flashes] == [f"port={NEW_PORT}"]  # never the other board's name
    assert f"port moved: /dev/cu.usbmodem2101 → {NEW_PORT}" in rig.infos


def test_an_undetected_board_whose_old_port_name_is_gone_runs_on_the_tty_at_its_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = _undetected_rig(tmp_path, monkeypatch, "/dev/cu.usbmodem2101")
    _return_as(rig, NEW_PORT)
    flashes = _flashes(monkeypatch)

    rig.run(CYCLE)
    flashes.clear()
    second = rig.run(QUIET)

    assert second.verdict == "pass"
    assert second.port == NEW_PORT
    assert [f[-1] for f in flashes] == [f"port={NEW_PORT}"]
    assert f"port moved: /dev/cu.usbmodem2101 → {NEW_PORT}" in rig.infos


def test_an_undetected_board_runs_when_the_port_points_at_its_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = _undetected_rig(tmp_path, monkeypatch, "/dev/cu.usbmodem2101")
    _return_as(rig, NEW_PORT)

    rig.run(CYCLE)
    rig.session.opts = replace(rig.session.opts, port=NEW_PORT)
    second = rig.run(QUIET)

    assert second.verdict == "pass"
    assert second.port == NEW_PORT


def test_an_undetected_board_without_a_learned_location_keeps_its_port_unchecked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = _undetected_rig(tmp_path, monkeypatch, "/dev/cu.not-listed")

    result = rig.run(QUIET)  # no hub example ran: the location was never learned

    assert result.verdict == "pass"
    assert result.port == "/dev/cu.not-listed"


def test_the_pin_stops_a_cached_board_of_the_same_chip_from_standing_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, detect_again=True)
    monkeypatch.setattr(os.path, "exists", lambda p: str(p).startswith("/dev/cu."))
    asked: list[tuple[str, str | None]] = []
    boards = {"S3": (rig.port, A_MAC), "B": ("/dev/cu.b", B_MAC)}

    def wait_for(board: Any, *a: object, **k: object) -> Device:
        asked.append((board.name, board.mac))
        port, mac = boards[board.name]
        return Device(port, "esp32s3", mac)

    monkeypatch.setattr(device, "wait_for", wait_for)  # `_device_for`, `_still_fits` stay real
    _espflash_finds_nothing(monkeypatch)
    board_b = Board("b", "esp32s3", "B")

    rig.run(CYCLE)  # A: detected, cut, pinned
    rig.session.run_example(replace(rig.scenario, board=board_b, steps=(QUIET,)), "ex")  # B cached
    rig.run(QUIET)  # A again: the cached B must not serve

    assert asked == [("S3", None), ("B", None), ("S3", A_MAC)]
    assert rig.session.device is not None
    assert rig.session.device.mac == A_MAC


def test_a_cached_board_that_is_the_pinned_one_is_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, detect_again=True)
    monkeypatch.setattr(os.path, "exists", lambda p: str(p).startswith("/dev/cu."))
    asked: list[str] = []

    def wait_for(*a: object, **k: object) -> Device:
        asked.append("wait_for")
        return Device("/dev/cu.other", "esp32s3", B_MAC)

    monkeypatch.setattr(device, "wait_for", wait_for)
    rig.session.device = Device("/dev/cu.a", "esp32s3", A_MAC)  # a device the run found itself

    result = rig.run(QUIET)

    assert asked == []
    assert result.mac == A_MAC
    assert result.port == "/dev/cu.a"


def test_a_hub_hook_whose_location_has_no_tty_after_the_wait_is_not_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True)
    _return_as(rig, NEW_PORT, delay=1e9)
    setattr(rig.lines, "current_port", rig.port)  # noqa: B010  # the reader's port still "works"

    result = rig.run(HOOK_CYCLE)

    assert not result.steps[0].ok
    assert not result.steps[0].error
    assert "did not return" in result.steps[0].detail
    assert rig.commands.argvs == []


# -- review round 6: one identity per board, whatever the port name does -----------------------

A_NEW = "/dev/cu.usbserial-9"
B_NEW = "/dev/cu.usbserial-0b"  # sorts before every other port: a blind scan finds B first


def test_each_board_keeps_its_own_mac_pin_when_another_board_of_the_chip_is_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, detect_again=True)
    macs = _real_detection(rig, monkeypatch)
    _listings_from_the_fake(rig, monkeypatch)
    react = rig.fake.react

    def reenumerate(request: bytes) -> bytes:
        out = react(request)
        if request == power_on(1):  # A comes back as -9
            rig.fake.devices[1] = [ListedPort(A_NEW, 0x10C4, 0xEA60, "0001", "1-1.1")]
            macs.pop("/dev/cu.usbserial-1", None)
            macs[A_NEW] = A_MAC
        if request == power_on(2):  # B comes back under a name that sorts first
            rig.fake.devices[2] = [ListedPort(B_NEW, 0x10C4, 0xEA60, "0002", "1-1.2")]
            macs.pop("/dev/cu.usbserial-2", None)
            macs[B_NEW] = B_MAC
        return out

    rig.fake.react = reenumerate  # type: ignore[method-assign]
    board_b = Board("b", "esp32s3", "B")

    rig.run(CYCLE)  # A: detected, cut
    rig.session.run_example(replace(rig.scenario, board=board_b, steps=(CYCLE,)), "ex")  # B: cut
    third = rig.run(QUIET)  # A again: by A's MAC, not by whichever same-chip board answers first

    assert (third.mac, third.port) == (A_MAC, A_NEW)


def test_an_undetected_board_found_by_usb_id_is_not_replaced_by_another_one_with_the_same_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True, detect_again=True)
    _listings_from_the_fake(rig, monkeypatch)
    monkeypatch.setattr(list_ports, "comports", lambda: rig.fake.lister())
    board = replace(rig.scenario.board, detect=False, usb_id="303a:1001")
    rig.scenario = replace(rig.scenario, board=board)
    rig.session.opts = replace(rig.session.opts, port=None, build=False)  # no --port
    _return_as(rig, NEW_PORT)
    flashes = _flashes(monkeypatch)

    first = rig.run(CYCLE)  # the board is found by its USB id; the hub teaches its location
    # it is unplugged, and another board with the same VID/PID sits on channel 2
    rig.fake.devices[1] = []
    rig.fake.devices[2] = [ListedPort("/dev/cu.usbmodem3000", 0x303A, 0x1001, "BB", "1-1.2")]
    flashes.clear()
    second = rig.run(QUIET)

    assert first.verdict == "pass"
    assert second.verdict == "error"
    assert "1-1.1" in second.detail  # names the location it was looking at
    assert flashes == []  # the other board was not flashed


def test_ctrl_c_while_the_port_is_awaited_after_the_restore_runs_no_port_teardown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(
        tmp_path, monkeypatch, native=True, teardown=(("cleanup", "{port}"), ("cleanup", "now"))
    )
    _listings_from_the_fake(rig, monkeypatch)
    _return_as(rig, NEW_PORT, delay=1e9)  # the board stays away: the wait has to poll
    sleep = rig.fake.sleep

    def interrupt_the_poll(seconds: float) -> None:
        if seconds == 0.1:
            raise KeyboardInterrupt
        sleep(seconds)

    monkeypatch.setattr(rig.fake, "sleep", interrupt_the_poll)

    result = rig.run(OFF)

    assert result.verdict == "aborted"
    assert rig.commands.argvs == [["cleanup", "now"]]  # never the stale tty; the port-free one ran
    assert "teardown command skipped" in result.detail


def test_a_detected_board_given_with_port_is_run_on_the_tty_it_came_back_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, detect_again=True)
    macs = _real_detection(rig, monkeypatch)
    _listings_from_the_fake(rig, monkeypatch)
    old = rig.port
    rig.session.opts = replace(rig.session.opts, port=old, detect_timeout=0.3)
    react = rig.fake.react

    def reenumerate(request: bytes) -> bytes:
        out = react(request)
        if request == power_on(1):
            rig.fake.devices[1] = [ListedPort(A_NEW, 0x10C4, 0xEA60, "0001", "1-1.1")]
            macs.pop(old, None)
            macs[A_NEW] = A_MAC
        return out

    rig.fake.react = reenumerate  # type: ignore[method-assign]

    rig.run(CYCLE)
    second = rig.run(QUIET)  # `--port` still names the old tty, which is gone

    assert second.verdict == "pass"  # not NoBoardInTime
    assert (second.mac, second.port) == (A_MAC, A_NEW)
    assert f"port moved: {old} → {A_NEW}" in rig.infos


def test_a_prompt_after_a_move_shows_the_tty_at_the_boards_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True)
    _listings_from_the_fake(rig, monkeypatch)
    _return_as(rig, NEW_PORT)

    result = rig.run(CYCLE, Step(say="on {port}", duration=0.05, arm=False))

    assert result.steps[1].say == f"on {NEW_PORT}"  # not the reader's stale name


def test_a_prompt_whose_board_is_absent_leaves_the_port_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True)
    _listings_from_the_fake(rig, monkeypatch)
    _return_as(rig, NEW_PORT, delay=1e9)

    result = rig.run(CYCLE, Step(say="on {port}", duration=0.05, arm=False))

    assert result.steps[1].say == "on {port}?"
    assert result.steps[1].lacked == ("port",)


@pytest.mark.parametrize("new_name", [None, A_NEW], ids=["same-name", "new-name"])
def test_a_pinned_board_that_came_back_is_confirmed_at_its_location_without_a_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, new_name: str | None
) -> None:
    rig = build(tmp_path, monkeypatch, detect_again=True)
    macs = _real_detection(rig, monkeypatch)  # A on channel 1, a same-chip board B on channel 2
    _listings_from_the_fake(rig, monkeypatch)
    flashes = _flashes(monkeypatch)
    rig.session.opts = replace(rig.session.opts, build=False)  # only flashes are seen
    old = rig.port
    react = rig.fake.react

    def reenumerate(request: bytes) -> bytes:
        out = react(request)
        if request == power_on(1) and new_name is not None:
            rig.fake.devices[1] = [ListedPort(new_name, 0x10C4, 0xEA60, "0001", "1-1.1")]
            macs.pop(old, None)
            macs[new_name] = A_MAC
        return out

    rig.fake.react = reenumerate  # type: ignore[method-assign]
    scans: list[str] = []
    real_wait_for = device.wait_for

    def counted_wait_for(*a: Any, **k: Any) -> Device:
        scans.append("wait_for")
        return real_wait_for(*a, **k)

    monkeypatch.setattr(device, "wait_for", counted_wait_for)
    probed: list[str] = []
    espflash = subprocess.run

    def spy_run(argv: list[str], *a: Any, **k: Any) -> Any:
        if argv[0] == "espflash":
            probed.append(argv[3])
        return espflash(argv, *a, **k)

    monkeypatch.setattr(subprocess, "run", spy_run)

    first = rig.run(CYCLE)  # A is detected (one scan), cut and pinned
    scans.clear()
    probed.clear()
    flashes.clear()
    second = rig.run(QUIET)

    here = new_name or old
    assert (first.verdict, second.verdict) == ("pass", "pass")
    assert (second.mac, second.port) == (A_MAC, here)
    assert scans == []  # no full scan for the board
    assert probed == [here]  # only A's own tty was asked; board B's was left alone
    assert [f[-1] for f in flashes] == [f"port={here}"]


# -- review round 7: a bridge board's location carries an interface suffix; a lost location --------

BRIDGE_LOCATION = "1-1.1:1.0"  # pyserial adds `:1.0` for usb-serial bridges (ttyUSB*)


def test_a_bridge_board_is_found_by_its_location_for_hooks_teardown_follow_and_flash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, detect_again=True, teardown=(("cleanup", "{port}"),))
    old = rig.port
    rig.fake.devices[1] = [ListedPort(old, 0x10C4, 0xEA60, "0001", BRIDGE_LOCATION)]
    macs = _real_detection(rig, monkeypatch)
    _listings_from_the_fake(rig, monkeypatch)
    flashes = _flashes(monkeypatch)
    rig.session.opts = replace(rig.session.opts, build=False)  # only flashes are seen
    react = rig.fake.react

    def reenumerate(request: bytes) -> bytes:
        out = react(request)
        if request == power_on(1):  # the board returns under a new name, on the same bridge port
            rig.fake.devices[1] = [ListedPort(A_NEW, 0x10C4, 0xEA60, "0001", BRIDGE_LOCATION)]
            macs.pop(old, None)
            macs[A_NEW] = A_MAC
        return out

    rig.fake.react = reenumerate  # type: ignore[method-assign]

    first = rig.run(HOOK_CYCLE)
    hooks = list(rig.commands.argvs)
    identity = rig.serial_kw[0]["identity"]
    followed = identity.follow()
    flashes.clear()
    second = rig.run(QUIET)

    assert first.verdict == "pass"
    assert hooks == [["hook", A_NEW], ["cleanup", A_NEW]]  # the hook and the teardown
    assert followed == A_NEW  # what the reader follows to
    assert (second.verdict, second.mac, second.port) == ("pass", A_MAC, A_NEW)
    assert [f[-1] for f in flashes] == [f"port={A_NEW}"]


def test_a_later_example_that_cannot_look_up_the_location_forgets_the_earlier_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True)
    _listings_from_the_fake(rig, monkeypatch)
    here = rig.port
    other = "/dev/cu.usbmodem7777"  # another board, now at the location the first example learned

    rig.run(OFF)  # learns the location of the board's channel
    # the board's tty is still listed, but with no USB location; another board holds its place
    rig.fake.devices[1] = [ListedPort(here, 0x303A, 0x1001, "AA", None)]
    rig.fake.devices[2] = [ListedPort(other, 0x303A, 0x1001, "BB", "1-1.1")]
    rig.commands.calls.clear()
    probe = Step(say="hook", run=("hook", "{port}"), duration=0.05, arm=False)

    rig.run(probe, OFF)  # the hook comes first; the cut then fails: no channel is known

    assert rig.commands.argvs == [["hook", here]]  # never the other board's tty


def test_a_board_found_by_its_mac_at_another_location_is_the_port_for_hooks_and_teardown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, detect_again=True, teardown=(("cleanup", "{port}"),))
    macs = _real_detection(rig, monkeypatch)
    old, new = "/dev/cu.usbserial-1", "/dev/cu.usbserial-9"
    react = rig.fake.react

    def move_a(request: bytes) -> bytes:
        out = react(request)
        if request == power_on(1):  # A comes back on another USB port; nothing is left at L1
            a = ListedPort(new, 0x10C4, 0xEA60, "0001", "1-1.3")
            rig.fake.devices[1], rig.fake.devices[3] = [], [a]
            macs.clear()
            macs.update({new: A_MAC})
        return out

    rig.fake.react = move_a  # type: ignore[method-assign]
    rig.run(CYCLE)
    # meanwhile another board is plugged in where A used to sit
    rig.fake.devices[1] = [ListedPort(old, 0x10C4, 0xEA60, "0002", "1-1.1")]
    macs[old] = B_MAC
    rig.commands.calls.clear()

    second = rig.run(Step(say="flash", run=("hook", "{port}"), arm=False))  # no hub step

    assert (second.mac, second.port) == (A_MAC, new)
    assert rig.commands.argvs == [["hook", new], ["cleanup", new]]  # never B's port at L1


def test_an_assigned_device_is_ignored_once_the_board_has_a_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, detect_again=True)
    macs = _real_detection(rig, monkeypatch)
    _listings_from_the_fake(rig, monkeypatch)
    flashes = _flashes(monkeypatch)
    rig.run(CYCLE)  # A: detected, cut; its location and MAC are learned
    # something outside hands the session board B's device, which sits on another channel
    rig.session.device = Device("/dev/cu.usbserial-2", "esp32s3", B_MAC)
    flashes.clear()

    result = rig.run(QUIET)

    assert macs["/dev/cu.usbserial-1"] == A_MAC
    assert (result.mac, result.port) == (A_MAC, "/dev/cu.usbserial-1")  # `confirm` decided


# -- review round 6 (hub review): one identity path from the flash to the teardown --------------

X_TTY = "/dev/cu.usbmodem2101"  # board A's tty at 1-1.1 before the flash
Y_TTY = "/dev/cu.usbmodem3202"  # board B's tty at 1-1.2 before the flash


def _two_boards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
    """A (undetected, `--port` X) at 1-1.1, B at 1-1.2 under Y; the teardown wants `{port}`."""
    rig = _undetected_rig(tmp_path, monkeypatch, X_TTY)
    rig.fake.devices[2] = [ListedPort(Y_TTY, 0x303A, 0x1001, "BB", "1-1.2")]
    rig.scenario = replace(rig.scenario, teardown=(("cleanup", "{port}"),))
    return rig


def _swap_names(rig: Rig) -> None:
    """The two boards re-enumerate and trade tty names: A is now Y, B is now X."""
    rig.fake.devices[1] = [ListedPort(Y_TTY, 0x303A, 0x1001, "AA", "1-1.1")]
    rig.fake.devices[2] = [ListedPort(X_TTY, 0x303A, 0x1001, "BB", "1-1.2")]


def _flash_then(
    monkeypatch: pytest.MonkeyPatch, action: Callable[[], None], ok: bool = True
) -> list[str | None]:
    """Every build/flash command runs `action` (the bench changing under it), then answers `ok`."""
    ports: list[str | None] = []

    def record(cmd: tuple[str, ...], repo: Path, **subst: str) -> bool:
        ports.append(subst.get("port"))
        action()
        return ok

    monkeypatch.setattr(runner, "_run", record)
    return ports


def _hub_switches(rig: Rig) -> list[bytes]:
    """The power and data frames sent to the hub (cmd 0x01 and 0x05), whichever channel."""
    return [q for q in rig.fake.requests if q[2] in (0x01, 0x05)]


def test_names_swapped_during_the_flash_do_not_move_the_hub_channel_of_a_known_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = _two_boards(tmp_path, monkeypatch)
    rig.session.resolver_for(rig.scenario.board).learn_location("1-1.1")
    _flash_then(monkeypatch, lambda: _swap_names(rig))

    result = rig.run(HOOK_CYCLE)

    assert {q[3] for q in _hub_switches(rig)} == {0x01}  # channel 1 only, never B's channel 2
    assert rig.commands.argvs == [["hook", Y_TTY], ["cleanup", Y_TTY]]
    assert result.port == Y_TTY


def test_a_cold_start_reads_the_boards_location_before_the_flash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = _two_boards(tmp_path, monkeypatch)  # no location learned yet
    flashed = _flash_then(monkeypatch, lambda: _swap_names(rig))

    result = rig.run(HOOK_CYCLE)

    assert flashed == [X_TTY]
    assert {q[3] for q in _hub_switches(rig)} == {0x01}
    assert rig.commands.argvs == [["hook", Y_TTY], ["cleanup", Y_TTY]]
    assert result.port == Y_TTY


def test_a_board_that_is_gone_after_the_flash_fails_the_example_and_touches_no_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = _two_boards(tmp_path, monkeypatch)
    rig.session.resolver_for(rig.scenario.board).learn_location("1-1.1")
    _flash_then(monkeypatch, lambda: rig.fake.devices.__setitem__(1, []))

    result = rig.run(HOOK_CYCLE)

    assert result.verdict == "fail"
    assert "did not return after flashing" in result.detail
    assert _hub_switches(rig) == []
    assert rig.commands.argvs == []  # the teardown's `{port}` is skipped, not B's tty
    assert "teardown command skipped" in result.detail


def test_a_failed_flash_sends_no_hub_frame(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _two_boards(tmp_path, monkeypatch)
    _flash_then(monkeypatch, lambda: None, ok=False)

    result = rig.run(HOOK_CYCLE)

    assert (result.verdict, result.detail) == ("fail", "flash failed")
    assert _hub_switches(rig) == []
    assert rig.fake.requests == []


def test_a_later_plain_example_gives_hook_prompt_and_teardown_the_port_at_the_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = _two_boards(tmp_path, monkeypatch)
    _flashes(monkeypatch)
    assert rig.run(CYCLE).verdict == "pass"  # learns A's location
    rig.fake.devices[1] = [ListedPort(NEW_PORT, 0x303A, 0x1001, "AA", "1-1.1")]
    rig.fake.devices[2] = [ListedPort(X_TTY, 0x303A, 0x1001, "BB", "1-1.2")]  # B has A's old name
    setattr(rig.lines, "current_port", X_TTY)  # noqa: B010  # the reader still names the old tty
    rig.commands.calls.clear()

    result = rig.run(replace(HOOK_WATCH, say="run on {port}"))

    assert rig.commands.argvs == [["hook", NEW_PORT], ["cleanup", NEW_PORT]]
    assert result.steps[0].say == f"run on {NEW_PORT}"
    assert "identity" in rig.serial_kw[-1]


# -- review round 6 (hub review): a board that never reconnects fails a short "on" window ---------

DATA_ON_SHORT = Step(say="on", data="on", duration=0.05, reject="PANIC", arm=False)
NO_RECONNECT = "the board did not reconnect within"


def test_a_board_that_never_reconnects_fails_a_window_shorter_than_the_grace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True)
    rig.lines.never_reconnects = True

    result = rig.run(DATA_OFF, DATA_ON_SHORT)

    assert result.verdict == "fail"
    assert result.detail.startswith("1/2 steps passed")
    assert not result.steps[1].ok
    assert not result.steps[1].error  # a board fault, not a bench error
    assert f"{NO_RECONNECT} {serial_lines.RESET_GRACE:g} s of the switch-on" in (
        result.steps[1].detail
    )


def test_a_board_that_never_reconnects_fails_a_sampled_window_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True)
    rig.lines.never_reconnects = True
    rig.fake.ma[1] = 60  # inside the bounds: only the missing board fails the window

    result = rig.run(DATA_OFF, replace(SAMPLED, data="on"))

    assert not result.steps[1].ok
    assert NO_RECONNECT in result.steps[1].detail


def test_a_board_that_reconnects_passes_the_same_short_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True)

    result = rig.run(DATA_OFF, DATA_ON_SHORT)

    assert result.verdict == "pass"
    assert result.detail == "2/2 steps passed"


def test_a_plain_window_and_an_off_window_are_not_asked_to_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True)
    rig.lines.connected = False  # never_reconnects would only flip it after a switch-on

    plain = rig.run(QUIET)
    off = rig.run(OFF)

    assert plain.verdict == "pass"
    assert off.verdict == "pass"


def test_an_operator_who_ended_the_window_is_not_blamed_for_the_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, native=True, yes=False)
    rig.lines.never_reconnects = True
    monkeypatch.setattr(ui, "enter_pressed", lambda: True)
    monkeypatch.setattr(runner.Session, "_ask_muted", lambda self, *a, **k: True)
    monkeypatch.setattr(runner.Session, "_ready_quietly", lambda self, *a, **k: None)
    attended = replace(DATA_ON_SHORT, attended=True, duration=5.0)

    result = rig.run(DATA_OFF, attended)

    assert "ended by operator" in result.steps[1].detail
    assert result.steps[1].ok


# -- review round 6 (hub review): the hub's own port is never a board ---------------------------

HUB_TTY = "/dev/cu.usbmodem-hub"


def test_the_hubs_own_port_is_refused_as_the_boards_port_and_nothing_is_flashed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = _undetected_rig(tmp_path, monkeypatch, HUB_TTY)
    rig.fake.devices[2] = [ListedPort(HUB_TTY, 0x1A86, 0xFE0C, "HUB", "1-1.2")]
    # outside a hub example the resolver has no lister: the hub check reads `comports` itself
    monkeypatch.setattr(list_ports, "comports", rig.fake.lister)
    flashes = _flashes(monkeypatch)

    result = rig.run(QUIET)

    assert result.verdict == "error"
    assert "SmartUSBHub" in result.detail
    assert flashes == []


# -- review round 7: a cached detected board is probed before its first hub location -----------


def _swap_boards(rig: Rig, macs: dict[str, str]) -> None:
    """A and B trade tty names; the MAC each port answers with moves along (A is now -2)."""
    rig.fake.devices[1] = [ListedPort("/dev/cu.usbserial-2", 0x10C4, 0xEA60, "0001", "1-1.1")]
    rig.fake.devices[2] = [ListedPort("/dev/cu.usbserial-1", 0x10C4, 0xEA60, "0002", "1-1.2")]
    macs.update({"/dev/cu.usbserial-2": A_MAC, "/dev/cu.usbserial-1": B_MAC})


def test_a_cached_detected_board_is_probed_again_before_its_first_hub_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, detect_again=True)
    macs = _real_detection(rig, monkeypatch)
    _listings_from_the_fake(rig, monkeypatch)
    rig.session.opts = replace(rig.session.opts, build=False)  # only flashes are seen
    flashes = _flashes(monkeypatch)

    first = rig.run(QUIET)  # A, plain: its device is cached
    _swap_boards(rig, macs)
    flashes.clear()
    second = rig.run(CYCLE)  # the first hub example

    assert first.mac == A_MAC
    assert [f[-1] for f in flashes] == ["port=/dev/cu.usbserial-2"]  # A's new tty, not B's
    assert {q[3] for q in _hub_switches(rig)} == {0x01}  # only A's channel
    assert second.mac == A_MAC
    assert second.verdict == "pass"


def test_a_never_probed_board_does_not_take_a_cached_device_into_its_first_hub_example(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # board "b" has no MAC of its own and never ran: board A's cached device must not stand in
    rig = build(tmp_path, monkeypatch, detect_again=True)
    macs = _real_detection(rig, monkeypatch)
    _listings_from_the_fake(rig, monkeypatch)
    rig.session.opts = replace(rig.session.opts, build=False)  # only flashes are seen
    flashes = _flashes(monkeypatch)

    first = rig.run(QUIET)  # A, plain: its device is cached
    _swap_boards(rig, macs)
    flashes.clear()
    rig.scenario = replace(rig.scenario, board=Board("b", "esp32s3", "B"))
    second = rig.run(CYCLE)

    flashed = flashes[-1][-1].removeprefix("port=")
    channel = next(ch for ch, ports in rig.fake.devices.items() if ports[0].device == flashed)
    assert first.mac == A_MAC
    assert second.mac == macs[flashed]  # the MAC reported is the flashed board's
    assert {q[3] for q in _hub_switches(rig)} == {1 << (channel - 1)}  # and so is the channel
    assert second.verdict == "pass"


def test_two_plain_examples_still_reuse_the_cache_after_a_swap_without_any_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = build(tmp_path, monkeypatch, detect_again=True)
    macs = _real_detection(rig, monkeypatch)
    _listings_from_the_fake(rig, monkeypatch)
    rig.session.opts = replace(rig.session.opts, build=False)  # only flashes are seen
    flashes = _flashes(monkeypatch)
    probed: list[str] = []
    espflash = subprocess.run

    def spy(argv: list[str], *a: Any, **k: Any) -> Any:
        probed.append(argv[0])
        return espflash(argv, *a, **k)

    monkeypatch.setattr(subprocess, "run", spy)

    rig.run(QUIET)
    probed.clear()
    _swap_boards(rig, macs)
    flashes.clear()
    second = rig.run(QUIET)

    assert probed == []  # the known non-hub limit: the cache is trusted
    assert second.verdict == "pass"
    assert [f[-1] for f in flashes] == ["port=/dev/cu.usbserial-1"]


# -- review round 7: the port is checked once more right before the flash ---------------------


def _checked_rig(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    port: str | None,
    *,
    usb_serial: str | None = "AA",
    usb_id: str | None = "303a:1001",
) -> tuple[Rig, list[tuple[str, ...]]]:
    rig = _undetected_rig(tmp_path, monkeypatch, port)
    board = replace(rig.scenario.board, usb_id=usb_id, usb_serial=usb_serial)
    rig.scenario = replace(rig.scenario, board=board)
    monkeypatch.setattr(list_ports, "comports", rig.fake.lister)
    real_exists = os.path.exists
    monkeypatch.setattr(
        os.path, "exists", lambda p: True if str(p).startswith("/dev/cu.") else real_exists(p)
    )
    return rig, _flashes(monkeypatch)


@pytest.mark.parametrize(
    ("vid", "pid", "serial", "expected"),
    [(0x303A, 0x1001, "BB", "BB"), (0x10C4, 0xEA60, "AA", "303a:1001")],
    ids=["wrong-serial", "wrong-vid-pid"],
)
def test_a_port_that_does_not_carry_the_boards_usb_identity_is_not_flashed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    vid: int,
    pid: int,
    serial: str,
    expected: str,
) -> None:
    rig, flashes = _checked_rig(tmp_path, monkeypatch, X_TTY)
    rig.fake.devices[1] = [ListedPort(X_TTY, vid, pid, serial, "1-1.1")]

    result = rig.run(QUIET)

    assert result.verdict == "error"
    assert expected in result.detail
    assert flashes == []


def test_an_unlisted_port_of_a_board_with_a_usb_id_is_not_flashed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, flashes = _checked_rig(tmp_path, monkeypatch, "/dev/cu.not-listed")

    result = rig.run(QUIET)

    assert result.verdict == "error"
    assert flashes == []


@pytest.mark.parametrize("with_usb_id", [False, True], ids=["no-usb-id", "usb-id"])
def test_a_cached_port_that_became_the_hubs_own_is_not_flashed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_usb_id: bool
) -> None:
    rig, flashes = _checked_rig(
        tmp_path,
        monkeypatch,
        X_TTY,
        usb_id="303a:1001" if with_usb_id else None,
        usb_serial="AA" if with_usb_id else None,
    )

    first = rig.run(QUIET)
    rig.fake.devices[1] = [ListedPort(X_TTY, 0x1A86, 0xFE0C, "HUB", "1-1.1")]  # the real listing
    flashes.clear()
    second = rig.run(QUIET)

    assert first.verdict == "pass"
    assert second.verdict == "error"
    assert "SmartUSBHub" in second.detail
    assert flashes == []


def test_a_listing_failure_in_teardown_skips_that_command_and_keeps_the_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # review round 9: the port lookup of a teardown command must not lose the result row
    rig = build(tmp_path, monkeypatch, native=True, teardown=(("cleanup", "{port}"), ("tidy",)))
    _return_as(rig, NEW_PORT)
    real_teardown = runner.Session._teardown

    def boom() -> list[ListedPort]:
        raise OSError("udev went away")

    def teardown(self: runner.Session, scenario: Scenario, *a: Any) -> None:
        self._resolvers[scenario.board.key].lister = boom  # the listing fails from now on
        real_teardown(self, scenario, *a)

    monkeypatch.setattr(runner.Session, "_teardown", teardown)

    result = rig.run(CYCLE)

    assert result.verdict == "pass"
    assert rig.commands.argvs == [["tidy"]]  # the port-free command still runs
    assert "could not be looked up" in result.teardown[0].error
    (row,) = _rows(tmp_path)  # and the result is recorded
    assert row["verdict"] == "pass"


def test_a_teardown_that_raises_still_leaves_the_result_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `_teardown` is built not to raise; if a bug makes it, the row is still written
    rig = build(tmp_path, monkeypatch)

    def broken(self: runner.Session, *a: Any) -> None:
        raise RuntimeError("a bug in teardown")

    monkeypatch.setattr(runner.Session, "_teardown", broken)

    result = rig.run(QUIET)

    assert result.verdict == "pass"
    (row,) = _rows(tmp_path)
    assert "teardown failed: RuntimeError: a bug in teardown" in str(row["detail"])


@pytest.mark.parametrize("hub", [False, True], ids=["wrong-serial", "now-the-hub"])
def test_a_refused_port_never_reaches_a_teardown_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hub: bool
) -> None:
    # review round 8: the result names a port only once the pre-flash check accepted it
    rig, flashes = _checked_rig(tmp_path, monkeypatch, X_TTY)
    rig.scenario = replace(rig.scenario, teardown=(("cleanup", "{port}"), ("tidy",)))
    if hub:
        assert rig.run(QUIET).verdict == "pass"  # cached, then the hub takes the name
        rig.commands.calls.clear()
        flashes.clear()
        rig.fake.devices[1] = [ListedPort(X_TTY, 0x1A86, 0xFE0C, "HUB", "1-1.1")]
    else:
        rig.fake.devices[1] = [ListedPort(X_TTY, 0x303A, 0x1001, "BB", "1-1.1")]

    result = rig.run(QUIET)

    assert result.verdict == "error"
    assert flashes == []
    assert result.port is None
    assert rig.commands.argvs == [["tidy"]]  # the port-free command still runs


def test_a_listed_port_with_the_boards_usb_identity_is_flashed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig, flashes = _checked_rig(tmp_path, monkeypatch, X_TTY)

    result = rig.run(QUIET)

    assert result.verdict == "pass"
    assert [f[-1] for f in flashes] == [f"port={X_TTY}"]
