"""The README's pinned release tag follows the package version."""

import re
from pathlib import Path

from rustyfarian_bench import __version__

README = Path(__file__).resolve().parent.parent / "README.md"


def test_readme_pins_the_current_release() -> None:
    pins = re.findall(r"rustyfarian-bench@(v\d+\.\d+\.\d+)", README.read_text(encoding="utf-8"))
    assert pins, "the README no longer shows a pinned install"
    assert set(pins) == {f"v{__version__}"}
