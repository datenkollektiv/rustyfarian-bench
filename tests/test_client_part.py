"""`submit --part NAME`: the pre-check against `GET /boards`, the request body and the echo.

`Wire` stands in for `client._request` with a `/boards` branch, so the pre-check never consumes a
poll script; `Bridge` carries the end-to-end tests through the real app.
"""

from __future__ import annotations

from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from rustyfarian_bench import cli, client, config, remote, runner, server, ui

from .test_client import (
    BENCH,
    JOB,
    URL,
    Bridge,
    Commands,
    Wire,
    fake_urlopen,
    image_file,
    poll,
    repo,
    submit,
)
from .test_flash_job import LISTING, MAC, parts_file
from .test_remote import IMAGE, TOKEN, child

OTHER_MAC = "11:22:33:44:55:66"
KEEP = object()


@pytest.fixture(autouse=True)
def no_bench_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (client.URL_ENV, client.TOKEN_ENV, client.CA_ENV):
        monkeypatch.delenv(name, raising=False)


def row(
    name: str | None = "bench-one",
    mac: str | None = MAC,
    *,
    port: str = "/dev/ttyACM0",
    chip: str | None = None,
) -> dict[str, Any]:
    verified = mac is not None
    return {
        "port": port,
        "verified": verified,
        "mac": mac,
        "chip": chip,
        "name": name if verified else None,
    }


def host(
    *rows: dict[str, Any], features: list[str] | None = None, loaded: bool = True
) -> dict[str, Any]:
    return {
        "schema": 1,
        "parts": {"loaded": loaded},
        "boards": list(rows),
        "features": ["submit-part"] if features is None else features,
    }


class PartWire(Wire):
    """`Wire` plus `GET /boards` (a reply or a raised error) and a scripted `POST /jobs` reply."""

    def __init__(
        self, boards: dict[str, Any] | BaseException, *polls: dict[str, Any], echo: object = KEEP
    ) -> None:
        super().__init__(*polls)
        self.boards = boards
        self.echo = echo
        self.post_error: BaseException | None = None

    def __call__(self, url: str, body: dict[str, Any] | None, timeout: float) -> dict[str, Any]:
        if body is None and url == f"{URL}/boards":
            self.calls.append((url, body))
            if isinstance(self.boards, BaseException):
                raise self.boards
            return self.boards
        if body is not None:
            self.calls.append((url, body))
            if self.post_error is not None:
                raise self.post_error
            reply: dict[str, Any] = {"id": JOB, "status": "queued"}
            if self.echo is KEEP:
                reply["part"] = body.get("part", "")
            elif isinstance(self.echo, str):
                reply["part"] = self.echo
            return reply
        return super().__call__(url, body, timeout)

    @property
    def posts(self) -> list[dict[str, Any]]:
        return [b for _, b in self.calls if b is not None]


def wired(
    monkeypatch: pytest.MonkeyPatch, boards: dict[str, Any] | BaseException, **kw: Any
) -> PartWire:
    w = PartWire(boards, **kw)
    monkeypatch.setattr(client, "_request", w)
    monkeypatch.setattr(client, "POLL_INTERVAL", 0.001)
    return w


@pytest.fixture
def commands(monkeypatch: pytest.MonkeyPatch) -> Commands:
    c = Commands()
    monkeypatch.setattr(runner, "_run", c)
    return c


@pytest.fixture
def warnings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every `ui.warn` message, in order."""
    seen: list[str] = []
    monkeypatch.setattr(ui, "warn", seen.append)
    return seen


def with_mac(mac: str) -> str:
    return BENCH.replace('name = "C6 bench"', f'name = "C6 bench"\nmac = "{mac}"')


# -- what is sent -------------------------------------------------------------------------------


def test_the_part_is_sent_and_no_board_mac(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commands: Commands
) -> None:
    w = wired(monkeypatch, host(row()))

    assert submit(repo(tmp_path), "--part", "bench-one") == 0

    (body,) = w.posts
    assert body["part"] == "bench-one"
    assert "mac" not in body["board"]
    assert w.calls[0] == (f"{URL}/boards", None)
    assert [u for u, _ in w.calls] == [f"{URL}/boards", f"{URL}/jobs"]
    assert commands.names == ["build-cmd", "image-cmd"]


def test_a_committed_mac_is_not_sent_with_a_part(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commands: Commands
) -> None:
    w = wired(monkeypatch, host(row()))

    assert submit(repo(tmp_path, with_mac(MAC)), "--part", "bench-one") == 0

    assert "mac" not in w.posted["board"]


def test_without_part_there_is_no_boards_request_and_no_part(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commands: Commands
) -> None:
    w = wired(monkeypatch, RuntimeError("must not be asked"))

    assert submit(repo(tmp_path)) == 0

    assert [u for u, _ in w.calls] == [f"{URL}/jobs"]
    assert "part" not in w.posted


def test_part_with_wait_checks_the_boards_first_then_polls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commands: Commands
) -> None:
    w = wired(monkeypatch, host(row()))
    w.polls.append(poll("done", "pass"))

    assert submit(repo(tmp_path), "--part", "bench-one", "--wait") == 0

    assert [u for u, _ in w.calls][:2] == [f"{URL}/boards", f"{URL}/jobs"]


# -- the pre-check ------------------------------------------------------------------------------


def refused(
    tmp_path: Path,
    w: PartWire,
    commands: Commands,
    capsys: pytest.CaptureFixture[str],
    part: str = "bench-one",
) -> str:
    """Run a submit that must be refused before any build or upload; returns its output."""
    assert submit(repo(tmp_path), "--part", part) == 2
    assert commands.calls == []
    assert w.posts == []
    return capsys.readouterr().out


def test_an_unknown_name_lists_the_verified_names_and_the_probe_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commands: Commands,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rows = (row("kiteduino-1", MAC), row("watchtower-1", OTHER_MAC, port="/dev/ttyUSB0"))
    w = wired(monkeypatch, host(*rows))

    out = refused(tmp_path, w, commands, capsys, part="watchtower-2")

    assert "watchtower-2" in out
    assert "kiteduino-1" in out
    assert "watchtower-1" in out
    assert "boards --probe" in out


def test_an_unverified_board_is_not_the_part(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commands: Commands,
    capsys: pytest.CaptureFixture[str],
) -> None:
    w = wired(monkeypatch, host(row(None, None, port="/dev/ttyUSB0")))

    out = refused(tmp_path, w, commands, capsys)

    assert "boards --probe" in out


def test_a_name_on_two_verified_boards_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commands: Commands,
    capsys: pytest.CaptureFixture[str],
) -> None:
    w = wired(monkeypatch, host(row(), row(port="/dev/ttyACM1")))

    out = refused(tmp_path, w, commands, capsys)

    assert "bench-one" in out


def test_a_bench_without_a_parts_file_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commands: Commands,
    capsys: pytest.CaptureFixture[str],
) -> None:
    w = wired(monkeypatch, host(row("bench-one", MAC), loaded=False))

    out = refused(tmp_path, w, commands, capsys)

    assert "no parts file" in out


def test_a_bench_that_ignores_part_is_refused_before_the_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commands: Commands,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reply = host(row())
    del reply["features"]  # an older `serve` has no such key
    w = wired(monkeypatch, reply)

    out = refused(tmp_path, w, commands, capsys)

    assert "ignores --part" in out


def test_a_bench_with_other_features_only_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commands: Commands,
    capsys: pytest.CaptureFixture[str],
) -> None:
    w = wired(monkeypatch, host(row(), features=["something-else"]))

    out = refused(tmp_path, w, commands, capsys)

    assert "ignores --part" in out


def test_an_unreadable_parts_file_on_the_host_is_exit_2_and_nothing_is_built(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commands: Commands,
    capsys: pytest.CaptureFixture[str],
) -> None:
    w = wired(monkeypatch, client.RemoteError(f"{URL}/boards: 503 the parts file cannot be read"))

    out = refused(tmp_path, w, commands, capsys)

    assert "the parts file cannot be read" in out


def test_a_probed_chip_that_differs_from_the_boards_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commands: Commands,
    capsys: pytest.CaptureFixture[str],
) -> None:
    w = wired(monkeypatch, host(row(chip="esp32s3")))  # the consumer's board is an esp32c6

    out = refused(tmp_path, w, commands, capsys)

    assert "esp32s3" in out  # what the host found
    assert "esp32c6" in out  # what the scenario wants


def test_a_probed_chip_that_matches_goes_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commands: Commands
) -> None:
    w = wired(monkeypatch, host(row(chip="esp32c6")))

    assert submit(repo(tmp_path), "--part", "bench-one") == 0
    assert len(w.posts) == 1


def test_host_text_in_a_refusal_has_no_control_characters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commands: Commands,
    capsys: pytest.CaptureFixture[str],
) -> None:
    w = wired(monkeypatch, host(row("evil\x1b[31mname", MAC)))

    out = refused(tmp_path, w, commands, capsys)

    assert "\x1b[31m" not in out


# -- the committed mac --------------------------------------------------------------------------


def test_a_committed_mac_that_differs_from_the_hosts_is_a_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commands: Commands,
    warnings: list[str],
) -> None:
    w = wired(monkeypatch, host(row()))

    assert submit(repo(tmp_path, with_mac(OTHER_MAC)), "--part", "bench-one") == 0

    assert len(warnings) == 1
    assert "mac" in warnings[0].lower()
    assert len(w.posts) == 1


def test_a_committed_mac_equal_to_the_hosts_is_silent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commands: Commands,
    warnings: list[str],
) -> None:
    wired(monkeypatch, host(row()))

    assert submit(repo(tmp_path, with_mac(MAC.upper())), "--part", "bench-one") == 0

    assert warnings == []


def test_no_committed_mac_is_silent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commands: Commands,
    warnings: list[str],
) -> None:
    wired(monkeypatch, host(row()))

    assert submit(repo(tmp_path), "--part", "bench-one") == 0

    assert warnings == []


# -- the server's answer ------------------------------------------------------------------------


def test_a_server_422_is_exit_2_with_its_detail_made_safe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commands: Commands,
    capsys: pytest.CaptureFixture[str],
) -> None:
    w = wired(monkeypatch, host(row()))
    w.post_error = client.RemoteError(f"{URL}/jobs: 422 part: not attached \x1b[31mor not verified")

    assert submit(repo(tmp_path), "--part", "bench-one") == 2

    out = capsys.readouterr().out
    assert "not attached" in out
    assert "\x1b[31m" not in out


@pytest.mark.parametrize("echo", [None, "other-part", ""], ids=["missing", "different", "empty"])
def test_a_reply_without_the_matching_part_warns_naming_the_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commands: Commands,
    warnings: list[str],
    echo: str | None,
) -> None:
    wired(monkeypatch, host(row()), echo=echo)

    assert submit(repo(tmp_path), "--part", "bench-one") == 0

    assert len(warnings) == 1
    assert JOB in warnings[0]


def test_a_reply_echoing_the_part_does_not_warn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    commands: Commands,
    warnings: list[str],
) -> None:
    wired(monkeypatch, host(row()), echo="bench-one")

    assert submit(repo(tmp_path), "--part", "bench-one") == 0

    assert warnings == []


# -- end to end through the real app ------------------------------------------------------------


@pytest.fixture
def part_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Bridge]:
    """The real app with a parts file and a fake lister: one verified native board, MAC `MAC`."""
    argv = child("pass", "all good")
    app = server.create_app(
        tmp_path / "outbox",
        runner=partial(remote.run_job, timeout=30, argv=argv),
        parts_file=parts_file(tmp_path, ("bench-one", MAC)),
        lister=lambda: LISTING,
    )
    with TestClient(app) as c:
        b = Bridge(c)
        fake_urlopen(monkeypatch, b)
        monkeypatch.setattr(client, "POLL_INTERVAL", 0.01)
        yield b


def test_submit_part_end_to_end_pins_the_hosts_mac(
    tmp_path: Path, part_bridge: Bridge, capsys: pytest.CaptureFixture[str]
) -> None:
    bench = with_mac(OTHER_MAC)  # a committed mac the host replaces

    code = submit(
        repo(tmp_path, bench), "--part", "bench-one", "--image", str(image_file(tmp_path))
    )

    out = capsys.readouterr().out
    assert code == 0, out
    assert part_bridge.requests[:2] == [("GET", "/boards"), ("POST", "/jobs")]
    (job_dir,) = (tmp_path / "outbox").iterdir()
    cfg = config.load(job_dir)
    (found,) = cfg.scenarios
    assert found.board.committed_mac == MAC
    assert (job_dir / "job.json").read_text(encoding="utf-8").count('"part": "bench-one"') == 1


def test_submit_part_end_to_end_runs_to_a_pass(
    tmp_path: Path, part_bridge: Bridge, capsys: pytest.CaptureFixture[str]
) -> None:
    code = submit(
        repo(tmp_path), "--part", "bench-one", "--image", str(image_file(tmp_path)), "--wait"
    )

    out = capsys.readouterr().out
    assert code == 0, out
    assert "pass: all good" in out


def test_submit_part_end_to_end_with_an_unknown_name_uploads_nothing(
    tmp_path: Path, part_bridge: Bridge, capsys: pytest.CaptureFixture[str]
) -> None:
    code = submit(repo(tmp_path), "--part", "nobody", "--image", str(image_file(tmp_path)))

    out = capsys.readouterr().out
    assert code == 2
    assert "bench-one" in out  # the verified names the host knows
    assert part_bridge.requests == [("GET", "/boards")]
    assert not (tmp_path / "outbox").exists() or list((tmp_path / "outbox").iterdir()) == []


def test_the_token_rides_on_the_boards_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    token_file = tmp_path / "tokens.toml"
    token_file.write_text(f'fluffi-mbp = "{TOKEN}"\n')
    token_file.chmod(0o600)
    app = server.create_app(
        tmp_path / "outbox",
        runner=partial(remote.run_job, timeout=30, argv=child("pass", "all good")),
        token_file=token_file,
        parts_file=parts_file(tmp_path, ("bench-one", MAC)),
        lister=lambda: LISTING,
    )
    monkeypatch.setenv(client.TOKEN_ENV, TOKEN)
    monkeypatch.setattr(client, "POLL_INTERVAL", 0.01)
    with TestClient(app) as c:
        bridge = Bridge(c)
        fake_urlopen(monkeypatch, bridge)
        argv = ["--repo", str(repo(tmp_path)), "submit", "c6", "ex1", "--part", "bench-one"]
        argv += ["--bench", "http://127.0.0.1:8000", "--image", str(image_file(tmp_path))]

        code = cli.main(argv)

    out = capsys.readouterr().out
    assert code == 0, out
    assert bridge.requests[0] == ("GET", "/boards")
    assert bridge.auth[0] == f"Bearer {TOKEN}"
    assert set(bridge.auth) == {f"Bearer {TOKEN}"}


def test_the_image_bytes_still_reach_the_job(
    tmp_path: Path, part_bridge: Bridge, capsys: pytest.CaptureFixture[str]
) -> None:
    code = submit(repo(tmp_path), "--part", "bench-one", "--image", str(image_file(tmp_path)))

    assert code == 0, capsys.readouterr().out
    (job_dir,) = (tmp_path / "outbox").iterdir()
    assert (job_dir / "image.bin").read_bytes() == IMAGE
