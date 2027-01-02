"""InitiativeNotificationMixin methods for InitiativeService."""
import dataclasses
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Optional
import uuid


from distr.core.human_engagement import (
    EngagementIntent,
    HumanEngagementService,
    human_project_label,
)
from distr.core.initiative.draft_queue import DraftEntry, DraftQueue
from distr.core.initiative.proposed_action import (
    ProposedAction,
    parse_llm_response,
    serialize,
)

from ._runtime import svc as _svc
from .helpers import (
    DECISION_SUPPORT_PURPOSE,
    SENSITIVE_AUTO_EXECUTABLE_ACTIONS,
    _INTERNAL_PROMPT_RE,
    _InitiativeQtBridge,
    _USER_INSTRUCTION_RE,
    _WORKING_LANE_NAMES,
    _clean_telegram_line,
    _coerce_int,
    _coerce_int_list,
    _deliver_suggestion,
    _derive_initiative_action_context,
    _development_thread_for_action,
    _hash_initiative_payload,
    _initiative_approval_text,
    _initiative_context_line,
    _initiative_update_text,
    _is_development_chat,
    _lane_move_ask,
    _lane_move_done_line,
    _litellm_model,
    _maybe_suggest_from_desktop_awareness,
    _planner_ready_text,
    _planner_telegram_excerpt,
    _throwaway_action_text,
    _user_facing_instruction,
    build_initiative_boundaries,

)

logger = logging.getLogger("distr.core.initiative.service")


class InitiativeNotificationMixin:
    def _surface_draft_queue(self, chat_id: int) -> None:
        """Surface pending drafts as chat messages when a chat starts."""
        from distr.core.initiative.tiers import PermissionTier

        self._draft_queue.expire_old()
        self._drop_settled_drafts()
        drafts = self._draft_queue.get_all()
        if not drafts:
            return
        logger.info("InitiativeService: surfacing %d pending draft(s) for chat_id=%s",
                     len(drafts), chat_id)
        if not self.chat_manager:
            return
        current_chat = self.chat_manager.get_current_chat()
        if not current_chat:
            return
        if not self._chat_is_initiative_approval_context(current_chat):
            logger.debug(
                "InitiativeService: not surfacing %d pending draft(s) into unrelated chat_id=%s",
                len(drafts),
                current_chat,
            )
            return
        for draft in drafts:
            tier_label = PermissionTier(draft.permission_tier).name
            msg = (
                f"Pending approval: {_svc()._clean_telegram_line(draft.description, 260)}\n\n"
                f"ID: `{draft.id[:8]}`\n"
                "Say approve or reject, or manage it in Settings → Initiative."
            )
            # Hidden for the same reason: an approval prompt is a notice, not an
            # assistant reply. It still reaches the user by voice and Telegram.
            self._append_chat_notice(int(current_chat), msg, hidden=True)

    def _chat_is_initiative_approval_context(self, chat_id: int) -> bool:
        """Return true only when surfacing Initiative approvals fits the active chat."""
        chat_manager = self.chat_manager
        if not chat_manager:
            return False

        text_parts: list[str] = []
        try:
            getter = getattr(chat_manager, "get_chat_title", None)
            if callable(getter):
                text_parts.append(str(getter(chat_id) or ""))
        except Exception:
            pass
        try:
            history_getter = getattr(chat_manager, "get_chat_history", None)
            if callable(history_getter):
                history = history_getter(chat_id) or []
                for item in list(history)[-6:]:
                    if isinstance(item, dict):
                        role = str(item.get("role") or item.get("sender") or "").lower()
                        if role and role not in {"user", "human"}:
                            continue
                        text_parts.append(str(item.get("content") or item.get("message") or item.get("text") or ""))
                    else:
                        role = str(getattr(item, "role", "") or getattr(item, "sender", "")).lower()
                        if role and role not in {"user", "human"}:
                            continue
                        text_parts.append(str(getattr(item, "content", "") or getattr(item, "message", "") or getattr(item, "text", "") or ""))
        except Exception:
            pass

        combined = " ".join(part for part in text_parts if part).lower()
        if not combined:
            return False
        explicit_phrases = (
            "initiative",
            "pending approval",
            "pending approvals",
            "pending action",
            "pending actions",
            "approval queue",
            "what needs approval",
            "show approvals",
            "show pending",
            "orchestrator triage",
            "orchestrator decisions",
            "hermes triage",
            "hermes decisions",
            "standup decisions",
        )
        return any(phrase in combined for phrase in explicit_phrases)

    def _draft_and_ask(
        self, action: ProposedAction, settings: dict, tier=None
    ) -> None:
        """Queue an action for user approval."""
        from distr.core.initiative.tiers import PermissionTier

        if self._recommend_oversight_only(action, settings, tier):
            return

        if action.action_type == "ticket_lane_move":
            payload = action.payload or {}
            ids = list(dict.fromkeys(_coerce_int_list(payload.get("ticket_ids"))))
            if len(ids) > 1:
                from distr.core.initiative.approval_notice import ticket_label

                scoped = {key: value for key, value in payload.items() if key not in (
                    "ticket_id", "ticket_title", "goal_hint", "goal", "goal_text", "objective",
                )}
                for ticket_id in ids:
                    single = dataclasses.replace(
                        action, payload={**scoped, "ticket_ids": [ticket_id]},
                    )
                    context = _svc()._derive_initiative_action_context(single)
                    label = ticket_label(ticket_id, context["ticket_title"], closed=True)
                    lane = context["target_lane"] or "In Progress"
                    self._draft_and_ask(
                        dataclasses.replace(single, description=f"Move {label} to {lane}.", draft="", telegram_message=""),
                        settings, tier=tier,
                    )
                return

        resolved_tier = tier if tier is not None else PermissionTier.APPROVE
        action_hash = _hash_initiative_payload(action.action_type, action.payload)
        for existing in self._draft_queue.get_all():
            existing_payload = existing.execute_payload or {}
            existing_action = (
                existing_payload.get("action")
                if isinstance(existing_payload, dict)
                else None
            )
            existing_hash = ""
            if isinstance(existing_action, dict):
                existing_hash = _hash_initiative_payload(
                    existing_action.get("action_type") or existing.action_type,
                    existing_action.get("payload") or {},
                )
            elif existing.action_type == action.action_type and existing.description == action.description:
                existing_hash = action_hash
            if existing_hash == action_hash:
                logger.info(
                    "InitiativeService: duplicate pending draft suppressed (%s): %s",
                    existing.id,
                    action.description,
                )
                return
        now = datetime.now(tz=timezone.utc)
        reason = f"Confirmation required ({resolved_tier.name}) for {action.action_type}"
        if resolved_tier.value >= PermissionTier.ESCALATE.value:
            reason += " — explicit approval required (ESCALATE)."

        entry = DraftEntry(
            id=str(uuid.uuid4()),
            action_type=action.action_type,
            description=f"{action.description}{self._situational_suffix()}".strip(),
            draft=action.draft or action.description,
            reason=reason,
            created_at=now.isoformat(),
            expires_at=(now + timedelta(hours=24)).isoformat(),
            permission_tier=int(resolved_tier),
            execute_payload=(
                {
                    "kind": "initiative_action",
                    "action": serialize(action),
                }
                if action.action_type in (
                    "routine_task",
                    "ticket_lane_move",
                    "workflow_start",
                    "project_cli_task",
                )
                else {
                    "kind": "automation_preset_install",
                    "preset_id": str((action.payload or {}).get("preset_id") or "").strip(),
                    "source": "initiative",
                }
                if action.action_type == "automation_recommendation"
                else None
            ),
        )
        from distr.core.initiative.approval_notice import draft_stale_reason

        reason = draft_stale_reason(entry)
        if reason:
            logger.info("Skipping expired initiative draft %s: %s", entry.id, reason)
            return
        if self._draft_queue.add(entry) is False:
            # Already pending, or the owner rejected this: no new card, no new ping.
            return
        logger.info("InitiativeService: draft queued %s: %s", entry.id, entry.description)

        # Notify via Telegram if possible
        action_context = _svc()._derive_initiative_action_context(action)
        allow_telegram = settings.get("initiative_allow_telegram", False)
        uid = getattr(self.telegram_manager, "telegram_user_id", None)
        prior_ask = None
        try:
            # Audit 12 Nov: the same approval (Storefront ticket 290) was asked again at 00:48 as if new.
            # Remember asks; within the repeat window the draft stays in the app without a new ping.
            from distr.core.initiative import attention as _attention

            prior_ask = _attention.recent_ask(action_hash)
            if prior_ask is None:
                _attention.record_ask(action_hash, action.description)
        except Exception:
            logger.debug("InitiativeService: ask memory unavailable", exc_info=True)
        if prior_ask is not None:
            logger.info("InitiativeService: approval already asked on %s; not asking again: %s",
                        prior_ask.get("first"), action.description)
        if allow_telegram and uid and uid > 0 and prior_ask is None:
            from distr.core.initiative.outcome_flow import track_draft_card

            msg = _svc()._initiative_approval_text(
                action,
                entry,
                resolved_tier.name,
                context=action_context,
            )
            self._send_telegram_if_allowed(
                msg,
                settings,
                kind="approval_request",
                subject_type="initiative_action",
                subject_id=entry.id,
                state_fingerprint=f"{entry.id}:{action_context.get('action_type', '')}",
                requires_response=True,
                priority="high",
                initiative_context=action_context,
                interaction_token=track_draft_card(entry.id, uid, action.description),
                reply_markup={"inline_keyboard": [[
                    {"text": "Approve", "callback_data": f"initiative-draft:approve:{entry.id}"},
                    {"text": "Decline", "callback_data": f"initiative-draft:reject:{entry.id}"},
                ]]},
            )

        # Also log to chat — board nags for Development threads / test projects
        # go to that thread, never the main assistant conversation.
        self._log_to_chat(
            self._pending_approval_line(resolved_tier, action),
            settings,
            action=action,
        )

    @staticmethod
    def _pending_approval_line(tier: Any, action: Any) -> str:
        """Human line for a queued approval.

        The raw action type (``ticket_lane_move``, ``workflow_start``) used to be
        read to the user verbatim; it means nothing outside the engine.
        """
        description = str(getattr(action, "description", "") or "").strip()
        if getattr(action, "action_type", "") == "ticket_lane_move":
            ctx = _svc()._derive_initiative_action_context(action)
            if ctx.get("ticket_ids"):
                # "I want to move ticket 335, EFT banking details, to In Progress ... The card is waiting in
                # Telegram - say approve or decline here, or tap it there."
                return _svc()._lane_move_ask(ctx, surface="remote")
        tier_name = str(getattr(tier, "name", "") or "").strip()
        lead = f"Waiting on your approval ({tier_name})" if tier_name else "Waiting on your approval"
        raw = f"{lead}: {description}" if description else lead
        from distr.core.orchestrator_user_text import humanize_orchestrator_update

        return humanize_orchestrator_update(raw)

    def _log_to_chat(self, message: str, settings: dict, action=None) -> None:
        if not self.chat_manager:
            return
        try:
            current_chat = self.chat_manager.get_current_chat()
            thread_id = _svc()._development_thread_for_action(action) if action is not None else None
            throwaway = _svc()._throwaway_action_text(
                message,
                getattr(action, "description", "") if action is not None else "",
                (getattr(action, "payload", None) or {}).get("board_name") if action is not None else "",
            )
            if thread_id:
                text = _svc()._initiative_update_text(message)
                from distr.core.orchestrator_user_text import humanize_orchestrator_update

                # Keep the notice on the Development thread itself, including
                # throwaway test projects, so it does not appear in the main chat.
                text = humanize_orchestrator_update(text, drop_throwaway=False)
                if text:
                    self._append_chat_notice(int(thread_id), text, hidden=False)
                return
            if throwaway:
                logger.info("InitiativeService: dropped throwaway board-approval nag from main chat")
                return
            if current_chat:
                if _svc()._is_development_chat(int(current_chat)):
                    return
                # Proactive notices get their own row. Writing them through
                # add_assistant_message could target the live/last user turn
                # and replace its answer (see chat_manager notice-row guard).
                text = _svc()._initiative_update_text(message)
                from distr.core.orchestrator_user_text import (
                    humanize_orchestrator_update,
                    should_emit_orchestrator_update,
                )

                # Don't read live-test / throwaway project chatter into the
                # operator's current (usually main) conversation.
                text = humanize_orchestrator_update(text, drop_throwaway=True)
                if text and should_emit_orchestrator_update(text):
                    # Hidden: proactive updates are delivered by voice and Telegram,
                    # and must not appear as a second assistant answer.
                    self._append_chat_notice(int(current_chat), text, hidden=True)
        except Exception as e:
            logger.debug("InitiativeService: _log_to_chat failed: %s", e)

    def _send_telegram_if_allowed(
        self,
        text: str,
        settings: dict,
        *,
        kind: str = "initiative_update",
        subject_type: str = "initiative",
        subject_id: str = "global",
        state_fingerprint: str | None = None,
        requires_response: bool = False,
        priority: str = "normal",
        allow_voice: bool | None = None,
        voice_body: str | None = None,
        initiative_context: dict[str, Any] | None = None,
        reply_markup: dict[str, Any] | None = None,
        interaction_token: str | None = None,
    ) -> None:
        text = _svc()._initiative_update_text(text)
        if not text:
            return
        if allow_voice is None:
            allow_voice = kind not in {"idle_nudge", "workflow_idle_nudge"}
        if kind not in {"initiative_suggestion"} and not requires_response:
            try:
                from distr.core.engagement_gates import proactive_delivery_blocked

                blocked, reason = proactive_delivery_blocked(
                    delivery_kind=kind,
                    body=text,
                    manual=False,
                )
                if blocked:
                    logger.info(
                        "InitiativeService: suppressed %s delivery (%s): %s",
                        kind,
                        reason,
                        text[:120],
                    )
                    return
            except Exception:
                logger.debug("engagement gate check failed", exc_info=True)
        try:
            # Own outcomes: progress goes through the chosen channel (WhatsApp,
            # voice or log). Telegram and questions keep using this sender.
            from distr.core.initiative.outcome_flow import route_own_update

            notice_key = str((initiative_context or {}).get("notice_key") or "")
            if route_own_update(
                text,
                settings,
                kind=kind,
                requires_response=requires_response,
                notice_key=notice_key,
                subject_id=subject_id,
            ):
                return
        except Exception:
            logger.debug("InitiativeService: Own-outcomes update routing failed", exc_info=True)
        allow_telegram = settings.get("initiative_allow_telegram", False)
        engagement_cls = getattr(_svc(), "HumanEngagementService", HumanEngagementService)
        service = engagement_cls(
            telegram_manager=self.telegram_manager,
            allow_telegram=allow_telegram,
        )
        decision = service.decide(EngagementIntent(
            source="initiative",
            surface="proactive",
            kind=kind,
            priority=priority,
            subject_type=subject_type,
            subject_id=str(subject_id),
            state_fingerprint=state_fingerprint or text,
            body=text,
            voice_body=(voice_body or text) if allow_voice else None,
            allow_voice=bool(allow_voice),
            requires_response=requires_response,
            workflow_id=(initiative_context or {}).get("workflow_id"),
            run_id=(initiative_context or {}).get("run_id"),
            step_id=(initiative_context or {}).get("step_id"),
            project_id=(initiative_context or {}).get("project_id"),
            execution_session_id=(initiative_context or {}).get("execution_session_id"),
        ))
        if not decision.should_send:
            return
        outbound_text = decision.final_text or decision.final_voice_text or text
        self._record_notification_route(decision.channel, decision.route_reason, outbound_text)
        event_queue = getattr(self, "event_queue", None)
        event_context = initiative_context or {}
        thread_hint = None
        if self.telegram_manager is not None:
            telegram_user_id = getattr(self.telegram_manager, "telegram_user_id", None)
            if telegram_user_id:
                try:
                    thread_hint = str(int(telegram_user_id))
                except (TypeError, ValueError):
                    thread_hint = str(telegram_user_id)
        base_event_data = {
            "provider": "tool",
            "thread_id": thread_hint,
            "skip_screenshot": True,
            "explicit_artifact_intent": False,
            "requires_response": bool(requires_response),
            "input_type": "voice" if decision.format == "voice" else "text",
            "engagement_source": "initiative",
            "engagement_kind": kind,
            "engagement_subject_type": subject_type,
            "engagement_subject_id": str(subject_id),
            "engagement_priority": priority,
            "engagement_ticket_title": str(event_context.get("ticket_title") or ""),
            "engagement_workflow_title": str(event_context.get("workflow_title") or ""),
            "engagement_step_title": str(event_context.get("step_title") or ""),
            "engagement_goal_hint": str(event_context.get("goal_hint") or ""),
            "workflow_id": event_context.get("workflow_id"),
            "run_id": event_context.get("run_id"),
            "step_id": event_context.get("step_id"),
            "ticket_id": event_context.get("ticket_id"),
            "board_id": event_context.get("board_id"),
            "project_id": event_context.get("project_id"),
            "state_fingerprint": str(
                state_fingerprint
                or event_context.get("state_fingerprint")
                or event_context.get("ticket_id")
                or str(subject_id)
                or "initiative"
            ),
            "ticket_title": str(event_context.get("ticket_title") or ""),
            "workflow_title": str(event_context.get("workflow_title") or ""),
            "step_title": str(event_context.get("step_title") or ""),
            "execution_session_id": event_context.get("execution_session_id"),
        }
        try:
            channel = decision.channel
            if channel == "desktop":
                from distr.core.signals import speak_text_directly_event_queue
                speak_text_directly_event_queue(outbound_text, source="background:service")
                logger.info("InitiativeService: sent desktop notification (%s): %s", decision.route_reason, outbound_text[:100])
                self._telegram_record_copy(text, requires_response, allow_telegram, reply_markup, interaction_token)
                return
            if channel == "remote":
                if self._send_remote_notification(outbound_text, context=base_event_data):
                    logger.info("InitiativeService: sent remote notification (%s): %s", decision.route_reason, outbound_text[:100])
                    self._telegram_record_copy(text, requires_response, allow_telegram, reply_markup, interaction_token)
                    return
                if not allow_telegram:
                    return
                channel = "telegram"
            if channel == "telegram":
                if event_queue is not None:
                    try:
                        payload = {
                            "text": outbound_text,
                            "is_done": False,
                            **base_event_data,
                        }
                        if reply_markup:
                            payload["reply_markup"] = reply_markup
                        if interaction_token:
                            payload["interaction_token"] = interaction_token
                        event_queue.put(("send_to_telegram", payload), block=False)
                        logger.info(
                            "InitiativeService: queued Telegram notification (%s): %s",
                            decision.route_reason,
                            outbound_text[:100],
                        )
                        return
                    except Exception:
                        logger.debug("InitiativeService: could not queue Telegram notification", exc_info=True)

                if self.telegram_manager is not None:
                    try:
                        from distr.core.human_engagement import record_remote_reply_context

                        record_remote_reply_context(
                            platform="telegram",
                            channel="telegram",
                            workflow_id=base_event_data.get("workflow_id"),
                            run_id=base_event_data.get("run_id"),
                            step_id=base_event_data.get("step_id"),
                            ticket_id=base_event_data.get("ticket_id"),
                            board_id=base_event_data.get("board_id"),
                            project_id=base_event_data.get("project_id"),
                            execution_session_id=base_event_data.get("execution_session_id"),
                            ticket_title=base_event_data.get("engagement_ticket_title", ""),
                            workflow_title=base_event_data.get("engagement_workflow_title", ""),
                            step_title=base_event_data.get("engagement_step_title", ""),
                            state_fingerprint=state_fingerprint
                            or base_event_data.get("state_fingerprint")
                            or "",
                            outbound_text=outbound_text,
                            metadata={
                                "thread_id": thread_hint,
                                "engagement_source": base_event_data.get("engagement_source"),
                                "engagement_kind": base_event_data.get("engagement_kind"),
                                "requires_response": bool(base_event_data.get("requires_response")),
                                "engagement_goal_hint": base_event_data.get("engagement_goal_hint"),
                                "input_type": base_event_data.get("input_type"),
                                "provider": base_event_data.get("provider"),
                            },
                        )
                    except Exception:
                        logger.debug("InitiativeService: fallback remote context record failed", exc_info=True)

                if self.telegram_manager is not None:
                    self._send_telegram_notification(outbound_text, reply_markup, interaction_token)
                    logger.info("InitiativeService: sent Telegram notification (%s): %s", decision.route_reason, outbound_text[:100])
        except Exception as e:
            logger.warning("InitiativeService: notification send failed: %s", e)

    def _send_telegram_notification(self, text, reply_markup, interaction_token):
        options = {}
        if reply_markup:
            options["reply_markup"] = reply_markup
        if interaction_token:
            options["interaction_token"] = interaction_token
        return self.telegram_manager.send_to_telegram(text=text, **options)

    def _telegram_record_copy(self, text: str, requires_response: bool, allow_telegram: bool,
                              reply_markup=None, interaction_token=None) -> None:
        """An ask spoken on the remote app or desktop still goes to Telegram as text, so the card / record exists
        there and can be answered by tapping."""
        if not (requires_response and allow_telegram and self.telegram_manager is not None):
            return
        try:
            self._send_telegram_notification(text, reply_markup, interaction_token)
        except Exception:
            logger.debug("InitiativeService: Telegram record copy failed", exc_info=True)

    def _record_notification_route(self, surface: str, reason: str, text: str) -> None:
        try:
            from distr.core.orchestration_events import emit_orchestration_event

            emit_orchestration_event(
                source="initiative",
                event_type="initiative_notification_routed",
                status="observed",
                summary=f"Initiative notification routed to {surface}.",
                payload={
                    "surface": surface,
                    "reason": reason,
                    "preview": (text or "")[:240],
                },
            )
        except Exception:
            logger.debug("InitiativeService: could not record notification route", exc_info=True)

    def _send_remote_notification(self, text: str, *, context: dict | None = None) -> bool:
        """Remote-app ping that carries its run/ticket, so a spoken follow-up
        ("continue", "what's that about?") is grounded in the run that pinged,
        not whatever thread the oracle last had open."""
        from distr.core.integrations.telegram.remote_tts_delivery import enqueue_remote_tts_delivery

        scope = {
            key: value for key, value in (context or {}).items()
            if key in self._REMOTE_CONTEXT_KEYS and value not in (None, "")
        }
        return enqueue_remote_tts_delivery(
            text,
            data={
                **scope,
                "mode": "proactive", "speech_source": "background:service",
                "source_command": "initiative_notification",
                "engagement_source": "initiative",
                "explicit_notification_intent": True,
            },
        )

    def _notice_allowed(self, key: str, *, repeat_after_s: float | None = None) -> bool:
        from distr.core.initiative.outcome_delivery import already_delivered

        now = _svc().time.time()
        previous = self._execution_notice_cache.get(key)
        durable_key = f"notice:{key}"
        # Terminal outcomes stay delivered across restarts. Waiting/idle nudges
        # may repeat only when the caller asked for a repeat interval.
        if repeat_after_s is None and already_delivered(durable_key):
            self._execution_notice_cache[key] = previous or now
            return False
        if previous is None:
            self._execution_notice_cache[key] = now
            return True
        if repeat_after_s is not None and now - previous >= repeat_after_s:
            self._execution_notice_cache[key] = now
            return True
        return False
