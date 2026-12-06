"""Shared fakes: a queued line source and a scripted serial port, no board needed."""

from __future__ import annotations

import hashlib
import os
import signal
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType, TracebackType
from typing import IO, TYPE_CHECKING, NoReturn

import pytest

from rustyfarian_bench import probe_lines
from rustyfarian_bench.hub import SmartUSBHub
from rustyfarian_bench.hubsteps import CurrentSampler

if TYPE_CHECKING:  # the module is new: tests that never run a command need not import it
    from rustyfarian_bench.commands import CommandRecord

_real_sleep = time.sleep

# Event names in the order they happened; shared by the fakes of one test.
Timeline = list[str]


# One item per read(): bytes are returned, an exception is raised, a callable is a side
# effect (e.g. unplugging the port) after which the read returns b"".
@dataclass(frozen=True)
class Buffered:
    """Bytes the serial driver already holds: read like any bytes, dropped by
    `reset_input_buffer()` while they are the next thing to read."""

    data: bytes


ScriptItem = bytes | Buffered | BaseException | Callable[[], None]


class FakeLines:
    """Lines already queued, then silence; stands in for SerialLines."""

    lost_text = "serial connection lost"  # what a step says when link_lost_since() is True

    def __init__(self, *lines: str, echo: bool = True):
        self.queue = deque(lines)
        self.drained = 0
        self.echo = echo
        self.lost = False  # what link_lost_since() reports
        self.lost_since_args: list[float] = []
        self.on_get: Callable[[], None] | None = None  # called at the start of every get()
        self.exited = 0

    def get(self, timeout: float) -> str | None:
        if self.on_get:
            self.on_get()
        return self.queue.popleft() if self.queue else None

    def drain(self) -> None:
        self.drained += 1
        self.queue.clear()

    def link_lost_since(self, t0: float) -> bool:
        self.lost_since_args.append(t0)
        return self.lost

    def __enter__(self) -> FakeLines:
        return self

    def __exit__(
        self, et: type[BaseException] | None, ev: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.exited += 1


class HubLines(FakeLines):
    """FakeLines for a run with hub steps: it knows `set_expected_outage`, like SerialLines.

    While an outage is expected a lost link is not reported (`lost` is what it would report
    otherwise). Ending the outage drops the queued lines (unless `drain=False`) and queues
    `after_on`, the boot banner of a board that just got its power back. Every call, `drain`
    included, goes to `events`, which a test shares
    with `FakeHub.events` to see the order of the hub's and the reader's side.
    """

    def __init__(
        self,
        *lines: str,
        after_on: Sequence[str] = (),
        events: Timeline | None = None,
        echo: bool = True,
    ):
        super().__init__(*lines, echo=echo)
        self.after_on = tuple(after_on)
        self.events: Timeline = events if events is not None else []
        self.outage = False
        self.outage_calls: list[bool] = []
        self.connected = True  # what `wait_connected` reports
        self.never_reconnects = False  # a switch-on leaves the board disconnected

    def drain(self) -> None:
        self.events.append("drain")
        super().drain()

    def set_expected_outage(self, on: bool, *, drain: bool = True) -> None:
        self.outage = on
        self.outage_calls.append(on)
        self.events.append("outage on" if on else "outage off")
        if not on:
            if drain:
                self.drain()
            self.queue.extend(self.after_on)
            if self.never_reconnects:
                self.connected = False

    def wait_connected(self) -> bool:
        return self.connected

    def link_lost_since(self, t0: float) -> bool:
        self.lost_since_args.append(t0)
        return self.lost and not self.outage

    def __exit__(
        self, et: type[BaseException] | None, ev: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.events.append("lines exit")
        super().__exit__(et, ev, tb)


class FakeProbeLines(FakeLines):
    """Stands in for ProbeLines: its own `lost_text`, a drain that keeps the lines, an exit note.

    `error` is raised on entering, like a command that cannot be started.
    """

    lost_text = "probe command exited"

    def __init__(
        self,
        *lines: str,
        note: str = "",
        error: OSError | None = None,
        echo: bool = True,
    ):
        super().__init__(*lines, echo=echo)
        self.note = note
        self.error = error

    def drain(self) -> None:
        self.drained += 1  # the process starts with the step: there is no stale backlog

    def exit_note(self) -> str:
        return self.note

    def __enter__(self) -> FakeProbeLines:
        if self.error is not None:
            raise self.error
        return self


@dataclass(frozen=True)
class ProbeCall:
    argv: list[str]
    cwd: Path
    log_path: Path


class FakeProbes:
    """The `open_probe` factory a Session is given: records each call, hands out `FakeProbeLines`.

    A call with no scripted probe left gets an empty one. `error` makes every probe fail to start.
    """

    def __init__(
        self,
        *probes: FakeProbeLines,
        error: OSError | None = None,
        timeline: Timeline | None = None,
    ):
        self.scripted = deque(probes)
        self.error = error
        self.timeline = timeline  # gets "probe-open" for every call
        self.calls: list[ProbeCall] = []
        self.opened: list[FakeProbeLines] = []

    def __call__(self, argv: Sequence[str], cwd: Path, log_path: Path) -> FakeProbeLines:
        self.calls.append(ProbeCall(list(argv), cwd, log_path))
        if self.timeline is not None:
            self.timeline.append("probe-open")
        probe = self.scripted.popleft() if self.scripted else FakeProbeLines()
        probe.error = self.error or probe.error
        self.opened.append(probe)
        return probe


class FakeProcess:
    """A scripted subprocess.Popen: real pipes carry `stdout` and `stderr`, nothing is started.

    With a `returncode` the process has already exited once the script is written (the pipes
    reach EOF); without one it runs until `die()` or a signal from `FakeKillpg`. With
    `ignore_term` SIGTERM does nothing, as for a command that traps it.
    """

    def __init__(
        self,
        stdout: Sequence[bytes] = (),
        stderr: Sequence[bytes] = (),
        *,
        returncode: int | None = None,
        ignore_term: bool = False,
        pid: int = 4242,
    ):
        self.pid = pid
        self.ignore_term = ignore_term
        self.returncode: int | None = None
        out_r, self._out_w = os.pipe()
        err_r, self._err_w = os.pipe()
        self.stdout: IO[bytes] = os.fdopen(out_r, "rb")
        self.stderr: IO[bytes] = os.fdopen(err_r, "rb")
        self._open_writers = {self._out_w, self._err_w}
        for chunk in stdout:
            self.feed(chunk)
        for chunk in stderr:
            self.feed(chunk, err=True)
        if returncode is not None:
            self.die(returncode)

    def feed(self, data: bytes, *, err: bool = False) -> None:
        os.write(self._err_w if err else self._out_w, data)

    def die(self, code: int) -> None:
        """The process (and its group) is gone: both pipes reach EOF."""
        if self.returncode is None:
            self.returncode = code
        for fd in tuple(self._open_writers):
            os.close(fd)
            self._open_writers.discard(fd)

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        """Like Popen.wait: with a `timeout` a process that still runs raises TimeoutExpired."""
        ended = wait_until(lambda: self.returncode is not None, 2.0 if timeout is None else timeout)
        if not ended and timeout is not None:
            raise subprocess.TimeoutExpired("fake", timeout)
        assert ended, "never ended"
        assert self.returncode is not None
        return self.returncode

    def close(self) -> None:
        """Release the pipes, whether or not the code under test did."""
        self.die(self.returncode if self.returncode is not None else 0)
        self.stdout.close()
        self.stderr.close()


@dataclass(frozen=True)
class SpawnCall:
    argv: list[str]
    kwargs: dict[str, object]

    @property
    def cwd(self) -> Path:
        return Path(str(self.kwargs["cwd"]))


class FakeSpawner:
    """Stands in for subprocess.Popen: records each call, hands out scripted `FakeProcess`es.

    `error` is raised instead, like a command that is missing or not executable.
    """

    def __init__(self, *procs: FakeProcess, error: OSError | None = None):
        self.procs = deque(procs)
        self.spawned = list(procs)
        self.error = error
        self.calls: list[SpawnCall] = []

    def __call__(self, argv: Sequence[str], **kwargs: object) -> FakeProcess:
        self.calls.append(SpawnCall(list(argv), kwargs))
        if self.error is not None:
            raise self.error
        return self.procs.popleft()

    def close(self) -> None:
        for proc in self.spawned:
            proc.close()


class FakeKillpg:
    """Records os.killpg calls on a FakeProcess's group and acts on them.

    Signal 0 probes the group (ProcessLookupError once it is gone); SIGTERM ends it unless the
    process ignores it; SIGKILL always does. Installed over `<module>.os.killpg` (by default
    `probe_lines`, which owns the group teardown), which is the `os` module's own attribute:
    monkeypatch puts it back after the test. `os.getpgid` is patched too, since a fake pid has
    no real group.
    """

    def __init__(self, proc: FakeProcess):
        self.proc = proc
        self.calls: list[tuple[int, int]] = []  # (pgid, signal)

    @property
    def signals(self) -> list[int]:
        """The signals actually sent, without the existence probes."""
        return [sig for _, sig in self.calls if sig != 0]

    def __call__(self, pgid: int, sig: int) -> None:
        self.calls.append((pgid, int(sig)))
        if self.proc.returncode is not None:
            raise ProcessLookupError(pgid)
        if sig == signal.SIGKILL or (sig == signal.SIGTERM and not self.proc.ignore_term):
            self.proc.die(-int(sig))

    def install(self, monkeypatch: pytest.MonkeyPatch, module: ModuleType = probe_lines) -> None:
        monkeypatch.setattr(f"{module.__name__}.os.killpg", self)
        monkeypatch.setattr(f"{module.__name__}.os.getpgid", lambda pid: pid)


@dataclass
class Outcome:
    """What one scripted host command does: ends with `exit_code`, times out, cannot start
    (`error`), runs `effect` while it "runs", or raises `raises` (a Ctrl-C)."""

    exit_code: int | None = 0
    stdout: tuple[str, ...] = ()
    stderr: tuple[str, ...] = ()
    timed_out: bool = False
    error: str = ""
    raises: BaseException | None = None
    effect: Callable[[], None] | None = None
    duration: float = 0.25


def failing(code: int = 1, *stderr: str) -> Outcome:
    return Outcome(exit_code=code, stderr=stderr)


def timing_out() -> Outcome:
    return Outcome(exit_code=None, timed_out=True, duration=30.0)


def unstartable(text: str = "no such file") -> Outcome:
    return Outcome(exit_code=None, error=text, duration=0.0)


@dataclass(frozen=True)
class CommandCall:
    argv: list[str]
    cwd: Path
    log_path: Path
    timeout: float


class FakeCommands:
    """The `run_command` a Session is given: records each call, returns scripted records.

    The outcome of a call is `by_argv[argv[0]]` if given, else the next one of `outcomes` in
    call order, else exit 0. `interrupt_on` (1-based) raises KeyboardInterrupt on that call,
    as Ctrl-C would. Each call appends `argv[0]` to the shared `timeline`.
    """

    def __init__(
        self,
        *outcomes: Outcome,
        by_argv: dict[str, Outcome] | None = None,
        interrupt_on: int | None = None,
        timeline: Timeline | None = None,
    ):
        self.outcomes = deque(outcomes)
        self.by_argv = by_argv or {}
        self.interrupt_on = interrupt_on
        self.timeline = timeline
        self.calls: list[CommandCall] = []

    @property
    def argvs(self) -> list[list[str]]:
        return [c.argv for c in self.calls]

    @property
    def names(self) -> list[str]:
        """The first word of each call, in call order."""
        return [c.argv[0] for c in self.calls]

    def __call__(
        self, argv: Sequence[str], cwd: Path, log_path: Path, timeout: float
    ) -> CommandRecord:
        from rustyfarian_bench.commands import CommandRecord

        self.calls.append(CommandCall(list(argv), cwd, log_path, timeout))
        if self.timeline is not None:
            self.timeline.append(argv[0])
        if self.interrupt_on == len(self.calls):
            raise KeyboardInterrupt
        if argv[0] in self.by_argv:
            out = self.by_argv[argv[0]]
        elif self.outcomes:
            out = self.outcomes.popleft()
        else:
            out = Outcome()
        if out.raises is not None:
            raise out.raises
        if out.effect is not None:
            out.effect()
        return CommandRecord(
            argv=tuple(argv),
            exit_code=out.exit_code,
            duration=out.duration,
            timed_out=out.timed_out,
            error=out.error,
            stdout_tail=out.stdout,
            stderr_tail=out.stderr,
            log=str(log_path),
        )


class FakeSerial:
    """Replacement for serial.Serial: attributes the reader sets, a scripted read()."""

    def __init__(self, world: FakeSerialWorld):
        self.world = world
        self.port: str | None = None
        self.baudrate = 0
        self.timeout: float | None = None
        self.exclusive = False
        self.dtr = True
        self.rts = True
        self.events: list[str] = []
        # Physical (DTR, RTS) during open: macOS asserts both, then pyserial applies DTR, then RTS.
        self.open_lines: list[tuple[bool, bool]] = []
        self._script: deque[ScriptItem] | None = None

    @property
    def dtr_raised_by_reader(self) -> int:
        """How often the reader drove DTR high (asked for before open, or set after).

        Each one reboots a DTR auto-reset board (an Arduino-style bridge with a capacitor
        on DTR). The OS's own assertion while opening (macOS) is not the reader's.
        """
        return int(self.open_lines[1][0]) + self.events.count("dtr=True")

    def __enter__(self) -> FakeSerial:
        self.world.opened.append(self)
        self.open_lines = [(True, True), (self.dtr, True), (self.dtr, self.rts)]
        self.events.append(f"open dtr={self.dtr} rts={self.rts}")
        script = self.world.next_script()
        if isinstance(script, BaseException):
            raise script
        self._script = deque(script)
        return self

    def __exit__(
        self, et: type[BaseException] | None, ev: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.events.append("close")

    def __setattr__(self, name: str, value: object) -> None:
        if name in ("dtr", "rts") and "events" in self.__dict__ and self._script is not None:
            self.events.append(f"{name}={value}")
        super().__setattr__(name, value)

    def read(self, n: int) -> bytes:
        assert self._script is not None
        if not self._script:
            self.world.exhausted.set()
            _real_sleep(0.005)  # idle instead of spinning
            return b""
        item = self._script.popleft()
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            item()
            return b""
        if isinstance(item, Buffered):
            return item.data
        return item

    def reset_input_buffer(self) -> None:
        assert self._script is not None
        self.events.append("flush")
        while self._script and isinstance(self._script[0], Buffered):
            self._script.popleft()


class FakeSerialWorld:
    """Scripts one entry per open of the port; patched over serial.Serial and os.path.exists.

    Each script is a list of ScriptItem, or an exception to raise from the open itself.
    When the scripts run out, reads return b"" and `exhausted` is set.
    """

    def __init__(self, *scripts: list[ScriptItem] | BaseException, present: bool = True):
        self.scripts: deque[list[ScriptItem] | BaseException] = deque(scripts)
        self.paths: set[str] = set()
        self.default_present = present
        self.opened: list[FakeSerial] = []
        self.exhausted = threading.Event()

    def next_script(self) -> list[ScriptItem] | BaseException:
        return self.scripts.popleft() if self.scripts else []

    def __call__(self, *a: object, **k: object) -> FakeSerial:
        return FakeSerial(self)

    def exists(self, path: str) -> bool:
        return self.default_present or path in self.paths

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("rustyfarian_bench.serial_lines.serial.Serial", self)
        monkeypatch.setattr("rustyfarian_bench.serial_lines.os.path.exists", self.exists)


def shrink_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make time.sleep near-instant so reconnect backoff and the reset pulse don't slow tests."""
    monkeypatch.setattr("rustyfarian_bench.serial_lines.time.sleep", lambda s: _real_sleep(0.001))


def wait_until(pred: Callable[[], bool], timeout: float = 2.0) -> bool:
    """Bounded poll; never a fixed sleep."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        _real_sleep(0.005)
    return pred()


# -- merged flash images ------------------------------------------------------------------------

# (type, subtype, offset, size, label)
PartSpec = tuple[int, int, int, int, str]

NVS: PartSpec = (1, 2, 0x9000, 0x6000, "nvs")
NVS_CLASSIC: PartSpec = (1, 2, 0x9000, 0x4000, "nvs")  # leaves room for otadata at 0xd000
PHY_INIT: PartSpec = (1, 1, 0xF000, 0x1000, "phy_init")
FACTORY: PartSpec = (0, 0, 0x10000, 0x3F0000, "factory")
OTADATA: PartSpec = (1, 0, 0xD000, 0x2000, "otadata")
OTA_0: PartSpec = (0, 0x10, 0x10000, 0x100000, "ota_0")
OTA_1: PartSpec = (0, 0x11, 0x110000, 0x100000, "ota_1")


def table_entry(spec: PartSpec) -> bytes:
    """One 32-byte partition table entry."""
    ptype, subtype, offset, size, label = spec
    return (
        b"\xaa\x50"
        + bytes([ptype, subtype])
        + offset.to_bytes(4, "little")
        + size.to_bytes(4, "little")
        + label.encode("utf-8").ljust(16, b"\x00")
        + b"\x00\x00\x00\x00"
    )


def table_bytes(specs: Sequence[PartSpec], *, md5: bool = True) -> bytes:
    """The partition table as flashed at 0x8000: entries, optional MD5 entry, FF FF terminator."""
    entries = b"".join(table_entry(s) for s in specs)
    if md5:
        entries += b"\xeb\xeb" + b"\xff" * 14 + hashlib.md5(entries).digest()
    return entries + b"\xff\xff" + b"\xff" * 30


def make_image(
    specs: Sequence[PartSpec],
    *,
    contents: dict[int, bytes] | None = None,
    length: int = 0x9000,
    md5: bool = True,
    table: bytes | None = None,
) -> bytes:
    """A merged image: 0xFF everywhere, a table at 0x8000, `contents` placed at their offsets.

    The image is at least `length` long, and longer when a content block reaches past it.
    """
    blocks = {0x8000: table if table is not None else table_bytes(specs, md5=md5)}
    blocks.update(contents or {})
    image = bytearray(b"\xff" * max([length] + [o + len(b) for o, b in blocks.items()]))
    for offset, data in blocks.items():
        image[offset : offset + len(data)] = data
    return bytes(image)


def with_header(chip_id: int, at: int, size: int = 0x9000, *, base: bytes | None = None) -> bytes:
    """An image with an app-image header at `at`: magic 0xE9 and the u16 LE chip id at `at + 12`.

    0xFF elsewhere, `size` long (at least `at + 14`); `base` (e.g. a `make_image`) is used instead
    of the 0xFF fill, so the same image can carry a partition table too.
    """
    image = bytearray(base if base is not None else b"\xff" * max(size, at + 14))
    image[at] = 0xE9
    image[at + 12 : at + 14] = chip_id.to_bytes(2, "little")
    return bytes(image)


# -- the SmartUSBHub ------------------------------------------------------------------------------


def hub_frame(cmd: int, ch: int, value: int = 0) -> bytes:
    """A V1 frame, built here and not by `hub.encode`, so a wrong encoder cannot hide itself."""
    return bytes([0x55, 0x5A, cmd, ch, value, (cmd + ch + value) & 0xFF])


def hub_wide(cmd: int, ch: int, value: int) -> bytes:
    hi, lo = value >> 8, value & 0xFF
    return bytes([0x55, 0x5A, cmd, ch, hi, lo, (cmd + ch + hi + lo) & 0xFF])


def forbid_real_serial(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make a real `serial.Serial` fail loudly: a hub test must never touch a device node."""
    import serial

    def refuse(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("a test opened a real serial port")

    monkeypatch.setattr(serial, "Serial", refuse)


@dataclass(frozen=True)
class ListedPort:
    """What `serial.tools.list_ports.comports()` yields, as far as the bench reads it."""

    device: str
    vid: int | None = None
    pid: int | None = None
    serial_number: str | None = None
    location: str | None = None


HUB_PORT = ListedPort("/dev/cu.usbmodem-hub", 0x1A86, 0xFE0C, "2B98BDDFC1ECABCD", "1-1")


class FakeHubSerial:
    """The serial side of a FakeHub: a write is answered like the real hub would answer it."""

    def __init__(self, hub: FakeHub):
        self.hub = hub
        self.closed = False
        self.buffer = b""
        self.resets = 0

    def write(self, data: bytes) -> int:
        self.hub.requests.append(bytes(data))
        self.buffer += self.hub.react(bytes(data))
        return len(data)

    def read(self, size: int) -> bytes:
        gate = self.hub.read_gate
        if gate is not None:
            self.hub.read_entered.set()
            gate.wait(5.0)  # a test holds one exchange open, to see who else gets in
        out, self.buffer = self.buffer[:size], self.buffer[size:]
        if not out:
            self.hub.clock_now += self.hub.timeout_cost  # a read that times out takes time
        return out

    def reset_input_buffer(self) -> None:
        self.resets += 1
        self.buffer = b""

    def close(self) -> None:
        self.closed = True
        self.hub.closed += 1


class FakeHub:
    """A scripted SmartUSBHub: four channels, a port list and the hub's real reply bytes.

    `opener` is what `SmartUSBHub(..., opener=...)` takes. Knobs: `silent` (no reply at all),
    `silent_requests` (the first N requests get none), `busy` (open fails with EBUSY),
    `ignore_channels` (a power set is echoed but does nothing), `interlock` (every power set is
    refused with `55 5a 01 ff ff ff`), `shared_location` (powering channel 1 off also takes the
    device of channel 2 away), `unsolicited` (bytes the hub sends before the next reply).
    `sleep` and `clock` are injected into the code under test and never wait for real.
    """

    timeout_cost = 0.2
    request_cost = 0.02

    def __init__(self, *, silent: bool = False, busy: bool = False) -> None:
        self.silent = silent
        self.silent_requests = 0
        self.busy = busy
        self.ignore_channels: set[int] = set()
        self.interlock = False
        self.shared_location = False
        self.unsolicited = b""
        self.firmware = (2, 0)
        self.hardware = (0, 3)
        self.power = {1: True, 2: True, 3: True, 4: True}
        self.data = {1: True, 2: True, 3: True, 4: True}
        self.mv = {1: 4818, 2: 4829, 3: 0, 4: 0}
        self.ma = {1: 0, 2: 0, 3: 0, 4: 0}
        # The current read of a channel: first `ma_script` (a number is the reading, an exception
        # is raised from the write), then `ma_profile` (a function of the fake clock), then `ma`.
        self.ma_profile: dict[int, Callable[[float], int]] = {}
        self.ma_script: dict[int, list[int | Exception]] = {}
        self.current_reads = 0
        self.on_current_read: Callable[[], None] | None = None  # called before each answer
        self.read_gate: threading.Event | None = None  # blocks every read until it is set
        self.read_entered = threading.Event()
        self.devices: dict[int, list[ListedPort]] = {
            n: [ListedPort(f"/dev/cu.usbserial-{n}", 0x10C4, 0xEA60, f"{n:04d}", f"1-1.{n}")]
            for n in (1, 2, 3, 4)
        }
        self.requests: list[bytes] = []
        self.opened: list[tuple[str, float]] = []
        self.closed = 0
        self.sessions: list[FakeHubSerial] = []
        self.sleeps: list[float] = []
        self.clock_now = 100.0
        self.events: list[str] = []

    # injected into the code under test
    def opener(self, port: str, timeout: float) -> FakeHubSerial:
        if self.busy:
            raise OSError(16, "Resource busy")
        self.opened.append((port, timeout))
        session = FakeHubSerial(self)
        self.sessions.append(session)
        return session

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.events.append(f"sleep {seconds:g}")
        self.clock_now += seconds

    def clock(self) -> float:
        return self.clock_now

    def lister(self) -> list[ListedPort]:
        """The ports now attached: the hub itself and every device whose channel is powered."""
        ports = [HUB_PORT]
        for ch in (1, 2, 3, 4):
            ports += self.devices[ch] if self._attached(ch) else []
        return ports

    def _attached(self, ch: int) -> bool:
        if not self.power[ch]:
            return False
        return not (self.shared_location and ch == 2 and not self.power[1])

    def _current(self, ch: int) -> int:
        self.current_reads += 1
        if self.on_current_read is not None:
            self.on_current_read()
        script = self.ma_script.get(ch)
        if script:
            item = script.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        if ch in self.ma_profile:
            return self.ma_profile[ch](self.clock_now)
        return self.ma[ch]

    # the hub's side of the wire
    def react(self, request: bytes) -> bytes:
        self.clock_now += self.request_cost
        lead, self.unsolicited = self.unsolicited, b""
        if self.silent or self.silent_requests > 0:
            self.silent_requests = max(0, self.silent_requests - 1)
            return lead
        return lead + self._answer(request)

    def _answer(self, request: bytes) -> bytes:
        cmd, mask, value = request[2], request[3], request[4]
        ch = {1: 1, 2: 2, 4: 3, 8: 4}.get(mask, 0)
        if cmd == 0x00:
            return hub_frame(0x00, mask, int(self.power[ch]))
        if cmd == 0x01:
            if self.interlock:
                return hub_frame(0x01, 0xFF, 0xFF)
            if ch not in self.ignore_channels:
                self.power[ch] = bool(value)
                self.events.append(f"power {ch} {'on' if value else 'off'}")
            return hub_frame(0x01, mask, value)
        if cmd == 0x05:
            self.data[ch] = bool(value)
            return hub_frame(0x05, mask, value)
        if cmd == 0x08:
            return hub_frame(0x08, mask, int(self.data[ch]))
        if cmd == 0x03:
            return hub_wide(0x03, mask, self.mv[ch])
        if cmd == 0x04:
            return hub_wide(0x04, mask, self._current(ch))
        if cmd == 0xFD:
            return hub_frame(0xFD, *self.firmware)
        if cmd == 0xFE:
            return hub_frame(0xFE, *self.hardware)
        return hub_frame(cmd, 0xFF, 0xFF)


def leaked_threads(before: set[threading.Thread]) -> list[str]:
    """Names of threads started since `before` that are still alive (a sampler nobody stopped)."""
    return [t.name for t in threading.enumerate() if t not in before and t.is_alive()]


class SyncSampler(CurrentSampler):
    """A CurrentSampler without a thread: the window is sampled when the `with` block ends.

    It takes `samples` readings from the hub (fewer when the hub fails first), through the real
    `_loop`, so the runner sees what a thread would have left behind. Nothing waits for real.
    """

    def __init__(self, hub: SmartUSBHub, ch: int, *, fake: FakeHub, samples: int = 8) -> None:
        super().__init__(hub, ch)
        self.fake = fake
        self.want = samples

    def __enter__(self) -> SyncSampler:
        self.fake.events.append("sampler start")
        self.started = self.fake.clock()
        return self

    def __exit__(
        self, et: type[BaseException] | None, ev: BaseException | None, tb: TracebackType | None
    ) -> None:
        stop = threading.Event()

        def hook() -> None:
            if len(self.samples) + 1 >= self.want:
                stop.set()

        self.fake.on_current_read = hook
        try:
            self._loop(stop)
        finally:
            self.fake.on_current_read = None
        self.ended = self.fake.clock()
        self.fake.events.append("sampler stop")
