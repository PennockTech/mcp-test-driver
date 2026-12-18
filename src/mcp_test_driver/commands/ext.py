# Copyright 2026 Phil Pennock — see LICENSE file.

"""Builtins for extensions: tasks, MCP Apps, skills, and declaring extensions."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any, cast

from ..color import bold, dim, yellow
from ..diagnostics import Level, print_findings
from ..features import APP_MIME, app_uri
from ..messages import JsonObject, as_obj
from ..results import content_data
from ..parse import parse_args
from ..protocol import McpError
from ..render import human_size
from ..sanitize import safe_json, sanitize, sanitize_any
from ..skillfiles import Skill, relative_parts, skill_of
from ..skillfiles import resolve as resolve_skill
from ..tasks import TASKS_EXTENSION, print_task
from ..versions import Feature
from . import Arg, Args, Command, CommandError, ListCommand, Param, ViewCommand
from .saving import Payload, SaveCommand, Skipped, Tree, TreeFile, server_provenance

if TYPE_CHECKING:
    from ..repl import Repl


# ── declaring extensions ───────────────────────────────────────────────


class Extension(ViewCommand[JsonObject], name="/extension", group="Client",
                summary="Show extensions both sides declare, or declare one ourselves"):
    own_usage = "show"

    def provide(self, repl: Repl, a: Args) -> JsonObject:
        return _extensions(repl)

    def render(self, repl: Repl, data: JsonObject) -> None:
        _render_extensions(data)


class ExtensionAdd(Command, parent=Extension, name="add", summary="declare (off by default)"):
    params = (Param("ID"), Param("settings", rest=True, optional=True, shown="[{settings}]"))

    def run(self, repl: Repl, a: Args) -> None:
        settings = a.opt_text("settings")
        repl.session.extensions[a.text("ID")] = parse_args(settings) if settings else {}
        print(dim(f"Declared {sanitize(a.text('ID'))}.  Handshake-era servers see it after /reconnect."))
        _render_extensions(_extensions(repl))


class ExtensionRemove(Command, parent=Extension, name="remove", summary="stop declaring it"):
    params = (Param("ID"),)

    def run(self, repl: Repl, a: Args) -> None:
        repl.session.extensions.pop(a.text("ID"), None)
        _render_extensions(_extensions(repl))


def _extensions(repl: Repl) -> JsonObject:
    return {"server": as_obj(repl.session.server_capabilities.get("extensions")),
            "client": dict(repl.session.extensions)}


def _render_extensions(data: JsonObject) -> None:
    for side, title in (("server", "Server extensions:"), ("client", "Client extensions:")):
        print(bold(title))
        for k, v in data[side].items():
            print(f"  {sanitize_any(k)}  {dim(safe_json(v, indent=None))}")
        if not data[side]:
            print(dim("  (none)"))


# ── tasks ──────────────────────────────────────────────────────────────


class Task(Command, name="/task", group="Tools",
           summary="Call a tool as a task (2025-11-25 params.task, or the 2026 tasks extension)"):
    params = (Param("tool", complete=Arg.TOOL), Param("arguments", rest=True, optional=True, shown="[key=val ...]"))

    def run(self, repl: Repl, a: Args) -> None:
        name = repl.cache.completion.real_tool_name(a.text("tool"))
        text = a.opt_text("arguments")
        session = repl.session
        params: dict[str, Any] = {"name": name, "arguments": parse_args(text) if text else {}}
        if session.spec.has(Feature.TASKS_CORE) or session.state.era == "handshake":
            params["task"] = {}
        elif TASKS_EXTENSION not in session.extensions:
            session.extensions[TASKS_EXTENSION] = {}
            print(dim(f"(declaring {TASKS_EXTENSION} for this and later requests)"))
        repl.show_call(session.send_request("tools/call", params))


class Tasks(Command, name="/tasks", group="Tools", summary="Inspect and manage tasks"):
    default = "list"


class TasksList(ListCommand, parent=Tasks, name="list", summary="(2025-11-25 core tasks)"):
    empty = "No tasks."

    def provide(self, repl: Repl, a: Args) -> list[JsonObject]:
        tasks = repl.call("tasks/list").get("tasks")
        return [as_obj(t) for t in tasks] if isinstance(tasks, list) else []

    def render(self, repl: Repl, data: list[JsonObject]) -> None:
        for t in data:
            print_task(t)


_TASK_ID = Param("taskId", shown="<id>")


class TasksGet(Command, parent=Tasks, name="get", summary="(tasks/get)"):
    params = (_TASK_ID,)

    def run(self, repl: Repl, a: Args) -> None:
        print_task(repl.call("tasks/get", {"taskId": a.text("taskId")}))


class TasksWait(Command, parent=Tasks, name="wait", summary="follow until done"):
    params = (_TASK_ID,)

    def run(self, repl: Repl, a: Args) -> None:
        from ..tasks import TaskHandle, follow

        session, task_id = repl.session, a.text("taskId")
        task = session.call("tasks/get", {"taskId": task_id})
        gen = "core" if session.spec.has(Feature.TASKS_CORE) else "extension"
        repl.show(follow(session, TaskHandle(task_id, gen, task)))


class TasksResult(Command, parent=Tasks, name="result", summary="(2025-11-25: the outcome; blocks until done)"):
    params = (_TASK_ID,)

    def run(self, repl: Repl, a: Args) -> None:
        repl.show(repl.session.send_request("tasks/result", {"taskId": a.text("taskId")}))


class TasksUpdate(Command, parent=Tasks, name="update", summary="(extension: inputResponses)"):
    params = (_TASK_ID, Param("responses", rest=True, optional=True, shown="{json}"))

    def run(self, repl: Repl, a: Args) -> None:
        text = a.opt_text("responses")
        repl.call("tasks/update", {"taskId": a.text("taskId"),
                                   "inputResponses": parse_args(text) if text else {}})
        print(dim("Sent."))


class TasksCancel(Command, parent=Tasks, name="cancel", summary="(tasks/cancel)"):
    params = (_TASK_ID,)

    def run(self, repl: Repl, a: Args) -> None:
        result = repl.call("tasks/cancel", {"taskId": a.text("taskId")})
        if result:
            print_task(result)
        else:
            print(dim("Cancellation requested."))


# ── MCP Apps (SEP-1865) ────────────────────────────────────────────────


class App(ListCommand, name="/app", group="Resources", summary="MCP Apps: list tools with UI resources, or save one to a file"):
    own_usage = "list tools with ui:// resources"
    empty = "No MCP App resources."

    def provide(self, repl: Repl, a: Args) -> list[JsonObject]:
        tools = [{"tool": t.get("name"), "uri": uri} for t in repl.cache.ensure(repl.session, "tools")
                 if (uri := app_uri(t))]
        return tools + [{"resource": r.get("uri")} for r in repl.cache.lists.get("resources", [])
                        if str(r.get("mimeType", "")).startswith(APP_MIME)]

    def lines(self, item: JsonObject) -> list[str]:
        if "tool" in item:
            return [f"  {bold(sanitize_any(item['tool']))} → {sanitize(item['uri'])}"]
        return [f"  {dim('resource')} {sanitize_any(item['resource'])}"]


class AppSave(SaveCommand, parent=App, name="save", summary="write the HTML to a new file (it is untrusted)"):
    params = (Param("target", complete=Arg.APP, shown="<tool|uri>"), Param("file"))

    def fetch(self, repl: Repl, a: Args) -> Payload:
        tools = repl.cache.ensure(repl.session, "tools")
        target = a.text("target")
        real = repl.cache.completion.real_tool_name(target)
        uri = next((u for t in tools if t.get("name") == real and (u := app_uri(t))), target)
        result = repl.session.call("resources/read", {"uri": uri})
        contents = [as_obj(c) for c in result.get("contents", []) if isinstance(c, dict)]
        html = next((c for c in contents if isinstance(c.get("text"), str)), None)
        if html is None:
            raise CommandError(f"No text content at {sanitize(uri)}")
        if not str(html.get("mimeType", "")).startswith(APP_MIME):
            repl.session.findings.violation("app-mime", f"{sanitize(uri)} is not {APP_MIME}", "SEP-1865",
                                            level=Level.WARNING)
        data, _ = content_data(html)
        ui = as_obj(html.get("_meta")).get("ui")
        return Payload(cast(bytes, data), server_provenance(repl), f"the HTML of {sanitize(uri)}, as UTF-8",
                       advice="It is server-supplied HTML: open it in a sandboxed browser profile.",
                       notes=(f"_meta.ui: {safe_json(ui, indent=None)}",) if ui else ())


# ── skills (SEP-2640) ──────────────────────────────────────────────────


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


class Skills(ListCommand, name="/skills", group="Resources",
             summary="Skills extension: list, describe, read and save skills (verifying digests)"):
    own_usage = "list (skills/list), with each skill's files"
    empty = "No skills listed."

    def provide(self, repl: Repl, a: Args) -> list[JsonObject]:
        _load_skills(repl)
        out = []
        for e in repl.skills.values():
            fm = as_obj(e.get("frontmatter"))
            item: JsonObject = {"name": fm.get("name", "?"), "uri": e.get("uri"), "description": fm.get("description")}
            skill = skill_of(e)
            if skill is None or skill.files is None:
                item["resources"] = e.get("resources")
            else:
                item["files"] = [{"path": "/".join(parts) if (parts := relative_parts(skill, str(f.get("uri"))))
                                  else str(f.get("uri")), "size": f.get("size")} for f in skill.files]
            out.append(item)
        return out

    def lines(self, item: JsonObject) -> list[str]:
        out = [f"  {bold(sanitize_any(item['name']))}  {dim(sanitize_any(item['uri']))}"]
        if item["description"]:
            out.append(f"    {dim(sanitize_any(item['description']))}")
        if "files" not in item:
            return [*out, dim(f"      files: {sanitize_any(item['resources'])}")]
        for f in item["files"]:
            size = f["size"]
            out.append(dim(f"      {sanitize(f['path'])}  {human_size(size) if isinstance(size, int) else '?'}"))
        return out


class SkillsGet(Command, parent=Skills, name="get", summary="(skills/get)"):
    params = (Param("uri"),)

    def run(self, repl: Repl, a: Args) -> None:
        repl.show(repl.session.send_request("skills/get", {"uri": a.text("uri")}))


class SkillsRead(Command, parent=Skills, name="read", summary="read a skill file, checking its listed size and digest"):
    params = (Param("uri"),)

    def run(self, repl: Repl, a: Args) -> None:
        uri = a.text("uri")
        resp = repl.session.send_request("resources/read", {"uri": uri})
        repl.show(resp)
        for content in as_obj(resp.get("result")).get("contents", []):
            data = content_data(content)[0]
            if data is not None and _check_skill_file(repl, uri, data):
                print(dim("  size and digest verified"))
        print_findings(repl.session.findings.take_unshown())


class SkillsSave(SaveCommand, parent=Skills, name="save",
                 summary="write every file of a skill under a new directory, or one file of it (a skill:// URI "
                         "works too); <skill> is a name or path from /skills; files are checked against the "
                         "listing and written even if they differ"):
    params = (Param("target", complete=Arg.SKILL, shown="<skill>[/<path>]"), Param("path", shown="<dir|file>"))

    def fetch(self, repl: Repl, a: Args) -> Payload | Tree:
        if not repl.skills:
            _load_skills(repl)
        target = resolve_skill(a.text("target"), _skills(repl))
        if isinstance(target, str):
            raise CommandError(sanitize(target))
        # A mismatch is reported, not refused: the files are untrusted either way, and may be what is being debugged.
        if target.file_uri is not None:
            data = _read_skill_file(repl, target.file_uri)
            _check_skill_file(repl, target.file_uri, data)
            return Payload(data, server_provenance(repl), sanitize(target.file_uri))
        skill = cast(Skill, target.skill)
        files = skill.files
        if files is None:
            raise CommandError(f"{sanitize(skill.path)} lists its files as "
                               f"{sanitize_any(skill.entry.get('resources'))}; save them one at a time.")
        return Tree(_skill_files(repl, skill, files), len(files), server_provenance(repl))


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
                                        f"{sanitize(uri)} is {len(data)} octets, not the {sanitize_any(entry.get('size'))} "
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


def _read_skill_file(repl: Repl, uri: str) -> bytes:
    result = repl.session.call("resources/read", {"uri": uri})
    contents = [as_obj(c) for c in result.get("contents", []) if isinstance(c, dict)]
    data = next((d for c in contents if (d := content_data(c)[0]) is not None), None)
    if data is None:
        raise CommandError(f"No text or valid blob content at {sanitize(uri)}")
    return data


def _skill_files(repl: Repl, skill: Skill, files: list[dict[str, Any]]) -> Iterator[TreeFile | Skipped]:
    for f in files:
        uri = str(f.get("uri"))
        parts = relative_parts(skill, uri)
        if parts is None:
            repl.session.findings.violation(
                "skill-file-outside", f"{sanitize(uri)} is not a plain path under {sanitize(skill.root)}; "
                "not saved", "SEP-2640")
            yield Skipped()
            continue
        try:
            data = _read_skill_file(repl, uri)
        except McpError as e:
            yield Skipped(f"{sanitize(uri)}: {sanitize(e.message)}")
            continue
        except CommandError as e:
            yield Skipped(str(e))
            continue
        _check_skill_file(repl, uri, data)
        yield TreeFile(tuple(parts), data)
