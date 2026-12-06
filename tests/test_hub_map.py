"""`hub_map`: learning which hub channel feeds which USB location, and the file that keeps it."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from rustyfarian_bench import hub_map, status
from rustyfarian_bench.config import ConfigError
from rustyfarian_bench.hub import HubError, SmartUSBHub
from rustyfarian_bench.hub_map import HubMap, HubMapError

from .fakes import FakeHub, forbid_real_serial

SERIAL = "2B98BDDFC1ECABCD"


@pytest.fixture(autouse=True)
def _no_real_serial(monkeypatch: pytest.MonkeyPatch) -> None:
    forbid_real_serial(monkeypatch)


@pytest.fixture
def fake() -> FakeHub:
    return FakeHub()


def learn(fake: FakeHub, **kw: Any) -> HubMap:
    with SmartUSBHub("/dev/cu.hub", opener=fake.opener) as h:
        return hub_map.learn(h, SERIAL, fake.lister, sleep=fake.sleep, **kw)


# -- learn --------------------------------------------------------------------------------------


def test_learn_maps_every_powered_channel_to_its_location(fake: FakeHub) -> None:
    learned = learn(fake)
    assert learned == HubMap(SERIAL, {1: "1-1.1", 2: "1-1.2", 3: "1-1.3", 4: "1-1.4"})
    assert all(fake.power.values())


def test_learn_switches_one_channel_off_at_a_time_and_waits_to_settle(fake: FakeHub) -> None:
    learn(fake, settle=1.5)
    assert fake.events[:5] == ["power 1 off", "sleep 1.5", "power 1 on", "sleep 1.5", "power 2 off"]
    assert fake.events.count("sleep 1.5") == 8


def test_an_empty_channel_is_unmapped(fake: FakeHub) -> None:
    fake.devices[3] = []
    assert learn(fake).channels == {1: "1-1.1", 2: "1-1.2", 3: None, 4: "1-1.4"}


def test_a_channel_that_is_already_off_stays_off_and_unmapped(fake: FakeHub) -> None:
    fake.power[2] = False
    learned = learn(fake)
    assert learned.channels[2] is None
    assert fake.power[2] is False
    assert "power 2 on" not in fake.events and "power 2 off" not in fake.events


def test_a_channel_that_ignores_power_is_unmapped_not_guessed(fake: FakeHub) -> None:
    fake.ignore_channels = {1}
    assert learn(fake).channels[1] is None


def test_two_locations_vanishing_together_is_an_error_and_power_comes_back(fake: FakeHub) -> None:
    fake.shared_location = True  # switching channel 1 off takes the devices of 1 and 2 away
    with pytest.raises(HubMapError, match="channel 1"):
        learn(fake)
    assert fake.power[1] is True


def test_a_device_flickering_in_another_channels_window_is_an_error_not_a_duplicate(
    fake: FakeHub,
) -> None:
    # Channel 1 is empty, but the board at 1-1.2 drops out during channel 1's off window; it
    # vanishes again with channel 2, so two channels would claim 1-1.2.
    fake.devices[1] = []
    calls = 0

    def flickering() -> list[Any]:
        nonlocal calls
        calls += 1
        ports = fake.lister()
        if calls == 2:  # the listing after channel 1 went off
            return [p for p in ports if hub_map.port_path(p.location or "") != "1-1.2"]
        return ports

    with (
        SmartUSBHub("/dev/cu.hub", opener=fake.opener) as h,
        pytest.raises(HubMapError, match=r"channels 1 and 2 both map to 1-1\.2"),
    ):
        hub_map.learn(h, SERIAL, flickering, sleep=fake.sleep)
    assert all(fake.power.values())


def test_power_is_restored_when_the_listing_fails(fake: FakeHub) -> None:
    calls = 0

    def broken() -> list[Any]:
        nonlocal calls
        calls += 1
        if calls == 2:  # the listing after channel 1 went off
            raise OSError("udev went away")
        return fake.lister()

    with SmartUSBHub("/dev/cu.hub", opener=fake.opener) as h, pytest.raises(HubError):
        hub_map.learn(h, SERIAL, broken, sleep=fake.sleep)
    assert fake.power[1] is True


def test_power_is_restored_when_the_settle_is_interrupted(fake: FakeHub) -> None:
    def interrupted(seconds: float) -> None:
        raise KeyboardInterrupt

    with SmartUSBHub("/dev/cu.hub", opener=fake.opener) as h, pytest.raises(KeyboardInterrupt):
        hub_map.learn(h, SERIAL, fake.lister, sleep=interrupted)
    assert fake.power[1] is True


def test_the_hub_itself_is_not_a_location(fake: FakeHub) -> None:
    # The hub's own control port reports location "1-1"; it must never be mapped to a channel.
    assert "1-1" not in learn(fake).channels.values()


def test_learn_error_is_a_hub_error() -> None:
    assert issubclass(HubMapError, HubError)


# -- lookup and serial --------------------------------------------------------------------------


def test_channel_for_finds_the_channel_of_a_location() -> None:
    m = HubMap(SERIAL, {1: "1-1.1", 2: None, 3: "1-1.3", 4: None})
    assert hub_map.channel_for(m, "1-1.3") == 3
    assert hub_map.channel_for(m, "1-1.9") is None
    assert hub_map.channel_for(m, None) is None


def test_channel_for_ignores_the_interface_suffix_on_either_side() -> None:
    # pyserial: a usb-serial bridge (ttyUSB) reports `1-1.3:1.0`, a CDC ACM board `1-1.3`
    m = HubMap(SERIAL, {1: "1-1.1", 3: "1-1.3:1.0"})
    assert hub_map.channel_for(m, "1-1.3") == 3
    assert hub_map.channel_for(m, "1-1.1:1.0") == 1
    assert hub_map.channel_for(m, "1-1.13") is None


def test_port_path_strips_the_configuration_and_interface() -> None:
    assert hub_map.port_path("1-1.4:1.0") == "1-1.4"
    assert hub_map.port_path("1-1.4") == "1-1.4"


def test_load_normalises_a_map_written_with_interface_suffixes(tmp_path: Path) -> None:
    path = tmp_path / "hub-map.toml"
    path.write_text('hub_serial = "X"\n\n[channels]\n3 = "1-1.3:1.0"\n', encoding="utf-8")
    loaded = hub_map.load(path)
    assert loaded is not None and loaded.channels[3] == "1-1.3"


def test_check_serial_accepts_its_own_hub_and_refuses_another() -> None:
    m = HubMap(SERIAL, {})
    hub_map.check_serial(m, SERIAL)
    with pytest.raises(HubMapError, match="hub map"):
        hub_map.check_serial(m, "OTHER")


# -- the file -----------------------------------------------------------------------------------


def test_a_missing_map_is_none(tmp_path: Path) -> None:
    assert hub_map.load(tmp_path / "nope.toml") is None


def test_save_then_load_round_trips_and_omits_unmapped_channels(tmp_path: Path) -> None:
    path = tmp_path / "deep" / "dir" / "hub-map.toml"
    m = HubMap(SERIAL, {1: "1-1.1", 2: None, 3: "1-1.3", 4: None})
    hub_map.save(path, m)
    text = path.read_text()
    assert text.startswith(f'hub_serial = "{SERIAL}"\n')
    assert '1 = "1-1.1"' in text and '3 = "1-1.3"' in text
    assert "2 =" not in text and "4 =" not in text
    assert hub_map.load(path) == m
    assert [p.name for p in path.parent.iterdir()] == ["hub-map.toml"]


def test_a_failed_replace_leaves_the_old_map_and_no_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "hub-map.toml"
    hub_map.save(path, HubMap(SERIAL, {1: "1-1.1"}))
    before = path.read_text()

    def boom(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(HubMapError, match="cannot write"):
        hub_map.save(path, HubMap(SERIAL, {1: "9-9.9"}))
    assert path.read_text() == before
    assert [p.name for p in tmp_path.iterdir()] == ["hub-map.toml"]


@pytest.mark.parametrize(
    "text",
    [
        "hub_serial = [",  # not TOML
        '[channels]\n1 = "1-1.1"\n',  # no hub_serial
        "hub_serial = 5\n[channels]\n",
        'hub_serial = "X"\nchannels = 3\n',
        'hub_serial = "X"\n[channels]\n5 = "1-1.5"\n',  # channel out of range
        'hub_serial = "X"\n[channels]\n1 = 7\n',  # location not a string
        'hub_serial = "X"\n[channels]\n1 = "1-1.2"\n2 = "1-1.2"\n',  # two channels, one port
        'hub_serial = "X"\n[channels]\n1 = "1-1.2"\n3 = "1-1.2:1.0"\n',  # same after the suffix
    ],
)
def test_a_corrupt_map_is_a_config_error(tmp_path: Path, text: str) -> None:
    path = tmp_path / "hub-map.toml"
    path.write_text(text)
    with pytest.raises(ConfigError):
        hub_map.load(path)


def test_a_duplicate_location_names_both_channels(tmp_path: Path) -> None:
    path = tmp_path / "hub-map.toml"
    path.write_text('hub_serial = "X"\n[channels]\n1 = "1-1.2"\n3 = "1-1.2:1.0"\n')
    with pytest.raises(ConfigError, match=r"channels 1 and 3 both map to 1-1\.2"):
        hub_map.load(path)


def test_a_stale_map_is_caught_by_the_serial_after_loading(tmp_path: Path) -> None:
    path = tmp_path / "hub-map.toml"
    hub_map.save(path, HubMap(SERIAL, {1: "1-1.1"}))
    loaded = hub_map.load(path)
    assert loaded is not None
    with pytest.raises(HubMapError):
        hub_map.check_serial(loaded, "ANOTHERHUB")


def test_default_path_is_a_toml_file_named_hub_map() -> None:
    assert hub_map.default_path().name == "hub-map.toml"


# -- job_running --------------------------------------------------------------------------------


def _status(state: str) -> str:
    now = datetime.now(UTC)
    run = status.Running("bench-c3", "connect", now) if state == "running" else None
    return status.Status(state, now, "v0.9.0", running=run).to_json()


def test_job_running_reads_the_status_file(tmp_path: Path) -> None:
    f = tmp_path / "status.json"
    f.write_text(_status("running"))
    assert hub_map.job_running(f) is True
    f.write_text(_status("idle"))
    assert hub_map.job_running(f) is False


@pytest.mark.parametrize("content", [None, "", "not json", '{"schema": 99}'])
def test_job_running_is_false_when_the_file_is_missing_or_unreadable(
    tmp_path: Path, content: str | None
) -> None:
    f = tmp_path / "status.json"
    if content is not None:
        f.write_text(content)
    assert hub_map.job_running(f) is False


# -- review fixes: previous map, writable target --------------------------------------------------


def test_a_channel_that_is_off_keeps_its_entry_from_the_previous_map_of_the_same_hub(
    fake: FakeHub,
) -> None:
    fake.power[2] = False
    previous = HubMap(SERIAL, {1: "9-9.9", 2: "1-1.2", 3: None, 4: None})

    learned = learn(fake, previous=previous)

    assert learned.channels[2] == "1-1.2"
    assert learned.channels[1] == "1-1.1"  # relearned, not kept
    assert fake.power[2] is False


def test_the_entry_of_another_hubs_map_is_not_kept(fake: FakeHub) -> None:
    fake.power[2] = False
    previous = HubMap("OTHERHUB", {2: "1-1.2"})

    assert learn(fake, previous=previous).channels[2] is None


def test_ensure_writable_accepts_a_writable_place_and_leaves_nothing_behind(
    tmp_path: Path,
) -> None:
    path = tmp_path / "new" / "hub-map.toml"

    hub_map.ensure_writable(path)

    assert path.parent.is_dir()
    assert list(path.parent.iterdir()) == []


def test_ensure_writable_refuses_a_place_that_cannot_hold_a_file(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")

    with pytest.raises(HubMapError, match="cannot write"):
        hub_map.ensure_writable(blocker / "hub-map.toml")


def test_ensure_writable_refuses_a_read_only_directory(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        if os.access(locked, os.W_OK):  # running as root: nothing is read-only
            pytest.skip("directory permissions do not bind this user")
        with pytest.raises(HubMapError):
            hub_map.ensure_writable(locked / "hub-map.toml")
    finally:
        locked.chmod(0o700)


@pytest.mark.parametrize(("off", "stale"), [(2, "1-1.1"), (1, "1-1.2")])
def test_a_kept_entry_is_dropped_when_another_channel_just_learned_that_location(
    fake: FakeHub, off: int, stale: str
) -> None:
    fake.power[off] = False
    previous = HubMap(SERIAL, {off: stale})

    learned = learn(fake, previous=previous)

    assert learned.channels[off] is None
    locations = [loc for loc in learned.channels.values() if loc is not None]
    assert len(locations) == len(set(locations))
