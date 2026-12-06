"""Drive one bench session: build, find the board, flash, reset, guide the steps, record."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from . import device, serial_lines, ui
from .commands import CommandRecord, run_command
from .config import (
    PROBE_FIELDS,
    BenchConfig,
    Board,
    Scenario,
    Step,
    defines,
    placeholders,
    references,
    render_prompt,
    resolve,
)
from .hub import HubError
from .hubsteps import CurrentSampler, HubSteps, judge_current, write_current_csv
from .identity import BoardIdentity, Resolver, still_fits
from .probe_lines import ProbeLines
from .serial_lines import LineSource, SerialLines
from .steps import GuardedLines, SerialRejected, StepResult, run_step

Mode = Literal["unattended", "attended"]


def steps_for(scenario: Scenario, mode: Mode | None) -> tuple[Step, ...]:
    """The steps a run in `mode` covers; `None` covers all of them."""
    if mode is None:
        return scenario.steps
    wanted = mode == "attended"
    return tuple(s for s in scenario.steps if s.needs_person == wanted)


@dataclass
class ExampleResult:
    example: str
    scenario: str
    board: str
    started: str
    port: str | None = None
    chip: str | None = None
    mac: str | None = None
    log: str | None = None
    verdict: str = "error"
    detail: str = ""
    steps: list[StepResult] = field(default_factory=list)
    mode: Mode | None = None
    setup: list[CommandRecord] = field(default_factory=list)
    teardown: list[CommandRecord] = field(default_factory=list)


@dataclass
class Options:
    repo: Path
    port: str | None = None
    build: bool = True
    assume_yes: bool = False
    mode: Mode | None = None
    # `False` runs only the named example, not its twins (a remote job has one image).
    twins: bool = True
    # Seconds to wait for the board before the run fails; None waits for it.
    detect_timeout: float | None = None
    # Refuse to guess between boards of one chip (`mac` in bench.local.toml pins one).
    unique_board: bool = False


def _run(cmd: tuple[str, ...], repo: Path, **subst: str) -> bool:
    argv = [part.format(**subst) for part in cmd]
    ui.info("$ " + " ".join(argv))
    try:
        return subprocess.run(argv, cwd=repo, env=device.ESPFLASH_ENV).returncode == 0
    except (FileNotFoundError, PermissionError) as e:
        raise device.missing_tool(argv[0], e) from e


def _warn_lacked(lacked: tuple[str, ...]) -> None:
    if lacked:
        ui.warn("prompt lacked " + " ".join(f"{{{name}}}" for name in lacked))


def _overall(verdicts: list[str]) -> str:
    if not verdicts:
        return "fail"
    if "error" in verdicts:
        return "error"
    if any(v not in ("pass", "unverified", "skipped") for v in verdicts):
        return "fail"
    if "skipped" in verdicts:
        return "incomplete"
    return "unverified" if "unverified" in verdicts else "pass"


class Session:
    def __init__(
        self,
        cfg: BenchConfig,
        opts: Options,
        *,
        open_probe: Callable[..., ProbeLines] = ProbeLines,
        run_command: Callable[..., CommandRecord] = run_command,
        open_hub: Callable[[str], HubSteps] | None = None,
    ):
        self.cfg = cfg
        self.opts = opts
        self.open_probe = open_probe  # (argv, cwd, log_path) -> a probe step's line source
        self.run_command = run_command  # (argv, cwd, log_path, timeout) -> how it went
        self.open_hub: Callable[[str], HubSteps] = open_hub or HubSteps  # port -> hub actions
        # One identity per board key: the one place a board's port, MAC and USB location live.
        self._ids: dict[str, BoardIdentity] = {}
        self._resolvers: dict[str, Resolver] = {}
        # the current example's board, once its USB location is known
        self._resolver: Resolver | None = None
        self._hubsteps: HubSteps | None = None  # the current example's, if it has hub steps
        self._hub_warnings: list[str] = []
        self.device: device.Device | None = None
        self.results: list[ExampleResult] = []
        self.stopped = (
            False  # set by Ctrl-C, a missing tool or a missing --port: no further examples
        )

    def ask(self, question: str, default: bool = True) -> bool:
        return default if self.opts.assume_yes else ui.ask(question, default)

    def _ready_quietly(self, lines: SerialLines, msg: str) -> None:
        lines.echo = False
        try:
            ui.ready(msg)
        finally:
            lines.echo = True

    def _ready_duration_quietly(self, lines: SerialLines, msg: str, seconds: float) -> float:
        lines.echo = False
        try:
            return ui.ready_duration(msg, seconds)
        finally:
            lines.echo = True

    def confirm(self, question: str) -> bool | None:
        """Ask the operator to vouch for something; `None` under `--yes`, never a default."""
        return None if self.opts.assume_yes else ui.ask(question, True)

    def _ask_quietly(self, lines: SerialLines, question: str) -> bool | None:
        """Ask without device lines scrolling over the prompt; the log still gets them."""
        lines.echo = False
        try:
            return self.confirm(question)
        finally:
            lines.echo = True

    def _ask_muted(self, lines: SerialLines, question: str, default: bool = True) -> bool:
        """`ask`, without device lines scrolling over the question."""
        lines.echo = False
        try:
            return self.ask(question, default)
        finally:
            lines.echo = True

    def _note_quietly(self, lines: SerialLines) -> str:
        """Ask what the operator saw, for whoever reads the result later."""
        lines.echo = False
        try:
            return ui.note("What did you see?")
        finally:
            lines.echo = True

    def _still_fits(self, board: Board, d: device.Device) -> bool:
        """Whether the cached device can serve `board` without looking for it again."""
        return still_fits(board, self.opts, d, os.path.exists)

    def resolver_for(self, board: Board) -> Resolver:
        """The resolver of `board`'s identity, created on first use (one identity per board)."""
        resolver = self._resolvers.get(board.key)
        if resolver is None:
            ident = BoardIdentity(board.key, device.normalize_chip(board.chip))
            self._ids[board.key] = ident
            resolver = self._resolvers[board.key] = Resolver(
                ident,
                fits=lambda b, o, d: self._still_fits(b, d),
                usb_id=board.usb_id,
                usb_serial=board.usb_serial,
            )
        return resolver

    def _device_for(self, scenario: Scenario) -> device.Device:
        board = scenario.board
        resolver = self.resolver_for(board)
        d = self.device
        ident = resolver.ident
        if (
            board.detect
            and ident.location is None
            and not ident.pinned
            and any(s.hub_action for s in steps_for(scenario, self.opts.mode))
        ):
            # A hub example reads the board's location before its flash. The cached tty may
            # belong to another board by now (names swap), or the cache may be another board
            # key's device: probe once first, for the MAC when one is known.
            if ident.mac is not None:
                resolver.unconfirm()
            else:
                d = None
        if ident.location is None and not ident.pinned:
            # No location learned, no MAC pinned: the old single-slot cache decides, byte for byte.
            if d is not None and self._still_fits(board, d):
                resolver.learned(d)
                self.device = d
                return d
            resolver.note_missing()  # the board's own earlier device is not looked at here
        self.device = resolver.confirm(board, self.opts)
        return self.device

    @staticmethod
    def _plan(scenario: Scenario, first_example: str | None) -> tuple[tuple[str, ...], list[str]]:
        """The examples to offer, and the ones the operator asked for.

        An example named as the target is the only one requested; its twins are extras.
        """
        examples = scenario.examples
        if first_example in examples:
            return examples[examples.index(first_example) :], [first_example]
        return examples, list(examples)

    def _skip(self, scenario: Scenario, examples: list[str]) -> None:
        for example in examples:
            r = ExampleResult(
                example=example,
                scenario=scenario.name,
                board=scenario.board.key,
                started=datetime.now().isoformat(timespec="seconds"),
                verdict="skipped",
                detail="declined by the operator",
                mode=self.opts.mode,
            )
            self._record(scenario, r)
            self.results.append(r)

    def run(self, scenarios: tuple[Scenario, ...], first_example: str | None) -> str:
        """Run the scenarios and return the worst verdict.

        error > fail > incomplete > unverified > pass. A requested example the operator
        declined is recorded as skipped and makes the run incomplete. An empty run is a
        fail, never a pass. Scenarios with no step for the mode are dropped up front, so
        they are never built, flashed, prompted for or recorded.
        """
        mode = self.opts.mode
        selected = tuple(s for s in scenarios if steps_for(s, mode))
        if scenarios and not selected:
            ui.warn(f"nothing to run {mode}: no {mode} steps in the selected checks")
            self.summary()
            return "fail"
        scenarios = selected
        for n, scenario in enumerate(scenarios):
            examples, requested = self._plan(scenario, first_example)
            if not self.opts.twins and first_example in scenario.examples:
                examples = examples[:1]
            if n > 0 and not self.ask(f"Next check: {scenario.board.key}/{scenario.name}?"):
                for later in scenarios[n:]:
                    self._skip(later, self._plan(later, first_example)[1])
                break
            for i, example in enumerate(examples):
                if i > 0 and not self.ask(f"Start {example}?"):
                    # Twins of a named example are extras: declining them records nothing.
                    self._skip(scenario, [e for e in examples[i:] if e in requested])
                    break
                self.results.append(self.run_example(scenario, example))
                if self.stopped:
                    break
            if self.stopped:
                break  # `--yes` must not carry on past Ctrl-C or a missing tool
        self.summary()
        return _overall([r.verdict for r in self.results])

    def run_example(self, scenario: Scenario, example: str) -> ExampleResult:
        stamp = datetime.now()
        r = ExampleResult(
            example=example,
            scenario=scenario.name,
            board=scenario.board.key,
            started=stamp.isoformat(timespec="seconds"),
            mode=self.opts.mode,
        )
        ui.heading(f"{scenario.board.key}/{scenario.name}: {example}")
        self._hubsteps = None
        self._hub_warnings = []
        self._resolver = None
        try:
            self._run_example(scenario, example, stamp, r)
        except KeyboardInterrupt:
            ui.progress_done()
            print()
            r.verdict, r.detail = "aborted", "Ctrl-C"
            self.stopped = True
            ui.warn("aborted")
        except (
            device.MissingTool,
            device.PortRequired,
            device.NoBoardInTime,
            device.AmbiguousBoard,
        ) as e:
            r.verdict, r.detail = "error", str(e)
            self.stopped = True
            ui.warn(f"error: {r.detail}")
        except Exception as e:  # any other failure must still leave a recorded row
            r.verdict, r.detail = "error", f"{type(e).__name__}: {e}"
            ui.warn(f"error: {r.detail}")
        finally:
            # Normally done inside `_run_example`, before the serial reader's slow exit; this
            # catches a second signal that interrupted the handlers above. Runs once.
            self._restore_hub()
        if self._hub_warnings:
            r.detail += "; hub restore: " + "; ".join(self._hub_warnings)
        try:
            self._teardown(scenario, example, stamp, r)
        except Exception as e:  # built not to raise; a bug there must not lose the result row
            r.detail += f"; teardown failed: {type(e).__name__}: {e}"
            ui.warn(f"teardown failed: {type(e).__name__}: {e}")
        self._record(scenario, r)
        return r

    @contextmanager
    def _hub_guard(self, r: ExampleResult, lines: SerialLines, follows: bool) -> Iterator[None]:
        """On leaving the example's steps: restore the hub, and take over a followed port name.

        Entered inside the `SerialLines` block, so it runs before the reader's slow exit
        (up to 2 s) and `serve`'s SIGKILL cannot overtake the restore.
        """
        hubsteps = self._hubsteps
        resolver = self._resolver
        try:
            yield
        finally:
            # read before `_restore_hub` discards the HubSteps
            touched = hubsteps is not None and bool(hubsteps.touched)
            if resolver is not None and touched:
                # the hub cut the board: its old port name may belong to another board now
                resolver.unconfirm()
                self.device = None  # the single-slot cache must not outlive the cut
            self._restore_hub()
            moved = False
            if follows:
                before = r.port
                r.port = getattr(lines, "current_port", r.port)
                moved = r.port != before
            if resolver is not None and moved:
                resolver.unconfirm()
                self.device = None
            if resolver is not None and touched and resolver.ident.location is not None:
                found = resolver.current_tty(wait=True)
                if found is not None:
                    r.port = found
                else:
                    self._hub_warnings.append(
                        "the board's port did not return after the restore; "
                        "teardown commands that need {port} are skipped"
                    )

    def _restore_hub(self) -> None:
        """Switch the channels the example touched back on; never raises, keeps the verdict.

        Warnings are collected for `run_example`, which adds them to the result detail.
        """
        hubsteps, self._hubsteps = self._hubsteps, None
        if hubsteps is None:
            return
        try:
            warnings = hubsteps.restore()
        except KeyboardInterrupt:
            ui.progress_done()
            print()
            self.stopped = True
            warnings = ["restore interrupted; check `hub status`"]
        except Exception as e:  # restore is built not to raise; a bug must not hide the result
            warnings = [f"restore failed: {type(e).__name__}: {e}"]
        for w in warnings:
            ui.warn(f"hub: {w}")
        self._hub_warnings.extend(warnings)

    def _log_path(self, scenario: Scenario, example: str, stamp: datetime) -> Path:
        return self.cfg.board_dir(scenario.board) / "logs" / f"{example}-{stamp:%Y%m%d-%H%M%S}.log"

    def _host(
        self,
        argv: list[str],
        log: Path,
        timeout: float,
        into: list[CommandRecord] | None = None,
    ) -> CommandRecord:
        """Run a host command for its record; Ctrl-C leaves a stub record and propagates."""
        ui.info("$ " + " ".join(argv))
        shown = str(log.relative_to(self.opts.repo))
        try:
            rec = replace(self.run_command(argv, self.opts.repo, log, timeout), log=shown)
        except KeyboardInterrupt:
            if into is not None:
                into.append(
                    CommandRecord(tuple(argv), None, 0.0, error="interrupted by Ctrl-C", log=shown)
                )
            raise
        if into is not None:
            into.append(rec)
        return rec

    def _setup(self, scenario: Scenario, example: str, stamp: datetime, r: ExampleResult) -> bool:
        """Run the scenario's setup commands; on the first failure the example is an error."""
        log = self._log_path(scenario, example, stamp)
        for i, command in enumerate(scenario.setup, 1):
            argv = [part.format(example=example, board=scenario.board.key) for part in command]
            rec = self._host(
                argv,
                log.with_name(f"{log.stem}.setup{i}{log.suffix}"),
                scenario.hook_timeout,
                r.setup,
            )
            if not rec.ok:
                r.verdict, r.detail = "error", f"setup failed: {rec.summary()}"
                return False
        return True

    def _teardown(
        self, scenario: Scenario, example: str, stamp: datetime, r: ExampleResult
    ) -> None:
        """Run the scenario's teardown commands after any outcome; never raises.

        A failing command is a warning and leaves the verdict alone. A command that needs the
        port or chip of a board that was never detected is not run. Ctrl-C skips the rest.
        """
        log = self._log_path(scenario, example, stamp)
        known = {"port": r.port, "chip": r.chip, "mac": r.mac}
        try:
            for i, command in enumerate(scenario.teardown, 1):
                path = log.with_name(f"{log.stem}.teardown{i}{log.suffix}")
                shown = str(path.relative_to(self.opts.repo))
                unknown = sorted(
                    f for f in placeholders(command) if f in known and known[f] is None
                )
                if unknown:
                    text = f"not run: {{{unknown[0]}}} unknown"
                    r.teardown.append(CommandRecord(command, None, 0.0, error=text, log=shown))
                    ui.warn(f"teardown: {' '.join(command)}: {text}")
                    continue
                port = r.port
                resolver = self._resolvers.get(scenario.board.key)
                wants_port = "port" in placeholders(command)
                if wants_port and resolver is not None and resolver.ident.location is not None:
                    try:
                        port = resolver.current_tty(wait=False)  # only a tty confirmed there
                    except Exception as e:  # a failing USB listing must not lose the result
                        text = (
                            "teardown command skipped: the board's port could not be looked up "
                            f"({type(e).__name__}: {e}): {' '.join(command)}"
                        )
                        r.teardown.append(CommandRecord(command, None, 0.0, error=text, log=shown))
                        r.detail += f"; {text}"
                        ui.warn(text)
                        continue
                if wants_port and port is None:
                    text = (
                        "teardown command skipped: the board's port was not confirmed "
                        f"after the restore: {' '.join(command)}"
                    )
                    r.teardown.append(CommandRecord(command, None, 0.0, error=text, log=shown))
                    r.detail += f"; {text}"
                    ui.warn(text)
                    continue
                argv = [
                    part.format(
                        port=port,
                        chip=r.chip,
                        mac=r.mac,
                        example=example,
                        board=scenario.board.key,
                    )
                    for part in command
                ]
                try:
                    rec = self._host(argv, path, scenario.hook_timeout, r.teardown)
                except Exception as e:  # one broken hook must not keep the others from running
                    rec = CommandRecord(
                        tuple(argv), None, 0.0, error=f"{type(e).__name__}: {e}", log=shown
                    )
                    r.teardown.append(rec)
                if not rec.ok:
                    ui.warn(f"teardown: {rec.summary()}")
        except KeyboardInterrupt:
            ui.progress_done()
            print()
            for command in scenario.teardown[len(r.teardown) :]:
                r.teardown.append(
                    CommandRecord(command, None, 0.0, error="interrupted by Ctrl-C", log="")
                )
            self.stopped = True
            ui.warn("teardown interrupted; the remaining commands were skipped")

    def _run_example(
        self, scenario: Scenario, example: str, stamp: datetime, r: ExampleResult
    ) -> None:
        board = scenario.board
        if not self._setup(scenario, example, stamp, r):
            return
        if self.opts.build and not _run(self.cfg.build_for(board), self.opts.repo, example=example):
            r.verdict, r.detail = "fail", "build failed"
            return

        d = self._device_for(scenario)
        resolver = self.resolver_for(board)
        # Before any hub work, and before the result names the port: nothing is learned from,
        # flashed to or torn down on a port that is refused (teardown skips `{port}` then).
        try:
            resolver.check_before_flash(board, d.port)
        except device.PortRequired:
            resolver.note_missing()  # a refused tty must not stay the board's confirmed one
            self.device = None
            raise
        r.port, r.chip, r.mac = d.port, d.chip, d.mac

        selected = steps_for(scenario, self.opts.mode)
        hubsteps: HubSteps | None = None
        if any(s.hub_action for s in selected):
            hubsteps = self._hubsteps = self.open_hub(d.port)
            resolver.lister, resolver.sleep = hubsteps.lister, hubsteps.sleep
            hubsteps.identity = resolver
            # Read before the flash: boards may trade tty names while they re-enumerate, and
            # the location read afterwards could be another board's.
            if (location := hubsteps.location) is None:
                resolver.forget_location()  # an old location must not stand in for this one
            else:
                resolver.learn_location(location)

        if not _run(self.cfg.flash_for(board), self.opts.repo, example=example, port=d.port):
            r.verdict, r.detail = "fail", "flash failed"
            return

        extra: dict[str, Any] = {}
        if resolver.ident.location is not None:
            # a native-USB board may come back under another tty name: follow its location
            tty = resolver.current_tty(wait=True)
            if tty is None:
                r.verdict, r.detail = "fail", "the board did not return after flashing"
                return
            d = self.device = replace(d, port=tty)
            r.port = tty
            if hubsteps is not None:
                hubsteps.port = tty
            self._resolver = resolver
            extra["identity"] = resolver
        log = self._log_path(scenario, example, stamp)
        r.log = str(log.relative_to(self.opts.repo))
        # Resets into the app on open, as the board's `reset` says.
        with (
            SerialLines(d.port, log, baud=board.baud, reset=board.reset, **extra) as lines,
            self._hub_guard(r, lines, "identity" in extra),
        ):
            chosen = {id(s) for s in selected}
            total = len(selected)
            captured: dict[str, str] = {}  # named groups matched so far, for `(?P=name)`
            n = 0
            for step in scenario.steps:
                # A step that declares a name owns it from here on: whatever it does not
                # capture must not survive from an earlier step. Its own references are
                # resolved first, so it may still compare against the earlier value.
                declared = {name for p in step.expect for name in defines(p)}
                if id(step) not in chosen:
                    # Skipped by the mode: what it would have captured is unknown, so a
                    # later reference fails instead of taking an earlier step's value.
                    for name in declared:
                        captured.pop(name, None)
                    continue
                n += 1
                # What a prompt, a probe or a run may use: only values that exist. A capture
                # never stands in for a reserved name, so an unknown `{mac}` stays unknown.
                subst = {k: v for k, v in captured.items() if k not in PROBE_FIELDS}
                port_now = getattr(lines, "current_port", d.port)
                subst |= {"port": port_now, "example": example, "board": board.key, "chip": d.chip}
                if d.mac is not None:
                    subst["mac"] = d.mac
                shown = subst
                if (
                    "port" in placeholders((step.say, step.confirm or ""))
                    and self._resolver is not None
                    and self._resolver.ident.location is not None
                ):
                    # a prompt names the tty at the board's location, or nothing at all
                    tty = self._resolver.current_tty(wait=False)
                    shown = {k: v for k, v in subst.items() if k != "port"}
                    if tty is not None:
                        shown["port"] = tty
                say, lacked = render_prompt(step.say, shown)
                confirm = None
                if step.confirm is not None:
                    confirm, more = render_prompt(step.confirm, shown)
                    lacked += tuple(name for name in more if name not in lacked)
                unset = placeholders((*step.probe, *step.run)) - set(subst)
                missing = [
                    f"(?P={name})"
                    for name in sorted(
                        {
                            name
                            for p in (*step.expect, step.reject or "", step.serial_reject or "")
                            for name in references(p)
                        }
                        - set(captured)
                    )
                ] + sorted(unset - PROBE_FIELDS)
                if missing or unset:
                    ui.step(n, total, say)
                    _warn_lacked(lacked)
                    detail = (
                        f"nothing captured for {missing[0]}: its step was skipped or failed"
                        if missing
                        else "no value for {mac}: the board's MAC address is unknown"
                    )
                    res = StepResult(say, False, detail, optional=step.optional, lacked=lacked)
                    ui.verdict(res.ok, res.detail, res.optional, res.unverified)
                    r.steps.append(res)
                    for name in declared:
                        captured.pop(name, None)
                    if res.failed and not self._ask_muted(
                        lines, "Continue with the next step?", False
                    ):
                        break
                    continue
                step = replace(
                    step,
                    say=say,
                    confirm=confirm,
                    expect=tuple(resolve(p, captured) for p in step.expect),
                    reject=resolve(step.reject, captured) if step.reject else None,
                    serial_reject=(
                        resolve(step.serial_reject, captured) if step.serial_reject else None
                    ),
                )
                for name in declared:
                    captured.pop(name, None)
                while True:
                    ui.step(n, total, step.say)
                    seconds: float | None = None
                    if step.arm and step.confirm is None:
                        # Start the clock only once the operator has read the
                        # instruction, and judge only what happens from now on.
                        if not self.opts.assume_yes:
                            if step.duration is not None:
                                seconds = self._ready_duration_quietly(
                                    lines, step.say, step.duration
                                )
                            else:
                                self._ready_quietly(lines, step.say)
                        if not step.probe:
                            lines.drain()
                    # An attended watch ends early on Enter: the operator has seen enough.
                    stop = (
                        ui.enter_pressed
                        if step.attended and step.duration is not None and not self.opts.assume_yes
                        else None
                    )
                    res = self._attempt(step, subst, lines, log, n, seconds, stop)
                    res = replace(res, lacked=lacked)
                    ui.verdict(res.ok, res.detail, res.optional, res.unverified)
                    # `-y` must not retry: answering its default (yes) would loop forever.
                    # nor retry a bench fault: the same hub error would come back
                    if not res.failed or self.opts.assume_yes or res.error:
                        break
                    if not self._ask_muted(lines, "Retry this step?"):
                        break
                _warn_lacked(lacked)
                if res.failed and not self.opts.assume_yes:
                    res = replace(res, note=self._note_quietly(lines))
                captured.update(res.captured)
                r.steps.append(res)
                if res.failed and not self._ask_muted(lines, "Continue with the next step?", False):
                    break

        failed = [s for s in r.steps if s.failed]
        unverified = [s for s in r.steps if s.unverified]
        complete = len(r.steps) == len(selected)
        errors = [s for s in r.steps if s.error and not s.optional]
        if errors:
            r.verdict = "error"
        elif failed or not complete:
            r.verdict = "fail"
        else:
            # An optional step nobody looked at is reported, but holds nothing back.
            required = any(not s.optional for s in unverified)
            r.verdict = "unverified" if required else "pass"
        passed = len(r.steps) - len(failed) - len(unverified)
        r.detail = f"{passed}/{len(selected)} steps passed"
        if unverified:
            r.detail += f", {len(unverified)} unverified"
        if errors:
            r.detail += f"; {errors[0].detail}"

    def _launch_subst(
        self,
        argv: tuple[str, ...] | list[str],
        subst: dict[str, str],
        serial: SerialLines,
        hubsteps: HubSteps | None,
    ) -> dict[str, str] | None:
        """`subst` with `{port}` resolved right now, for a hook about to launch.

        With a known USB location (a hub example, or any later one) the board's tty there,
        never the reader's port: waiting up to `RESET_GRACE` for a board still re-enumerating,
        at once while a hub cut is active; None if nothing is there. Without a location the
        reader's current port.
        """
        if "port" not in placeholders(tuple(argv)):
            return subst
        resolver = self._resolver
        if resolver is not None and resolver.ident.location is not None:
            # a native-USB board may come back under another tty name
            found = resolver.current_tty(wait=not (hubsteps is not None and bool(hubsteps.cuts)))
            return None if found is None else {**subst, "port": found}
        return {**subst, "port": getattr(serial, "current_port", subst["port"])}

    def _port_missing(self, step: Step, hook: str, hub: dict[str, Any] | None) -> StepResult:
        return StepResult(
            step.say,
            False,
            f"the board's port did not return within {serial_lines.RESET_GRACE:g} s; "
            f"{hook} not started",
            optional=step.optional,
            hub=hub,
        )

    def _attempt(
        self,
        step: Step,
        subst: dict[str, str],
        serial: SerialLines,
        log: Path,
        n: int,
        seconds: float | None,
        stop: Callable[[], bool] | None,
    ) -> StepResult:
        """One try at a step: reset, start the probe, run the action, then judge.

        A probe step judges its command's stdout; its serial lines are judged only against
        `serial_reject`. A failing `run` command fails the step before any judging.
        """
        hub_record: dict[str, Any] | None = None
        hubsteps = self._hubsteps
        switched_on = False
        if step.hub_action:
            assert hubsteps is not None  # built whenever a selected step has a hub modifier
            try:
                hub_record = (
                    hubsteps.apply(step, serial) if step.hub_switch else hubsteps.open_channel(step)
                )
                # `apply` drained right before the switch: a second drain would hide a panic
                switched_on = step.hub_switch and (
                    step.power in ("on", "cycle") or step.data == "on"
                )
            except HubError as e:
                return StepResult(
                    step.say,
                    False,
                    f"hub: {e}",
                    optional=step.optional,
                    error=True,
                    hub=hubsteps.last_record,
                )
        if step.reset and not step.probe and not serial.reset():
            return StepResult(
                step.say, False, "the board did not reset", optional=step.optional, hub=hub_record
            )
        started = time.monotonic()
        record: CommandRecord | None = None
        with ExitStack() as stack:
            probe: ProbeLines | None = None
            guard: GuardedLines | None = None
            source: LineSource = serial
            if step.probe:
                if step.serial_reject and not switched_on:
                    # a panic the probe triggers must be judged, so clear the backlog first
                    serial.drain()
                probe_subst = self._launch_subst(step.probe, subst, serial, hubsteps)
                if probe_subst is None:
                    return self._port_missing(step, "probe", hub_record)
                argv = [part.format(**probe_subst) for part in step.probe]
                ui.info("$ " + " ".join(argv))
                probe_log = log.with_name(f"{log.stem}.probe{n}{log.suffix}")
                try:
                    probe = stack.enter_context(self.open_probe(argv, self.opts.repo, probe_log))
                except (FileNotFoundError, PermissionError) as e:
                    raise device.missing_tool(argv[0], e) from e
                source = probe
                if step.serial_reject:
                    guard = GuardedLines(probe, serial, re.compile(step.serial_reject))
                    source = guard
            if step.run:
                if (
                    step.duration is not None
                    and not step.reset
                    and not step.probe
                    and not switched_on
                ):
                    # judge the board's reaction to the action, not what earlier steps left behind
                    serial.drain()
                run_log = log.with_name(f"{log.stem}.run{n}{log.suffix}")
                run_subst = self._launch_subst(step.run, subst, serial, hubsteps)
                if run_subst is None:
                    return self._port_missing(step, "run", hub_record)
                record = self._host(
                    [part.format(**run_subst) for part in step.run], run_log, step.run_timeout
                )
                if not record.ok:
                    return StepResult(
                        step.say,
                        False,
                        f"run failed: {record.summary()}",
                        optional=step.optional,
                        run=record,
                        hub=hub_record,
                    )
            sampler = None
            csv_warning: str | None = None
            try:
                if step.current is not None:
                    assert hubsteps is not None
                    sampler = hubsteps.new_sampler()
            except HubError as e:
                return StepResult(
                    step.say,
                    False,
                    f"hub: {e}",
                    optional=step.optional,
                    error=True,
                    hub=hub_record,
                )
            ended_by_operator = False

            def watch_stop() -> bool:
                nonlocal ended_by_operator
                assert stop is not None
                ended_by_operator = stop()
                return ended_by_operator

            try:
                # The sampler runs for the watch only and is stopped before anything is judged.
                with sampler if sampler is not None else nullcontext():
                    res = run_step(
                        step,
                        source,
                        lambda q: self._ask_quietly(serial, q),
                        duration=seconds,
                        stop=watch_stop if stop is not None else None,
                    )
                if (
                    res.ok
                    and switched_on
                    and step.duration is not None
                    and not step.probe
                    and not ended_by_operator
                    and not (hubsteps is not None and hubsteps.cuts)
                    # A window shorter than the reset grace cannot report a board that never
                    # came back: ask the reader once the switch-on's grace is over.
                    and not serial.wait_connected()
                ):
                    res = StepResult(
                        step.say,
                        False,
                        "the board did not reconnect within "
                        f"{serial_lines.RESET_GRACE:g} s of the switch-on",
                        optional=step.optional,
                    )
                if guard is not None and res.ok:
                    guard.check()  # a line that came in after the last poll still counts
            except SerialRejected as e:
                res = StepResult(
                    step.say, False, f"rejected serial line: {e.line!r}", optional=step.optional
                )
            finally:
                # also on Ctrl-C or an unexpected error: the samples are the evidence
                if sampler is not None:
                    csv_warning = self._save_current(sampler, log, n)
            res = replace(res, hub=hub_record)
            if sampler is not None:
                res = self._judge_current(res, step, sampler)
                if csv_warning is not None:
                    res = replace(res, detail=f"{res.detail}; {csv_warning}")
            if res.failed and probe is not None:
                res = replace(res, detail=f"{res.detail}; {probe.exit_note()}")
        if step.probe and serial.link_lost_since(started):
            ui.warn("serial connection lost during this step; the board was not judged")
        return replace(res, run=record) if record is not None else res

    def _save_current(self, sampler: CurrentSampler, log: Path, n: int) -> str | None:
        """Save the samples beside the log; a failure is a warning, never an exception."""
        path = log.with_name(f"{log.stem}.current{n}.csv")
        try:
            warning = write_current_csv(path, list(sampler.samples), sampler.started)
        except Exception as e:  # must not mask the exception the step is leaving with
            warning = f"current csv not written: {e}"
        if warning is not None:
            ui.warn(warning)
        return warning

    def _judge_current(self, res: StepResult, step: Step, sampler: CurrentSampler) -> StepResult:
        """Judge the sampled current and print its line."""
        res = judge_current(res, step, sampler)
        summary = (res.hub or {}).get("current", {})
        if sampler.warning:
            ui.warn(sampler.warning)
        if sampler.error is not None:
            ui.info(f"current: {sampler.error}")
        elif summary.get("samples"):
            ui.info(
                f"current mean {summary['mean_ma']} mA, "
                f"{summary['min_ma']}\u2013{summary['max_ma']} mA, {summary['samples']} samples"
            )
        else:
            ui.info("current: no samples")
        return res

    def _record(self, scenario: Scenario, r: ExampleResult) -> None:
        path = self.cfg.board_dir(scenario.board) / "results.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            row = asdict(r)
            for step in row["steps"]:
                if step["hub"] is None:  # only steps with a hub modifier carry the key
                    del step["hub"]
                if not step["error"]:  # likewise `error`, so old rows stay byte-identical
                    del step["error"]
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    def summary(self) -> None:
        ui.heading("Summary")
        for r in self.results:
            ui.verdict(
                r.verdict == "pass",
                f"{r.example:28} {r.verdict:10} {r.detail}",
                unverified=r.verdict == "unverified",
                skipped=r.verdict == "skipped",
            )
            for s in r.steps:
                if s.note:
                    print(f"      note: {s.say}: {s.note}")
            if r.log:
                print(f"      log: {r.log}")
