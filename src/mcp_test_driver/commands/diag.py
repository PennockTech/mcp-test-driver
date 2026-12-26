# Copyright 2026 Phil Pennock — see LICENSE file.

"""Diagnostics builtins: the connection report and findings."""

from __future__ import annotations

import re

from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from ..color import bold, dim, green, red, yellow
from ..diagnostics import finding_line
from ..messages import JsonObject, as_obj
from ..render import human_size, render_block, render_resource_contents, render_response
from ..results import MANIFEST, Block, blocks_of, manifest, zip_of
from ..sanitize import safe_json, sanitize
from ..values import Result as StoredResult
from ..values import cut, is_ref, resolve, results_listing, value_of
from ..pipes import as_json, as_text
from . import Args, Command, CommandError, ListCommand, Param, ViewCommand
from .saving import UNTRUSTED_MANY, Payload, SaveCommand, Tree, TreeFile, server_provenance

if TYPE_CHECKING:
    from ..repl import Repl


class Info(ViewCommand[JsonObject], name="/info", alias="/i", group="server", also="instructions version",
           summary="Show the connection report: protocol, server, capabilities, findings"):
    own_usage = "show the report"

    def provide(self, repl: Repl, a: Args) -> JsonObject:
        from ..report import report

        return report(repl.session, repl.cache, repl.server_card)

    def render(self, repl: Repl, data: JsonObject) -> None:
        from ..report import render_report

        render_report(data)
        repl.session.findings.take_unshown()  # all shown now: not again before the prompt


class InfoInstructions(ViewCommand[str], parent=Info, name="instructions",
                       summary="the server's instructions in full, as its handshake sent them; pipeable"):
    empty = "The server sent no instructions."

    def provide(self, repl: Repl, a: Args) -> str:
        return repl.session.state.instructions or ""

    def render(self, repl: Repl, data: str) -> None:
        print(sanitize(data).rstrip("\n"))

    def pipe_data(self, repl: Repl, a: Args) -> bytes:
        if not (text := self.provide(repl, a)):
            raise CommandError(self.empty)
        return as_text(text)  # the text itself, as $0.instructions:text sends it


class Features(ViewCommand[list[JsonObject]], name="/features", group="server",
               summary="What the server offers, one line each, and the commands to explore it"):
    def provide(self, repl: Repl, a: Args) -> list[JsonObject]:
        from ..features import facilities

        return [asdict(f) for f in facilities(repl.session, repl.cache.lists, repl.server_card)]

    def render(self, repl: Repl, data: list[JsonObject]) -> None:
        for f in data:
            status = f["status"]
            mark = green(status) if status == "yes" else (yellow(status) if status == "?" else dim(status))
            # Pad before colouring: escape codes would throw the columns out.
            print(f"  {f['name']:<13}{mark}{' ' * (5 - len(status))}{f['detail']:<28} {dim(f['commands'])}")
        print(dim("  Declared by the server or seen in its lists; \"no\" never stops you trying a command."))


class Findings(ListCommand, name="/findings", alias="/f", group="checks", also="problem error warning",
               summary="List conformance findings so far"):
    own_usage = "list them"
    empty = "No findings."

    def provide(self, repl: Repl, a: Args) -> list[JsonObject]:
        return [f.as_dict() for f in repl.session.findings]

    def render(self, repl: Repl, data: list[JsonObject]) -> None:
        super().render(repl, data)
        repl.session.findings.take_unshown()  # all shown now: not again before the prompt

    def lines(self, item: JsonObject) -> list[str]:
        return [finding_line(item)]


class FindingsClear(Command, parent=Findings, name="clear", summary="forget them"):
    def run(self, repl: Repl, a: Args) -> None:
        repl.session.findings.clear()
        print(dim("Findings cleared."))


# Every /result form takes an optional result first: $3, $-1, $, or a variable set to a result.
RESULT_REF = Param("ref", optional=True, only=is_ref, shown="[$ref]")


class Result(ViewCommand[JsonObject | None], name="/result", hidden_alias=("/last",), group="results",
             also="response answer output previous earlier",
             summary="Show the last response (or result $ref) as raw JSON, list results, or show and save its parts"):
    own_usage = "the last response as raw JSON"
    empty = "No response yet."
    params = (RESULT_REF,)

    def provide(self, repl: Repl, a: Args) -> JsonObject | None:
        return _response(repl, a)

    def render(self, repl: Repl, data: JsonObject | None) -> None:
        print(safe_json(data))

    def pipe_data(self, repl: Repl, a: Args) -> bytes:
        return as_json(_needed(_response(repl, a)))


def _needed(response: JsonObject | None) -> JsonObject:
    if response is None:
        raise CommandError("No response yet.")
    return response


def _response(repl: Repl, a: Args) -> JsonObject | None:
    """The response a /result command is about: the result named, else the last one."""
    ref = a.opt_text("ref")
    if ref is None:
        return repl.last_response
    node = resolve(repl, ref)
    if not isinstance(node, StoredResult):
        raise CommandError(f"{sanitize(ref)} is a value inside a result, not a result: "
                           "name one as $3, $-1 or $ (/var to see variables).")
    return node.response


def _blocks(repl: Repl, a: Args) -> list[Block]:
    response = _response(repl, a)
    return blocks_of(response.get("result")) if response is not None else []


class ResultList(ListCommand, parent=Result, name="list", hidden_top_alias=("/results",),
                 also="all so far previous earlier history",
                 summary="every result kept so far: its number, the call it answered, its shape"):
    empty = "No results yet."

    def provide(self, repl: Repl, a: Args) -> list[JsonObject]:
        return results_listing(repl)

    def render(self, repl: Repl, data: list[JsonObject]) -> None:
        super().render(repl, data)
        if data and data[0]["number"] > 1:
            print(dim(f"  Results before ${data[0]['number']} have gone with the trace history (/trace keep)."))

    def lines(self, item: JsonObject) -> list[str]:
        import shutil

        head = f"  ${item['number']:<4}" + (f" {sanitize(item['call'])}" if item["call"] else "")
        room = shutil.get_terminal_size((160, 24)).columns - len(head) - 2
        return [f"{bold(head)}  {dim(cut(item['summary'], max(room, 20)))}"]


class ResultBlocks(ListCommand, parent=Result, name="blocks",
                   summary="its content blocks, numbered from 0, with the path to each and the file name it gets"):
    params = (RESULT_REF,)

    def provide(self, repl: Repl, a: Args) -> list[JsonObject]:
        last = repl.values.results.last
        base = a.opt_text("ref") or (f"${last}" if last else "$")
        return [{"number": b.number, "kind": b.kind, "mimeType": b.mime, "uri": b.uri, "file": b.file,
                 "size": len(b.data) if b.data is not None else None, "note": b.note,
                 "path": f"{base}:raw.result.{b.path}" if b.path else ""} for b in _blocks(repl, a)]

    def render(self, repl: Repl, data: list[JsonObject]) -> None:
        if not data:
            print(dim("No response yet." if repl.last_response is None else "The last response has no content blocks."))
        super().render(repl, data)

    def lines(self, item: JsonObject) -> list[str]:
        line = f"  {item['number']:3d}  {bold(sanitize(item['kind']))}"
        if item["mimeType"]:
            line += f"  {dim('[' + sanitize(item['mimeType']) + ']')}"
        line += f"  {human_size(item['size'])}" if item["size"] is not None else f"  {yellow(item['note'])}"
        if item["uri"]:
            line += f"  {sanitize(item['uri'])}"
        if item["file"]:
            line += dim(f"  → {sanitize(item['file'])}")
        if item["path"]:
            line += dim(f"  {sanitize(item['path'])}")
        return [line]


class ResultShow(Command, parent=Result, name="show",
                 summary="show the response again as it was first shown, or only block n"):
    params = (RESULT_REF, Param("n", optional=True))

    def run(self, repl: Repl, a: Args) -> None:
        response = _response(repl, a)
        if response is None:
            print(dim("No response yet."))
            return
        _show(response, _blocks(repl, a), a.opt_text("n"))

    def pipe_data(self, repl: Repl, a: Args) -> bytes:
        """The value, as JSON; with n, block n's octets (text as UTF-8, data decoded)."""
        response = _needed(_response(repl, a))
        n = a.opt_text("n")
        if n is None:
            return as_json(value_of(response, repl.values.results.mode))
        blocks = _blocks(repl, a)
        b = _block(blocks, n)
        if b.data is None:
            raise CommandError(f"Block {b.number} has no content to send: {b.note}.")
        return b.data


class ResultSave(SaveCommand, parent=Result, name="save",
                 summary="write block n (text as UTF-8, data decoded); all:dir writes every block, and "
                         "manifest.json, into a new directory; all:zip the same, as a zip file"):
    params = (RESULT_REF, Param("what", shown="<n|all:dir|all:zip>"), Param("path"))

    def fetch(self, repl: Repl, a: Args) -> Payload | Tree:
        blocks = _blocks(repl, a)
        if not blocks:
            raise CommandError("The last response has no content to save.")
        what = a.text("what")
        if what == "all:dir":
            files = [TreeFile((b.file,), b.data) for b in blocks if b.data is not None]
            files.append(TreeFile((MANIFEST,), manifest(blocks)))
            return Tree(files, len(files), server_provenance(repl))
        if what == "all:zip":
            n = sum(b.data is not None for b in blocks)
            return Payload(zip_of(blocks), server_provenance(repl), f"{n} block{'' if n == 1 else 's'} and {MANIFEST}, zipped,",
                           advice=UNTRUSTED_MANY)
        b = _block(blocks, what)
        if b.data is None:
            raise CommandError(f"Block {b.number} has nothing to save: {b.note}.")
        return Payload(b.data, server_provenance(repl), f"block {b.number}")


def _block(blocks: list[Block], n: str) -> Block:
    """Block n, counting from 0; a negative n counts back from the last (-1)."""
    if re.fullmatch(r"-?[0-9]+", n) and -len(blocks) <= int(n) < len(blocks):
        return blocks[int(n)]
    where = f"blocks 0 to {len(blocks) - 1}" if blocks else "no blocks"
    raise CommandError(f"No block {sanitize(n)!r}: the response has {where} (/result blocks).")


def _show(response: dict[str, Any], blocks: list[Block], n: str | None) -> None:
    if n is None:
        render_response(response)
        return
    b = _block(blocks, n)
    if b.kind == "structured":
        print(safe_json(b.raw))
    elif b.kind == "resource" and isinstance(b.raw, dict) and "type" not in b.raw:
        render_resource_contents(b.raw)  # from a read's contents, not wrapped in a block
    else:
        render_block(b.raw, is_error=as_obj(response.get("result")).get("isError") is True)


_OUTCOME_COLOURS = {"pass": green, "supported": green, "fail": red, "error": red, "warn": yellow}


def print_results(results: list[Any]) -> None:
    for r in results:
        colour = _OUTCOME_COLOURS.get(str(r.outcome), dim)
        detail = f"  {dim(sanitize(r.detail))}" if r.detail else ""
        print(f"  {colour(f'{r.outcome:<11}')} {r.title}{detail}")


class Probe(Command, name="/probe", group="checks",
            summary="Probe which features the server actually supports, whatever it claims"):
    own_usage = "probe methods and transport features"

    def run(self, repl: Repl, a: Args) -> None:
        from .. import probe

        results = probe.run(probe.PROBES, probe.context(repl.session, repl.cache))
        repl.last_probe = results
        print_results(results)


class ProbeVersions(Command, parent=Probe, name="versions",
                    summary="reconnect offering each known revision (restarts stdio servers)"):
    def run(self, repl: Repl, a: Args) -> None:
        from .. import probe

        for offered, outcome in probe.probe_versions(repl.session):
            print(f"  {bold(offered)}  {sanitize(outcome)}")
        repl.cache.fetch_advertised(repl.session)


class Matrix(Command, name="/matrix", group="checks",
             summary="Claimed vs observed support for probed features (runs /probe if needed)"):
    def run(self, repl: Repl, a: Args) -> None:
        from .. import probe

        if not repl.last_probe:
            repl.last_probe = probe.run(probe.PROBES, probe.context(repl.session, repl.cache))
        print(f"  {bold('feature'):<44} {bold('from'):<20} {bold('claimed'):<16} {bold('observed')}")
        for title, intro, claimed, observed in probe.matrix_rows(repl.last_probe):
            mark = green(observed) if observed == claimed else yellow(observed)
            print(f"  {title:<36} {intro:<12} {claimed:<8} {mark}")


class Check(Command, name="/check", group="checks", also="test",
            summary="Run the conformance checks (error handling, headers, lists, caching)"):
    def run(self, repl: Repl, a: Args) -> None:
        from .. import probe

        print_results(probe.run(probe.CHECKS, probe.context(repl.session, repl.cache)))
