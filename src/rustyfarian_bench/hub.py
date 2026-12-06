"""SmartUSBHub control: switch a channel's power or data lines, read voltage and current.

The hub's control port (USB `1a86:fe0c`) speaks a small frame protocol over a CDC serial line:
`55 5A CMD CHANNEL VALUE SUM8`, six bytes, or seven with a 16-bit value for voltage and current.
Every request is answered by one echo or reply frame. Stdlib plus pyserial; nothing here needs
the hub's vendor SDK.
"""

from __future__ import annotations

import errno
import os
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from types import TracebackType
from typing import Any, Protocol

import serial
from serial.tools import list_ports

from .config import HUB_FLOOR_MA as HUB_FLOOR_MA  # re-exported: the hub reads 0 below it
from .device import HUB_USB_ID, cu_name, twins

CMD_POWER_GET = 0x00
CMD_POWER_SET = 0x01
CMD_VOLTAGE = 0x03
CMD_CURRENT = 0x04
CMD_DATA_SET = 0x05
CMD_DATA_GET = 0x08
CMD_FIRMWARE = 0xFD
CMD_HARDWARE = 0xFE

CHANNELS = (1, 2, 3, 4)
BAUD = 115200
READ_TIMEOUT = 0.5  # seconds of silence that end one attempt; with ATTEMPTS a request waits ~1 s
ATTEMPTS = 2

_HEADER = b"\x55\x5a"
_WIDE_CMDS = (CMD_VOLTAGE, CMD_CURRENT)
_VOLTAGE_EVERY = 10  # `measure` reads the voltage once per this many current samples
_MAX_FRAMES = 16  # frames skipped while waiting for a matching reply, per attempt


class HubError(RuntimeError):
    """Any failure talking to the hub; the command line prints it as one line."""


class HubNotFound(HubError):
    """No SmartUSBHub control port is attached."""


class HubBusy(HubError):
    """Another process holds the hub's control port."""


class HubTimeout(HubError):
    """The hub did not answer, even after a retry."""


class HubProtocolError(HubError):
    """A reply with a bad header, length, checksum or echo."""


class HubUnsupported(HubProtocolError):
    """The hub echoed `CHANNEL = VALUE = 0xFF`: an unknown command, or a refused one."""


class SerialLike(Protocol):
    def write(self, data: bytes, /) -> int | None: ...

    def read(self, size: int, /) -> bytes: ...

    def reset_input_buffer(self) -> None: ...

    def close(self) -> None: ...


@dataclass(frozen=True)
class Frame:
    cmd: int
    channel: int
    value: int


@dataclass(frozen=True)
class Sample:
    t: float  # seconds since the measurement began
    current_ma: int
    voltage_mv: int | None  # only on every tenth sample


@dataclass(frozen=True)
class Summary:
    n: int
    min_ma: int
    mean_ma: float
    max_ma: int
    rate_hz: float


def channel_mask(ch: int) -> int:
    """Channel 1..4 as the protocol's bit mask; anything else raises `ValueError`."""
    if ch not in CHANNELS:
        raise ValueError(f"channel must be 1..4, got {ch!r}")
    return 1 << (ch - 1)


def encode(cmd: int, mask: int, value: int = 0) -> bytes:
    """A six-byte request or set frame."""
    return _HEADER + bytes([cmd, mask, value, (cmd + mask + value) & 0xFF])


def decode(reply: bytes, *, wide: bool) -> Frame:
    """Parse one frame: six bytes, or seven (`wide`) with a 16-bit value.

    Raises `HubProtocolError` for a bad header, length or checksum, and `HubUnsupported`
    for the `0xFF` echo.
    """
    size = 7 if wide else 6
    if len(reply) != size:
        raise HubProtocolError(f"reply is {len(reply)} bytes, expected {size}: {reply.hex(' ')}")
    if reply[:2] != _HEADER:
        raise HubProtocolError(f"bad reply header: {reply.hex(' ')}")
    if sum(reply[2:-1]) & 0xFF != reply[-1]:
        raise HubProtocolError(f"bad reply checksum: {reply.hex(' ')}")
    cmd, channel = reply[2], reply[3]
    value = reply[4] << 8 | reply[5] if wide else reply[4]
    if channel == 0xFF and reply[4:-1] == b"\xff" * (size - 5):
        raise HubUnsupported(f"hub does not support command 0x{cmd:02x}: {reply.hex(' ')}")
    return Frame(cmd, channel, value)


def find_port(
    serial_number: str | None = None,
    lister: Callable[[], Iterable[Any]] = list_ports.comports,
) -> str:
    """The control port of the one attached SmartUSBHub (of the one with `serial_number`)."""
    found = [p for p in lister() if (p.vid, p.pid) == HUB_USB_ID]
    if serial_number is not None:
        found = [p for p in found if p.serial_number == serial_number]
    names = {p.device for p in found}
    # macOS lists each device as tty.* and cu.*; cu.* is the one to open.
    ports = sorted(d for d in names if not (d.startswith("/dev/tty.") and cu_name(d) in names))
    if not ports:
        which = f" with serial number {serial_number}" if serial_number else ""
        raise HubNotFound(f"no SmartUSBHub{which} attached")
    if len(ports) > 1:
        raise HubError(f"{len(ports)} SmartUSBHubs attached ({', '.join(ports)}); pass --serial")
    return str(ports[0])


def port_serial(port: str, lister: Callable[[], Iterable[Any]] = list_ports.comports) -> str:
    """The USB serial number of the hub at `port`, or an empty string when unknown."""
    names = twins(port) | twins(os.path.realpath(port))
    for p in lister():
        if p.device in names and p.serial_number:
            return str(p.serial_number)
    return ""


def _open_serial(port: str, timeout: float) -> SerialLike:
    # Exclusive (flock): a second process fails fast instead of interleaving frames.
    s = serial.Serial()
    s.port, s.baudrate, s.timeout = port, BAUD, timeout
    s.exclusive = True
    s.open()
    return s


def _is_busy(e: BaseException) -> bool:
    text = str(e).lower()
    return (
        getattr(e, "errno", None) == errno.EBUSY or "exclusive" in text or "resource busy" in text
    )


class SmartUSBHub:
    """One open control port; a context manager that closes the port on every path."""

    def __init__(
        self,
        port: str,
        *,
        timeout: float = READ_TIMEOUT,
        opener: Callable[[str, float], SerialLike] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.port = port
        self._timeout = timeout
        self._clock = clock
        self._corrupt = 0  # corrupt frames skipped during the current request
        # One request (write, resync, retry, read) at a time: a sampler thread and a power or
        # data switch, even a Ctrl-C restore, must not interleave frames.
        self._lock = threading.RLock()
        try:
            self._ser: SerialLike | None = (opener or _open_serial)(port, timeout)
        except (serial.SerialException, OSError) as e:
            if _is_busy(e):
                raise HubBusy(f"{port}: another process holds the hub port ({e})") from e
            raise HubError(f"{port}: cannot open the hub port ({e})") from e

    def __enter__(self) -> SmartUSBHub:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def now(self) -> float:
        """The hub's clock: the one `Sample.t` is taken from."""
        return self._clock()

    def close(self) -> None:
        with self._lock:
            ser, self._ser = self._ser, None
            if ser is not None:
                ser.close()

    # -- frames ------------------------------------------------------------------------------

    def _fill(self, ser: SerialLike, buf: bytearray, size: int) -> bool:
        """Read until `buf` holds `size` bytes; False when the port goes quiet first."""
        while len(buf) < size:
            chunk = ser.read(size - len(buf))
            if not chunk:
                return False
            buf += chunk
        return True

    def _next_frame(self, ser: SerialLike, buf: bytearray, deadline: float) -> Frame | None:
        """The next valid frame from the line, or None on a timeout or at `deadline`.

        A malformed frame (bad checksum) is counted and skipped one byte at a time, so the
        parser finds the next real header.
        """
        while self._clock() < deadline:
            if not self._fill(ser, buf, 3):
                return None
            if bytes(buf[:2]) != _HEADER:
                del buf[0]  # resynchronise on the next header
                continue
            size = 7 if buf[2] in _WIDE_CMDS else 6
            if not self._fill(ser, buf, size):
                return None
            raw = bytes(buf[:size])
            try:
                frame = decode(raw, wide=size == 7)
            except HubUnsupported:
                del buf[:size]
                raise
            except HubProtocolError:
                self._corrupt += 1
                del buf[0]
                continue
            del buf[:size]
            return frame
        return None

    def _request(self, cmd: int, ch: int | None, value: int = 0) -> Frame:
        with self._lock:
            return self._exchange(cmd, ch, value)

    def _exchange(self, cmd: int, ch: int | None, value: int) -> Frame:
        mask = 0 if ch is None else channel_mask(ch)
        ser = self._ser
        if ser is None:
            raise HubError("the hub port is closed")
        self._corrupt = 0
        try:
            for _ in range(ATTEMPTS):  # one retry on silence
                ser.reset_input_buffer()
                ser.write(encode(cmd, mask, value))
                buf = bytearray()
                deadline = self._clock() + self._timeout  # garbage cannot extend an attempt
                for _ in range(_MAX_FRAMES):
                    frame = self._next_frame(ser, buf, deadline)
                    if frame is None:
                        break
                    # A button press sends an unsolicited status frame: skip what is not ours.
                    if frame.cmd == cmd and (ch is None or frame.channel == mask):
                        return frame
        except (serial.SerialException, OSError) as e:
            raise HubError(f"{self.port}: {e}") from e
        skipped = f" ({self._corrupt} corrupt frames skipped)" if self._corrupt else ""
        raise HubTimeout(f"{self.port}: the hub did not answer command 0x{cmd:02x}{skipped}")

    def _set(self, cmd: int, ch: int, on: bool) -> None:
        want = 1 if on else 0
        frame = self._request(cmd, ch, want)
        if frame.value != want:
            raise HubProtocolError(
                f"hub echoed 0x{frame.value:02x} for 0x{cmd:02x} on channel {ch}, sent {want}"
            )

    # -- device ------------------------------------------------------------------------------

    def firmware(self) -> tuple[int, int]:
        """(major, minor): the reply's CHANNEL byte is the major, VALUE the minor."""
        frame = self._request(CMD_FIRMWARE, None)
        return frame.channel, frame.value

    def hardware(self) -> tuple[int, int]:
        """(revision, version)."""
        frame = self._request(CMD_HARDWARE, None)
        return frame.channel, frame.value

    # -- channels ----------------------------------------------------------------------------

    def power(self, ch: int) -> bool:
        return self._request(CMD_POWER_GET, ch).value != 0

    def set_power(self, ch: int, on: bool) -> None:
        self._set(CMD_POWER_SET, ch, on)

    def data(self, ch: int) -> bool:
        return self._request(CMD_DATA_GET, ch).value != 0

    def set_data(self, ch: int, on: bool) -> None:
        self._set(CMD_DATA_SET, ch, on)

    def voltage_mv(self, ch: int) -> int:
        return self._request(CMD_VOLTAGE, ch).value

    def current_ma(self, ch: int) -> int:
        return self._request(CMD_CURRENT, ch).value

    def cycle(
        self,
        ch: int,
        off_s: float = 2.0,
        sleep: Callable[[float], None] = time.sleep,
        before_on: Callable[[], None] | None = None,
    ) -> None:
        """Power off, wait, power on; ON is always sent, even when the wait is interrupted.

        `before_on` runs right before the power-on request, also when interrupted; a failure
        in it never keeps the power from coming back.
        """
        try:
            self.set_power(ch, False)
            sleep(off_s)
        except BaseException as first:
            self._power_back(ch, first, before_on)
            raise
        self._power_back(ch, None, before_on)

    def _power_back(
        self, ch: int, first: BaseException | None, before_on: Callable[[], None] | None = None
    ) -> None:
        pending: BaseException | None = None  # a Ctrl-C in `before_on`, raised after the ON
        if before_on is not None:
            try:
                before_on()
            except Exception:  # the power-on matters more; the caller reports its own failure
                pass
            except BaseException as e:
                pending = e
        try:
            self.set_power(ch, True)
        except HubError as e:
            raise HubError(f"channel {ch} may be left OFF: {e}") from (first or pending or e)
        if pending is not None:
            raise pending

    def measure(
        self,
        ch: int,
        seconds: float,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> list[Sample]:
        """Poll the channel's current for `seconds`; the voltage on every tenth sample."""
        channel_mask(ch)  # validate before the first write
        samples: list[Sample] = []
        start = clock()
        while (elapsed := clock() - start) < seconds:
            sample = self.sample_once(ch, len(samples) + 1)
            samples.append(replace(sample, t=elapsed))
        return samples

    def sample_once(self, ch: int, n: int) -> Sample:
        """One current reading, plus the voltage when `n` is a multiple of `_VOLTAGE_EVERY`.

        `n` counts samples from 1; `t` is the hub's clock when the reading began.
        """
        with self._lock:
            t = self._clock()
            current = self.current_ma(ch)
            voltage = self.voltage_mv(ch) if n % _VOLTAGE_EVERY == 0 else None
        return Sample(t, current, voltage)


def summarize(samples: Sequence[Sample], seconds: float) -> Summary:
    """Min, mean and max current of `samples` and their rate over `seconds`."""
    if not samples:
        raise HubError("no samples were taken")
    amps = [s.current_ma for s in samples]
    return Summary(
        n=len(samples),
        min_ma=min(amps),
        mean_ma=sum(amps) / len(amps),
        max_ma=max(amps),
        rate_hz=len(samples) / seconds,
    )
