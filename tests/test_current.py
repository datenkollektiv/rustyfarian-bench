"""The `current` step modifier's moving parts: the sampler, its verdict and the CSV.

The sampler loop is driven synchronously (`_loop(stop)` with a stop event a FakeHub hook sets
after N reads), so no assertion depends on thread timing. Two tests start the real thread.
"""

from __future__ import annotations

import csv
import threading
import time
from collections.abc import Iterator, Sequence
from pathlib import Path

import pytest

from rustyfarian_bench.config import CurrentBounds, Step
from rustyfarian_bench.hub import HubError, Sample, SmartUSBHub
from rustyfarian_bench.hubsteps import MIN_SAMPLES, CurrentSampler, judge_current, write_current_csv
from rustyfarian_bench.steps import StepResult

from .fakes import FakeHub, forbid_real_serial, leaked_threads


@pytest.fixture(autouse=True)
def _no_real_serial(monkeypatch: pytest.MonkeyPatch) -> None:
    forbid_real_serial(monkeypatch)


@pytest.fixture(autouse=True)
def _no_leaked_sampler_threads() -> Iterator[None]:
    before = set(threading.enumerate())
    yield
    assert leaked_threads(before) == []


@pytest.fixture
def fake() -> FakeHub:
    return FakeHub()


def sampler_for(fake: FakeHub, ch: int = 1) -> CurrentSampler:
    hub = SmartUSBHub("/dev/cu.usbmodem-hub", opener=fake.opener, clock=fake.clock)
    return CurrentSampler(hub, ch)


def stop_after(fake: FakeHub, sampler: CurrentSampler, n: int) -> threading.Event:
    """A stop event that is set while the n-th reading is taken."""
    stop = threading.Event()

    def hook() -> None:
        if len(sampler.samples) + 1 >= n:
            stop.set()

    fake.on_current_read = hook
    return stop


# -- the loop, synchronously --------------------------------------------------------------------


def test_the_loop_samples_until_stop_is_set(fake: FakeHub) -> None:
    fake.ma[1] = 87
    s = sampler_for(fake)

    s._loop(stop_after(fake, s, 6))

    assert [x.current_ma for x in s.samples] == [87] * 6
    assert s.error is None
    times = [x.t for x in s.samples]
    assert times == sorted(times)
    assert len(set(times)) == 6  # the fake clock moves with every request


def test_the_loop_with_stop_already_set_takes_no_sample(fake: FakeHub) -> None:
    s = sampler_for(fake)
    stop = threading.Event()
    stop.set()

    s._loop(stop)

    assert s.samples == []
    assert s.error is None
    assert fake.requests == []


def test_the_loop_reads_the_voltage_now_and_then(fake: FakeHub) -> None:
    fake.ma[1], fake.mv[1] = 70, 4818
    s = sampler_for(fake)

    s._loop(stop_after(fake, s, 25))

    voltages = [x.voltage_mv for x in s.samples if x.voltage_mv is not None]
    assert 2 <= len(voltages) <= 3
    assert set(voltages) == {4818}


def test_the_loop_follows_the_profile_of_the_clock(fake: FakeHub) -> None:
    start = fake.clock()
    fake.ma_profile[1] = lambda t: 500 if start + 0.3 <= t < start + 0.4 else 60
    s = sampler_for(fake)

    s._loop(stop_after(fake, s, 40))

    amps = [x.current_ma for x in s.samples]
    assert max(amps) == 500
    assert amps[0] == 60
    assert amps.count(500) < len(amps) / 2


def test_a_scripted_error_ends_the_loop_with_a_hub_error(fake: FakeHub) -> None:
    fake.ma_script[1] = [50, 60, OSError("unplugged")]
    s = sampler_for(fake)

    s._loop(stop_after(fake, s, 99))

    assert [x.current_ma for x in s.samples] == [50, 60]
    assert isinstance(s.error, HubError)
    assert "unplugged" in str(s.error)


def test_a_silent_hub_ends_the_loop_with_a_timeout(fake: FakeHub) -> None:
    fake.silent = True
    s = sampler_for(fake)

    s._loop(stop_after(fake, s, 99))

    assert s.samples == []
    assert isinstance(s.error, HubError)
    assert "did not answer" in str(s.error)


def test_the_script_comes_before_the_profile(fake: FakeHub) -> None:
    fake.ma_script[1] = [11, 12]
    fake.ma_profile[1] = lambda t: 99
    s = sampler_for(fake)

    s._loop(stop_after(fake, s, 4))

    assert [x.current_ma for x in s.samples] == [11, 12, 99, 99]


# -- the real thread ----------------------------------------------------------------------------


def test_the_thread_starts_samples_and_is_joined_on_exit(fake: FakeHub) -> None:
    fake.ma[1] = 42
    got_one = threading.Event()
    fake.on_current_read = got_one.set
    before = set(threading.enumerate())

    with sampler_for(fake) as s:
        assert got_one.wait(5.0)
        started = [t for t in threading.enumerate() if t not in before]
        assert len(started) == 1
        assert started[0].daemon

    assert leaked_threads(before) == []
    assert s.samples
    assert all(x.current_ma == 42 for x in s.samples)
    assert s.error is None
    assert s.ended >= s.started


def test_an_error_in_the_thread_surfaces_in_error_and_exit_never_raises(fake: FakeHub) -> None:
    fake.ma_script[1] = [OSError("cable pulled")]
    s = sampler_for(fake)

    with s:
        deadline = time.monotonic() + 5.0
        while s.error is None and time.monotonic() < deadline:
            time.sleep(0.005)

    assert isinstance(s.error, HubError)
    assert "cable pulled" in str(s.error)


def test_exit_does_not_swallow_the_bodys_exception(fake: FakeHub) -> None:
    with pytest.raises(KeyError), sampler_for(fake):
        raise KeyError("body")


# -- judging ------------------------------------------------------------------------------------


def judged(
    currents: Sequence[int],
    bounds: CurrentBounds | None = None,
    *,
    ok: bool = True,
    detail: str = "watched",
    optional: bool = False,
    error: HubError | None = None,
    hub: dict[str, object] | None = None,
    span: float = 5.0,
) -> StepResult:
    fake = FakeHub()
    s = sampler_for(fake)
    s.samples = [Sample(float(i), c, None) for i, c in enumerate(currents)]
    s.error = error
    s.started, s.ended = 100.0, 100.0 + span
    step = Step(say="draw", duration=5.0, optional=optional, current=bounds or CurrentBounds())
    res = StepResult("draw", ok, detail, optional=optional, hub=hub)
    return judge_current(res, step, s)


LOW = [80, 90, 85, 90, 92]  # mean 87.4
HIGH = [180, 190, 185, 190, 192]  # mean 187.4
SPIKE = [100, 100, 100, 100, 312]  # mean 142.4, peak 312


@pytest.mark.parametrize(
    ("currents", "bounds", "expected"),
    [
        (LOW, CurrentBounds(min_ma=100), "current mean 87.4 mA below min_ma 100"),
        (HIGH, CurrentBounds(max_ma=150), "current mean 187.4 mA above max_ma 150"),
        (SPIKE, CurrentBounds(peak_ma=250), "current peak 312 mA above peak_ma 250"),
        (
            SPIKE,
            CurrentBounds(min_ma=200, peak_ma=250),
            "current mean 142.4 mA below min_ma 200; current peak 312 mA above peak_ma 250",
        ),
    ],
    ids=["below-min", "above-max", "peak-spike", "two-violations"],
)
def test_a_violation_fails_the_step_without_making_it_an_error(
    currents: list[int], bounds: CurrentBounds, expected: str
) -> None:
    res = judged(currents, bounds)

    assert not res.ok
    assert not res.error
    assert expected in res.detail


@pytest.mark.parametrize(
    ("currents", "bounds"),
    [
        (LOW, CurrentBounds(min_ma=60, max_ma=120, peak_ma=100)),
        ([100] * 5, CurrentBounds(min_ma=100)),  # the mean may equal the bound
        ([100] * 5, CurrentBounds(max_ma=100)),
        ([100, 100, 100, 100, 250], CurrentBounds(peak_ma=250)),
        (LOW, CurrentBounds()),
    ],
    ids=["within", "mean-at-min", "mean-at-max", "peak-at-peak", "no-bounds"],
)
def test_within_the_bounds_the_step_passes(currents: list[int], bounds: CurrentBounds) -> None:
    res = judged(currents, bounds, detail="watched")

    assert res.ok
    assert not res.error
    assert not res.failed


def test_a_spike_does_not_move_the_mean_check() -> None:
    res = judged(SPIKE, CurrentBounds(min_ma=100, max_ma=150))

    assert res.ok


@pytest.mark.parametrize("count", [0, 1, 4])
def test_too_few_samples_are_an_error(count: int) -> None:
    res = judged(LOW[:count], CurrentBounds(min_ma=1))

    assert not res.ok
    assert res.error
    assert f"current: only {count} samples in " in res.detail


def test_the_few_samples_message_names_the_window() -> None:
    res = judged(LOW[:3], CurrentBounds(min_ma=60), span=2.5)

    assert "current: only 3 samples in 2.5 s" in res.detail


def test_exactly_the_minimum_of_samples_is_judged() -> None:
    assert MIN_SAMPLES == 5

    res = judged(LOW[:MIN_SAMPLES], CurrentBounds(min_ma=100))

    assert not res.ok
    assert not res.error
    assert "below min_ma" in res.detail


def test_a_failed_step_with_too_few_samples_keeps_its_own_fail() -> None:
    res = judged(LOW[:3], CurrentBounds(min_ma=60), ok=False, detail="no match for boot")

    assert not res.ok
    assert not res.error
    assert res.detail.startswith("no match for boot")
    assert "; current: only 3 samples in " in res.detail


def test_a_hub_error_is_a_bench_error() -> None:
    res = judged(LOW[:2], CurrentBounds(min_ma=60), error=HubError("the hub did not answer"))

    assert not res.ok
    assert res.error
    assert "hub: the hub did not answer" in res.detail


def test_a_hub_error_after_a_failed_serial_judgement_keeps_the_fail() -> None:
    res = judged(LOW, CurrentBounds(min_ma=60), ok=False, detail="no match", error=HubError("gone"))

    assert not res.ok
    assert not res.error
    assert res.detail == "no match; hub: gone"


@pytest.mark.parametrize("currents", [LOW, [100] * 5], ids=["low", "steady"])
def test_a_failed_serial_step_keeps_its_fail_and_reports_the_mean(currents: list[int]) -> None:
    res = judged(currents, CurrentBounds(min_ma=60), ok=False, detail="no match for boot")

    assert not res.ok
    assert not res.error
    assert res.detail.startswith("no match for boot")
    mean = round(sum(currents) / len(currents), 1)
    assert f"; current mean {mean} mA" in res.detail


@pytest.mark.parametrize("optional", [True, False])
def test_optional_marks_only_a_failed_current_step(optional: bool) -> None:
    res = judged(LOW, CurrentBounds(min_ma=100), optional=optional)

    assert not res.ok
    assert res.optional is optional
    assert res.failed is (not optional)


def test_a_passing_optional_step_is_not_optional() -> None:
    res = judged(LOW, CurrentBounds(min_ma=60), optional=True)

    assert res.ok
    assert not res.optional


def test_the_hub_block_carries_the_current_summary() -> None:
    base = {"channel": 1, "power": None, "data": None}

    res = judged(LOW, CurrentBounds(min_ma=60), hub=dict(base))

    assert res.hub == {
        **base,
        "current": {"mean_ma": 87.4, "min_ma": 80, "max_ma": 92, "samples": 5},
    }


def test_the_mean_is_rounded_to_one_decimal() -> None:
    res = judged([100, 100, 101, 100, 100, 100, 100], CurrentBounds(min_ma=60))

    assert res.hub is not None
    assert res.hub["current"]["mean_ma"] == 100.1


def test_the_hub_block_on_an_error_has_the_samples_so_far() -> None:
    res = judged([50, 70], CurrentBounds(min_ma=40), error=HubError("gone"))

    assert res.hub is not None
    assert res.hub["current"] == {"mean_ma": 60.0, "min_ma": 50, "max_ma": 70, "samples": 2}


def test_the_hub_block_without_samples_has_no_numbers() -> None:
    res = judged([], CurrentBounds(min_ma=40), error=HubError("gone"))

    assert res.hub is not None
    assert res.hub["current"] == {"mean_ma": None, "min_ma": None, "max_ma": None, "samples": 0}


# -- the CSV ------------------------------------------------------------------------------------


def test_the_csv_has_the_header_and_one_row_per_sample(tmp_path: Path) -> None:
    path = tmp_path / "run.current3.csv"
    samples = [Sample(10.0004, 31, None), Sample(10.5, 142, 4818), Sample(11.25, 90, None)]

    warning = write_current_csv(path, samples, 10.0)

    assert warning is None
    text = path.read_bytes().decode()
    assert "\r\r" not in text  # `newline=""`: the csv module's line ending is not doubled
    assert text.splitlines() == [
        "t_s,current_ma,voltage_mv",
        "0.000,31,",
        "0.500,142,4818",
        "1.250,90,",
    ]
    with path.open(newline="") as f:
        assert list(csv.reader(f))[1] == ["0.000", "31", ""]


def test_the_csv_of_no_samples_is_the_header(tmp_path: Path) -> None:
    path = tmp_path / "empty.csv"

    assert write_current_csv(path, [], 0.0) is None
    assert path.read_bytes().decode().splitlines() == ["t_s,current_ma,voltage_mv"]


def test_a_csv_that_cannot_be_written_is_a_warning(tmp_path: Path) -> None:
    path = tmp_path / "missing-dir" / "x.csv"

    warning = write_current_csv(path, [Sample(0.0, 40, None)], 0.0)

    assert isinstance(warning, str)
    assert warning
    assert not path.exists()


def test_writing_the_csv_again_overwrites_it(tmp_path: Path) -> None:
    path = tmp_path / "again.csv"
    write_current_csv(path, [Sample(0.0, 40, None), Sample(1.0, 41, None)], 0.0)

    write_current_csv(path, [Sample(0.0, 99, None)], 0.0)

    assert path.read_bytes().decode().splitlines() == ["t_s,current_ma,voltage_mv", "0.000,99,"]


def test_a_non_hub_error_in_the_loop_is_kept_as_a_hub_error(fake: FakeHub) -> None:
    s = sampler_for(fake)

    def boom(ch: int, n: int) -> Sample:
        raise RuntimeError("odd")

    s.hub.sample_once = boom  # type: ignore[method-assign]
    s._loop(threading.Event())

    assert isinstance(s.error, HubError)
    assert "odd" in str(s.error)


class InterruptedJoin(threading.Thread):
    def join(self, timeout: float | None = None) -> None:
        raise KeyboardInterrupt


def test_ctrl_c_during_the_join_propagates_and_ended_is_set(fake: FakeHub) -> None:
    s = sampler_for(fake)
    s._thread = InterruptedJoin()
    fake.clock_now = 250.0

    with pytest.raises(KeyboardInterrupt):
        s.__exit__(None, None, None)

    assert s.ended == 250.0


def test_the_sampler_stamps_from_the_hubs_clock(fake: FakeHub) -> None:
    hub = SmartUSBHub("/dev/cu.usbmodem-hub", opener=fake.opener, clock=fake.clock)
    got_one = threading.Event()
    fake.on_current_read = got_one.set

    with CurrentSampler(hub, 1) as s:
        assert got_one.wait(5.0)

    assert 100.0 <= s.started < 1000.0  # the fake clock, not time.monotonic()
    assert s.ended >= s.started
    assert s.ended < 1000.0


def test_a_rounded_mean_is_what_the_bound_is_compared_with() -> None:
    near = [60] * 24 + [59]  # mean 59.96, shown as 60.0

    assert judged(near, CurrentBounds(min_ma=60)).ok


def test_a_mean_that_rounds_below_the_bound_still_fails() -> None:
    below = [60] * 47 + [59] * 3  # mean 59.94, shown as 59.9

    res = judged(below, CurrentBounds(min_ma=60))

    assert not res.ok
    assert "current mean 59.9 mA below min_ma 60" in res.detail


def test_a_sampler_warning_is_added_to_the_detail() -> None:
    fake = FakeHub()
    s = sampler_for(fake)
    s.samples = [Sample(float(i), 80, None) for i in range(5)]
    s.warning = "current sampler still running after 3 s"
    step = Step(say="draw", duration=5.0, current=CurrentBounds(min_ma=60))

    res = judge_current(StepResult("draw", True, "watched"), step, s)

    assert res.ok
    assert "current sampler still running after 3 s" in res.detail


class StuckThread(threading.Thread):
    def join(self, timeout: float | None = None) -> None:
        return None

    def is_alive(self) -> bool:
        return True


def test_a_thread_alive_after_the_join_is_a_warning_not_an_error(fake: FakeHub) -> None:
    s = sampler_for(fake)
    s._thread = StuckThread()

    s.__exit__(None, None, None)

    assert s.warning is not None
    assert "still running" in s.warning


def test_a_thread_that_ends_leaves_no_warning(fake: FakeHub) -> None:
    got_one = threading.Event()
    fake.on_current_read = got_one.set

    with sampler_for(fake) as s:
        assert got_one.wait(5.0)

    assert s.warning is None
