"""`hub`: the SmartUSBHub frames, port discovery and client. Vectors are bytes from the real hub."""

from __future__ import annotations

import contextlib
import errno
import threading
from pathlib import Path
from typing import Any, ClassVar

import pytest
import serial

from rustyfarian_bench import device, hub
from rustyfarian_bench.hub import SmartUSBHub

from .fakes import HUB_PORT, FakeHub, ListedPort, forbid_real_serial, hub_frame


@pytest.fixture(autouse=True)
def _no_real_serial(monkeypatch: pytest.MonkeyPatch) -> None:
    forbid_real_serial(monkeypatch)


def b(text: str) -> bytes:
    return bytes.fromhex(text)


@pytest.fixture
def fake() -> FakeHub:
    return FakeHub()


def client(fake: FakeHub, **kw: Any) -> SmartUSBHub:
    return SmartUSBHub("/dev/cu.usbmodem-hub", opener=fake.opener, **kw)


# -- frames -----------------------------------------------------------------------------------


@pytest.mark.parametrize(("ch", "mask"), [(1, 0x01), (2, 0x02), (3, 0x04), (4, 0x08)])
def test_channel_mask(ch: int, mask: int) -> None:
    assert hub.channel_mask(ch) == mask


@pytest.mark.parametrize("ch", [0, 5, -1, 8])
def test_a_channel_outside_1_to_4_is_rejected(ch: int) -> None:
    with pytest.raises(ValueError):
        hub.channel_mask(ch)


@pytest.mark.parametrize(
    ("cmd", "ch", "value", "wire"),
    [
        (hub.CMD_POWER_GET, 1, 0, "555a00010001"),
        (hub.CMD_POWER_SET, 1, 1, "555a01010103"),
        (hub.CMD_DATA_GET, 1, 0, "555a08010009"),
    ],
)
def test_encode_builds_a_v1_frame(cmd: int, ch: int, value: int, wire: str) -> None:
    assert hub.encode(cmd, hub.channel_mask(ch), value) == b(wire)


def test_encode_sum_wraps_at_8_bits() -> None:
    assert hub.encode(0xFD, 0xFF, 0xFF) == b("555afdfffffb")


@pytest.mark.parametrize(
    ("wire", "expect"),
    [
        ("555a00010102", hub.Frame(0x00, 0x01, 1)),  # CH1 power on
        ("555a00010001", hub.Frame(0x00, 0x01, 0)),  # CH1 power off
        ("555a00080008", hub.Frame(0x00, 0x08, 0)),  # CH4 power off
        ("555a0801010a", hub.Frame(0x08, 0x01, 1)),  # CH1 data on
        ("555afd0200ff", hub.Frame(0xFD, 0x02, 0)),  # firmware V2.0
        ("555afe000301", hub.Frame(0xFE, 0x00, 3)),  # hardware
        ("555a01010103", hub.Frame(0x01, 0x01, 1)),  # set power CH1 on, echoed
    ],
)
def test_decode_real_replies(wire: str, expect: hub.Frame) -> None:
    assert hub.decode(b(wire), wide=False) == expect


@pytest.mark.parametrize(
    ("wire", "cmd", "value"),
    [
        ("555a030112d2e8", 0x03, 4818),
        ("555a030112ddf3", 0x03, 4829),
        ("555a0401000005", 0x04, 0),
    ],
)
def test_decode_wide_replies(wire: str, cmd: int, value: int) -> None:
    frame = hub.decode(b(wire), wide=True)
    assert (frame.cmd, frame.channel, frame.value) == (cmd, 0x01, value)


@pytest.mark.parametrize(
    "wire",
    [
        "00 5a 00 01 01 02",  # bad header
        "55 00 00 01 01 02",  # bad header
        "55 5a 00 01 01 03",  # bad checksum
        "55 5a 00 01 01",  # short
        "55 5a 00 01 01 02 00",  # long
        "",
    ],
)
def test_decode_rejects_a_damaged_frame(wire: str) -> None:
    with pytest.raises(hub.HubProtocolError):
        hub.decode(b(wire.replace(" ", "")), wide=False)


def test_decode_wide_rejects_a_narrow_frame_and_a_bad_sum() -> None:
    with pytest.raises(hub.HubProtocolError):
        hub.decode(b("555a00010102"), wide=True)
    with pytest.raises(hub.HubProtocolError):
        hub.decode(b("555a030112d2e9"), wide=True)


def test_the_unknown_command_echo_is_unsupported() -> None:
    with pytest.raises(hub.HubUnsupported):
        hub.decode(b("555af2fffff0"), wide=False)


def test_the_interlock_refusal_is_unsupported_and_a_protocol_error() -> None:
    with pytest.raises(hub.HubProtocolError) as caught:
        hub.decode(b("555a01ffffff"), wide=False)
    assert isinstance(caught.value, hub.HubUnsupported)
    assert isinstance(caught.value, hub.HubError)


def test_every_hub_error_is_a_runtime_error() -> None:
    for cls in (hub.HubNotFound, hub.HubBusy, hub.HubTimeout, hub.HubProtocolError):
        assert issubclass(cls, hub.HubError)
    assert issubclass(hub.HubError, RuntimeError)


# -- port discovery ---------------------------------------------------------------------------


def lister_of(*ports: ListedPort) -> Any:
    return lambda: list(ports)


def test_find_port_picks_the_hub_and_prefers_cu_over_tty() -> None:
    ports = [
        ListedPort("/dev/tty.usbmodem-hub", 0x1A86, 0xFE0C, "S1"),
        ListedPort("/dev/cu.usbmodem-hub", 0x1A86, 0xFE0C, "S1"),
        ListedPort("/dev/cu.usbserial-1", 0x10C4, 0xEA60, "0001"),
    ]
    assert hub.find_port(lister=lister_of(*ports)) == "/dev/cu.usbmodem-hub"


def test_find_port_without_a_hub_is_not_found() -> None:
    other = ListedPort("/dev/cu.usbserial-1", 0x1A86, 0x7523, "x")
    with pytest.raises(hub.HubNotFound):
        hub.find_port(lister=lister_of(other))


def test_find_port_with_two_hubs_names_the_serial_flag() -> None:
    ports = [
        ListedPort("/dev/cu.a", 0x1A86, 0xFE0C, "AAAA"),
        ListedPort("/dev/cu.b", 0x1A86, 0xFE0C, "BBBB"),
    ]
    with pytest.raises(hub.HubError, match="--serial"):
        hub.find_port(lister=lister_of(*ports))
    assert hub.find_port("BBBB", lister=lister_of(*ports)) == "/dev/cu.b"


def test_find_port_with_an_unknown_serial_is_not_found() -> None:
    with pytest.raises(hub.HubNotFound):
        hub.find_port("ZZZZ", lister=lister_of(HUB_PORT))


# -- the client -------------------------------------------------------------------------------


def test_power_query_vectors(fake: FakeHub) -> None:
    fake.power[4] = False
    with client(fake) as h:
        assert h.power(1) is True
        assert h.power(4) is False
    assert fake.requests == [hub_frame(0x00, 0x01), hub_frame(0x00, 0x08)]
    assert fake.requests[0] == b("555a00010001")
    assert fake.requests[1] == b("555a00080008")


def test_set_power_sends_the_vector_and_checks_the_echo(fake: FakeHub) -> None:
    fake.power[1] = False
    with client(fake) as h:
        h.set_power(1, True)
    assert fake.requests == [b("555a01010103")]
    assert fake.power[1] is True


def test_set_data_and_data_query(fake: FakeHub) -> None:
    with client(fake) as h:
        assert h.data(1) is True
        h.set_data(1, False)
        assert h.data(1) is False
    assert fake.requests[0] == b("555a08010009")


def test_voltage_and_current(fake: FakeHub) -> None:
    with client(fake) as h:
        assert h.voltage_mv(1) == 4818
        assert h.voltage_mv(2) == 4829
        assert h.current_ma(1) == 0
    assert fake.requests == [b("555a03010004"), b("555a03020005"), b("555a04010005")]


def test_firmware_and_hardware(fake: FakeHub) -> None:
    with client(fake) as h:
        assert h.firmware() == (2, 0)
        assert h.hardware() == (0, 3)
    assert fake.requests == [b("555afd0000fd"), b("555afe0000fe")]


def test_a_channel_outside_1_to_4_sends_nothing(fake: FakeHub) -> None:
    with client(fake) as h:
        for ch in (0, 5):
            with pytest.raises(ValueError):
                h.power(ch)
            with pytest.raises(ValueError):
                h.set_power(ch, True)
    assert fake.requests == []


def test_a_mismatching_set_echo_is_a_protocol_error(fake: FakeHub) -> None:
    class Liar(FakeHub):
        def _answer(self, request: bytes) -> bytes:
            return hub_frame(0x01, request[3], 1 - request[4])

    liar = Liar()
    with client(liar) as h, pytest.raises(hub.HubProtocolError):
        h.set_power(1, True)


def test_the_interlock_refusal_surfaces_as_unsupported(fake: FakeHub) -> None:
    fake.interlock = True
    with client(fake) as h, pytest.raises(hub.HubUnsupported):
        h.set_power(1, True)


def test_an_unknown_command_echo_surfaces_as_unsupported(fake: FakeHub) -> None:
    class Old(FakeHub):
        def _answer(self, request: bytes) -> bytes:
            return b("555af2fffff0")

    old = Old()
    with client(old) as h, pytest.raises(hub.HubUnsupported):
        h.firmware()


def test_an_unsolicited_status_frame_is_skipped(fake: FakeHub) -> None:
    fake.unsolicited = hub_frame(0x00, 0x02, 1)  # a button press on channel 2
    with client(fake) as h:
        assert h.power(1) is True


def test_an_unsolicited_frame_for_the_same_command_but_another_channel_is_skipped(
    fake: FakeHub,
) -> None:
    fake.power[1] = False
    fake.unsolicited = hub_frame(0x00, 0x02, 1)
    with client(fake) as h:
        assert h.power(1) is False


def test_silence_is_retried_once_then_a_timeout(fake: FakeHub) -> None:
    fake.silent = True
    with client(fake) as h, pytest.raises(hub.HubTimeout):
        h.power(1)
    assert len(fake.requests) == 2


def test_one_lost_reply_is_recovered_by_the_retry(fake: FakeHub) -> None:
    fake.silent_requests = 1
    with client(fake) as h:
        assert h.power(1) is True
    assert len(fake.requests) == 2


def test_a_short_read_is_not_a_valid_reply(fake: FakeHub) -> None:
    class Short(FakeHub):
        def _answer(self, request: bytes) -> bytes:
            return hub_frame(0x00, request[3], 1)[:4]

    short = Short()
    with client(short) as h, pytest.raises(hub.HubError):
        h.power(1)


def test_a_corrupt_reply_is_never_accepted_and_ends_in_a_timeout(fake: FakeHub) -> None:
    class Bad(FakeHub):
        def _answer(self, request: bytes) -> bytes:
            return hub_frame(0x00, request[3], 1)[:-1] + b"\x99"

    bad = Bad()
    with client(bad) as h, pytest.raises(hub.HubTimeout):
        h.power(1)


def test_each_request_clears_the_input_buffer_first(fake: FakeHub) -> None:
    with client(fake) as h:
        h.power(1)
        h.power(2)
    assert fake.sessions[0].resets >= 2


def test_a_busy_port_is_hub_busy() -> None:
    busy = FakeHub(busy=True)
    with pytest.raises(hub.HubBusy, match="another process"), client(busy):
        pass
    assert busy.closed == 0


def test_the_port_is_closed_on_a_normal_exit(fake: FakeHub) -> None:
    with client(fake) as h:
        h.power(1)
    assert fake.closed == 1


def test_the_port_is_closed_when_the_body_raises(fake: FakeHub) -> None:
    with pytest.raises(KeyError), client(fake):
        raise KeyError("x")
    assert fake.closed == 1


def test_the_port_is_closed_after_a_timeout(fake: FakeHub) -> None:
    fake.silent = True
    with pytest.raises(hub.HubTimeout), client(fake) as h:
        h.power(1)
    assert fake.closed == 1


# -- the real opener, with serial.Serial replaced -----------------------------------------------


class RecordingSerial:
    opened: ClassVar[list[RecordingSerial]] = []
    fail: ClassVar[Exception | None] = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.attrs: dict[str, Any] = dict(kwargs)
        if args:
            self.attrs["port"] = args[0]
        self.is_open = False

    def __setattr__(self, name: str, value: Any) -> None:
        if name in ("port", "baudrate", "timeout", "exclusive"):
            self.__dict__.setdefault("attrs", {})[name] = value
        else:
            object.__setattr__(self, name, value)

    def open(self) -> None:
        if RecordingSerial.fail is not None:
            raise RecordingSerial.fail
        self.is_open = True
        RecordingSerial.opened.append(self)

    def close(self) -> None:
        self.is_open = False

    def write(self, data: bytes) -> int:
        return len(data)

    def read(self, size: int) -> bytes:
        return b""

    def reset_input_buffer(self) -> None:
        pass


@pytest.fixture
def recording(monkeypatch: pytest.MonkeyPatch) -> type[RecordingSerial]:
    RecordingSerial.opened = []
    RecordingSerial.fail = None
    monkeypatch.setattr(serial, "Serial", RecordingSerial)
    return RecordingSerial


def test_the_default_opener_takes_the_port_exclusively_at_115200(
    recording: type[RecordingSerial],
) -> None:
    with SmartUSBHub("/dev/cu.hub", timeout=0.3):
        pass
    [port] = recording.opened
    assert port.attrs["port"] == "/dev/cu.hub"
    assert port.attrs["baudrate"] == hub.BAUD == 115200
    assert port.attrs["timeout"] == 0.3
    assert port.attrs["exclusive"] is True


@pytest.mark.parametrize(
    "error",
    [
        OSError(errno.EBUSY, "Resource busy"),
        serial.SerialException("Could not exclusively lock port /dev/cu.hub"),
        serial.SerialException("[Errno 16] could not open port: Resource busy"),
    ],
)
def test_the_default_opener_maps_a_locked_port_to_hub_busy(
    recording: type[RecordingSerial], error: Exception
) -> None:
    recording.fail = error
    with pytest.raises(hub.HubBusy, match="another process"), SmartUSBHub("/dev/cu.hub"):
        pass


def test_any_other_open_failure_is_a_hub_error(recording: type[RecordingSerial]) -> None:
    recording.fail = serial.SerialException("could not open port: No such file or directory")
    with pytest.raises(hub.HubError) as caught, SmartUSBHub("/dev/cu.hub"):
        pass
    assert not isinstance(caught.value, hub.HubBusy)


# -- cycle, measure, summarize ----------------------------------------------------------------


def test_cycle_is_off_sleep_on(fake: FakeHub) -> None:
    with client(fake) as h:
        h.cycle(2, off_s=1.5, sleep=fake.sleep)
    assert fake.events == ["power 2 off", "sleep 1.5", "power 2 on"]
    assert fake.power[2] is True


def test_cycle_powers_on_even_when_the_sleep_is_interrupted(fake: FakeHub) -> None:
    def interrupted(seconds: float) -> None:
        raise KeyboardInterrupt

    with client(fake) as h, pytest.raises(KeyboardInterrupt):
        h.cycle(3, sleep=interrupted)
    assert fake.power[3] is True
    assert fake.events == ["power 3 off", "power 3 on"]


def test_measure_polls_current_and_reads_voltage_every_10th_sample(fake: FakeHub) -> None:
    fake.ma[1] = 87
    with client(fake) as h:
        samples = h.measure(1, 1.0, clock=fake.clock)
    assert len(samples) >= 10
    assert all(s.current_ma == 87 for s in samples)
    with_voltage = [s for s in samples if s.voltage_mv is not None]
    assert 1 <= len(with_voltage) <= len(samples) // 10 + 1
    assert all(s.voltage_mv == 4818 for s in with_voltage)
    times = [s.t for s in samples]
    assert times == sorted(times)


def test_summarize() -> None:
    samples = [
        hub.Sample(0.0, 10, 4800),
        hub.Sample(0.5, 30, None),
        hub.Sample(1.0, 20, None),
        hub.Sample(1.5, 40, 4790),
    ]
    s = hub.summarize(samples, 2.0)
    assert (s.n, s.min_ma, s.max_ma) == (4, 10, 40)
    assert s.mean_ma == pytest.approx(25.0)
    assert s.rate_hz == pytest.approx(2.0)


def test_summarize_of_nothing_is_a_hub_error() -> None:
    with pytest.raises(hub.HubError):
        hub.summarize([], 1.0)


# -- detection: the hub is not a board ----------------------------------------------------------


def test_is_hub_port() -> None:
    assert device.HUB_USB_ID == (0x1A86, 0xFE0C)
    assert device.is_hub_port(0x1A86, 0xFE0C) is True
    assert device.is_hub_port(0x1A86, 0x7523) is False  # a CH340 board bridge
    assert device.is_hub_port(0x303A, 0x1001) is False  # a native-USB board
    assert device.is_hub_port(None, None) is False


def test_the_hub_frames_in_this_module_agree_with_hub_encode() -> None:
    # The vectors above are the independent truth; this only ties the helper to them.
    assert hub_frame(0x01, 0x01, 0x01) == b("555a01010103") == hub.encode(0x01, 0x01, 1)


# -- review fixes: transport errors, noise on the line, cycle ----------------------------------


class BrokenSerial:
    """A port that opened fine and then fails, as an unplugged hub does."""

    def __init__(self, *, on_write: Exception | None = None, on_read: Exception | None = None):
        self.on_write, self.on_read = on_write, on_read
        self.closed = False

    def write(self, data: bytes) -> int:
        if self.on_write:
            raise self.on_write
        return len(data)

    def read(self, size: int) -> bytes:
        if self.on_read:
            raise self.on_read
        return b""

    def reset_input_buffer(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    "error",
    [
        serial.SerialException("device reports readiness to read but returned no data"),
        OSError(errno.EIO, "Input/output error"),
    ],
)
@pytest.mark.parametrize("where", ["write", "read"])
def test_a_transport_failure_after_open_is_a_hub_error(error: Exception, where: str) -> None:
    port = BrokenSerial(
        on_write=error if where == "write" else None, on_read=error if where == "read" else None
    )
    with (
        pytest.raises(hub.HubError) as caught,
        SmartUSBHub("/dev/cu.hub", opener=lambda p, t: port) as h,
    ):
        h.power(1)
    assert "\n" not in str(caught.value)
    assert port.closed


def test_stray_bytes_and_a_corrupt_frame_before_the_reply_are_skipped(fake: FakeHub) -> None:
    fake.unsolicited = b"\x00\x13" + b("555a000101ff")
    with client(fake) as h:
        assert h.power(1) is True


def test_only_corrupt_frames_time_out_after_the_retry(fake: FakeHub) -> None:
    class Corrupt(FakeHub):
        def _answer(self, request: bytes) -> bytes:
            return b("555a000101ff")

    corrupt = Corrupt()
    with client(corrupt) as h, pytest.raises(hub.HubTimeout):
        h.power(1)
    assert len(corrupt.requests) == 2


def test_cycle_still_powers_on_when_the_off_echo_times_out(fake: FakeHub) -> None:
    fake.silent_requests = 2  # both attempts of the OFF frame go unanswered
    with client(fake) as h, pytest.raises(hub.HubError):
        h.cycle(1, sleep=fake.sleep)
    assert fake.requests[-1] == b("555a01010103")
    assert fake.requests.count(b("555a01010103")) == 1


def test_cycle_still_powers_on_after_an_interrupt_during_the_off_frame(fake: FakeHub) -> None:
    class Interrupted(FakeHub):
        def react(self, request: bytes) -> bytes:
            if request[4] == 0 and request[2] == 0x01:
                raise KeyboardInterrupt
            return super().react(request)

    interrupted = Interrupted()
    with client(interrupted) as h, pytest.raises(KeyboardInterrupt):
        h.cycle(1, sleep=interrupted.sleep)
    assert interrupted.requests[-1] == b("555a01010103")


def test_cycle_that_cannot_power_on_says_the_channel_may_be_left_off(fake: FakeHub) -> None:
    def hub_dies(seconds: float) -> None:
        fake.silent = True

    with client(fake) as h, pytest.raises(hub.HubError, match="may be left OFF"):
        h.cycle(2, sleep=hub_dies)


def test_cycle_runs_before_on_after_the_sleep_and_right_before_the_power_on(
    fake: FakeHub,
) -> None:
    with client(fake) as h:
        h.cycle(2, off_s=1.5, sleep=fake.sleep, before_on=lambda: fake.events.append("before"))
    assert fake.events == ["power 2 off", "sleep 1.5", "before", "power 2 on"]


def test_cycle_runs_before_on_and_powers_on_when_the_sleep_is_interrupted(fake: FakeHub) -> None:
    def interrupted(seconds: float) -> None:
        raise KeyboardInterrupt

    with client(fake) as h, pytest.raises(KeyboardInterrupt):
        h.cycle(3, sleep=interrupted, before_on=lambda: fake.events.append("before"))
    assert fake.power[3] is True
    assert fake.events == ["power 3 off", "before", "power 3 on"]


def test_an_error_in_before_on_does_not_keep_the_power_off(fake: FakeHub) -> None:
    def broken() -> None:
        raise RuntimeError("drain failed")

    # raised or swallowed: either way the power comes back
    with client(fake) as h, contextlib.suppress(RuntimeError):
        h.cycle(1, sleep=fake.sleep, before_on=broken)
    assert fake.power[1] is True
    assert fake.events[-1] == "power 1 on"


def test_a_ctrl_c_in_before_on_still_switches_the_power_on_then_propagates(
    fake: FakeHub,
) -> None:
    def interrupted() -> None:
        raise KeyboardInterrupt

    with client(fake) as h, pytest.raises(KeyboardInterrupt):
        h.cycle(4, sleep=fake.sleep, before_on=interrupted)
    assert fake.power[4] is True
    assert fake.events[-1] == "power 4 on"


# -- port_serial ----------------------------------------------------------------------------------


def test_port_serial_resolves_a_by_id_symlink(tmp_path: Path) -> None:
    real = tmp_path / "ttyACM0"
    real.touch()
    link = tmp_path / "usb-hub-if00"
    link.symlink_to(real)
    listed = [ListedPort(str(real.resolve()), 0x1A86, 0xFE0C, "2B98BDDFC1ECABCD")]

    assert hub.port_serial(str(link), lister=lambda: listed) == "2B98BDDFC1ECABCD"


def test_port_serial_matches_the_macos_twin_and_is_empty_when_unknown() -> None:
    listed = [ListedPort("/dev/tty.usbmodem-hub", 0x1A86, 0xFE0C, "S1")]

    assert hub.port_serial("/dev/cu.usbmodem-hub", lister=lambda: listed) == "S1"
    assert hub.port_serial("/dev/cu.other", lister=lambda: listed) == ""


def test_a_stream_of_corrupt_frames_ends_in_a_timeout_after_the_retry(fake: FakeHub) -> None:
    reads = 0
    writes: list[bytes] = []

    class Endless:
        def write(self, data: bytes) -> int:
            writes.append(data)
            return len(data)

        def read(self, size: int) -> bytes:
            nonlocal reads
            reads += 1
            assert reads < 10_000, "the request never gave up"
            fake.clock_now += 0.05  # each read takes time on the injected clock
            return b("555a000101ff")[:size]

        def reset_input_buffer(self) -> None:
            pass

        def close(self) -> None:
            pass

    with (
        SmartUSBHub("/dev/cu.hub", opener=lambda p, t: Endless(), clock=fake.clock) as h,
        pytest.raises(hub.HubTimeout),
    ):
        h.power(1)

    assert len(writes) == 2


# -- sample_once and the request lock -----------------------------------------------------------


def test_the_hub_floor_is_30_ma() -> None:
    assert hub.HUB_FLOOR_MA == 30


def test_sample_once_reads_the_current_and_stamps_the_hub_clock(fake: FakeHub) -> None:
    fake.ma[2] = 87
    with client(fake, clock=fake.clock) as h:
        before = fake.clock()
        s = h.sample_once(2, 7)
    assert s.current_ma == 87
    assert s.voltage_mv is None
    assert before <= s.t <= fake.clock()
    assert len(fake.requests) == 1  # one current request, no voltage


def test_sample_once_reads_the_voltage_on_every_tenth_sample(fake: FakeHub) -> None:
    fake.ma[1], fake.mv[1] = 55, 4818
    with client(fake, clock=fake.clock) as h:
        plain = [h.sample_once(1, n) for n in (1, 5, 9, 11, 19)]
        tenth = [h.sample_once(1, n) for n in (10, 20, 30)]
    assert all(s.voltage_mv is None for s in plain)
    assert all(s.voltage_mv == 4818 and s.current_ma == 55 for s in tenth)


def test_sample_once_validates_the_channel(fake: FakeHub) -> None:
    with client(fake, clock=fake.clock) as h, pytest.raises(ValueError):
        h.sample_once(5, 1)
    assert fake.requests == []


def test_measure_is_sample_once_in_a_loop(fake: FakeHub) -> None:
    """The first voltage comes with the tenth sample, as before."""
    fake.ma[1] = 40
    with client(fake, clock=fake.clock) as h:
        samples = h.measure(1, 1.0, clock=fake.clock)
    assert [i + 1 for i, s in enumerate(samples) if s.voltage_mv is not None][:2] == [10, 20]
    assert samples[0].t == pytest.approx(0.0, abs=0.05)


def test_a_request_from_a_second_thread_waits_for_the_one_in_flight(fake: FakeHub) -> None:
    fake.ma[1], fake.mv[1] = 66, 4800
    fake.read_gate = threading.Event()
    results: dict[str, int] = {}
    with client(fake, clock=fake.clock) as h:
        first = threading.Thread(target=lambda: results.update(a=h.current_ma(1)))
        second = threading.Thread(target=lambda: results.update(b=h.voltage_mv(1)))
        first.start()
        assert fake.read_entered.wait(5.0)  # the first exchange has written and waits to read
        second.start()
        second.join(0.3)
        assert second.is_alive()  # blocked on the lock
        assert len(fake.requests) == 1  # nothing was written into the first exchange
        fake.read_gate.set()
        first.join(5.0)
        second.join(5.0)
    assert not first.is_alive()
    assert not second.is_alive()
    assert results == {"a": 66, "b": 4800}
    assert [r[2] for r in fake.requests] == [0x04, 0x03]  # whole exchanges, in turn
