"""One identity per board, and the one resolver every port choice goes through.

After a SmartUSBHub cut a board's tty may return under a new name while another board takes the
old one. So a flash, a hook's `{port}`, a prompt, a teardown command and the serial reader's
open/reopen/reset pulse only ever use a tty whose identity is confirmed: by MAC (a detected
board) or by USB location (learned in a hub example, in `hub_map.port_path` form).

Imports only `device` and `config`; never `runner`, `status` or `remote`. No I/O happens while
`BoardIdentity.lock` is held: the lock only copies or sets fields.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from . import device, ui
from .config import Board
from .device import RESET_GRACE, Device, port_path

if TYPE_CHECKING:
    from .runner import Options


@dataclass
class BoardIdentity:
    key: str
    chip: str
    mac: str | None = None  # lower-case; None for detect = false boards
    location: str | None = None  # port_path form; learned in a hub example
    tty: str | None = None  # last confirmed tty
    confirmed: bool = False
    # Set by `unconfirm()` for a detected board: the next detection must find this MAC again.
    pinned: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)


def still_fits(
    board: Board, opts: Options, d: Device, exists: Callable[[str], bool] | None = None
) -> bool:
    """Whether the cached device `d` can serve `board` without looking for it again.

    The rule for a board with no learned USB location (the non-hub path).
    """
    if not ((exists or os.path.exists)(d.port) and device.matches(board, d)):
        return False
    # An undetected board has no MAC, so a matching chip proves nothing: two
    # same-chip boards would share a port. Only the port it was found by counts.
    if board.detect:
        return d.mac is not None  # found by espflash, not by port or USB identity
    if opts.port is not None:
        return d.port == opts.port
    if board.usb_id is not None:
        # The same rule as `wait_for_usb`: exactly one match, or ask which one.
        return device.usb_ports(board.usb_id, board.usb_serial) == [d.port]
    return False


class Resolver:
    """The only way to choose or check a board's tty."""

    def __init__(
        self,
        ident: BoardIdentity,
        *,
        lister: Callable[[], Iterable[Any]] | None = None,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
        poll: float = 0.1,
        fits: Callable[[Board, Options, Device], bool] | None = None,
        usb_id: str | None = None,
        usb_serial: str | None = None,
    ) -> None:
        self.ident = ident
        # The board's configured USB identity; `cached`/`confirm` refresh it from the board.
        self.usb_id = usb_id
        self.usb_serial = usb_serial
        # The no-location reuse rule; `None` means `still_fits`. The runner passes its own.
        self.fits = fits
        # `None` means the `device` / `time` defaults, looked up at call time.
        self.lister = lister
        self.sleep = sleep
        self.clock = clock
        self.poll = poll

    # -- plumbing -------------------------------------------------------------------------

    def _location_of(self, tty: str) -> str | None:
        found = (
            device.location_of(tty) if self.lister is None else device.location_of(tty, self.lister)
        )
        return None if found is None else port_path(found)

    def _port_at(self, location: str) -> str | None:
        """The tty at `location` that carries the configured USB identity."""
        if self.lister is None:
            return device.port_at(location, accept=self._usb_ok)
        return device.port_at(location, self.lister, accept=self._usb_ok)

    def _usb_ok(self, tty: str) -> bool:
        """Whether `tty` carries the configured USB identity (always, when none is configured)."""
        if self.usb_id is None:
            return True
        if self.lister is None:
            return device.port_matches_usb(tty, self.usb_id, self.usb_serial)
        return device.port_matches_usb(tty, self.usb_id, self.usb_serial, self.lister)

    @staticmethod
    def _usb_wanted(board: Board) -> str:
        """The configured USB identity in words: `vid:pid`, plus `/serial` when one is set."""
        return f"{board.usb_id}/{board.usb_serial}" if board.usb_serial else f"{board.usb_id}"

    def _usb_found(self, tty: str) -> str:
        found = (
            device.usb_identity_of(tty)
            if self.lister is None
            else device.usb_identity_of(tty, self.lister)
        )
        if found is None:
            return "without a USB VID:PID"
        return f"{found[0]}/{found[1]}"

    def _usb_what(self, tty: str) -> str:
        """What `tty` is, in words, when it does not carry the configured USB identity."""
        if not device.is_listed(tty, self.lister):
            return "not listed by pyserial"
        return self._usb_found(tty)

    def check_before_flash(self, board: Board, port: str) -> None:
        """Refuse a port that is the hub, or (with a `usb_id`) does not carry the identity.

        Every board: never the hub's control port (a cached tty may have become it); fail-open
        on a listing error. A detected board is proven by its MAC, so its USB identity is not
        checked; a `detect = false` board's is, fail-closed.
        """
        self._refuse_hub(port)
        if board.detect:
            return
        self.usb_id, self.usb_serial = board.usb_id, board.usb_serial
        if board.usb_id is None:
            return
        try:
            ok = self._usb_ok(port)
            what = "" if ok else self._usb_what(port)
        except Exception as e:
            raise device.PortRequired(
                f"{board.name}: cannot list USB ports to verify {port} ({e})"
            ) from e
        if not ok:
            raise device.PortRequired(
                f"{board.name}: {port} is {what}, not {self._usb_wanted(board)}; "
                "nothing was flashed"
            )

    def _follow_location(self, d: Device) -> None:
        """The confirmed device's own location replaces a learned one; none readable forgets it."""
        with self.ident.lock:
            has_location = self.ident.location is not None
        if not has_location:
            return
        found = self._location_of(d.port)
        if found is None:
            self.forget_location()
        else:
            self.learn_location(found)

    def _nap(self) -> None:
        (self.sleep or time.sleep)(self.poll)

    # -- transitions ----------------------------------------------------------------------

    def learned(self, d: Device) -> None:
        """A tty was detected, probed or taken as given: remember it, confirmed."""
        with self.ident.lock:
            self.ident.tty = d.port
            if d.mac is not None:
                self.ident.mac = d.mac.lower()
            self.ident.confirmed = True
            self.ident.pinned = False

    def forget_location(self) -> None:
        """The board's location could not be read this time: no stale one may stand in."""
        with self.ident.lock:
            self.ident.location = None

    def learn_location(self, location: str) -> None:
        with self.ident.lock:
            self.ident.location = port_path(location)

    def unconfirm(self) -> None:
        """A hub switch or a move: the old tty may belong to another board from now on."""
        with self.ident.lock:
            self.ident.confirmed = False
            self.ident.pinned = self.ident.mac is not None

    def note_missing(self) -> None:
        """The reader saw its port vanish."""
        with self.ident.lock:
            self.ident.confirmed = False

    def _seen(self, tty: str) -> None:
        with self.ident.lock:
            self.ident.tty = tty
            # A detected board the hub cut is confirmed by its MAC, which only `confirm` reads.
            if not self.ident.pinned:
                self.ident.confirmed = True

    # -- flash path -----------------------------------------------------------------------

    def cached(self, board: Board, opts: Options) -> Device | None:
        """The confirmed device when it can be reused without a look; else None."""
        self.usb_id, self.usb_serial = board.usb_id, board.usb_serial
        with self.ident.lock:
            tty, confirmed = self.ident.tty, self.ident.confirmed
            location, mac, chip = self.ident.location, self.ident.mac, self.ident.chip
        if not confirmed or tty is None:
            return None
        d = Device(tty, chip, mac)
        if location is None:
            return d if (self.fits or still_fits)(board, opts, d) else None
        # An injected rule (the runner's) answers "does it still exist"; else the port must.
        there = os.path.exists(tty) if self.fits is None else self.fits(board, opts, d)
        if there and self._location_of(tty) == location and self._usb_ok(tty):
            return d
        return None

    def confirm(
        self,
        board: Board,
        opts: Options,
        *,
        detect: Callable[..., Device] | None = None,
        detect_usb: Callable[..., Device] | None = None,
        probe: Callable[[str], tuple[Device | None, str]] | None = None,
    ) -> Device:
        """The board's device, with its identity confirmed; errors keep their device types."""
        d = self.cached(board, opts)
        if d is not None:
            return d
        with self.ident.lock:
            location, mac, pinned = self.ident.location, self.ident.mac, self.ident.pinned
        if location is None:
            d = self._plain(board, opts, mac if pinned else None, detect, detect_usb)
        else:
            d = self._at_location(board, opts, location, mac, detect, probe)
        self.learned(d)
        self._follow_location(d)
        return d

    def _plain(
        self,
        board: Board,
        opts: Options,
        pin: str | None,
        detect: Callable[..., Device] | None,
        detect_usb: Callable[..., Device] | None,
    ) -> Device:
        """No location learned: `--port`, a MAC, a USB identity, exactly as before."""
        if board.detect:
            if pin is not None and board.mac is None:
                board = replace(board, mac=pin)  # the board the last example used
            return (detect or device.wait_for)(
                board, opts.port, timeout=opts.detect_timeout, unique=opts.unique_board
            )
        port = opts.port
        if port is None and board.usb_id is not None:
            return (detect_usb or device.wait_for_usb)(board, timeout=opts.detect_timeout)
        if port is None:
            raise device.PortRequired(f"{board.name} cannot be detected; pick its port with --port")
        self._refuse_hub(port)
        ui.info(f"Using {port} for {board.name} (not detected: {board.chip})")
        return Device(port=port, chip=device.normalize_chip(board.chip), mac=None)

    def _refuse_hub(self, port: str) -> None:
        """A `--port` is taken as given, so the SmartUSBHub control port is ruled out here."""
        if self.lister is None:
            device.refuse_hub_port(port)
        else:
            device.refuse_hub_port(port, self.lister)

    def _at_location(
        self,
        board: Board,
        opts: Options,
        location: str,
        mac: str | None,
        detect: Callable[..., Device] | None,
        probe: Callable[[str], tuple[Device | None, str]] | None,
    ) -> Device:
        """A learned location: `--port` only while it sits there, else the tty that does.

        One deadline for the whole search: the location lookup, the probe there and the
        fallback detection all share `opts.detect_timeout`.
        """
        deadline = None if opts.detect_timeout is None else self._now() + opts.detect_timeout
        port = opts.port
        candidate = port if port is not None and self._location_of(port) == location else None
        if candidate is not None:
            self._refuse_hub(candidate)
        if candidate is not None and not self._usb_ok(candidate):
            usb = self._usb_wanted(board)
            raise device.PortRequired(
                f"{board.name}: the port at its USB location {location} is "
                f"{self._usb_found(candidate)}, not {usb}"
            )
        if candidate is None:
            candidate = self._port_at(location)
            if candidate is not None and port is not None:
                ui.info(f"port moved: {port} → {candidate}")
        if candidate is None:
            other = (
                device.port_at(location)
                if self.lister is None
                else device.port_at(location, self.lister)
            )
            if other is not None and not self._usb_ok(other):
                usb = self._usb_wanted(board)
                raise device.PortRequired(
                    f"{board.name}: the port at its USB location {location} is "
                    f"{self._usb_found(other)}, not {usb}"
                )
        macless = board.detect and mac is None and board.mac is None
        if candidate is None and macless:
            return self._await_at_location(board, location, None, probe, deadline)
        if candidate is None and board.detect and mac is not None:
            # Nothing at the location: wait for this MAC, wherever the board is plugged in now.
            pinned = board if board.mac is not None else replace(board, mac=mac)
            return self._wait_for_mac(pinned, opts, location, deadline, detect)
        if candidate is None:
            raise device.PortRequired(
                f"{board.name}: no port at its USB location {location}; "
                "the board is absent or not yet back"
            )
        chip = device.normalize_chip(board.chip)
        if not board.detect:
            ui.info(f"Using {candidate} for {board.name} (at USB location {location})")
            return Device(port=candidate, chip=chip, mac=None)
        if macless:
            return self._await_at_location(board, location, candidate, probe, deadline)
        # no probe starts at or after the deadline: the lookups above may have used it up
        found = None if self._past(deadline) else (probe or device.probe)(candidate)[0]
        if (
            found is not None
            and found.chip == chip
            and (mac is None or found.mac == mac)
            and device.matches(board, found)
        ):
            ui.info(f"Detected {found.chip} on {found.port} (MAC {found.mac})")
            return found
        # Not the board (or no answer yet): wait for this MAC, never take another board.
        pinned = board if mac is None or board.mac is not None else replace(board, mac=mac)
        return self._wait_for_mac(pinned, opts, location, deadline, detect)

    def _wait_for_mac(
        self,
        pinned: Board,
        opts: Options,
        location: str,
        deadline: float | None,
        detect: Callable[..., Device] | None,
    ) -> Device:
        """`wait_for` this MAC with the time left; out of time, say the budget that was set."""
        try:
            return (detect or device.wait_for)(
                pinned, None, timeout=self._left(deadline), unique=opts.unique_board
            )
        except device.NoBoardInTime as e:
            assert opts.detect_timeout is not None  # no deadline, no timeout
            raise device.NoBoardInTime(
                f"{e} ({opts.detect_timeout:g} s in all, shared with the search at USB "
                f"location {location})"
            ) from e

    def _await_at_location(
        self,
        board: Board,
        location: str,
        first: str | None,
        probe: Callable[[str], tuple[Device | None, str]] | None,
        deadline: float | None,
    ) -> Device:
        """A detected board of no known MAC: only a tty at its location, probed, may be taken.

        Open detection would take any same-chip board, so none is run. The wait ends at the
        caller's `deadline` (None waits forever); no probe starts at or after it.
        """
        chip = device.normalize_chip(board.chip)
        why = "the board is absent or not yet back"
        warned = False
        wrong_chip: str | None = None  # as in `wait_for`: not probed again until it goes
        candidate = first
        ui.info(f"Waiting for {board.name} at USB location {location} (no MAC known)...")
        while True:
            if candidate is None:
                candidate = self._port_at(location)  # may be slow: the deadline comes after it
            if self._past(deadline):
                break  # checked right before a probe: none starts late (a running one may overrun)
            if candidate != wrong_chip:
                wrong_chip = None  # gone, or another name: probe whatever is there now
            if candidate is None:
                why = "the board is absent or not yet back"
            elif candidate != wrong_chip:
                found, err = (probe or device.probe)(candidate)
                if found is not None and found.chip == chip and device.matches(board, found):
                    ui.info(f"Detected {found.chip} on {found.port} (MAC {found.mac})")
                    return found
                if found is not None:
                    why = f"{candidate} answers as {found.chip}, not {chip}"
                    wrong_chip = candidate  # no MAC here: only the chip can be wrong
                elif err == device.BUSY:
                    why = f"{candidate} is {device.BUSY}"
                    if not warned:
                        ui.warn(f"{board.name}: {candidate} is {device.BUSY}; waiting")
                        warned = True
                else:
                    why = f"{candidate} does not answer ({err})"
            if self._past(deadline):
                break  # no nap past the deadline either
            self._nap()
            candidate = None  # the name may change: read it again
        raise device.PortRequired(
            f"{board.name}: the board at its USB location {location} cannot be "
            f"confirmed without a MAC ({why})"
        )

    def _now(self) -> float:
        return (self.clock or time.monotonic)()

    def _past(self, deadline: float | None) -> bool:
        return deadline is not None and self._now() >= deadline

    def _left(self, deadline: float | None) -> float | None:
        """The time left until `deadline` for a fallback `wait_for`; never negative."""
        return None if deadline is None else max(0.0, deadline - self._now())

    # -- hooks, prompts, teardown ---------------------------------------------------------

    def current_tty(self, *, wait: bool) -> str | None:
        """The confirmed tty now; with a location, the one there, polled for up to RESET_GRACE."""
        with self.ident.lock:
            location, tty, confirmed = self.ident.location, self.ident.tty, self.ident.confirmed
        if location is None:
            return tty if confirmed else None
        found = None
        for _ in range(max(1, round(RESET_GRACE / self.poll)) if wait else 1):
            found = self._port_at(location)
            if found is not None:
                break
            if wait:
                self._nap()
        if found is None:
            self.note_missing()
            return None
        self._seen(found)
        return found

    # -- serial reader --------------------------------------------------------------------

    def trust(self, tty: str) -> bool:
        """Whether `tty` may be opened or pulsed: it is the board's, by location or by name."""
        with self.ident.lock:
            location, known = self.ident.location, self.ident.tty
        if location is None:
            return tty == known
        if self._location_of(tty) != location or not self._usb_ok(tty):
            return False
        self._seen(tty)
        return True

    def follow(self) -> str | None:
        """Where the board is now, by its location; None if absent or no location is known."""
        with self.ident.lock:
            location = self.ident.location
        return None if location is None else self._port_at(location)
