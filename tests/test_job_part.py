"""`POST /jobs` with `part`: the host resolves the name and pins the board's MAC in the job.

The registry is the real one with a fake port lister and a real parts file; `resolve_target` is
never patched. The pin is judged where the run child reads it, `config.load(job_dir)`, not only in
the TOML text.
"""

from __future__ import annotations

import json
import sys
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from rustyfarian_bench import config, remote, server
from rustyfarian_bench.boards import PortInfo

from .fakes import wait_until
from .test_boards import native, port_info
from .test_flash_job import LISTING, MAC, PORT, idle, nothing_queued, parts_file
from .test_server import body

OTHER_MAC = "11:22:33:44:55:66"


@pytest.fixture
def outbox(tmp_path: Path) -> Path:
    return tmp_path / "outbox"


@pytest.fixture
def parts(tmp_path: Path) -> Path:
    return parts_file(tmp_path, ("bench-one", MAC))


@contextmanager
def serving(
    outbox: Path,
    *,
    parts: Path | None = None,
    listing: list[PortInfo] | None = None,
    probe_argv: list[str] | None = None,
) -> Iterator[TestClient]:
    shown = LISTING if listing is None else listing
    app = server.create_app(
        outbox, runner=idle, parts_file=parts, lister=lambda: shown, probe_argv=probe_argv
    )
    with TestClient(app) as c:
        yield c


def pinned(outbox: Path, job_id: str) -> str | None:
    """The MAC the run child would read for the job's one board."""
    cfg = config.load(remote.job_path(outbox, job_id))
    (found,) = cfg.scenarios
    return found.board.committed_mac


def detail(reply: Any) -> str:
    return str(reply.json()["detail"])


# -- the pin ------------------------------------------------------------------------------------


def test_a_part_pins_the_hosts_mac_in_the_job(outbox: Path, parts: Path) -> None:
    with serving(outbox, parts=parts) as c:
        posted = c.post("/jobs", json=body(part="bench-one"))

    assert posted.status_code == 201, posted.text
    got = posted.json()
    assert got["part"] == "bench-one"
    assert pinned(outbox, got["id"]) == MAC
    toml = (outbox / got["id"] / "bench" / "bench.toml").read_text(encoding="utf-8")
    assert tomllib.loads(toml)["boards"]["c6"]["mac"] == MAC


def test_the_host_mac_replaces_a_committed_one(outbox: Path, parts: Path) -> None:
    meta = body()["board"] | {"mac": OTHER_MAC}

    with serving(outbox, parts=parts) as c:
        posted = c.post("/jobs", json=body(part="bench-one", board=meta))

    assert posted.status_code == 201, posted.text
    job_id = posted.json()["id"]
    assert pinned(outbox, job_id) == MAC
    toml = (outbox / job_id / "bench" / "bench.toml").read_text(encoding="utf-8")
    assert toml.count("mac =") == 1
    assert OTHER_MAC not in toml


def test_the_part_is_on_the_job_record(outbox: Path, parts: Path) -> None:
    with serving(outbox, parts=parts) as c:
        job_id = c.post("/jobs", json=body(part="bench-one")).json()["id"]

        listed = c.get(f"/jobs/{job_id}").json()["job"]

    assert listed["part"] == "bench-one"
    job = remote.read_job(outbox, job_id)
    assert job is not None
    assert job.part == "bench-one"


def test_a_job_without_a_part_is_unchanged(outbox: Path, parts: Path) -> None:
    with serving(outbox, parts=parts) as c:
        posted = c.post("/jobs", json=body())

    assert posted.status_code == 201
    assert posted.json()["part"] == ""
    assert pinned(outbox, posted.json()["id"]) is None


def test_a_job_without_a_part_keeps_its_committed_mac(outbox: Path, parts: Path) -> None:
    meta = body()["board"] | {"mac": OTHER_MAC}

    with serving(outbox, parts=parts) as c:
        posted = c.post("/jobs", json=body(board=meta))

    assert pinned(outbox, posted.json()["id"]) == OTHER_MAC


def test_a_broken_parts_file_does_not_stop_a_job_without_a_part(outbox: Path, parts: Path) -> None:
    with serving(outbox, parts=parts) as c:
        parts.write_text("[[parts")

        posted = c.post("/jobs", json=body())

    assert posted.status_code == 201
    assert posted.json()["part"] == ""


def test_a_job_json_from_before_parts_loads_with_an_empty_part(tmp_path: Path) -> None:
    job_dir = tmp_path / "20260101-000000-abcdef"
    job_dir.mkdir()
    old = {
        "id": job_dir.name,
        "board": "c6",
        "chip": "esp32c6",
        "check": "connect",
        "example": "ex1",
        "created": "2026-01-01T00:00:00Z",
        "kind": "check",
        "port": "",
    }
    (job_dir / "job.json").write_text(json.dumps(old))

    job = remote.read_job(tmp_path, job_dir.name)

    assert job is not None
    assert job.part == ""


# -- refusals -----------------------------------------------------------------------------------

TWO_NATIVES = [native(MAC.upper(), "/dev/ttyACM0"), native(MAC.upper(), "/dev/ttyACM1")]
BRIDGE_ONLY = [port_info(PORT)]


@pytest.mark.parametrize(
    ("part", "listing", "has_parts", "text"),
    [
        ("nobody", None, True, "not attached or not verified"),
        ("bench-one", BRIDGE_ONLY, True, "not attached or not verified"),
        ("bench-one", TWO_NATIVES, True, "ambiguous"),
        ("bench-one", None, False, "no parts file"),
    ],
    ids=["unknown", "unverified", "ambiguous", "no-parts-file"],
)
def test_a_part_the_host_cannot_resolve_is_422_and_leaves_nothing(
    outbox: Path,
    parts: Path,
    part: str,
    listing: list[PortInfo] | None,
    has_parts: bool,
    text: str,
) -> None:
    with serving(outbox, parts=parts if has_parts else None, listing=listing) as c:
        reply = c.post("/jobs", json=body(part=part))

        assert reply.status_code == 422
        assert text in detail(reply)
    assert nothing_queued(outbox)


def test_a_broken_parts_file_is_503_and_leaks_no_path(outbox: Path, parts: Path) -> None:
    with serving(outbox, parts=parts) as c:
        parts.write_text("[[parts")

        reply = c.post("/jobs", json=body(part="bench-one"))

        assert reply.status_code == 503
        assert "the parts file cannot be read" in detail(reply)
        assert str(parts) not in reply.text
    assert nothing_queued(outbox)


@pytest.mark.parametrize("image", ["not base64 !!", ""], ids=["not-base64", "empty"])
def test_a_part_with_a_bad_image_leaves_nothing(outbox: Path, parts: Path, image: str) -> None:
    with serving(outbox, parts=parts) as c:
        reply = c.post("/jobs", json=body(part="bench-one", image=image))

        assert reply.status_code == 422
    assert nothing_queued(outbox)


# -- the chip -----------------------------------------------------------------------------------

PROBED_MAC = "02:00:00:12:00:b8"


def probe_child(chip: str) -> list[str]:
    code = (
        "import json; "
        f"print(json.dumps({{'chip': {chip!r}, 'mac': {PROBED_MAC!r}, 'error': None}}))"
    )
    return [sys.executable, "-c", code]


@contextmanager
def probed(outbox: Path, tmp_path: Path, chip: str) -> Iterator[TestClient]:
    """A host whose bridge board answered a probe: verified by MAC, with a known chip."""
    node = tmp_path / "ttyUSB0"
    node.write_text("")
    listing = [PortInfo(str(node), None, 0x10C4, 0xEA60, "0001", "1-1")]
    named = parts_file(tmp_path, ("bridged", PROBED_MAC))
    with serving(outbox, parts=named, listing=listing, probe_argv=probe_child(chip)) as c:
        probe_id = c.post("/boards/probe").json()["id"]
        assert wait_until(
            lambda: c.get(f"/boards/probe/{probe_id}").json()["state"] == "done", 10.0
        )
        yield c


def test_a_probed_chip_that_differs_from_the_boards_is_422(outbox: Path, tmp_path: Path) -> None:
    with probed(outbox, tmp_path, "esp32") as c:
        reply = c.post("/jobs", json=body(part="bridged"))  # the board is an esp32c6

        assert reply.status_code == 422
        assert "esp32c6" in detail(reply)  # names what the board asks for
        assert "esp32 " in detail(reply)  # and what the probe found
    assert nothing_queued(outbox)


def test_a_probed_chip_that_matches_is_accepted_and_pinned(outbox: Path, tmp_path: Path) -> None:
    with probed(outbox, tmp_path, "esp32c6") as c:
        posted = c.post("/jobs", json=body(part="bridged"))

    assert posted.status_code == 201, posted.text
    assert pinned(outbox, posted.json()["id"]) == PROBED_MAC


def test_a_native_board_that_was_never_probed_is_not_chip_checked(
    outbox: Path, parts: Path
) -> None:
    with serving(outbox, parts=parts) as c:  # the native port has a MAC but no known chip
        listed = c.get("/boards").json()["boards"]
        assert [b["chip"] for b in listed if b["verified"]] == [None]

        assert c.post("/jobs", json=body(part="bench-one")).status_code == 201


# -- GET /boards --------------------------------------------------------------------------------


def test_get_boards_announces_the_submit_part_feature(outbox: Path, parts: Path) -> None:
    with serving(outbox, parts=parts) as c:
        reply = c.get("/boards").json()

    assert reply["features"] == ["submit-part"]


def test_the_feature_is_announced_without_a_parts_file_too(outbox: Path) -> None:
    with serving(outbox) as c:
        assert c.get("/boards").json()["features"] == ["submit-part"]
