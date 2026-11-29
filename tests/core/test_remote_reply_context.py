from distr.core.human_engagement import (
    build_remote_reply_context_preamble,
    desktop_conversation_reference,
    mark_workflow_engagement_answered,
    record_remote_reply_context,
    reset_remote_reply_context,
    remote_user_reply_text,
    surface_conversation_reference,
)


def test_clarification_uses_its_own_surface_and_the_matching_earlier_message():
    reset_remote_reply_context()
    for channel, destination, words in (
        ("telegram", "123", "By synthetic site I meant the local app using dummy records."),
        ("telegram", "123", "Approval pending on an unrelated ticket."),
        ("remote", "123", "Remote app clarification."),
        ("telegram", "456", "Synthetic site in somebody else's conversation."),
    ):
        record_remote_reply_context(platform="telegram", channel=channel, thread_id=destination, outbound_text=words)
    question = "What does it mean by synthetic site?"
    telegram = build_remote_reply_context_preamble(question, platform="telegram", thread_id="123")
    assert telegram.endswith(question)
    assert "local app using dummy records" in telegram
    assert "Remote app clarification" not in telegram and "somebody else's conversation" not in telegram
    remote = surface_conversation_reference(question, platform="remote", thread_id="123")
    assert "Remote app clarification" in remote and "local app using dummy records" not in remote
    assert build_remote_reply_context_preamble("Write a test.", platform="telegram", thread_id="123") == "Write a test."


def test_telegram_ticket_reply_does_not_inherit_pending_remote_app_ticket():
    reset_remote_reply_context()
    record_remote_reply_context(
        platform="slack", thread_id="123", ticket_id=448,
        outbound_text="Slack ticket is waiting", metadata={"requires_response": True},
    )
    record_remote_reply_context(
        platform="telegram", channel="remote", thread_id="123", ticket_id=447,
        outbound_text="Remote app ticket is waiting", metadata={"requires_response": True},
    )
    reply = "Proceed with the change"
    assert build_remote_reply_context_preamble(reply, platform="telegram", thread_id="123") == reply

    record_remote_reply_context(
        platform="telegram", thread_id="123", ticket_id=449, outbound_text="Telegram ticket is waiting",
    )
    routed = build_remote_reply_context_preamble(reply, platform="telegram", thread_id="123")
    assert "Ticket ID: 449" in routed
    assert "Ticket ID: 447" not in routed and "Ticket ID: 448" not in routed
    assert remote_user_reply_text(routed) == reply


def test_desktop_reference_loads_only_the_named_paired_conversation(monkeypatch):
    reset_remote_reply_context()
    monkeypatch.setattr("distr.core.incoming.telegram_updates._configured_recipient", lambda: 123)
    for channel, owner, message in (
        ("telegram", "123", "Telegram explanation"),
        ("remote", "123", "Remote app explanation"),
        ("telegram", "456", "Different recipient explanation"),
    ):
        record_remote_reply_context(platform="telegram", channel=channel, thread_id=owner, outbound_text=message)
    for surface, visible, excluded in (
        ("Telegram", "Telegram explanation", "Remote app explanation"),
        ("the remote app", "Remote app explanation", "Telegram explanation"),
    ):
        question = f"What did you mean in {surface}?"
        routed = desktop_conversation_reference(question)
        assert remote_user_reply_text(routed) == question
        assert visible in routed
        assert excluded not in routed and "Different recipient explanation" not in routed


def test_remote_reply_context_prepends_ticket_workflow_context():
    reset_remote_reply_context()
    thread_id = "telegram-thread-1"
    record_remote_reply_context(
        platform="telegram",
        channel="telegram",
        thread_id=thread_id,
        workflow_id=372,
        run_id=74,
        step_id=12,
        ticket_id=161,
        ticket_title="Build React and Django smoke app",
        workflow_title="Development: Ticket to Implementation",
        step_title="Implement and validate",
        outbound_text="Build React and Django smoke app: Step 3 passed.",
    )

    routed = build_remote_reply_context_preamble(
        "That TTS message did not make sense.",
        platform="telegram",
        thread_id=thread_id,
    )

    assert "Build React and Django smoke app" in routed
    assert "Development: Ticket to Implementation" in routed
    assert "Run: #74" in routed
    assert "User reply:" in routed
    assert routed.endswith("That TTS message did not make sense.")


def test_remote_reply_context_preamble_includes_goal_hint():
    reset_remote_reply_context()
    thread_id = "telegram-thread-2"
    record_remote_reply_context(
        platform="telegram",
        channel="telegram",
        thread_id=thread_id,
        outbound_text="Plan your board move now.",
        metadata={
            "engagement_goal_hint": "Move the highest priority backlog tickets to Current before standup.",
            "engagement_source": "initiative",
        },
    )

    routed = build_remote_reply_context_preamble(
        "Can we postpone that?",
        platform="telegram",
        thread_id=thread_id,
    )

    assert "Goal: Move the highest priority backlog tickets to Current before standup." in routed
    assert "User reply:" in routed


def test_remote_reply_context_prefers_response_required_over_latest():
    reset_remote_reply_context()
    thread_id = "telegram-thread-3"
    record_remote_reply_context(
        platform="telegram",
        channel="telegram",
        thread_id=thread_id,
        outbound_text="Status ping: the board refresh finished.",
        metadata={
            "requires_response": False,
            "engagement_source": "initiative",
            "engagement_goal_hint": "Daily board refresh",
        },
    )
    record_remote_reply_context(
        platform="telegram",
        channel="telegram",
        thread_id=thread_id,
        outbound_text="Approve this workflow change now.",
        metadata={
            "requires_response": True,
            "engagement_source": "initiative",
            "engagement_goal_hint": "Approve moving backlog tickets into Current before standup.",
        },
    )
    record_remote_reply_context(
        platform="telegram",
        channel="telegram",
        thread_id=thread_id,
        outbound_text="I just synced the inbox feed.",
        metadata={
            "requires_response": False,
            "engagement_source": "initiative",
            "engagement_goal_hint": "Inbox sync complete",
        },
    )

    routed = build_remote_reply_context_preamble(
        "Proceed with the change",
        platform="telegram",
        thread_id=thread_id,
    )

    assert "Approve this workflow change now." in routed
    assert "Approve moving backlog tickets into Current before standup." in routed
    assert "The user is replying from telegram to the most recent DecisionsAI update." in routed
    assert "Inbox sync complete" not in routed


def test_remote_reply_context_matches_exact_thread_only():
    reset_remote_reply_context()
    thread_id_a = "thread-a"
    thread_id_b = "thread-b"

    record_remote_reply_context(
        platform="telegram",
        channel="telegram",
        thread_id=thread_id_a,
        outbound_text="Context from thread A",
        metadata={"engagement_goal_hint": "Review thread A plan", "engagement_source": "initiative"},
    )
    record_remote_reply_context(
        platform="telegram",
        channel="telegram",
        thread_id=thread_id_b,
        outbound_text="Context from thread B",
        metadata={"engagement_goal_hint": "Resolve thread B plan", "engagement_source": "initiative"},
    )

    routed = build_remote_reply_context_preamble(
        "I’m replying from B",
        platform="telegram",
        thread_id=thread_id_b,
    )

    assert "Context from thread B" in routed
    assert "Context from thread A" not in routed


def test_remote_reply_context_without_thread_id_does_not_premap():
    reset_remote_reply_context()
    record_remote_reply_context(
        platform="telegram",
        channel="telegram",
        thread_id="thread-no-match",
        outbound_text="Should not be used without thread id",
    )

    routed = build_remote_reply_context_preamble("plain follow up")

    assert routed == "plain follow up"


def test_answered_workflow_context_is_not_reused():
    reset_remote_reply_context()
    record_remote_reply_context(
        platform="telegram",
        channel="telegram",
        thread_id="answered-thread",
        workflow_id=7,
        run_id=74,
        outbound_text="Approve run 74",
        metadata={"requires_response": True},
    )

    mark_workflow_engagement_answered(74)

    assert build_remote_reply_context_preamble(
        "A later unrelated message",
        platform="telegram",
        thread_id="answered-thread",
    ) == "A later unrelated message"


def test_generic_proactive_update_does_not_pollute_remote_command():
    reset_remote_reply_context()
    record_remote_reply_context(
        platform="telegram",
        channel="remote",
        thread_id="remote-user",
        outbound_text="I noticed we left off two hours ago. Want me to pick that up?",
        metadata={
            "requires_response": True,
            "engagement_kind": "initiative_suggestion",
            "engagement_source": "initiative",
        },
    )

    assert build_remote_reply_context_preamble(
        "Read what's on the screen.",
        platform="telegram",
        thread_id="remote-user",
    ) == "Read what's on the screen."


def test_remote_user_reply_text_removes_operational_envelope_for_tool_intent():
    wrapped = (
        "[Remote reply context]\n"
        "Workflow: Mail triage workflow\n"
        "Treat the reply as steering or feedback for this ticket/workflow.\n\n"
        "User reply:\nOkay, read what's on the screen."
    )

    assert remote_user_reply_text(wrapped) == "Okay, read what's on the screen."
