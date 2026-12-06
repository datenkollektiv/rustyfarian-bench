"""Load a consumer repo's bench definition: `bench/bench.toml` plus `bench/<board>/*.toml`.

Layout in the consumer repo:

    bench/bench.toml          commands and boards
    bench/<board>/<check>.toml  one scenario: examples run in order, shared steps

`bench/bench.local.toml` (optional, git-ignored) overrides a few per-machine board values,
such as `mac`: see `LOCAL_BOARD_KEYS`.

A board's optional `checks` list runs those checks first, in that order; the rest follow by name.
"""

from __future__ import annotations

import math
import re
import string
import tomllib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

HUB_FLOOR_MA = 30  # below this the SmartUSBHub reads 0 mA


class ConfigError(Exception):
    """The bench definition is missing or malformed."""


ResetMode = Literal["rts", "dtr", "none"]
RESET_MODES: tuple[ResetMode, ...] = ("rts", "dtr", "none")


@dataclass(frozen=True)
class Board:
    key: str
    chip: str
    name: str
    mac: str | None = None
    checks: tuple[str, ...] = ()
    # Per-board commands override `[commands]`; empty means use the global one.
    build: tuple[str, ...] = ()
    flash: tuple[str, ...] = ()
    # Writes a merged flash image, for `submit`; `{example}` and `{image}` (the output path).
    image: tuple[str, ...] = ()
    # `False` for boards espflash cannot identify (e.g. AVR): the port is taken as given.
    detect: bool = True
    # Serial settings: reset via RTS (native USB), DTR (auto-reset bridges) or not at all.
    # "none" sends no reset pulse but opens like an ESP (DTR briefly high), which can
    # still reset a DTR auto-reset board: such a board belongs on "dtr".
    baud: int = 115_200
    reset: ResetMode = "rts"
    # USB identity of an undetected board, `"vid:pid"` in hex, plus an optional serial number:
    # the port is found by it, so `--port` is not needed.
    usb_id: str | None = None
    usb_serial: str | None = None
    # File that supplied `mac` when it was not bench.toml; for messages only.
    mac_source: str | None = None
    # The `mac` and `baud` from bench.toml, never local ones: what `submit` sends.
    committed_mac: str | None = None
    committed_baud: int = 115_200


# `device.HUB_USB_ID` as text; `device` imports this module, so it cannot be imported here.
_HUB_USB_ID = "1a86:fe0c"

# Board keys `bench/bench.local.toml` may set: values that differ between machines.
LOCAL_BOARD_KEYS = frozenset({"mac", "usb_id", "usb_serial", "baud"})

# A board's MAC as espflash prints it; it ends up in a TOML string, so it is matched strictly.
MAC = re.compile(r"[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}")

# Placeholders a probe command or a prompt may use besides the names earlier steps captured.
PROBE_FIELDS = frozenset({"port", "example", "board", "chip", "mac"})
# Placeholders a scenario's `setup` may use: it runs before the board is detected.
SETUP_FIELDS = frozenset({"example", "board"})


@dataclass(frozen=True)
class CurrentBounds:
    """What a `current` step demands of the supply current, in mA; unset bounds are not judged."""

    min_ma: float | None = None
    max_ma: float | None = None
    peak_ma: float | None = None


@dataclass(frozen=True)
class Step:
    """One guided step.

    - `expect`: patterns that must appear in order within `timeout` seconds.
    - `reject`: a pattern that fails the step whenever it appears.
    - `duration`: watch-only window (no `expect`); passes if `reject` never matches.
    - `settle`: after the last `expect` match, keep watching `reject` this long.
    - `confirm`: a yes/no question for checks the output cannot prove.
    - `optional`: a miss is reported as a warning, not a failure.
    - `arm`: wait for Enter and drop the backlog before the step starts (default);
      `false` for steps that must read what the reset already printed.
    - `attended`: the step needs a person although it has no `confirm` (a PIR, a button);
      `--unattended` skips it and `--attended` keeps it.
    - `reset`: reset the board once the step starts (after Enter when armed), for a check
      the firmware runs at boot, e.g. a calibration window.
    - `probe`: a host command (argv) whose stdout is judged instead of the serial lines, with
      `expect` or `duration`; `{port}`, `{example}`, `{board}`, `{chip}`, `{mac}` and captures
      fill in.
    - `serial_reject`: with `probe`, a pattern that fails the step when a serial line matches it.
    - `run`: a host command (argv) run once the step starts, before it is judged; same
      placeholders as `probe`. A failing command fails the step. `run_timeout` bounds it.
    - `power`: switch the board's SmartUSBHub channel before the step is judged: `"cycle"` (off
      for `power_off_s` seconds, then on), `"off"` or `"on"`. `data` switches the channel's data
      lines (`"off"` / `"on"`). An "off" step only watches (`duration`), as the board is gone.
    - `current`: on a `duration` step, judge the channel's supply current over the window:
      `min_ma` / `max_ma` bound the mean, `peak_ma` the highest sample.

    `say` and `confirm` take the same placeholders, `{mac}` included; a value that is missing
    at run time shows as a marker such as `{ip}?` and never fails the prompt. A literal brace
    is written `{{` or `}}`.

    A named group in an `expect` pattern, `(?P<pole>SOUTH|NORTH)`, captures the matched text;
    a later step's `expect` or `reject` refers to it as `(?P=pole)`, matched literally.
    """

    say: str
    expect: tuple[str, ...] = ()
    reject: str | None = None
    timeout: float = 30.0
    duration: float | None = None
    settle: float = 0.0
    confirm: str | None = None
    optional: bool = False
    arm: bool = True
    attended: bool = False
    reset: bool = False
    probe: tuple[str, ...] = ()
    run: tuple[str, ...] = ()
    run_timeout: float = 30.0
    serial_reject: str | None = None
    power: Literal["cycle", "off", "on"] | None = None
    power_off_s: float = 2.0
    data: Literal["off", "on"] | None = None
    current: CurrentBounds | None = None

    @property
    def hub_action(self) -> bool:
        """The step needs the hub: it switches power or data lines, or reads the current."""
        return self.power is not None or self.data is not None or self.current is not None

    @property
    def hub_switch(self) -> bool:
        """The step switches the channel's power or data lines."""
        return self.power is not None or self.data is not None

    @property
    def needs_person(self) -> bool:
        return self.confirm is not None or self.attended


@dataclass(frozen=True)
class Scenario:
    name: str
    board: Board
    examples: tuple[str, ...]
    steps: tuple[Step, ...]
    path: Path
    # Host commands around each example; `hook_timeout` bounds every one of them.
    setup: tuple[tuple[str, ...], ...] = ()
    teardown: tuple[tuple[str, ...], ...] = ()
    hook_timeout: float = 60.0


@dataclass(frozen=True)
class BenchConfig:
    root: Path
    build: tuple[str, ...]
    flash: tuple[str, ...]
    boards: dict[str, Board]
    scenarios: tuple[Scenario, ...] = field(default=())
    image: tuple[str, ...] = ()

    def board_dir(self, board: Board) -> Path:
        return self.root / board.key

    def build_for(self, board: Board) -> tuple[str, ...]:
        return board.build or self.build

    def flash_for(self, board: Board) -> tuple[str, ...]:
        return board.flash or self.flash

    def image_for(self, board: Board) -> tuple[str, ...]:
        return board.image or self.image

    def find(self, target: str) -> tuple[Scenario, ...]:
        """Scenarios for an example name, a `board/check` name, or a whole board."""
        by_example = tuple(s for s in self.scenarios if target in s.examples)
        if by_example:
            return by_example
        by_name = tuple(s for s in self.scenarios if f"{s.board.key}/{s.name}" == target)
        if by_name:
            return by_name
        by_board = tuple(s for s in self.scenarios if s.board.key == target)
        if by_board:
            return by_board
        raise ConfigError(f"no bench scenario for {target!r}")


def _str_tuple(value: Any, where: str) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return tuple(value)
    raise ConfigError(f"{where}: expected a string or a list of strings")


def _bool(raw: dict[str, Any], key: str, default: bool, where: str) -> bool:
    value = raw.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"{where}: '{key}' must be true or false")
    return value


def _baud(raw: dict[str, Any], where: str) -> int:
    value = raw.get("baud", 115_200)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(f"{where}.baud: must be a positive integer")
    return value


def _reset(raw: dict[str, Any], where: str) -> ResetMode:
    value = raw.get("reset", "rts")
    for mode in RESET_MODES:
        if value == mode:
            return mode
    raise ConfigError(f"{where}.reset: must be one of {', '.join(RESET_MODES)}")


def _number(raw: dict[str, Any], key: str, default: float | None, where: str) -> float | None:
    if key not in raw:
        return default
    value = raw[key]
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ConfigError(f"{where}: '{key}' must be a finite number")
    return float(value)


def _text(raw: dict[str, Any], key: str, where: str) -> str | None:
    if key not in raw:
        return None
    value = raw[key]
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}: '{key}' must be a non-empty string")
    return value


# `(?P=name)` outside the group's own pattern refers to what an earlier step captured.
_REF = re.compile(r"\(\?P=(\w+)\)")
_GROUP = re.compile(r"\(\?P<(\w+)>")
_GLOBAL_FLAGS = re.compile(r"(?:\(\?[aiLmsux]+\))+")  # global flag groups must lead the pattern
_SCOPED = re.compile(r"\(\?([aiLmsux]*)(?:-([imsx]+))?:")  # `(?x:...)`, `(?-x:...)`


def _scan(pattern: str) -> Iterator[tuple[str, re.Match[str]]]:
    """Each `(?P=name)` ("ref") and `(?P<name>` ("group") that is regex syntax.

    Skips escapes, character classes, `(?#...)` comments and, where verbose mode is on
    (`x` in the leading global flag groups, or inside `(?x:...)` until `(?-x:...)`),
    `#` comments: what looks like a reference there is literal text.
    """
    leading = _GLOBAL_FLAGS.match(pattern)
    verbose = leading is not None and "x" in leading.group(0)
    outer: list[bool] = []  # the verbose state to restore at each open group's `)`
    i, n = 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == "\\":
            i += 2
        elif c == "[":
            i += 1
            if pattern.startswith("^", i):
                i += 1
            if pattern.startswith("]", i):  # a leading ] is a member, not the end
                i += 1
            while i < n and pattern[i] != "]":
                i += 2 if pattern[i] == "\\" else 1
            i += 1
        elif (c == "#" and verbose) or pattern.startswith("(?#", i):
            end = pattern.find("\n" if c == "#" else ")", i)
            i = n if end < 0 else end + 1
        elif m := _REF.match(pattern, i):  # closes itself
            yield "ref", m
            i = m.end()
        elif m := _GROUP.match(pattern, i):
            yield "group", m
            outer.append(verbose)
            i = m.end()
        elif m := _SCOPED.match(pattern, i):
            outer.append(verbose)
            on, off = m.group(1), m.group(2) or ""
            verbose = (verbose or "x" in on) and "x" not in off
            i = m.end()
        elif c == "(":
            outer.append(verbose)
            i += 1
        elif c == ")":
            if outer:
                verbose = outer.pop()
            i += 1
        else:
            i += 1


def defines(pattern: str) -> set[str]:
    """Names `pattern` defines with `(?P<name>...)`, whether or not they end up matched."""
    return {m.group(1) for kind, m in _scan(pattern) if kind == "group"}


def references(pattern: str) -> set[str]:
    """Names `pattern` takes from earlier steps: `(?P=name)` with no `(?P<name>...)` of its own."""
    found = list(_scan(pattern))
    own = {m.group(1) for kind, m in found if kind == "group"}
    return {m.group(1) for kind, m in found if kind == "ref"} - own


def resolve(pattern: str, values: dict[str, str]) -> str:
    """`pattern` with each earlier-step reference replaced by its captured text, literally."""
    found = list(_scan(pattern))
    own = {m.group(1) for kind, m in found if kind == "group"}
    out, at = [], 0
    for kind, m in found:
        if kind == "ref" and m.group(1) not in own:
            out += [pattern[at : m.start()], f"(?:{re.escape(values[m.group(1)])})"]
            at = m.end()
    return "".join(out) + pattern[at:]


def _pattern(pattern: str, key: str, where: str, known: frozenset[str] = frozenset()) -> None:
    unknown = sorted(references(pattern) - known)
    if unknown:
        raise ConfigError(
            f"{where}: '{key}' refers to (?P={unknown[0]}), which no earlier step's expect captures"
        )
    pattern = resolve(pattern, dict.fromkeys(known, "x"))
    try:
        re.compile(pattern)
    except re.error as e:
        raise ConfigError(f"{where}: invalid regex in '{key}' ({pattern!r}): {e}") from None


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (tomllib.TOMLDecodeError, OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"{path}: {e}") from None


def _check_fields(part: str, where: str, allowed: set[str]) -> None:
    """Fail on a brace that is malformed or names a field outside `allowed`."""
    try:
        parsed = list(string.Formatter().parse(part))
    except ValueError as e:
        raise ConfigError(f"{where}: bad placeholder in {part!r}: {e}") from None
    if any(spec and "{" in spec for _, f, spec, _ in parsed if f is not None):
        raise ConfigError(
            f"{where}: nested placeholder in {part!r}: a format spec cannot contain a field"
        )
    fields = [f for _, f, _, _ in parsed if f is not None]
    bad = [f for f in fields if f not in allowed]
    if bad:
        raise ConfigError(f"{where}: unknown placeholder {{{bad[0]}}}; allowed: {sorted(allowed)}")
    try:  # a dry run catches bad conversions, format specs and fields nested in a spec
        string.Formatter().vformat(part, (), dict.fromkeys(allowed, "x"))
    except (ValueError, KeyError, IndexError) as e:
        raise ConfigError(f"{where}: bad placeholder in {part!r}: {e}") from None


def _command(value: Any, where: str, allowed: set[str]) -> tuple[str, ...]:
    command = _str_tuple(value, where)
    if not command:
        raise ConfigError(f"{where}: must not be empty")
    for part in command:
        _check_fields(part, where, allowed)
    return command


def placeholders(command: Iterable[str]) -> set[str]:
    """Field names a command's parts use, e.g. `{example}`; `{{` escapes are not fields."""
    return {f for part in command for _, f, _, _ in string.Formatter().parse(part) if f is not None}


class _Prompt(string.Formatter):
    """Fills a prompt; a name with no value becomes `{name}?` and is noted in `lacked`."""

    def __init__(self, values: dict[str, str]):
        super().__init__()
        self.values = values
        self.lacked: list[str] = []

    def get_value(self, key: int | str, args: Sequence[Any], kwargs: Mapping[str, Any]) -> str:
        name = str(key)
        if name in self.values:
            return self.values[name]
        if name not in self.lacked:
            self.lacked.append(name)
        return f"{{{name}}}?"


def render_prompt(text: str, values: dict[str, str]) -> tuple[str, tuple[str, ...]]:
    """A `say` or `confirm` with its fields filled in, and the names that had no value.

    A missing value shows as `{name}?`; each missing name is listed once, in order of appearance.
    """
    prompt = _Prompt(values)
    return prompt.vformat(text, (), {}), tuple(prompt.lacked)


def _parse_step(raw: Any, where: str, captures: frozenset[str] = frozenset()) -> Step:
    """One `[[step]]`; `captures` are the group names earlier steps' `expect` patterns capture."""
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: must be a table")
    known = {
        "say",
        "expect",
        "reject",
        "timeout",
        "duration",
        "settle",
        "confirm",
        "optional",
        "arm",
        "attended",
        "reset",
        "probe",
        "run",
        "run_timeout",
        "serial_reject",
        "power",
        "power_off_s",
        "data",
        "current",
    }
    unknown = set(raw) - known
    if unknown:
        raise ConfigError(f"{where}: unknown keys {sorted(unknown)}")
    say = _text(raw, "say", where)
    if say is None:
        raise ConfigError(f"{where}: missing 'say'")
    power, power_off_s, data = _hub_keys(raw, where)
    expect: tuple[str, ...] = ()
    if "expect" in raw:
        expect = _str_tuple(raw["expect"], f"{where}: expect")
        if not expect or not all(p.strip() for p in expect):
            raise ConfigError(f"{where}: 'expect' must hold non-empty patterns")
        for p in expect:
            _pattern(p, "expect", where, captures)
    reject = _text(raw, "reject", where)
    if reject is not None:
        _pattern(reject, "reject", where, captures)
    timeout = _number(raw, "timeout", 30.0, where)
    duration = _number(raw, "duration", None, where)
    settle = _number(raw, "settle", 0.0, where)
    assert timeout is not None and settle is not None
    if timeout <= 0:
        raise ConfigError(f"{where}: 'timeout' must be > 0")
    if duration is not None and duration <= 0:
        raise ConfigError(f"{where}: 'duration' must be > 0")
    if settle < 0:
        raise ConfigError(f"{where}: 'settle' must be >= 0")
    confirm = _text(raw, "confirm", where)
    allowed = set(PROBE_FIELDS | captures)
    _check_fields(say, f"{where}: say", allowed)
    if confirm is not None:
        _check_fields(confirm, f"{where}: confirm", allowed)
    kinds = sum(k in raw for k in ("expect", "duration", "confirm"))
    if kinds != 1:
        raise ConfigError(f"{where}: needs exactly one of 'expect', 'duration' or 'confirm'")
    attended = _bool(raw, "attended", False, where)
    reset = _bool(raw, "reset", False, where)
    probe: tuple[str, ...] = ()
    if "probe" in raw:
        probe = _command(raw["probe"], f"{where}: probe", allowed)
        for key, used in (("confirm", confirm is not None), ("reset", reset)):
            if used:
                raise ConfigError(f"{where}: 'probe' cannot be combined with '{key}'")
    serial_reject = _text(raw, "serial_reject", where)
    if serial_reject is not None:
        if not probe:
            raise ConfigError(f"{where}: 'serial_reject' needs 'probe'")
        _pattern(serial_reject, "serial_reject", where, captures)
    run: tuple[str, ...] = ()
    if "run" in raw:
        if confirm is not None:
            raise ConfigError(f"{where}: 'run' cannot be combined with 'confirm'")
        run = _command(raw["run"], f"{where}: run", allowed)
    run_timeout = _number(raw, "run_timeout", 30.0, where)
    assert run_timeout is not None
    if "run_timeout" in raw:
        if not run:
            raise ConfigError(f"{where}: 'run_timeout' needs 'run'")
        if run_timeout <= 0:
            raise ConfigError(f"{where}: 'run_timeout' must be > 0")
    current = _current_keys(raw, where)
    return Step(
        say=say,
        expect=expect,
        reject=reject,
        timeout=timeout,
        duration=duration,
        settle=settle,
        confirm=confirm,
        optional=_bool(raw, "optional", False, where),
        arm=_bool(raw, "arm", True, where),
        attended=attended,
        reset=reset,
        probe=probe,
        run=run,
        run_timeout=run_timeout,
        serial_reject=serial_reject,
        power=power,
        power_off_s=power_off_s,
        data=data,
        current=current,
    )


def _current_keys(raw: dict[str, Any], where: str) -> CurrentBounds | None:
    """The `current` table of a step, checked; None when the step has none."""
    if "current" not in raw:
        return None
    table = raw["current"]
    here = f"{where}: current"
    if not isinstance(table, dict):
        raise ConfigError(f"{here} must be a table, e.g. {{ min_ma = 60 }}")
    if not table:
        raise ConfigError(f"{here} must set at least one of min_ma, max_ma, peak_ma")
    if bad := sorted(set(table) - {"min_ma", "max_ma", "peak_ma"}):
        raise ConfigError(f"{here} has unknown keys {bad}; allowed: min_ma, max_ma, peak_ma")
    if "duration" not in raw:
        raise ConfigError(f"{here} needs 'duration': the current is judged over a watch window")
    values: dict[str, float | None] = {}
    for key in ("min_ma", "max_ma", "peak_ma"):
        value = _number(table, key, None, f"{here}.{key}")
        if value is not None and value <= 0:
            raise ConfigError(f"{here}.{key} must be > 0")
        values[key] = value
    low, high, peak = values["min_ma"], values["max_ma"], values["peak_ma"]
    if low is not None and low < HUB_FLOOR_MA:
        raise ConfigError(
            f"{here}.min_ma must be >= {HUB_FLOOR_MA}: the hub reads 0 below {HUB_FLOOR_MA} mA"
        )
    if low is not None and high is not None and low > high:
        raise ConfigError(f"{here}: min_ma must not exceed max_ma")
    if high is not None and peak is not None and high > peak:
        raise ConfigError(
            f"{here}: max_ma must not exceed peak_ma: a mean cannot pass max_ma and still "
            "reach peak_ma, so the peak bound could never trigger"
        )
    if low is not None and peak is not None and low > peak:
        raise ConfigError(f"{here}: min_ma must not exceed peak_ma")
    return CurrentBounds(min_ma=low, max_ma=high, peak_ma=peak)


def _hub_keys(
    raw: dict[str, Any], where: str
) -> tuple[Literal["cycle", "off", "on"] | None, float, Literal["off", "on"] | None]:
    """The `power`, `power_off_s` and `data` keys of a step, checked against each other."""
    power: Literal["cycle", "off", "on"] | None = None
    data: Literal["off", "on"] | None = None
    if "power" in raw:
        value = raw["power"]
        if value == "cycle" or value == "off" or value == "on":
            power = value
        else:
            raise ConfigError(f'{where}: \'power\' must be one of "cycle", "off", "on"')
    if "data" in raw:
        value = raw["data"]
        if value == "off" or value == "on":
            data = value
        else:
            raise ConfigError(f'{where}: \'data\' must be one of "off", "on"')
    if power is not None and raw.get("reset") is True:
        raise ConfigError(f"{where}: 'power' cannot be combined with 'reset'")
    if power is not None and data is not None:
        raise ConfigError(f"{where}: 'power' cannot be combined with 'data'")
    if "power_off_s" in raw and power != "cycle":
        raise ConfigError(f"{where}: 'power_off_s' needs power = \"cycle\"")
    off_s = _number(raw, "power_off_s", 2.0, where)
    assert off_s is not None
    if off_s <= 0:
        raise ConfigError(f"{where}: 'power_off_s' must be > 0")
    if power == "off" or data == "off":
        key = "power" if power == "off" else "data"
        if "duration" not in raw:
            raise ConfigError(f"{where}: '{key} = \"off\"' needs 'duration'")
        for other in (
            "expect",
            "confirm",
            "reset",
            "probe",
            "run",
            "reject",
            "settle",
            "serial_reject",
        ):
            # `reset = false` is no reset: only a truthy value conflicts
            if other in raw and (other != "reset" or raw[other]):
                raise ConfigError(f"{where}: '{key} = \"off\"' cannot be combined with '{other}'")
    return power, off_s, data


def _check_outage(steps: tuple[Step, ...], where: str) -> None:
    """An `expect` step may not run while the board is powered or data-cut off.

    Judged for every mode's selected steps, so `--unattended` cannot drop an "on" partner.
    """
    for mode in (None, "unattended", "attended"):
        power_off = data_off = False
        for i, step in enumerate(steps, 1):
            # the steps a run in `mode` covers, as `runner.steps_for` selects them
            if mode is not None and step.needs_person != (mode == "attended"):
                continue
            if step.power is not None:
                power_off = step.power == "off"
            if step.data is not None:
                data_off = step.data == "off"
            if step.expect and (power_off or data_off):
                what = 'power = "off"' if power_off else 'data = "off"'
                raise ConfigError(
                    f"{where} step {i}: 'expect' after {what} and before its \"on\" step"
                    + (f" ({mode} run)" if mode else "")
                )
            if (power_off or data_off) and "port" in placeholders((*step.run, *step.probe)):
                cut = "power" if power_off else "data"
                raise ConfigError(
                    f"{where} step {i}: `{{port}}` while the board's {cut} is cut; "
                    "the board has no port then" + (f" ({mode} run)" if mode else "")
                )


def _commands(
    raw: dict[str, Any], key: str, where: str, allowed: set[str]
) -> tuple[tuple[str, ...], ...]:
    """A scenario's `setup` or `teardown`: a list of argv lists; `()` when absent."""
    if key not in raw:
        return ()
    value = raw[key]
    if not isinstance(value, list):
        raise ConfigError(f'{where}: \'{key}\' must be a list of argv lists, e.g. [["just", "up"]]')
    return tuple(_command(item, f"{where}: {key}[{i}]", allowed) for i, item in enumerate(value))


def _board_command(raw: dict[str, Any], key: str, where: str, allowed: set[str]) -> tuple[str, ...]:
    """A board's own command, checked like `[commands]`; `()` when absent."""
    return _command(raw[key], f"{where}.{key}", allowed) if key in raw else ()


def _parse_board(
    key: str,
    raw: Any,
    where: str,
    *,
    mac_source: str | None = None,
    committed: Board | None = None,
) -> Board:
    # `committed`: the board as bench.toml alone defines it; None when parsing bench.toml itself.
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: must be a table")
    chip = _text(raw, "chip", where)
    if chip is None:
        raise ConfigError(f"{where}: missing 'chip'")
    name = _text(raw, "name", where)
    checks = _str_tuple(raw.get("checks", []), f"{where}.checks")
    if duplicated := sorted({c for c in checks if checks.count(c) > 1}):
        raise ConfigError(f"{where}.checks: duplicate names {duplicated}")
    detect = _bool(raw, "detect", True, where)
    usb_id = _text(raw, "usb_id", where)
    usb_serial = _text(raw, "usb_serial", where)
    if usb_id is not None and not re.fullmatch(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{4}", usb_id):
        raise ConfigError(f"{where}.usb_id: expected 'vid:pid' in hex, e.g. '0403:6001'")
    if usb_id is not None and usb_id.lower() == _HUB_USB_ID:
        raise ConfigError(f"{where}.usb_id: {usb_id} is the SmartUSBHub control port, not a board")
    if usb_serial is not None and usb_id is None:
        raise ConfigError(f"{where}.usb_serial: needs usb_id")
    if usb_id is not None and detect:
        raise ConfigError(f"{where}.usb_id: only for boards with detect = false")
    mac = _text(raw, "mac", where)
    if mac is not None and not MAC.fullmatch(mac):
        raise ConfigError(f"{where}.mac: expected the form aa:bb:cc:dd:ee:ff")
    baud = _baud(raw, where)
    return Board(
        key=key,
        chip=chip,
        name=key if name is None else name,
        mac=mac,
        checks=checks,
        build=_board_command(raw, "build", where, {"example"}),
        flash=_board_command(raw, "flash", where, {"example", "port"}),
        image=_board_command(raw, "image", where, {"example", "image"}),
        detect=detect,
        baud=baud,
        reset=_reset(raw, where),
        usb_id=None if usb_id is None else usb_id.lower(),
        usb_serial=usb_serial,
        mac_source=mac_source if mac is not None else None,
        committed_mac=mac if committed is None else committed.committed_mac,
        committed_baud=baud if committed is None else committed.committed_baud,
    )


def _examples(value: Any, where: str) -> tuple[str, ...]:
    if isinstance(value, str):  # a single example, as before
        value = [value]
    ok = (
        isinstance(value, list)
        and value
        and all(isinstance(v, str) and v and "/" not in v and ".." not in v for v in value)
    )
    if not ok:
        raise ConfigError(
            f"{where}: 'examples' must be a non-empty list of names without '/' or '..'"
        )
    return tuple(value)


def _table(data: dict[str, Any], key: str, where: str) -> dict[str, Any]:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: '{key}' must be a table")
    return value


def _local_overrides(path: Path, committed: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw = _read_toml(path)
    if extra := sorted(set(raw) - {"boards"}):
        raise ConfigError(f"{path}: only a [boards] table is allowed, found {extra}")
    allowed = sorted(LOCAL_BOARD_KEYS)
    overrides: dict[str, dict[str, Any]] = {}
    for key, table in _table(raw, "boards", str(path)).items():
        where = f"{path}: boards.{key}"
        if key not in committed:
            raise ConfigError(f"{where}: board is not defined in bench.toml")
        if not isinstance(table, dict):
            raise ConfigError(f"{where}: must be a table")
        if bad := sorted(set(table) - LOCAL_BOARD_KEYS):
            raise ConfigError(f"{where}: key {bad} not allowed here; allowed keys: {allowed}")
        overrides[key] = table
    return overrides


def load(repo: Path) -> BenchConfig:
    root = repo / "bench"
    main = root / "bench.toml"
    if not main.is_file():
        raise ConfigError(f"{main} not found")
    data = _read_toml(main)

    commands = _table(data, "commands", str(main))
    try:
        build = _command(commands["build"], "commands.build", {"example"})
        flash = _command(commands["flash"], "commands.flash", {"example", "port"})
    except KeyError as e:
        raise ConfigError(f"{main}: missing commands.{e.args[0]}") from None
    image = (
        _command(commands["image"], "commands.image", {"example", "image"})
        if "image" in commands
        else ()
    )

    committed = _table(data, "boards", str(main))
    # bench.toml must be valid on its own: other machines have no local file.
    boards = {key: _parse_board(key, b, f"boards.{key}") for key, b in committed.items()}
    local_path = root / "bench.local.toml"
    if local_path.is_file():
        for key, values in _local_overrides(local_path, committed).items():
            boards[key] = _parse_board(
                key,
                {**committed[key], **values},
                f"{local_path}: boards.{key}",
                mac_source="bench.local.toml" if "mac" in values else None,
                committed=boards[key],
            )

    scenarios = []
    for key, board in sorted(boards.items()):
        paths = {p.stem: p for p in root.joinpath(key).glob("*.toml")}
        missing = [c for c in board.checks if c not in paths]
        if missing:
            raise ConfigError(f"{main}: boards.{key}.checks names no scenario: {missing}")
        rest = sorted(n for n in paths if n not in board.checks)
        for path in (paths[n] for n in (*board.checks, *rest)):
            raw = _read_toml(path)
            where = str(path.relative_to(repo))
            if "examples" not in raw:
                raise ConfigError(f"{where}: missing 'examples'")
            raw_steps = raw.get("step", [])
            if not isinstance(raw_steps, list):
                raise ConfigError(f"{where}: 'step' must be an array of [[step]] tables")
            parsed: list[Step] = []
            captures: frozenset[str] = frozenset()
            for i, s in enumerate(raw_steps):
                parsed.append(_parse_step(s, f"{where} step {i + 1}", captures))
                for p in parsed[-1].expect:
                    groups = re.compile(resolve(p, dict.fromkeys(captures, "x"))).groupindex
                    captures |= set(groups)
            steps = tuple(parsed)
            setup = _commands(raw, "setup", where, set(SETUP_FIELDS))
            teardown = _commands(raw, "teardown", where, set(PROBE_FIELDS))
            hook_timeout = _number(raw, "hook_timeout", 60.0, where)
            assert hook_timeout is not None
            if hook_timeout <= 0:
                raise ConfigError(f"{where}: 'hook_timeout' must be > 0")
            if board.reset == "none" and any(st.reset for st in steps):
                raise ConfigError(f"{where}: a step sets 'reset', but board {key} has reset = none")
            if not steps:
                raise ConfigError(f"{where}: no [[step]] entries")
            _check_outage(steps, where)
            scenarios.append(
                Scenario(
                    name=path.stem,
                    board=board,
                    examples=_examples(raw["examples"], where),
                    steps=steps,
                    path=path,
                    setup=setup,
                    teardown=teardown,
                    hook_timeout=hook_timeout,
                )
            )

    return BenchConfig(
        root=root, build=build, flash=flash, boards=boards, scenarios=tuple(scenarios), image=image
    )
