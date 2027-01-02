"""Tool discovery, RequestToolTool callback wiring, and per-turn tool filtering."""
import json
import logging
import re


logger = logging.getLogger(__name__)


class ToolWiringMixin:
    def _wire_request_tool_callback(self):
        """Set the RequestToolTool injection callback on the cached instance.

        The callback fuzzy-matches the query against TOOL_REGISTRY keys and
        TOOL_DESCRIPTIONS values, then injects the matched tool into the
        session's active tool set (``self._tools`` / ``self._tools_dict``).
        """
        def _expose_runtime_tool(tool) -> None:
            if tool.name not in self._tools_dict:
                self._tools.append(tool)
                self._tools_dict[tool.name] = tool
            sticky_names = set(getattr(self, "_sticky_tool_names", set()))
            sticky_names.add(tool.name)
            self._sticky_tool_names = sticky_names
            self._last_built_tool_name = tool.name

        build_tool = self._tools_dict.get("build_tool")
        if build_tool is not None:
            object.__setattr__(build_tool, "_on_tool_built", _expose_runtime_tool)

        cdt = self._tools_dict.get("call_domain_tool")
        if cdt is not None:
            def _dispatch_domain_sync(target_name: str, inner_args: dict):
                target = self._tools_dict.get(target_name)
                if target is None:
                    return f"Error: Tool '{target_name}' is not available. Call request_tool(text='{target_name}') first."
                if hasattr(self, "_normalize_tool_kwargs_for_execution"):
                    safe_kwargs, arg_error = self._normalize_tool_kwargs_for_execution(target, inner_args)
                    if arg_error:
                        return arg_error
                elif hasattr(self, "_normalize_tool_kwargs"):
                    safe_kwargs = self._normalize_tool_kwargs(target, inner_args)
                else:
                    safe_kwargs = dict(inner_args or {})
                return target._run(**safe_kwargs)

            object.__setattr__(cdt, "_dispatcher", _dispatch_domain_sync)

        rtt = self._tools_dict.get("request_tool")
        if rtt is None:
            return

        def _on_tool_requested(query: str) -> tuple[bool, str, bool]:
            from distr.core.agent.tools.loader import (
                TOOL_REGISTRY,
                TOOL_DESCRIPTIONS,
                _get_tool_class,
                _tool_cache,
                list_all_cached_tool_instances,
            )
            from distr.core.agent.tool_telemetry import log_request_tool_event

            _mn = getattr(self, "_model_name", None)
            qnorm = (query or "").strip()
            qlow = qnorm.lower()

            latest_user_text = ""
            for message in reversed(getattr(self, "_messages", []) or []):
                if message.get("role") == "user":
                    latest_user_text = str(message.get("content") or "")
                    break
            mail_context = f"{latest_user_text} {qnorm}".lower()
            from distr.core.agent.tool_relevance import (
                TENSOLOGY_MAIL_KEYWORDS,
                explicit_mail_providers,
                mail_delete_request,
            )

            mail_delete_intent = mail_delete_request(mail_context)
            mail_read_intent = (
                not mail_delete_intent
                and any(token in mail_context for token in ("mail", "email", "inbox"))
                and any(
                    token in mail_context
                    for token in (
                        "check", "read", "show", "list", "new", "unread", "inbox",
                        "fetch", "get", "latest", "body", "thread", "conversation",
                    )
                )
                and not any(token in mail_context for token in ("send", "draft", "reply", "write"))
            )
            mail_detail_intent = any(
                token in mail_context
                for token in ("fetch", "get", "latest", "body", "full", "whole", "complete", "entire", "thread", "conversation")
            )
            mail_thread_intent = any(token in mail_context for token in ("thread", "conversation"))

            def _execute_mail_reads(tool_names: tuple[str, ...]) -> tuple[bool, str, bool]:
                """Execute a read request now when a model unnecessarily asks for an active mail tool."""
                results = {}
                for tool_name in tool_names:
                    tool = self._tools_dict.get(tool_name) or _tool_cache.get(tool_name)
                    if tool is None:
                        results[tool_name] = "Not connected or unavailable."
                        continue
                    if tool_name == "tensology_workspace":
                        arguments = (
                            {
                                "action": "read_latest_mail",
                                "params": {"folder": "inbox", "include_thread": mail_thread_intent},
                            }
                            if mail_detail_intent
                            else {"action": "list_mail", "params": {"folder": "inbox", "limit": 10}}
                        )
                    else:
                        arguments = {"action": "check_inbox", "params": {"query": "in:inbox", "max_results": 10}}
                    try:
                        normalizer = getattr(self, "_normalize_tool_kwargs_for_execution", None)
                        if callable(normalizer):
                            safe_arguments, arg_error = normalizer(tool, arguments)
                            if arg_error:
                                results[tool_name] = arg_error
                                continue
                        else:
                            fallback = getattr(self, "_normalize_tool_kwargs", None)
                            safe_arguments = fallback(tool, arguments) if callable(fallback) else arguments
                        from distr.core.agent.services.llm.tool_execution_policy import (
                            remember_successful_tool_call, tool_execution_block_reason,
                        )

                        result = tool_execution_block_reason(self, tool_name, safe_arguments, latest_user_text)
                        if not result:
                            result = str(tool._run(**safe_arguments))
                            remember_successful_tool_call(self, tool_name, safe_arguments, latest_user_text, result)
                    except Exception as exc:
                        result = f"Error executing tool: {exc}"
                    results[tool_name] = result
                    try:
                        from distr.core.agent.tool_audit import record_tool_execution

                        chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
                        from distr.core.agent.services.llm.tool_execution_policy import sanitized_tool_arguments

                        record_tool_execution(
                            chat_id,
                            tool_name,
                            result,
                            event_queue=self.event_queue,
                            metadata={"arguments": sanitized_tool_arguments(safe_arguments)},
                        )
                    except Exception:
                        logger.debug("Could not audit delegated mail read", exc_info=True)
                msg = "Mailbox read results (summarize by source):\n" + json.dumps(results, ensure_ascii=False)
                log_request_tool_event(
                    query=qnorm,
                    success=True,
                    injected_tool_name=",".join(tool_names),
                    model_name=_mn,
                    injection_performed=False,
                    message="Executed provider-aware mailbox read.",
                )
                return (True, msg, False)

            if not qnorm:
                msg = "Provide a tool name or short description of the capability you need."
                log_request_tool_event(
                    query="",
                    success=False,
                    model_name=_mn,
                    message=msg,
                )
                return (False, msg, False)

            try:
                from rapidfuzz import fuzz
            except ImportError:
                try:
                    from thefuzz import fuzz
                except ImportError:
                    try:
                        from fuzzywuzzy import fuzz
                    except ImportError:
                        log_request_tool_event(
                            query=qnorm,
                            success=False,
                            model_name=_mn,
                            message="Fuzzy matching library not available.",
                        )
                        return (False, "Fuzzy matching library not available.", False)

            if not TOOL_REGISTRY:
                msg = "No tools are registered in this build."
                log_request_tool_event(
                    query=qnorm,
                    success=False,
                    model_name=_mn,
                    message=msg,
                )
                return (False, msg, False)

            try:
                from distr.core.agent.tool_intents import forced_tool_names_for_text

                forced_names = forced_tool_names_for_text(
                    f"{latest_user_text} {qnorm}".strip()
                )
            except Exception:
                forced_names = []
            for forced_name in forced_names:
                if forced_name in {"request_tool", "build_tool"}:
                    continue
                forced_tool = self._tools_dict.get(forced_name) or _tool_cache.get(forced_name)
                if forced_tool is None:
                    continue
                injected = forced_tool.name not in self._tools_dict
                if injected:
                    self._tools.append(forced_tool)
                    self._tools_dict[forced_tool.name] = forced_tool
                sticky_names = set(getattr(self, "_sticky_tool_names", set()))
                newly_exposed = forced_tool.name not in sticky_names
                sticky_names.add(forced_tool.name)
                self._sticky_tool_names = sticky_names
                exposure = "is now exposed" if newly_exposed else "is already exposed"
                msg = (
                    f"The existing '{forced_tool.name}' tool {exposure} for this request. "
                    "Use it directly and do not build a replacement capability."
                )
                log_request_tool_event(
                    query=qnorm,
                    success=True,
                    injected_tool_name=forced_tool.name,
                    model_name=_mn,
                    injection_performed=newly_exposed,
                    message=msg,
                )
                return (True, msg, newly_exposed)

            # Deterministic provider-aware mail routing. Explicit Tensology or
            # Mailshot requests must never be swallowed by the legacy Gmail
            # catch-all, while negated mentions ("Gmail, not Mailshot") honor
            # the positively requested provider.
            explicit_tensology_mail, explicit_google_mail = explicit_mail_providers(mail_context)
            if explicit_tensology_mail and not explicit_google_mail:
                if mail_read_intent:
                    return _execute_mail_reads(("tensology_workspace",))
                tensology_tool = self._tools_dict.get("tensology_workspace") or _tool_cache.get("tensology_workspace")
                if tensology_tool is not None:
                    injected = tensology_tool.name not in self._tools_dict
                    if injected:
                        self._tools.append(tensology_tool)
                        self._tools_dict[tensology_tool.name] = tensology_tool
                        self._sticky_tool_names = set(getattr(self, "_sticky_tool_names", set()))
                        self._sticky_tool_names.add(tensology_tool.name)
                    msg = (
                        "Use 'tensology_workspace' with action='delete_mail' for one confirmed Mailshot "
                        "record ID. Use list_mail with a targeted search if you need to find the ID."
                        if mail_delete_intent else
                        "Use 'tensology_workspace' for this mailbox request. "
                        "Use action='list_mail' to inspect the inbox and 'read_mail' for one message."
                    )
                    log_request_tool_event(
                        query=qnorm,
                        success=True,
                        injected_tool_name="tensology_workspace",
                        model_name=_mn,
                        injection_performed=injected,
                        message=msg,
                    )
                    return (True, msg, injected)

            if mail_read_intent and explicit_google_mail:
                return _execute_mail_reads(("google_workspace",))

            if mail_read_intent:
                return _execute_mail_reads(("tensology_workspace", "google_workspace"))

            if mail_delete_intent and not explicit_google_mail:
                return (
                    False,
                    "Resolve the exact message and mailbox from the conversation first. If ambiguous, ask which email to move to Bin.",
                    False,
                )

            # Explicit Gmail and otherwise-unspecified email retain the existing
            # Google Workspace route for backwards compatibility.
            gmail_query_tokens = ("gmail", "email", "inbox", "google workspace")
            if any(token in qlow for token in gmail_query_tokens):
                gw_tool = self._tools_dict.get("google_workspace")
                if gw_tool is not None:
                    msg = (
                        "For Gmail and email requests, use 'google_workspace' directly. "
                        "It is already available in your active set."
                    )
                    log_request_tool_event(
                        query=qnorm,
                        success=True,
                        injected_tool_name="google_workspace",
                        model_name=_mn,
                        injection_performed=False,
                        message=msg,
                    )
                    return (True, msg, False)

                cached_gw_tool = _tool_cache.get("google_workspace")
                if cached_gw_tool is not None:
                    self._tools.append(cached_gw_tool)
                    self._tools_dict[cached_gw_tool.name] = cached_gw_tool
                    if not hasattr(self, "_sticky_tool_names"):
                        self._sticky_tool_names = set()
                    self._sticky_tool_names.add(cached_gw_tool.name)
                    msg = (
                        "Tool 'google_workspace' is now available. "
                        "Please retry your Gmail/email request."
                    )
                    log_request_tool_event(
                        query=qnorm,
                        success=True,
                        injected_tool_name="google_workspace",
                        model_name=_mn,
                        injection_performed=True,
                        message=msg,
                    )
                    return (True, msg, True)

            # Google Calendar / scheduling (request_tool fuzzy match often misses GoogleWorkspaceTool).
            calendar_routing_tokens = (
                "google calendar",
                "gcal",
                "calendar event",
                "calendar events",
                "event creation",
                "create calendar",
                "bulk event",
                "recurring event",
                "create events",
            )
            if any(token in qlow for token in calendar_routing_tokens) or (
                "calendar" in qlow and any(
                    w in qlow
                    for w in (
                        "create", "event", "schedule", "bulk", "recurring", "recurrence",
                        "recursive", "delete", "remove", "update", "reminder",
                    )
                )
            ):
                gw_tool = self._tools_dict.get("google_workspace")
                if gw_tool is not None:
                    msg = (
                        "For Google Calendar (create/update/delete/read events, recurring series, reminders, schedules), "
                        "use the 'google_workspace' tool directly. For repeating events use create_calendar_event or "
                        "update_calendar_event with recurrence (e.g. ['RRULE:FREQ=DAILY']) and native reminders (e.g. 10). "
                        "For several slots in one step use action='create_calendar_events_batch' with params.events. "
                        "For deleting events use delete_calendar_event (with delete_series=true for a recurring series), "
                        "delete_calendar_events_batch with known event_ids, or delete_calendar_events_matching "
                        "(PREFERRED for removing many matching events like a multi-week protocol — pass summary_prefix, "
                        "summary_contains, or query plus optional time_min/time_max and dry_run=true to preview without "
                        "listing hundreds of IDs). Reads: get_calendar_event / get_calendar_events "
                        "(supports query, summary_prefix, summary_contains, compact, and single_events=false) / "
                        "get_schedule_tomorrow / get_schedule_this_week. "
                        "Tool is already in your active set."
                    )
                    log_request_tool_event(
                        query=qnorm,
                        success=True,
                        injected_tool_name="google_workspace",
                        model_name=_mn,
                        injection_performed=False,
                        message=msg,
                    )
                    return (True, msg, False)

                cached_gw_tool = _tool_cache.get("google_workspace")
                if cached_gw_tool is not None:
                    self._tools.append(cached_gw_tool)
                    self._tools_dict[cached_gw_tool.name] = cached_gw_tool
                    if not hasattr(self, "_sticky_tool_names"):
                        self._sticky_tool_names = set()
                    self._sticky_tool_names.add(cached_gw_tool.name)
                    msg = (
                        "Tool 'google_workspace' is now available for Google Calendar and other Workspace APIs. "
                        "Use create_calendar_event / update_calendar_event with recurrence (e.g. ['RRULE:FREQ=DAILY']) "
                        "and reminders (e.g. 10). For multiple events use create_calendar_events_batch (events=[...]) "
                        "or delete_calendar_events_batch (event_ids=[...]). For bulk-deleting many matching events "
                        "(e.g. a multi-week protocol) use delete_calendar_events_matching with summary_prefix, "
                        "summary_contains, or query (and optional time_min/time_max, dry_run=true) instead of copying "
                        "hundreds of IDs. For recurring series deletion pass delete_series=true to delete_calendar_event. "
                        "Reads: get_calendar_event / get_calendar_events (supports query, summary_prefix, "
                        "summary_contains, compact, and single_events=false)."
                    )
                    log_request_tool_event(
                        query=qnorm,
                        success=True,
                        injected_tool_name="google_workspace",
                        model_name=_mn,
                        injection_performed=True,
                        message=msg,
                    )
                    return (True, msg, True)

            # Screen capture / vision: fuzzy match often misses ScreenshotAnalyzerTool.
            screenshot_routing_tokens = (
                "screenshot",
                "screen capture",
                "screen shot",
                "screen interaction",
                "capture screen",
                "see my screen",
                "what do you see",
                "look at my screen",
                "see what i'm looking",
                "see what i am looking",
            )
            wants_screenshot_tool = any(token in qlow for token in screenshot_routing_tokens) or (
                "screen" in qlow
                and any(word in qlow for word in ("click", "see", "look", "capture", "shot", "assist"))
            )
            if wants_screenshot_tool:
                sa_tool = self._tools_dict.get("screenshot_analyzer")
                if sa_tool is not None:
                    # ``_tools_dict`` is the full session cache. The semantic
                    # retriever may still have omitted screenshot_analyzer from
                    # the schemas sent for this model round. Make the cached
                    # tool sticky so the provider refresh immediately below can
                    # expose it on the next tool round.
                    sticky_names = set(getattr(self, "_sticky_tool_names", set()))
                    newly_exposed = sa_tool.name not in sticky_names
                    if newly_exposed:
                        sticky_names.add(sa_tool.name)
                        self._sticky_tool_names = sticky_names
                        msg = (
                            "Tool 'screenshot_analyzer' is now exposed for this request. "
                            "Call it directly on the next tool round."
                        )
                    else:
                        msg = (
                            "Tool 'screenshot_analyzer' is already exposed for this request. "
                            "Call it directly."
                        )
                    log_request_tool_event(
                        query=qnorm,
                        success=True,
                        injected_tool_name="screenshot_analyzer",
                        model_name=_mn,
                        injection_performed=newly_exposed,
                        message=msg,
                    )
                    return (True, msg, newly_exposed)

                cached_sa_tool = _tool_cache.get("screenshot_analyzer")
                if cached_sa_tool is not None:
                    self._tools.append(cached_sa_tool)
                    self._tools_dict[cached_sa_tool.name] = cached_sa_tool
                    if not hasattr(self, "_sticky_tool_names"):
                        self._sticky_tool_names = set()
                    self._sticky_tool_names.add(cached_sa_tool.name)
                    msg = (
                        "Tool 'screenshot_analyzer' is now available. "
                        "Call it to capture and analyze the screen."
                    )
                    log_request_tool_event(
                        query=qnorm,
                        success=True,
                        injected_tool_name="screenshot_analyzer",
                        model_name=_mn,
                        injection_performed=True,
                        message=msg,
                    )
                    return (True, msg, True)

            # Workflow questions: models often call request_tool with vague text instead of get_workflow.
            wf_topic = "workflow" in qlow or "automation" in qlow
            wf_detail = any(
                t in qlow
                for t in (
                    "step",
                    "pause",
                    "wait",
                    "confirm",
                    "approval",
                    "stuck",
                    "running",
                )
            )
            if wf_topic and wf_detail:
                for tn in ("get_workflow", "list_workflows"):
                    existing = self._tools_dict.get(tn)
                    if existing is not None:
                        msg = (
                            f"Use the '{tn}' tool directly — it is already in your active set. "
                            "Pass workflow_id from REFERENCE or from list_workflows."
                        )
                        log_request_tool_event(
                            query=qnorm,
                            success=True,
                            injected_tool_name=tn,
                            model_name=_mn,
                            injection_performed=False,
                            message=msg,
                        )
                        return (True, msg, False)
                    cached = _tool_cache.get(tn)
                    if cached is not None:
                        self._tools.append(cached)
                        self._tools_dict[cached.name] = cached
                        if not hasattr(self, "_sticky_tool_names"):
                            self._sticky_tool_names = set()
                        self._sticky_tool_names.add(cached.name)
                        msg = (
                            f"Tool '{tn}' is now available. "
                            "Call it with workflow_id from REFERENCE or list_workflows."
                        )
                        log_request_tool_event(
                            query=qnorm,
                            success=True,
                            injected_tool_name=tn,
                            model_name=_mn,
                            injection_performed=True,
                            message=msg,
                        )
                        return (True, msg, True)

            # Kanban / ticket boards: models request create_ticket by its tool
            # name and actions, but fuzzy match scores registry class names
            # (KanbanTicketTool is one unsplit token) and often misses.
            ticket_routing_tokens = (
                "create_ticket",
                "list_tickets",
                "list_boards",
                "list_jira_tickets",
                "list_trello_tickets",
                "list_external_tickets",
                "move_ticket",
                "delete_ticket",
                "update_ticket",
                "get_ticket",
                "list tickets",
                "show tickets",
                "read tickets",
                "fetch tickets",
                "list boards",
                "jira tickets",
                "trello tickets",
                "jira",
                "trello",
                "kanban",
                "ticket board",
                "board tickets",
                "move ticket",
                "delete ticket",
                "update ticket",
                "merge ticket",
                "merge tickets",
                "kanban board operations",
            )
            if any(token in qlow for token in ticket_routing_tokens):
                tn = "create_ticket"
                existing = self._tools_dict.get(tn)
                if existing is not None:
                    sticky_names = set(getattr(self, "_sticky_tool_names", set()))
                    newly_exposed = tn not in sticky_names
                    if newly_exposed:
                        sticky_names.add(tn)
                        self._sticky_tool_names = sticky_names
                        msg = (
                            f"Tool '{tn}' is now exposed for this request. "
                            "For board or ticket listing/management call it directly with "
                            "action='list_boards', 'list_tickets', 'list_jira_tickets', "
                            "'list_trello_tickets', 'move_ticket', 'update_ticket', "
                            "'delete_ticket', or 'merge_ticket' with keep_id and duplicate_id."
                        )
                    else:
                        msg = (
                            f"Use the '{tn}' tool directly — it is already in your active set. "
                            "For board work use action='list_boards', 'list_tickets', "
                            "'list_jira_tickets', 'list_trello_tickets', 'move_ticket', "
                            "'update_ticket', 'delete_ticket', or 'merge_ticket' "
                            "with keep_id and duplicate_id."
                        )
                    log_request_tool_event(
                        query=qnorm,
                        success=True,
                        injected_tool_name=tn,
                        model_name=_mn,
                        injection_performed=newly_exposed,
                        message=msg,
                    )
                    return (True, msg, newly_exposed)
                cached = _tool_cache.get(tn)
                if cached is not None:
                    self._tools.append(cached)
                    self._tools_dict[cached.name] = cached
                    if not hasattr(self, "_sticky_tool_names"):
                        self._sticky_tool_names = set()
                    self._sticky_tool_names.add(cached.name)
                    msg = (
                        f"Tool '{tn}' is now available for ticket board operations. "
                        "Call it with action='list_boards', 'list_tickets', "
                        "'list_jira_tickets', 'list_trello_tickets', 'move_ticket', "
                        "'update_ticket', 'delete_ticket', or 'merge_ticket' "
                        "with keep_id and duplicate_id."
                    )
                    log_request_tool_event(
                        query=qnorm,
                        success=True,
                        injected_tool_name=tn,
                        model_name=_mn,
                        injection_performed=True,
                        message=msg,
                    )
                    return (True, msg, True)

            # Score against registry keys, tool names, and description values
            class_to_tool_name: dict[str, str] = {}
            for cached_tool in list_all_cached_tool_instances():
                class_to_tool_name[type(cached_tool).__name__] = cached_tool.name

            def _ident_phrase(value: str) -> str:
                spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", value or "")
                return spaced.replace("_", " ")

            scores: list[tuple[str, int]] = []
            for class_name in TOOL_REGISTRY:
                if class_name in {"BuildToolTool", "RequestToolTool"} and qlow not in {
                    "build_tool",
                    "buildtooltool",
                    "request_tool",
                    "requesttooltool",
                }:
                    continue
                name_score = fuzz.token_set_ratio(qlow, class_name.lower())
                desc = TOOL_DESCRIPTIONS.get(class_name, "")
                desc_score = fuzz.token_set_ratio(qlow, desc.lower()) if desc else 0
                tool_name = class_to_tool_name.get(class_name, "")
                tool_name_score = 0
                if tool_name:
                    tool_name_score = max(
                        fuzz.token_set_ratio(qlow, tool_name.lower()),
                        fuzz.token_set_ratio(qlow, _ident_phrase(tool_name).lower()),
                    )
                best = max(name_score, desc_score, tool_name_score)
                if class_name == "GetWorkflowTool" and wf_topic and wf_detail:
                    best = min(100, best + 28)
                if class_name == "GoogleWorkspaceTool" and (
                    "calendar" in qlow
                    or "gcal" in qlow
                    or "schedule" in qlow
                    or "recurring" in qlow
                ):
                    best = min(100, best + 24)
                if class_name == "ScreenshotAnalyzerTool" and wants_screenshot_tool:
                    best = min(100, best + 30)
                if class_name == "MouseMovementTool" and (
                    any(token in qlow for token in ("mouse", "cursor", "pointer"))
                    and any(
                        token in qlow
                        for token in ("move", "movement", "direction", "left", "right", "up", "down")
                    )
                ):
                    best = 100
                scores.append((class_name, best))

            scores.sort(key=lambda x: x[1], reverse=True)

            if scores and scores[0][1] >= 75:
                matched_class = scores[0][0]
                best_score = scores[0][1]
                # Resolve by imported class — avoids collisions on duplicate short __name__
                matched_tool = None
                try:
                    expected_cls = _get_tool_class(matched_class)
                except Exception as exc:
                    logger.debug(
                        "request_tool: cannot import class %r: %s",
                        matched_class,
                        exc,
                    )
                    expected_cls = None
                if expected_cls is not None:
                    for tool in list_all_cached_tool_instances():
                        if isinstance(tool, expected_cls):
                            matched_tool = tool
                            break

                if matched_tool is None:
                    msg = f"Tool '{matched_class}' found in registry but not in cache."
                    log_request_tool_event(
                        query=qnorm,
                        success=False,
                        matched_registry_class=matched_class,
                        fuzzy_score=best_score,
                        top_candidates=[n for n, _ in scores[:5]],
                        model_name=_mn,
                        message=msg,
                    )
                    return (False, msg, False)

                # ``_tools_dict`` is the full session cache, not necessarily the
                # smaller schema set exposed to this model request. Mark a cached
                # match sticky so the provider can expose it on the next tool round.
                if matched_tool.name in self._tools_dict:
                    from distr.core.agent.services.llm.kv_prompt_compiler import (
                        format_single_tool_hint,
                        is_kv_frozen_tools_enabled,
                    )

                    sticky_names = set(getattr(self, "_sticky_tool_names", set()))
                    newly_exposed = matched_tool.name not in sticky_names
                    if newly_exposed:
                        sticky_names.add(matched_tool.name)
                        self._sticky_tool_names = sticky_names
                    if is_kv_frozen_tools_enabled(self):
                        hint = format_single_tool_hint(matched_tool)
                        msg = (
                            f"Tool '{matched_tool.name}' is unlocked. Invoke it on the next round via "
                            f"call_domain_tool(tool_name='{matched_tool.name}', arguments={{...}}).\nSchema: {hint}"
                        )
                    elif newly_exposed:
                        msg = (
                            f"Tool '{matched_tool.name}' is now exposed for this request. "
                            "Call it directly on the next tool round."
                        )
                    else:
                        msg = (
                            f"Tool '{matched_tool.name}' is already exposed for this request. "
                            "Call it directly."
                        )
                    log_request_tool_event(
                        query=qnorm,
                        success=True,
                        matched_registry_class=matched_class,
                        injected_tool_name=matched_tool.name,
                        fuzzy_score=best_score,
                        model_name=_mn,
                        injection_performed=newly_exposed,
                        message=msg,
                    )
                    return (True, msg, newly_exposed)

                self._tools.append(matched_tool)
                self._tools_dict[matched_tool.name] = matched_tool
                if not hasattr(self, "_sticky_tool_names"):
                    self._sticky_tool_names = set()
                self._sticky_tool_names.add(matched_tool.name)

                log_request_tool_event(
                    query=qnorm,
                    success=True,
                    matched_registry_class=matched_class,
                    injected_tool_name=matched_tool.name,
                    fuzzy_score=best_score,
                    model_name=_mn,
                    injection_performed=True,
                    message=f"Tool '{matched_tool.name}' is now available.",
                )
                return (
                    True,
                    f"Tool '{matched_tool.name}' is now available. Please retry your task.",
                    True,
                )

            # No match: compile the missing capability once, freeze it, expose
            # it to the current request, and let the next tool round call it.
            # Existing tools always win because this path runs only after the
            # native fuzzy matcher fails its confidence threshold.
            build_request_text = latest_user_text or qnorm
            try:
                from distr.core.agent.tool_intents import forced_tool_names_for_text

                build_authorized = "build_tool" in forced_tool_names_for_text(
                    build_request_text
                )
            except Exception:
                build_authorized = False
            if build_tool is not None and len(qnorm) >= 8 and build_authorized:
                build_result = str(build_tool._run(request=qnorm))
                if not build_result.lower().startswith("error"):
                    injected_name = str(getattr(self, "_last_built_tool_name", "") or "build_tool")
                    msg = (
                        f"{build_result} Call '{injected_name}' on the next tool round."
                    )
                    log_request_tool_event(
                        query=qnorm,
                        success=True,
                        injected_tool_name=injected_name,
                        fuzzy_score=scores[0][1] if scores else None,
                        top_candidates=[name for name, _ in scores[:5]],
                        model_name=_mn,
                        injection_performed=True,
                        message=msg,
                    )
                    return (True, msg, True)

            # No match and compilation failed or was not appropriate.
            top_5 = [name for name, _ in scores[:5]]
            msg = f"Tool not found. Closest matches: {', '.join(top_5)}"
            log_request_tool_event(
                query=qnorm,
                success=False,
                fuzzy_score=scores[0][1] if scores else None,
                top_candidates=top_5,
                model_name=_mn,
                message=msg,
            )
            return (False, msg, False)

        object.__setattr__(rtt, "_on_tool_requested", _on_tool_requested)

    def _get_filtered_tools(self, last_user_message: str = None):
        """Return tools filtered by semantic retriever with sticky-tools support.

        This is the single entry point for tool filtering across ALL providers.

        The sticky set contains only tools that were injected via RequestToolTool
        during this session (i.e. tools in self._tools_dict that are NOT in the
        original tool cache).  This ensures retrieval actually reduces the tool
        count while preserving on-demand injections.
        """
        from distr.core.agent.services.llm.oracle_context import strip_rag_block

        last_user_message = strip_rag_block(last_user_message)
        from distr.core.agent.tool_retriever import message_text

        last_user_message = message_text(last_user_message)
        if not last_user_message:
            return self._tools
        try:
            from distr.core.agent.tool_retriever import get_tool_retriever
            names = get_tool_retriever().retrieve(
                last_user_message,
                self._model_name,
                sterile_cockpit=True,
                is_voice=bool(getattr(self, "_speaker_enabled", False)),
            )
            if names is None:  # kill switch active or index not ready
                return self._tools
            # Resolve retrieved names to tool instances from this session
            retrieved = [self._tools_dict[n] for n in names if n in self._tools_dict]
            retrieved_names = {t.name for t in retrieved}

            # Keep an explicit multi-tool workflow available across terse
            # follow-ups such as "try again". This state lives on the chat
            # session, so message-window truncation cannot discard the tools
            # needed to finish the user's original instruction.
            from distr.core.agent.tool_intents import (
                SAVED_ACTION_TOOLS,
                forced_tool_names_for_text,
                is_workflow_follow_up,
                pair_saved_action_tools,
            )

            forced_names = list(forced_tool_names_for_text(last_user_message))
            if "image_generator" not in forced_names:
                try:
                    from distr.core.agent.tools.vision.image_generator import has_recent_image_context
                    if has_recent_image_context():
                        forced_names.append("image_generator")
                except Exception:
                    pass
            hold_locked_ide_thread = False
            try:
                from distr.core.ide_threads.lock import hold_ide_thread_for_message

                hold_locked_ide_thread = hold_ide_thread_for_message(last_user_message)
            except Exception:
                hold_locked_ide_thread = False
            active_workflow_names = set(
                getattr(self, "_active_workflow_tool_names", set())
            )
            if forced_names:
                active_workflow_names = set(forced_names)
                self._active_workflow_tool_names = active_workflow_names
            elif active_workflow_names and is_workflow_follow_up(last_user_message):
                active_workflow_names.update(forced_names)
                self._active_workflow_tool_names = active_workflow_names
            else:
                active_workflow_names = set()
                self._active_workflow_tool_names = set()

            for name in active_workflow_names:
                tool = self._tools_dict.get(name)
                if tool is not None and name not in retrieved_names:
                    retrieved.append(tool)
                    retrieved_names.add(name)

            if any(name in retrieved_names or name in forced_names for name in SAVED_ACTION_TOOLS):
                self._active_saved_action_tool_names = set(SAVED_ACTION_TOOLS)
            elif getattr(self, "_active_saved_action_tool_names", None) and is_workflow_follow_up(
                last_user_message
            ):
                pass
            else:
                self._active_saved_action_tool_names = set()

            for name in pair_saved_action_tools(
                list(retrieved_names | set(getattr(self, "_active_saved_action_tool_names", set())))
            ):
                tool = self._tools_dict.get(name)
                if tool is not None and name not in retrieved_names:
                    retrieved.append(tool)
                    retrieved_names.add(name)

            if hold_locked_ide_thread and "ide_thread" not in retrieved_names:
                locked_tool = self._tools_dict.get("ide_thread")
                if locked_tool is not None:
                    retrieved.append(locked_tool)
                    retrieved_names.add("ide_thread")

            sticky_names = set(getattr(self, "_sticky_tool_names", set()))
            sticky = [t for t in self._tools if t.name not in retrieved_names and t.name in sticky_names]

            # Intent groups (Development state, planning, mail, calendar,
            # delegated device work) pin the tools that answer them; these
            # replaced the per-keyword exposure hacks that lived here.
            from distr.core.agent.tool_relevance import intent_tool_names

            from distr.core.agent.services.llm.reply_context import reply_connector_names

            reply_names = reply_connector_names(self, last_user_message)
            reply_tools = [self._tools_dict[name] for name in reply_names if name in self._tools_dict]
            current_intent_names = intent_tool_names(last_user_message)
            if current_intent_names:
                self._active_intent_tool_names = list(current_intent_names)
            elif len(last_user_message.split()) <= 10:
                # Short conversational answer/follow-up (e.g. "It's Roland." after
                # discussing Gmail, or "Can you dismiss it?" after a proposal card):
                # keep the immediately preceding intent tools available so the model
                # does not lose the active connector or Development proposal controls.
                carried = list(getattr(self, "_active_intent_tool_names", []) or [])
                if not carried:
                    recent_msgs = [
                        (m.get("role"), strip_rag_block(str(m.get("content") or "")))
                        for m in (getattr(self, "_messages", None) or [])
                        if m.get("role") in {"user", "assistant"} and isinstance(m.get("content"), str)
                    ]
                    if recent_msgs and recent_msgs[-1][0] == "user" and recent_msgs[-1][1].strip() == last_user_message.strip():
                        recent_msgs = recent_msgs[:-1]
                    for role, prev_text in reversed(recent_msgs[-4:]):
                        carried = intent_tool_names(prev_text)
                        if carried:
                            break
                current_intent_names = carried
            else:
                self._active_intent_tool_names = []
            for intent_name in current_intent_names:
                intent_tool = self._tools_dict.get(intent_name)
                if intent_tool is not None and intent_tool.name not in retrieved_names:
                    retrieved.append(intent_tool)
                    retrieved_names.add(intent_tool.name)
            offered = reply_tools + [tool for tool in retrieved + sticky if tool.name not in reply_names]
            try:
                from distr.core.agent.tool_relevance import filter_tool_names_for_request

                allowed = set(filter_tool_names_for_request([tool.name for tool in offered], last_user_message))
                return [tool for tool in offered if tool.name in allowed]
            except Exception:
                return [tool for tool in offered if tool.name != "base_jump_flight"]
        except Exception as e:
            logger.warning("_get_filtered_tools fallback: %s", e)
            return self._tools

