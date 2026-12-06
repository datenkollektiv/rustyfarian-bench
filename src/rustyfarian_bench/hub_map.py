"""Which hub channel feeds which USB location: learned once, kept in a small TOML file.

`learn` switches each powered channel off in turn and sees which USB location vanishes; the
file then lets a step name a board's channel from the location its port reports.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import time
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import device, status
from .config import ConfigError
from .device import port_path as port_path
from .hub import CHANNELS, HubError, SmartUSBHub


class HubMapError(HubError):
    """The channel map is stale, or learning it would give a wrong answer."""


@dataclass(frozen=True)
class HubMap:
    hub_serial: str
    channels: dict[int, str | None]


def default_path() -> Path:
    """`/etc/rustyfarian-bench/hub-map.toml` on Linux (the bench host), else under `~/.config`."""
    if sys.platform.startswith("linux"):
        return Path("/etc/rustyfarian-bench/hub-map.toml")
    return Path.home() / ".config" / "rustyfarian-bench" / "hub-map.toml"


def load(path: Path) -> HubMap | None:
    """The map in `path`; None when the file is missing, `ConfigError` when it is malformed."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ConfigError(f"{path}: cannot read the hub map ({e.strerror or e})") from e
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise ConfigError(f"{path}: not valid TOML ({e})") from e
    serial = data.get("hub_serial")
    table = data.get("channels", {})
    if not isinstance(serial, str) or not isinstance(table, dict):
        raise ConfigError(f'{path}: expected `hub_serial = "..."` and a [channels] table')
    channels: dict[int, str | None] = dict.fromkeys(CHANNELS)
    for key, location in table.items():
        if key not in {str(c) for c in CHANNELS} or not isinstance(location, str):
            raise ConfigError(f'{path}: bad channel entry {key!r}; use `1 = "1-1.1"` (1..4)')
        channels[int(key)] = port_path(location)
    if (dup := _duplicates(channels)) is not None:
        first, second, where = dup
        raise ConfigError(
            f"{path}: channels {first} and {second} both map to {where}; run `hub map` again"
        )
    return HubMap(serial, channels)


def save(path: Path, hub_map: HubMap) -> None:
    """Write the map atomically (temp file, then `os.replace`); an unmapped channel is omitted."""
    lines = [f"hub_serial = {json.dumps(hub_map.hub_serial)}", "", "[channels]"]
    for ch in sorted(hub_map.channels):
        if hub_map.channels[ch] is not None:
            lines.append(f"{ch} = {json.dumps(hub_map.channels[ch])}")
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as e:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise HubMapError(f"{path}: cannot write the hub map ({e.strerror or e})") from e
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def ensure_writable(path: Path) -> None:
    """Create the map's directory and prove a file can be written there; `HubMapError` if not.

    Called before `learn`, so a read-only target is found before any power is cut.
    """
    probe = path.with_name(f".{path.name}.probe")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        probe.write_text("", encoding="utf-8")
        probe.unlink()
    except OSError as e:
        with contextlib.suppress(OSError):
            probe.unlink()
        raise HubMapError(f"{path}: cannot write the hub map ({e.strerror or e})") from e


def _locations(lister: Callable[[], Iterable[Any]]) -> set[str]:
    try:
        return {
            port_path(p.location)
            for p in lister()
            if p.location and not device.is_hub_port(p.vid, p.pid)
        }
    except OSError as e:
        raise HubError(f"cannot list USB ports ({e.strerror or e})") from e


def _duplicates(channels: dict[int, str | None]) -> tuple[int, int, str] | None:
    """The first two channels that claim one USB port (interface suffix ignored), or None."""
    seen: dict[str, int] = {}
    for ch in sorted(channels):
        location = channels[ch]
        if location is None:
            continue
        port = port_path(location)
        if port in seen:
            return seen[port], ch, port
        seen[port] = ch
    return None


def learn(
    hub: SmartUSBHub,
    hub_serial: str,
    lister: Callable[[], Iterable[Any]],
    *,
    settle: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
    previous: HubMap | None = None,
) -> HubMap:
    """Find each powered channel's USB location by switching it off and watching what vanishes.

    The power is restored even when the run is interrupted. A channel that is already off stays
    off; it keeps its entry in `previous` (when that map is of the same hub), else stays
    unmapped. Two locations vanishing together make the answer ambiguous: `HubMapError`.
    """
    channels: dict[int, str | None] = {}
    learned: set[int] = set()  # channels measured in this run
    for ch in CHANNELS:
        if not hub.power(ch):
            keep = previous is not None and previous.hub_serial == hub_serial
            channels[ch] = previous.channels.get(ch) if previous is not None and keep else None
            continue
        before = _locations(lister)
        try:
            hub.set_power(ch, False)
            sleep(settle)
            after = _locations(lister)
        finally:
            hub.set_power(ch, True)
        sleep(settle)
        vanished = before - after
        if len(vanished) > 1:
            raise HubMapError(
                f"channel {ch}: {len(vanished)} locations vanished together "
                f"({', '.join(sorted(vanished))}); nothing saved"
            )
        channels[ch] = next(iter(vanished)) if vanished else None
        learned.add(ch)
    # A device that vanished in another channel's window would leave two channels on one port.
    if (dup := _duplicates({ch: loc for ch, loc in channels.items() if ch in learned})) is not None:
        first, second, where = dup
        raise HubMapError(
            f"channels {first} and {second} both map to {where} (a device vanished while "
            "mapping); nothing saved; run `hub map` again"
        )
    # A kept entry whose location another channel just claimed is stale: the board moved.
    claimed = {loc for ch, loc in channels.items() if loc and ch in learned}
    for ch in CHANNELS:
        if ch not in learned and channels.get(ch) in claimed:
            channels[ch] = None
    return HubMap(hub_serial, channels)


def channel_for(hub_map: HubMap, location: str | None) -> int | None:
    """The channel whose USB port is `location`'s (interface suffix ignored), or None."""
    if location is None:
        return None
    port = port_path(location)
    for ch, mapped in sorted(hub_map.channels.items()):
        if mapped is not None and port_path(mapped) == port:
            return ch
    return None


def check_serial(hub_map: HubMap, hub_serial: str) -> None:
    """Raise `HubMapError` when the map was learned from another hub."""
    if hub_map.hub_serial != hub_serial:
        raise HubMapError(
            f"hub map is for hub {hub_map.hub_serial!r}, attached is {hub_serial!r}; "
            "run `hub map` again"
        )


def job_running(status_file: Path) -> bool:
    """True when `serve`'s status file reports a running job; unreadable or missing is False."""
    try:
        record = status.parse_status(status_file.read_bytes())
    except OSError:
        return False
    return record is not None and record.state == "running"
