"""The README's pinned release tag follows the package version.

A release version must be pinned exactly. Between releases the version is a `.devN` of the next
release (so `pi-provision-dev` can install it), and the README keeps pinning the last release,
which must lie below that next release.
"""

import re
from pathlib import Path

from rustyfarian_bench import __version__

README = Path(__file__).resolve().parent.parent / "README.md"
_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)(\.dev\d+)?")


def _release(text: str) -> tuple[tuple[int, int, int], bool]:
    """The X.Y.Z part of a version and whether it is a `.devN`."""
    m = _VERSION.fullmatch(text)
    assert m, f"unexpected version format: {text}"
    return (int(m[1]), int(m[2]), int(m[3])), m[4] is not None


def test_readme_pins_the_current_release() -> None:
    text = README.read_text(encoding="utf-8")
    pins = set(re.findall(r"rustyfarian-bench@v(\d+\.\d+\.\d+)", text))
    assert pins, "the README no longer shows a pinned install"
    assert len(pins) == 1, f"the README pins several tags: {sorted(pins)}"
    pinned, _ = _release(pins.pop())
    target, dev = _release(__version__)
    if dev:
        assert pinned < target, f"v{__version__} is a dev of {target}; the README pins {pinned}"
    else:
        assert pinned == target, f"release v{__version__}, but the README pins {pinned}"


def test_release_parses_dev_and_release_versions() -> None:
    assert _release("0.9.1.dev0") == ((0, 9, 1), True)
    assert _release("0.9.0") == ((0, 9, 0), False)
