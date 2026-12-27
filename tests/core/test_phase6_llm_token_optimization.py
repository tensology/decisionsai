"""Phase 6 tests: JSON schema token compaction, memoization, and mutation safety."""

from __future__ import annotations

import json
from types import SimpleNamespace

from pydantic import BaseModel, Field

from distr.core.agent.services.llm.providers.anthropic import (
    _ANTHROPIC_TOOL_SCHEMA_CACHE,
    convert_tools_to_anthropic_format,
)
from distr.core.agent.services.llm.tool_format import (
    clear_tool_schema_cache,
    compact_json_schema,
    convert_tools_to_openai_format,
)


class _SampleArgs(BaseModel):
    query: str = Field(..., description="  Search   query\n  text  ")
    max_results: int = Field(default=10, description="Maximum items to return")
    include_archived: bool = Field(default=False, description="Include archived rows")


def test_compact_json_schema_strips_redundant_titles_and_normalizes_whitespace():
    raw = _SampleArgs.model_json_schema()
    compacted = compact_json_schema(raw)

    raw_bytes = len(json.dumps(raw, separators=(",", ":")))
    compacted_bytes = len(json.dumps(compacted, separators=(",", ":")))

    assert compacted_bytes < raw_bytes
    assert "title" not in compacted
    for prop in compacted["properties"].values():
        assert "title" not in prop
    assert compacted["properties"]["query"]["description"] == "Search query text"
    assert compacted["required"] == ["query"]


def test_openai_and_anthropic_tool_converters_memoize_and_return_isolated_copies():
    clear_tool_schema_cache()
    _ANTHROPIC_TOOL_SCHEMA_CACHE.clear()

    tool = SimpleNamespace(
        name="phase6_sample_search",
        description="Search   project   records\n  quickly.",
        args_schema=_SampleArgs,
    )

    oa1 = convert_tools_to_openai_format([tool])
    oa2 = convert_tools_to_openai_format([tool])
    assert oa1 == oa2
    assert oa1[0]["function"]["description"] == "Search project records quickly."
    assert "title" not in oa1[0]["function"]["parameters"]

    # Mutating returned dict must not corrupt cache
    oa1[0]["cache_control"] = {"type": "ephemeral"}
    oa3 = convert_tools_to_openai_format([tool])
    assert "cache_control" not in oa3[0]

    an1 = convert_tools_to_anthropic_format([tool])
    an2 = convert_tools_to_anthropic_format([tool])
    assert an1 == an2
    assert an1[0]["description"] == "Search project records quickly."
    for prop in an1[0]["input_schema"]["properties"].values():
        assert "title" not in prop

    an1[0]["cache_control"] = {"type": "ephemeral"}
    an3 = convert_tools_to_anthropic_format([tool])
    assert "cache_control" not in an3[0]
