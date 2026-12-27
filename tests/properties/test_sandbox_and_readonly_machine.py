"""Pillar 2 (Machine C): Sandbox path containment and read-only tool stripping invariants."""
from __future__ import annotations

from hypothesis import given, settings as hyp_settings
from hypothesis import strategies as st

from distr.core.kanban.ticket_context_notes import path_is_in_ticket_scope
from distr.core.trust.read_only_guard import is_mutating_tool_name, strip_mutating_tools

_SAFE_SEGMENT = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=1, max_size=12)
_ALLOWED_DIRS = ["app", "app/services", "tests", "distr/core"]


@hyp_settings(max_examples=100, deadline=None)
@given(
    prefix=st.sampled_from(_ALLOWED_DIRS),
    escape_target=_SAFE_SEGMENT,
    depth=st.integers(min_value=1, max_value=4),
)
def test_property_path_traversal_never_escapes_ticket_scope(prefix, escape_target, depth):
    """Any path containing '..' traversal MUST be rejected even if it starts with an allowed prefix."""
    traversal = prefix + "/" + ("../" * depth) + escape_target
    assert path_is_in_ticket_scope(traversal, _ALLOWED_DIRS) is False


@hyp_settings(max_examples=60, deadline=None)
@given(
    target=_SAFE_SEGMENT,
    lead=st.sampled_from(["/", "~/", "//", "\\"]),
)
def test_property_absolute_or_home_paths_never_match_ticket_scope(target, lead):
    assert path_is_in_ticket_scope(f"{lead}{target}", _ALLOWED_DIRS) is False


@hyp_settings(max_examples=60, deadline=None)
@given(
    prefix=st.sampled_from(_ALLOWED_DIRS),
    filename=_SAFE_SEGMENT,
)
def test_property_nul_byte_paths_never_match_ticket_scope(prefix, filename):
    assert path_is_in_ticket_scope(f"{prefix}/{filename}\x00.py", _ALLOWED_DIRS) is False


@hyp_settings(max_examples=80, deadline=None)
@given(
    prefix=st.sampled_from(_ALLOWED_DIRS),
    subdir=_SAFE_SEGMENT,
    filename=_SAFE_SEGMENT,
)
def test_property_valid_relative_in_scope_paths_always_match(prefix, subdir, filename):
    candidate = f"{prefix}/{subdir}/{filename}.py"
    assert path_is_in_ticket_scope(candidate, [prefix]) is True


@hyp_settings(max_examples=80, deadline=None)
@given(
    mutating_verb=st.sampled_from([
        "write", "edit", "create", "delete", "remove", "rm", "patch",
        "modify", "update", "apply", "commit", "push", "deploy", "mkdir", "save",
    ]),
    noun=_SAFE_SEGMENT,
    read_tools=st.lists(
        st.sampled_from(["read_file", "grep_search", "list_dir", "inspect_status", "view_file"]),
        min_size=0,
        max_size=5,
    ),
)
def test_property_strip_mutating_tools_eliminates_all_write_capabilities(mutating_verb, noun, read_tools):
    """Read-only isolation invariant: zero mutating tools survive strip_mutating_tools."""
    mutating_names = [
        mutating_verb,
        f"{mutating_verb}_{noun}",
        f"{noun}_{mutating_verb}",
    ]
    mixed = [*read_tools, *mutating_names, *[{"name": m} for m in mutating_names]]
    kept = strip_mutating_tools(mixed)
    for item in kept:
        name = item["name"] if isinstance(item, dict) else str(item)
        assert not is_mutating_tool_name(name)
    assert [item for item in kept if isinstance(item, str)] == read_tools
