"""The `power` and `data` step modifiers: one example's use of the SmartUSBHub.

A `HubSteps` lives for one example. It finds the board's channel once (USB location, then the
channel map), opens the hub on the first hub step, remembers every channel it touched, and puts
them all back on in `restore`, which never raises.
"""

from __future__ import annotations

import contextlib
import csv
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
from pathlib import Path
from types import TracebackType
from typing import Any, Protocol

from serial.tools import list_ports

from . import device, ui
from .config import ConfigError, Step
from .hub import ATTEMPTS, READ_TIMEOUT, HubError, Sample, SmartUSBHub, find_port, port_serial
from .identity import Resolver
from .steps import StepResult

MIN_SAMPLES = 5  # fewer readings than this cannot judge a window
_JOIN_MARGIN_S = 1.0
# the worst lock hold of one `sample_once`: a current and a voltage request, each retried
_JOIN_S = 2 * READ_TIMEOUT * ATTEMPTS + _JOIN_MARGIN_S


class OutageAware(Protocol):
    def set_expected_outage(self, on: bool, *, drain: bool = True) -> None: ...

    def drain(self) -> None: ...


class CurrentSampler:
    """Polls a channel's current on a thread for the length of a `with` block.

    `__exit__` stops and joins the thread (bounded) and never raises; a hub failure ends the
    loop and stays in `error` for `judge_current`.
    """

    def __init__(self, hub: SmartUSBHub, ch: int) -> None:
        self.hub = hub
        self.ch = ch
        self.clock = hub.now  # the clock `Sample.t` uses: no second one
        self.warning: str | None = None  # set when the thread outlived the join
        self.samples: list[Sample] = []
        self.error: HubError | None = None
        self.started = 0.0
        self.ended = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> CurrentSampler:
        self._stop = threading.Event()
        self.started = self.clock()
        thread = threading.Thread(
            target=self._loop, args=(self._stop,), name="current-sampler", daemon=True
        )
        self._thread = thread
        thread.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        try:  # a Ctrl-C during the join still propagates; `ended` is set either way
            if thread is not None:
                thread.join(_JOIN_S)
                if thread.is_alive():
                    self.warning = f"current sampler still running after {_JOIN_S:g} s"
        finally:
            self.ended = self.clock()

    def _loop(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.samples.append(self.hub.sample_once(self.ch, len(self.samples) + 1))
            except HubError as e:
                self.error = e
                return
            except Exception as e:  # a sampler bug must end the window, not the thread silently
                self.error = HubError(f"{type(e).__name__}: {e}")
                return


def _num(value: float) -> str:
    return f"{value:g}"


def judge_current(res: StepResult, step: Step, sampler: CurrentSampler) -> StepResult:
    """Fold the sampled current into the step's serial verdict (`step.current` is set)."""
    bounds = step.current
    samples = list(sampler.samples)
    n = len(samples)
    amps = [s.current_ma for s in samples]
    mean = round(sum(amps) / n, 1) if n else None  # judged as printed
    summary: dict[str, Any] = {
        "mean_ma": mean,
        "min_ma": min(amps) if amps else None,
        "max_ma": max(amps) if amps else None,
        "samples": n,
    }
    hub = {**(res.hub or {}), "current": summary}
    ok, error, detail = res.ok, False, res.detail

    def add(text: str) -> str:
        return f"{detail}; {text}" if detail else text

    if sampler.error is not None:
        if res.ok:
            ok, error, detail = False, True, f"hub: {sampler.error}"
        else:
            detail = add(f"hub: {sampler.error}")
    elif n < MIN_SAMPLES:
        note = f"current: only {n} samples in {max(sampler.ended - sampler.started, 0.0):.1f} s"
        if res.ok:
            ok, error, detail = False, True, note
        else:
            detail = add(note)
    elif res.ok:
        assert mean is not None and bounds is not None
        problems: list[str] = []
        if bounds.min_ma is not None and mean < bounds.min_ma:
            problems.append(f"current mean {mean:.1f} mA below min_ma {_num(bounds.min_ma)}")
        if bounds.max_ma is not None and mean > bounds.max_ma:
            problems.append(f"current mean {mean:.1f} mA above max_ma {_num(bounds.max_ma)}")
        if bounds.peak_ma is not None and max(amps) > bounds.peak_ma:
            problems.append(f"current peak {max(amps)} mA above peak_ma {_num(bounds.peak_ma)}")
        if problems:
            ok, detail = False, "; ".join(problems)
    else:
        assert mean is not None
        detail = add(f"current mean {mean:.1f} mA")
    if sampler.warning:
        detail = add(sampler.warning)
    return replace(
        res,
        ok=ok,
        error=error or res.error,
        detail=detail,
        optional=step.optional and not ok,
        hub=hub,
    )


def write_current_csv(path: Path, samples: Sequence[Sample], t0: float) -> str | None:
    """Write the samples as CSV; a warning text when the file cannot be written."""
    try:
        with path.open("w", encoding="utf-8", newline="") as f:
            out = csv.writer(f)
            out.writerow(["t_s", "current_ma", "voltage_mv"])
            for s in samples:
                voltage = "" if s.voltage_mv is None else s.voltage_mv
                out.writerow([f"{s.t - t0:.3f}", s.current_ma, voltage])
    except OSError as e:
        return f"current csv not written: {e}"
    return None


def _drain(lines: OutageAware) -> None:
    """Drop the queued lines before a power-on; a failure is reported, never raised."""
    try:
        lines.drain()
    except Exception as e:  # the switch matters more than the queue
        ui.warn(f"hub: could not drop the queued serial lines ({e}); old lines may be judged")


class HubSteps:
    def __init__(
        self,
        port: str,
        *,
        map_path: Path | None = None,
        lister: Callable[[], Iterable[Any]] | None = None,
        opener: Callable[[str], SmartUSBHub] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        sampler: Callable[[SmartUSBHub, int], CurrentSampler] | None = None,
    ) -> None:
        self.port = port
        self.sampler_factory = sampler or CurrentSampler
        self.map_path = map_path
        # `None` reads `list_ports.comports` per call, so a replaced one is seen (lore)
        self.lister: Callable[[], Iterable[Any]] = lister or (lambda: list_ports.comports())
        self.opener = opener
        self.sleep = sleep
        self.touched: set[int] = set()
        # The board's resolver, set by the runner: told before every switch (`unconfirm`).
        self.identity: Resolver | None = None
        self.last_record: dict[str, Any] | None = None
        self._location: str | None = None
        self._located = False
        self._channel: int | None = None
        self._hub: SmartUSBHub | None = None
        self._left_off: set[int] = set()  # channels a step left cut
        self.cuts: set[str] = set()  # "power" / "data" cuts of the board's channel

    @property
    def location(self) -> str | None:
        """The board's USB location, read once; the runner reads it before the flash."""
        if not self._located:
            self._location = device.location_of(self.port, self.lister)
            self._located = True
        return self._location

    def channel(self) -> int:
        """The hub channel feeding the board; `HubError` with a one-line reason otherwise."""
        if self._channel is not None:
            return self._channel
        # Imported here: hub_map -> status -> remote -> runner would be a cycle at import time.
        from . import hub_map

        hub_port = find_port(lister=self.lister)
        path = self.map_path or hub_map.default_path()
        try:
            loaded = hub_map.load(path)
        except ConfigError as e:
            raise HubError(str(e)) from e
        if loaded is None:
            raise HubError(f"no hub map at {path}; run `hub map`")
        hub_map.check_serial(loaded, port_serial(hub_port, self.lister))
        channel = hub_map.channel_for(loaded, self.location)
        if channel is None:
            where = self.location or "no USB location"
            raise HubError(f"{self.port} ({where}) is on no hub channel")
        self._channel = channel
        return channel

    def _open(self) -> SmartUSBHub:
        if self._hub is None:
            hub_port = find_port(lister=self.lister)
            self._hub = (self.opener or SmartUSBHub)(hub_port)
        return self._hub

    @property
    def hub(self) -> SmartUSBHub:
        """The open hub (after `apply` or `open_channel`)."""
        if self._hub is None:
            raise HubError("the hub is not open")
        return self._hub

    def new_sampler(self) -> CurrentSampler:
        """A sampler for the board's channel on the open hub."""
        return self.sampler_factory(self.hub, self.channel())

    def open_channel(self, step: Step) -> dict[str, Any]:
        """For a step that reads the hub but switches nothing: find the channel, open the hub."""
        record: dict[str, Any] = {"channel": None, "power": None, "data": None}
        self.last_record = record
        record["channel"] = self.channel()
        self._open()
        return record

    def apply(self, step: Step, lines: OutageAware) -> dict[str, Any]:
        """Do the step's `power` or `data` action; `HubError` on failure.

        The record (`last_record`) is set before anything can fail.
        """
        record: dict[str, Any] = {"channel": None, "power": step.power, "data": step.data}
        self.last_record = record
        ch = self.channel()
        record["channel"] = ch
        hub = self._open()
        self.touched.add(ch)
        if self.identity is not None:
            self.identity.unconfirm()  # before the switch: the old tty may not be the board's
        before = set(self.cuts)
        try:
            if step.power == "off":
                lines.set_expected_outage(True)
                hub.set_power(ch, False)
                self._left_off.add(ch)
                self.cuts.add("power")
            elif step.power == "on":
                _drain(lines)
                hub.set_power(ch, True)
                self._left_off.discard(ch)
                self.cuts.discard("power")
                self._end_outage(lines)
            elif step.power == "cycle":
                lines.set_expected_outage(True)
                hub.cycle(ch, step.power_off_s, sleep=self.sleep, before_on=lambda: _drain(lines))
                self.cuts.discard("power")
                self._end_outage(lines)
            elif step.data == "off":
                lines.set_expected_outage(True)
                hub.set_data(ch, False)
                self._left_off.add(ch)
                self.cuts.add("data")
            elif step.data == "on":
                _drain(lines)
                hub.set_data(ch, True)
                self._left_off.discard(ch)
                self.cuts.discard("data")
                self._end_outage(lines)
        except HubError:
            self.cuts = before
            # the switch may or may not have happened: lines queued so far prove nothing
            lines.set_expected_outage(bool(before), drain=False)
            _drain(lines)
            raise
        return record

    def _end_outage(self, lines: OutageAware) -> None:
        """End the expected outage unless a power or data cut remains."""
        lines.set_expected_outage(bool(self.cuts), drain=False)

    def restore(self) -> list[str]:
        """Power and data back on for every touched channel, then close; never raises."""
        warnings: list[str] = []
        hub = self._hub
        try:
            if hub is not None:
                for ch in sorted(self.touched):
                    failed = False
                    for what, switch in (("power", hub.set_power), ("data", hub.set_data)):
                        try:
                            switch(ch, True)
                        except Exception as e:  # keep restoring the rest
                            failed = True
                            warnings.append(f"channel {ch}: {what} could not be restored ({e})")
                    if not failed and ch in self._left_off:
                        ui.info(f"restored channel {ch}")
        finally:  # also on Ctrl-C: the port must not stay locked
            self._left_off.clear()
            self.cuts.clear()
            self.close()
        return warnings

    def close(self) -> None:
        hub, self._hub = self._hub, None
        if hub is not None:
            with contextlib.suppress(Exception):
                hub.close()
