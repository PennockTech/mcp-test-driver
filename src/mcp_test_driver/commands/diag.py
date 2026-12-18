# Copyright 2026 Phil Pennock — see LICENSE file.

"""Diagnostics builtins: the connection report and findings."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..color import bold, dim, green, red, yellow
from ..messages import as_obj
from ..provenance import Provenance, save_new_file
from ..render import human_size, render_block, render_resource_contents, render_response
from ..results import MANIFEST, Block, blocks_of, manifest, zip_of
from ..sanitize import safe_json, sanitize
from ..skillfiles import open_tree
from . import FORCE, Args, Command, CommandError, Param
from .saving import save_to_file

if TYPE_CHECKING:
    from ..repl import Repl


class Info(Command, name="/info", alias="/i", group="Diagnostics",
           summary="Show the connection report: protocol, server, capabilities, findings"):
    def run(self, repl: Repl, a: Args) -> None:
        from ..report import print_report

        print_report(repl.session, repl.cache, all_findings=True)


class Features(Command, name="/features", group="Diagnostics",
               summary="What the server offers, one line each, and the commands to explore it"):
    def run(self, repl: Repl, a: Args) -> None:
        from ..features import facilities

        for f in facilities(repl.session, repl.cache.lists, repl.server_card):
            mark = green(f.status) if f.status == "yes" else (yellow(f.status) if f.status == "?" else dim(f.status))
            # Pad before colouring: escape codes would throw the columns out.
            print(f"  {f.name:<13}{mark}{' ' * (5 - len(f.status))}{f.detail:<28} {dim(f.commands)}")
        print(dim("  Declared by the server or seen in its lists; \"no\" never stops you trying a command."))


class Findings(Command, name="/findings", alias="/f", group="Diagnostics",
               summary="List conformance findings so far"):
    own_usage = "list them"

    def run(self, repl: Repl, a: Args) -> None:
        from ..diagnostics import print_findings

        if not repl.session.findings:
            print(dim("No findings."))
            return
        print_findings(list(repl.session.findings))
        repl.session.findings.take_unshown()


class FindingsClear(Command, parent=Findings, name="clear", summary="forget them"):
    def run(self, repl: Repl, a: Args) -> None:
        repl.session.findings.clear()
        print(dim("Findings cleared."))


class Result(Command, name="/result", hidden_alias=("/last",), group="Diagnostics",
             summary="Show the last response as raw JSON, list its parts, or save them"):
    own_usage = "the last response as raw JSON"

    def run(self, repl: Repl, a: Args) -> None:
        if repl.last_response is None:
            print(dim("No response yet."))
            return
        print(safe_json(repl.last_response))


def _blocks(repl: Repl) -> list[Block]:
    return blocks_of(repl.last_response.get("result")) if repl.last_response is not None else []


class ResultList(Command, parent=Result, name="list",
                 summary="its content blocks, numbered, with the file name each gets"):
    def run(self, repl: Repl, a: Args) -> None:
        if repl.last_response is None:
            print(dim("No response yet."))
            return
        _list_blocks(_blocks(repl))


class ResultShow(Command, parent=Result, name="show",
                 summary="show the response again as it was first shown, or only block n"):
    params = (Param("n", optional=True),)

    def run(self, repl: Repl, a: Args) -> None:
        if repl.last_response is None:
            print(dim("No response yet."))
            return
        _show(repl.last_response, _blocks(repl), a.opt_text("n"))


class ResultSave(Command, parent=Result, name="save",
                 summary="write block n (text as UTF-8, data decoded); all:dir writes every block, and "
                         "manifest.json, into a new directory; all:zip the same, as a zip file; -f replaces "
                         "an existing file, never writing through a symlink"):
    flags = (FORCE,)
    params = (Param("what", shown="<n|all:dir|all:zip>"), Param("path"))

    def run(self, repl: Repl, a: Args) -> None:
        blocks = _blocks(repl)
        if not blocks:
            raise CommandError("The last response has no content to save.")
        what, path, force = a.text("what"), a.path("path"), a.flag("force")
        if what == "all:dir":
            if force:
                raise CommandError("all:dir writes a new directory; -f does not apply.")
            _save_dir(repl, blocks, path)
        elif what == "all:zip":
            _save_zip(repl, blocks, path, force=force)
        elif what.isdigit() and 1 <= int(what) <= len(blocks):
            b = blocks[int(what) - 1]
            if b.data is None:
                raise CommandError(f"Block {b.number} has nothing to save: {b.note}.")
            save_to_file(path, b.data, _prov(repl), force=force)
            print(dim(f"Wrote block {b.number} ({len(b.data)} bytes) to {path}.  It is server-supplied content."))
        else:
            raise CommandError(f"No block {sanitize(what)!r}: the last response has blocks 1 to {len(blocks)} "
                               "(/result list).")


def _show(response: dict[str, Any], blocks: list[Block], n: str | None) -> None:
    if n is None:
        render_response(response)
        return
    if not (n.isdigit() and 1 <= int(n) <= len(blocks)):
        raise CommandError(f"No block {sanitize(n)!r}: the last response has {len(blocks)} (/result list).")
    b = blocks[int(n) - 1]
    if b.kind == "structured":
        print(safe_json(b.raw))
    elif b.kind == "resource" and isinstance(b.raw, dict) and "type" not in b.raw:
        render_resource_contents(b.raw)  # from a read's contents, not wrapped in a block
    else:
        render_block(b.raw, is_error=as_obj(response.get("result")).get("isError") is True)


def _prov(repl: Repl) -> Provenance:
    return Provenance(referrer_url=getattr(repl.session.transport, "url", None))


def _list_blocks(blocks: list[Block]) -> None:
    if not blocks:
        print(dim("The last response has no content blocks."))
        return
    for b in blocks:
        line = f"  {b.number:3d}  {bold(sanitize(b.kind))}"
        if b.mime:
            line += f"  {dim('[' + sanitize(b.mime) + ']')}"
        line += f"  {human_size(len(b.data))}" if b.data is not None else f"  {yellow(b.note)}"
        if b.uri:
            line += f"  {sanitize(b.uri)}"
        if b.file:
            line += dim(f"  → {sanitize(b.file)}")
        print(line)


def _save_dir(repl: Repl, blocks: list[Block], path: Path) -> None:
    try:
        fd = open_tree(path, force=False)
    except FileExistsError:
        raise CommandError(f"{path} already exists; all:dir writes a new directory.")
    except OSError as e:
        raise CommandError(f"Cannot make {path}: {sanitize(e.strerror or str(e))}")
    prov = _prov(repl)
    try:
        files = [(b.file, b.data) for b in blocks if b.data is not None] + [(MANIFEST, manifest(blocks))]
        for name, data in files:
            save_new_file(path / name, data, prov, dir_fd=fd, name=name)
    except OSError as e:
        raise CommandError(f"Cannot write into {path}: {sanitize(e.strerror or str(e))}")
    finally:
        os.close(fd)
    print(dim(f"Wrote {len(files) - 1} blocks and {MANIFEST} into {path}.  They are server-supplied content."))


def _save_zip(repl: Repl, blocks: list[Block], path: Path, *, force: bool) -> None:
    data = zip_of(blocks)
    save_to_file(path, data, _prov(repl), force=force)
    n = sum(b.data is not None for b in blocks)
    print(dim(f"Wrote {n} blocks and {MANIFEST} ({len(data)} bytes zipped) to {path}.  "
              "They are server-supplied content."))


_OUTCOME_COLOURS = {"pass": green, "supported": green, "fail": red, "error": red, "warn": yellow}


def print_results(results: list[Any]) -> None:
    for r in results:
        colour = _OUTCOME_COLOURS.get(str(r.outcome), dim)
        detail = f"  {dim(sanitize(r.detail))}" if r.detail else ""
        print(f"  {colour(f'{r.outcome:<11}')} {r.title}{detail}")


class Probe(Command, name="/probe", group="Diagnostics",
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


class Matrix(Command, name="/matrix", group="Diagnostics",
             summary="Claimed vs observed support for probed features (runs /probe if needed)"):
    def run(self, repl: Repl, a: Args) -> None:
        from .. import probe

        if not repl.last_probe:
            repl.last_probe = probe.run(probe.PROBES, probe.context(repl.session, repl.cache))
        print(f"  {bold('feature'):<44} {bold('from'):<20} {bold('claimed'):<16} {bold('observed')}")
        for title, intro, claimed, observed in probe.matrix_rows(repl.last_probe):
            mark = green(observed) if observed == claimed else yellow(observed)
            print(f"  {title:<36} {intro:<12} {claimed:<8} {mark}")


class Check(Command, name="/check", group="Diagnostics",
            summary="Run the conformance checks (error handling, headers, lists, caching)"):
    def run(self, repl: Repl, a: Args) -> None:
        from .. import probe

        print_results(probe.run(probe.CHECKS, probe.context(repl.session, repl.cache)))
