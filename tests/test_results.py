# Copyright 2026 Phil Pennock — see LICENSE file.

"""Tests for splitting a result into saveable blocks and naming them."""

import base64
import io
import json
import zipfile

import pytest

from mcp_test_driver.results import MANIFEST, blocks_of, good_name, manifest, zip_of

PNG = b"\x89PNG\r\n\x1a\n"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


class TestBlocks:
    def test_tool_result(self) -> None:
        blocks = blocks_of({
            "content": [
                {"type": "text", "text": "héllo"},
                {"type": "image", "mimeType": "image/png", "data": _b64(PNG)},
                {"type": "audio", "mimeType": "audio/wav", "data": "not base64!"},
                {"type": "resource", "resource": {"uri": "ui://app/page.html", "mimeType": "text/html", "text": "<p>"}},
                {"type": "resource", "resource": {"uri": "file:///d/style.css", "blob": _b64(b"p{}")}},
                {"type": "resource_link", "uri": "file:///x", "name": "x"},
            ],
            "structuredContent": {"n": 1},
        })
        assert [b.kind for b in blocks] == ["text", "image", "audio", "resource", "resource", "resource_link",
                                            "structured"]
        assert blocks[0].data == "héllo".encode() and blocks[1].data == PNG
        assert blocks[2].data is None and blocks[2].note == "not valid base64"
        assert blocks[4].data == b"p{}" and blocks[5].data is None
        assert json.loads(blocks[6].data or b"") == {"n": 1}
        assert [b.file for b in blocks] == ["01-text.txt", "02-image.png", "", "page.html", "style.css", "",
                                            "07-structured.json"]

    def test_prompt_and_read(self) -> None:
        prompt = blocks_of({"messages": [{"role": "user", "content": {"type": "text", "text": "a"}},
                                         {"role": "user", "content": [{"type": "text", "text": "b"}]}]})
        assert [b.data for b in prompt] == [b"a", b"b"]
        read = blocks_of({"contents": [{"uri": "file:///a.txt", "text": "a"}]})
        assert read[0].kind == "resource" and read[0].file == "a.txt"
        assert blocks_of({"contents": [{"uri": "x"}]})[0].note == "neither text nor blob"
        assert blocks_of(None) == [] and blocks_of({"isError": True}) == []

    @pytest.mark.parametrize("name", ["a.txt", "Style-2.min.css", "x_y+z", "9"])
    def test_good_names(self, name: str) -> None:
        assert good_name(name)

    @pytest.mark.parametrize("name", ["", ".hidden", "..", "a b", "a/b", "a\\b", "café", "x.", "-rf",
                                      "CON", "nul.txt", "com1", "manifest.json", "MANIFEST.JSON", "a" * 129])
    def test_bad_names(self, name: str) -> None:
        assert not good_name(name)

    def test_unsafe_or_clashing_names_fall_back(self) -> None:
        def res(uri: str) -> dict:
            return {"type": "resource", "resource": {"uri": uri, "text": "t"}}

        blocks = blocks_of({"content": [res("file:///a/x.txt"), res("file:///b/X.TXT"), res("file:///..%2Fevil"),
                                        res("file:///dir/"), res("file:///p/06-text.txt"),
                                        {"type": "text", "text": "t"}]})
        # A clash without case, or a name that decodes to a separator, gets our own name.
        assert [b.file for b in blocks] == ["x.txt", "02-resource.bin", "03-resource.bin", "dir",
                                            "06-text.txt", "06-06-text.txt"]
        blocks = blocks_of({"content": [res("file:///p/01-text.txt"), {"type": "text", "text": "t"},
                                        {"type": "text", "text": "u"}]})
        assert [b.file for b in blocks] == ["01-text.txt", "02-text.txt", "03-text.txt"]
        blocks = blocks_of({"content": [{"type": "text", "text": "t"}, res("file:///p/01-text.txt")]})
        assert [b.file for b in blocks] == ["01-text.txt", "02-resource.bin"]

    def test_manifest_and_zip(self) -> None:
        blocks = blocks_of({"content": [{"type": "text", "text": "a", "annotations": {"audience": ["user"]}},
                                        {"type": "resource_link", "uri": "file:///x"}]})
        rows = json.loads(manifest(blocks))
        assert rows[0] == {"n": 1, "type": "text", "file": "01-text.txt", "size": 1,
                           "annotations": {"audience": ["user"]}}
        assert rows[1]["uri"] == "file:///x" and "file" not in rows[1] and rows[1]["note"]
        with zipfile.ZipFile(io.BytesIO(zip_of(blocks))) as z:
            assert sorted(z.namelist()) == ["01-text.txt", MANIFEST]
            assert z.read("01-text.txt") == b"a"
