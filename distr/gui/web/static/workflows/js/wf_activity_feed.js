/**
 * Run History, Work Intake Inbox, Steering Memory & Loop Activity Feed (extracted from workflows.js).
 */
(function () {
    function create(__wf) {
    var latestOrchestratorEvents = [];
    var latestSteeringMemory = null;
    var latestWorkflowRunHistory = [];
    var loopTranscriptBlueprintByRun = {};
    var loopTranscriptEventsByRun = {};
    var loopTranscriptLoadedAtByRun = {};
    var loopTranscriptLoadingByRun = {};
    var loopTranscriptOpenByRun = {};
    var loopTranscriptRecordOpenByRun = {};

    function api() { return __wf.api.apply(null, arguments); }
    function continueWorkflowRun() { return __wf.continueWorkflowRun.apply(null, arguments); }
    function currentWorkflowActiveRun() { return __wf.currentWorkflowActiveRun.apply(null, arguments); }
    function esc() { return __wf.esc.apply(null, arguments); }
    function filterRunsForSelectedTicket() { return __wf.filterRunsForSelectedTicket.apply(null, arguments); }
    function formatElapsed() { return __wf.formatElapsed.apply(null, arguments); }
    function getSelectedBoardLocalId() { return __wf.getSelectedBoardLocalId.apply(null, arguments); }
    function loadActiveRuns() { return __wf.loadActiveRuns.apply(null, arguments); }
    function loadDetail() { return __wf.loadDetail.apply(null, arguments); }
    function loadList() { return __wf.loadList.apply(null, arguments); }
    function loadWorkflowExecutionSessions() { return __wf.loadWorkflowExecutionSessions.apply(null, arguments); }
    function loopStepStatusLabel() { return __wf.loopStepStatusLabel.apply(null, arguments); }
    function refreshWorkflowCliTabIfVisible() { return __wf.refreshWorkflowCliTabIfVisible.apply(null, arguments); }
    function refreshWorkflowConfigPanel() { return __wf.refreshWorkflowConfigPanel.apply(null, arguments); }
    function renderBlueprintAdherencePanel() { return __wf.renderBlueprintAdherencePanel.apply(null, arguments); }
    function renderLoopRunTicketContext() { return __wf.renderLoopRunTicketContext.apply(null, arguments); }
    function renderRunPacketEvidence() { return __wf.renderRunPacketEvidence.apply(null, arguments); }
    function renderSteps() { return __wf.renderSteps.apply(null, arguments); }
    function renderWorkflowBoardTimeTotal() { return __wf.renderWorkflowBoardTimeTotal.apply(null, arguments); }
    function runMetaText() { return __wf.runMetaText.apply(null, arguments); }
    function showConfirmModal() { return __wf.showConfirmModal.apply(null, arguments); }
    function showInputModal() { return __wf.showInputModal.apply(null, arguments); }
    function snack() { return __wf.snack.apply(null, arguments); }
    function startPolling() { return __wf.startPolling.apply(null, arguments); }
    function stopPolling() { return __wf.stopPolling.apply(null, arguments); }
    function switchTab() { return __wf.switchTab.apply(null, arguments); }
    function workflowCleanStringList() { return __wf.workflowCleanStringList.apply(null, arguments); }
    function workflowErrorText() { return __wf.workflowErrorText.apply(null, arguments); }
    function workflowFeedbackText() { return __wf.workflowFeedbackText.apply(null, arguments); }
    function workflowHasActiveRuns() { return __wf.workflowHasActiveRuns.apply(null, arguments); }
    function workflowQueueTicketById() { return __wf.workflowQueueTicketById.apply(null, arguments); }

    // ── Runs tab ──
    function renderRuns(runs) {
        var el = document.getElementById("wf-runs-list");
        var empty = document.getElementById("wf-runs-empty");
        var clearBtn = document.getElementById("wf-clear-runs-btn");
        var filterHint = document.getElementById("wf-runs-filter-hint");
        if (!el || !empty) return;
        runs = (Array.isArray(runs) ? runs : []).filter(function (run) {
            var status = String(run && run.status || "").toLowerCase();
            return status !== "running" && status !== "waiting";
        });
        __wf.latestWorkflowRunHistoryAll = runs.slice();
        runs = filterRunsForSelectedTicket(runs);
        latestWorkflowRunHistory = runs;
        renderLoopRunTicketContext();
        if (filterHint) {
            if (__wf.workflowRunsFilterTicketId) {
                var ticket = workflowQueueTicketById(__wf.workflowRunsFilterTicketId);
                filterHint.classList.remove("hidden");
                filterHint.innerHTML = 'Showing runs for <strong>' + esc(ticket ? (ticket.title || ("Ticket #" + ticket.id)) : ("Ticket #" + __wf.workflowRunsFilterTicketId)) +
                    '</strong> · <button type="button" class="wf-runs-clear-filter text-[#f97316] hover:underline">Show all</button>';
            } else {
                filterHint.classList.add("hidden");
                filterHint.innerHTML = "";
            }
        }
        if (__wf.currentWorkflowId && runs.length) {
            __wf.workflowRunsSeenByWorkflowId[String(__wf.currentWorkflowId)] = true;
        }
        if (clearBtn) clearBtn.disabled = !runs.length;
        if (!runs.length) { el.innerHTML = ""; empty.classList.remove("hidden"); return; }
        empty.classList.add("hidden");
        el.innerHTML = runs.map(function (r) {
            var statusColor = { running: "text-blue-400", completed: "text-green-400", failed: "text-red-400", cancelled: "text-gray-400", waiting: "text-amber-400" }[r.status] || "text-gray-400";
            var started = r.started_at ? new Date(r.started_at).toLocaleString() : "—";
            var ended = r.completed_at ? new Date(r.completed_at).toLocaleString() : "—";
            var meta = runMetaText(r, __wf.currentWorkflow && __wf.currentWorkflow.name);
            return '<div class="wf-run-item bg-[#152054]/50 rounded px-3 py-2 border border-white/10 cursor-pointer hover:border-[#f97316]/40" data-run-id="' + r.id + '" data-ticket-id="' + esc(r.ticket_id || "") + '" title="View loop activity for this run">' +
                '<div class="flex items-center gap-3">' +
                    '<span class="text-xs text-gray-500">#' + r.id + '</span>' +
                    '<span class="text-xs ' + statusColor + ' font-medium">' + esc(r.status) + '</span>' +
                    '<span class="text-xs px-1.5 py-0.5 rounded bg-white/10 text-gray-300">' + esc(meta.sourceText) + '</span>' +
                    '<span class="text-xs text-gray-500 ml-auto">' + started + '</span>' +
                    '<span class="text-xs text-gray-600">→</span>' +
                    '<span class="text-xs text-gray-500">' + ended + '</span>' +
                    '<button type="button" class="wf-run-item-rerun px-2 py-0.5 rounded border border-[#f97316]/50 text-[#f97316] text-[10px] hover:bg-[#f97316]/10" data-ticket-id="' + esc(r.ticket_id || "") + '" title="Run this ticket again">Run again</button>' +
                '</div>' +
                '<div class="mt-2 grid grid-cols-1 md:grid-cols-4 gap-1 text-xs">' +
                    '<div><span class="text-gray-500">Board:</span> <span class="text-gray-200">' + esc(meta.boardText) + '</span></div>' +
                    '<div><span class="text-gray-500">Ticket:</span> <span class="text-gray-200">' + esc(meta.ticketText) + '</span></div>' +
                    '<div><span class="text-gray-500">Project:</span> <span class="text-gray-200">' + esc(meta.projectText) + '</span></div>' +
                    '<div><span class="text-gray-500">Workflow:</span> <span class="text-gray-200">' + esc(meta.workflowText || (__wf.currentWorkflow && __wf.currentWorkflow.name) || "") + '</span></div>' +
                '</div>' +
                renderRunPacketEvidence(r.result_packet, r) +
            '</div>';
        }).join('');
    }

    function loadWorkflowRunHistory(options) {
        options = options || {};
        if (!__wf.currentWorkflowId) {
            renderRuns([]);
            return Promise.resolve([]);
        }
        return api("GET", "/workflows/" + __wf.currentWorkflowId + "/runs?limit=100")
            .then(function (runs) {
                renderRuns(runs || []);
                renderWorkflowBoardTimeTotal();
                return runs || [];
            })
            .catch(function (e) {
                if (!options.quiet) snack(e.message || "Failed to load run history", "error");
                return [];
            });
    }

    function syncWorkflowRunsTabVisibility() {
        var runsTabBtn = document.getElementById("wf-runs-tab-btn");
        if (!runsTabBtn) return;
        var hasActiveCurrentWorkflowRuns = workflowHasActiveRuns();
        var hasKnownRunHistory = !!(
            __wf.currentWorkflowId &&
            (
                __wf.workflowRunsSeenByWorkflowId[String(__wf.currentWorkflowId)] ||
                (latestWorkflowRunHistory || []).length
            )
        );
        runsTabBtn.classList.toggle("hidden", !(hasActiveCurrentWorkflowRuns || hasKnownRunHistory));
        if (!hasActiveCurrentWorkflowRuns && !hasKnownRunHistory) {
            var activeRunsTab = document.querySelector(".wf-tab.active[data-tab='runs']");
            if (activeRunsTab) switchTab("tickets", { persist: false });
        }
    }

    function switchRunsSubtab(tab) {
        __wf.workflowRunsSubtab = (
            tab === "sessions"
            || tab === "timeline"
            || tab === "memory"
            || tab === "history"
            || tab === "inbox"
        ) ? tab : "active";
        document.querySelectorAll(".wf-runs-subtab").forEach(function (btn) {
            var active = (btn.dataset.runsTab || "active") === __wf.workflowRunsSubtab;
            btn.classList.toggle("text-white", active);
            btn.classList.toggle("text-gray-400", !active);
            btn.style.borderColor = active ? "#f97316" : "transparent";
        });
        document.querySelectorAll(".wf-runs-pane").forEach(function (pane) {
            pane.classList.add("hidden");
        });
        var pane = document.getElementById("wf-runs-pane-" + __wf.workflowRunsSubtab);
        if (pane) pane.classList.remove("hidden");
        if (__wf.workflowRunsSubtab === "timeline") loadOrchestratorTimeline({ quiet: true });
        if (__wf.workflowRunsSubtab === "memory") loadWorkflowSteeringMemory({ quiet: true });
        if (__wf.workflowRunsSubtab === "history") loadWorkflowRunHistory({ quiet: true });
        if (__wf.workflowRunsSubtab === "inbox") loadWorkIntakeInbox({ quiet: true });
    }

    function loadWorkIntakeInbox(opts) {
        opts = opts || {};
        var list = document.getElementById("wf-intake-inbox-list");
        var empty = document.getElementById("wf-intake-inbox-empty");
        if (!list) return;
        fetch("/api/settings/workflows/intake/inbox?limit=40")
            .then(function (r) { return r.json(); })
            .then(function (data) {
                var items = (data && data.items) || [];
                list.innerHTML = items.map(function (item) {
                    var eventId = item.event_id;
                    var text = esc(item.text || item.response_text || "");
                    var meta = esc([item.source, item.action, item.status].filter(Boolean).join(" · "));
                    var ticket = item.ticket_id ? ("#" + item.ticket_id) : "";
                    var run = item.workflow_run_id ? ("run #" + item.workflow_run_id) : "";
                    return (
                        '<div class="rounded border border-white/10 bg-[#12183a]/70 p-3" data-event-id="' + esc(eventId) + '">' +
                        '<div class="flex items-start justify-between gap-2">' +
                        '<div class="min-w-0">' +
                        '<p class="text-xs text-gray-300 break-words">' + text + '</p>' +
                        '<p class="mt-1 text-[11px] text-gray-500">' + meta + (ticket || run ? " · " + esc([ticket, run].filter(Boolean).join(" · ")) : "") + '</p>' +
                        '</div>' +
                        '</div>' +
                        '<div class="mt-2 flex flex-wrap gap-1">' +
                        '<button type="button" class="wf-inbox-action px-2 py-1 rounded border border-white/20 text-gray-300 text-[11px] hover:bg-white/10" data-action="push">Push to Loop</button>' +
                        '<button type="button" class="wf-inbox-action px-2 py-1 rounded border border-white/20 text-gray-300 text-[11px] hover:bg-white/10" data-action="continue">Continue</button>' +
                        '<button type="button" class="wf-inbox-action px-2 py-1 rounded border border-white/20 text-gray-300 text-[11px] hover:bg-white/10" data-action="steer">Steer</button>' +
                        '<button type="button" class="wf-inbox-action px-2 py-1 rounded border border-red-500/40 text-red-300 text-[11px] hover:bg-red-500/10" data-action="stop">Stop</button>' +
                        '<button type="button" class="wf-inbox-action px-2 py-1 rounded border border-white/20 text-gray-400 text-[11px] hover:bg-white/10" data-action="dismiss">Dismiss</button>' +
                        '</div>' +
                        '</div>'
                    );
                }).join("");
                if (empty) empty.classList.toggle("hidden", items.length > 0);
                list.querySelectorAll(".wf-inbox-action").forEach(function (btn) {
                    btn.addEventListener("click", function () {
                        var card = btn.closest("[data-event-id]");
                        var eventId = card && card.getAttribute("data-event-id");
                        var action = btn.getAttribute("data-action") || "";
                        if (!eventId || !action) return;
                        function submitInboxAction(message) {
                            fetch("/api/settings/workflows/intake/inbox/" + encodeURIComponent(eventId) + "/action", {
                                method: "POST",
                                headers: { "Content-Type": "application/json" },
                                body: JSON.stringify({ action: action, message: message || "" })
                            }).then(function (r) { return r.json(); }).then(function (result) {
                                if (result && result.success === false) {
                                    snack(result.error || "Inbox action failed", "error");
                                    return;
                                }
                                snack("Inbox: " + action, "success");
                                loadWorkIntakeInbox({ quiet: true });
                                loadActiveRuns();
                            }).catch(function () {
                                snack("Inbox action failed", "error");
                            });
                        }
                        if (action === "steer") {
                            showInputModal({
                                title: "Steer this run",
                                message: "Tell the orchestrator what should change while preserving the ticket goal.",
                                placeholder: "Add a correction, constraint, or new direction…",
                                confirmLabel: "Send steer",
                                onConfirm: function (message) {
                                    if (String(message || "").trim()) submitInboxAction(message);
                                }
                            });
                            return;
                        }
                        submitInboxAction("");
                    });
                });
            })
            .catch(function () {
                if (!opts.quiet) snack("Could not load intake inbox", "error");
            });
    }

    function submitWorkIntakeCompose() {
        var input = document.getElementById("wf-intake-compose");
        if (!input) return;
        var text = String(input.value || "").trim();
        if (!text) return;
        fetch("/api/settings/workflows/intake/ingest", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ source: "web", user_text: text })
        }).then(function (r) { return r.json(); }).then(function (data) {
            if (!data || data.success === false) {
                snack((data && data.error) || "Intake failed", "error");
                return;
            }
            input.value = "";
            var decision = (data && data.decision) || {};
            snack(decision.response_text || ("Intake: " + (decision.action || "ok")), "success");
            loadWorkIntakeInbox({ quiet: true });
            loadActiveRuns();
        }).catch(function () {
            snack("Intake failed", "error");
        });
    }

    function loopFeedSelectableRuns() {
        var active = currentWorkflowActiveRuns();
        var activeIds = {};
        active.forEach(function (r) { activeIds[String(r.id)] = true; });
        var history = (__wf.latestWorkflowRunHistoryAll || []).filter(function (r) {
            return r && r.id && !activeIds[String(r.id)];
        });
        var runs = active.concat(history);
        // An active run stays visible even while the operator browses tickets
        // from another board. History remains scoped to the selected ticket.
        if (active.length) {
            var selectedHistory = !__wf.selectedWorkflowQueueTicketId ? [] : history.filter(function (r) {
                return r && r.ticket_id && String(r.ticket_id) === String(__wf.selectedWorkflowQueueTicketId);
            });
            return active.concat(selectedHistory);
        }
        if (!__wf.selectedWorkflowQueueTicketId) return [];
        return runs.filter(function (r) {
            return r && r.ticket_id && String(r.ticket_id) === String(__wf.selectedWorkflowQueueTicketId);
        });
    }

    function runRecordById(runId) {
        if (!runId) return null;
        return (__wf.latestActiveRuns || []).concat(__wf.latestWorkflowRunHistoryAll || []).filter(function (r) {
            return String(r.id) === String(runId);
        })[0] || null;
    }

    function loopFeedContextRun() {
        var active = loopFeedActiveRun();
        if (active) return active;
        return runRecordById(__wf.loopFeedRunId);
    }

    function currentWorkflowActiveRuns() {
        return (__wf.latestActiveRuns || []).filter(function (r) {
            return __wf.currentWorkflowId && String(r.workflow_id) === String(__wf.currentWorkflowId);
        });
    }

    function syncSteeringRunSelect() {
        var select = document.getElementById("wf-steering-run-select");
        if (!select) return;
        var runs = currentWorkflowActiveRuns();
        var prev = __wf.workflowMemoryRunId ? String(__wf.workflowMemoryRunId) : "";
        if (!runs.length) {
            select.innerHTML = '<option value="">No active run</option>';
            __wf.workflowMemoryRunId = null;
            return;
        }
        select.innerHTML = runs.map(function (r) {
            var label = "Run #" + r.id + " · " + (r.status || "running");
            if (r.ticket_title) label += " · " + r.ticket_title;
            return '<option value="' + esc(r.id) + '">' + esc(label) + '</option>';
        }).join("");
        var ids = runs.map(function (r) { return String(r.id); });
        if (!__wf.workflowMemoryRunId || ids.indexOf(String(__wf.workflowMemoryRunId)) < 0) {
            __wf.workflowMemoryRunId = runs[0].id;
        }
        if (!__wf.loopFeedRunId || ids.indexOf(String(__wf.loopFeedRunId)) < 0) {
            __wf.loopFeedRunId = __wf.workflowMemoryRunId;
        }
        select.value = String(__wf.workflowMemoryRunId);
    }

    function steeringSourceLabel(source, eventType) {
        var src = String(source || "workflow");
        var evt = String(eventType || "feedback");
        if (src.indexOf("cursor") >= 0 || src.indexOf("codex") >= 0 || src === "ide") return "IDE";
        if (evt === "user_feedback" || evt === "continuation") return "You";
        if (evt === "harness_steer") return "Steer";
        return src;
    }

    function formatSteeringTs(ts) {
        var n = Number(ts);
        if (!n) return "";
        return new Date(n * 1000).toLocaleString();
    }

    function renderSteeringMemory(snapshot) {
        var body = document.getElementById("wf-steering-memory-body");
        if (!body) return;
        if (!snapshot || !snapshot.run_id) {
            body.innerHTML = '<p class="text-sm text-gray-500">Select a workflow with an active run to see steering memory.</p>';
            latestSteeringMemory = null;
            return;
        }
        latestSteeringMemory = snapshot;
        var log = Array.isArray(snapshot.steering_log) ? snapshot.steering_log : [];
        var rules = Array.isArray(snapshot.learned_rules) ? snapshot.learned_rules : [];
        var live = snapshot.live_agent_summary || {};
        var boardId = snapshot.board_id;

        var liveHtml = "";
        if (live.latest_user_steer || live.latest_terminal_summary || snapshot.worker_question) {
            liveHtml = '<div class="rounded border border-amber-500/25 bg-amber-500/10 p-3">' +
                '<p class="text-xs text-amber-100 font-medium">Live worker context</p>' +
                (live.latest_user_steer ? '<p class="mt-1 text-xs text-gray-300">Latest steer: ' + esc(live.latest_user_steer) + '</p>' : '') +
                (snapshot.worker_question ? '<p class="mt-1 text-xs text-gray-300">Worker asks: ' + esc(snapshot.worker_question) + '</p>' : '') +
                (live.latest_terminal_summary ? '<p class="mt-1 text-xs text-gray-400">Summary: ' + esc(live.latest_terminal_summary) + '</p>' : '') +
            '</div>';
        }

        var logHtml = log.length ? log.map(function (entry) {
            var label = steeringSourceLabel(entry.source, entry.event_type);
            return '<div class="rounded border border-white/10 bg-[#10183f] px-3 py-2">' +
                '<div class="flex items-start justify-between gap-2">' +
                    '<span class="text-[10px] uppercase tracking-wide px-1.5 py-0.5 rounded border border-white/15 text-gray-400">' + esc(label) + '</span>' +
                    '<span class="text-[11px] text-gray-500 flex-shrink-0">' + esc(formatSteeringTs(entry.ts)) + '</span>' +
                '</div>' +
                '<p class="mt-1 text-sm text-gray-200 whitespace-pre-wrap">' + esc(entry.message || "") + '</p>' +
            '</div>';
        }).join("") : '<p class="text-sm text-gray-500">No steering entries yet. Continue a waiting step, steer the harness, or work in Cursor/Codex during this run.</p>';

        var rulesHtml = rules.length ? rules.map(function (rule) {
            var linked = rule.run_linked ? '<span class="text-[10px] text-[#f97316]">This run</span>' : "";
            var enabled = !!rule.enabled;
            return '<div class="rounded border border-white/10 bg-[#152054]/45 px-3 py-2">' +
                '<div class="flex items-start gap-2">' +
                    '<label class="mt-0.5 flex items-center gap-2 text-xs text-gray-400 flex-shrink-0">' +
                        '<input type="checkbox" class="wf-steering-rule-toggle rounded border-white/20"' +
                            (enabled ? " checked" : "") +
                            ' data-board-id="' + esc(boardId || "") + '" data-rule-id="' + esc(rule.id) + '">' +
                        '<span>' + (enabled ? "On" : "Off") + '</span>' +
                    '</label>' +
                    '<div class="min-w-0 flex-1">' +
                        '<p class="text-sm text-gray-200">' + esc(rule.summary || "") + '</p>' +
                        '<div class="mt-1 flex flex-wrap gap-2 text-[11px] text-gray-500">' +
                            '<span>' + esc(rule.rule_type || "rule") + '</span>' +
                            (rule.evidence_count ? '<span>×' + esc(rule.evidence_count) + '</span>' : "") +
                            linked +
                        '</div>' +
                    '</div>' +
                '</div>' +
            '</div>';
        }).join("") : '<p class="text-sm text-gray-500">No board learned rules yet.</p>';

        var adaptive = (snapshot.adaptive_quality_memory || "").trim();
        var adaptiveHtml = adaptive ?
            '<details class="rounded border border-sky-500/25 bg-sky-500/5 p-3"><summary class="text-xs text-sky-200 cursor-pointer">Workflow adaptive memory</summary>' +
            '<pre class="mt-2 max-h-40 overflow-auto whitespace-pre-wrap text-xs text-gray-300">' + esc(adaptive) + '</pre></details>' : "";

        var preview = (snapshot.prompt_preview || "").trim();
        var previewHtml = preview ?
            '<details class="rounded border border-white/10 bg-[#0d1333]/60 p-3"><summary class="text-xs text-gray-300 cursor-pointer">What the next step sees</summary>' +
            '<pre class="mt-2 max-h-48 overflow-auto whitespace-pre-wrap text-xs text-gray-400 font-mono">' + esc(preview) + '</pre></details>' : "";

        body.innerHTML =
            (liveHtml ? liveHtml : "") +
            '<div><p class="text-xs font-medium text-white mb-2">Steering log</p><div class="space-y-2">' + logHtml + '</div></div>' +
            '<div class="mt-3"><p class="text-xs font-medium text-white mb-2">Board learned rules</p><div class="space-y-2">' + rulesHtml + '</div></div>' +
            adaptiveHtml +
            previewHtml;

        body.querySelectorAll(".wf-steering-rule-toggle").forEach(function (input) {
            input.addEventListener("change", function () {
                toggleSteeringLearnedRule(input.dataset.boardId, input.dataset.ruleId, input.checked);
            });
        });
    }

    function toggleSteeringLearnedRule(boardId, ruleId, enabled) {
        if (!boardId || !ruleId) return;
        api("PATCH", "/tickets/boards/" + encodeURIComponent(boardId) + "/orchestrator-learned-rules/" + encodeURIComponent(ruleId), {
            enabled: !!enabled
        }).then(function () {
            snack(enabled ? "Rule enabled for routing" : "Rule disabled", "success");
            loadWorkflowSteeringMemory({ quiet: true });
        }).catch(function (e) {
            snack(e.message || "Failed to update rule", "error");
            loadWorkflowSteeringMemory({ quiet: true });
        });
    }

    function loadWorkflowSteeringMemory(options) {
        options = options || {};
        syncSteeringRunSelect();
        if (!__wf.currentWorkflowId || !__wf.workflowMemoryRunId) {
            renderSteeringMemory(null);
            return Promise.resolve(null);
        }
        return api("GET", "/workflows/" + __wf.currentWorkflowId + "/runs/" + __wf.workflowMemoryRunId + "/steering-memory")
            .then(function (snapshot) {
                renderSteeringMemory(snapshot);
                return snapshot;
            })
            .catch(function (e) {
                renderSteeringMemory(null);
                if (!options.quiet) snack(e.message || "Failed to load steering memory", "error");
                return null;
            });
    }

    function clearWorkflowRunAudit() {
        if (!__wf.currentWorkflowId) return;
        showConfirmModal({
            title: "Clear history",
            message: "Clear completed run history for this workflow?\n\nThis removes finished run records so you can start fresh. Active runs, executor logs, and event streams are not removed.",
            confirmLabel: "Clear",
            onConfirm: function () {
                var btn = document.getElementById("wf-clear-runs-btn");
                if (btn) btn.disabled = true;
                api("DELETE", "/workflows/" + __wf.currentWorkflowId + "/runs")
                    .then(function (data) {
                        snack(workflowFeedbackText(data, "Activity log cleared"));
                        stopPolling();
                        loadDetail(__wf.currentWorkflowId);
                        loadList();
                        loadActiveRuns();
                    })
                    .catch(function (e) {
                        if (btn) btn.disabled = false;
                        snack(workflowErrorText(e, "Failed to clear workflow history"), "error");
                    });
            },
        });
    }

    function clearWorkflowExecutionSessions() {
        if (!__wf.currentWorkflowId) return;
        showConfirmModal({
            title: "Clear executor log",
            message: "Clear the executor log for this workflow?\n\nThis removes CLI/IDE execution sessions only. Run history and event logs stay intact.",
            confirmLabel: "Clear",
            onConfirm: function () {
                var btn = document.getElementById("wf-clear-execution-sessions");
                if (btn) btn.disabled = true;
                api("DELETE", "/workflows/" + __wf.currentWorkflowId + "/executor-sessions")
                    .then(function (data) {
                        snack(workflowFeedbackText(data, "Executor log cleared"));
                        __wf.expandedWorkflowExecutionSessionId = null;
                        loadWorkflowExecutionSessions();
                        refreshWorkflowCliTabIfVisible();
                    })
                    .catch(function (e) {
                        if (btn) btn.disabled = false;
                        snack(workflowErrorText(e, "Failed to clear executor log"), "error");
                    });
            },
        });
    }

    function clearWorkflowEvents() {
        if (!__wf.currentWorkflowId) return;
        showConfirmModal({
            title: "Clear event stream",
            message: "Clear the event stream for this workflow?\n\nThis removes orchestration events only. Run history and executor logs stay intact.",
            confirmLabel: "Clear",
            onConfirm: function () {
                var btn = document.getElementById("wf-clear-orchestrator-events");
                if (btn) btn.disabled = true;
                api("DELETE", "/workflows/" + __wf.currentWorkflowId + "/events")
                    .then(function (data) {
                        snack(workflowFeedbackText(data, "Workflow events cleared"));
                        loadOrchestratorTimeline();
                    })
                    .catch(function (e) {
                        if (btn) btn.disabled = false;
                        snack(workflowErrorText(e, "Failed to clear workflow events"), "error");
                    });
            },
        });
    }

    // ── Loop activity feed (steering + run events) ──
    function isLoopTabVisible() {
        var tab = document.getElementById("wf-tab-loop");
        return !!(tab && !tab.classList.contains("hidden"));
    }

    function syncLoopFeedPanelHeight() {
        if (!isLoopTabVisible()) return;
        var scroll = document.getElementById("wf-detail-tab-scroll");
        var layout = document.querySelector("#wf-tab-loop .wf-loop-layout");
        var panel = document.getElementById("wf-loop-feed-panel");
        if (!layout || !panel) return;
        if (layout.style.minHeight) layout.style.minHeight = "";
        if (panel.style.minHeight) panel.style.minHeight = "";
    }

    function isLoopFeedExpanded() {
        var layout = document.querySelector("#wf-tab-loop .wf-loop-layout");
        return !!(layout && layout.classList.contains("wf-loop-layout--feed-expanded"));
    }

    function syncLoopFeedExpandUi() {
        var expanded = isLoopFeedExpanded();
        var layout = document.querySelector("#wf-tab-loop .wf-loop-layout");
        var scroll = document.getElementById("wf-detail-tab-scroll");
        var btn = document.getElementById("wf-loop-feed-expand-btn");
        if (scroll) scroll.classList.toggle("wf-tab-scroll--feed-expanded", expanded);
        if (btn) {
            btn.setAttribute("aria-expanded", expanded ? "true" : "false");
            btn.title = expanded ? "Collapse activity feed" : "Expand activity feed";
            btn.setAttribute("aria-label", expanded ? "Collapse activity feed" : "Expand activity feed");
        }
        if (layout && expanded) layout.style.minHeight = "";
    }

    function setLoopFeedExpanded(expanded, options) {
        options = options || {};
        var layout = document.querySelector("#wf-tab-loop .wf-loop-layout");
        if (!layout) return;
        layout.classList.toggle("wf-loop-layout--feed-expanded", !!expanded);
        syncLoopFeedExpandUi();
        if (options.persist !== false) {
            try {
                localStorage.setItem("wf_loop_feed_expanded", expanded ? "1" : "0");
            } catch (e) { /* ignore */ }
        }
        syncLoopFeedPanelHeight();
    }

    function toggleLoopFeedExpanded() {
        setLoopFeedExpanded(!isLoopFeedExpanded());
    }

    function restoreLoopFeedExpandedState() {
        try {
            setLoopFeedExpanded(localStorage.getItem("wf_loop_feed_expanded") === "1", { persist: false });
        } catch (e) {
            syncLoopFeedExpandUi();
        }
    }

    function loopFeedActiveRun() {
        if (!__wf.loopFeedRunId) return null;
        return (__wf.latestActiveRuns || []).filter(function (r) {
            return String(r.id) === String(__wf.loopFeedRunId);
        })[0] || null;
    }

    function syncLoopFeedRunSelect() {
        var select = document.getElementById("wf-loop-feed-run-select");
        var runs = loopFeedSelectableRuns();
        if (!__wf.loopFeedRunId || !runs.some(function (r) { return String(r.id) === String(__wf.loopFeedRunId); })) {
            var active = loopFeedSelectableRuns();
            __wf.loopFeedRunId = active.length ? active[0].id : (runs.length ? runs[0].id : null);
        }
        if (select) {
            if (!runs.length) {
                select.classList.add("hidden");
                select.innerHTML = "";
            } else {
                select.classList.toggle("hidden", runs.length <= 1);
                select.innerHTML = runs.map(function (r) {
                    var label = "Run #" + r.id;
                    if (r.ticket_title) label += " · " + r.ticket_title;
                    if (r.current_step_name) label += " · " + r.current_step_name;
                    else if (r.status) label += " · " + r.status;
                    return '<option value="' + esc(r.id) + '">' + esc(label) + "</option>";
                }).join("");
                select.value = String(__wf.loopFeedRunId || runs[0].id);
            }
        }
        renderLoopRunTicketContext();
        updateLoopFeedComposeState();
    }

    function updateLoopFeedComposeState() {
        var input = document.getElementById("wf-loop-feed-input");
        var btn = document.getElementById("wf-loop-feed-steer-btn");
        var run = loopFeedActiveRun();
        var enabled = !!(__wf.currentWorkflowId && run && (run.status === "running" || run.status === "waiting"));
        if (input) {
            input.disabled = !enabled;
            input.placeholder = enabled
                ? (run.status === "waiting" ? "Reply to continue the run…" : "Steer the active run…")
                : "Start a ticket run to steer from here";
        }
        if (btn) btn.disabled = !enabled;
    }

    function loopFeedTimestamp(value) {
        if (!value) return 0;
        var n = Date.parse(value);
        if (!isNaN(n)) return n;
        var num = parseFloat(value);
        return isNaN(num) ? 0 : (num > 1e12 ? num : num * 1000);
    }

    function loopFeedKindForEvent(event) {
        var type = String((event && event.event_type) || "").toLowerCase();
        if (type.indexOf("preflight") >= 0) return "event";
        if (type.indexOf("step") >= 0 || type === "loop_iteration" || type === "loop_started") return "step";
        if (type.indexOf("wait") >= 0 || type === "approval_requested" || type === "route_approval_granted") return "waiting";
        if (type.indexOf("steer") >= 0 || type.indexOf("feedback") >= 0) return "steer";
        return "event";
    }

    function loopFeedFormatEventSummary(event) {
        var type = String((event && event.event_type) || "").toLowerCase();
        var subtype = String((event && (event.legacy_event_type || event.subtype)) || "").toLowerCase();
        var summary = String((event && event.summary) || "").trim();
        var payload = event && event.payload && typeof event.payload === "object" ? event.payload : {};
        var evidence = event && event.evidence && typeof event.evidence === "object" ? event.evidence : {};
        var validation = evidence.validation && typeof evidence.validation === "object" ? evidence.validation : {};
        var status = String((event && event.status) || payload.decision || "").toLowerCase();
        if (subtype === "provider_failover") {
            var failedBackend = String(payload.failed_backend || "the first worker").toLowerCase();
            var fallbackBackend = String(payload.fallback_backend || "another worker").toLowerCase();
            var failedLabel = (failedBackend === "pi" || failedBackend === "ollama") ? "The local model" : failedBackend;
            var fallbackLabel = fallbackBackend === "codex" ? "Codex" :
                (fallbackBackend === "claude_code" ? "Claude Code" : fallbackBackend);
            return failedLabel.charAt(0).toUpperCase() + failedLabel.slice(1) +
                " couldn't complete this step, so the orchestrator switched to " +
                fallbackLabel + " and continued automatically.";
        }
        if (type === "workflow_step_completed") {
            var stepName = payload.step_name || "Step";
            if (status === "failed" || status === "fail" || validation.verdict === "fail") {
                var reason = validation.correction_hint || payload.correction_hint || "";
                if (!reason && validation.expected) {
                    reason = "Expected: " + validation.expected;
                }
                return stepName + " failed" + (reason ? ". " + reason : ".");
            }
            return stepName + " passed.";
        }
        if (summary) {
            // Worker commentary is useful, but backend prefixes are not part of
            // the human update shown in Mission Control.
            return summary.replace(/^(?:codex|claude|pi)\s+/i, "");
        }
        if (type === "workflow_run_started") return "Run started.";
        if (type === "workflow_run_completed") return "Run finished.";
        if (type === "workflow_run_cancelled") return "Run cancelled.";
        if (type === "loop_started") return "Loop started.";
        if (type === "loop_iteration") {
            var iter = payload.iteration != null ? payload.iteration : payload.loop_iteration;
            return iter != null ? ("Loop iteration " + iter) : "Loop iteration advanced.";
        }
        if (type === "harness_steer") return payload.message || "Steering sent to project agent.";
        return event.event_type || "Run update";
    }

    function loopFeedEventDetailLines(event) {
        var payload = event && event.payload && typeof event.payload === "object" ? event.payload : {};
        var evidence = event && event.evidence && typeof event.evidence === "object" ? event.evidence : {};
        var validation = evidence.validation && typeof evidence.validation === "object" ? evidence.validation : {};
        var lines = [];
        if (payload.step_name) lines.push("Step: " + payload.step_name);
        if (payload.action_type) {
            var executorLabels = {
                send_to_project_cli: "Project coding agent",
                agent_instruction: "Orchestrator agent",
                playwright: "Browser validation",
                run_command: "Project command"
            };
            lines.push("Worker: " + (executorLabels[payload.action_type] || String(payload.action_type).replace(/_/g, " ")));
        }
        if (validation.validation_type) lines.push("Check: " + validation.validation_type);
        if (validation.verdict === "fail" && validation.expected) {
            lines.push("Expected: " + validation.expected);
        }
        var orch = validation.orchestrator_validator && typeof validation.orchestrator_validator === "object"
            ? validation.orchestrator_validator
            : (payload.orchestrator_validator || {});
        if (orch.correction_hint) lines.push(orch.correction_hint);
        else if (orch.explanation) lines.push(orch.explanation);
        if (payload.decision && payload.decision.backend) {
            lines.push("Route: " + payload.decision.backend + (payload.decision.model ? " / " + payload.decision.model : ""));
            var decisionSkills = workflowCleanStringList(payload.decision.skills);
            if (decisionSkills.length) lines.push("Skills: " + decisionSkills.join(", "));
        }
        if (payload.backend_id || payload.model) {
            lines.push("Route: " + (payload.backend_id || payload.route_backend || "backend") + (payload.model ? " / " + payload.model : ""));
        }
        if (payload.preflight && typeof payload.preflight === "object") {
            var pf = payload.preflight;
            if (pf.state) lines.push("Setup: " + pf.state);
            if (pf.message) lines.push(pf.message);
            if (pf.setup_instructions) lines.push(pf.setup_instructions);
        }
        if (payload.route_backend) lines.push("Backend: " + payload.route_backend);
        var payloadSkills = workflowCleanStringList(payload.skills);
        var payloadTools = workflowCleanStringList(payload.tools);
        var payloadContext = workflowCleanStringList(payload.context);
        if (payloadSkills.length) lines.push("Skills: " + payloadSkills.join(", "));
        if (payloadTools.length) lines.push("Tools: " + payloadTools.join(", "));
        if (payloadContext.length) lines.push("Context: " + payloadContext.join(", "));
        if (payload.correction_hint) lines.push(payload.correction_hint);
        if (evidence.result_preview) lines.push(evidence.result_preview);
        if (evidence.error) lines.push("Error: " + evidence.error);
        return lines.filter(Boolean).slice(0, 8);
    }

    function steeringEntryToFeedItem(entry) {
        if (!entry || !entry.message) return null;
        var run = loopFeedActiveRun();
        return {
            id: "steer-" + String(entry.ts || entry.created_at || entry.message).slice(0, 48),
            kind: "steer",
            title: steeringSourceLabel(entry.source, entry.event_type),
            body: String(entry.message || "").trim(),
            ts: loopFeedTimestamp(entry.ts ? entry.ts * 1000 : entry.created_at),
            detail: [],
            step_id: entry.step_id || (run && run.current_step_id) || null,
            step_name: entry.step_name || (run && run.current_step_name) || ""
        };
    }

    function mergeLoopFeedItems(events, steeringLog, optimisticSteers) {
        var items = [];
        (events || []).forEach(function (event, idx) {
            var payload = event && event.payload && typeof event.payload === "object" ? event.payload : {};
            items.push({
                id: "evt-" + String(event.id || idx),
                kind: loopFeedKindForEvent(event),
                title: String(event.subtype || event.legacy_event_type || event.event_type || "event").replace(/_/g, " "),
                body: loopFeedFormatEventSummary(event),
                ts: loopFeedTimestamp(event.created_at),
                detail: loopFeedEventDetailLines(event),
                event_type: String(event.event_type || ""),
                subtype: String(event.subtype || event.legacy_event_type || ""),
                status: String(event.status || ""),
                step_id: event.step_id || payload.step_id || null,
                step_name: payload.step_name || event.step_name || "",
                payload: payload,
                evidence: event && event.evidence && typeof event.evidence === "object" ? event.evidence : {}
            });
        });
        (steeringLog || []).forEach(function (entry) {
            var item = steeringEntryToFeedItem(entry);
            if (item) items.push(item);
        });
        (optimisticSteers || []).forEach(function (entry) {
            items.push(entry);
        });
        items.sort(function (a, b) { return (a.ts || 0) - (b.ts || 0); });
        return items;
    }

    function loopFeedStepState(group, activeRun) {
        var currentStepId = activeRun && activeRun.current_step_id != null ? String(activeRun.current_step_id) : "";
        if (group.step_id && currentStepId && String(group.step_id) === currentStepId) {
            return activeRun.status === "waiting" ? "waiting" : "running";
        }
        var events = group.items || [];
        var completed = events.slice().reverse().filter(function (item) {
            return String(item.subtype || item.title || "").replace(/ /g, "_").toLowerCase() === "workflow_step_completed";
        })[0];
        if (completed) {
            var completedStatus = String(completed.status || "").toLowerCase();
            return completedStatus === "failed" || completedStatus === "error" || completedStatus === "fail" ? "failed" : "passed";
        }
        var failed = events.some(function (item) {
            var status = String(item.status || "").toLowerCase();
            var type = String(item.event_type || "").toLowerCase();
            var subtype = String(item.subtype || "").toLowerCase();
            return type === "worker_failed" || subtype === "worker_failed" || subtype === "workflow_step_failed" ||
                ((status === "failed" || status === "error") && subtype.indexOf("preflight") >= 0);
        });
        if (failed) return "failed";
        return "pending";
    }

    function loopFeedBuildStepGroups(items) {
        var activeRun = loopFeedActiveRun();
        var workflowSteps = __wf.currentWorkflow && Array.isArray(__wf.currentWorkflow.steps) ? __wf.currentWorkflow.steps : [];
        var groups = [];
        var byKey = {};
        workflowSteps.forEach(function (step, idx) {
            var key = step && step.id != null ? String(step.id) : ("position-" + idx);
            var group = {
                key: key,
                step_id: step && step.id != null ? step.id : null,
                index: idx + 1,
                title: (step && (step.name || step.title)) || ("Step " + (idx + 1)),
                items: []
            };
            byKey[key] = group;
            groups.push(group);
        });
        (items || []).forEach(function (item) {
            var key = item && item.step_id != null ? String(item.step_id) : "run";
            var group = byKey[key];
            if (!group) {
                // Run-level lifecycle events belong in the summary/transcript,
                // not in the phase rail. Creating a synthetic "Run activity"
                // phase made a seven-step workflow appear to have eight steps.
                if (key === "run" && workflowSteps.length) return;
                group = {
                    key: key,
                    step_id: key === "run" ? null : item.step_id,
                    index: groups.length + 1,
                    title: item.step_name || (key === "run" ? "Run activity" : ("Step " + key)),
                    items: []
                };
                byKey[key] = group;
                groups.push(group);
            } else if (!group.title && item.step_name) {
                group.title = item.step_name;
            }
            group.items.push(item);
        });
        groups.forEach(function (group) {
            group.state = loopFeedStepState(group, activeRun);
            group.open = group.state === "running" || group.state === "waiting" || group.items.length > 0;
            if (group.state === "pending" && group.items.length === 0) group.open = false;
        });
        return groups.filter(function (group) {
            return group.items.length || group.state === "running" || group.state === "waiting" || workflowSteps.length;
        });
    }

    function loopFeedRenderItem(item) {
        var when = item.ts ? new Date(item.ts).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "";
        var detailHtml = (item.detail || []).length
            ? '<div class="wf-loop-feed-msg-detail">' + item.detail.map(function (line) { return esc(line); }).join("<br>") + "</div>"
            : "";
        return '<div class="wf-loop-feed-msg wf-loop-feed-msg--' + esc(item.kind || "event") + '">' +
            '<div class="wf-loop-feed-msg-meta">' + esc(item.title || "Update") + (when ? " · " + esc(when) : "") + "</div>" +
            '<div class="wf-loop-feed-msg-bubble">' + esc(item.body || "") + detailHtml + "</div>" +
        "</div>";
    }

    function loopFeedStepGroupHtml(group, run) {
        var state = group.state || "pending";
        var seen = {};
        var useful = (group.items || []).filter(function (item) {
            if (loopFeedItemIsNoise(item)) return false;
            var key = [item.title || "", item.body || "", (item.detail || []).join("|")].join("::");
            if (seen[key]) return false;
            seen[key] = true;
            return true;
        });
        // A phase should explain its decisions and outcome without becoming a
        // second terminal. Older diagnostics remain available in the transcript.
        useful = useful.slice(-6);
        var body = useful.length
            ? useful.map(loopFeedRenderItem).join("")
            : '<p class="wf-loop-feed-step-empty">' +
                (state === "pending" ? "Waiting for the previous phase to pass." : "Waiting for a meaningful worker update.") +
              "</p>";
        var open = state === "running" || state === "waiting";
        return '<details class="wf-loop-feed-step wf-loop-feed-step--' + esc(state) + '" data-step-id="' + esc(group.step_id || "") + '"' + (open ? " open" : "") + '>' +
            '<summary class="wf-loop-feed-step-summary">' +
                '<span class="wf-loop-feed-step-index">' + esc(group.index || "") + "</span>" +
                '<span class="wf-loop-feed-step-title" title="' + esc(group.title || "") + '">' + esc(group.title || "Workflow phase") + "</span>" +
                '<span class="wf-loop-feed-step-state">' + esc(loopStepStatusLabel(state)) + "</span>" +
            "</summary>" +
            '<div class="wf-loop-feed-step-body">' + body + "</div>" +
        "</details>";
    }

    function loopFeedProgressRailHtml(groups) {
        return '<div class="wf-loop-feed-progress-rail" aria-label="Workflow phase status">' +
            (groups || []).map(function (group) {
                var state = group.state || "pending";
                return '<span class="wf-loop-feed-progress-dot wf-loop-feed-progress-dot--' + esc(state) + '" title="' +
                    esc((group.index || "") + ". " + (group.title || "Workflow phase") + " — " + loopStepStatusLabel(state)) + '">' +
                    esc(group.index || "") + "</span>";
            }).join("") +
        "</div>";
    }

    function loopTranscriptSubtype(event) {
        return String((event && (event.subtype || event.legacy_event_type || event.event_type)) || "event").toLowerCase();
    }

    function loopTranscriptKind(event) {
        var type = loopTranscriptSubtype(event);
        if (type.indexOf("handoff") >= 0 || type.indexOf("prompt") >= 0 || type === "message_end") return "prompt";
        if (type.indexOf("route") >= 0 || type.indexOf("preflight") >= 0 || type.indexOf("coordination_plan") >= 0) return "route";
        if (type.indexOf("command") >= 0 || type.indexOf("tool") >= 0 || type.indexOf("skill") >= 0) return "tool";
        if (type.indexOf("validation") >= 0 || type.indexOf("review") >= 0) return "check";
        if (type.indexOf("failover") >= 0 || type.indexOf("retry") >= 0 || type.indexOf("iteration") >= 0) return "retry";
        if (type.indexOf("completed") >= 0 || type.indexOf("output") >= 0 || type.indexOf("message_update") >= 0) return "output";
        return "event";
    }

    function loopTranscriptFind(value, keys, depth) {
        if (!value || depth > 5) return null;
        if (typeof value !== "object") return null;
        var i;
        for (i = 0; i < keys.length; i += 1) {
            if (Object.prototype.hasOwnProperty.call(value, keys[i])) {
                var direct = value[keys[i]];
                if (direct !== null && direct !== undefined && direct !== "") return direct;
            }
        }
        var values = Array.isArray(value) ? value : Object.keys(value).map(function (key) { return value[key]; });
        for (i = 0; i < values.length; i += 1) {
            var found = loopTranscriptFind(values[i], keys, depth + 1);
            if (found !== null && found !== undefined && found !== "") return found;
        }
        return null;
    }

    function loopTranscriptLabel(value) {
        return String(value || "")
            .replace(/_/g, " ")
            .replace(/\b\w/g, function (char) { return char.toUpperCase(); });
    }

    function loopTranscriptText(value, depth) {
        depth = depth || 0;
        if (value === null || value === undefined || value === "") return "";
        if (typeof value === "string") return value;
        if (typeof value !== "object") return String(value);
        if (depth > 3) return "More detail is available in developer data.";
        if (Array.isArray(value)) {
            return value.map(function (item) {
                var rendered = loopTranscriptText(item, depth + 1);
                return rendered ? "• " + rendered.replace(/\n/g, "\n  ") : "";
            }).filter(Boolean).join("\n");
        }
        return Object.keys(value).map(function (key) {
            var rendered = loopTranscriptText(value[key], depth + 1);
            if (!rendered) return "";
            return loopTranscriptLabel(key) + ": " + rendered.replace(/\n/g, "\n  ");
        }).filter(Boolean).join("\n");
    }

    function loopTranscriptBlock(label, value) {
        var textValue = loopTranscriptText(value);
        if (!textValue) return "";
        return '<div class="wf-loop-transcript-block"><span>' + esc(label) + '</span><pre>' + esc(textValue) + '</pre></div>';
    }

    function loopTranscriptRecordHtml(event, index) {
        var payload = event && event.payload && typeof event.payload === "object" ? event.payload : {};
        var evidence = event && event.evidence && typeof event.evidence === "object" ? event.evidence : {};
        var kind = loopTranscriptKind(event);
        var subtype = loopTranscriptLabel(loopTranscriptSubtype(event));
        var when = event && event.created_at ? new Date(event.created_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "";
        var prompt = loopTranscriptFind(payload, ["instruction", "prompt", "user_text", "request_text"], 0);
        var command = loopTranscriptFind(payload, ["command", "argv", "tool_call"], 0);
        var output = loopTranscriptFind(evidence, ["output", "stdout", "stderr", "result_preview", "result", "response"], 0) ||
            loopTranscriptFind(payload, ["output", "stdout", "stderr", "result_preview", "response"], 0);
        var decision = payload.decision && typeof payload.decision === "object" ? payload.decision : {};
        var route = [decision.backend || payload.backend_id || payload.route_backend, decision.model || payload.model].filter(Boolean).join(" / ");
        var skills = workflowCleanStringList(decision.skills || payload.skills);
        var tools = workflowCleanStringList(decision.tools || payload.tools);
        var validation = evidence.validation && typeof evidence.validation === "object" ? evidence.validation : null;
        var coordinationPlan = payload.coordination_plan && typeof payload.coordination_plan === "object" ? payload.coordination_plan : null;
        var coordinationRevision = payload.revision && typeof payload.revision === "object" ? payload.revision : null;
        var raw = { payload: payload, evidence: evidence };
        var runKey = String(__wf.loopFeedRunId || "");
        var recordKey = String((event && event.id) || index);
        var recordOpen = !!(loopTranscriptRecordOpenByRun[runKey] && loopTranscriptRecordOpenByRun[runKey][recordKey]);
        var blocks = "";
        blocks += loopTranscriptBlock("Prompt / handoff", prompt);
        blocks += loopTranscriptBlock("Route", route);
        blocks += loopTranscriptBlock("Skills", skills.length ? skills.join(", ") : "");
        blocks += loopTranscriptBlock("Tools", tools.length ? tools.join(", ") : "");
        blocks += loopTranscriptBlock("Command / tool call", command);
        blocks += loopTranscriptBlock("Worker output", output);
        blocks += loopTranscriptBlock("Validation", validation);
        blocks += loopTranscriptBlock("Whole-run allocation", coordinationPlan);
        blocks += loopTranscriptBlock("Plan revision", coordinationRevision);
        if (payload.version_pin || payload.blueprint || payload.power_budget) {
            blocks += loopTranscriptBlock("Version pin / blueprint", {
                version_pin: payload.version_pin || null,
                blueprint: payload.blueprint || null,
                power_budget: payload.power_budget || null,
                interrupt: payload.interrupt || null
            });
        }
        var kindLabels = { prompt: "Input", route: "Route", tool: "Tool", output: "Output", check: "Check", retry: "Retry", event: "Event" };
        return '<details class="wf-loop-transcript-record wf-loop-transcript-record--' + esc(kind) + '" data-record-key="' + esc(recordKey) + '"' + (recordOpen ? " open" : "") + '>' +
            '<summary><span class="wf-loop-transcript-seq">' + esc(index + 1) + '</span><b>' + esc(kindLabels[kind] || "Event") + '</b><span class="wf-loop-transcript-event">' + esc(subtype) + '</span><time>' + esc(when) + '</time></summary>' +
            '<div class="wf-loop-transcript-record-body">' +
                (event.summary ? '<p class="wf-loop-transcript-summary">' + esc(event.summary) + '</p>' : '') +
                blocks +
                '<details class="wf-loop-transcript-raw"><summary>Developer data (JSON)</summary><pre>' + esc(JSON.stringify(raw, null, 2)) + '</pre></details>' +
            '</div>' +
        '</details>';
    }

    function renderLoopExecutionTranscript(run) {
        if (!run || !run.id) return "";
        var key = String(run.id);
        var events = loopTranscriptEventsByRun[key];
        var open = !!loopTranscriptOpenByRun[key];
        var loading = !!loopTranscriptLoadingByRun[key];
        var label = events ? (events.length + " events") : (loading ? "Loading…" : "Prompt, tools, commands and output");
        var blueprintStrip = "";
        var blueprint = loopTranscriptBlueprintByRun[key] || run.blueprint || {};
        if (blueprint && (blueprint.orchestration_strategy || blueprint.version_pin || blueprint.power_budget || blueprint.drift)) {
            blueprintStrip = '<div class="wf-loop-transcript-blueprint">' + renderBlueprintAdherencePanel(blueprint) + '</div>';
        }
        var body = events
            ? (events.length ? blueprintStrip + events.map(loopTranscriptRecordHtml).join("") : blueprintStrip + '<p class="wf-loop-transcript-empty">No execution events have been recorded yet.</p>')
            : '<p class="wf-loop-transcript-empty">Open this transcript to load the complete, secret-redacted execution trail.</p>';
        return '<details class="wf-loop-transcript" data-run-id="' + esc(key) + '"' + (open ? " open" : "") + '>' +
            '<summary><span><b>Execution transcript</b><small>' + esc(label) + '</small></span><span class="wf-loop-transcript-cli">CLI detail</span></summary>' +
            '<div class="wf-loop-transcript-body">' + body + '</div>' +
        '</details>';
    }

    function bindLoopExecutionTranscript(run) {
        var root = document.querySelector(".wf-loop-transcript[data-run-id]");
        if (!root || !run || !run.id) return;
        root.addEventListener("toggle", function () {
            var key = String(run.id);
            loopTranscriptOpenByRun[key] = !!root.open;
            if (root.open) loadLoopExecutionTranscript(run.id, { quiet: true });
        });
        root.querySelectorAll(".wf-loop-transcript-record[data-record-key]").forEach(function (record) {
            record.addEventListener("toggle", function () {
                var key = String(run.id);
                loopTranscriptRecordOpenByRun[key] = loopTranscriptRecordOpenByRun[key] || {};
                loopTranscriptRecordOpenByRun[key][record.dataset.recordKey] = !!record.open;
            });
        });
    }

    function loadLoopExecutionTranscript(runId, options) {
        options = options || {};
        if (!__wf.currentWorkflowId || !runId) return Promise.resolve([]);
        var key = String(runId);
        var loadedAt = Number(loopTranscriptLoadedAtByRun[key] || 0);
        if (loopTranscriptLoadingByRun[key]) return loopTranscriptLoadingByRun[key];
        if (!options.force && loopTranscriptEventsByRun[key] && Date.now() - loadedAt < 15000) {
            return Promise.resolve(loopTranscriptEventsByRun[key]);
        }
        loopTranscriptLoadingByRun[key] = api("GET", "/workflows/" + __wf.currentWorkflowId + "/runs/" + runId + "/timeline?limit=500&detail=true")
            .then(function (resp) {
                var events = resp && Array.isArray(resp.events) ? resp.events : [];
                loopTranscriptEventsByRun[key] = events;
                if (resp && resp.blueprint && typeof resp.blueprint === "object") {
                    loopTranscriptBlueprintByRun[key] = resp.blueprint;
                }
                loopTranscriptLoadedAtByRun[key] = Date.now();
                return events;
            })
            .catch(function (e) {
                if (!options.quiet) snack(e.message || "Failed to load execution transcript", "error");
                return loopTranscriptEventsByRun[key] || [];
            })
            .finally(function () {
                delete loopTranscriptLoadingByRun[key];
                if (String(__wf.loopFeedRunId || "") === key) renderLoopActivityFeed(__wf.latestLoopFeedItems || []);
            });
        return loopTranscriptLoadingByRun[key];
    }

    function loopFeedItemIsNoise(item) {
        var type = String((item && item.event_type) || "").toLowerCase();
        var title = String((item && item.title) || "").toLowerCase();
        var body = String((item && item.body) || "").toLowerCase();
        if (type === "workflow_run_started" || type === "user_notified") return true;
        if (title === "workflow run started" || title === "user notified") return true;
        if ([
            "workflow step preflight",
            "skill provisioned",
            "execution session created",
            "execution preflight",
            "backend handoff created",
            "backend handoff updated",
            "project runtime snapshot",
            "execution executor start",
            "execution backend started",
            "execution agent start",
            "execution agent end",
            "execution backend finished",
            "execution session completed",
            "project handoff dispatched",
            "execution dispatched"
        ].indexOf(title) >= 0) return true;
        // Keep the durable event ledger complete, while the primary activity
        // feed shows decisions and outcomes instead of transport plumbing.
        if (title === "execution message start" || title === "execution message end" ||
            title === "execution command start" || title === "execution heartbeat") return true;
        if (title === "execution message update" || title === "execution turn start" ||
            title === "execution turn end" || title === "execution tool execution start" ||
            title === "execution tool execution end") return true;
        return false;
    }

    function loopFeedHumanActivity(run) {
        var lastActivity = run && run.last_activity ? run.last_activity : {};
        var type = String(lastActivity.event_type || lastActivity.type || "").toLowerCase();
        var message = String(lastActivity.message || "").trim();
        if (type.indexOf("tool_execution") >= 0) return "The worker is inspecting project evidence with its tools.";
        if (type.indexOf("turn_") >= 0 || type.indexOf("message_") >= 0) {
            return "The worker is reasoning over the ticket, project files, and prior evidence.";
        }
        if (!message) return "Waiting for the first worker update.";
        var looksStructured = /^\s*[\[{]/.test(message) ||
            /thinkingSignature|reasoning_details|toolCall|['\"]role['\"]\s*:/.test(message);
        if (looksStructured) return "The worker is reasoning over the ticket, project files, and prior evidence.";
        return message;
    }

    function loopFeedActiveStepMeta(run) {
        var workflowSteps = __wf.currentWorkflow && Array.isArray(__wf.currentWorkflow.steps) ? __wf.currentWorkflow.steps : [];
        var idx = -1;
        var step = null;
        if (run && run.current_step_id != null) {
            workflowSteps.some(function (candidate, i) {
                if (String(candidate.id) === String(run.current_step_id)) {
                    idx = i;
                    step = candidate;
                    return true;
                }
                return false;
            });
        }
        return {
            index: idx >= 0 ? idx + 1 : "",
            title: (step && (step.name || step.title)) || (run && run.current_step_name) || "Current step",
            status: (run && run.status) || (step && step.status) || "running"
        };
    }

    function loopFeedHumanState(run, meta) {
        var status = String((run && run.status) || "running").toLowerCase();
        var route = (run && run.execution_route) || {};
        var worker = [route.backend, route.model_provider, route.model].filter(Boolean).join(" / ") || "the selected worker";
        var heartbeatAge = run && run.heartbeat_age_seconds != null ? Math.max(0, parseInt(run.heartbeat_age_seconds, 10) || 0) : null;
        var activity = loopFeedHumanActivity(run);
        var nextStep = "";
        var steps = __wf.currentWorkflow && Array.isArray(__wf.currentWorkflow.steps) ? __wf.currentWorkflow.steps : [];
        if (meta.index && steps[meta.index]) nextStep = steps[meta.index].name || "the next step";
        if (status === "waiting") {
            return {
                headline: "Your decision is needed before the workflow can continue.",
                now: run.waiting_prompt || run.worker_question || "Review the request below and choose how the workflow should proceed.",
                next: "After your response, the same run continues with its existing ticket and memory.",
                action: "Decision required"
            };
        }
        if (status === "failed" || status === "error") {
            return {
                headline: "This run stopped because the current step could not produce a valid result.",
                now: activity,
                next: "Review the failure evidence before retrying or changing the worker.",
                action: "Review required"
            };
        }
        if (status === "cancelled") {
            return {
                headline: "This workflow run was cancelled.",
                now: activity,
                next: "Nothing else will run unless you start this ticket again.",
                action: "No action needed"
            };
        }
        return {
            headline: worker + " is working on “" + meta.title + "”.",
            now: activity + (heartbeatAge == null ? "" : (heartbeatAge < 15 ? " The worker is responding normally." : " The last heartbeat was " + formatElapsed(heartbeatAge) + " ago.")),
            next: nextStep ? ("If this step passes, the workflow continues to “" + nextStep + "”.") : "This is the final step; the workflow will prepare its delivery report next.",
            action: "No action needed"
        };
    }

    function renderLoopActivityFeed(items) {
        var list = document.getElementById("wf-loop-feed-messages");
        if (!list) return;
        items = Array.isArray(items) ? items : [];
        __wf.latestLoopFeedItems = items;
        var run = loopFeedActiveRun() || currentWorkflowActiveRun();
        if (!run) {
            list.innerHTML = '<p class="wf-loop-feed-empty">No active run. Start a queued ticket.</p>';
            return;
        }
        var meta = loopFeedActiveStepMeta(run);
        var humanState = loopFeedHumanState(run, meta);
        var runStatus = String(run.status || "").toLowerCase();
        var state = "running";
        if (runStatus === "waiting") state = "waiting";
        else if (runStatus === "failed" || runStatus === "error") state = "failed";
        else if (runStatus === "completed" || runStatus === "done" || runStatus === "passed") state = "passed";
        else if (runStatus === "cancelled") state = "failed";
        var stepGroups = loopFeedBuildStepGroups(items);
        var currentGroup = stepGroups.filter(function (group) {
            return run.current_step_id != null && String(group.step_id) === String(run.current_step_id);
        })[0] || stepGroups[0];
        var currentPhase = currentGroup
            ? loopFeedStepGroupHtml(currentGroup, run)
            : '<p class="wf-loop-feed-step-empty">The workflow has no configured phases.</p>';
        list.innerHTML =
            '<section class="wf-loop-decision-summary wf-loop-decision-summary--' + esc(state) + '">' +
                '<div class="wf-loop-decision-summary-head"><span>What is happening</span><b>' + esc(humanState.action) + '</b></div>' +
                '<p class="wf-loop-decision-headline">' + esc(humanState.headline) + '</p>' +
                '<dl class="wf-loop-decision-facts">' +
                    '<div><dt>Now</dt><dd>' + esc(humanState.now) + '</dd></div>' +
                    '<div><dt>Next</dt><dd>' + esc(humanState.next) + '</dd></div>' +
                '</dl>' +
            '</section>' +
            '<section class="wf-loop-feed-progress" aria-label="Workflow phase progress">' +
                '<div class="wf-loop-feed-progress-head"><span>Workflow progress</span><b>' + esc(meta.index ? ("Phase " + meta.index + " of " + stepGroups.length) : "Preparing") + '</b></div>' +
                loopFeedProgressRailHtml(stepGroups) +
                currentPhase +
            '</section>' +
            renderLoopExecutionTranscript(run);
        bindLoopExecutionTranscript(run);
        if (loopTranscriptOpenByRun[String(run.id)] && loopTranscriptEventsByRun[String(run.id)]) {
            loadLoopExecutionTranscript(run.id, { quiet: true });
        }
        if (__wf.loopFeedScrollPinned) {
            list.scrollTop = list.scrollHeight;
        }
    }

    function loadLoopActivityFeed(options) {
        options = options || {};
        var contextRun = loopFeedActiveRun() || currentWorkflowActiveRun();
        var contextTicketId = contextRun && contextRun.ticket_id ? String(contextRun.ticket_id) : __wf.selectedWorkflowQueueTicketId;
        if (!__wf.currentWorkflowId || !contextTicketId) {
            renderLoopActivityFeed([]);
            return Promise.resolve([]);
        }
        syncLoopFeedRunSelect();
        var runId = __wf.loopFeedRunId;
        contextRun = loopFeedActiveRun() || currentWorkflowActiveRun() || contextRun;
        var boardId = contextRun && contextRun.board_id ? contextRun.board_id : getSelectedBoardLocalId();
        var rawQuery = "/workflows/" + __wf.currentWorkflowId + "/orchestrator-events?limit=120";
        if (runId) rawQuery += "&run_id=" + encodeURIComponent(runId);
        if (boardId) rawQuery += "&board_id=" + encodeURIComponent(boardId);
        var eventsPromise = runId
            ? api("GET", "/workflows/" + __wf.currentWorkflowId + "/runs/" + runId + "/timeline?limit=500&mission_control=true").then(function (resp) {
                return resp && Array.isArray(resp.events) ? resp.events : [];
            }).catch(function () {
                return api("GET", rawQuery);
            })
            : api("GET", rawQuery);
        var steeringPromise = runId
            ? api("GET", "/workflows/" + __wf.currentWorkflowId + "/runs/" + runId + "/steering-memory")
            : Promise.resolve(null);
        return Promise.all([eventsPromise, steeringPromise]).then(function (results) {
            var events = Array.isArray(results[0]) ? results[0] : [];
            events = events.filter(function (event) {
                return !event.ticket_id || String(event.ticket_id) === String(contextTicketId);
            });
            var snapshot = results[1];
            var steeringLog = snapshot && Array.isArray(snapshot.steering_log) ? snapshot.steering_log.slice().reverse() : [];
            var optimistic = (__wf.latestLoopFeedItems || []).filter(function (item) {
                return item && item.optimistic;
            });
            var merged = mergeLoopFeedItems(events, steeringLog, optimistic);
            renderLoopActivityFeed(merged);
            if (__wf.currentWorkflow) renderSteps(__wf.currentWorkflow.steps || []);
            return merged;
        }).catch(function (e) {
            if (!options.quiet) snack(e.message || "Failed to load activity feed", "error");
            renderLoopActivityFeed([]);
            return [];
        });
    }

    function appendLoopFeedOptimisticSteer(message) {
        var run = loopFeedActiveRun();
        var item = {
            id: "optimistic-" + Date.now(),
            kind: "steer",
            title: "You",
            body: message,
            ts: Date.now(),
            detail: [],
            step_id: run && run.current_step_id || null,
            step_name: run && run.current_step_name || "",
            optimistic: true
        };
        renderLoopActivityFeed((__wf.latestLoopFeedItems || []).concat([item]));
    }

    function submitLoopSteer() {
        var input = document.getElementById("wf-loop-feed-input");
        var btn = document.getElementById("wf-loop-feed-steer-btn");
        var message = input ? String(input.value || "").trim() : "";
        var run = loopFeedActiveRun();
        if (!__wf.currentWorkflowId || !run || !message) return Promise.resolve();
        if (btn) btn.disabled = true;
        appendLoopFeedOptimisticSteer(message);
        if (input) input.value = "";
        var promise;
        if (run.status === "waiting") {
            promise = continueWorkflowRun(__wf.currentWorkflowId, run.id, { input: message });
        } else {
            promise = api("POST", "/workflows/" + __wf.currentWorkflowId + "/runs/" + run.id + "/steer", { message: message });
        }
        return promise.then(function (resp) {
            snack(workflowFeedbackText(resp, run.status === "waiting" ? "Run continued" : "Steering sent"));
            startPolling();
            loadLoopActivityFeed({ quiet: true });
            loadActiveRuns();
            if (__wf.currentWorkflowId) loadDetail(__wf.currentWorkflowId);
        }).catch(function (e) {
            snack(workflowErrorText(e, "Steer failed"), "error");
            loadLoopActivityFeed({ quiet: true });
        }).finally(function () {
            updateLoopFeedComposeState();
        });
    }

    // ── Orchestrator timeline ──
    function orchestratorStatusClass(status) {
        status = String(status || "").toLowerCase();
        if (status === "completed" || status === "passed") return "text-green-300 border-green-500/30 bg-green-500/10";
        if (status === "failed" || status === "error") return "text-red-300 border-red-500/30 bg-red-500/10";
        if (status === "waiting" || status === "queued" || status === "held") return "text-amber-300 border-amber-500/30 bg-amber-500/10";
        if (status === "cancelled") return "text-gray-300 border-white/15 bg-white/5";
        return "text-blue-300 border-blue-500/30 bg-blue-500/10";
    }

    function orchestratorMetaText(event) {
        var parts = [];
        if (event.ticket_id) parts.push("ticket #" + event.ticket_id);
        if (event.run_id) parts.push("run #" + event.run_id);
        if (event.step_id) parts.push("step #" + event.step_id);
        if (event.execution_session_id) parts.push("session #" + event.execution_session_id);
        if (event.project_id) parts.push("project #" + event.project_id);
        return parts.join(" · ");
    }

    function renderOrchestratorTimeline(events) {
        var list = document.getElementById("wf-orchestrator-events-list");
        var empty = document.getElementById("wf-orchestrator-events-empty");
        var clearBtn = document.getElementById("wf-clear-orchestrator-events");
        if (!list || !empty) return;
        events = Array.isArray(events) ? events : [];
        latestOrchestratorEvents = events;
        if (clearBtn) clearBtn.disabled = !events.length;
        if (!events.length) {
            list.innerHTML = "";
            empty.classList.remove("hidden");
            return;
        }
        empty.classList.add("hidden");
        list.innerHTML = events.map(function (event) {
            var when = event.created_at ? new Date(event.created_at).toLocaleString() : "";
            var status = event.status || "event";
            var meta = orchestratorMetaText(event);
            var payload = event.payload && typeof event.payload === "object" ? event.payload : {};
            var evidence = event.evidence && typeof event.evidence === "object" ? event.evidence : {};
            if (event.event_type === "outcome_workflow_queue_held") {
                return '<div class="rounded border border-white/10 bg-[#10183f] px-3 py-2">' +
                    '<div class="wf-queue-hold-heading items-center text-xs text-gray-300">' +
                        '<span class="text-[10px] uppercase tracking-wide px-1.5 py-0.5 rounded border ' + orchestratorStatusClass(status) + '">Held</span>' +
                        '<span>Queue handoff</span>' +
                    '</div>' +
                    '<p class="mt-1 text-sm text-white font-medium break-words">' + esc(payload.reason || event.summary || "The next ticket is on hold.") + '</p>' +
                    '<div class="wf-queue-hold-meta mt-1 text-[11px] text-gray-400">' +
                        (meta ? '<span>' + esc(meta) + '</span>' : '') +
                        (when ? '<time datetime="' + esc(event.created_at) + '">' + esc(when) + '</time>' : '') +
                    '</div>' +
                '</div>';
            }
            var detailLines = [];
            if (payload.decision && typeof payload.decision === "object") {
                if (payload.decision.backend) detailLines.push("Route backend: " + payload.decision.backend);
                if (payload.decision.model) detailLines.push("Route model: " + payload.decision.model);
                if (payload.decision.source) detailLines.push("Route source: " + payload.decision.source);
                if (payload.decision.rationale) detailLines.push("Rationale: " + payload.decision.rationale);
                var decisionSkills = workflowCleanStringList(payload.decision.skills);
                if (decisionSkills.length) detailLines.push("Skills: " + decisionSkills.join(", "));
            }
            if (payload.override && typeof payload.override === "object" && payload.override.backend) {
                detailLines.push("Override: " + payload.override.backend + (payload.override.model ? " / " + payload.override.model : ""));
            }
            var payloadSkills = workflowCleanStringList(payload.skills);
            var payloadTools = workflowCleanStringList(payload.tools);
            var payloadContext = workflowCleanStringList(payload.context);
            var orchestration = payload.orchestration && typeof payload.orchestration === "object" ? payload.orchestration : {};
            if (orchestration.legacy_event_type) detailLines.push("Legacy event: " + orchestration.legacy_event_type);
            if (orchestration.subtype && orchestration.subtype !== orchestration.legacy_event_type) detailLines.push("Subtype: " + orchestration.subtype);
            if (payloadSkills.length) detailLines.push("Skills: " + payloadSkills.join(", "));
            if (payloadTools.length) detailLines.push("Tools: " + payloadTools.join(", "));
            if (payloadContext.length) detailLines.push("Context: " + payloadContext.join(", "));
            if (payload.route_backend) detailLines.push("Backend: " + payload.route_backend);
            if (payload.model) detailLines.push("Model: " + payload.model);
            if (payload.complexity) detailLines.push("Complexity: " + payload.complexity);
            if (payload.step_name) detailLines.push("Step: " + payload.step_name);
            if (payload.validation_type) detailLines.push("Validation: " + payload.validation_type);
            if (payload.validation_record_id) detailLines.push("Validation record: #" + payload.validation_record_id);
            if (payload.correction_attempt_id) detailLines.push("Correction attempt: #" + payload.correction_attempt_id);
            if (payload.attempt_number) detailLines.push("Attempt: " + payload.attempt_number);
            if (payload.correction_hint) detailLines.push("Correction: " + payload.correction_hint);
            if (payload.target_backend) detailLines.push("Target: " + payload.target_backend + (payload.target_model ? " / " + payload.target_model : ""));
            if (payload.expected) detailLines.push("Expected: " + payload.expected);
            if (payload.active_terminal_count != null) detailLines.push("Runtime terminals: " + payload.active_terminal_count);
            if (Array.isArray(payload.urls) && payload.urls.length && payload.urls[0].url) detailLines.push("App URL: " + payload.urls[0].url);
            if (payload.runtime_snapshot && Array.isArray(payload.runtime_snapshot.urls) && payload.runtime_snapshot.urls.length && payload.runtime_snapshot.urls[0].url) detailLines.push("App URL: " + payload.runtime_snapshot.urls[0].url);
            if (evidence.error) detailLines.push("Error: " + evidence.error);
            if (evidence.result_preview) detailLines.push("Evidence: " + evidence.result_preview);
            return '' +
                '<div class="rounded border border-white/10 bg-[#10183f] px-3 py-2">' +
                    '<div class="flex items-start gap-3">' +
                        '<span class="mt-0.5 text-[10px] uppercase tracking-wide px-1.5 py-0.5 rounded border ' + orchestratorStatusClass(status) + '">' + esc(status) + '</span>' +
                        '<div class="min-w-0 flex-1">' +
                            '<div class="flex items-center gap-2 min-w-0">' +
                                '<p class="text-sm text-white font-medium truncate">' + esc(event.summary || event.event_type || "Run event") + '</p>' +
                                '<span class="text-[11px] text-gray-500 flex-shrink-0">' + esc(event.source || "") + '</span>' +
                            '</div>' +
                            '<div class="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-gray-500">' +
                                '<span>' + esc(event.event_type || "event") + '</span>' +
                                (meta ? '<span>' + esc(meta) + '</span>' : '') +
                            '</div>' +
                            (detailLines.length ? '<div class="mt-2 space-y-1 text-xs text-gray-400">' + detailLines.slice(0, 8).map(function (line) { return '<p class="truncate">' + esc(line) + '</p>'; }).join('') + '</div>' : '') +
                        '</div>' +
                        '<span class="text-[11px] text-gray-500 flex-shrink-0">' + esc(when) + '</span>' +
                    '</div>' +
                '</div>';
        }).join('');
    }

    function loadOrchestratorTimeline(options) {
        options = options || {};
        if (!__wf.currentWorkflowId) {
            renderOrchestratorTimeline([]);
            return Promise.resolve([]);
        }
        return api("GET", "/workflows/" + __wf.currentWorkflowId + "/orchestrator-events?limit=120" + (function () {
            var boardId = getSelectedBoardLocalId();
            return boardId ? ("&board_id=" + encodeURIComponent(boardId)) : "";
        })())
            .then(function (events) {
                renderOrchestratorTimeline(events);
                return events;
            })
            .catch(function (e) {
                renderOrchestratorTimeline([]);
                if (!options.quiet) snack(e.message || "Failed to load timeline", "error");
                return [];
            });
    }

    // ── Agent Context tab ──
    function renderContextRules(data) {
        var listEl = document.getElementById("wf-config-context-items-list");
        var statusEl = document.getElementById("wf-config-context-save-status");
        if (!listEl) return;
        var items = Array.isArray(data.context_items) ? data.context_items : [];
        if (!items.length) {
            listEl.innerHTML = '<tr><td colspan="2" class="px-3 py-6 text-center text-sm text-gray-500">No context rules yet.</td></tr>';
            if (statusEl) statusEl.textContent = "";
            return;
        }
        listEl.innerHTML = items.map(function (item) {
            var title = item.title || "Context Rule";
            var tone = title === "Universal Quality Standards" ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-200" :
                (title === "Adaptive Quality Memory" ? "border-sky-500/40 bg-sky-500/10 text-sky-200" : "border-white/15 bg-white/5 text-gray-300");
            return '' +
                '<tr data-context-item-id="' + item.id + '" data-context-title="' + esc(title) + '" class="bg-[#152054]/35 align-top">' +
                    '<td class="px-3 py-2">' +
                        '<div class="flex items-center gap-2 mb-2">' +
                            '<span class="inline-flex items-center rounded border px-2 py-0.5 text-[11px] font-medium ' + tone + '">' + esc(title) + '</span>' +
                        '</div>' +
                        '<input type="text" class="wf-ci-content w-full px-3 py-2 bg-[#0d1333] border border-white/10 rounded text-white text-sm focus:outline-none focus:border-[#f97316]" value="' + esc(item.content || "") + '" placeholder="Rule...">' +
                    '</td>' +
                    '<td class="px-3 py-2 align-middle">' +
                        '<div class="flex items-center justify-end gap-2 h-full">' +
                            '<button type="button" class="wf-ci-delete px-3 py-1.5 rounded border border-red-500/50 text-red-400 text-xs hover:bg-red-500/20">Delete</button>' +
                            '<button type="button" class="wf-ci-save px-3 py-1.5 rounded bg-[#f97316] text-white text-xs hover:bg-[#ea580c]">Save</button>' +
                        '</div>' +
                    '</td>' +
                '</tr>';
        }).join("");
        if (statusEl) statusEl.textContent = "";

        listEl.querySelectorAll("[data-context-item-id]").forEach(function (row) {
            var contextItemId = parseInt(row.dataset.contextItemId, 10);
            var saveBtn = row.querySelector(".wf-ci-save");
            var deleteBtn = row.querySelector(".wf-ci-delete");
            var contentEl = row.querySelector(".wf-ci-content");

            if (saveBtn) {
                saveBtn.addEventListener("click", function () {
                    if (!__wf.currentWorkflowId) return;
                    if (statusEl) statusEl.textContent = "Saving...";
                    api("PATCH", "/workflows/" + __wf.currentWorkflowId + "/context-items/" + contextItemId, {
                        title: row.dataset.contextTitle || "Context Rule",
                        content: contentEl ? contentEl.value : "",
                        notes: ""
                    }).then(function () {
                        if (statusEl) { statusEl.textContent = "Saved"; setTimeout(function () { if (statusEl) statusEl.textContent = ""; }, 1500); }
                        loadDetail(__wf.currentWorkflowId);
                        refreshWorkflowConfigPanel();
                    }).catch(function () {
                        if (statusEl) statusEl.textContent = "Save failed";
                    });
                });
            }

            if (deleteBtn) {
                deleteBtn.addEventListener("click", function () {
                    if (!__wf.currentWorkflowId) return;
                    showConfirmModal({
                        title: "Delete context item",
                        message: "Delete this context item?",
                        confirmLabel: "Delete",
                        onConfirm: function () {
                            api("DELETE", "/workflows/" + __wf.currentWorkflowId + "/context-items/" + contextItemId)
                                .then(function () {
                                    if (statusEl) { statusEl.textContent = "Deleted"; setTimeout(function () { if (statusEl) statusEl.textContent = ""; }, 1500); }
                                    loadDetail(__wf.currentWorkflowId);
                                    refreshWorkflowConfigPanel();
                                })
                                .catch(function () {
                                    if (statusEl) statusEl.textContent = "Delete failed";
                                });
                        },
                    });
                });
            }
        });
    }


    return {
        clearWorkflowEvents: clearWorkflowEvents,
        clearWorkflowExecutionSessions: clearWorkflowExecutionSessions,
        clearWorkflowRunAudit: clearWorkflowRunAudit,
        loadLoopActivityFeed: loadLoopActivityFeed,
        loadOrchestratorTimeline: loadOrchestratorTimeline,
        loadWorkIntakeInbox: loadWorkIntakeInbox,
        loadWorkflowRunHistory: loadWorkflowRunHistory,
        loadWorkflowSteeringMemory: loadWorkflowSteeringMemory,
        loopFeedActiveRun: loopFeedActiveRun,
        loopFeedBuildStepGroups: loopFeedBuildStepGroups,
        loopFeedContextRun: loopFeedContextRun,
        loopFeedItemIsNoise: loopFeedItemIsNoise,
        renderContextRules: renderContextRules,
        renderRuns: renderRuns,
        restoreLoopFeedExpandedState: restoreLoopFeedExpandedState,
        runRecordById: runRecordById,
        submitLoopSteer: submitLoopSteer,
        submitWorkIntakeCompose: submitWorkIntakeCompose,
        switchRunsSubtab: switchRunsSubtab,
        syncLoopFeedPanelHeight: syncLoopFeedPanelHeight,
        syncLoopFeedRunSelect: syncLoopFeedRunSelect,
        syncSteeringRunSelect: syncSteeringRunSelect,
        syncWorkflowRunsTabVisibility: syncWorkflowRunsTabVisibility,
        toggleLoopFeedExpanded: toggleLoopFeedExpanded
    };
    }

    window.DecisionsWorkflowActivityFeed = { create: create };
})();
