# Current posting trace (spec 06): orchestration_events emits ledger events;
# workflow/chat_trace stores timeline cards; kanban/project_execution forwards worker
# events to orchestration_events. None guarantees a Telegram record. Proactive voice
# is selected by notification_routing; run_control only falls back to Telegram for
# INCOMPLETE notices. sender.send_to_telegram queues relay send_message frames and
# manager._on_message receives message_sent receipts containing telegram_message_id.
# edit_telegram_message edits a confirmed message. This record uses that transport,
# independently of presence/voice, with one acknowledged root per run.
"""Batched, text-only Telegram run records."""
import logging
import json
import re
import threading
import time

logger = logging.getLogger(__name__)

_NOTICE_LOCK = threading.RLock()
_NOTICES = {}
_SUCCESS_EVENTS = {"thread_response", "worker_completed", "workflow_run_completed", "completed"}
_FAILURE_EVENTS = {"worker_failed", "workflow_run_failed", "failed", "run_failed"}
_INPUT_EVENTS = {"needs_input", "waiting_for_user", "waiting_for_approval"}


def _notice_kind(event_type, status):
    event = str(event_type or "").lower()
    state = str(status or "").lower()
    # Execution frames and step/dispatch events never describe the whole run.
    if event.startswith("execution_"):
        return None
    if event not in _SUCCESS_EVENTS | _FAILURE_EVENTS | _INPUT_EVENTS | {"thread_status"}:
        return None
    if state in {"failed", "error", "cancelled", "canceled", "completed_noop"} or event in _FAILURE_EVENTS:
        return "failure"
    if state in {"waiting", "needs_input", "blocked", "paused"} or event in _INPUT_EVENTS:
        return "input"
    if event in _SUCCESS_EVENTS and state in {"completed", "succeeded", "success", "done"}:
        return "success"
    return None


def _telegram_summary(report, kind, title=""):
    """Extract a bounded outcome, never a transcript or a harness log."""
    from distr.core.conversational_progress import leading_percent, strip_leading_percent
    from distr.core.initiative.outcome_flow import humanize

    sentences = []
    in_code = False
    for line in str(report or "").splitlines():
        line = line.strip()
        if line.startswith("```"):
            in_code = not in_code
            continue
        if in_code or (kind == "success" and leading_percent(line) is not None and leading_percent(line) < 100):
            continue
        line = strip_leading_percent(line).strip(" -*#")
        if re.match(
            r"(?:Project execution session completed|Workflow (?:run )?(?:finished with status:|completed)|"
            r"the work finished with status:|I couldn't finish this one\.?|I stopped that run\.?|"
            r"Worker is processing project context)(?!\w)",
            line,
            re.I,
        ):
            continue
        if re.search(r"execution_\w+|thread_(?:response|status)|backend_finished|agent_end|Harness .*dispatch|Run (?:SUCCEEDED|FAILED)|Traceback|^PASS:|^FAIL:|^\s*File \"|→|\bINCOMPLETE\b|Checkpoint step:|Elapsed seconds:|Last (?:tool|file|test):|running Queued|Bash x\d+", line, re.I):
            continue
        if line.startswith("Here's what the agent reported, which I haven't confirmed myself yet:"):
            continue
        for sentence in re.split(r"(?<=[.!?])\s+", line):
            sentence = re.sub(r"^\((?:done|running|completed)\)\s*:?\s*", "", sentence, flags=re.I)
            if re.search(r"Please check the report in Decisions|\b(?:Execution|Run)\s+#\d+|\b(?:Bash|execute_code)\b", sentence, re.I):
                continue
            if kind == "success" and re.search(r"can't call it done|Required verification has not passed|Inspect the recorded checks", sentence, re.I):
                continue
            if re.match(r"Checks were skipped:", sentence, re.I):
                if not re.search(r"required|failed|incomplete|missing", sentence, re.I) or re.search(r"no checks were required", sentence, re.I):
                    continue
                sentence = re.sub(r"^Checks were skipped:\s*", "", sentence, flags=re.I)
            if re.search(r"\bno checks were required for this request\b|\band no checks ran\b", sentence, re.I):
                continue
            if re.search(r"\b(?:I'm starting|I am starting|I'm running|now I'm|I'm recording|percent done)\b", sentence, re.I):
                continue
            sentence = humanize(sentence, max_len=220).replace("\u2014", ",").replace("\u2013", "-").strip()
            if sentence and re.search(r"^(?:the work finished with status:|i couldn't finish this one\.?|i stopped that run\.?)$", sentence, re.I):
                continue
            if sentence and not re.search(r"[{}]|\[REDACTED\]", sentence):
                if re.search(r"\b\w+_\w+\b", sentence):
                    if kind == "failure":
                        sentence = re.sub(r"\b([A-Za-z0-9]+)_([A-Za-z0-9_]+)\b", lambda m: m.group(0).replace("_", " "), sentence)
                    else:
                        continue
                sentences.append(sentence.rstrip(".!?: ") + ("?" if sentence.endswith("?") else "."))

    def named(text):
        from distr.core.chat_turns import redact_text
        from distr.core.secret_redaction import redact_stop_report
        clean_title = redact_text(redact_stop_report(str(title or "")), limit=120)
        clean_title = re.sub(r"[\r\n{}]+", " ", clean_title).replace("\u2014", ",").replace("\u2013", "-").strip()
        if "[REDACTED]" in clean_title:
            clean_title = "This job"
        if clean_title and clean_title.casefold() not in text.casefold():
            return clean_title + ": " + text
        return text

    if kind == "failure":
        if re.search(r"\b(?:gmail|mailbox)\b", str(report), re.I) and re.search(
                r"no .*(?:tool|access)|not (?:available|exposed)|unavailable|could not access|missing", str(report), re.I):
            return named("The work did not get done because mailbox access was unavailable. Please reconnect Gmail before trying again.")
        if re.search(r"credit_balance_exhausted|insufficient_quota|requires more credits|out of credits|add (?:usage )?credits|\b402\b.*credit", str(report), re.I):
            return named("The run stopped because the AI provider ran out of credits. Add credits or switch models in Settings -> LLMs before trying again.")
        reasons = [
            s for s in sentences
            if re.search(r"\b(?:failed|couldn't|could not|unable|did not|didn't|not found|stopped|stop|paused|pause|cancelled|canceled|missing|required|blocked|error)\b", s, re.I)
        ]
        if reasons:
            reason = reasons[0]
            # Keep an immediately following diagnostic detail sentence (e.g. "Working directory not found...").
            idx = sentences.index(reason)
            if idx + 1 < len(sentences):
                detail = sentences[idx + 1]
                if detail != reason and re.search(r"\b(?:not found|working directory|script|missing|permission|timeout|unreachable|refused|denied|invalid)\b", detail, re.I):
                    reason = f"{reason} {detail}"
        else:
            reason = "The run stopped without a confirmed result."
        if not title:
            return reason
        if not re.search(r"work .*(?:done|finished|completed)|did not (?:run|finish)|didn't clear|could not|not found|preflight failed", reason, re.I):
            reason += " The work is not confirmed as done."
        action = next((s for s in sentences if re.search(r"\b(?:please|you need to|need you to)\b", s, re.I)), "")
        if not action and re.search(r"stopped without a confirmed result|not confirmed as done", reason, re.I):
            action = "Please resolve the access or run problem before trying again."
        return named((reason + (" " + action if action else "")).strip())
    if kind == "input":
        requests = [s for s in sentences if re.search(r"\b(?:please|can you|could you|need you|need your|which|approve|approval|choose|confirm|required|missing)\b|hasn't run|did not run|\?$", s, re.I)
                    and not re.search(r"\b(?:no input|nothing|no action)\b", s, re.I)]
        return named(requests[0] if requests else "I need your input before the work can continue.")
    outcomes = [
        s for s in sentences
        if re.search(r"\b(?:finished|succeeded|completed|fixed|updated|restored|resolved|verified|now match|is working|is ready|are ready)\b", s, re.I)
        and not re.search(r"\b(?:I'm|I am|now I'm|will|going to)\b", s, re.I)
        and not re.search(r"\b(?:no|not|never|yet to)\b[^.!?]*\bverified\b", s, re.I)
    ]
    if not outcomes:
        return ""
    requests = [s for s in sentences if re.search(r"\b(?:please|need your|need you to|you need to|required|failed|incomplete|did not run)\b", s, re.I)
                and not re.search(r"\b(?:no input|nothing|no action)\b", s, re.I)]
    warnings = [s for s in sentences if re.search(r"\b(?:almost full|nearly full|at risk|low on (?:disk|space)|disk space)\b", s, re.I)]
    if warnings and re.search(r"\b(?:drive|disk|space|archive)\b", " ".join(warnings), re.I):
        action = "The archive drive is almost full, so please free some space before the next run."
    else:
        action = requests[0] if requests else ""
    outcome = re.split(r",?\s+but\s+", outcomes[0], maxsplit=1, flags=re.I)[0].rstrip(".!?") + "." if warnings else outcomes[0]
    if re.match(r"^(?:the work finished|finished)\.?$", outcome, re.I):
        outcome = "Finished cleanly."
    parts = [p for p in dict.fromkeys([outcome, action]) if p]
    return named(" ".join(parts))


def _run_context(run_id=None, execution_session_id=None):
    """Read identity and outcome only; never repair historical runs while notifying."""
    keys, title, report = [], "", ""
    try:
        from distr.core.db import Chat, get_session
        from distr.core.db.kanban import KanbanTicket, ProjectExecutionSession
        from distr.core.db.workflow import AutoWorkflowRun
        with get_session() as db:
            execution = db.get(ProjectExecutionSession, int(execution_session_id)) if execution_session_id else None
            run_id = run_id or (execution.run_id if execution else None)
            run = db.get(AutoWorkflowRun, int(run_id)) if run_id else None
            packet = json.loads(execution.input_packet or "{}") if execution else {}
            chat_id = packet.get("chat_id") or (run.chat_id if run else None)
            turn_id = packet.get("turn_id")
            if chat_id and turn_id:
                keys.append(f"turn:{chat_id}:{turn_id}")
            if run_id:
                keys.append(f"run:{run_id}")
            ticket_id = execution.ticket_id if execution else run.ticket_id if run else None
            if ticket_id:
                keys.append(f"ticket:{ticket_id}")
                ticket = db.get(KanbanTicket, ticket_id)
                title = ticket.title if ticket else ""
            chat = db.get(Chat, int(chat_id)) if chat_id else None
            if not title and chat:
                title = chat.title
            if not title and run and run.workflow:
                title = run.workflow.name
            if execution:
                # Error carries the cause even when the stop packet only has a generic status.
                output = json.loads(execution.output_packet or "{}")
                report = "\n".join(value for value in (execution.error, output.get("summary"), output.get("error"))
                                   if isinstance(value, str) and value)
            if not title:
                title = packet.get("ticket_title") or packet.get("workflow_name") or ""
    except Exception:
        logger.debug("Telegram run identity unavailable", exc_info=True)
    return keys, title or "", report


def _boilerplate_only_block(execution_session_id):
    """Never dismiss a missing check that the actual task required."""
    if not execution_session_id:
        return False
    try:
        from distr.core.db import Chat, get_session
        from distr.core.db.kanban import ProjectExecutionSession
        from distr.core.turn_runtime.verification import VerificationReceipts
        from distr.core.workflow.development_harness import _prompt_expects_project_change
        with get_session() as db:
            execution = db.get(ProjectExecutionSession, int(execution_session_id))
            packet = json.loads(execution.input_packet or "{}") if execution else {}
            turn = db.get(Chat, int(packet["turn_id"])) if packet.get("turn_id") else None
            return bool(turn and turn.input and not VerificationReceipts(turn.input).required
                        and not _prompt_expects_project_change(turn.input, autonomy_level="full"))
    except Exception:
        return False


class TelegramRunRecord:
    def __init__(self, manager, *, clock=time.monotonic, schedule=None):
        self.manager = manager
        self.clock = clock
        self.schedule = schedule or self._schedule
        self.runs = {}
        self.lock = threading.RLock()

    @staticmethod
    def _schedule(delay, callback):
        timer = threading.Timer(delay, callback)
        timer.daemon = True
        timer.start()
        return timer

    def update(self, key, text):
        if not str(text or "").strip():
            return
        from distr.core.initiative.job_progress import finish_run_card
        with _NOTICE_LOCK:
            notice = _NOTICES.get(str(key))
            metadata = _CARD_CONTEXT.get(id(notice), {}) if notice is not None else {}
        from distr.core.initiative.job_progress import get_job
        card_key = next((alias for alias in metadata.get("keys", []) if get_job(alias) is not None), None)
        stop_receipt = metadata.get("stop_receipt")
        if card_key and finish_run_card([card_key], text, metadata.get("kinds", {}).get(text, "success"),
                                       receipt_token=stop_receipt):
            return
        with self.lock:
            row = self.runs.setdefault(str(key), {"pending": [], "body": "", "root": None, "message_id": None,
                                                  "last": float("-inf"), "waiting": False, "timer": None, "attempts": 0})
            if text != row["body"] or stop_receipt:
                row["pending"] = [text]
            if stop_receipt:
                row["stop_receipt"] = stop_receipt
            self.flush(str(key))

    def receipt(self, key, message_id=None, *, failed=False, chat_id=None):
        with self.lock:
            row = self.runs.get(str(key))
            if row is None:
                return
            stop_receipt = row.pop("sent_stop_receipt", None)
            if stop_receipt:
                from distr.core.workflow.run_control import record_stop_notice_receipt
                record_stop_notice_receipt(stop_receipt, chat_id=chat_id, message_id=message_id,
                                           failure="Telegram transport did not confirm the write" if failed else None)
            row["waiting"] = False
            if failed:
                logger.warning("Telegram run record delivery failed")
                sent = row.pop("sent", "")
                if row["attempts"] < 5:
                    row["pending"].insert(0, sent)
                else:
                    logger.warning("Telegram run record batch dropped after 5 attempts")
                    row["attempts"] = 0
            elif message_id:
                row["root"] = row["root"] or int(message_id)
                row["message_id"] = int(message_id)
                row["body"] = row.pop("sent", "")
                row["attempts"] = 0
            self.flush(str(key))

    def flush(self, key):
        with self.lock:
            row = self.runs.get(str(key))
            if not row or not row["pending"] or row["waiting"]:
                return
            delay = 5.0 - (self.clock() - row["last"])
            if delay > 0:
                if row["timer"] is None:
                    def later():
                        with self.lock:
                            row["timer"] = None
                        self.flush(key)
                    row["timer"] = self.schedule(delay, later)
                return
            pending = "\n".join(row["pending"])
            body = pending
            edit = bool(row["message_id"] and len(body) <= 3900)
            if not edit:
                body = pending[:3900]
            row["last"] = self.clock()
            row["attempts"] += 1
            try:
                if edit:
                    kwargs = {"message_id": row["message_id"]}
                    if row.get("stop_receipt"):
                        kwargs["interaction_token"] = row["stop_receipt"]
                    accepted = self.manager.edit_telegram_message(body, **kwargs)
                else:
                    kwargs = {"text": body, "interaction_token": "run-record:" + str(key)}
                    if row["root"]:
                        kwargs["reply_to_message_id"] = row["root"]
                    accepted = self.manager.send_to_telegram(**kwargs)
                if accepted is False:
                    raise RuntimeError("transport rejected record")
            except Exception:
                logger.warning("Telegram run record could not be posted")
                if row["attempts"] >= 5:
                    logger.warning("Telegram run record batch dropped after 5 attempts")
                    row["pending"] = []
                    row["attempts"] = 0
                    return
                self.flush(key)
                return
            remainder = pending[len(body):].lstrip("\n") if not edit else ""
            row["pending"] = [remainder] if remainder else []
            if edit:
                row["body"] = body
                row["attempts"] = 0
            else:
                row["sent"] = body
                row["sent_stop_receipt"] = row.get("stop_receipt")
                row["waiting"] = True


def record_run_update(*, run_id=None, execution_session_id=None, event_type="progress", status=None, summary="", stop_receipt_id=None):
    key = f"workflow:{run_id}" if run_id else f"execution:{execution_session_id}" if execution_session_id else None
    if key is None:
        return
    keys = [f"workflow:{run_id}"] if run_id else []
    if execution_session_id:
        keys.append(f"execution:{execution_session_id}")
    kind = _notice_kind(event_type, status)
    card_keys, title, cause = _run_context(run_id, execution_session_id) if kind else ([], "", "")
    if run_id and f"run:{run_id}" not in card_keys:
        card_keys = list(card_keys) + [f"run:{run_id}"]
    keys.extend("workflow:" + item.split(":", 1)[1] for item in card_keys if item.startswith("run:"))
    # Callers can identify the same run by workflow, execution session, or both.
    # Retain correlation even from silent lifecycle frames.
    with _NOTICE_LOCK:
        groups = [_NOTICES[alias] for alias in keys if alias in _NOTICES]
        seen = groups[0] if groups else set()
        for group in groups[1:]:
            if group is seen:
                continue
            seen.update(group)
            for alias, existing in _NOTICES.items():
                if existing is group:
                    _NOTICES[alias] = seen
        for alias in keys:
            _NOTICES[alias] = seen
    if kind is None:
        return
    if kind in {"success", "failure", "input"}:
        from distr.core.db import get_session
        from distr.core.db.kanban import ProjectExecutionSession
        from distr.core.db.workflow import AutoWorkflowRun
        from distr.core.incoming.telegram_updates import has_retained_qa_handoff

        try:
            with get_session() as db:
                run = db.get(AutoWorkflowRun, run_id) if run_id else db.get(ProjectExecutionSession, execution_session_id)
                blocked_id = f"workflow-{run_id}" if run_id else execution_session_id
                if run and run.ticket_id and has_retained_qa_handoff(
                        db, run.ticket_id, started_at=run.started_at, execution_id=blocked_id,
                        include_qa=kind == "success"):
                    return True
        except Exception:
            logger.debug("Could not check for a retained QA handoff", exc_info=True)
    if (kind in {"input", "failure"} and re.search(r"Required verification has not passed", str(summary or "") + "\n" + cause, re.I)
            and _boilerplate_only_block(execution_session_id)):
        kind = "success"
    with _NOTICE_LOCK:
        seen = _NOTICES[key]
        key = next(alias for alias, group in _NOTICES.items() if group is seen)
        metadata = _CARD_CONTEXT.setdefault(id(seen), {"keys": card_keys, "kinds": {}, "group": seen})
        metadata["keys"] = list(dict.fromkeys(metadata["keys"] + card_keys))
        new_stop_receipt = stop_receipt_id and stop_receipt_id != metadata.get("stop_receipt")
        if stop_receipt_id:
            metadata["stop_receipt"] = stop_receipt_id
    from distr.core.chat_turns import redact_text
    from distr.core.secret_redaction import redact_stop_report
    text = _telegram_summary(redact_text(redact_stop_report(str(summary or "") + ("\n" + cause if cause else "")), limit=20000), kind, title)
    if not text:
        return
    # Claim before queueing so concurrent ledger/thread completions cannot flood it.
    with _NOTICE_LOCK:
        seen = _NOTICES[key]
        if not new_stop_receipt and (kind in seen or (kind == "success" and "failure" in seen)):
            return True
        # A delivery receipt must not replace an already useful reason with generic stop text.
        text = metadata.setdefault("texts", {}).setdefault(kind, text)
        seen.add(kind)
        metadata["kinds"][text] = kind
    payload = {"key": key, "text": text, "kind": kind, "title": title}
    try:
        if (run_id and kind in {"success", "failure"} and not stop_receipt_id
                and event_type in {"completed", "workflow_run_completed", "workflow_run_failed"}):
            from distr.core.incoming.telegram_updates import queue_ticket_workflow_report

            if queue_ticket_workflow_report(run_id, text):
                return True
        from distr.core.signals import get_agent_event_queue
        queue = get_agent_event_queue()
        if queue is not None:
            queue.put(("telegram_run_record", payload), block=False)
        else:
            from distr.core.kanban.ticket_workflow_engagement import _telegram_manager_from_app
            manager = _telegram_manager_from_app()
            if manager is not None:
                run_record_for(manager).update(key, text)
            else:
                logger.warning("Telegram run record manager unavailable")
                with _NOTICE_LOCK:
                    seen.discard(kind)
                return False
        return True
    except Exception:
        with _NOTICE_LOCK:
            seen.discard(kind)
        logger.warning("Telegram run record could not be queued")
        return False


_CARD_CONTEXT = {}


def has_run_notice(keys, *, kinds=None):
    """Check whether the same run already has a notice of the requested kind."""
    keys = set(keys)
    with _NOTICE_LOCK:
        return any(
            keys.intersection(meta["keys"])
            and (meta["group"] if kinds is None else meta["group"].intersection(kinds))
            and any(meta["group"] is group for group in _NOTICES.values())
            for meta in _CARD_CONTEXT.values()
        )


DIGEST_COALESCE_SECONDS = 150.0  # Wait 2.5 minutes for related jobs to finish together
DIGEST_MAX_WAIT_SECONDS = 180.0  # Never hold completed updates longer than 3 minutes


def _clean_digest_line(text: str) -> str:
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    clean = clean.replace("\u2014", " - ").replace("\u2013", "-")
    clean = re.sub(r"\s*\bThread\s*#?\d+\b\s*[-:]?\s*", " ", clean, flags=re.I)
    clean = re.sub(r"\b\d+\s+actions?\s*·\s*\d+\s+verified\b", "", clean, flags=re.I)
    clean = re.sub(r"\s+", " ", clean).strip(" -")
    return clean


class TelegramWorkDigest:
    """Coalesce bursts of completed work notifications into one natural Telegram update."""

    def __init__(
        self,
        manager,
        *,
        coalesce_seconds: float = DIGEST_COALESCE_SECONDS,
        max_wait_seconds: float = DIGEST_MAX_WAIT_SECONDS,
        clock=time.monotonic,
        schedule=None,
        llm_rewriter=None,
    ):
        self.manager = manager
        self.coalesce_seconds = float(coalesce_seconds)
        self.max_wait_seconds = float(max_wait_seconds)
        self.clock = clock
        self.schedule = schedule or TelegramRunRecord._schedule
        self.llm_rewriter = llm_rewriter
        self.lock = threading.RLock()
        self.items: list[dict] = []
        self.seen_keys: set[str] = set()
        self.first_queued_at: float | None = None
        self.timer = None

    def enqueue(
        self,
        *,
        key: str,
        text: str,
        kind: str = "success",
        project_name: str = "",
        title: str = "",
    ) -> bool:
        clean_text = _clean_digest_line(text)
        if not clean_text:
            return False
        norm_kind = str(kind or "success").strip().lower()
        dedupe = str(key or "").strip().lower() or clean_text.lower()
        now = self.clock()
        should_flush_now = False

        with self.lock:
            if dedupe in self.seen_keys:
                # Replace an earlier generic line with a richer one for the same job.
                for item in self.items:
                    if item["dedupe"] == dedupe:
                        if len(clean_text) > len(item["text"]) or norm_kind in {"failure", "input"}:
                            item["text"] = clean_text
                            item["kind"] = norm_kind
                        break
            else:
                self.seen_keys.add(dedupe)
                self.items.append({
                    "dedupe": dedupe,
                    "text": clean_text,
                    "kind": norm_kind,
                    "project": str(project_name or "").strip(),
                    "title": str(title or "").strip(),
                })
                if self.first_queued_at is None:
                    self.first_queued_at = now

            if norm_kind in {"failure", "input"}:
                should_flush_now = True
            else:
                if self.timer is not None:
                    try:
                        self.timer.cancel()
                    except Exception:
                        pass
                    self.timer = None
                elapsed = now - (self.first_queued_at or now)
                remaining_max = max(0.0, self.max_wait_seconds - elapsed)
                delay = min(self.coalesce_seconds, remaining_max)
                if delay <= 0:
                    should_flush_now = True
                else:
                    self.timer = self.schedule(delay, self.flush)

        if should_flush_now:
            self.flush()
        return True

    def format_digest(self, items: list[dict], *, llm_rewriter=None) -> str:
        if not items:
            return ""
        from distr.core.comms.voice_writer import (
            group_completed_digest_items,
            polish_digest_message,
        )

        rewriter = llm_rewriter if llm_rewriter is not None else self.llm_rewriter
        attention = [i for i in items if i["kind"] in {"failure", "input"}]
        completed = [i for i in items if i["kind"] not in {"failure", "input"}]

        if len(items) == 1:
            only = items[0]
            line = only["text"]
            if only["kind"] == "success" and not re.search(r"nothing needs|nothing needed|please |check ", line, re.I):
                fallback = f"{line} Nothing needs your attention."
            else:
                fallback = line
            return polish_digest_message(items, deterministic_fallback=fallback, llm_rewriter=rewriter)

        sections: list[str] = []
        if attention:
            header = "Needs your attention:"
            bullets = [f"- {item['text']}" for item in attention]
            sections.append(header + "\n" + "\n".join(bullets))
        if completed:
            grouped_lines = group_completed_digest_items(completed)
            if len(grouped_lines) == 1 and len(completed) > 1 and not attention:
                sections.append(grouped_lines[0])
            else:
                count = len(completed)
                header = f"Finished ({count} {'job' if count == 1 else 'jobs'}):"
                bullets = [f"- {line}" for line in grouped_lines]
                sections.append(header + "\n" + "\n".join(bullets))
        if not attention:
            sections.append("Everything finished cleanly; nothing needs your attention.")
        fallback = "\n\n".join(sections)
        return polish_digest_message(items, deterministic_fallback=fallback, llm_rewriter=rewriter)

    def flush(self) -> bool:
        with self.lock:
            if self.timer is not None:
                try:
                    self.timer.cancel()
                except Exception:
                    pass
                self.timer = None
            if not self.items:
                return False
            batch = list(self.items)
            self.items.clear()
            self.seen_keys.clear()
            self.first_queued_at = None

        body = self.format_digest(batch)
        if not body:
            return False
        try:
            self.manager.send_to_telegram(text=body)
            return True
        except Exception:
            logger.warning("Failed to send coalesced Telegram work digest", exc_info=True)
            return False


def work_digest_for(manager) -> TelegramWorkDigest:
    digest = getattr(manager, "_telegram_work_digest", None)
    if not isinstance(digest, TelegramWorkDigest):
        digest = TelegramWorkDigest(manager)
        manager._telegram_work_digest = digest
    return digest


def run_record_for(manager):
    record = getattr(manager, "_telegram_run_record", None)
    if not isinstance(record, TelegramRunRecord):
        record = TelegramRunRecord(manager)
        manager._telegram_run_record = record
    return record
