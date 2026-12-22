"""Tests for Phases 1-3 planning performance & UX optimizations."""
from __future__ import annotations

import json
import pytest

from distr.core.planning import chat_tools, conversation, validation


def test_warm_validator_worker_caches_and_recovers_from_crash():
    validation.clear_validation_caches()
    wire = 'screen "Home" id=home route=/\n  stack\n    heading "Welcome"\n'
    erd = "erDiagram\n    USER {\n        uuid id PK\n        string email\n    }\n"

    assert validation.validate_wireframe(wire) == []
    assert validation.validate_mermaid(erd, require_erd=True) == "er"

    # Kill the persistent worker process and clear caches to prove transparent respawn.
    proc = validation._WORKER._proc
    assert proc is not None and proc.poll() is None
    proc.kill()
    proc.wait(timeout=2)
    validation.clear_validation_caches()

    assert validation.validate_wireframe(wire) == []
    assert validation.validate_mermaid(erd, require_erd=True) == "er"
    validation.shutdown_validator_worker()


def test_expand_document_patches_operations():
    doc = "# Product requirements\n\n## FR-001\n\nOld body.\n\n## FR-002\n\nKeep me.\n"
    items_by_id = {
        10: {
            "id": 10,
            "item_type": "prd",
            "title": "Product requirements",
            "content_format": "markdown",
            "content": doc,
        }
    }
    edits = [{
        "id": 10,
        "expected_revision": 2,
        "tool": "patch_document",
        "doc_patches": [
            {"op": "replace_section", "heading": "## FR-001", "content": "New checkout rule."},
            {"op": "insert_after_heading", "heading": "## FR-002", "content": "- Extra note"},
            {"op": "append_section", "heading": "## FR-003", "content": "Refund flow."},
            {"op": "replace_text", "old": "Keep me.", "new": "Updated FR-002."},
        ],
    }]
    expanded = chat_tools.expand_document_patches(edits, items_by_id)
    assert len(expanded) == 1
    out = expanded[0]["content"]
    assert expanded[0]["tool"] == "update_document"
    assert "New checkout rule." in out
    assert "Old body." not in out
    assert "- Extra note" in out
    assert "Updated FR-002." in out
    assert "## FR-003\n\nRefund flow." in out


def test_expand_erd_patches_preserves_sidecar():
    erd = (
        "erDiagram\n"
        "    CUSTOMER {\n"
        "        uuid id PK\n"
        "        string name\n"
        "    }\n"
        '%% decisions-flow: {"v":1,"nodes":{"CUSTOMER":{"note":"Core"}}}\n'
    )
    items_by_id = {
        20: {
            "id": 20,
            "item_type": "erd",
            "title": "Data model",
            "content_format": "mermaid",
            "content": erd,
        }
    }
    edits = [{
        "id": 20,
        "expected_revision": 1,
        "tool": "patch_erd",
        "erd_patches": [
            {"op": "add_field", "entity": "CUSTOMER", "field": "string email UK"},
            {"op": "remove_field", "entity": "CUSTOMER", "field_name": "name"},
            {"op": "upsert_entity", "entity": "ORDER", "fields": ["uuid id PK", "int total_cents"]},
            {"op": "upsert_relation", "left": "CUSTOMER", "cardinality": "||--o{", "right": "ORDER", "label": "places"},
        ],
    }]
    expanded = chat_tools.expand_erd_patches(edits, items_by_id)
    out = expanded[0]["content"]
    assert expanded[0]["tool"] == "update_erd"
    assert "string email UK" in out
    assert "string name" not in out
    assert "ORDER {" in out
    assert "CUSTOMER ||--o{ ORDER : places" in out
    assert out.strip().endswith('%% decisions-flow: {"v":1,"nodes":{"CUSTOMER":{"note":"Core"}}}')
    assert validation.validate_mermaid(out, require_erd=True) == "er"
    validation.shutdown_validator_worker()


def test_tiered_workspace_context_omits_unrelated_large_items_and_hydrates_neighbors():
    big_filler = "x" * 10000
    workspace = {
        "id": 1,
        "items": [
            {
                "id": 1,
                "item_type": "flows",
                "title": "Checkout Flow",
                "content_format": "wire",
                "content": 'screen "Checkout" id=checkout route=/checkout\n  input "Email" bind=Customer.email requirement=FR-010\n',
                "revision_count": 3,
            },
            {
                "id": 2,
                "item_type": "erd",
                "title": "Core ERD",
                "content_format": "mermaid",
                "content": "erDiagram\n    Customer {\n        string email\n    }\n",
                "revision_count": 2,
            },
            {
                "id": 3,
                "item_type": "prd",
                "title": "Requirements",
                "content_format": "markdown",
                "content": "## FR-010\n\nCheckout requires email.\n",
                "revision_count": 4,
            },
            {
                "id": 4,
                "item_type": "file_structure",
                "title": "File structure",
                "content_format": "markdown",
                "content": f"# File structure\n\n{big_filler}\n",
                "revision_count": 1,
            },
            {
                "id": 5,
                "item_type": "document",
                "title": "Legacy Notes",
                "content_format": "markdown",
                "content": f"# Legacy Notes\n\n{big_filler}\n{big_filler}\n",
                "revision_count": 1,
            },
        ],
    }
    tiered, stats = conversation.build_tiered_workspace_context(
        workspace, tab="wireframes", item_id=1, message="Tweak the checkout button", history=[]
    )
    assert stats["mode"] == "delta"
    assert tiered["context_mode"] == "delta"
    by_id = {it["id"]: it for it in tiered["items"]}
    # Focused wireframe + its graph-linked ERD and PRD are hydrated in full
    assert by_id[1].get("content_omitted") is None and "Checkout" in by_id[1]["content"]
    assert by_id[2].get("content_omitted") is None and "Customer" in by_id[2]["content"]
    assert by_id[3].get("content_omitted") is None and "FR-010" in by_id[3]["content"]
    # Unrelated bulky items are compacted to manifest summaries
    assert by_id[4]["content_omitted"] is True and by_id[4]["content"] == ""
    assert by_id[5]["content_omitted"] is True and by_id[5]["content"] == ""
    assert stats["included_chars"] < stats["total_chars"] * 0.2


def test_decode_accepts_surgical_patch_tools():
    revisions = {1: 2, 2: 5}
    raw = json.dumps({
        "reply": "Updated both.",
        "edits": [
            {"id": 1, "expected_revision": 2, "tool": "patch_document", "doc_patches": [{"op": "append_section", "heading": "## New", "content": "Hi"}]},
            {"id": 2, "expected_revision": 5, "tool": "patch_erd", "erd_patches": [{"op": "add_field", "entity": "User", "field": "string role"}]},
        ],
        "tasks": [],
    })
    parsed = conversation._decode(raw, revisions)
    assert len(parsed["edits"]) == 2


def test_completed_edits_extracts_incrementally_from_partial_stream():
    partial_1 = '{"reply": "Updating...", "edits": [{"id": 1, "tool": "patch_document", "title": "PRD"}'
    assert len(conversation._completed_edits(partial_1)) == 1
    assert conversation._completed_edits(partial_1)[0]["title"] == "PRD"

    partial_2 = partial_1 + ', {"id": 2, "tool": "patch_erd", "title": "ERD"}, {"id": 3, "title": "Incomp'
    extracted = conversation._completed_edits(partial_2)
    assert [e["id"] for e in extracted] == [1, 2]
