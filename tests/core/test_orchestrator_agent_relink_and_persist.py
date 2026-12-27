"""Regression tests for stranded agent conversation re-linking and orchestrator persistence."""

from __future__ import annotations

import json
from unittest.mock import patch


def test_ensure_agent_for_chat_rehomes_stranded_agent_and_set_primary_persists():
    from distr.core.agent_groups import set_primary
    from distr.core.chat_agents import agent_for_conversation, ensure_agent_for_chat, sync_primary_to_live_chat
    from distr.core.db import AgentConversation, Chat, ChatAgent, PrimaryChatAgent, get_session
    from distr.core.settings import load_settings_from_db

    with get_session() as session:
        # 1. Create a dev thread (will be treated as stranded) and a visible root chat
        dev_chat = Chat(
            title="Dev thread",
            additional_context=json.dumps({"skin_name": "hayley"}),
            is_archived=False,
        )
        live_chat = Chat(
            title="Hayley real chat",
            additional_context=json.dumps({"skin_name": "hayley"}),
            is_archived=False,
        )
        session.add_all([dev_chat, live_chat])
        session.flush()

        agent = ChatAgent(
            name="Hayley Test",
            role="",
            main_chat_id=dev_chat.id,
            skin_name="hayley",
        )
        session.add(agent)
        session.flush()
        session.add(AgentConversation(agent_id=agent.id, chat_id=dev_chat.id))
        session.commit()

        dev_id = dev_chat.id
        live_id = live_chat.id
        agent_id = agent.id

    # Pretend dev_chat is a development thread, live_chat is a normal agent chat
    with patch(
        "distr.core.workflow.development_threads.is_development_thread",
        side_effect=lambda _s, c: c is not None and c.id == dev_id,
    ):
        with get_session() as session:
            live = session.get(Chat, live_id)
            relinked = ensure_agent_for_chat(session, live, {})
            session.commit()
            assert relinked is not None
            assert relinked.id == agent_id
            assert relinked.main_chat_id == live_id
            assert agent_for_conversation(session, live_id).id == agent_id

        # sync_primary_to_live_chat stars the re-linked agent
        synced = sync_primary_to_live_chat(live_id)
        assert synced is not None and synced["agent_id"] == agent_id

        # set_primary persists agent_current_chat_id, last_chat_id, and selected_oracle
        res = set_primary(agent_id)
        assert res["agent_id"] == agent_id
        s = load_settings_from_db()
        assert int(s.get("agent_current_chat_id")) == live_id
        assert int(s.get("last_chat_id")) == live_id
        assert s.get("selected_oracle") == "hayley"
