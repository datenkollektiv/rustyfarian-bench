"""Background serial reader that survives USB re-enumeration.

A native USB Serial/JTAG port disappears on chip reset and comes back; a handle
opened just before the reset goes dead silently. The reader therefore reopens
the port whenever a read fails, and hands out complete lines through a queue.
"""

from __future__ import annotations

import errno
import os
import queue
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO, Protocol

import serial

from . import ui
from .config import ResetMode
from .device import RESET_GRACE as RESET_GRACE
from .device import twins
from .identity import Resolver


class LineSource(Protocol):
    lost_text: str  # what a step says when `link_lost_since` is True

    def get(self, timeout: float) -> str | None: ...

    def drain(self) -> None: ...

    def link_lost_since(self, t0: float) -> bool: ...


# The ROM prints one of these when a reset lands in download mode. On an S3 this
# state can stick across every chip reset (see the consumer's project lore);
# only a power cycle clears it, so tell the user instead of waiting silently.
DOWNLOAD_HINT = (
    "Board is in download mode and stays there across resets: "
    "unplug and replug it (without BOOT); the run keeps waiting."
)
_DOWNLOAD_MARKERS = ("(DOWNLOAD(", "waiting for download")


def download_hint(line: str) -> str | None:
    """Return the replug hint if `line` is a ROM download-mode line, else None."""
    return DOWNLOAD_HINT if any(m in line for m in _DOWNLOAD_MARKERS) else None


# A chip reset re-enumerates a native USB port: it vanishes and returns within a
# second or two. Outages that end inside this window after the hard reset are the
# reset itself, not a lost link. A board that never comes back still counts, and so
# does an unplug that lands inside the window only if it lasts past the window's end.
# `RESET_GRACE` (5.0 s) lives in `device`; it is re-exported here.
# How long __enter__ waits for the port to open the first time, so the first step
# does not race the reader thread.
FIRST_OPEN_WAIT = 10.0
# A pulse takes well under a second; a claimed reset waits this long for it to finish
# (the port may drop mid-pulse) before reporting a failure.
PULSE_WAIT = 5.0
# __enter__ returns once the startup boot has settled: no line for BOOT_QUIET with the
# link up (the banner is out), or BOOT_SETTLE after the pulse at the latest, so a chatty
# app or a silent link never waits longer.
BOOT_QUIET = 1.0
BOOT_SETTLE = RESET_GRACE
# A native-USB board that returns after a power or data cut may carry another tty name. After
# this many seconds missing, the reader asks its resolver (when it has one) where the board is.
# Timing: the clock starts when the port goes missing, which is the start of the outage;
# the resolver is first asked after PORT_FOLLOW_AFTER and then every _FOLLOW_EVERY
# seconds. A board that returns under a new name must do so within RESET_GRACE of the
# outage's end for its re-enumeration to pass as expected, so keep
# PORT_FOLLOW_AFTER + _FOLLOW_EVERY well inside RESET_GRACE.
PORT_FOLLOW_AFTER = 3.0
_FOLLOW_EVERY = 1.0  # seconds between resolver calls


class SerialLines:
    lost_text = "serial connection lost"

    def __init__(
        self,
        port: str,
        log_path: Path,
        baud: int = 115_200,
        echo: bool = True,
        reset: ResetMode = "rts",
        identity: Resolver | None = None,
        stat: Callable[[str], os.stat_result] = os.stat,
    ):
        self.port = port
        # The board's identity (any example once its USB location is learned): it alone says whether
        # the name about to be opened or pulsed is the board's, and where the board went.
        self._identity = identity
        self._stat = stat
        # (st_dev, st_ino) of the tty a True trust answer was given for; a swapped board gets
        # a new node, so the answer is reused only for that very node.
        self._trusted_node: tuple[int, int] | None = None
        self._distrust_until = 0.0  # a False answer is kept this long; never a True
        self._next_follow = 0.0  # the earliest time the identity is asked where the board is
        self._missing_since: float | None = None
        self._expected_outage = False
        self.baud = baud
        self.echo = echo
        self._reset_mode = reset
        # Reset requests are numbered, the open's own reset being the first. A request
        # is served only by a pulse that began after it, so a pulse already running
        # (the startup one, say) cannot answer a step's reset.
        self._resets = threading.Condition()
        self._reset_wanted = 0 if reset == "none" else 1
        self._reset_claimed = 0  # the newest request a pulse has taken on
        self._reset_served = 0
        self._hinted = False
        # Outages as [start, end]; end is None while the link is down. The reader
        # starts out disconnected.
        self._outages: list[list[float | None]] = [[time.monotonic(), None]]
        self._outage_lock = threading.Lock()
        self._ignore_before = 0.0
        self._opened = threading.Event()
        self._last_line = 0.0  # monotonic time of the last emitted line
        self._boot_end = 0.0  # monotonic time the latest pulse ended
        self._queue: queue.Queue[str] = queue.Queue()
        self._stop = threading.Event()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log: IO[str] = log_path.open("a", encoding="utf-8")
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self) -> SerialLines:
        self._thread.start()
        self._opened.wait(FIRST_OPEN_WAIT)  # if it never opens, the open outage counts as lost
        if self._opened.is_set() and self._reset_wanted:
            # The startup reset's banner comes after the open: hold the first step back
            # until it has passed, so a window's own drain removes it. No drain here:
            # an expect step still finds the banner in the queue.
            self._await_boot()
        return self

    def _await_boot(self) -> None:
        with self._resets:
            if not self._resets.wait_for(lambda: self._reset_served >= 1, PULSE_WAIT):
                return  # the pulse never ran: nothing to wait for
        while True:
            now = time.monotonic()
            with self._outage_lock:
                up = self._outages[-1][1] is not None
                reconnect = self._outages[-1][1] or 0.0
            quiet_since = max(self._last_line, self._boot_end, reconnect)
            if now - self._boot_end >= BOOT_SETTLE or (up and now - quiet_since >= BOOT_QUIET):
                return
            time.sleep(0.05)

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=2)
        self._log.close()

    def get(self, timeout: float) -> str | None:
        try:
            return self._queue.get(timeout=max(timeout, 0.0))
        except queue.Empty:
            return None

    def drain(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                return

    def reset(self, timeout: float = 5.0) -> bool:
        """Reset the board into the app now, dropping the lines queued before it.

        The reader thread pulses the open port. False if no pulse took the request
        within `timeout`. A pulse that took it in time is waited for, so the call can
        last up to `timeout` + `PULSE_WAIT`: its answer always matches what the board
        saw.
        """
        with self._resets:
            self._reset_wanted += 1
            ticket = self._reset_wanted
            served = self._resets.wait_for(lambda: self._reset_served >= ticket, timeout)
            if not served and self._reset_claimed >= ticket:
                # A pulse took the request before the timeout: it is under way, so wait
                # for it and report what happened rather than a failure.
                served = self._resets.wait_for(lambda: self._reset_served >= ticket, PULSE_WAIT)
            if not served:
                # Withdraw the request (under the lock, so no pulse can take it now): a
                # reset that fires once the port returns would land in a later step.
                self._reset_served = max(self._reset_served, ticket)
            return served

    def _claim_reset(self) -> int:
        """Take on the newest reset request not yet served; 0 when none is waiting.

        Claimed under the same lock `reset()` withdraws under, so a withdrawn request
        is never pulsed and a claimed one is never reported as failed.
        """
        with self._resets:
            if self._reset_wanted <= self._reset_served:
                return 0
            self._reset_claimed = self._reset_wanted
            return self._reset_claimed

    def set_expected_outage(self, on: bool, *, drain: bool = True) -> None:
        """A step cut the board's power or data on purpose: its outage is no lost link.

        Turning it off starts the reset grace (the board is booting or re-enumerating) and
        drops the lines queued before, unless `drain` is false.
        """
        with self._outage_lock:
            self._expected_outage = on
            if not on:
                self._ignore_before = time.monotonic() + RESET_GRACE
        if not on and drain:
            self.drain()

    def wait_connected(self) -> bool:
        """Whether the board is connected once its reset grace is over, waiting for it to be.

        True at once while an outage is expected. Otherwise polls until the reader is
        connected or the grace that `set_expected_outage(False)` started has run out, and
        answers the state then: a board that never returns is False, however short the
        step's own watch was. A loss the reader has not polled yet (up to 0.1 s) still
        reads as connected; a switch-on step follows a cut the reader has already seen.
        """
        while True:
            with self._outage_lock:
                if self._expected_outage or self._outages[-1][1] is not None:
                    return True
                if time.monotonic() >= self._ignore_before:
                    return False
            time.sleep(0.05)

    def link_lost_since(self, t0: float) -> bool:
        """True if the link was down at any point after `t0`, bar the reset's own blip."""
        with self._outage_lock:
            if self._expected_outage:
                return False
            for start, end in self._outages:
                if end is None:
                    # Still down: the reset's own re-enumeration only counts once its
                    # grace is over, i.e. when the board did not come back.
                    started_late = start is not None and start >= self._ignore_before
                    if started_late or time.monotonic() > self._ignore_before:
                        return True
                elif end > t0 and end > self._ignore_before:
                    return True
        return False

    def _mark_connected(self) -> None:
        with self._outage_lock:
            if self._outages[-1][1] is None:
                self._outages[-1][1] = time.monotonic()
        self._opened.set()

    def _mark_lost(self) -> None:
        if self._stop.is_set():
            return
        with self._outage_lock:
            if self._outages[-1][1] is not None:
                self._outages.append([time.monotonic(), None])

    def _emit(self, raw: bytes) -> None:
        self._last_line = time.monotonic()
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        self._log.write(line + "\n")
        self._log.flush()
        if self.echo:
            ui.device_line(line)
        if not self._hinted and (hint := download_hint(line)):
            self._hinted = True
            ui.warn(hint)
        self._queue.put(line)

    def _run(self) -> None:
        try:
            self._loop()
        except Exception:
            self._mark_lost()  # a dead reader must not look like a quiet board
            raise

    def _loop(self) -> None:
        while not self._stop.is_set():
            if not os.path.exists(self.port):
                self._mark_lost()
                self._note_missing()
                self._follow_port()
                time.sleep(0.1)
                continue
            self._missing_since = None
            if not self._port_trusted():
                # The name is taken by another board and the board's own location is not
                # listed (yet): opening it would flash-reset or read the wrong device.
                self._mark_lost()
                time.sleep(0.1)
                continue
            s = serial.Serial()
            s.port, s.baudrate, s.timeout = self.port, self.baud, 0.1
            # Exclusive (flock): espflash respects the lock, so a parallel session's
            # probe fails fast on this port instead of resetting the board under test.
            s.exclusive = True
            # On USB Serial/JTAG (and auto-reset bridges) RTS high with DTR low holds
            # the chip in reset. The OS asserts both lines on open and pyserial then
            # applies DTR before RTS, so asking for both low passes through that state
            # and reboots the chip on every open, a deep-sleep wake included.
            # Keep DTR high until RTS is low, then drop it once the port is open.
            # Not on a `reset = "dtr"` board: there DTR itself is the reset (an auto-reset
            # capacitor), so the reader raises it only to pulse. The OS may still assert
            # it while opening, which no request made here can prevent.
            hold_dtr = self._reset_mode != "dtr"
            s.dtr = hold_dtr
            s.rts = False
            buf = b""  # a partial line from a dead handle must not prefix the next one
            was_open = False
            try:
                with s:  # SerialBase.__enter__ opens the configured port
                    try:
                        if hold_dtr:
                            s.dtr = False
                    except OSError as e:
                        # No modem lines (e.g. a pty): pyserial's own open ignores the same errors.
                        if e.errno not in (errno.EINVAL, errno.ENOTTY):
                            raise
                    ticket = self._claim_reset()
                    if ticket:
                        # Before the reset, and before __enter__ is released, so the
                        # re-enumeration the reset causes is clipped.
                        with self._outage_lock:
                            self._ignore_before = time.monotonic() + RESET_GRACE
                    self._mark_connected()
                    was_open = True
                    if ticket:
                        # A reset() that waited out a dropped link lands here: what was
                        # queued before the drop belongs to the old boot.
                        self.drain()
                        self._pulse(s, ticket)
                    while not self._stop.is_set():
                        if ticket := self._claim_reset():  # asked for by reset()
                            if not self._port_trusted():
                                raise serial.SerialException("port is no longer the board's")
                            with self._outage_lock:
                                self._ignore_before = time.monotonic() + RESET_GRACE
                            self.drain()
                            buf = b""  # the line it cut off belongs to the old boot
                            self._pulse(s, ticket)
                        chunk = s.read(256)
                        if not chunk:
                            # macOS keeps returning b"" from a vanished tty
                            # instead of raising.
                            if not os.path.exists(self.port):
                                raise serial.SerialException("port vanished")
                            continue
                        buf += chunk
                        while b"\n" in buf:
                            raw, buf = buf.split(b"\n", 1)
                            self._emit(raw)
            except (serial.SerialException, OSError):
                self._mark_lost()
                if was_open:
                    self._note_missing()  # a handle that died: the name may change hands now
                time.sleep(0.1)

    def _node(self) -> tuple[int, int] | None:
        try:
            st = self._stat(self.port)
        except OSError:
            return None
        return (st.st_dev, st.st_ino)

    def _note_missing(self) -> None:
        """The port vanished: no earlier trust answer holds any more."""
        self._trusted_node = None
        if self._identity is not None:
            self._identity.note_missing()

    def _follow_port(self) -> None:
        """Reopen the board under its new tty name once it has been missing a while."""
        if self._identity is None:
            return
        now = time.monotonic()
        if self._missing_since is None:
            self._missing_since = now
        if now - self._missing_since <= PORT_FOLLOW_AFTER or now < self._next_follow:
            return
        self._move_to_board()

    def _port_trusted(self) -> bool:
        """With an identity: whether the name about to be opened or pulsed is the board's.

        A True answer is reused only for the same device node (`st_dev`, `st_ino`) and until the
        port is missed; a failed stat, another node or a missed port asks the identity afresh. A
        False one is kept for `_FOLLOW_EVERY` seconds, so a wrong name is not listed every 0.1 s.
        A name that is not the board's sends the reader to look for the board. Without an
        identity: True.
        """
        identity = self._identity
        if identity is None:
            return True
        node = self._node()
        if node is not None and node == self._trusted_node:
            return True
        now = time.monotonic()
        if now < self._distrust_until:
            return False
        if identity.trust(self.port):
            self._trusted_node = node
            return True
        self._trusted_node = None
        self._distrust_until = now + _FOLLOW_EVERY
        self._move_to_board()
        return False

    def _move_to_board(self) -> None:
        """Ask the identity where the board is; take another existing tty it names."""
        if self._identity is None:
            return
        self._next_follow = time.monotonic() + _FOLLOW_EVERY
        try:
            new = self._identity.follow()
        except Exception:  # a failing lookup must not kill the reader
            return
        if new and new not in twins(self.port) and os.path.exists(new):
            ui.info(f"port moved: {self.port} → {new}")
            self.port = new
            self._missing_since = None
            self._trusted_node = None
            self._distrust_until = 0.0

    @property
    def current_port(self) -> str:
        """The port the reader opens now: `port`, or where it followed the board to."""
        return self.port

    def _pulse(self, s: serial.Serial, ticket: int) -> None:
        """Reset the board, serving every request up to `ticket` (read before the pulse)."""
        # Bytes the driver still holds were sent by the old boot; read after the pulse
        # they would pass for the new one (a USB-serial bridge keeps them across a reset).
        s.reset_input_buffer()
        (_dtr_reset if self._reset_mode == "dtr" else _hard_reset)(s)
        with self._resets:
            self._boot_end = time.monotonic()
            self._reset_served = max(self._reset_served, ticket)
            self._resets.notify_all()


def _hard_reset(s: serial.Serial) -> None:
    """Reset into the app on the already-open port (esptool's USB-JTAG hard reset).

    RTS pulls EN low while DTR stays deasserted, so the chip boots from flash.
    `espflash reset` is not used: it enters the bootloader first, and on a native
    USB Serial/JTAG port its closing reset leaves the chip in download mode.
    The reader is already listening, so the boot banner is captured.
    """
    s.dtr = False
    s.rts = True
    time.sleep(0.2)
    s.rts = False
    time.sleep(0.2)


def _dtr_reset(s: serial.Serial) -> None:
    """Pulse DTR, which classic auto-reset bridges (CH340, FT232) couple to RESET."""
    s.rts = False
    s.dtr = True
    time.sleep(0.1)
    s.dtr = False
    time.sleep(0.2)
