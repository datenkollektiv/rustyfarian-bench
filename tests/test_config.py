from __future__ import annotations

import re
from pathlib import Path

import pytest

from rustyfarian_bench.config import BenchConfig, ConfigError, CurrentBounds, Step, load

BENCH = """
[commands]
build = ["just", "build-example", "{example}"]
flash = ["just", "flash", "{example}", "{port}"]

[boards.s3]
chip = "esp32s3"
name = "CrowPanel"
"""

B3F = """
examples = ["hal_s3_b3f", "idf_s3_b3f"]

[[step]]
say = "banner"
expect = "ready"

[[step]]
say = "rotate"
duration = 5
reject = "pressed"
"""


def write(repo: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = repo / "bench" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return repo


def test_load_and_find(tmp_path: Path) -> None:
    cfg = load(write(tmp_path, {"bench.toml": BENCH, "s3/b3f.toml": B3F}))
    assert cfg.build == ("just", "build-example", "{example}")
    (s,) = cfg.find("idf_s3_b3f")
    assert s.name == "b3f"
    assert s.board.chip == "esp32s3"
    assert s.steps[0].expect == ("ready",)
    assert cfg.find("s3/b3f") == (s,)
    assert cfg.find("s3") == (s,)


def test_unknown_target(tmp_path: Path) -> None:
    cfg = load(write(tmp_path, {"bench.toml": BENCH, "s3/b3f.toml": B3F}))
    with pytest.raises(ConfigError):
        cfg.find("hal_c3_b3f")


def test_step_needs_exactly_one_kind(tmp_path: Path) -> None:
    bad = 'examples = ["x"]\n[[step]]\nsay = "s"\nexpect = "a"\nduration = 1\n'
    with pytest.raises(ConfigError, match="exactly one"):
        load(write(tmp_path, {"bench.toml": BENCH, "s3/bad.toml": bad}))


def test_unknown_step_key(tmp_path: Path) -> None:
    bad = 'examples = ["x"]\n[[step]]\nsay = "s"\nexpcet = "a"\n'
    with pytest.raises(ConfigError, match="unknown keys"):
        load(write(tmp_path, {"bench.toml": BENCH, "s3/bad.toml": bad}))


def test_cli_board_and_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from rustyfarian_bench import cli, runner

    write(tmp_path, {"bench.toml": BENCH, "s3/b3f.toml": B3F})
    seen: list[tuple[str, ...]] = []

    def fake_run(self: object, scenarios: tuple[object, ...], first_example: str) -> str:
        seen.append((first_example, *(s.name for s in scenarios)))  # type: ignore[attr-defined]
        return "pass"

    monkeypatch.setattr(runner.Session, "run", fake_run)
    assert cli.main(["--repo", str(tmp_path), "run", "s3", "b3f", "--no-build"]) == 0
    assert cli.main(["--repo", str(tmp_path), "run", "hal_s3_b3f"]) == 0
    assert seen == [("s3/b3f", "b3f"), ("hal_s3_b3f", "b3f")]


def test_step_arm_defaults_true_and_parses(tmp_path: Path) -> None:
    from rustyfarian_bench.config import _parse_step

    assert _parse_step({"say": "x", "expect": "a"}, "t").arm is True
    assert _parse_step({"say": "x", "expect": "a", "arm": False}, "t").arm is False


def test_board_checks_run_first_in_the_listed_order(tmp_path: Path) -> None:
    bench = BENCH + 'checks = ["pulse", "rainbow"]\n'
    files = {"bench.toml": bench} | {f"s3/{n}.toml": B3F for n in ("colors", "rainbow", "pulse")}
    cfg = load(write(tmp_path, files))
    assert [s.name for s in cfg.find("s3")] == ["pulse", "rainbow", "colors"]


def test_board_checks_must_name_existing_scenarios(tmp_path: Path) -> None:
    bench = BENCH + 'checks = ["pulse"]\n'
    with pytest.raises(ConfigError, match="pulse"):
        load(write(tmp_path, {"bench.toml": bench, "s3/b3f.toml": B3F}))


def scenario(*step_lines: str, examples: str = '["x"]') -> str:
    return f'examples = {examples}\n[[step]]\nsay = "s"\n' + "\n".join(step_lines) + "\n"


def load_scenario(repo: Path, text: str, bench: str = BENCH) -> BenchConfig:
    return load(write(repo, {"bench.toml": bench, "s3/c.toml": text}))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("optional", '"false"'),
        ("optional", "1"),
        ("arm", '"true"'),
        ("arm", "0"),
        ("attended", '"true"'),
        ("attended", "1"),
    ],
)
def test_bool_fields_reject_non_bool(tmp_path: Path, field: str, value: str) -> None:
    with pytest.raises(ConfigError, match=field):
        load_scenario(tmp_path, scenario('expect = "a"', f"{field} = {value}"))


@pytest.mark.parametrize("field", ["timeout", "duration", "settle"])
@pytest.mark.parametrize("value", ['"5"', "true", "[1]", "nan", "inf", "-inf"])
def test_numeric_fields_need_finite_real_numbers(tmp_path: Path, field: str, value: str) -> None:
    kind = 'reject = "r"' if field == "settle" else ""
    lines = ['expect = "a"', f"{field} = {value}"]
    if field == "duration":
        lines = ['reject = "r"', f"duration = {value}"]
    with pytest.raises(ConfigError, match=field):
        load_scenario(tmp_path, scenario(*lines, kind))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("timeout", "0"),
        ("timeout", "-1"),
        ("duration", "0"),
        ("duration", "-2.5"),
        ("settle", "-1"),
    ],
)
def test_numeric_ranges(tmp_path: Path, field: str, value: str) -> None:
    lines = ['expect = "a"', f"{field} = {value}"]
    if field == "duration":
        lines = [f"duration = {value}"]
    with pytest.raises(ConfigError, match=field):
        load_scenario(tmp_path, scenario(*lines))


def test_numeric_boundaries_load(tmp_path: Path) -> None:
    cfg = load_scenario(tmp_path, scenario('expect = "a"', "settle = 0", "timeout = 5"))
    cfg2 = load(write(tmp_path, {"s3/d.toml": scenario("duration = 0.001")}))
    assert cfg2.scenarios[-1].steps[0].duration == 0.001
    assert cfg.scenarios[0].steps[0].timeout == 5.0


@pytest.mark.parametrize(
    "line",
    [
        "reject = 5",
        "reject = ['a']",
        "reject = ''",
        "confirm = 5",
        "confirm = true",
        "confirm = ''",
        "expect = []",
        "expect = [1]",
        "expect = ''",
    ],
)
def test_string_fields_are_type_checked(tmp_path: Path, line: str) -> None:
    key = line.split(" =")[0]
    extra = 'expect = "a"' if key == "reject" else ""
    with pytest.raises(ConfigError, match=key):
        load_scenario(tmp_path, scenario(line, extra))


@pytest.mark.parametrize("say", ["say = 5", 'say = ""'])
def test_say_must_be_non_empty_string(tmp_path: Path, say: str) -> None:
    text = f'examples = ["x"]\n[[step]]\n{say}\nexpect = "a"\n'
    with pytest.raises(ConfigError, match="say"):
        load_scenario(tmp_path, text)


@pytest.mark.parametrize("pattern", ["(", "[a-"])
def test_invalid_regex_fails_at_load(tmp_path: Path, pattern: str) -> None:
    for line in (f"reject = '{pattern}'", f"expect = ['ok', '{pattern}']"):
        extra = 'expect = "a"' if line.startswith("reject") else ""
        with pytest.raises(ConfigError, match=r"c\.toml step 1"):
            load_scenario(tmp_path, scenario(line, extra))


def test_examples_as_a_single_string_still_loads(tmp_path: Path) -> None:
    cfg = load_scenario(tmp_path, scenario('expect = "a"', examples='"solo"'))
    assert cfg.scenarios[0].examples == ("solo",)


@pytest.mark.parametrize("examples", ['""', '"a/b"'])
def test_examples_single_string_is_checked_too(tmp_path: Path, examples: str) -> None:
    with pytest.raises(ConfigError, match="examples"):
        load_scenario(tmp_path, scenario('expect = "a"', examples=examples))


@pytest.mark.parametrize("examples", ["[]", "[1]", '["a/b"]', '["../x"]', '[""]'])
def test_examples_must_be_safe_names(tmp_path: Path, examples: str) -> None:
    with pytest.raises(ConfigError, match="examples"):
        load_scenario(tmp_path, scenario('expect = "a"', examples=examples))


@pytest.mark.parametrize(
    ("build", "flash", "field"),
    [
        ('["just", "{board}"]', '["f", "{example}"]', "commands.build"),
        ('["just", "{port}"]', '["f", "{example}"]', "commands.build"),
        ('["just", "{example"]', '["f"]', "commands.build"),
        ('["just", "{0}"]', '["f"]', "commands.build"),
        ("[]", '["f"]', "commands.build"),
        ('["b"]', '["f", "{chip}"]', "commands.flash"),
        ('["b"]', "[]", "commands.flash"),
    ],
)
def test_command_placeholders_validated_at_load(
    tmp_path: Path, build: str, flash: str, field: str
) -> None:
    bench = BENCH.replace(
        'build = ["just", "build-example", "{example}"]', f"build = {build}"
    ).replace('flash = ["just", "flash", "{example}", "{port}"]', f"flash = {flash}")
    with pytest.raises(ConfigError, match=field):
        load_scenario(tmp_path, scenario('expect = "a"'), bench)


@pytest.mark.parametrize(
    "boards",
    [
        '[boards.s3]\nname = "x"\n',
        "[boards.s3]\nchip = 5\n",
        '[boards.s3]\nchip = ""\n',
        '[boards.s3]\nchip = "esp32s3"\nname = 5\n',
        '[boards.s3]\nchip = "esp32s3"\nmac = 5\n',
        '[boards.s3]\nchip = "esp32s3"\nchecks = [1]\n',
        "[boards]\ns3 = 'x'\n",
    ],
)
def test_board_fields_are_validated(tmp_path: Path, boards: str) -> None:
    bench = BENCH.split("[boards.s3]")[0] + boards
    with pytest.raises(ConfigError, match=r"s3|boards"):
        load_scenario(tmp_path, scenario('expect = "a"'), bench)


def test_malformed_toml_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load(write(tmp_path, {"bench.toml": "[commands\n"}))
    with pytest.raises(ConfigError, match=r"c\.toml"):
        load_scenario(tmp_path, "examples = [\n")


def test_unreadable_toml_is_a_config_error(tmp_path: Path) -> None:
    repo = write(tmp_path, {"bench.toml": BENCH, "s3/c.toml": scenario('expect = "a"')})
    (repo / "bench" / "s3" / "c.toml").write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(ConfigError):
        load(repo)


@pytest.mark.parametrize("steps", ['step = {say = "s", expect = "a"}\n', "step = [1]\n"])
def test_step_must_be_array_of_tables(tmp_path: Path, steps: str) -> None:
    with pytest.raises(ConfigError, match="step"):
        load_scenario(tmp_path, 'examples = ["x"]\n' + steps)


def test_every_key_still_loads(tmp_path: Path) -> None:
    text = """
examples = ["a", "b"]

[[step]]
say = "banner"
expect = ["one", "two"]
timeout = 10
settle = 0.5
reject = "panic|abort"
arm = false

[[step]]
say = "watch"
duration = 5
reject = "pressed"
optional = true

[[step]]
say = "look"
confirm = "Is it green?"
"""
    (s,) = load_scenario(tmp_path, text).scenarios
    a, b, c = s.steps
    assert (a.expect, a.timeout, a.settle, a.reject, a.arm) == (
        ("one", "two"),
        10.0,
        0.5,
        "panic|abort",
        False,
    )
    assert (b.duration, b.optional, b.reject) == (5.0, True, "pressed")
    assert c.confirm == "Is it green?"
    assert s.examples == ("a", "b")


@pytest.mark.parametrize(
    ("checks", "listed"),
    [('["c", "c"]', "['c']"), ('["a", "b", "a", "b"]', "['a', 'b']")],
)
def test_duplicate_names_in_board_checks_are_rejected(
    tmp_path: Path, checks: str, listed: str
) -> None:
    bench = BENCH + f"checks = {checks}\n"
    with pytest.raises(ConfigError, match=r"s3.*checks.*duplicate.*" + re.escape(listed)):
        load_scenario(tmp_path, scenario('expect = "a"'), bench)


def test_distinct_names_in_board_checks_load(tmp_path: Path) -> None:
    cfg = load_scenario(tmp_path, scenario('expect = "a"'), BENCH + 'checks = ["c"]\n')

    assert [s.name for s in cfg.scenarios] == ["c"]


@pytest.mark.parametrize(
    ("line", "field"),
    [
        ('build = ["just", "{porrt}"]', "build"),
        ('build = ["just", "{port}"]', "build"),
        ("build = []", "build"),
        ('flash = ["f", "{chip}"]', "flash"),
        ("flash = []", "flash"),
    ],
)
def test_board_command_placeholders_validated_at_load(
    tmp_path: Path, line: str, field: str
) -> None:
    with pytest.raises(ConfigError, match=rf"s3\.{field}"):
        load_scenario(tmp_path, scenario('expect = "a"'), BENCH + line + "\n")


def test_board_commands_override_the_global_ones(tmp_path: Path) -> None:
    bench = BENCH + 'build = ["just", "build-avr-bin", "{example}"]\ndetect = false\n'
    cfg = load(write(tmp_path, {"bench.toml": bench, "s3/b3f.toml": B3F}))
    board = cfg.boards["s3"]
    assert board.build == ("just", "build-avr-bin", "{example}")
    assert board.flash == ()
    assert board.detect is False
    assert cfg.build_for(board) == ("just", "build-avr-bin", "{example}")
    assert cfg.flash_for(board) == cfg.flash


def test_board_serial_settings_default_to_rts_at_115200(tmp_path: Path) -> None:
    board = load_scenario(tmp_path, scenario('expect = "a"')).boards["s3"]
    assert (board.baud, board.reset) == (115_200, "rts")


@pytest.mark.parametrize("reset", ["rts", "dtr", "none"])
def test_board_serial_settings_are_read(tmp_path: Path, reset: str) -> None:
    bench = BENCH + f'baud = 57600\nreset = "{reset}"\n'
    board = load_scenario(tmp_path, scenario('expect = "a"'), bench).boards["s3"]
    assert (board.baud, board.reset) == (57_600, reset)


@pytest.mark.parametrize(
    ("line", "field"),
    [
        ("baud = 0", "baud"),
        ("baud = -9600", "baud"),
        ("baud = true", "baud"),
        ('baud = "9600"', "baud"),
        ("baud = 9600.0", "baud"),
        ('reset = "usb"', "reset"),
        ("reset = true", "reset"),
    ],
)
def test_board_serial_settings_rejected(tmp_path: Path, line: str, field: str) -> None:
    with pytest.raises(ConfigError, match=rf"s3\.{field}"):
        load_scenario(tmp_path, scenario('expect = "a"'), BENCH + line + "\n")


def test_attended_parses_and_defaults_to_false(tmp_path: Path) -> None:
    text = scenario('expect = "a"', "attended = true") + '[[step]]\nsay = "t"\nexpect = "b"\n'
    cfg = load_scenario(tmp_path, text)

    first, second = cfg.scenarios[0].steps
    assert first.attended is True
    assert second.attended is False


def test_needs_person_for_confirm_attended_and_plain_expect() -> None:
    assert Step(say="s", confirm="ok?").needs_person
    assert Step(say="s", expect=("a",), attended=True).needs_person
    assert not Step(say="s", expect=("a",)).needs_person


def test_board_usb_identity_is_parsed(tmp_path: Path) -> None:
    bench = BENCH + 'detect = false\nusb_id = "0403:6001"\nusb_serial = "AQ01L7M0"\n'
    board = load(write(tmp_path, {"bench.toml": bench, "s3/b3f.toml": B3F})).boards["s3"]
    assert (board.usb_id, board.usb_serial) == ("0403:6001", "AQ01L7M0")


@pytest.mark.parametrize(
    "extra",
    [
        'detect = false\nusb_id = "403:6001"\n',
        'detect = false\nusb_serial = "AQ01L7M0"\n',
        'usb_id = "0403:6001"\n',
    ],
    ids=["bad-format", "serial-without-id", "usb-on-a-detected-board"],
)
def test_board_usb_identity_is_checked(tmp_path: Path, extra: str) -> None:
    with pytest.raises(ConfigError, match="usb_"):
        load(write(tmp_path, {"bench.toml": BENCH + extra, "s3/b3f.toml": B3F}))


def test_the_config_copy_of_the_hub_usb_id_matches_the_device_one() -> None:
    from rustyfarian_bench import config, device

    assert "{:04x}:{:04x}".format(*device.HUB_USB_ID) == config._HUB_USB_ID


@pytest.mark.parametrize("usb_id", ["1a86:fe0c", "1A86:FE0C"])
def test_a_board_cannot_claim_the_hub_control_port(tmp_path: Path, usb_id: str) -> None:
    bench = BENCH + f'detect = false\nusb_id = "{usb_id}"\n'
    with pytest.raises(ConfigError, match="SmartUSBHub"):
        load(write(tmp_path, {"bench.toml": bench, "s3/b3f.toml": B3F}))


POLES = """examples = ["x"]
[[step]]
say = "any pole"
expect = 'dev=\\d+\\s+(?P<pole>SOUTH|NORTH)'
[[step]]
say = "the other pole"
expect = 'dev=\\d+\\s+(?!(?P=pole))(?:SOUTH|NORTH)'
reject = 'PANIC (?P=pole)'
"""


def test_a_later_step_may_refer_to_an_earlier_capture(tmp_path: Path) -> None:
    cfg = load(write(tmp_path, {"bench.toml": BENCH, "s3/hall.toml": POLES}))
    assert len(cfg.find("s3")[0].steps) == 2


def test_a_reference_without_an_earlier_capture_is_a_config_error(tmp_path: Path) -> None:
    bad = 'examples = ["x"]\n[[step]]\nsay = "s"\nexpect = \'(?!(?P=pole))NORTH\'\n'
    with pytest.raises(ConfigError, match=r"step 1: 'expect' refers to \(\?P=pole\)"):
        load(write(tmp_path, {"bench.toml": BENCH, "s3/bad.toml": bad}))


def test_a_back_reference_inside_its_own_pattern_stays_a_back_reference() -> None:
    from rustyfarian_bench.config import references, resolve

    assert references(r"(?P<d>\d)-(?P=d)") == set()
    assert resolve(r"(?P<d>\d)-(?P=d) (?P=pole)", {"pole": "a.b"}) == r"(?P<d>\d)-(?P=d) (?:a\.b)"


@pytest.mark.parametrize(
    "pattern",
    [
        r"[(?P=pole)]+",  # a character class: literal characters
        r"\(?P=pole\)",  # escaped parentheses
        "(?x) NORTH  # unlike (?P=pole)\n SOUTH",  # a verbose-mode comment
        r"[\](?P=pole)x]",  # an escaped ] does not end the class
    ],
)
def test_reference_syntax_inside_classes_escapes_and_comments_is_not_a_reference(
    pattern: str,
) -> None:
    from rustyfarian_bench.config import references, resolve

    assert references(pattern) == set()
    assert resolve(pattern, {}) == pattern


def test_resolve_substitutes_only_the_real_reference() -> None:
    from rustyfarian_bench.config import resolve

    assert resolve(r"[(?P=pole)] (?P=pole)", {"pole": "N"}) == r"[(?P=pole)] (?:N)"


def test_a_group_name_inside_a_class_is_not_a_definition() -> None:
    from rustyfarian_bench.config import references

    assert references(r"[(?P<pole>)] (?P=pole)") == {"pole"}


def test_a_character_class_that_looks_like_a_reference_loads(tmp_path: Path) -> None:
    ok = 'examples = ["x"]\n[[step]]\nsay = "s"\nexpect = \'[(?P=pole)]+\'\n'
    load(write(tmp_path, {"bench.toml": BENCH, "s3/ok.toml": ok}))


@pytest.mark.parametrize(
    ("pattern", "refs"),
    [
        ("(?x:NORTH # unlike (?P=pole)\n)", set()),  # a scoped verbose comment
        ("(?x)(?-x:# (?P=pole))", {"pole"}),  # verbose switched off: # is literal
        ("(?x:a)# (?P=pole)", {"pole"}),  # the verbose scope has ended
        ("(?x:(?P<p>a)# (?P=pole)\n)", set()),  # a named group inside the scope
        ("(?i)(?x) NORTH # unlike (?P=pole)\n", set()),  # verbose in a later global group
    ],
)
def test_scoped_verbose_flags_decide_what_is_a_comment(pattern: str, refs: set[str]) -> None:
    from rustyfarian_bench.config import references

    assert references(pattern) == refs


PROBE = 'probe = ["just", "mqtt-watch", "{example}"]'


def test_probe_fields_are_the_reserved_placeholders() -> None:
    from rustyfarian_bench.config import PROBE_FIELDS

    expected = frozenset({"port", "example", "board", "chip", "mac"})
    assert expected == PROBE_FIELDS


def test_placeholders_lists_the_names_a_command_uses() -> None:
    from rustyfarian_bench.config import placeholders

    assert placeholders(("just", "{example}", "{port}:{port}", "plain")) == {"example", "port"}
    assert placeholders(("echo", "{{literal}}")) == set()
    assert placeholders(()) == set()


def test_probe_parses_with_expect(tmp_path: Path) -> None:
    cfg = load_scenario(tmp_path, scenario(PROBE, 'expect = "online"'))
    (step,) = cfg.scenarios[0].steps
    assert step.probe == ("just", "mqtt-watch", "{example}")
    assert step.expect == ("online",)


def test_probe_parses_with_duration(tmp_path: Path) -> None:
    cfg = load_scenario(tmp_path, scenario(PROBE, "duration = 5", 'reject = "refused"'))
    (step,) = cfg.scenarios[0].steps
    assert step.probe == ("just", "mqtt-watch", "{example}")
    assert step.duration == 5.0


def test_a_step_without_probe_has_an_empty_one() -> None:
    assert Step(say="s", expect=("a",)).probe == ()


def test_a_probe_step_needs_no_person() -> None:
    assert not Step(say="s", probe=("true",), expect=("a",)).needs_person


def test_a_probe_alone_is_not_a_step_kind(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="exactly one"):
        load_scenario(tmp_path, scenario(PROBE))


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("[]", "must not be empty"),
        ('[1, "x"]', "expected a string or a list of strings"),
        ('["just", "{nope}"]', "unknown placeholder {nope}"),
        ('["just", "{unclosed"]', "bad placeholder"),
    ],
    ids=["empty", "non-string", "unknown-placeholder", "bad-brace"],
)
def test_a_malformed_probe_is_a_config_error(tmp_path: Path, value: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        load_scenario(tmp_path, scenario(f"probe = {value}", 'expect = "a"'))


@pytest.mark.parametrize(
    ("other", "word"),
    [
        ('confirm = "ok?"', "confirm"),
        ("reset = true", "reset"),
    ],
)
def test_a_probe_step_cannot_also_confirm_or_reset(tmp_path: Path, other: str, word: str) -> None:
    lines = [PROBE, other] if word == "confirm" else [PROBE, 'expect = "a"', other]
    with pytest.raises(ConfigError, match=word):
        load_scenario(tmp_path, scenario(*lines))


@pytest.mark.parametrize("name", ["port", "example", "board", "chip", "mac"])
def test_probe_accepts_each_reserved_placeholder(tmp_path: Path, name: str) -> None:
    cfg = load_scenario(tmp_path, scenario(f'probe = ["watch", "{{{name}}}"]', 'expect = "a"'))
    assert cfg.scenarios[0].steps[0].probe == ("watch", f"{{{name}}}")


CAPTURING = """examples = ["x"]
[[step]]
say = "learn the id"
expect = 'client (?P<cid>\\w+)'
[[step]]
say = "watch the broker"
probe = ["watch", "{cid}"]
expect = "online"
"""


def test_probe_accepts_a_name_an_earlier_step_captured(tmp_path: Path) -> None:
    cfg = load_scenario(tmp_path, CAPTURING)
    assert cfg.scenarios[0].steps[1].probe == ("watch", "{cid}")


def test_probe_rejects_a_name_only_a_later_step_captures(tmp_path: Path) -> None:
    text = (
        'examples = ["x"]\n[[step]]\nsay = "watch"\nprobe = ["watch", "{cid}"]\nexpect = "a"\n'
        "[[step]]\nsay = \"learn\"\nexpect = 'client (?P<cid>\\w+)'\n"
    )
    with pytest.raises(ConfigError, match=r"unknown placeholder \{cid\}"):
        load_scenario(tmp_path, text)


def test_probe_rejects_a_name_its_own_step_captures(tmp_path: Path) -> None:
    text = scenario('probe = ["watch", "{cid}"]', "expect = 'client (?P<cid>\\w+)'")
    with pytest.raises(ConfigError, match=r"unknown placeholder \{cid\}"):
        load_scenario(tmp_path, text)


def test_a_capture_named_like_a_reserved_field_still_loads(tmp_path: Path) -> None:
    text = CAPTURING.replace("(?P<cid>", "(?P<port>").replace("{cid}", "{port}")
    cfg = load_scenario(tmp_path, text)
    assert cfg.scenarios[0].steps[1].probe == ("watch", "{port}")


# Attended probes: a probe step may need a person (an unplug) while its command observes.


def test_a_probe_step_with_attended_is_accepted_and_needs_a_person(tmp_path: Path) -> None:
    cfg = load_scenario(tmp_path, scenario(PROBE, 'expect = "a"', "attended = true"))
    (step,) = cfg.scenarios[0].steps
    assert step.attended is True
    assert step.probe == ("just", "mqtt-watch", "{example}")
    assert step.needs_person
    assert Step(say="s", probe=("true",), expect=("a",), attended=True).needs_person


# serial_reject: the serial lines are judged while a probe step runs.


def test_serial_reject_parses_on_a_probe_step(tmp_path: Path) -> None:
    cfg = load_scenario(tmp_path, scenario(PROBE, 'expect = "a"', "serial_reject = 'PANIC|boom'"))
    (step,) = cfg.scenarios[0].steps
    assert step.serial_reject == "PANIC|boom"
    assert Step(say="s", probe=("true",), expect=("a",)).serial_reject is None


@pytest.mark.parametrize(
    "kind",
    ['expect = "a"', "duration = 5", 'confirm = "ok?"'],
    ids=["expect", "duration", "confirm"],
)
def test_serial_reject_without_probe_is_a_config_error(tmp_path: Path, kind: str) -> None:
    with pytest.raises(ConfigError, match=r"'serial_reject' needs 'probe'"):
        load_scenario(tmp_path, scenario(kind, "serial_reject = 'PANIC'"))


def test_serial_reject_must_be_a_regex(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"c\.toml step 1"):
        load_scenario(tmp_path, scenario(PROBE, 'expect = "a"', "serial_reject = '('"))


def test_serial_reject_must_be_a_string(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="serial_reject"):
        load_scenario(tmp_path, scenario(PROBE, 'expect = "a"', "serial_reject = 5"))


def test_serial_reject_may_refer_to_an_earlier_capture(tmp_path: Path) -> None:
    text = (
        'examples = ["x"]\n[[step]]\nsay = "learn"\nexpect = \'pole (?P<pole>SOUTH|NORTH)\'\n'
        '[[step]]\nsay = "watch"\nprobe = ["watch"]\nexpect = "a"\n'
        "serial_reject = 'PANIC (?P=pole)'\n"
    )
    cfg = load_scenario(tmp_path, text)
    assert cfg.scenarios[0].steps[1].serial_reject == "PANIC (?P=pole)"


def test_serial_reject_cannot_refer_to_a_capture_nothing_made(tmp_path: Path) -> None:
    text = scenario(PROBE, 'expect = "a"', "serial_reject = 'PANIC (?P=pole)'")
    with pytest.raises(ConfigError, match=r"'serial_reject' refers to \(\?P=pole\)"):
        load_scenario(tmp_path, text)


# run: a host command the step starts, then judges what it caused.

RUN = 'run = ["just", "mqtt-pub", "cmd", "{example}"]'


def test_run_parses_with_expect_and_defaults_its_timeout(tmp_path: Path) -> None:
    cfg = load_scenario(tmp_path, scenario(RUN, 'expect = "rx"'))
    (step,) = cfg.scenarios[0].steps
    assert step.run == ("just", "mqtt-pub", "cmd", "{example}")
    assert step.run_timeout == 30.0
    assert step.expect == ("rx",)


def test_run_parses_with_duration_and_an_explicit_timeout(tmp_path: Path) -> None:
    cfg = load_scenario(tmp_path, scenario(RUN, "duration = 5", "run_timeout = 5"))
    (step,) = cfg.scenarios[0].steps
    assert step.run == ("just", "mqtt-pub", "cmd", "{example}")
    assert step.run_timeout == 5.0
    assert step.duration == 5.0


def test_a_step_without_run_has_an_empty_one() -> None:
    step = Step(say="s", expect=("a",))
    assert step.run == ()
    assert step.run_timeout == 30.0


def test_run_alone_is_not_a_step_kind(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="exactly one"):
        load_scenario(tmp_path, scenario(RUN))


def test_run_cannot_be_combined_with_confirm(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"'run' cannot be combined with 'confirm'"):
        load_scenario(tmp_path, scenario(RUN, 'confirm = "ok?"'))


def test_run_may_be_combined_with_a_probe_and_with_reset(tmp_path: Path) -> None:
    cfg = load_scenario(tmp_path, scenario(PROBE, RUN, 'expect = "a"'))
    assert cfg.scenarios[0].steps[0].probe and cfg.scenarios[0].steps[0].run
    cfg = load_scenario(tmp_path, scenario(RUN, 'expect = "a"', "reset = true"))
    assert cfg.scenarios[0].steps[0].reset


@pytest.mark.parametrize("value", ["0", "-1", "-0.5", '"soon"', "true"])
def test_run_timeout_must_be_a_positive_number(tmp_path: Path, value: str) -> None:
    with pytest.raises(ConfigError, match="run_timeout"):
        load_scenario(tmp_path, scenario(RUN, 'expect = "a"', f"run_timeout = {value}"))


def test_run_timeout_without_run_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"'run_timeout' needs 'run'"):
        load_scenario(tmp_path, scenario('expect = "a"', "run_timeout = 5"))


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("[]", "must not be empty"),
        ('[1, "x"]', "expected a string or a list of strings"),
        ('["just", "{nope}"]', "unknown placeholder {nope}"),
    ],
    ids=["empty", "non-string", "unknown-placeholder"],
)
def test_a_malformed_run_is_a_config_error(tmp_path: Path, value: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        load_scenario(tmp_path, scenario(f"run = {value}", 'expect = "a"'))


@pytest.mark.parametrize("name", ["port", "example", "board", "chip", "mac"])
def test_run_accepts_each_reserved_placeholder(tmp_path: Path, name: str) -> None:
    cfg = load_scenario(tmp_path, scenario(f'run = ["pub", "{{{name}}}"]', 'expect = "a"'))
    assert cfg.scenarios[0].steps[0].run == ("pub", f"{{{name}}}")


def test_run_accepts_a_name_an_earlier_step_captured(tmp_path: Path) -> None:
    cfg = load_scenario(tmp_path, CAPTURING.replace("probe = ", "run = "))
    assert cfg.scenarios[0].steps[1].run == ("watch", "{cid}")


def test_run_rejects_a_name_only_a_later_step_captures(tmp_path: Path) -> None:
    text = (
        'examples = ["x"]\n[[step]]\nsay = "pub"\nrun = ["pub", "{cid}"]\nexpect = "a"\n'
        "[[step]]\nsay = \"learn\"\nexpect = 'client (?P<cid>\\w+)'\n"
    )
    with pytest.raises(ConfigError, match=r"unknown placeholder \{cid\}"):
        load_scenario(tmp_path, text)


def test_run_rejects_a_name_its_own_step_captures(tmp_path: Path) -> None:
    text = scenario('run = ["pub", "{cid}"]', "expect = 'client (?P<cid>\\w+)'")
    with pytest.raises(ConfigError, match=r"unknown placeholder \{cid\}"):
        load_scenario(tmp_path, text)


def test_run_alone_needs_no_person_and_attended_does() -> None:
    assert not Step(say="s", run=("pub",), expect=("a",)).needs_person
    assert Step(say="s", run=("pub",), expect=("a",), attended=True).needs_person


# setup / teardown / hook_timeout: scenario-level host commands around each example.


def hooked(*scenario_lines: str) -> str:
    head = 'examples = ["x"]\n' + "\n".join(scenario_lines) + "\n"
    return head + '[[step]]\nsay = "s"\nexpect = "a"\n'


def test_setup_and_teardown_parse_as_lists_of_argv_lists_in_order(tmp_path: Path) -> None:
    text = hooked(
        'setup = [["just", "mosquitto", "up"], ["just", "mqtt-status"]]',
        'teardown = [["just", "mosquitto", "down"]]',
    )
    (sc,) = load_scenario(tmp_path, text).scenarios
    assert sc.setup == (("just", "mosquitto", "up"), ("just", "mqtt-status"))
    assert sc.teardown == (("just", "mosquitto", "down"),)


def test_a_scenario_without_hooks_has_empty_ones_and_a_60_s_timeout(tmp_path: Path) -> None:
    (sc,) = load_scenario(tmp_path, scenario('expect = "a"')).scenarios
    assert sc.setup == ()
    assert sc.teardown == ()
    assert sc.hook_timeout == 60.0


def test_hook_timeout_is_read(tmp_path: Path) -> None:
    (sc,) = load_scenario(tmp_path, hooked("hook_timeout = 5")).scenarios
    assert sc.hook_timeout == 5.0


@pytest.mark.parametrize("value", ["0", "-1", '"long"', "true"])
def test_hook_timeout_must_be_a_positive_number(tmp_path: Path, value: str) -> None:
    with pytest.raises(ConfigError, match="hook_timeout"):
        load_scenario(tmp_path, hooked(f"hook_timeout = {value}"))


@pytest.mark.parametrize("key", ["setup", "teardown"])
@pytest.mark.parametrize("value", ["5", "'just up'"], ids=["number", "string"])
def test_a_hook_that_is_not_a_list_is_a_config_error(tmp_path: Path, key: str, value: str) -> None:
    with pytest.raises(ConfigError, match=f"'{key}' must be a list of argv lists"):
        load_scenario(tmp_path, hooked(f"{key} = {value}"))


@pytest.mark.parametrize("key", ["setup", "teardown"])
@pytest.mark.parametrize(
    "value",
    ["[[]]", '[["a", 1]]', "[5]", '[["ok"], []]'],
    ids=["empty-command", "non-string-word", "non-list-command", "second-empty"],
)
def test_a_malformed_hook_command_names_its_index(tmp_path: Path, key: str, value: str) -> None:
    index = 1 if value == '[["ok"], []]' else 0
    with pytest.raises(ConfigError, match=rf"{key}\[{index}\]"):
        load_scenario(tmp_path, hooked(f"{key} = {value}"))


def test_setup_accepts_example_and_board(tmp_path: Path) -> None:
    text = hooked('setup = [["up", "{example}", "{board}"]]')
    (sc,) = load_scenario(tmp_path, text).scenarios
    assert sc.setup == (("up", "{example}", "{board}"),)


def test_setup_rejects_port_with_its_index_and_the_allowed_names(tmp_path: Path) -> None:
    text = hooked('setup = [["a"], ["b"], ["c", "{port}"]]')
    message = r"setup\[2\]: unknown placeholder \{port\}; allowed: \['board', 'example'\]"
    with pytest.raises(ConfigError, match=message):
        load_scenario(tmp_path, text)


@pytest.mark.parametrize("name", ["chip", "mac", "nope", "cid"])
def test_setup_rejects_every_other_name(tmp_path: Path, name: str) -> None:
    # `cid` is what an earlier step captures: hooks never see captures.
    text = (
        'examples = ["x"]\n'
        f'setup = [["up", "{{{name}}}"]]\n'
        "[[step]]\nsay = \"learn\"\nexpect = 'client (?P<cid>\\w+)'\n"
    )
    with pytest.raises(ConfigError, match=rf"setup\[0\].*unknown placeholder \{{{name}\}}"):
        load_scenario(tmp_path, text)


@pytest.mark.parametrize("name", ["port", "example", "board", "chip", "mac"])
def test_teardown_accepts_each_reserved_placeholder(tmp_path: Path, name: str) -> None:
    (sc,) = load_scenario(tmp_path, hooked(f'teardown = [["down", "{{{name}}}"]]')).scenarios
    assert sc.teardown == (("down", f"{{{name}}}"),)


def test_teardown_rejects_a_capture_name(tmp_path: Path) -> None:
    text = (
        'examples = ["x"]\n'
        'teardown = [["down", "{cid}"]]\n'
        "[[step]]\nsay = \"learn\"\nexpect = 'client (?P<cid>\\w+)'\n"
    )
    with pytest.raises(ConfigError, match=r"teardown\[0\].*unknown placeholder \{cid\}"):
        load_scenario(tmp_path, text)


def test_the_setup_field_names_are_example_and_board() -> None:
    from rustyfarian_bench.config import SETUP_FIELDS

    assert frozenset({"example", "board"}) == SETUP_FIELDS


# Prompts: `say` and `confirm` take the same placeholders as `probe` and `run`.

PROMPT_FIELDS = ["port", "example", "board", "chip", "mac"]


@pytest.mark.parametrize("name", PROMPT_FIELDS)
def test_say_accepts_each_reserved_placeholder(tmp_path: Path, name: str) -> None:
    text = f'examples = ["x"]\n[[step]]\nsay = "plug {{{name}}}"\nexpect = "a"\n'
    cfg = load_scenario(tmp_path, text)
    assert cfg.scenarios[0].steps[0].say == f"plug {{{name}}}"


@pytest.mark.parametrize("name", PROMPT_FIELDS)
def test_confirm_accepts_each_reserved_placeholder(tmp_path: Path, name: str) -> None:
    text = scenario(f'confirm = "is {{{name}}} lit?"')
    cfg = load_scenario(tmp_path, text)
    assert cfg.scenarios[0].steps[0].confirm == f"is {{{name}}} lit?"


PROMPTING = """examples = ["x"]
[[step]]
say = "learn the id"
expect = 'client (?P<cid>\\w+)'
[[step]]
say = "look at {cid}"
confirm = "is {cid} lit?"
"""


def test_say_and_confirm_accept_a_name_an_earlier_step_captured(tmp_path: Path) -> None:
    cfg = load_scenario(tmp_path, PROMPTING)
    step = cfg.scenarios[0].steps[1]
    assert step.say == "look at {cid}"
    assert step.confirm == "is {cid} lit?"


def test_say_rejects_an_unknown_name(tmp_path: Path) -> None:
    text = 'examples = ["x"]\n[[step]]\nsay = "plug {typo}"\nexpect = "a"\n'
    with pytest.raises(ConfigError, match=r"unknown placeholder \{typo\}"):
        load_scenario(tmp_path, text)


def test_confirm_rejects_an_unknown_name(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"unknown placeholder \{typo\}"):
        load_scenario(tmp_path, scenario('confirm = "is {typo} lit?"'))


@pytest.mark.parametrize("key", ["say", "confirm"])
@pytest.mark.parametrize(
    "prompt",
    ["{example", "x}", "{}", "{0}", "{a.b}", "{a[0]}"],
    ids=["unclosed", "stray-close", "empty-field", "positional", "attribute", "index"],
)
def test_say_and_confirm_reject_bad_braces(tmp_path: Path, key: str, prompt: str) -> None:
    other = f'confirm = "{prompt}"' if key == "confirm" else ""
    say = prompt if key == "say" else "s"
    text = f'examples = ["x"]\n[[step]]\nsay = "{say}"\n{other}\n'
    if key == "say":
        text += 'expect = "a"\n'
    with pytest.raises(ConfigError, match=r"c\.toml step 1.*placeholder"):
        load_scenario(tmp_path, text)


def test_a_prompt_rejects_a_name_only_a_later_step_captures(tmp_path: Path) -> None:
    text = (
        'examples = ["x"]\n[[step]]\nsay = "look at {cid}"\nexpect = "a"\n'
        "[[step]]\nsay = \"learn\"\nexpect = 'client (?P<cid>\\w+)'\n"
    )
    with pytest.raises(ConfigError, match=r"unknown placeholder \{cid\}"):
        load_scenario(tmp_path, text)


def test_a_prompt_rejects_a_name_its_own_step_captures(tmp_path: Path) -> None:
    text = 'examples = ["x"]\n[[step]]\nsay = "{cid}"\nexpect = \'client (?P<cid>\\w+)\'\n'
    with pytest.raises(ConfigError, match=r"unknown placeholder \{cid\}"):
        load_scenario(tmp_path, text)


def test_a_confirm_rejects_a_name_its_own_step_captures(tmp_path: Path) -> None:
    text = scenario('confirm = "is {cid} lit?"', "expect = 'client (?P<cid>\\w+)'")
    with pytest.raises(ConfigError, match=r"unknown placeholder \{cid\}"):
        load_scenario(tmp_path, text)


def test_a_prompt_with_doubled_braces_is_literal(tmp_path: Path) -> None:
    from rustyfarian_bench.config import placeholders

    text = 'examples = ["x"]\n[[step]]\nsay = "set {{x}}"\nconfirm = "is {{y}} up?"\n'
    (step,) = load_scenario(tmp_path, text).scenarios[0].steps
    assert step.say == "set {{x}}"  # rendering is a run-time concern
    assert step.confirm == "is {{y}} up?"
    assert placeholders((step.say,)) == set()


def test_a_capture_named_like_a_reserved_field_still_loads_in_a_prompt(tmp_path: Path) -> None:
    text = PROMPTING.replace("(?P<cid>", "(?P<mac>").replace("{cid}", "{mac}")
    cfg = load_scenario(tmp_path, text)
    assert cfg.scenarios[0].steps[1].say == "look at {mac}"


def test_a_prompt_without_braces_loads_unchanged(tmp_path: Path) -> None:
    cfg = load_scenario(tmp_path, scenario('confirm = "ok?"'))
    assert cfg.scenarios[0].steps[0].say == "s"


# render_prompt: the run-time half; a value that is missing becomes a marker, not a failure.


def test_render_prompt_fills_known_values_and_lacks_nothing() -> None:
    from rustyfarian_bench.config import render_prompt

    assert render_prompt("{port} on {board}", {"port": "/dev/x", "board": "s3"}) == (
        "/dev/x on s3",
        (),
    )


def test_render_prompt_marks_a_missing_value_and_reports_it() -> None:
    from rustyfarian_bench.config import render_prompt

    assert render_prompt("ip {ip}", {}) == ("ip {ip}?", ("ip",))


def test_render_prompt_turns_doubled_braces_into_single_ones() -> None:
    from rustyfarian_bench.config import render_prompt

    assert render_prompt("press {{x}} on {port}", {"port": "p"}) == ("press {x} on p", ())
    assert render_prompt("{{ip}}", {}) == ("{ip}", ())


def test_render_prompt_lists_each_missing_name_once_in_order_of_appearance() -> None:
    from rustyfarian_bench.config import render_prompt

    shown, lacked = render_prompt("{b} {a} {b} {port}", {"port": "p"})
    assert shown == "{b}? {a}? {b}? p"
    assert lacked == ("b", "a")


def test_render_prompt_leaves_a_text_without_fields_alone() -> None:
    from rustyfarian_bench.config import render_prompt

    assert render_prompt("plain text", {}) == ("plain text", ())
    assert render_prompt("", {}) == ("", ())


# {mac} is reserved for probe, run, teardown and prompts; setup never has a board.


def test_setup_rejects_mac_with_its_index(tmp_path: Path) -> None:
    text = hooked('setup = [["a"], ["up", "{mac}"]]')
    with pytest.raises(ConfigError, match=r"setup\[1\].*unknown placeholder \{mac\}"):
        load_scenario(tmp_path, text)


@pytest.mark.parametrize("say", ["{port:d}", "{port!x}"])
def test_a_bad_format_spec_or_conversion_in_a_prompt_is_rejected(tmp_path: Path, say: str) -> None:
    text = f'examples = ["x"]\n[[step]]\nsay = "Plug into {say}"\nexpect = "a"\n'
    with pytest.raises(ConfigError, match="bad placeholder"):
        load_scenario(tmp_path, text)


# A field nested in a format spec is invisible to placeholders(), so the runner's missing-value
# check would miss it and format() would raise KeyError mid-run. Reject it at load time.

LEARN_IP = "[[step]]\nsay = \"learn\"\nexpect = 'ip (?P<ip>\\S+)'\n"


def _nested_step(key: str, value: str) -> str:
    body = {
        "say": f'say = "{value}"\nexpect = "a"\n',
        "confirm": f'say = "s"\nconfirm = "{value}"\n',
        "probe": f'say = "s"\nprobe = ["watch", "{value}"]\nexpect = "a"\n',
        "run": f'say = "s"\nrun = ["pub", "{value}"]\nexpect = "a"\n',
    }[key]
    return f"{LEARN_IP}[[step]]\n{body}"


@pytest.mark.parametrize("key", ["say", "confirm", "probe", "run"])
@pytest.mark.parametrize("value", ["{example:{mac}<10}", "{port:{ip}}", "{board:{example}}"])
def test_a_placeholder_nested_in_a_format_spec_is_rejected(
    tmp_path: Path, key: str, value: str
) -> None:
    text = 'examples = ["x"]\n' + _nested_step(key, value)
    with pytest.raises(ConfigError, match="nested placeholder"):
        load_scenario(tmp_path, text)


@pytest.mark.parametrize(
    ("line", "label"),
    [
        ('setup = [["up", "{example:{board}}"]]', "setup"),
        ('teardown = [["down", "{port:{chip}}"]]', "teardown"),
    ],
)
def test_a_placeholder_nested_in_a_hook_format_spec_is_rejected(
    tmp_path: Path, line: str, label: str
) -> None:
    with pytest.raises(ConfigError, match=rf"{label}\[0\].*nested placeholder"):
        load_scenario(tmp_path, hooked(line))


@pytest.mark.parametrize("key", ["say", "probe", "run"])
def test_a_plain_format_spec_or_conversion_still_loads(tmp_path: Path, key: str) -> None:
    for value in ("{port:>5}", "{ip!r}"):
        load_scenario(tmp_path, 'examples = ["x"]\n' + _nested_step(key, value))


def test_an_image_command_is_optional_and_defaults_to_empty(tmp_path: Path) -> None:
    cfg = load_scenario(tmp_path, scenario('expect = "a"'))
    board = cfg.boards["s3"]
    assert cfg.image == ()
    assert board.image == ()
    assert cfg.image_for(board) == ()


def test_the_global_image_command_is_read_and_a_board_one_overrides_it(tmp_path: Path) -> None:
    glob = BENCH.replace(
        "[boards.s3]", 'image = ["just", "image", "{example}", "{image}"]\n\n[boards.s3]'
    )
    cfg = load_scenario(tmp_path, scenario('expect = "a"'), glob)
    assert cfg.image == ("just", "image", "{example}", "{image}")
    assert cfg.image_for(cfg.boards["s3"]) == cfg.image

    over = glob + 'image = ["just", "image-s3", "{image}"]\n'
    cfg = load_scenario(tmp_path, scenario('expect = "a"'), over)
    assert cfg.boards["s3"].image == ("just", "image-s3", "{image}")
    assert cfg.image_for(cfg.boards["s3"]) == ("just", "image-s3", "{image}")


@pytest.mark.parametrize(
    ("line", "field"),
    [
        ('image = ["just", "{port}"]', "commands.image"),
        ('image = ["just", "{chip}"]', "commands.image"),
        ('image = ["just", "{image"]', "commands.image"),
        ("image = []", "commands.image"),
    ],
)
def test_global_image_placeholders_are_validated_at_load(
    tmp_path: Path, line: str, field: str
) -> None:
    bench = BENCH.replace("[boards.s3]", f"{line}\n\n[boards.s3]")
    with pytest.raises(ConfigError, match=field):
        load_scenario(tmp_path, scenario('expect = "a"'), bench)


@pytest.mark.parametrize(
    "line", ['image = ["just", "{port}"]', 'image = ["just", "{board}"]', "image = []"]
)
def test_board_image_placeholders_are_validated_at_load(tmp_path: Path, line: str) -> None:
    with pytest.raises(ConfigError, match=r"s3\.image"):
        load_scenario(tmp_path, scenario('expect = "a"'), BENCH + line + "\n")


# bench/bench.local.toml: per-machine board values, merged over the committed bench.toml.

LOCAL = "bench.local.toml"
TWO_BOARDS = (
    BENCH + '\n[boards.c3]\nchip = "esp32c3"\nname = "C3 bench"\nmac = "11:11:11:11:11:11"\n'
)
NO_DETECT = BENCH + "detect = false\n"


def load_local(
    repo: Path, local: str | None, bench: str = BENCH, scenario_text: str = B3F
) -> BenchConfig:
    files = {"bench.toml": bench, "s3/b3f.toml": scenario_text}
    if local is not None:
        files[LOCAL] = local
    return load(write(repo, files))


def test_an_absent_local_file_changes_nothing(tmp_path: Path) -> None:
    board = load_local(tmp_path, None).boards["s3"]

    assert (board.mac, board.mac_source) == (None, None)
    assert board.name == "CrowPanel"


@pytest.mark.parametrize(
    ("bench", "line", "field", "expected"),
    [
        (BENCH, 'mac = "aa:bb:cc:dd:ee:ff"', "mac", "aa:bb:cc:dd:ee:ff"),
        (NO_DETECT, 'usb_id = "0403:6001"', "usb_id", "0403:6001"),
        (NO_DETECT + 'usb_id = "0403:6001"\n', 'usb_serial = "AQ01L7M0"', "usb_serial", "AQ01L7M0"),
        (BENCH, "baud = 9600", "baud", 9600),
    ],
    ids=["mac", "usb_id", "usb_serial", "baud"],
)
def test_each_allowed_local_key_overrides_the_board(
    tmp_path: Path, bench: str, line: str, field: str, expected: object
) -> None:
    board = load_local(tmp_path, f"[boards.s3]\n{line}\n", bench).boards["s3"]

    assert getattr(board, field) == expected


def test_the_allowed_local_keys_are_exactly_these() -> None:
    from rustyfarian_bench.config import LOCAL_BOARD_KEYS

    assert {"mac", "usb_id", "usb_serial", "baud"} == LOCAL_BOARD_KEYS


def test_a_local_table_merges_key_by_key(tmp_path: Path) -> None:
    bench = BENCH + 'mac = "11:11:11:11:11:11"\nbaud = 57600\n'

    board = load_local(tmp_path, '[boards.s3]\nmac = "22:22:22:22:22:22"\n', bench).boards["s3"]

    assert board.mac == "22:22:22:22:22:22"
    assert board.baud == 57600  # not mentioned locally, kept
    assert (board.chip, board.name) == ("esp32s3", "CrowPanel")


def test_a_local_mac_beats_the_committed_one_and_is_attributed(tmp_path: Path) -> None:
    board = load_local(tmp_path, '[boards.c3]\nmac = "22:22:22:22:22:22"\n', TWO_BOARDS).boards[
        "c3"
    ]

    assert board.mac == "22:22:22:22:22:22"
    assert board.mac_source == "bench.local.toml"


def test_other_boards_are_untouched(tmp_path: Path) -> None:
    cfg = load_local(tmp_path, '[boards.s3]\nmac = "22:22:22:22:22:22"\n', TWO_BOARDS)

    assert cfg.boards["c3"].mac == "11:11:11:11:11:11"
    assert cfg.boards["c3"].mac_source is None
    assert cfg.boards["s3"].mac_source == "bench.local.toml"


def test_mac_source_stays_unset_unless_the_local_file_supplied_the_mac(tmp_path: Path) -> None:
    cfg = load_local(tmp_path, "[boards.c3]\nbaud = 9600\n", TWO_BOARDS)

    assert cfg.boards["c3"].mac == "11:11:11:11:11:11"
    assert cfg.boards["c3"].baud == 9600
    assert cfg.boards["c3"].mac_source is None


def test_an_empty_local_file_and_an_empty_board_table_load(tmp_path: Path) -> None:
    assert load_local(tmp_path, "").boards["s3"].mac_source is None
    assert load_local(tmp_path / "b", "[boards.s3]\n").boards["s3"].mac_source is None


@pytest.mark.parametrize("key", ["chip", "name", "detect", "reset", "checks", "flash", "image"])
def test_a_forbidden_local_key_is_a_config_error_naming_the_file_and_key(
    tmp_path: Path, key: str
) -> None:
    with pytest.raises(ConfigError, match=rf"bench\.local\.toml.*{key}|{key}.*bench\.local\.toml"):
        load_local(tmp_path, f'[boards.s3]\n{key} = "x"\n')


def test_an_unknown_local_key_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"bench\.local\.toml.*macc|macc.*bench\.local\.toml"):
        load_local(tmp_path, '[boards.s3]\nmacc = "aa:bb:cc:dd:ee:ff"\n')


def test_the_error_for_a_bad_local_key_lists_the_allowed_keys(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="usb_serial") as exc:
        load_local(tmp_path, '[boards.s3]\nchip = "x"\n')

    assert all(k in str(exc.value) for k in ("mac", "usb_id", "usb_serial", "baud"))


def test_a_local_board_that_bench_toml_does_not_define_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"bench\.local\.toml") as exc:
        load_local(tmp_path, '[boards.nope]\nmac = "aa:bb:cc:dd:ee:ff"\n')

    assert "nope" in str(exc.value)


@pytest.mark.parametrize(
    "local",
    ['[commands]\nbuild = ["x"]\n', "x = 1\n[boards.s3]\nbaud = 9600\n", "boards = 5\n"],
    ids=["other-table", "scalar", "boards-not-a-table"],
)
def test_only_a_boards_table_is_allowed_at_the_top_of_the_local_file(
    tmp_path: Path, local: str
) -> None:
    with pytest.raises(ConfigError, match=r"bench\.local\.toml"):
        load_local(tmp_path, local)


def test_a_board_value_that_is_not_a_table_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"bench\.local\.toml") as exc:
        load_local(tmp_path, "[boards]\ns3 = 'x'\n")

    assert "s3" in str(exc.value)


def test_a_local_syntax_error_names_the_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"bench\.local\.toml"):
        load_local(tmp_path, "[boards.s3\n")


def test_a_local_file_that_is_not_utf8_names_the_file(tmp_path: Path) -> None:
    repo = load_local_repo(tmp_path)
    (repo / "bench" / LOCAL).write_bytes(b"\xff\xfe\x00bad")

    with pytest.raises(ConfigError, match=r"bench\.local\.toml"):
        load(repo)


def load_local_repo(repo: Path) -> Path:
    return write(repo, {"bench.toml": BENCH, "s3/b3f.toml": B3F})


@pytest.mark.parametrize(
    ("line", "field"),
    [
        ("mac = 5", "mac"),
        ('baud = "fast"', "baud"),
        ("baud = 0", "baud"),
        ("baud = true", "baud"),
        ("usb_id = 5", "usb_id"),
    ],
)
def test_a_wrongly_typed_local_value_is_a_config_error_naming_file_and_field(
    tmp_path: Path, line: str, field: str
) -> None:
    with pytest.raises(ConfigError, match=r"bench\.local\.toml") as exc:
        load_local(tmp_path, f"[boards.s3]\n{line}\n", NO_DETECT)

    assert field in str(exc.value)


def test_a_local_usb_serial_without_a_usb_id_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"bench\.local\.toml") as exc:
        load_local(tmp_path, '[boards.s3]\nusb_serial = "AQ01L7M0"\n', NO_DETECT)

    assert "usb_serial" in str(exc.value)


def test_a_local_usb_serial_loads_beside_a_committed_usb_id(tmp_path: Path) -> None:
    bench = NO_DETECT + 'usb_id = "0403:6001"\n'

    board = load_local(tmp_path, '[boards.s3]\nusb_serial = "AQ01L7M0"\n', bench).boards["s3"]

    assert (board.usb_id, board.usb_serial) == ("0403:6001", "AQ01L7M0")


def test_a_local_usb_id_on_a_detected_board_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"bench\.local\.toml") as exc:
        load_local(tmp_path, '[boards.s3]\nusb_id = "0403:6001"\n')

    assert "usb_id" in str(exc.value)


def test_a_local_mac_on_a_board_without_detection_is_accepted(tmp_path: Path) -> None:
    board = load_local(tmp_path, '[boards.s3]\nmac = "aa:bb:cc:dd:ee:ff"\n', NO_DETECT).boards["s3"]

    assert board.mac == "aa:bb:cc:dd:ee:ff"


@pytest.mark.parametrize("mac", ["not-a-mac", "dc:54:75", "aa:bb:cc:dd:ee:ff:00", "aabbccddeeff"])
def test_a_malformed_committed_mac_is_a_config_error_naming_the_board(
    tmp_path: Path, mac: str
) -> None:
    with pytest.raises(ConfigError, match=r"boards\.s3\.mac.*aa:bb:cc:dd:ee:ff") as exc:
        load_local(tmp_path, None, BENCH + f'mac = "{mac}"\n')

    assert "bench.local.toml" not in str(exc.value)


def test_a_mac_with_a_trailing_newline_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"boards\.s3\.mac"):
        load_local(tmp_path, None, BENCH + 'mac = "aa:bb:cc:dd:ee:ff\\n"\n')


def test_the_abbreviated_mac_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"boards\.s3\.mac"):
        load_local(tmp_path, None, BENCH + 'mac = "dc:54:75:..."\n')


def test_a_malformed_local_mac_is_a_config_error_naming_the_local_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=r"bench\.local\.toml.*boards\.s3\.mac") as exc:
        load_local(tmp_path, '[boards.s3]\nmac = "dc:54:75:..."\n')

    assert "aa:bb:cc:dd:ee:ff" in str(exc.value)


def test_an_uppercase_mac_is_accepted_in_either_file(tmp_path: Path) -> None:
    committed = load_local(tmp_path, None, BENCH + 'mac = "AA:BB:CC:DD:EE:FF"\n').boards["s3"]
    local = load_local(tmp_path / "b", '[boards.s3]\nmac = "AA:BB:CC:DD:EE:FF"\n').boards["s3"]

    assert committed.mac == "AA:BB:CC:DD:EE:FF"
    assert local.mac == "AA:BB:CC:DD:EE:FF"


def test_the_committed_mac_equals_the_mac_without_a_local_file(tmp_path: Path) -> None:
    board = load_local(tmp_path, None, TWO_BOARDS).boards["c3"]

    assert board.committed_mac == board.mac == "11:11:11:11:11:11"


def test_the_committed_mac_survives_a_local_override(tmp_path: Path) -> None:
    board = load_local(tmp_path, '[boards.c3]\nmac = "22:22:22:22:22:22"\n', TWO_BOARDS).boards[
        "c3"
    ]

    assert board.mac == "22:22:22:22:22:22"
    assert board.committed_mac == "11:11:11:11:11:11"


def test_a_local_only_mac_leaves_the_committed_mac_unset(tmp_path: Path) -> None:
    board = load_local(tmp_path, '[boards.s3]\nmac = "22:22:22:22:22:22"\n').boards["s3"]

    assert board.mac == "22:22:22:22:22:22"
    assert board.committed_mac is None


def test_the_committed_mac_is_unset_when_nothing_defines_one(tmp_path: Path) -> None:
    assert load_local(tmp_path, None).boards["s3"].committed_mac is None


def test_the_committed_baud_equals_the_baud_without_a_local_file(tmp_path: Path) -> None:
    board = load_local(tmp_path, None, BENCH + "baud = 57600\n").boards["s3"]

    assert board.committed_baud == board.baud == 57_600


def test_the_committed_baud_survives_a_local_override(tmp_path: Path) -> None:
    board = load_local(tmp_path, "[boards.s3]\nbaud = 9600\n", BENCH + "baud = 57600\n").boards[
        "s3"
    ]

    assert board.baud == 9600
    assert board.committed_baud == 57_600


def test_the_committed_baud_is_the_default_when_only_the_local_file_sets_one(
    tmp_path: Path,
) -> None:
    board = load_local(tmp_path, "[boards.s3]\nbaud = 9600\n").boards["s3"]

    assert board.baud == 9600
    assert board.committed_baud == 115_200


def test_the_committed_baud_is_the_default_when_nothing_sets_one(tmp_path: Path) -> None:
    board = load_local(tmp_path, None).boards["s3"]

    assert board.committed_baud == board.baud == 115_200


def test_a_committed_bench_toml_that_is_invalid_alone_still_names_bench_toml(
    tmp_path: Path,
) -> None:
    bench = BENCH.replace('chip = "esp32s3"', "chip = 5")

    with pytest.raises(ConfigError) as exc:
        load_local(tmp_path, '[boards.s3]\nmac = "aa:bb:cc:dd:ee:ff"\n', bench)

    assert "bench.local.toml" not in str(exc.value)
    assert "s3" in str(exc.value)


def test_a_committed_invalid_board_is_not_rescued_by_the_local_file(tmp_path: Path) -> None:
    bench = BENCH + 'usb_id = "0403:6001"\n'  # usb_id on a detected board

    with pytest.raises(ConfigError, match="usb_id") as exc:
        load_local(tmp_path, "[boards.s3]\nbaud = 9600\n", bench)

    assert "bench.local.toml" not in str(exc.value)


def test_a_committed_error_is_reported_before_a_local_one(tmp_path: Path) -> None:
    bench = BENCH + 'usb_id = "0403:6001"\n'  # usb_id on a detected board

    with pytest.raises(ConfigError, match="usb_id") as exc:
        load_local(tmp_path, "[boards.s3]\nchip = 'esp32c3'\n", bench)

    assert "bench.local.toml" not in str(exc.value)


def test_the_local_file_is_not_a_scenario(tmp_path: Path) -> None:
    cfg = load_local(tmp_path, "[boards.s3]\nbaud = 9600\n")

    assert [s.name for s in cfg.scenarios] == ["b3f"]


# -- hub steps: `power`, `power_off_s`, `data` ---------------------------------------------------


def hub_scenario(tmp_path: Path, *steps: str) -> BenchConfig:
    """Load a scenario whose steps are the given TOML bodies (one `[[step]]` each)."""
    text = 'examples = ["x"]\n' + "".join(f"\n[[step]]\n{body}\n" for body in steps)
    return load(write(tmp_path, {"bench.toml": BENCH, "s3/hub.toml": text}))


def hub_steps(tmp_path: Path, *steps: str) -> tuple[Step, ...]:
    return hub_scenario(tmp_path, *steps).scenarios[0].steps


def rejected(tmp_path: Path, *steps: str) -> str:
    with pytest.raises(ConfigError) as exc:
        hub_scenario(tmp_path, *steps)
    return str(exc.value)


BOOT = 'say = "boot"\nexpect = "boot:"\n'


def test_power_and_data_default_to_nothing(tmp_path: Path) -> None:
    (step,) = hub_steps(tmp_path, BOOT)

    assert (step.power, step.data, step.power_off_s) == (None, None, 2.0)


@pytest.mark.parametrize("power", ["cycle", "on"])
def test_a_power_step_that_expects_loads(tmp_path: Path, power: str) -> None:
    (step,) = hub_steps(tmp_path, f'say = "p"\npower = "{power}"\nexpect = "boot:"\n')

    assert step.power == power
    assert step.data is None


def test_a_data_on_step_that_expects_loads(tmp_path: Path) -> None:
    (step,) = hub_steps(tmp_path, 'say = "d"\ndata = "on"\nexpect = "boot:"\n')

    assert step.data == "on"
    assert step.power is None


@pytest.mark.parametrize(
    ("body", "power", "data"),
    [
        ('power = "off"\nduration = 5\n', "off", None),
        ('data = "off"\nduration = 5\n', None, "off"),
        ('power = "off"\nduration = 5\nattended = true\narm = false\n', "off", None),
    ],
)
def test_an_off_step_with_a_duration_loads(
    tmp_path: Path, body: str, power: str | None, data: str | None
) -> None:
    (step,) = hub_steps(tmp_path, 'say = "off"\n' + body)

    assert (step.power, step.data, step.duration) == (power, data, 5.0)


def test_power_off_s_is_read_and_may_be_an_integer(tmp_path: Path) -> None:
    half, three = hub_steps(
        tmp_path,
        'say = "a"\npower = "cycle"\npower_off_s = 0.5\nexpect = "x"\n',
        'say = "b"\npower = "cycle"\npower_off_s = 3\nexpect = "x"\n',
    )

    assert (half.power_off_s, three.power_off_s) == (0.5, 3.0)


def test_a_cycle_may_watch_for_a_duration(tmp_path: Path) -> None:
    (step,) = hub_steps(tmp_path, 'say = "c"\npower = "cycle"\nduration = 3\nreject = "PANIC"\n')

    assert (step.power, step.duration) == ("cycle", 3.0)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("power", '"reboot"'),
        ("power", '"CYCLE"'),
        ("power", "1"),
        ("power", "true"),
        ("power", '["on"]'),
        ("data", '"toggle"'),
        ("data", '"cycle"'),
        ("data", "true"),
        ("data", "0"),
    ],
)
def test_power_and_data_take_only_their_own_words(tmp_path: Path, key: str, value: str) -> None:
    msg = rejected(tmp_path, f'say = "s"\nexpect = "x"\n{key} = {value}\n')

    assert key in msg
    assert "step 1" in msg


@pytest.mark.parametrize("value", ["true", '"2"', "0", "0.0", "-1", "nan", "inf", "-inf"])
def test_power_off_s_must_be_a_positive_real_number(tmp_path: Path, value: str) -> None:
    msg = rejected(tmp_path, f'say = "c"\npower = "cycle"\npower_off_s = {value}\nexpect = "x"\n')

    assert "power_off_s" in msg
    assert "step 1" in msg


@pytest.mark.parametrize(
    "other",
    ['power = "on"\n', 'data = "on"\n', ""],
    ids=["power-on", "data-on", "no-power"],
)
def test_power_off_s_needs_power_cycle(tmp_path: Path, other: str) -> None:
    msg = rejected(tmp_path, f'say = "s"\nexpect = "x"\n{other}power_off_s = 1\n')

    assert "power_off_s" in msg


def test_power_off_s_is_refused_on_an_off_step(tmp_path: Path) -> None:
    msg = rejected(tmp_path, 'say = "s"\npower = "off"\nduration = 1\npower_off_s = 1\n')

    assert "power_off_s" in msg


def test_power_and_reset_cannot_be_combined(tmp_path: Path) -> None:
    msg = rejected(tmp_path, 'say = "s"\npower = "cycle"\nexpect = "x"\nreset = true\n')

    assert "power" in msg
    assert "reset" in msg
    assert "step 1" in msg


def test_power_and_data_cannot_be_combined(tmp_path: Path) -> None:
    msg = rejected(tmp_path, 'say = "s"\npower = "cycle"\ndata = "on"\nexpect = "x"\n')

    assert "power" in msg
    assert "data" in msg
    assert "step 1" in msg


@pytest.mark.parametrize("kind", ['power = "off"', 'data = "off"'])
def test_an_off_step_needs_a_duration(tmp_path: Path, kind: str) -> None:
    msg = rejected(tmp_path, f'say = "s"\n{kind}\nexpect = "x"\n')

    assert "step 1" in msg


@pytest.mark.parametrize("kind", ['power = "off"', 'data = "off"'])
@pytest.mark.parametrize(
    "extra",
    [
        'expect = "x"',
        'confirm = "ok?"',
        "reset = true",
        'probe = ["tail"]',
        'run = ["echo"]',
        'reject = "PANIC"',
        "settle = 1",
        'probe = ["tail"]\nserial_reject = "PANIC"',
    ],
    ids=["expect", "confirm", "reset", "probe", "run", "reject", "settle", "serial_reject"],
)
def test_an_off_step_takes_nothing_but_a_duration(tmp_path: Path, kind: str, extra: str) -> None:
    msg = rejected(tmp_path, f'say = "s"\n{kind}\nduration = 1\n{extra}\n')

    assert "step 1" in msg


def test_a_scenario_may_end_with_power_off(tmp_path: Path) -> None:
    steps = hub_steps(tmp_path, BOOT, 'say = "cut"\npower = "off"\nduration = 1\n')

    assert steps[-1].power == "off"


def test_a_scenario_may_end_with_data_off(tmp_path: Path) -> None:
    steps = hub_steps(tmp_path, BOOT, 'say = "cut"\ndata = "off"\nduration = 1\n')

    assert steps[-1].data == "off"


OFF_POWER = 'say = "cut"\npower = "off"\nduration = 1\n'
OFF_DATA = 'say = "cut"\ndata = "off"\nduration = 1\n'
BACK_POWER = 'say = "back"\npower = "on"\nexpect = "boot:"\n'
BACK_DATA = 'say = "back"\ndata = "on"\nexpect = "boot:"\n'
BACK_POWER_QUIET = 'say = "back"\npower = "on"\nduration = 1\n'
CYCLE = 'say = "cold"\npower = "cycle"\nexpect = "boot:"\n'
WATCH = 'say = "watch"\nduration = 1\nreject = "PANIC"\n'


@pytest.mark.parametrize(
    "steps",
    [
        (OFF_POWER, BACK_POWER, BOOT),
        (OFF_POWER, CYCLE, BOOT),
        (OFF_DATA, BACK_DATA, BOOT),
        (OFF_POWER, WATCH, BACK_POWER),
        (OFF_POWER, OFF_POWER, BACK_POWER, BOOT),
        (OFF_POWER, OFF_DATA, BACK_POWER_QUIET, BACK_DATA, BOOT),
        (BOOT, OFF_POWER, BACK_POWER, BOOT, OFF_DATA, BACK_DATA, BOOT),
    ],
    ids=["power", "cycle-lifts", "data", "watch-while-off", "twice", "both", "twice-apart"],
)
def test_an_expect_after_the_matching_on_loads(tmp_path: Path, steps: tuple[str, ...]) -> None:
    assert hub_steps(tmp_path, *steps)


@pytest.mark.parametrize(
    ("steps", "key"),
    [
        ((OFF_POWER, BOOT), "power"),
        ((OFF_DATA, BOOT), "data"),
        ((OFF_POWER, BACK_DATA, BOOT), "power"),  # data on does not bring the power back
        ((OFF_DATA, BACK_POWER, BOOT), "data"),  # power on does not bring the data back
        ((OFF_POWER, WATCH, BOOT), "power"),
        ((BOOT, OFF_POWER, BACK_POWER, OFF_DATA, BOOT), "data"),
        ((OFF_POWER, OFF_DATA, BACK_POWER, BACK_DATA, BOOT), "data"),  # power on leaves data cut
    ],
    ids=[
        "power",
        "data",
        "wrong-on-for-power",
        "wrong-on-for-data",
        "after-watch",
        "second-cut",
        "power-on-leaves-data-cut",
    ],
)
def test_an_expect_while_off_is_a_load_error(
    tmp_path: Path, steps: tuple[str, ...], key: str
) -> None:
    msg = rejected(tmp_path, *steps)

    assert key in msg
    assert "step" in msg


ATTENDED_BACK = 'say = "back"\npower = "on"\nexpect = "boot:"\nattended = true\n'
ATTENDED_OFF = 'say = "cut"\npower = "off"\nduration = 1\nattended = true\n'
ATTENDED_BOOT = 'say = "boot"\nexpect = "boot:"\nattended = true\n'


def test_the_unattended_run_that_drops_the_on_partner_is_a_load_error(tmp_path: Path) -> None:
    # The full run is fine (the "on" step is there), but `--unattended` skips it.
    msg = rejected(tmp_path, OFF_POWER, ATTENDED_BACK, BOOT)

    assert "power" in msg


def test_the_attended_run_that_drops_the_on_partner_is_a_load_error(tmp_path: Path) -> None:
    msg = rejected(tmp_path, ATTENDED_OFF, BACK_POWER, ATTENDED_BOOT)

    assert "power" in msg


def test_a_pair_that_survives_every_mode_loads(tmp_path: Path) -> None:
    assert hub_steps(tmp_path, ATTENDED_OFF, ATTENDED_BACK, ATTENDED_BOOT, BOOT)


def test_reset_false_on_an_off_step_is_no_reset(tmp_path: Path) -> None:
    (step,) = hub_steps(tmp_path, 'say = "cut"\npower = "off"\nduration = 1\nreset = false\n')

    assert (step.power, step.reset) == ("off", False)


def test_reset_may_go_with_data_on(tmp_path: Path) -> None:
    (step,) = hub_steps(tmp_path, 'say = "back"\ndata = "on"\nexpect = "boot:"\nreset = true\n')

    assert (step.data, step.reset) == ("on", True)


# -- the `current` step modifier ------------------------------------------------------------------


def current_step(table: str, extra: str = "") -> str:
    return f'say = "draw"\nduration = 3\n{extra}current = {table}\n'


def test_current_defaults_to_nothing(tmp_path: Path) -> None:
    (step,) = hub_steps(tmp_path, WATCH)

    assert step.current is None
    assert (step.hub_action, step.hub_switch) == (False, False)


@pytest.mark.parametrize(
    ("table", "bounds"),
    [
        ("{ min_ma = 60 }", CurrentBounds(min_ma=60.0)),
        ("{ max_ma = 120.5 }", CurrentBounds(max_ma=120.5)),
        ("{ peak_ma = 300 }", CurrentBounds(peak_ma=300.0)),
        ("{ min_ma = 30 }", CurrentBounds(min_ma=30.0)),  # the hub's floor itself
        (
            "{ min_ma = 60, max_ma = 120, peak_ma = 300 }",
            CurrentBounds(min_ma=60.0, max_ma=120.0, peak_ma=300.0),
        ),
        ("{ min_ma = 60, max_ma = 60 }", CurrentBounds(min_ma=60.0, max_ma=60.0)),
        ("{ min_ma = 60, peak_ma = 60 }", CurrentBounds(min_ma=60.0, peak_ma=60.0)),
        ("{ max_ma = 20, peak_ma = 20 }", CurrentBounds(max_ma=20.0, peak_ma=20.0)),
    ],
)
def test_current_bounds_are_read(tmp_path: Path, table: str, bounds: CurrentBounds) -> None:
    (step,) = hub_steps(tmp_path, current_step(table))

    assert step.current == bounds
    assert step.hub_action
    assert not step.hub_switch  # nothing is switched: the hub is only read


def test_a_current_step_needs_the_hub_but_switches_nothing(tmp_path: Path) -> None:
    sampled, cut, plain = hub_steps(
        tmp_path,
        current_step("{ min_ma = 60 }"),
        OFF_POWER,
        WATCH,
    )

    assert (sampled.hub_action, sampled.hub_switch) == (True, False)
    assert (cut.hub_action, cut.hub_switch) == (True, True)
    assert (plain.hub_action, plain.hub_switch) == (False, False)


@pytest.mark.parametrize(
    "extra",
    [
        'power = "off"\n',
        'power = "cycle"\n',
        'data = "off"\n',
        "reset = true\n",
        'run = ["echo"]\n',
        'probe = ["tail"]\n',
        "optional = true\n",
        "attended = true\n",
        'reject = "PANIC"\n',
    ],
    ids=[
        "power-off",
        "power-cycle",
        "data-off",
        "reset",
        "run",
        "probe",
        "optional",
        "attended",
        "reject",
    ],
)
def test_current_is_allowed_with_the_other_duration_modifiers(tmp_path: Path, extra: str) -> None:
    steps = hub_steps(tmp_path, current_step("{ min_ma = 60 }", extra))

    assert steps[0].current == CurrentBounds(min_ma=60.0)


def test_current_may_sit_on_a_data_off_step_and_keep_its_switch(tmp_path: Path) -> None:
    (step,) = hub_steps(tmp_path, current_step("{ max_ma = 50 }", 'data = "off"\n'))

    assert step.data == "off"
    assert step.hub_switch


@pytest.mark.parametrize(
    "table",
    ["{ min_ma = 29 }", "{ min_ma = 29.9 }", "{ min_ma = 1 }"],
)
def test_a_min_below_the_hub_floor_is_refused(tmp_path: Path, table: str) -> None:
    msg = rejected(tmp_path, current_step(table))

    assert "step 1" in msg
    assert "current" in msg
    assert "30 mA" in msg


@pytest.mark.parametrize(
    "table",
    [
        "{ min_ma = true }",
        "{ max_ma = false }",
        '{ max_ma = "100" }',
        "{ peak_ma = [1] }",
        "{ max_ma = nan }",
        "{ max_ma = inf }",
        "{ peak_ma = -inf }",
        "{ max_ma = 0 }",
        "{ peak_ma = -5 }",
        "{ min_ma = -40 }",
        "{ min_ma = 0 }",
    ],
    ids=[
        "min-bool",
        "max-bool",
        "max-string",
        "peak-list",
        "nan",
        "inf",
        "minus-inf",
        "max-zero",
        "peak-negative",
        "min-negative",
        "min-zero",
    ],
)
def test_a_bound_must_be_a_positive_finite_number(tmp_path: Path, table: str) -> None:
    msg = rejected(tmp_path, current_step(table))

    assert "step 1" in msg
    assert "current" in msg or "_ma" in msg


def test_max_above_peak_could_never_trigger_the_peak(tmp_path: Path) -> None:
    msg = rejected(tmp_path, current_step("{ max_ma = 200, peak_ma = 100 }"))

    assert "step 1" in msg
    assert "peak" in msg


@pytest.mark.parametrize(
    "table",
    ["{ min_ma = 100, max_ma = 50 }", "{ min_ma = 100, peak_ma = 50 }"],
)
def test_min_must_not_exceed_max_or_peak(tmp_path: Path, table: str) -> None:
    msg = rejected(tmp_path, current_step(table))

    assert "step 1" in msg
    assert "min_ma" in msg


@pytest.mark.parametrize(
    "table",
    ["{}", "{ avg_ma = 60 }", "{ min_ma = 60, mean_ma = 70 }", '"60"', "60", "[60]"],
    ids=["empty", "unknown-key", "known-and-unknown", "string", "number", "list"],
)
def test_current_must_be_a_table_with_known_keys_and_something_in_it(
    tmp_path: Path, table: str
) -> None:
    msg = rejected(tmp_path, current_step(table))

    assert "step 1" in msg
    assert "current" in msg


@pytest.mark.parametrize(
    "body",
    [
        'say = "s"\nexpect = "x"\ncurrent = { min_ma = 60 }\n',
        'say = "s"\nconfirm = "ok?"\ncurrent = { min_ma = 60 }\n',
    ],
    ids=["expect", "confirm"],
)
def test_current_needs_a_duration(tmp_path: Path, body: str) -> None:
    msg = rejected(tmp_path, body)

    assert "step 1" in msg
    assert "current" in msg
    assert "duration" in msg


# -- `{port}` while the board has no port ---------------------------------------------------------

HOOK_PORT = 'say = "hook"\nrun = ["hook", "{port}"]\nduration = 1\n'
PROBE_PORT = 'say = "probe"\nprobe = ["tail", "{port}"]\nduration = 1\n'
HOOK_PLAIN = 'say = "hook"\nrun = ["hook", "now"]\nduration = 1\n'
PROBE_PLAIN = 'say = "probe"\nprobe = ["tail"]\nduration = 1\n'


@pytest.mark.parametrize("action", [HOOK_PORT, PROBE_PORT], ids=["run", "probe"])
@pytest.mark.parametrize(
    ("steps", "key"),
    [
        ((OFF_POWER, "{}", BACK_POWER_QUIET), "power"),
        ((OFF_DATA, "{}", BACK_DATA), "data"),
        ((OFF_POWER, WATCH, "{}", BACK_POWER_QUIET), "power"),
        ((BOOT, OFF_POWER, BACK_POWER, OFF_DATA, "{}", BACK_DATA), "data"),
    ],
    ids=["power", "data", "after-watch", "second-cut"],
)
def test_a_port_placeholder_while_the_board_is_cut_is_a_load_error(
    tmp_path: Path, action: str, steps: tuple[str, ...], key: str
) -> None:
    msg = rejected(tmp_path, *(action if s == "{}" else s for s in steps))

    assert "{port}" in msg
    assert key in msg
    assert "step" in msg


@pytest.mark.parametrize("action", [HOOK_PORT, PROBE_PORT], ids=["run", "probe"])
def test_a_port_placeholder_in_one_mode_only_is_still_a_load_error(
    tmp_path: Path, action: str
) -> None:
    # the "on" partner is attended: an `--unattended` run drops it and keeps the hook
    msg = rejected(tmp_path, OFF_POWER, action, ATTENDED_BACK)

    assert "{port}" in msg


@pytest.mark.parametrize("plain", [HOOK_PLAIN, PROBE_PLAIN], ids=["run", "probe"])
def test_a_command_without_a_port_placeholder_may_run_while_the_board_is_cut(
    tmp_path: Path, plain: str
) -> None:
    assert hub_steps(tmp_path, OFF_POWER, plain, BACK_POWER_QUIET)
    assert hub_steps(tmp_path, OFF_DATA, plain, BACK_DATA)


@pytest.mark.parametrize("action", [HOOK_PORT, PROBE_PORT], ids=["run", "probe"])
@pytest.mark.parametrize(
    "steps",
    [
        (OFF_POWER, BACK_POWER_QUIET, "{}"),
        (OFF_DATA, BACK_DATA, "{}"),
        ("{}", OFF_POWER, BACK_POWER_QUIET),
        (OFF_POWER, CYCLE, "{}"),
    ],
    ids=["after-power-on", "after-data-on", "before-the-cut", "after-cycle"],
)
def test_a_port_placeholder_outside_the_cut_loads(
    tmp_path: Path, action: str, steps: tuple[str, ...]
) -> None:
    assert hub_steps(tmp_path, *(action if s == "{}" else s for s in steps))
