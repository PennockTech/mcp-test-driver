# Copyright 2026 Phil Pennock — see LICENSE file.

"""Tests for naming skills and turning their file URIs into safe local paths."""

from __future__ import annotations

import pytest

from mcp_test_driver.skillfiles import Skill, Target, relative_parts, resolve, skill_of


def skill(uri: str, name: str | None = None) -> Skill:
    s = skill_of({"uri": uri, "frontmatter": {"name": name} if name else {}, "resources": []})
    assert s is not None
    return s


def test_skill_of() -> None:
    s = skill("skill://acme/billing/refunds/SKILL.md", "refunds")
    assert (s.root, s.path, s.name) == ("skill://acme/billing/refunds", "acme/billing/refunds", "refunds")
    assert skill("skill://x/SKILL.md").name == "x"
    assert skill_of({"uri": "skill://x/README.md"}) is None


@pytest.mark.parametrize(("uri", "parts"), [
    ("skill://a/b.md", ["b.md"]),
    ("skill://a/dir/my%20file.md", ["dir", "my file.md"]),
    ("skill://a/../b.md", None),
    ("skill://a/x/./b.md", None),
    ("skill://a//b.md", None),
    ("skill://a/x%2Fy.md", None),
    ("skill://a/x%2e%2e/y", ["x..", "y"]),
    ("skill://a/%2e%2e/y", None),
    ("skill://a/x%00", None),
    ("skill://a/x\\y", None),
    ("skill://ab/c.md", None),
    ("skill://b/c.md", None),
])
def test_relative_parts(uri: str, parts: list[str] | None) -> None:
    assert relative_parts(skill("skill://a/SKILL.md"), uri) == parts


def test_resolve() -> None:
    outer = skill("skill://acme/billing/SKILL.md", "billing")
    inner = skill("skill://acme/billing/refunds/SKILL.md", "refunds")
    other = skill("skill://other/refunds/SKILL.md", "refunds")
    skills = [outer, inner, other]
    assert resolve("billing", skills) == Target(outer, None)
    assert resolve("acme/billing/refunds", skills) == Target(inner, None)
    assert "2 skills are named" in str(resolve("refunds", skills))
    assert resolve("acme/billing/refunds/a.md", skills) == Target(None, "skill://acme/billing/refunds/a.md")
    assert resolve("billing/notes.md", skills) == Target(None, "skill://acme/billing/notes.md")
    assert resolve("skill://acme/billing", skills) == Target(outer, None)
    assert resolve("skill://acme/billing/SKILL.md", skills) == Target(None, "skill://acme/billing/SKILL.md")
    assert "could be in any of" in str(resolve("refunds/a.md", skills))
    assert "No listed skill" in str(resolve("nope/a.md", skills))
