from __future__ import annotations

import argparse
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

import pytest

import rustyfarian_bench
from rustyfarian_bench import cli, client, config, device, runner
from rustyfarian_bench.config import BenchConfig, Board, Scenario, Step

from .fakes import FakeHub, forbid_real_serial


@pytest.fixture(autouse=True)
def no_bench_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """The developer's own shell must not decide whether `--bench` is required."""
    monkeypatch.delenv(client.URL_ENV, raising=False)


@pytest.mark.parametrize(
    ("outcome", "code"),
    [("pass", 0), ("fail", 1), ("error", 1), ("unverified", 3), ("incomplete", 3)],
)
def test_run_exit_code_follows_the_session_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, code: int
) -> None:
    cfg = BenchConfig(tmp_path / "bench", ("true",), ("true",), {}, ())
    monkeypatch.setattr(config, "load", lambda repo: cfg)
    monkeypatch.setattr(BenchConfig, "find", lambda self, target: ())
    monkeypatch.setattr(runner.Session, "run", lambda self, scenarios, first_example: outcome)

    assert cli.main(["--repo", str(tmp_path), "run", "s3", "-y"]) == code


def _run_with_sigterm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, steps: tuple[Step, ...], *flags: str
) -> tuple[int, list[int]]:
    """`run` over a scenario with `steps`, the run itself being SIGTERMed.

    Returns the exit code and what a stand-in SIGTERM handler (installed first, so a missing
    wrapper cannot kill the test run) was called with; the stand-in must be back afterwards.
    """
    import signal

    board = Board("s3", "esp32s3", "S3")
    scenario = Scenario("chk", board, ("ex",), steps, tmp_path / "chk.toml")
    cfg = BenchConfig(tmp_path / "bench", ("true",), ("true",), {"s3": board}, (scenario,))
    monkeypatch.setattr(config, "load", lambda repo: cfg)
    monkeypatch.setattr(BenchConfig, "find", lambda self, target: (scenario,))

    def terminated(self: runner.Session, scenarios: object, first_example: object) -> str:
        signal.raise_signal(signal.SIGTERM)  # what `serve` or a dropped SSH session sends
        return "pass"

    monkeypatch.setattr(runner.Session, "run", terminated)
    seen: list[int] = []

    def stand_in(signum: int, frame: object) -> None:
        seen.append(signum)

    before = signal.signal(signal.SIGTERM, stand_in)
    try:
        code = cli.main(["--repo", str(tmp_path), "run", "s3", "-y", *flags])
        assert signal.getsignal(signal.SIGTERM) is stand_in  # the run put it back
    finally:
        signal.signal(signal.SIGTERM, before)
    return code, seen


def test_a_sigterm_during_a_hub_run_is_the_ctrl_c_path_and_the_handler_comes_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    steps = (Step(say="cold", power="cycle", expect=("boot",)),)

    code, seen = _run_with_sigterm(tmp_path, monkeypatch, steps)

    assert code == 130
    assert seen == []  # the run's own handler took it, not the previous one


def test_a_run_without_hub_steps_leaves_the_signal_handlers_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, seen = _run_with_sigterm(tmp_path, monkeypatch, (Step(say="s", expect=("a",)),))

    assert code == 0
    assert len(seen) == 1  # the previous handler still decides what SIGTERM does


def test_hub_steps_the_mode_skips_do_not_wrap_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    steps = (
        Step(say="plain", expect=("a",)),
        Step(say="cold", power="cycle", expect=("boot",), attended=True),
    )

    code, seen = _run_with_sigterm(tmp_path, monkeypatch, steps, "--unattended")

    assert code == 0
    assert len(seen) == 1


def test_run_exit_code_is_2_for_a_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def bad(repo: Path) -> BenchConfig:
        raise config.ConfigError("broken")

    monkeypatch.setattr(config, "load", bad)

    assert cli.main(["--repo", str(tmp_path), "run", "s3", "-y"]) == 2


def test_list_prints_the_smoke_fixture(capsys: pytest.CaptureFixture[str]) -> None:
    # `just smoke-install` runs `list` against this fixture; keep the two in step.
    repo = Path(__file__).parent / "fixtures" / "consumer"

    assert cli.main(["--repo", str(repo), "list"]) == 0
    assert "s3/smoke" in capsys.readouterr().out


def test_detect_without_espflash_warns_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def missing(port: str) -> NoReturn:
        raise device.MissingTool("cannot run 'espflash'; install it with `cargo install espflash`")

    monkeypatch.setattr(device, "candidate_ports", lambda: ["/dev/cu.usbmodem1"])
    monkeypatch.setattr(device, "probe", missing)

    assert cli.main(["detect"]) == 1
    assert "cargo install espflash" in capsys.readouterr().out


def _capture_options(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[runner.Options]:
    cfg = BenchConfig(tmp_path / "bench", ("true",), ("true",), {}, ())
    seen: list[runner.Options] = []
    real_init = runner.Session.__init__

    def spy(self: runner.Session, c: BenchConfig, opts: runner.Options) -> None:
        seen.append(opts)
        real_init(self, c, opts)

    monkeypatch.setattr(config, "load", lambda repo: cfg)
    monkeypatch.setattr(BenchConfig, "find", lambda self, target: ())
    monkeypatch.setattr(runner.Session, "__init__", spy)
    monkeypatch.setattr(runner.Session, "run", lambda self, scenarios, first_example: "pass")
    return seen


@pytest.mark.parametrize(
    ("flags", "mode", "assume_yes"),
    [
        ([], None, False),
        (["-y"], None, True),
        (["--unattended"], "unattended", True),
        (["--attended"], "attended", False),
        (["--attended", "-y"], "attended", True),
    ],
)
def test_run_mode_flags_reach_the_options(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flags: list[str],
    mode: str | None,
    assume_yes: bool,
) -> None:
    seen = _capture_options(tmp_path, monkeypatch)

    assert cli.main(["--repo", str(tmp_path), "run", "s3", *flags]) == 0

    (opts,) = seen
    assert opts.mode == mode
    assert opts.assume_yes is assume_yes


def test_unattended_and_attended_are_mutually_exclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _capture_options(tmp_path, monkeypatch)

    with pytest.raises(SystemExit) as exc:
        cli.main(["--repo", str(tmp_path), "run", "s3", "--unattended", "--attended"])

    assert exc.value.code == 2
    assert seen == []


@pytest.mark.parametrize(("flags", "twins"), [([], True), (["--no-twins"], False)])
def test_no_twins_reaches_the_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str], twins: bool
) -> None:
    seen = _capture_options(tmp_path, monkeypatch)

    assert cli.main(["--repo", str(tmp_path), "run", "s3", *flags]) == 0

    (opts,) = seen
    assert opts.twins is twins


def _no_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make `from . import server` import afresh, and never start a real server if it works."""

    def never(*a: object, **k: object) -> NoReturn:
        raise AssertionError("uvicorn must not start in a unit test")

    monkeypatch.setattr("uvicorn.run", never)
    monkeypatch.delitem(sys.modules, "rustyfarian_bench.server", raising=False)
    # `from . import server` takes the package attribute first, if an earlier test set it
    monkeypatch.delattr(rustyfarian_bench, "server", raising=False)


def test_serve_without_the_extra_hints_at_it_and_exits_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _no_server(monkeypatch)
    # A None entry makes `import` raise ModuleNotFoundError, as if the extra were absent.
    for name in ("fastapi", "uvicorn"):
        monkeypatch.setitem(sys.modules, name, None)

    assert cli.main(["serve"]) == 2
    assert "rustyfarian-bench[serve]" in capsys.readouterr().out


def test_serve_does_not_hide_a_missing_module_of_our_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only the serve extra's modules turn into the hint; any other import error is a bug.
    _no_server(monkeypatch)
    monkeypatch.setitem(sys.modules, "rustyfarian_bench.server", None)

    with pytest.raises(ModuleNotFoundError):
        cli.main(["serve"])


def test_submit_maps_a_missing_tool_to_exit_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def missing(args: object) -> NoReturn:
        raise device.MissingTool("cannot run 'just'")

    monkeypatch.setattr(client, "cmd_submit", missing)

    argv = ["--repo", str(tmp_path), "submit", "s3", "ex", "--bench", "http://x"]
    assert cli.main(argv) == 2
    assert "cannot run 'just'" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("flags", "expected"), [([], None), (["--detect-timeout", "12"], 12.0)], ids=["absent", "12"]
)
def test_detect_timeout_reaches_the_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str], expected: float | None
) -> None:
    seen = _capture_options(tmp_path, monkeypatch)

    assert cli.main(["--repo", str(tmp_path), "run", "s3", *flags]) == 0

    (opts,) = seen
    assert opts.detect_timeout == expected


@pytest.mark.parametrize(
    ("flags", "expected"), [([], False), (["--unique-board"], True)], ids=["default", "set"]
)
def test_unique_board_reaches_the_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str], expected: bool
) -> None:
    seen = _capture_options(tmp_path, monkeypatch)

    assert cli.main(["--repo", str(tmp_path), "run", "s3", *flags]) == 0

    (opts,) = seen
    assert opts.unique_board is expected


@pytest.mark.parametrize("bad", ["0", "-1", "soon", "nan"])
def test_run_rejects_a_detect_timeout_that_is_not_a_positive_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    seen = _capture_options(tmp_path, monkeypatch)

    with pytest.raises(SystemExit) as exc:
        cli.main(["--repo", str(tmp_path), "run", "s3", "--detect-timeout", bad])

    assert exc.value.code == 2
    assert seen == []


@pytest.mark.parametrize(
    ("flags", "expected"), [([], 30.0), (["--detect-timeout", "5"], 5.0)], ids=["default", "5"]
)
def test_serve_passes_the_detect_timeout_to_the_server(
    monkeypatch: pytest.MonkeyPatch, flags: list[str], expected: float
) -> None:
    _no_server(monkeypatch)
    calls: list[tuple[object, ...]] = []
    fake = types.ModuleType("rustyfarian_bench.server")
    fake.serve = lambda *a, **kw: calls.append(a)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "rustyfarian_bench.server", fake)

    assert cli.main(["serve", *flags]) == 0

    [(host, port, outbox, _job_timeout, detect_timeout)] = calls
    assert (host, port, outbox) == ("127.0.0.1", 8000, Path("outbox"))
    assert detect_timeout == expected


def _fake_serve(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    _no_server(monkeypatch)
    calls: list[dict[str, object]] = []
    fake = types.ModuleType("rustyfarian_bench.server")
    fake.serve = lambda *a, **kw: calls.append(kw)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "rustyfarian_bench.server", fake)
    return calls


def test_serve_passes_the_token_file_and_the_tls_files_to_the_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_serve(monkeypatch)
    flags = ["--host", "0.0.0.0", "--token-file", "t.toml"]
    flags += ["--ssl-certfile", "c.pem", "--ssl-keyfile", "k.pem"]

    assert cli.main(["serve", *flags]) == 0

    [kw] = calls
    assert kw == {
        "token_file": Path("t.toml"),
        "ssl_certfile": Path("c.pem"),
        "ssl_keyfile": Path("k.pem"),
        "parts_file": None,
    }


def test_serve_without_the_flags_passes_none_for_each(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_serve(monkeypatch)

    assert cli.main(["serve"]) == 0

    [kw] = calls
    assert kw == {
        "token_file": None,
        "ssl_certfile": None,
        "ssl_keyfile": None,
        "parts_file": None,
    }


def test_serve_passes_the_parts_file_to_the_server(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_serve(monkeypatch)

    assert cli.main(["serve", "--parts", "etc/parts.toml"]) == 0

    [kw] = calls
    assert kw["parts_file"] == Path("etc/parts.toml")


def test_serve_refusing_to_start_is_exit_2_with_the_reason(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _no_server(monkeypatch)
    fake = types.ModuleType("rustyfarian_bench.server")

    def refuse(*a: object, **kw: object) -> NoReturn:
        raise config.ConfigError("serving on 0.0.0.0 needs --token-file")

    fake.serve = refuse  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "rustyfarian_bench.server", fake)

    assert cli.main(["serve", "--host", "0.0.0.0"]) == 2
    assert "--token-file" in capsys.readouterr().out


def _capture_submit(monkeypatch: pytest.MonkeyPatch) -> list[argparse.Namespace]:
    seen: list[argparse.Namespace] = []

    def grab(args: argparse.Namespace) -> int:
        seen.append(args)
        return 0

    monkeypatch.setattr(client, "cmd_submit", grab)
    return seen


def test_submit_takes_the_bench_url_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _capture_submit(monkeypatch)
    monkeypatch.setenv("RUSTYFARIAN_BENCH_URL", "https://bench.example.net:8443")

    assert cli.main(["--repo", str(tmp_path), "submit", "s3", "ex"]) == 0

    [args] = seen
    assert args.bench == "https://bench.example.net:8443"


def test_submit_parses_part_into_args(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _capture_submit(monkeypatch)

    argv = ["--repo", str(tmp_path), "submit", "s3", "ex", "--bench", "http://x", "--part", "kite"]
    assert cli.main(argv) == 0

    [args] = seen
    assert args.part == "kite"


def test_submit_without_part_leaves_it_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _capture_submit(monkeypatch)

    assert cli.main(["--repo", str(tmp_path), "submit", "s3", "ex", "--bench", "http://x"]) == 0

    [args] = seen
    assert args.part is None


@pytest.mark.parametrize("option", [["--port", "/dev/ttyUSB0"], ["--probe"]])
def test_submit_still_refuses_port_and_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: list[str]
) -> None:
    seen = _capture_submit(monkeypatch)

    argv = ["--repo", str(tmp_path), "submit", "s3", "ex", "--bench", "http://x", *option]
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)

    assert exc.value.code == 2
    assert seen == []


def test_a_bench_flag_wins_over_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _capture_submit(monkeypatch)
    monkeypatch.setenv("RUSTYFARIAN_BENCH_URL", "https://bench.example.net:8443")

    argv = ["--repo", str(tmp_path), "submit", "s3", "ex", "--bench", "http://127.0.0.1:8000"]
    assert cli.main(argv) == 0

    [args] = seen
    assert args.bench == "http://127.0.0.1:8000"


@pytest.mark.parametrize("value", [None, ""], ids=["unset", "empty"])
def test_submit_without_a_bench_url_anywhere_names_both_ways(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    value: str | None,
) -> None:
    seen = _capture_submit(monkeypatch)
    if value is None:
        monkeypatch.delenv("RUSTYFARIAN_BENCH_URL", raising=False)
    else:
        monkeypatch.setenv("RUSTYFARIAN_BENCH_URL", value)

    with pytest.raises(SystemExit) as exc:
        cli.main(["--repo", str(tmp_path), "submit", "s3", "ex"])

    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "--bench" in err
    assert "RUSTYFARIAN_BENCH_URL" in err
    assert seen == []


def test_serve_passes_a_status_file_only_when_given(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_serve(monkeypatch)

    assert cli.main(["serve", "--status-file", "run/status.json"]) == 0

    [kw] = calls
    assert kw["status_file"] == Path("run/status.json")


# -- kiosk -----------------------------------------------------------------------------------


def _no_kiosk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make `from . import kiosk` import afresh: drop the module and the package attribute."""
    monkeypatch.delitem(sys.modules, "rustyfarian_bench.kiosk", raising=False)
    monkeypatch.delattr(rustyfarian_bench, "kiosk", raising=False)


_Call = tuple[tuple[object, ...], dict[str, object]]


def _fake_kiosk(monkeypatch: pytest.MonkeyPatch) -> list[_Call]:
    _no_kiosk(monkeypatch)
    calls: list[_Call] = []

    def run(*a: object, **kw: object) -> int:
        calls.append((a, kw))
        return 7

    fake = types.ModuleType("rustyfarian_bench.kiosk")
    fake.run = run  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "rustyfarian_bench.kiosk", fake)
    return calls


def test_kiosk_flags_reach_run_and_its_exit_code_is_returned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_kiosk(monkeypatch)
    _fake_touch_reader(monkeypatch)
    flags = ["--status-file", "s.json", "--title", "T", "--address", "bench.local:8000"]
    flags += ["--fb-match", "fb9", "--once", "--png-dir", "pngs"]

    assert cli.main(["kiosk", *flags]) == 7

    [((path,), kw)] = calls
    assert path == Path("s.json")
    assert (kw["title"], kw["address"], kw["fb_match"]) == ("T", "bench.local:8000", "fb9")
    assert (kw["once"], kw["png_dir"]) == (True, Path("pngs"))
    assert kw["version"] == rustyfarian_bench.__version__
    assert callable(kw["wait"])


def test_kiosk_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in KIOSK_ENV:
        monkeypatch.delenv(var, raising=False)
    calls = _fake_kiosk(monkeypatch)
    readers = _fake_touch_reader(monkeypatch)

    assert cli.main(["kiosk"]) == 7

    [((path,), kw)] = calls
    assert path == Path("/run/rustyfarian-bench/status.json")
    assert (kw["once"], kw["png_dir"]) == (False, None)
    assert kw["sleep_after"] == 900
    assert kw["touch"] is readers[0]
    assert readers[0].args == (Path("/sys/class/input"), Path("/dev"), "ADS7846")


KIOSK_ENV = (
    "BENCH_TITLE",
    "BENCH_ADDRESS",
    "BENCH_FB_MATCH",
    "BENCH_SLEEP_AFTER",
    "BENCH_TOUCH_MATCH",
    "BENCH_SYSFS_INPUT",
    "BENCH_DEV_DIR",
)


class _FakeReader:
    def __init__(self, *args: object) -> None:
        self.args = args


def _fake_touch_reader(monkeypatch: pytest.MonkeyPatch) -> list[_FakeReader]:
    """Replace `TouchReader` so no test reads the machine's own /sys/class/input."""
    from rustyfarian_bench import kiosk_touch

    readers: list[_FakeReader] = []

    def build(*args: object) -> _FakeReader:
        readers.append(_FakeReader(*args))
        return readers[-1]

    monkeypatch.setattr(kiosk_touch, "TouchReader", build)
    return readers


def test_kiosk_sleep_after_reaches_run_with_a_touch_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BENCH_SLEEP_AFTER", raising=False)
    calls = _fake_kiosk(monkeypatch)
    readers = _fake_touch_reader(monkeypatch)

    assert cli.main(["kiosk", "--sleep-after", "30"]) == 7

    [(_, kw)] = calls
    assert kw["sleep_after"] == 30
    assert len(readers) == 1
    assert kw["touch"] is readers[0]


def test_kiosk_sleep_after_zero_is_accepted_and_builds_no_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_kiosk(monkeypatch)
    readers = _fake_touch_reader(monkeypatch)

    assert cli.main(["kiosk", "--sleep-after", "0"]) == 7

    [(_, kw)] = calls
    assert kw["sleep_after"] == 0
    assert kw["touch"] is None
    assert readers == []


@pytest.mark.parametrize("value", ["-1", "abc", "1.5", ""])
def test_kiosk_sleep_after_rejects_bad_values_with_exit_2(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    calls = _fake_kiosk(monkeypatch)

    with pytest.raises(SystemExit) as exit_info:
        cli.main(["kiosk", "--sleep-after", value])

    assert exit_info.value.code == 2
    assert calls == []


def test_kiosk_environment_sets_the_sleep_and_touch_defaults(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("BENCH_SLEEP_AFTER", "120")
    monkeypatch.setenv("BENCH_TOUCH_MATCH", "Goodix")
    monkeypatch.setenv("BENCH_SYSFS_INPUT", str(tmp_path / "input"))
    monkeypatch.setenv("BENCH_DEV_DIR", str(tmp_path / "dev"))
    calls = _fake_kiosk(monkeypatch)
    readers = _fake_touch_reader(monkeypatch)

    assert cli.main(["kiosk"]) == 7

    [(_, kw)] = calls
    assert kw["sleep_after"] == 120
    assert readers[0].args == (tmp_path / "input", tmp_path / "dev", "Goodix")


def test_kiosk_flag_beats_the_sleep_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BENCH_SLEEP_AFTER", "120")
    calls = _fake_kiosk(monkeypatch)
    _fake_touch_reader(monkeypatch)

    assert cli.main(["kiosk", "--sleep-after", "0"]) == 7

    assert calls[0][1]["sleep_after"] == 0


def test_kiosk_restores_the_sigterm_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    import signal

    calls = _fake_kiosk(monkeypatch)
    _fake_touch_reader(monkeypatch)
    before = signal.getsignal(signal.SIGTERM)

    cli.main(["kiosk"])

    assert calls
    assert signal.getsignal(signal.SIGTERM) is before


def test_kiosk_without_pillow_hints_at_the_extra_and_exits_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _no_kiosk(monkeypatch)
    monkeypatch.setitem(sys.modules, "PIL", None)  # as if the extra were absent

    assert cli.main(["kiosk"]) == 2
    assert "rustyfarian-bench[kiosk]" in capsys.readouterr().out


def test_kiosk_does_not_hide_a_missing_module_of_our_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_kiosk(monkeypatch)
    monkeypatch.setitem(sys.modules, "rustyfarian_bench.kiosk", None)

    with pytest.raises(ModuleNotFoundError):
        cli.main(["kiosk"])


def test_kiosk_once_builds_no_touch_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BENCH_SLEEP_AFTER", raising=False)
    calls = _fake_kiosk(monkeypatch)
    readers = _fake_touch_reader(monkeypatch)

    assert cli.main(["kiosk", "--once"]) == 7

    [(_, kw)] = calls
    assert kw["touch"] is None
    assert readers == []


def test_boards_requires_a_bench_url(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as e:
        cli.main(["--repo", str(tmp_path), "boards"])
    assert e.value.code == 2
    assert "--bench URL is required" in capsys.readouterr().err


def test_boards_takes_the_bench_url_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[argparse.Namespace] = []

    def grab(args: argparse.Namespace) -> int:
        seen.append(args)
        return 0

    monkeypatch.setattr(client, "cmd_boards", grab)
    monkeypatch.setenv(client.URL_ENV, "http://env.test")
    assert (
        cli.main(["--repo", str(tmp_path), "boards", "--probe", "--port", "a", "--port", "b"]) == 0
    )
    assert seen[0].bench == "http://env.test"
    assert seen[0].port == ["a", "b"]
    assert seen[0].probe is True


# -- hub ------------------------------------------------------------------------------------------

HUB_DEVICE = "/dev/cu.usbmodem-hub"
HUB_SERIAL = "2B98BDDFC1ECABCD"


@pytest.fixture
def hub_cli(monkeypatch: pytest.MonkeyPatch) -> FakeHub:
    """`rustyfarian-bench hub ...` against a FakeHub: no serial port, no real sleeping."""
    from rustyfarian_bench import hub, hub_map

    forbid_real_serial(monkeypatch)
    fake = FakeHub()

    class Wired(hub.SmartUSBHub):
        def __init__(self, port: str, **kw: object) -> None:
            super().__init__(port, opener=fake.opener)

        def cycle(
            self,
            ch: int,
            off_s: float = 2.0,
            sleep: object = None,
            before_on: Callable[[], None] | None = None,
        ) -> None:
            super().cycle(ch, off_s, fake.sleep, before_on)

        def measure(self, ch: int, seconds: float, *, clock: object = None) -> list[hub.Sample]:
            return super().measure(ch, seconds, clock=fake.clock)

    real_learn = hub_map.learn

    def quick_learn(h: object, serial: str, lister: object, **kw: object) -> hub_map.HubMap:
        return real_learn(h, serial, lister, sleep=fake.sleep, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(hub, "SmartUSBHub", Wired)
    monkeypatch.setattr(hub, "find_port", lambda serial=None: HUB_DEVICE)
    monkeypatch.setattr(hub, "port_serial", lambda port, *a, **k: HUB_SERIAL)
    monkeypatch.setattr(hub_map, "learn", quick_learn)
    monkeypatch.setattr("serial.tools.list_ports.comports", fake.lister)
    return fake


def _out(capsys: pytest.CaptureFixture[str]) -> str:
    seen = capsys.readouterr()
    return seen.out + seen.err


def test_hub_status_prints_firmware_and_every_channel(
    hub_cli: FakeHub, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hub_cli.power[3] = False
    hub_cli.ma[1] = 12

    assert cli.main(["hub", "status", "--map", str(tmp_path / "none.toml")]) == 0

    out = _out(capsys)
    lines = out.splitlines()
    assert "firmware 2.0" in lines and "hardware 3 (revision 0)" in lines
    assert "ch1 power=on data=on 4818 mV 12 mA location=-" in out
    assert "ch3 power=off" in out
    assert out.count("\nch") + out.startswith("ch") == 4


def test_hub_status_shows_the_mapped_location(
    hub_cli: FakeHub, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from rustyfarian_bench import hub_map

    path = tmp_path / "map.toml"
    hub_map.save(path, hub_map.HubMap(HUB_SERIAL, {1: "1-1.1"}))

    assert cli.main(["hub", "status", "--map", str(path)]) == 0

    out = _out(capsys)
    assert "location=1-1.1" in out
    assert "ch2 power=on data=on 4829 mV 0 mA location=-" in out


def test_hub_status_with_a_map_of_another_hub_warns_and_shows_no_locations(
    hub_cli: FakeHub, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from rustyfarian_bench import hub_map

    path = tmp_path / "map.toml"
    hub_map.save(path, hub_map.HubMap("OTHERHUB", {1: "1-1.1"}))

    assert cli.main(["hub", "status", "--map", str(path)]) == 0

    out = _out(capsys)
    warnings = [ln for ln in out.splitlines() if ln.startswith("!")]
    assert len(warnings) == 1 and "hub map" in warnings[0]
    assert "location=1-1.1" not in out
    assert out.count("location=-") == 4
    assert "Traceback" not in out


def test_hub_status_with_an_unreadable_map_still_shows_the_hub(
    hub_cli: FakeHub, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from rustyfarian_bench import hub_map
    from rustyfarian_bench.config import ConfigError

    def denied(path: Path) -> hub_map.HubMap | None:
        raise ConfigError(f"{path}: cannot read the hub map (Permission denied)")

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(hub_map, "load", denied)
    try:
        assert cli.main(["hub", "status", "--map", str(tmp_path / "map.toml")]) == 0
    finally:
        monkeypatch.undo()

    out = _out(capsys)
    warnings = [ln for ln in out.splitlines() if ln.startswith("!")]
    assert len(warnings) == 1 and "Permission denied" in warnings[0]
    assert "firmware 2.0" in out.splitlines()
    assert out.count("location=-") == 4


def test_hub_power_off_on_and_cycle(hub_cli: FakeHub, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["hub", "power", "2", "off"]) == 0
    assert hub_cli.power[2] is False
    assert cli.main(["hub", "power", "2", "on"]) == 0
    assert hub_cli.power[2] is True
    hub_cli.events.clear()
    assert cli.main(["hub", "power", "4", "cycle"]) == 0
    assert hub_cli.events == ["power 4 off", "sleep 2", "power 4 on"]
    assert hub_cli.power[4] is True


def test_hub_data_off_and_on(hub_cli: FakeHub) -> None:
    assert cli.main(["hub", "data", "1", "off"]) == 0
    assert hub_cli.data[1] is False
    assert cli.main(["hub", "data", "1", "on"]) == 0
    assert hub_cli.data[1] is True


def test_hub_measure_prints_the_summary(
    hub_cli: FakeHub, capsys: pytest.CaptureFixture[str]
) -> None:
    hub_cli.ma[1] = 80

    assert cli.main(["hub", "measure", "1", "--seconds", "1"]) == 0

    out = _out(capsys)
    assert "80" in out and "mV" in out


def test_hub_map_learns_prints_and_saves(
    hub_cli: FakeHub, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from rustyfarian_bench import hub_map

    path = tmp_path / "out" / "map.toml"
    argv = ["hub", "map", "--map", str(path), "--status-file", str(tmp_path / "none.json")]

    assert cli.main(argv) == 0

    out = _out(capsys)
    assert "1-1.1" in out and "restart" in out
    loaded = hub_map.load(path)
    assert loaded is not None and loaded.hub_serial == HUB_SERIAL
    assert loaded.channels == {1: "1-1.1", 2: "1-1.2", 3: "1-1.3", 4: "1-1.4"}


def test_hub_map_keeps_the_old_file_when_learning_fails(
    hub_cli: FakeHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rustyfarian_bench import hub_map

    path = tmp_path / "map.toml"
    hub_map.save(path, hub_map.HubMap(HUB_SERIAL, {1: "1-1.1", 2: "1-1.2"}))
    before = path.read_text()
    hub_cli.devices[1] = []
    calls = 0

    def flickering() -> list[Any]:
        nonlocal calls
        calls += 1
        ports = hub_cli.lister()
        if calls == 2:  # channel 1's off window: the board at 1-1.2 drops out
            return [p for p in ports if p.location != "1-1.2"]
        return ports

    monkeypatch.setattr("serial.tools.list_ports.comports", flickering)
    argv = ["hub", "map", "--map", str(path), "--status-file", str(tmp_path / "none.json")]

    assert cli.main(argv) != 0

    assert path.read_text() == before


def _running_status(path: Path) -> None:
    from datetime import UTC, datetime

    from rustyfarian_bench import status

    now = datetime.now(UTC)
    run = status.Running("bench-c3", "connect", now)
    path.write_text(status.Status("running", now, "v0.9.0", running=run).to_json())


def test_hub_map_refuses_while_a_job_runs_and_touches_nothing(
    hub_cli: FakeHub, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status_file = tmp_path / "status.json"
    _running_status(status_file)
    path = tmp_path / "map.toml"

    code = cli.main(["hub", "map", "--map", str(path), "--status-file", str(status_file)])

    assert code == 1
    assert "--force" in _out(capsys)
    assert hub_cli.events == [] and not path.exists()


def test_hub_map_force_maps_despite_a_running_job(hub_cli: FakeHub, tmp_path: Path) -> None:
    status_file = tmp_path / "status.json"
    _running_status(status_file)
    path = tmp_path / "map.toml"

    argv = ["hub", "map", "--force", "--map", str(path), "--status-file", str(status_file)]
    assert cli.main(argv) == 0
    assert path.exists()


def test_hub_map_with_an_ambiguous_vanish_saves_nothing(
    hub_cli: FakeHub, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hub_cli.shared_location = True
    path = tmp_path / "map.toml"

    code = cli.main(
        ["hub", "map", "--map", str(path), "--status-file", str(tmp_path / "none.json")]
    )

    assert code == 1
    assert not path.exists()
    assert hub_cli.power[1] is True
    assert "Traceback" not in _out(capsys)


def test_a_hub_error_is_one_line_exit_1_without_a_traceback(
    hub_cli: FakeHub, capsys: pytest.CaptureFixture[str]
) -> None:
    hub_cli.silent = True

    assert cli.main(["hub", "power", "1", "on"]) == 1

    out = _out(capsys).strip()
    assert len(out.splitlines()) == 1
    assert "Traceback" not in out


def test_hub_busy_is_exit_1_with_a_hint(
    hub_cli: FakeHub, capsys: pytest.CaptureFixture[str]
) -> None:
    hub_cli.busy = True

    assert cli.main(["hub", "status"]) == 1
    assert "another process" in _out(capsys)


def test_no_hub_attached_is_exit_1(
    hub_cli: FakeHub, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from rustyfarian_bench import hub

    def none(serial: str | None = None) -> str:
        raise hub.HubNotFound("no SmartUSBHub attached")

    monkeypatch.setattr(hub, "find_port", none)

    assert cli.main(["hub", "status"]) == 1
    assert "no SmartUSBHub" in _out(capsys)


def test_hub_status_with_a_corrupt_map_warns_and_still_shows_the_hub(
    hub_cli: FakeHub, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "map.toml"
    path.write_text("hub_serial = [")

    assert cli.main(["hub", "status", "--map", str(path)]) == 0

    out = _out(capsys)
    assert "not valid TOML" in out and out.count("location=-") == 4


def test_ctrl_c_restores_power_and_exits_130(
    hub_cli: FakeHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(hub_cli, "sleep", interrupted)

    assert cli.main(["hub", "power", "1", "cycle"]) == 130
    assert hub_cli.power[1] is True


@pytest.mark.parametrize(
    "argv",
    [
        ["hub"],
        ["hub", "power", "5", "on"],
        ["hub", "power", "0", "on"],
        ["hub", "power", "1", "toggle"],
        ["hub", "data", "1", "cycle"],
        ["hub", "measure", "1", "--seconds", "0"],
        ["hub", "bogus"],
    ],
)
def test_hub_usage_errors_are_exit_2(
    hub_cli: FakeHub, argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as caught:
        cli.main(argv)
    assert caught.value.code == 2
    assert hub_cli.requests == []


def test_hub_help_lists_the_actions(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        cli.main(["hub", "--help"])
    assert caught.value.code == 0
    out = capsys.readouterr().out
    for action in ("status", "map", "power", "data", "measure"):
        assert action in out


def test_hub_map_with_an_unwritable_path_fails_before_any_power_is_cut(
    hub_cli: FakeHub, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    argv = [
        "hub", "map", "--map", str(blocker / "map.toml"),
        "--status-file", str(tmp_path / "none.json"),
    ]  # fmt: skip

    assert cli.main(argv) == 1

    assert not any(r[2] == 0x01 for r in hub_cli.requests), "a power frame was sent"
    out = _out(capsys).strip()
    assert "cannot write" in out
    assert sum(ln.startswith("!") for ln in out.splitlines()) == 1


def test_hub_map_keeps_the_entry_of_an_off_channel_and_warns_about_the_unmapped(
    hub_cli: FakeHub, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from rustyfarian_bench import hub_map

    path = tmp_path / "map.toml"
    hub_map.save(path, hub_map.HubMap(HUB_SERIAL, {2: "1-1.2"}))
    hub_cli.power[2] = False
    hub_cli.devices[3] = []
    argv = ["hub", "map", "--map", str(path), "--status-file", str(tmp_path / "none.json")]

    assert cli.main(argv) == 0

    loaded = hub_map.load(path)
    assert loaded is not None
    assert loaded.channels == {1: "1-1.1", 2: "1-1.2", 3: None, 4: "1-1.4"}
    assert "unmapped: ch3" in _out(capsys)


def test_hub_map_that_maps_nothing_saves_nothing_and_exits_1(
    hub_cli: FakeHub, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hub_cli.devices = {n: [] for n in (1, 2, 3, 4)}
    path = tmp_path / "map.toml"
    argv = ["hub", "map", "--map", str(path), "--status-file", str(tmp_path / "none.json")]

    assert cli.main(argv) == 1

    assert not path.exists()
    assert "nothing saved" in _out(capsys)


def test_a_sigterm_during_hub_map_restores_the_power(
    hub_cli: FakeHub, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import signal

    calls = 0
    real = hub_cli.lister

    def terminate_while_channel_1_is_off() -> list[object]:
        nonlocal calls
        calls += 1
        if calls == 2:  # the listing taken while channel 1 is off
            signal.raise_signal(signal.SIGTERM)
        return list(real())

    monkeypatch.setattr("serial.tools.list_ports.comports", terminate_while_channel_1_is_off)
    # A harmless stand-in handler: if the command forgot to install its own, the test fails
    # on the assertions below instead of the signal killing the test run.
    stand_in = lambda *_: None  # noqa: E731
    before = signal.signal(signal.SIGTERM, stand_in)
    try:
        argv = [
            "hub",
            "map",
            "--map",
            str(tmp_path / "m.toml"),
            "--status-file",
            str(tmp_path / "n"),
        ]
        code = cli.main(argv)
        assert signal.getsignal(signal.SIGTERM) is stand_in  # the command put it back
    finally:
        signal.signal(signal.SIGTERM, before)

    assert code == 130
    assert hub_cli.power[1] is True
    assert hub_cli.requests[-1] == bytes.fromhex("555a01010103")  # the last frame is ON, CH1


def test_a_transport_error_mid_command_is_one_line_exit_1(
    hub_cli: FakeHub, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def unplugged(request: bytes) -> bytes:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(hub_cli, "react", unplugged)

    assert cli.main(["hub", "status"]) == 1

    out = _out(capsys).strip()
    assert len(out.splitlines()) == 1 and "Traceback" not in out


def test_port_and_serial_together_are_exit_2(hub_cli: FakeHub) -> None:
    assert cli.main(["hub", "status", "--port", HUB_DEVICE, "--serial", HUB_SERIAL]) == 2
    assert hub_cli.requests == []
