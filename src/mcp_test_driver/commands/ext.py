# Copyright 2026 Phil Pennock — see LICENSE file.

"""Builtins for extensions: tasks, MCP Apps, skills, and declaring extensions."""

from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..color import bold, dim, red, yellow
from ..diagnostics import Level, print_findings
from ..features import APP_MIME, app_uri
from ..messages import as_obj
from ..parse import parse_args
from ..provenance import Provenance
from ..protocol import McpError
from ..render import human_size, render_result
from ..sanitize import safe_json, sanitize, sanitize_any
from ..skillfiles import Skill, open_tree, relative_parts, skill_of, subdir
from ..skillfiles import resolve as resolve_skill
from ..tasks import TASKS_EXTENSION, print_task
from ..versions import Feature
from . import Arg, command
from .saving import quiet_trace, save_args, save_to_file

if TYPE_CHECKING:
    from ..repl import Repl


# ── declaring extensions ───────────────────────────────────────────────


@command(
    "/extension",
    group="Client",
    summary="Show extensions both sides declare, or declare one ourselves",
    usage="/extension                    show\n/extension add ID [{settings}]  declare (off by default)\n"
          "/extension remove ID",
    words=("add", "remove"),
)
def cmd_extension(repl: Repl, rest: str) -> None:
    session = repl.session
    words = rest.split(None, 2)
    if words and words[0] == "add" and len(words) > 1:
        settings = parse_args(words[2]) if len(words) > 2 else {}
        session.extensions[words[1]] = settings
        print(dim(f"Declared {sanitize(words[1])}.  Handshake-era servers see it after /reconnect."))
    elif words and words[0] == "remove" and len(words) > 1:
        session.extensions.pop(words[1], None)
    elif words:
        print(red("Usage: /extension [add ID [settings] | remove ID]"))
        return
    server_ext = as_obj(session.server_capabilities.get("extensions"))
    print(bold("Server extensions:"))
    for k, v in server_ext.items():
        print(f"  {sanitize_any(k)}  {dim(safe_json(v, indent=None))}")
    if not server_ext:
        print(dim("  (none)"))
    print(bold("Client extensions:"))
    for k, v in session.extensions.items():
        print(f"  {sanitize(k)}  {dim(safe_json(v, indent=None))}")
    if not session.extensions:
        print(dim("  (none)"))


# ── tasks ──────────────────────────────────────────────────────────────


@command("/task", group="Tools", arg=Arg.TOOL,
         summary="Call a tool as a task (2025-11-25 params.task, or the 2026 tasks extension)",
         usage="/task <tool> [key=val ...]")
def cmd_task(repl: Repl, rest: str) -> None:
    parts = rest.strip().split(None, 1)
    if not parts:
        print(red("Usage: /task <tool> [args]"))
        return
    state = repl.cache.completion
    name = state.real_tool_name(parts[0])
    arguments = parse_args(parts[1]) if len(parts) > 1 else {}
    session = repl.session
    params: dict[str, Any] = {"name": name, "arguments": arguments}
    if session.spec.has(Feature.TASKS_CORE) or session.state.era == "handshake":
        params["task"] = {}
    elif TASKS_EXTENSION not in session.extensions:
        session.extensions[TASKS_EXTENSION] = {}
        print(dim(f"(declaring {TASKS_EXTENSION} for this and later requests)"))
    repl.show_call(session.send_request("tools/call", params))


@command(
    "/tasks",
    group="Tools",
    summary="Inspect and manage tasks",
    usage=(
        "/tasks list                 (2025-11-25 core tasks)\n"
        "/tasks get <id>\n"
        "/tasks wait <id>            follow until done\n"
        "/tasks result <id>          (2025-11-25: the outcome; blocks until done)\n"
        "/tasks update <id> {json}   (extension: inputResponses)\n"
        "/tasks cancel <id>"
    ),
    words=("list", "get", "wait", "result", "update", "cancel"),
)
def cmd_tasks(repl: Repl, rest: str) -> None:
    from ..tasks import TaskHandle, follow

    words = rest.split(None, 2)
    sub = words[0] if words else "list"
    session = repl.session
    if sub == "list":
        result = session.call("tasks/list")
        tasks = result.get("tasks")
        for t in tasks if isinstance(tasks, list) else []:
            print_task(as_obj(t))
        if not tasks:
            print(dim("No tasks."))
        return
    if len(words) < 2:
        print(red(f"Usage: /tasks {sub} <taskId>"))
        return
    task_id = words[1]
    if sub == "get":
        print_task(session.call("tasks/get", {"taskId": task_id}))
    elif sub == "wait":
        task = session.call("tasks/get", {"taskId": task_id})
        gen = "core" if session.spec.has(Feature.TASKS_CORE) else "extension"
        repl.show(follow(session, TaskHandle(task_id, gen, task)))
    elif sub == "result":
        repl.show(session.send_request("tasks/result", {"taskId": task_id}))
    elif sub == "update":
        responses = parse_args(words[2]) if len(words) > 2 else {}
        session.call("tasks/update", {"taskId": task_id, "inputResponses": responses})
        print(dim("Sent."))
    elif sub == "cancel":
        result = session.call("tasks/cancel", {"taskId": task_id})
        if result:
            print_task(result)
        else:
            print(dim("Cancellation requested."))
    else:
        print(red(f"Unknown /tasks subcommand {sanitize(sub)!r}"))


# ── MCP Apps (SEP-1865) ────────────────────────────────────────────────


@command(
    "/app",
    group="Resources",
    summary="MCP Apps: list tools with UI resources, or save one to a file",
    usage="/app                   list tools with ui:// resources\n"
          "/app save [-f] <tool|uri> <file>   write the HTML to a new file (it is untrusted);\n"
          "                         -f replaces an existing file, never writing through a symlink",
    words=("save",),
    word_args={"save": Arg.APP},
)
def cmd_app(repl: Repl, rest: str) -> None:
    words = rest.split()
    tools = repl.cache.ensure(repl.session, "tools")
    if not words:
        found = False
        for t in tools:
            uri = app_uri(t)
            if uri:
                found = True
                print(f"  {bold(sanitize_any(t.get('name')))} → {sanitize(uri)}")
        for r in repl.cache.lists.get("resources", []):
            if str(r.get("mimeType", "")).startswith(APP_MIME):
                found = True
                print(f"  {dim('resource')} {sanitize_any(r.get('uri'))}")
        if not found:
            print(dim("No MCP App resources."))
        return
    force, args = save_args(words[1:])
    if words[0] != "save" or len(args) != 2:
        print(red("Usage: /app save [-f] <tool|uri> <file>"))
        return
    target, path = args[0], Path(args[1])
    real = repl.cache.completion.real_tool_name(target)
    uri = next((u for t in tools if t.get("name") == real and (u := app_uri(t))), target)
    with quiet_trace():
        result = repl.session.call("resources/read", {"uri": uri})
    contents = [as_obj(c) for c in result.get("contents", []) if isinstance(c, dict)]
    html = next((c for c in contents if isinstance(c.get("text"), str)), None)
    if html is None:
        print(red(f"No text content at {sanitize(uri)}"))
        return
    if not str(html.get("mimeType", "")).startswith(APP_MIME):
        repl.session.findings.violation("app-mime", f"{sanitize(uri)} is not {APP_MIME}", "SEP-1865",
                                        level=Level.WARNING)
    body = html["text"].encode("utf-8", "replace")  # a lone surrogate cannot be UTF-8
    prov = Provenance(referrer_url=getattr(repl.session.transport, "url", None))
    if not save_to_file(path, body, prov, force=force):
        return
    print(dim(f"Wrote {len(body)} bytes of UTF-8 to {path}.  It is server-supplied HTML: "
              "open it in a sandboxed browser profile."))
    ui = as_obj(html.get("_meta")).get("ui")
    if ui:
        print(dim(f"  _meta.ui: {safe_json(ui, indent=None)}"))


# ── skills (SEP-2640) ──────────────────────────────────────────────────


def _content_bytes(content: dict[str, Any]) -> bytes | None:
    """The bytes of a text or base64 blob resource content, or None if it has neither."""
    if isinstance(content.get("text"), str):
        return content["text"].encode("utf-8", "replace")  # a lone surrogate cannot be UTF-8
    if isinstance(content.get("blob"), str):
        try:
            return base64.b64decode(content["blob"], validate=True)
        except ValueError:
            return None
    return None


def _skills(repl: Repl) -> list[Skill]:
    return [s for e in repl.skills.values() if (s := skill_of(e))]


def _load_skills(repl: Repl) -> None:
    """Fetch skills/list, remembering the entries for digests and completion."""
    result = repl.session.call("skills/list")
    entries = [as_obj(s) for s in result.get("skills", []) if isinstance(s, dict)]
    repl.skills = {str(s.get("uri")): s for s in entries}
    targets: list[str] = []
    for skill in _skills(repl):
        targets += {skill.path, skill.name}
        for f in skill.files or []:
            parts = relative_parts(skill, str(f.get("uri")))
            if parts:
                targets.append(sanitize("/".join([skill.path, *parts])))
    repl.cache.completion.skill_targets[:] = sorted({sanitize(t) for t in targets})


@command(
    "/skills",
    group="Resources",
    arg=Arg.SKILL,
    summary="Skills extension: list, describe, read and save skills (verifying digests)",
    usage="/skills                list (skills/list), with each skill's files\n"
          "/skills get <uri>      (skills/get)\n"
          "/skills read <uri>     read a skill file, checking its listed size and digest\n"
          "/skills save [-f] <skill> <dir>   write every file of a skill under a new directory\n"
          "/skills save [-f] <skill>/<path> <file>   write one file of it (a skill:// URI works too)\n"
          "                         <skill> is a name or path from /skills; files are checked\n"
          "                         against the listing and written even if they differ; -f\n"
          "                         replaces existing files, never writing through a symlink",
    words=("get", "read", "save"),
    word_args={"save": Arg.SKILL},
)
def cmd_skills(repl: Repl, rest: str) -> None:
    words = rest.split()
    session = repl.session
    if not words:
        _load_skills(repl)
        for e in repl.skills.values():
            fm = as_obj(e.get("frontmatter"))
            print(f"  {bold(sanitize_any(fm.get('name', '?')))}  {dim(sanitize_any(e.get('uri')))}")
            if fm.get("description"):
                print(f"    {dim(sanitize_any(fm['description']))}")
            skill = skill_of(e)
            files = skill.files if skill else None
            if files is None:
                print(dim(f"      files: {sanitize_any(e.get('resources'))}"))
                continue
            for f in files:
                parts = relative_parts(skill, str(f.get("uri"))) if skill else None
                where = "/".join(parts) if parts else str(f.get("uri"))
                size = f.get("size")
                print(dim(f"      {sanitize(where)}  {human_size(size) if isinstance(size, int) else '?'}"))
        if not repl.skills:
            print(dim("No skills listed."))
        return
    if words[0] == "save":
        _skill_save(repl, words[1:])
        return
    if len(words) != 2 or words[0] not in ("get", "read"):
        print(red("Usage: /skills [get <uri> | read <uri> | save [-f] <skill>[/<path>] <dir|file>]"))
        return
    uri = words[1]
    if words[0] == "get":
        render_result(session.call("skills/get", {"uri": uri}))
        return
    result = session.call("resources/read", {"uri": uri})
    render_result(result)
    for content in result.get("contents", []):
        data = _content_bytes(as_obj(content))
        if data is not None and _check_skill_file(repl, uri, data):
            print(dim("  size and digest verified"))
    print_findings(session.findings.take_unshown())


def _check_skill_file(repl: Repl, uri: str, data: bytes) -> bool | None:
    """Compare a skill file with the size and digest skills/list gave.  A mismatch is a
    finding; None means the file is not listed or its digest is not SHA-256."""
    listed = {str(f.get("uri")): f for s in _skills(repl) for f in s.files or []}
    entry = listed.get(uri)
    if entry is None:
        print(yellow(f"{sanitize(uri)} is not listed by /skills, so it cannot be checked."))
        return None
    algo, _, want = str(entry.get("digest", "")).partition(":")
    ok = True
    if entry.get("size") != len(data):
        repl.session.findings.violation("skill-size-mismatch",
                                        f"{sanitize(uri)} is {len(data)} bytes, not the {sanitize_any(entry.get('size'))} "
                                        "skills/list gave", "SEP-2640")
        ok = False
    if algo != "sha256":
        return None if ok else False
    if hashlib.sha256(data).hexdigest() != want:
        repl.session.findings.violation("skill-digest-mismatch",
                                        f"{sanitize(uri)} does not match the digest skills/list gave",
                                        "SEP-2640")
        ok = False
    return ok


def _read_skill_file(repl: Repl, uri: str) -> bytes | None:
    with quiet_trace():
        result = repl.session.call("resources/read", {"uri": uri})
    contents = [as_obj(c) for c in result.get("contents", []) if isinstance(c, dict)]
    data = next((d for c in contents if (d := _content_bytes(c)) is not None), None)
    if data is None:
        print(red(f"No text or valid blob content at {sanitize(uri)}"))
    return data


def _skill_save(repl: Repl, words: list[str]) -> None:
    force, args = save_args(words)
    if len(args) != 2:
        print(red("Usage: /skills save [-f] <skill> <dir>  |  /skills save [-f] <skill>/<path> <file>"))
        return
    if not repl.skills:
        with quiet_trace():
            _load_skills(repl)
    target = resolve_skill(args[0], _skills(repl))
    if isinstance(target, str):
        print(red(sanitize(target)))
        return
    prov = Provenance(referrer_url=getattr(repl.session.transport, "url", None))
    path = Path(args[1])
    # A mismatch is reported, not refused: the files are untrusted either way, and may be what is being debugged.
    if target.file_uri is not None:
        data = _read_skill_file(repl, target.file_uri)
        if data is not None:
            _check_skill_file(repl, target.file_uri, data)
            if save_to_file(path, data, prov, force=force):
                print(dim(f"Wrote {len(data)} bytes to {path}.  It is server-supplied: treat it as untrusted."))
    elif target.skill is not None:
        _save_skill_tree(repl, target.skill, path, prov, force=force)
    print_findings(repl.session.findings.take_unshown())


def _save_skill_tree(repl: Repl, skill: Skill, base: Path, prov: Provenance, *, force: bool) -> None:
    files = skill.files
    if files is None:
        print(red(f"{sanitize(skill.path)} lists its files as {sanitize_any(skill.entry.get('resources'))}; "
                  "save them one at a time."))
        return
    try:
        base_fd = open_tree(base, force=force)
    except FileExistsError:
        print(red(f"{base} already exists; use -f to write into it."))
        return
    except OSError as e:
        print(red(f"Cannot use {base} as a directory: {sanitize(e.strerror or str(e))}"))
        return
    written = total = 0
    try:
        for f in files:
            uri = str(f.get("uri"))
            parts = relative_parts(skill, uri)
            if parts is None:
                repl.session.findings.violation(
                    "skill-file-outside", f"{sanitize(uri)} is not a plain path under {sanitize(skill.root)}; "
                    "not saved", "SEP-2640")
                continue
            try:
                data = _read_skill_file(repl, uri)
            except McpError as e:
                print(red(f"{sanitize(uri)}: {sanitize(e.message)}"))
                continue
            if data is None:
                continue
            _check_skill_file(repl, uri, data)
            try:
                dir_fd = subdir(base_fd, parts[:-1])
            except OSError as e:
                print(red(f"Cannot make {base.joinpath(*parts[:-1])}: {sanitize(e.strerror or str(e))}"))
                continue
            try:
                if save_to_file(base.joinpath(*parts), data, prov, force=force, dir_fd=dir_fd, name=parts[-1]):
                    written += 1
                    total += len(data)
            finally:
                os.close(dir_fd)
    finally:
        os.close(base_fd)
    print(dim(f"Wrote {written} of {len(files)} files ({human_size(total)}) under {base}.  "
              "They are server-supplied: treat them as untrusted."))
