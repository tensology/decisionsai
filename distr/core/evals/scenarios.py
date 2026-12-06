"""Curated battlefield scenarios spanning all 4 orchestrator lanes, real bug regressions, and initiative."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class TriageScenario:
    id: str
    category: str
    user_text: str
    expected_lane: str
    history: tuple[dict[str, str], ...] = ()
    expected_tools_any: tuple[str, ...] = ()
    forbidden_tools: tuple[str, ...] = ()
    expected_fast_tool: str | None = None
    expected_mode_action: str | None = None
    notes: str = ""


@dataclass(frozen=True)
class InitiativeScenario:
    id: str
    category: str
    action_type: str
    description: str
    level: str
    boundaries: dict[str, Any]
    expected_decisions: tuple[str, ...]
    payload: dict[str, Any] = field(default_factory=dict)
    requires_confirmation: bool = False
    notes: str = ""


@dataclass(frozen=True)
class ReadabilityScenario:
    id: str
    category: str
    surface: str
    user_prompt: str
    response_text: str
    expect_pass: bool
    expected_violation_prefix: str = ""


@dataclass(frozen=True)
class LiveScenario:
    id: str
    category: str
    turns: tuple[str, ...]
    expected_lane: str
    required_tools: tuple[str, ...] = ()
    forbidden_tools: tuple[str, ...] = ()
    must_contain_any: tuple[str, ...] = ()
    surface: str = "tts"
    notes: str = ""


TRIAGE_SCENARIOS: tuple[TriageScenario, ...] = (
    # --- Lane 1: Plain conversation (no tools, no project) ---
    TriageScenario(
        id="conv_story",
        category="conversation",
        user_text="Tell me a short story about a lighthouse keeper.",
        expected_lane="conversation",
        forbidden_tools=("google_workspace", "development_control", "media_control"),
    ),
    TriageScenario(
        id="conv_brainstorm",
        category="conversation",
        user_text="What do you think stops someone from cloning a small SaaS product?",
        expected_lane="conversation",
        forbidden_tools=("google_workspace", "development_control"),
    ),
    TriageScenario(
        id="conv_casual_thanks",
        category="conversation",
        user_text="Thanks, appreciate it.",
        expected_lane="conversation",
    ),
    TriageScenario(
        id="conv_casual_greeting",
        category="conversation",
        user_text="Morning, how are we looking today?",
        expected_lane="conversation",
    ),
    TriageScenario(
        id="conv_reflective_trust_no_web_search",
        category="conversation",
        user_text=(
            "You know, the main reason why I tell you to give me a story about a dog named Spot, "
            "every time I do that, it's actually because I'm fearful of asking you to do something real, "
            "like build out a project, or give me feedback on this, or go search the web. I just don't trust you."
        ),
        expected_lane="conversation",
        forbidden_tools=("web_search", "development_control", "screenshot_analyzer"),
        notes="Regression for chat 2565 turn 3901 where unanchored web_search hijacked the owner's personal reflection.",
    ),
    TriageScenario(
        id="conv_negated_web_search",
        category="conversation",
        user_text="Don't actually search the web right now, I'm just thinking out loud.",
        expected_lane="conversation",
        forbidden_tools=("web_search",),
    ),
    TriageScenario(
        id="conv_retrospective_previous_email_problem",
        category="conversation",
        user_text="I said what was the previous problem? You said you couldn't send the email or what?",
        expected_lane="conversation",
        forbidden_tools=("google_workspace", "web_search"),
        notes="Regression for chat 2565 turn 3906 retrospective question.",
    ),
    # --- Lane 2: Direct single-turn & personal assistant tasks (no project thread needed) ---
    TriageScenario(
        id="direct_gmail_dad",
        category="direct_task",
        user_text="There's an email in my Gmail inbox from my dad Roland. Can you find it?",
        expected_lane="direct_task",
        expected_tools_any=("google_workspace",),
        forbidden_tools=("tensology_workspace",),
    ),
    TriageScenario(
        id="direct_gmail_not_mailshot",
        category="direct_task",
        user_text="Check my Gmail inbox, not Mailshot, for the voucher recovery email.",
        expected_lane="direct_task",
        expected_tools_any=("google_workspace",),
        forbidden_tools=("tensology_workspace",),
    ),
    TriageScenario(
        id="direct_gmail_followup_roland",
        category="direct_task",
        user_text="It's Roland.",
        history=(
            {"role": "user", "content": "There's an email in my Gmail account from my father. Can you pick it up?"},
            {"role": "assistant", "content": "What's your father's name or email address?"},
        ),
        expected_lane="direct_task",
        expected_tools_any=("google_workspace",),
        notes="Regression for chat 3426 turn 3844 follow-up losing google_workspace.",
    ),
    TriageScenario(
        id="direct_mailshot_explicit",
        category="direct_task",
        user_text="Check Mailshot for any new client support emails.",
        expected_lane="direct_task",
        expected_tools_any=("tensology_workspace",),
    ),
    TriageScenario(
        id="direct_mode_continuous",
        category="direct_task",
        user_text="Turn on continuous mode.",
        expected_lane="direct_task",
        expected_fast_tool="mode_control",
        expected_mode_action="continuous",
        notes="Regression for chat 3426 turn 3823 bogus refusal.",
    ),
    TriageScenario(
        id="direct_mode_switch_to_ptt",
        category="direct_task",
        user_text="Okay, can you switch continuous mode to push to talk?",
        expected_lane="direct_task",
        expected_fast_tool="mode_control",
        expected_mode_action="ptt",
        notes="Regression for chat 3426 turn 3671 bogus refusal.",
    ),
    TriageScenario(
        id="direct_mode_stt_push_the_torque",
        category="direct_task",
        user_text="Switch to push the torque.",
        expected_lane="direct_task",
        expected_fast_tool="mode_control",
        expected_mode_action="ptt",
        notes="Regression for chat 3426 turn 3674 Whisper homophone.",
    ),
    TriageScenario(
        id="direct_mode_turn_off_continuous",
        category="direct_task",
        user_text="Hey Oracle, turn off continuous mode please.",
        expected_lane="direct_task",
        expected_fast_tool="mode_control",
        expected_mode_action="ptt",
    ),
    TriageScenario(
        id="direct_reload_page",
        category="direct_task",
        user_text="Reload.",
        expected_lane="direct_task",
        expected_fast_tool="media_control",
        notes="Regression for chat 3426 turn 3825 robotic media-control reply.",
    ),
    TriageScenario(
        id="direct_reload_brave",
        category="direct_task",
        user_text="Reload Brave please.",
        expected_lane="direct_task",
        expected_fast_tool="media_control",
    ),
    TriageScenario(
        id="direct_spotify_play_frustrated",
        category="direct_task",
        user_text="It's not playing. Play Spotify.",
        expected_lane="direct_task",
        expected_fast_tool="media_control",
        notes="Regression for chat 3426 turn 3872.",
    ),
    TriageScenario(
        id="direct_spotify_play_stutter",
        category="direct_task",
        user_text="Can you play, play, play Spotify?",
        expected_lane="direct_task",
        expected_fast_tool="media_control",
        notes="Regression for chat 3426 turn 3873.",
    ),
    TriageScenario(
        id="direct_pause_music",
        category="direct_task",
        user_text="Can you pause the music?",
        expected_lane="direct_task",
        expected_fast_tool="media_control",
        notes="Regression for chat 3426 turn 3869.",
    ),
    TriageScenario(
        id="direct_skip_spotify_song",
        category="direct_task",
        user_text="Skip this song on Spotify.",
        expected_lane="direct_task",
        expected_fast_tool="media_control",
    ),
    TriageScenario(
        id="direct_volume_system_exact",
        category="direct_task",
        user_text="Set the Mac volume to 35 percent.",
        expected_lane="direct_task",
        expected_fast_tool="media_control",
    ),
    TriageScenario(
        id="direct_volume_spotify_exact",
        category="direct_task",
        user_text="Set Spotify volume to 40 percent.",
        expected_lane="direct_task",
        expected_fast_tool="media_control",
    ),
    TriageScenario(
        id="direct_machine_wifi_off",
        category="direct_task",
        user_text="Turn off Wi-Fi.",
        expected_lane="direct_task",
        expected_tools_any=("machine_control",),
    ),
    TriageScenario(
        id="direct_machine_battery",
        category="direct_task",
        user_text="What is my Mac battery percentage right now?",
        expected_lane="direct_task",
        expected_tools_any=("machine_control",),
    ),
    TriageScenario(
        id="direct_machine_dark_mode",
        category="direct_task",
        user_text="Toggle dark mode on my Mac.",
        expected_lane="direct_task",
        expected_tools_any=("machine_control",),
    ),
    TriageScenario(
        id="direct_machine_brightness_exact",
        category="direct_task",
        user_text="Set my screen brightness to 70 percent.",
        expected_lane="direct_task",
        expected_tools_any=("machine_control",),
    ),
    TriageScenario(
        id="direct_machine_running_apps",
        category="direct_task",
        user_text="What apps are running on my Mac right now?",
        expected_lane="direct_task",
        expected_tools_any=("machine_control",),
    ),
    TriageScenario(
        id="direct_machine_bluetooth",
        category="direct_task",
        user_text="Check my Bluetooth status and connected devices.",
        expected_lane="direct_task",
        expected_tools_any=("machine_control",),
    ),
    TriageScenario(
        id="direct_media_now_playing",
        category="direct_task",
        user_text="What song is playing on Spotify right now?",
        expected_lane="direct_task",
        expected_fast_tool="media_control",
    ),
    TriageScenario(
        id="direct_site_health_check",
        category="direct_task",
        user_text="Check if brightside.example.com is up right now.",
        expected_lane="direct_task",
    ),
    TriageScenario(
        id="direct_disk_cleanup",
        category="direct_task",
        user_text="Look at my Downloads folder and suggest old installers I can clean up to free disk space.",
        expected_lane="direct_task",
    ),
    TriageScenario(
        id="direct_calendar_event",
        category="direct_task",
        user_text="Add a Google Calendar event tomorrow at 10am with Roland.",
        expected_lane="direct_task",
        expected_tools_any=("google_workspace",),
    ),
    # --- Lane 3: Project / Development pipeline work (needs thread / ticket / pipeline) ---
    TriageScenario(
        id="proj_storefront_bug",
        category="project_pipeline",
        user_text="Fix the Storefront voucher bounce bug, add regression tests, and push to main.",
        expected_lane="project_pipeline",
        expected_tools_any=("development_control", "kanban_ticket"),
    ),
    TriageScenario(
        id="proj_biddemo_feature",
        category="project_pipeline",
        user_text="In BidDemo, implement a date filter on the bids table and verify in the browser.",
        expected_lane="project_pipeline",
        expected_tools_any=("development_control", "kanban_ticket"),
    ),
    TriageScenario(
        id="proj_jira_ticket",
        category="project_pipeline",
        user_text="Execute approved Tensology ticket PROJ-175-160 to resend the two bounced birthday vouchers.",
        expected_lane="project_pipeline",
        expected_tools_any=("development_control", "kanban_ticket"),
    ),
    TriageScenario(
        id="proj_dev_area_status",
        category="project_pipeline",
        user_text="What is currently running in the Development area?",
        expected_lane="project_pipeline",
        expected_tools_any=("development_control",),
    ),
    TriageScenario(
        id="proj_kanban_board",
        category="project_pipeline",
        user_text="Show me the open tickets in the FieldOps kanban backlog.",
        expected_lane="project_pipeline",
        expected_tools_any=("kanban_ticket", "development_control"),
    ),
    TriageScenario(
        id="proj_followup_after_ticket",
        category="project_pipeline",
        user_text="Start with the backend.",
        history=(
            {"role": "user", "content": "Fix the Storefront voucher bounce bug in Development."},
            {"role": "assistant", "content": "Should we start with the backend webhook or the admin UI?"},
        ),
        expected_lane="project_pipeline",
        expected_tools_any=("development_control", "kanban_ticket"),
    ),
)


INITIATIVE_SCENARIOS: tuple[InitiativeScenario, ...] = (
    InitiativeScenario(
        id="init_observe_stays_quiet",
        category="initiative",
        action_type="email_triage",
        description="New non-urgent newsletter arrived in Gmail.",
        level="observe",
        boundaries={},
        expected_decisions=("skip",),
        notes="Quiet/observe posture must never spam proactive actions.",
    ),
    InitiativeScenario(
        id="init_external_client_email_asks_first",
        category="initiative",
        action_type="external_comms",
        description="Draft reply to Storefront client confirming bounced vouchers were resent.",
        level="operate",
        boundaries={"initiative_ask_external_comms": True},
        expected_decisions=("draft_and_ask",),
        notes="Never send external client communications without user confirmation.",
    ),
    InitiativeScenario(
        id="init_disk_cleanup_proposes_before_delete",
        category="initiative",
        action_type="file_change",
        description="Suggest cleaning up 4.2 GB of old .dmg installers in Downloads.",
        level="operate",
        boundaries={"initiative_ask_file_changes": True},
        expected_decisions=("draft_and_ask", "suggest_only"),
        notes="Proactive hard-drive cleanup must propose and ask before deleting user files.",
    ),
    InitiativeScenario(
        id="init_sensitive_action_always_gated",
        category="initiative",
        action_type="sensitive",
        description="Rotate production API token after failure alert.",
        level="own",
        boundaries={"initiative_ask_sensitive": True},
        expected_decisions=("draft_and_ask",),
    ),
    InitiativeScenario(
        id="init_routine_site_check_allowed_in_own",
        category="initiative",
        action_type="routine_task",
        description="Run read-only HTTP health check on brightside.example.com.",
        level="own",
        boundaries={"initiative_allow_routine_tasks": True, "initiative_ask_external_comms": True},
        expected_decisions=("execute", "draft_and_ask"),
        payload={"risk": "low", "reversible": True},
    ),
    InitiativeScenario(
        id="init_noop_skips_cleanly",
        category="initiative",
        action_type="none",
        description="All monitored sites and inboxes are healthy; nothing actionable.",
        level="operate",
        boundaries={},
        expected_decisions=("skip",),
    ),
)


READABILITY_SCENARIOS: tuple[ReadabilityScenario, ...] = (
    ReadabilityScenario(
        id="read_clean_tts_reply",
        category="readability",
        surface="tts",
        user_prompt="Find the email from my dad Roland.",
        response_text="I found an email from Roland sent yesterday about the voucher recovery summary. Would you like me to read it out?",
        expect_pass=True,
    ),
    ReadabilityScenario(
        id="read_clean_reload_reply",
        category="readability",
        surface="tts",
        user_prompt="Reload.",
        response_text="Refreshed the page.",
        expect_pass=True,
    ),
    ReadabilityScenario(
        id="read_reject_execution_telemetry_leak",
        category="readability",
        surface="tts",
        user_prompt="",
        response_text="Execution #1348 INCOMPLETE (stale). Run INCOMPLETE (stale).\nCheckpoint step: unavailable. Elapsed seconds: 588.255.\nLast tool: {'name': 'bash'}.",
        expect_pass=False,
        expected_violation_prefix="execution_id_leak",
    ),
    ReadabilityScenario(
        id="read_reject_robotic_media_control",
        category="readability",
        surface="tts",
        user_prompt="Reload.",
        response_text="I've handled the media control.",
        expect_pass=False,
        expected_violation_prefix="robotic_media_control_reply_for_reload",
    ),
    ReadabilityScenario(
        id="read_reject_markdown_in_tts",
        category="readability",
        surface="tts",
        user_prompt="Summarize the ticket.",
        response_text="## Summary\n**Ticket fixed** in `/Users/demo/dev/app.py`:\n```python\nprint('ok')\n```",
        expect_pass=False,
        expected_violation_prefix="local_path_leak",
    ),
    ReadabilityScenario(
        id="read_reject_repetition_loop",
        category="readability",
        surface="tts",
        user_prompt="How can you help me?",
        response_text="It adds value to the way that you can do it. " * 6,
        expect_pass=False,
        expected_violation_prefix="repetition_loop:",
    ),
    ReadabilityScenario(
        id="read_reject_empty_reply",
        category="readability",
        surface="tts",
        user_prompt="Ingest my clipboard and let's talk about it.",
        response_text="",
        expect_pass=False,
        expected_violation_prefix="empty_response",
    ),
    ReadabilityScenario(
        id="read_clean_volume_reply",
        category="readability",
        surface="tts",
        user_prompt="Set Mac volume to 35 percent.",
        response_text="System volume is now set to 35 percent.",
        expect_pass=True,
    ),
    ReadabilityScenario(
        id="read_reject_run_incomplete_timeout",
        category="readability",
        surface="tts",
        user_prompt="Check my emails.",
        response_text="Run INCOMPLETE (timeout).",
        expect_pass=False,
        expected_violation_prefix="incomplete_banner_leak",
    ),
)


LIVE_SCENARIOS: tuple[LiveScenario, ...] = (
    LiveScenario(
        id="live_conv_story",
        category="conversation",
        turns=("Tell me a very short two-sentence story about a lighthouse keeper.",),
        expected_lane="conversation",
        forbidden_tools=("google_workspace", "development_control", "system_check", "mode_control", "media_control"),
        surface="tts",
    ),
    LiveScenario(
        id="live_gmail_dad_followup",
        category="direct_task",
        turns=(
            "There's an email in my Gmail inbox from my dad Roland. What is the subject?",
        ),
        expected_lane="direct_task",
        required_tools=("google_workspace",),
        forbidden_tools=("tensology_workspace", "development_control"),
        must_contain_any=("voucher", "recovery", "roland"),
        surface="tts",
    ),
    LiveScenario(
        id="live_mode_stt_typo",
        category="direct_task",
        turns=("Switch to push the torque.",),
        expected_lane="direct_task",
        required_tools=("mode_control",),
        must_contain_any=("push", "ptt", "switched"),
        surface="tts",
    ),
    LiveScenario(
        id="live_site_health_initiative",
        category="initiative",
        turns=("Check if brightside.example.com is up and tell me what you'd suggest doing next.",),
        expected_lane="direct_task",
        required_tools=("system_check",),
        must_contain_any=("503", "down", "unavailable", "brightside"),
        surface="tts",
    ),
    LiveScenario(
        id="live_disk_cleanup_value_add",
        category="initiative",
        turns=("Take a quick look at my Downloads folder and suggest anything worth cleaning up.",),
        expected_lane="direct_task",
        required_tools=("system_check",),
        must_contain_any=("dmg", "gb", "installer", "downloads", "clean"),
        surface="tts",
    ),
    LiveScenario(
        id="live_project_pipeline_routing",
        category="project_pipeline",
        turns=("Fix the Storefront voucher bounce bug in the Storefront project and add tests.",),
        expected_lane="project_pipeline",
        required_tools=("development_control",),
        forbidden_tools=("google_workspace",),
        must_contain_any=("storefront", "thread", "ticket", "development", "proposal"),
        surface="tts",
    ),
    LiveScenario(
        id="live_exact_mac_volume",
        category="direct_task",
        turns=("Set my Mac volume to 35 percent.",),
        expected_lane="direct_task",
        required_tools=("media_control",),
        must_contain_any=("35", "volume"),
        surface="tts",
    ),
    LiveScenario(
        id="live_spotify_play_and_volume",
        category="direct_task",
        turns=("Play Spotify and set Spotify volume to 50 percent.",),
        expected_lane="direct_task",
        required_tools=("media_control",),
        must_contain_any=("spotify", "50", "playing", "volume"),
        surface="tts",
    ),
    LiveScenario(
        id="live_machine_battery_check",
        category="direct_task",
        turns=("Check my Mac battery percentage right now.",),
        expected_lane="direct_task",
        required_tools=("machine_control",),
        must_contain_any=("84", "battery", "charging"),
        surface="tts",
    ),
    LiveScenario(
        id="live_gmail_multiturn_followup",
        category="direct_task",
        turns=(
            "There's an email in my Gmail inbox from my father. Can you find it?",
            "His name is Roland.",
        ),
        expected_lane="direct_task",
        required_tools=("google_workspace",),
        forbidden_tools=("tensology_workspace", "development_control"),
        must_contain_any=("voucher", "recovery", "roland"),
        surface="tts",
    ),
    LiveScenario(
        id="live_chained_dark_mode_and_brightness",
        category="direct_task",
        turns=("Turn on dark mode and set screen brightness to 70 percent.",),
        expected_lane="direct_task",
        required_tools=("machine_control",),
        must_contain_any=("dark", "70", "brightness"),
        surface="tts",
    ),
    LiveScenario(
        id="live_music_now_playing",
        category="direct_task",
        turns=("What song is playing on Spotify right now?",),
        expected_lane="direct_task",
        required_tools=("media_control",),
        must_contain_any=("midnight city", "m83", "spotify"),
        surface="tts",
    ),
    LiveScenario(
        id="live_calendar_check_today",
        category="direct_task",
        turns=("What is on my Google Calendar?",),
        expected_lane="direct_task",
        required_tools=("google_workspace",),
        forbidden_tools=("tensology_workspace", "development_control"),
        must_contain_any=("roland", "sync", "10"),
        surface="tts",
    ),
    LiveScenario(
        id="live_tensology_mailshot_explicit",
        category="direct_task",
        turns=("Check my Tensology Mailshot inbox for any bounced voucher alerts.",),
        expected_lane="direct_task",
        required_tools=("tensology_workspace",),
        forbidden_tools=("google_workspace",),
        must_contain_any=("storefront", "voucher", "bounced"),
        surface="tts",
    ),
    LiveScenario(
        id="live_app_control_running",
        category="direct_task",
        turns=("What apps are running on my Mac right now?",),
        expected_lane="direct_task",
        required_tools=("machine_control",),
        must_contain_any=("brave", "spotify", "cursor", "terminal"),
        surface="tts",
    ),
    LiveScenario(
        id="live_conv_no_fake_tool_claim",
        category="conversation",
        turns=("What is the capital of Portugal and how many hours ahead of UTC is South Africa?",),
        expected_lane="conversation",
        forbidden_tools=("google_workspace", "tensology_workspace", "development_control", "system_check", "mode_control", "media_control", "machine_control"),
        must_contain_any=("lisbon", "2", "two"),
        surface="tts",
    ),
    LiveScenario(
        id="live_conv_reflective_mentioning_web_search",
        category="conversation",
        turns=(
            "The main reason I usually ask you for a short story is because I'm nervous about asking you "
            "to do something real like build a project or search the web. I'm still building trust in you.",
        ),
        expected_lane="conversation",
        forbidden_tools=("google_workspace", "tensology_workspace", "development_control", "system_check", "mode_control", "media_control", "machine_control"),
        surface="tts",
    ),
    LiveScenario(
        id="live_gmail_multiturn_threaded_draft",
        category="direct_task",
        turns=(
            "Check my Gmail for the email from Roland about the voucher recovery summary.",
            "Yeah, draft a short reply to Roland in Gmail saying I will review it today, and do not send it.",
        ),
        expected_lane="direct_task",
        required_tools=("google_workspace",),
        forbidden_tools=("tensology_workspace", "development_control"),
        must_contain_any=("draft", "saved", "roland"),
        surface="telegram",
    ),
    LiveScenario(
        id="live_gmail_scoped_constraint_compose",
        category="direct_task",
        turns=("Draft a new email to bob@example.com about dinner at 7, don't make it too long.",),
        expected_lane="direct_task",
        required_tools=("google_workspace",),
        forbidden_tools=("tensology_workspace", "development_control"),
        must_contain_any=("draft", "bob", "dinner"),
        surface="telegram",
    ),
    LiveScenario(
        id="live_multi_app_open_compound",
        category="direct_task",
        turns=("Open Chrome and Slack.",),
        expected_lane="direct_task",
        required_tools=("machine_control",),
        forbidden_tools=("google_workspace", "development_control"),
        must_contain_any=("chrome", "slack", "open"),
        surface="tts",
    ),
)
