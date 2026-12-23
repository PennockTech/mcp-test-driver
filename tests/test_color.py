# Copyright 2026 Phil Pennock — see LICENSE file.

"""Tests for ANSI color helpers."""

import io

from mcp_test_driver.color import _colour


class TestColour:
    """Tests for the _colour function and TTY detection."""

    def test_non_tty_returns_plain(self) -> None:
        stream = io.StringIO()
        assert _colour("31", "hello", stream) == "hello"

    def test_tty_returns_escaped(self) -> None:
        """Simulate a TTY stream."""

        class FakeTTY(io.StringIO):
            def isatty(self) -> bool:
                return True

        stream = FakeTTY()
        result = _colour("31", "hello", stream)
        assert result == "\033[31mhello\033[0m"

    def test_empty_string(self) -> None:
        class FakeTTY(io.StringIO):
            def isatty(self) -> bool:
                return True

        assert _colour("1", "", FakeTTY()) == "\033[1m\033[0m"

    def test_code_preserved(self) -> None:
        class FakeTTY(io.StringIO):
            def isatty(self) -> bool:
                return True

        result = _colour("36", "test", FakeTTY())
        assert "\033[36m" in result


class TestColourJson:
    def test_plain_without_a_terminal(self) -> None:
        from mcp_test_driver.color import colour_json

        assert colour_json('{"a": 1}') == '{"a": 1}'

    def test_keys_strings_numbers_and_literals(self, monkeypatch) -> None:  # noqa: ANN001
        import sys

        from mcp_test_driver.color import colour_json

        monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
        text = '{\n  "k\\"ey": ["v 1", -2.5e3, true, null]\n}'
        painted = colour_json(text)
        assert '\033[34;1m"k\\"ey"\033[0m:' in painted
        assert '\033[32m"v 1"\033[0m' in painted  # the 1 inside the string is not a number
        assert "\033[36m-2.5e3\033[0m" in painted and "\033[35mnull\033[0m" in painted
        import re

        assert re.sub(r"\033\[[0-9;]*m", "", painted) == text
