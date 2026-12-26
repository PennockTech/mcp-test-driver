# Copyright 2026 Phil Pennock — see LICENSE file.

"""Tests for the trace history ring: numbering, lookup and the memory bound."""

from __future__ import annotations

import json

import pytest

from mcp_test_driver.tracelog import Comment, Message, TraceHistory, Unavailable, parse_size, serialize
from tests.test_repl import ReplFactory, make_repl  # noqa: F401  (fixture)


def msg(n: int, pad: int = 0) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": n, "result": {"pad": "x" * pad}}


class TestRecording:
    def test_numbers_and_negative_lookup(self) -> None:
        h = TraceHistory()
        for i in range(3):  # numbered from 0, as every number is (decision 0024)
            h.record(">>>", msg(i))
        assert h.get(1).number == 1 and h.get(-1).number == 2 and h.get(-3).number == 0
        assert json.loads(h.get(-1).data or b"") == msg(2) and json.loads(h.get(0).data or b"") == msg(0)
        for bad in (3, -4):
            with pytest.raises(Unavailable):
                h.get(bad)

    def test_compact_utf8_and_lone_surrogate(self) -> None:
        assert serialize({"a": "é"}) == '{"a":"é"}'.encode()
        assert serialize({"a": "\ud800"}) == b'{"a":"\\ud800"}'  # still valid JSON

    def test_comments_kept_between_messages(self) -> None:
        h = TraceHistory()
        h.comment("/tools")
        h.record(">>>", msg(1))
        h.record("<<<", msg(1))
        h.comment("/help")
        h.comment("echo text=hi")
        h.record(">>>", msg(2))
        kinds = [i.text if isinstance(i, Comment) else i.number for i in h.entries()]
        assert kinds == ["/tools", 0, 1, "/help", "echo text=hi", 2]
        assert [i.text if isinstance(i, Comment) else i.number for i in h.entries(1)] == ["/help", "echo text=hi", 2]
        assert len(h.entries(10)) == 6

    def test_off_records_nothing(self) -> None:
        h = TraceHistory(count=0)
        h.record(">>>", msg(1))
        h.comment("x")
        assert h.entries() == [] and h.last == -1


class TestBound:
    def test_count_cap_drops_oldest(self) -> None:
        h = TraceHistory(count=3)
        for i in range(5):
            h.record(">>>", msg(i))
        assert h.first() == 2
        with pytest.raises(Unavailable, match="oldest kept is 2"):
            h.get(0)

    def test_one_large_message_does_not_push_out_small_ones(self) -> None:
        h = TraceHistory(size=100_000)  # large means 1000 octets or more
        for i in range(100):
            h.record("<<<", msg(i, 900))
        h.record("<<<", msg(100, 80_000))
        assert h.first() == 0 and h.get(100).data is not None  # all 100 small ones survive

    def test_only_newest_large_kept_whole(self) -> None:
        h = TraceHistory(size=100_000)
        h.record("<<<", msg(0, 5000))
        h.record("<<<", msg(1, 10))
        h.record("<<<", msg(2, 6000))
        old = h.get(0)
        assert old.data is None and old.size > 5000 and old.preview.startswith(b'{"jsonrpc"')
        assert h.get(2).data is not None and h.get(1).data is not None

    def test_small_messages_share_the_budget(self) -> None:
        h = TraceHistory(size=10_000)  # large is 100 octets or more
        for i in range(400):
            h.record("<<<", {"i": i})
        kept = [i for i in h.entries() if isinstance(i, Message)]
        assert sum(m.size for m in kept) <= 10_000 and kept[-1].number == 399

    def test_shrinking_reclassifies(self) -> None:
        h = TraceHistory(size=1_000_000)
        h.record("<<<", msg(1, 5000))
        h.record("<<<", msg(2, 6000))
        h.configure(size=100_000)  # both are large now; only the newer stays whole
        assert h.get(0).data is None and h.get(1).data is not None
        h.configure(count=0)
        assert not h.enabled and h.entries() == []


@pytest.mark.parametrize(("text", "octets"), [("65536", 65536), ("512k", 512 * 1024), ("64M", 64 << 20),
                                              ("1GiB", 1 << 30), ("2 mb", 2 << 20)])
def test_parse_size(text: str, octets: int) -> None:
    assert parse_size(text) == octets


def test_parse_size_rejects() -> None:
    with pytest.raises(ValueError):
        parse_size("lots")


def test_list_shows_stub_and_sanitizes(make_repl: ReplFactory,  # noqa: F811
                                       capsys: pytest.CaptureFixture[str]) -> None:
    from mcp_test_driver.commands import Args
    from mcp_test_driver.commands.trace_history import TraceList
    from mcp_test_driver.tracelog import HISTORY

    r = make_repl()
    capsys.readouterr()
    HISTORY.clear()
    HISTORY.configure(size=100_000)
    HISTORY.record("<<<", msg(1, 5000))
    HISTORY.record("<<<", msg(2, 6000))
    HISTORY.comment("evil \x1b[31m\u202e typed")
    data = TraceList().provide(r, Args({}))
    assert data is not None and [e.get("whole") for e in data["entries"]] == [False, True, None]
    assert json.loads(data["entries"][1]["text"]) == msg(2, 6000)  # whole, whatever width it is printed at
    r.handle_line("/trace list -w 80")
    out = capsys.readouterr().out.splitlines()
    assert out[0].endswith("…[dropped, 4.9 KiB]") and len(out[0]) == 80
    assert len(out[1]) == 80 and "dropped" not in out[1]
    assert out[2] == "# evil  typed"  # escape sequence and bidi override removed
    r.handle_line("/trace show 0")
    shown = capsys.readouterr().out
    assert shown.startswith("0 <<< ")  # the preview is still shown
    assert "only the newest message of 1000 octets or more" in shown and r.failures == 1
