"""Find the board under test: poll serial ports, then ask espflash which chip answers."""

from __future__ import annotations

import os
import re
import subprocess
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from serial.tools import list_ports

from .config import Board
from .ui import info, warn

# Espressif native USB Serial/JTAG, plus the common USB-UART bridges on dev boards.
KNOWN_VIDS = {0x303A, 0x10C4, 0x1A86, 0x0403}
PORT_PREFIXES = ("/dev/cu.usbmodem", "/dev/cu.usbserial", "/dev/ttyUSB", "/dev/ttyACM")

# SmartUSBHub control port (a WCH CH32 CDC device): it speaks its own protocol, never a board.
HUB_USB_ID: tuple[int, int] = (0x1A86, 0xFE0C)
HUB_NOT_A_BOARD = "SmartUSBHub control port, not a board"

# espflash parses this as a clap bool: only "true" / "false" are accepted, not "1".
ESPFLASH_ENV = {**os.environ, "ESPFLASH_SKIP_UPDATE_CHECK": "true"}
PROBE_TIMEOUT = 30.0  # seconds `espflash board-info` may take before a probe gives up

# A chip reset re-enumerates a native USB port: it vanishes and returns within a second or two.
# Outages that end inside this window after the hard reset are the reset itself. Lives here so
# the identity resolver and the serial reader share one value.
RESET_GRACE = 5.0


@dataclass(frozen=True)
class Device:
    port: str
    chip: str
    mac: str | None


class MissingTool(RuntimeError):
    """A required external program cannot be run; no later example can fare better."""


class PortRequired(RuntimeError):
    """An undetected board's port cannot be inferred; only `--port` can settle it."""


class NoBoardInTime(RuntimeError):
    """No matching board showed up before the detection deadline."""


class AmbiguousBoard(RuntimeError):
    """Several attached boards fit and nothing tells them apart; only `mac` can."""


def missing_tool(tool: str, e: OSError) -> MissingTool:
    """Build the one-line message for a `tool` that is absent or not executable."""
    msg = f"cannot run {tool!r} ({e.strerror or e})"
    if tool == "espflash" and isinstance(e, FileNotFoundError):
        msg += "; install it with `cargo install espflash`"
    return MissingTool(msg)


def is_hub_port(vid: int | None, pid: int | None) -> bool:
    """True for the USB identity of a SmartUSBHub control port."""
    return (vid, pid) == HUB_USB_ID


def cu_name(name: str) -> str:
    """macOS lists a device as tty.* and cu.*; cu.* is the one to open."""
    return name.replace("/dev/tty.", "/dev/cu.", 1) if name.startswith("/dev/tty.") else name


def twins(name: str) -> set[str]:
    """`name` with its macOS tty.*/cu.* twin."""
    other = name.replace("/dev/cu.", "/dev/tty.", 1) if name.startswith("/dev/cu.") else name
    return {name, cu_name(name), other}


def _names(port: str) -> set[str]:
    """`port`, its realpath and their tty.*/cu.* twins."""
    return twins(port) | twins(os.path.realpath(port))


def _listing(lister: Callable[[], Iterable[Any]] | None) -> Iterable[Any]:
    """The listed ports; `None` reads `list_ports.comports` now, so a replaced one is seen."""
    return (lister or list_ports.comports)()


def is_listed(port: str, lister: Callable[[], Iterable[Any]] | None = None) -> bool:
    """Whether pyserial lists `port` (or its tty/cu twin) at all; a failing listing raises."""
    names = _names(port)
    return any(getattr(p, "device", None) in names for p in _listing(lister))


def location_of(port: str, lister: Callable[[], Iterable[Any]] | None = None) -> str | None:
    """The USB location of `port` (or of its tty/cu twin); None if unlisted or unknown."""
    names = _names(port)
    for p in _listing(lister):
        if getattr(p, "device", None) in names and getattr(p, "location", None):
            return str(p.location)
    return None


def port_path(location: str) -> str:
    """The physical USB port of a pyserial location: `1-1.3:1.0` and `1-1.3` are both `1-1.3`.

    pyserial appends the configuration and interface (`:1.0`) for some drivers (usb-serial bridges
    on `ttyUSB*`) but not for others (CDC ACM on `ttyACM*`), so a board is matched by its port.
    """
    return location.split(":", 1)[0]


def port_at(
    location: str,
    lister: Callable[[], Iterable[Any]] | None = None,
    *,
    accept: Callable[[str], bool] | None = None,
) -> str | None:
    """The port to open for the board at USB `location`, or None; `cu.*` over `tty.*`.

    With `accept`, the first port at the location that passes it.
    """
    names = {
        p.device
        for p in _listing(lister)
        if getattr(p, "location", None)
        and port_path(p.location) == port_path(location)
        and not _is_hub_entry(p)
    }
    ports = sorted(d for d in names if not (d.startswith("/dev/tty.") and cu_name(d) in names))
    if accept is None:
        return ports[0] if ports else None
    return next((d for d in ports if accept(d)), None)


def _is_hub_entry(p: Any) -> bool:
    return is_hub_port(getattr(p, "vid", None), getattr(p, "pid", None))


def _is_hub_device(port: str, lister: Callable[[], Iterable[Any]] | None = None) -> bool:
    names = _names(port)
    try:
        entries = _listing(lister)
        return any(_is_hub_entry(p) and names & _names(p.device) for p in entries)
    except Exception:  # an unreadable port list is no reason to refuse a probe
        return False


def refuse_hub_port(port: str, lister: Callable[[], Iterable[Any]] | None = None) -> None:
    """Raise `PortRequired` for a SmartUSBHub control port; a failing listing lets it pass."""
    if _is_hub_device(port, lister):
        raise PortRequired(
            f"{port} is a SmartUSBHub control port, not a board; pick the board's port"
        )


def candidate_ports() -> list[str]:
    ports = []
    for p in list_ports.comports():
        if _is_hub_entry(p):
            continue
        if p.vid in KNOWN_VIDS or p.device.startswith(PORT_PREFIXES):
            # macOS lists each device as tty.* and cu.*; cu.* is the one to open.
            if p.device.startswith("/dev/tty.") and os.path.exists(
                p.device.replace("/dev/tty.", "/dev/cu.")
            ):
                continue
            ports.append(p.device)
    return sorted(ports)


def normalize_chip(raw: str) -> str:
    """`ESP32-S3`, `esp32s3 (revision v0.2)` -> `esp32s3`."""
    return raw.split("(")[0].strip().lower().replace("-", "")


def parse_board_info(text: str) -> tuple[str | None, str | None]:
    chip = re.search(r"Chip type:\s*(.+)", text)
    mac = re.search(r"MAC address:\s*([0-9A-Fa-f:]{17})", text)
    return (
        normalize_chip(chip.group(1)) if chip else None,
        mac.group(1).lower() if mac else None,
    )


# Another process holds the port (a parallel bench session, a running flash, a
# monitor): espflash fails to take the lock before it touches the chip.
BUSY = "port held by another process"
_BUSY_MARKERS = ("unable to acquire exclusive lock", "resource busy")


def probe_error(text: str) -> str:
    """Condense espflash's failure output to one line; `BUSY` for a locked port."""
    lowered = text.lower()
    if any(m in lowered for m in _BUSY_MARKERS):
        return BUSY
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    errors = [ln for ln in lines if "error" in ln.lower()]
    return (errors or lines or ["no output"])[-1]


def probe(port: str) -> tuple[Device | None, str]:
    """Ask espflash which chip answers on `port`; on failure return espflash's error.

    Raises `MissingTool` when espflash itself cannot be run. A SmartUSBHub control port is
    never probed: it is not a board, and espflash would only disturb it.
    """
    if _is_hub_device(port):
        return None, HUB_NOT_A_BOARD
    try:
        out = subprocess.run(
            ["espflash", "board-info", "--port", port, "--non-interactive"],
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT,
            env=ESPFLASH_ENV,
        )
    except subprocess.TimeoutExpired:
        return None, "espflash board-info timed out"
    except (FileNotFoundError, PermissionError) as e:
        # Not a per-port error: `wait_for` would retry it forever.
        raise missing_tool("espflash", e) from e
    text = out.stdout + out.stderr
    chip, mac = parse_board_info(text)
    if chip:
        return Device(port=port, chip=chip, mac=mac), ""
    return None, probe_error(text)


def matches(board: Board, device: Device) -> bool:
    if device.chip != normalize_chip(board.chip):
        return False
    return board.mac is None or device.mac == board.mac.lower()


def usb_ports(usb_id: str, usb_serial: str | None = None) -> list[str]:
    """Ports whose USB `vid:pid` (and serial number, if given) match; on macOS the cu.* twin."""
    vid, pid = (int(part, 16) for part in usb_id.split(":"))
    found = []
    for p in list_ports.comports():
        if p.vid != vid or p.pid != pid or _is_hub_entry(p):
            continue
        if usb_serial is not None and p.serial_number != usb_serial:
            continue
        if p.device.startswith("/dev/tty.") and os.path.exists(
            p.device.replace("/dev/tty.", "/dev/cu.")
        ):
            continue
        found.append(p.device)
    return sorted(found)


def usb_identity_of(
    port: str, lister: Callable[[], Iterable[Any]] | None = None
) -> tuple[str, str | None] | None:
    """The listed `("vid:pid", serial)` of `port` (or its tty/cu twin); None without a VID:PID."""
    names = _names(port)
    for p in _listing(lister):
        vid, pid = getattr(p, "vid", None), getattr(p, "pid", None)
        if getattr(p, "device", None) in names and vid is not None and pid is not None:
            return f"{vid:04x}:{pid:04x}", getattr(p, "serial_number", None)
    return None


def port_matches_usb(
    port: str,
    usb_id: str,
    usb_serial: str | None = None,
    lister: Callable[[], Iterable[Any]] | None = None,
) -> bool:
    """Whether the listed entry for `port` has this `vid:pid` (and serial, when given)."""
    vid, pid = (int(part, 16) for part in usb_id.split(":"))
    names = _names(port)
    for p in _listing(lister):
        if getattr(p, "device", None) not in names or _is_hub_entry(p):
            continue
        if getattr(p, "vid", None) != vid or getattr(p, "pid", None) != pid:
            continue
        if usb_serial is None or getattr(p, "serial_number", None) == usb_serial:
            return True
    return False


def _no_board(board: Board, timeout: float | None, detail: str = "") -> NoBoardInTime:
    msg = f"no {board.name} ({board.chip}) found within {timeout:g} s"
    return NoBoardInTime(f"{msg}; {detail}" if detail else msg)


def wait_for_usb(
    board: Board,
    poll: float = 0.25,
    ports_fn: Callable[[str, str | None], list[str]] = usb_ports,
    sleep_fn: Callable[[float], None] = time.sleep,
    timeout: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> Device:
    """Block until exactly one port carries the board's USB identity; Ctrl-C aborts.

    Never runs espflash. Several matches raise `PortRequired`: a serial number
    (`usb_serial`) or `--port` must tell them apart.
    With `timeout` seconds given, `NoBoardInTime` ends the wait.
    """
    assert board.usb_id is not None
    deadline = None if timeout is None else clock() + timeout
    asked = False
    while True:
        ports = ports_fn(board.usb_id, board.usb_serial)
        if len(ports) == 1:
            info(f"Detected {board.name} on {ports[0]} (USB {board.usb_id})")
            return Device(port=ports[0], chip=normalize_chip(board.chip), mac=None)
        if len(ports) > 1:
            raise PortRequired(
                f"{len(ports)} ports match USB {board.usb_id} ({', '.join(ports)}); "
                "set usb_serial for the board or pass --port"
            )
        if not asked:
            info(f"Please plug in the test device: {board.name} (USB {board.usb_id})")
            asked = True
        if deadline is not None and clock() >= deadline:
            raise _no_board(board, timeout)
        sleep_fn(poll)


SLEEP_HINT = (
    "No ESP answers on the port. If the board is in deep sleep (native USB is off while it "
    "sleeps), put it in download mode: hold BOOT, tap RESET, release BOOT. Or replug it."
)


def _detected(board: Board, device: Device) -> str:
    pinned = ", pinned by bench.local.toml" if board.mac_source else ""
    return f"Detected {device.chip} on {device.port} (MAC {device.mac}{pinned})"


def wait_for(
    board: Board,
    port: str | None = None,
    poll: float = 0.25,
    ports_fn: Callable[[], list[str]] = candidate_ports,
    probe_fn: Callable[[str], tuple[Device | None, str]] = probe,
    sleep_fn: Callable[[float], None] = time.sleep,
    timeout: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    unique: bool = False,
) -> Device:
    """Block until a matching board answers; Ctrl-C aborts.

    Raises `MissingTool` when espflash cannot be run.
    With `timeout` seconds given, raises `NoBoardInTime` at the deadline.
    No probe starts after the deadline; a probe already running may overrun it.

    A port with the wrong chip is skipped until it disappears (board swapped).
    A port held by another process (a parallel session) is skipped while it stays
    held and never counts as a silent board; with `port` given, that means waiting.
    The lock is only held while a session reads its port, so two boards with the
    same chip should be told apart by `mac` in bench/bench.local.toml.
    A port where no chip answers is retried: a sleeping or resetting board
    re-enumerates and may answer on a later attempt.

    With `unique` (and neither `mac` nor `port` given) the first match is not enough:
    every listed port is probed, and a second match raises `AmbiguousBoard`.
    A match is returned only once every other port is a wrong chip, so a busy or
    silent port blocks the decision until it resolves or the deadline names it.
    """
    if port is not None:
        refuse_hub_port(port)
    info(f"Checking for {board.name} ({board.chip})...")
    deadline = None if timeout is None else clock() + timeout
    asked = False
    hinted = False
    wrong_chip: set[str] = set()
    busy: set[str] = set()
    silent: dict[str, str] = {}  # port -> last error already reported
    guard = unique and board.mac is None and port is None
    matched: dict[str, Device] = {}  # `guard` only: matches found so far, not probed again
    misses = 0

    def out_of_time(ports: list[str]) -> NoBoardInTime:
        left = [p for p in ports if p not in matched and p not in wrong_chip]
        if not guard or not left:
            return _no_board(board, timeout)
        state = ", ".join(f"{p} ({'busy' if p in busy else 'no answer'})" for p in left)
        return _no_board(board, timeout, f"unresolved: {state}")

    while True:
        ports = [port] if port else ports_fn()
        ports = [p for p in ports if os.path.exists(p)]
        # Forget ports that went away, so a swapped or replugged board is probed again.
        wrong_chip &= set(ports)
        busy &= set(ports)
        matched = {p: d for p, d in matched.items() if p in ports}
        silent = {p: e for p, e in silent.items() if p in ports}
        for p in ports:
            if deadline is not None and clock() >= deadline:
                raise out_of_time(ports)
            if p in wrong_chip or p in matched:
                continue
            device, error = probe_fn(p)
            if device and matches(board, device):
                if guard:
                    matched[p] = device
                    continue
                info(_detected(board, device))
                return device
            if error == BUSY:
                if p not in busy:
                    busy.add(p)
                    warn(f"{p}: in use by another process — waiting until it is released")
                continue
            if p in busy:
                busy.discard(p)
                silent.pop(p, None)
            if device:
                wrong_chip.add(p)
                pin = (
                    f"; pinned MAC {board.mac} ({board.mac_source or 'bench.toml'})"
                    if board.mac
                    else ""
                )
                warn(
                    f"{p}: found {device.chip} (MAC {device.mac}), "
                    f"expected {board.name}{pin} — swap the board"
                )
                continue
            misses += 1
            if silent.get(p) != error:
                warn(f"{p}: no answer yet ({error}) — retrying")
                silent[p] = error
            if misses >= 2 and not hinted:
                info(SLEEP_HINT)
                hinted = True
        if len(matched) >= 2:
            raise AmbiguousBoard(
                f"{len(matched)} {board.chip} boards attached ({', '.join(sorted(matched))}); "
                "pin one with `mac` in bench/bench.local.toml"
            )
        if len(matched) == 1 and all(p in matched or p in wrong_chip for p in ports):
            (device,) = matched.values()
            info(_detected(board, device))
            return device
        if not ports and not asked:
            info(f"Please plug in the test device: {board.name}")
            asked = True
        if deadline is not None and clock() >= deadline:
            raise out_of_time(ports)
        sleep_fn(poll)
