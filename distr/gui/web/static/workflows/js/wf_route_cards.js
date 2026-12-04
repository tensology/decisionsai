/**
 * Route Cards, IDE/Harness Handoff Modal & Run Command Center (extracted from workflows.js).
 */
(function () {
    function create(__wf) {
    function api() { return __wf.api.apply(null, arguments); }
    function bindApprovalDecisionButtons() { return __wf.bindApprovalDecisionButtons.apply(null, arguments); }
    function currentWorkflowActiveRun() { return __wf.currentWorkflowActiveRun.apply(null, arguments); }
    function esc() { return __wf.esc.apply(null, arguments); }
    function loadActiveRuns() { return __wf.loadActiveRuns.apply(null, arguments); }
    function loadDetail() { return __wf.loadDetail.apply(null, arguments); }
    function loadOrchestratorTimeline() { return __wf.loadOrchestratorTimeline.apply(null, arguments); }
    function loadWorkflowSteeringMemory() { return __wf.loadWorkflowSteeringMemory.apply(null, arguments); }
    function renderApprovalDecisionCard() { return __wf.renderApprovalDecisionCard.apply(null, arguments); }
    function snack() { return __wf.snack.apply(null, arguments); }
    function switchRunsSubtab() { return __wf.switchRunsSubtab.apply(null, arguments); }
    function switchTab() { return __wf.switchTab.apply(null, arguments); }

    function workflowTicketRouteLabel(ticket) {
        var route = ticket && ticket.cli_route ? ticket.cli_route : {};
        var backend = route.backend || route.backend_id || "";
        var model = route.model || "";
        var source = route.source || route.route_source || "";
        var label = "";
        if (!backend && !model) return "";
        if (!model || String(model).toLowerCase() === "auto") label = backend || "auto";
        else label = backend ? backend + " / " + model : model;
        if (source) label += " · " + source.replace(/_/g, " ");
        return label;
    }

    function formatRouteSource(source) {
        if (!source) return "policy";
        var key = String(source).trim().toLowerCase();
        var labels = {
            auto_role_route: "Auto choice",
            workflow_policy_free_local: "Auto · local/free",
            workflow_policy_free_eligible: "Auto · free eligible",
            runtime_provider_failover: "Automatic failover",
            step_execution_route: "Pinned for this step",
            explicit_request_policy: "Requested in this job",
            orchestrator_override: "Orchestrator choice",
            board_override: "Board policy"
        };
        return labels[key] || String(source).replace(/_/g, " ");
    }

    function workflowCleanStringList(value) {
        if (!value) return [];
        if (typeof value === "string") {
            value = value.split(",");
        }
        if (!Array.isArray(value)) return [];
        var seen = {};
        return value.map(function (item) {
            return String(item || "").trim();
        }).filter(function (item) {
            if (!item || seen[item]) return false;
            seen[item] = true;
            return true;
        });
    }

    function workflowPillListHtml(label, values, colorClass) {
        values = workflowCleanStringList(values);
        if (!values.length) return "";
        colorClass = colorClass || "bg-white/10 text-gray-200";
        return '<div class="mt-2 flex flex-wrap items-center gap-1.5">' +
            '<span class="text-[10px] uppercase tracking-wide text-gray-500">' + esc(label) + '</span>' +
            values.slice(0, 8).map(function (value) {
                return '<span class="rounded px-1.5 py-0.5 text-[11px] ' + colorClass + '">' + esc(value) + '</span>';
            }).join("") +
            (values.length > 8 ? '<span class="text-[11px] text-gray-500">+' + (values.length - 8) + '</span>' : '') +
        '</div>';
    }

    function renderRouteCard(route, options) {
        options = options || {};
        route = route && typeof route === "object" ? route : {};
        var backend = route.backend || route.backend_id || "auto";
        var model = route.model || "auto";
        var source = route.source || route.route_source || "policy";
        var rationale = route.rationale || route.route_rationale || "";
        var pending = options.pendingApproval || route.requires_approval;
        var skills = workflowCleanStringList(options.skills || route.skills);
        var tools = workflowCleanStringList(options.tools || route.tools);
        var context = workflowCleanStringList(options.context || route.context);
        var html = '<div class="rounded border border-blue-500/25 bg-blue-500/5 px-3 py-2 text-xs">' +
            '<div class="flex flex-wrap items-center gap-2">' +
                '<span class="text-[10px] uppercase tracking-wide text-blue-200">Route</span>' +
                '<span class="rounded bg-white/10 px-1.5 py-0.5 text-gray-200">' + esc(backend) + '</span>' +
                '<span class="rounded bg-white/10 px-1.5 py-0.5 text-gray-300">' + esc(model) + '</span>' +
                '<span class="rounded bg-blue-500/15 px-1.5 py-0.5 text-blue-200">' + esc(formatRouteSource(source)) + '</span>' +
                (pending ? '<span class="rounded bg-amber-500/15 px-1.5 py-0.5 text-amber-200">override pending approval</span>' : '') +
            '</div>';
        if (rationale) html += '<p class="mt-1 text-[11px] text-gray-400">' + esc(rationale) + '</p>';
        html += workflowPillListHtml("Skills", skills, "bg-emerald-500/15 text-emerald-200");
        html += workflowPillListHtml("Tools", tools, "bg-purple-500/15 text-purple-200");
        html += workflowPillListHtml("Context", context, "bg-sky-500/15 text-sky-200");
        html += '</div>';
        return html;
    }

    function openIdeHandoffModal(onSubmit) {
        var existing = document.getElementById("wf-ide-handoff-modal");
        if (existing) existing.remove();
        var html = '' +
            '<div id="wf-ide-handoff-modal" style="position:fixed;inset:0;display:flex;align-items:center;justify-content:center;z-index:2147483646;background:rgba(0,0,0,0.6);">' +
                '<div class="w-full max-w-lg mx-4 bg-[#1a1f3a] border border-white/20 rounded-xl shadow-2xl overflow-hidden">' +
                    '<div class="px-5 pt-5 pb-3">' +
                        '<p class="text-[11px] uppercase tracking-wide text-gray-500 mb-1">IDE handoff</p>' +
                        '<h3 class="text-white text-lg font-semibold">Report IDE work complete</h3>' +
                        '<p class="mt-1 text-xs text-gray-400">Summarize files changed, tests run, and current status.</p>' +
                    '</div>' +
                    '<div class="px-5 pb-2">' +
                        '<textarea id="wf-ide-handoff-feedback" rows="5" class="w-full px-3 py-2 bg-[#152054] border border-white/20 rounded text-white text-sm focus:border-[#f97316] focus:outline-none" placeholder="Updated auth middleware, added tests, ready for validation."></textarea>' +
                    '</div>' +
                    '<div class="flex items-center justify-end gap-2 px-5 py-4 border-t border-white/10">' +
                        '<button type="button" class="wf-ide-handoff-cancel px-3 py-1.5 rounded border border-white/20 text-gray-300 text-xs hover:bg-white/10">Cancel</button>' +
                        '<button type="button" id="wf-ide-handoff-submit" class="px-3 py-1.5 rounded bg-[#f97316] text-white text-xs font-medium hover:bg-[#ea580c]">Continue workflow</button>' +
                    '</div>' +
                '</div>' +
            '</div>';
        document.body.insertAdjacentHTML("beforeend", html);
        var modal = document.getElementById("wf-ide-handoff-modal");
        var textarea = document.getElementById("wf-ide-handoff-feedback");
        function closeModal() { if (modal) modal.remove(); }
        modal.addEventListener("click", function (evt) { if (evt.target === modal) closeModal(); });
        modal.querySelectorAll(".wf-ide-handoff-cancel").forEach(function (btn) { btn.addEventListener("click", closeModal); });
        var submitBtn = document.getElementById("wf-ide-handoff-submit");
        if (submitBtn) {
            submitBtn.addEventListener("click", function () {
                var feedback = textarea ? (textarea.value || "").trim() : "";
                if (!feedback) {
                    snack("Add a short IDE completion summary", "error");
                    return;
                }
                closeModal();
                if (typeof onSubmit === "function") onSubmit(feedback);
            });
        }
        if (textarea) textarea.focus();
    }

    function copyWorkflowHarnessText(text, label) {
        if (!navigator.clipboard || typeof navigator.clipboard.writeText !== "function") {
            snack("Clipboard is unavailable in this browser", "error");
            return;
        }
        navigator.clipboard.writeText(text || "")
            .then(function () { snack((label || "Text") + " copied", "success"); })
            .catch(function (e) { snack("Copy failed: " + (e && e.message ? e.message : String(e)), "error"); });
    }

    function _workflowActiveRunIdForHarness() {
        var run = currentWorkflowActiveRun(__wf.latestActiveRuns || []);
        return run && run.id != null ? run.id : null;
    }

    function openWorkflowHarnessModal() {
        if (!__wf.currentWorkflowId) {
            snack("Select a workflow first", "error");
            return;
        }
        var existing = document.getElementById("wf-harness-handoff-modal");
        if (existing) existing.remove();
        var runId = _workflowActiveRunIdForHarness();
        var qs = runId ? ("?run_id=" + encodeURIComponent(String(runId))) : "";
        var html = '' +
            '<div id="wf-harness-handoff-modal" style="position:fixed;inset:0;display:flex;align-items:center;justify-content:center;z-index:2147483646;background:rgba(0,0,0,0.6);padding:1rem;">' +
                '<div class="w-full max-w-2xl h-[38rem] min-h-[38rem] max-h-[90vh] flex flex-col bg-[#1a1f3a] border border-white/20 rounded-xl shadow-2xl overflow-hidden relative">' +
                    '<button type="button" class="wf-harness-handoff-close absolute top-4 right-4 inline-flex h-8 w-8 items-center justify-center rounded-md border border-white/20 text-gray-300 text-sm hover:bg-white/10" aria-label="Close modal">×</button>' +
                    '<div class="px-5 pt-5 pb-4 mb-2 flex-shrink-0">' +
                        '<h3 class="text-white text-lg font-semibold text-center">Handoff</h3>' +
                    '</div>' +
                    '<div id="wf-handoff-body-scroll" class="px-5 pb-3 flex-1 min-h-0 overflow-y-auto">' +
                        '<div class="h-full min-h-[24rem] flex items-center justify-center">' +
                            '<div class="text-center text-sm text-gray-400">' +
                                '<div class="w-8 h-8 rounded-full border-2 border-t-[#f97316] animate-spin mx-auto mb-2" style="border-color: rgba(148, 163, 184, 0.22); border-top-color: #f97316;" role="presentation"></div>' +
                                '<p>Loading workflow memory…</p>' +
                            '</div>' +
                        '</div>' +
                    '</div>' +
                    '<div class="flex flex-wrap items-center justify-center gap-2 px-5 py-4 border-t border-white/10 flex-shrink-0 text-center">' +
                        '<div id="wf-harness-footer-actions" class="flex flex-wrap items-center justify-center gap-2 text-center"></div>' +
                    '</div>' +
                '</div>' +
            '</div>';
        document.body.insertAdjacentHTML("beforeend", html);
        var modal = document.getElementById("wf-harness-handoff-modal");
        function closeModal() {
            if (modal) modal.remove();
            document.removeEventListener("keydown", handleEscapeKey);
        }
        function handleEscapeKey(evt) {
            if (evt && evt.key === "Escape") closeModal();
        }
        modal.addEventListener("click", function (evt) { if (evt.target === modal) closeModal(); });
        modal.querySelectorAll(".wf-harness-handoff-close").forEach(function (btn) {
            btn.addEventListener("click", closeModal);
        });
        document.addEventListener("keydown", handleEscapeKey);
        api("GET", "/workflows/" + __wf.currentWorkflowId + "/harness-handoff" + qs).then(function (data) {
            var body = document.getElementById("wf-handoff-body-scroll");
            if (!body) return;
            var entry = (data && data.entry_file) || "";
            var paste = (data && data.paste_block) || "";
            var contract = (data && data.return_contract) || "";
            var pickup = (data && data.pickup_prompt) || "";
            var learningGuide = (data && data.learning_guide_excerpt) || "";
            var handoffPreview = (data && data.handoff_preview) || "";
            var stepRoutingTable = (data && data.step_routing_table) || "";
            var repoProjection = (data && data.repo_projection) || "";
            var boardId = data && data.linked_board_id != null ? String(data.linked_board_id) : "";
            var projectId = data && data.linked_project_id != null ? String(data.linked_project_id) : "";
            var wfName = esc((data && data.workflow_name) || "Workflow");
            body = document.getElementById("wf-handoff-body-scroll");
            if (!body) return;
            body.innerHTML =
                '<div class="space-y-4 text-sm min-h-[24rem] flex flex-col justify-start">' +
                    '<div class="rounded-lg border bg-[#f97316]/10 px-3 py-3 text-center min-h-[4rem] flex items-center justify-center" style="border-color:#6b7280;">' +
                        '<p class="text-sm text-white leading-relaxed text-center">Copy this into your CLI or IDE. It tells the agent what to open and what to do.</p>' +
                    '</div>' +
                    '<textarea id="wf-harness-paste-block" readonly rows="9" class="w-full flex-1 min-h-[16rem] px-3 py-2 bg-[#152054] border border-white/20 rounded text-gray-200 text-xs font-mono">' + esc(paste) + '</textarea>' +
                '</div>';
            var footerActions = document.getElementById("wf-harness-footer-actions");
            if (footerActions) {
                footerActions.innerHTML =
                    '<button type="button" id="wf-harness-copy-full" class="px-2.5 py-1 rounded bg-[#f97316] text-white text-xs hover:bg-[#ea580c]">Copy text</button>' +
                    (entry ? '<button type="button" id="wf-harness-copy-entry" class="px-2.5 py-1 rounded border border-white/20 text-gray-200 text-xs hover:bg-white/10">Copy agent file path</button>' : '');
            }
            var tabs = body.querySelectorAll(".wf-harness-tab");
            var panels = body.querySelectorAll("[data-harness-panel]");
            function setHarnessTab(tabId) {
                tabs.forEach(function (btn) {
                    var isActive = btn.getAttribute("data-harness-tab") === tabId;
                    btn.setAttribute("aria-selected", isActive ? "true" : "false");
                    btn.classList.toggle("text-white", isActive);
                    btn.classList.toggle("bg-white/5", isActive);
                    btn.classList.toggle("border-[#f97316]", isActive);
                    btn.classList.toggle("text-gray-300", !isActive);
                });
                panels.forEach(function (panel) {
                    panel.classList.toggle("hidden", panel.getAttribute("data-harness-panel") !== tabId);
                });
            }
            setHarnessTab("instructions");
            tabs.forEach(function (btn) {
                btn.addEventListener("click", function () {
                    var next = btn.getAttribute("data-harness-tab");
                    if (next) setHarnessTab(next);
                });
            });
            var copyFull = document.getElementById("wf-harness-copy-full");
            if (copyFull) copyFull.addEventListener("click", function () { copyWorkflowHarnessText(paste, "Handle"); });
            var copyPickup = document.getElementById("wf-harness-copy-pickup");
            if (copyPickup) copyPickup.addEventListener("click", function () { copyWorkflowHarnessText(pickup, "Pickup prompt"); });
            var copyEntry = document.getElementById("wf-harness-copy-entry");
            if (copyEntry) copyEntry.addEventListener("click", function () { copyWorkflowHarnessText(entry, "Entry path"); });
            var copyContract = document.getElementById("wf-harness-copy-contract");
            if (copyContract) copyContract.addEventListener("click", function () { copyWorkflowHarnessText(contract, "Return contract"); });
        }).catch(function (e) {
            var body = document.getElementById("wf-handoff-body-scroll");
            if (body) body.innerHTML = '<p class="text-sm text-red-400">' + esc(e.message || "Failed to load harness handoff") + '</p>';
        });
    }

    function syncWorkflowHarnessHandoffButton() {
        var btn = document.getElementById("wf-harness-handoff-btn");
        if (!btn) return;
        if (__wf.currentWorkflowId) {
            btn.classList.remove("hidden");
        } else {
            btn.classList.add("hidden");
        }
    }

    function renderBlueprintAdherencePanel(blueprint) {
        blueprint = blueprint && typeof blueprint === "object" ? blueprint : {};
        var power = blueprint.power_budget || {};
        var interrupt = blueprint.interrupt_line || {};
        var drift = blueprint.drift || {};
        var versionPin = blueprint.version_pin || {};
        var reviewModes = Array.isArray(blueprint.review_modes) ? blueprint.review_modes.filter(Boolean) : [];
        var turns = (power.turns_used || 0) + "/" + (power.max_turns || 0);
        var tokens = (power.tokens_used || 0) + "/" + (power.max_tokens || 0);
        var cost = typeof power.estimated_cost_usd === "number" ? power.estimated_cost_usd.toFixed(4) : "0.0000";
        var interruptText = interrupt.question || interrupt.reason || "";
        return '<div class="mt-3 rounded border border-sky-500/25 bg-sky-500/5 p-3">' +
            '<p class="text-xs text-sky-100 font-medium">Blueprint adherence</p>' +
            '<p class="mt-1 text-[11px] text-gray-300">Pattern: <span class="font-mono">' + esc(blueprint.orchestration_strategy || "single") + '</span>' +
                (reviewModes.length ? ' · review: <span class="font-mono">' + esc(reviewModes.join(", ")) + '</span>' : '') +
                '</p>' +
            '<p class="mt-1 text-[11px] text-gray-400">Budget: ' + esc(turns) + ' turns · ' + esc(tokens) + ' tokens · ~$' + esc(cost) +
                (power.exhausted ? ' · <span class="text-amber-300">exhausted</span>' : '') + '</p>' +
            '<p class="mt-1 text-[11px] text-gray-400">Drift: takeovers ' + esc(drift.human_takeovers || 0) +
                (drift.task_success === true ? ' · success' : (drift.task_success === false ? ' · failed' : '')) +
                ' · cost/task ~$' + esc(typeof drift.cost_per_task_usd === "number" ? drift.cost_per_task_usd.toFixed(4) : cost) + '</p>' +
            (interruptText ? '<p class="mt-1 text-[11px] text-amber-200">Interrupt: ' + esc(String(interruptText).slice(0, 220)) +
                (interrupt.recommendation ? ' · Recommend: ' + esc(String(interrupt.recommendation).slice(0, 120)) : '') + '</p>' : '') +
            '<p class="mt-1 text-[11px] text-gray-500">Memory notes: ' + esc(blueprint.memory_notes_written || 0) +
                (versionPin.manifest_hash ? ' · pin ' + esc(versionPin.manifest_hash) : '') +
                (versionPin.tool_bay_version ? ' · tools v' + esc(versionPin.tool_bay_version) : '') + '</p>' +
        '</div>';
    }

    function renderRunCommandCenter(runs) {
        var el = document.getElementById("wf-run-command-center");
        if (!el) return;
        runs = Array.isArray(runs) ? runs : [];
        var currentRuns = runs.filter(function (r) {
            return __wf.currentWorkflowId && String(r.workflow_id) === String(__wf.currentWorkflowId);
        });
        if (!currentRuns.length) {
            el.classList.add("hidden");
            el.innerHTML = "";
            return;
        }
        var run = currentRuns[0];
        var route = run.execution_route || {};
        var pending = run.pending_route_approval || {};
        var hasPendingRoute = pending && typeof pending === "object" && Object.keys(pending).length > 0;
        var pendingBackend = hasPendingRoute ? (pending.backend || "auto") : "";
        var pendingModel = hasPendingRoute ? (pending.model || "auto") : "";
        var pendingRationale = hasPendingRoute ? (pending.rationale || "") : "";
        var providerCandidates = Array.isArray(run.provider_free_candidates) ? run.provider_free_candidates : [];
        var runtimeHtml = "";
        if (run.project_id) {
            runtimeHtml = '<p class="text-[11px] text-gray-500 mt-2">Project #' + esc(run.project_id) + (run.project_name ? " · " + esc(run.project_name) : "") + '</p>';
        }
        var approvalHtml = "";
        var humanDecision = run.approval_decision && run.approval_decision.title ? run.approval_decision : null;
        if (run.status === "waiting" && humanDecision) {
            approvalHtml = '<div class="mt-3">' + renderApprovalDecisionCard(humanDecision, {
                showActions: true,
                workflowId: run.workflow_id,
                runId: run.id
            }) + '</div>';
        }
        var permKind = (run.waiting_kind || "").toLowerCase();
        var needsPermission = !humanDecision && run.status === "waiting" && (
            permKind.indexOf("approval") >= 0 ||
            permKind === "ide_handoff" ||
            (run.current_step_tools || []).some(function (t) {
                return t === "playwright" || t === "browser_use" || t === "computer_use" || t === "cli";
            })
        );
        if (needsPermission) {
            approvalHtml = '<div class="mt-3 rounded border border-purple-500/30 bg-purple-500/10 p-3">' +
                '<p class="text-xs text-purple-200 font-medium">Harness permission</p>' +
                '<p class="mt-1 text-[11px] text-gray-300">This step is waiting on your harness or tool approval. Open the <strong class="text-gray-200">agent handoff</strong> or steer below.</p>' +
                '<div class="mt-2 flex flex-wrap gap-2">' +
                    '<button type="button" class="wf-run-open-harness px-2 py-1 rounded border border-white/20 text-gray-200 text-xs hover:bg-white/10">Open harness handoff</button>' +
                '</div>' +
            '</div>';
        }
        if (hasPendingRoute && run.waiting_kind === "provider_preflight") {
            var candidateButtons = providerCandidates.map(function (candidate, index) {
                if (candidate && candidate.readiness_failed) return "";
                var name = (candidate && (candidate.name || candidate.model)) || ("Option " + (index + 1));
                return '<button type="button" class="wf-provider-model-select px-2 py-1 rounded border border-amber-400/40 bg-amber-500/10 text-amber-100 text-xs hover:bg-amber-500/20" data-candidate-index="' + index + '" data-run-id="' + esc(run.id) + '" data-workflow-id="' + esc(run.workflow_id) + '">' + esc(name) + '</button>';
            }).join("");
            approvalHtml = '<div class="mt-3 rounded border border-amber-500/30 bg-amber-500/10 p-3">' +
                '<p class="text-xs text-amber-200 font-medium">Choose the retry model</p>' +
                '<p class="mt-1 text-[11px] text-gray-300">Route info only — the configured harness always runs; readiness no longer blocks or switches workers.</p>' +
                (run.waiting_prompt ? '<p class="mt-2 text-[11px] text-gray-400">' + esc(run.waiting_prompt) + '</p>' : '') +
                '<div class="mt-2 flex flex-wrap gap-2">' + candidateButtons + '</div>' +
            '</div>';
        } else if (hasPendingRoute && run.waiting_kind === "route_approval") {
            approvalHtml = '<div class="mt-3 rounded border border-amber-500/30 bg-amber-500/10 p-3">' +
                '<p class="text-xs text-amber-200 font-medium">Route override pending approval</p>' +
                '<p class="mt-1 text-[11px] text-gray-300">Suggested: <span class="font-mono">' + esc(pendingBackend) + '</span>' +
                (pendingModel ? ' / <span class="font-mono">' + esc(pendingModel) + '</span>' : '') + '</p>' +
                (pendingRationale ? '<p class="mt-1 text-[11px] text-gray-400">' + esc(pendingRationale) + '</p>' : '') +
                '<div class="mt-2 flex items-center gap-2">' +
                    '<button type="button" class="wf-route-approve px-2 py-1 rounded bg-green-600/80 text-white text-xs hover:bg-green-600" data-run-id="' + esc(run.id) + '" data-workflow-id="' + esc(run.workflow_id) + '">Approve override</button>' +
                    '<button type="button" class="wf-route-reject px-2 py-1 rounded border border-white/20 text-gray-300 text-xs hover:bg-white/10" data-run-id="' + esc(run.id) + '" data-workflow-id="' + esc(run.workflow_id) + '">Use policy route</button>' +
                '</div>' +
            '</div>';
        }
        el.classList.remove("hidden");
        var steerHtml = "";
        if (run.steerable) {
            steerHtml = '<div class="mt-3 rounded border border-white/10 bg-[#0d1333]/60 p-3">' +
                '<p class="text-xs text-gray-300 font-medium">Steer harness</p>' +
                '<p class="text-[11px] text-gray-500 mt-1">Redirect Pi/Codex mid-step without restarting the run.</p>' +
                '<textarea id="wf-run-steer-input" rows="2" class="mt-2 w-full px-2 py-1.5 bg-[#152054] border border-white/20 rounded text-white text-xs" placeholder="Focus on the login form only — skip the dashboard refactor"></textarea>' +
                '<div class="mt-2 flex items-center gap-2">' +
                    '<button type="button" class="wf-run-steer-send px-2 py-1 rounded bg-[#f97316] text-white text-xs hover:bg-[#ea580c]" data-run-id="' + esc(run.id) + '" data-workflow-id="' + esc(run.workflow_id) + '">Send steer</button>' +
                '</div>' +
                (run.last_harness_steer && run.last_harness_steer.message ?
                    '<p class="mt-2 text-[11px] text-gray-500">Last steer (' + esc(run.last_harness_steer.method || "queued") + '): ' + esc(String(run.last_harness_steer.message).slice(0, 120)) + '</p>' : '') +
            '</div>';
        }
        var handoff = run.latest_backend_handoff && typeof run.latest_backend_handoff === "object" ? run.latest_backend_handoff : {};
        var humanHtml = "";
        if ((run.human_intervention_state && run.human_intervention_state !== "none") || run.worker_question || handoff.backend_id) {
            humanHtml = '<div class="mt-3 rounded border border-amber-500/25 bg-amber-500/10 p-3">' +
                '<p class="text-xs text-amber-100 font-medium">Human intervention</p>' +
                '<p class="mt-1 text-[11px] text-gray-300">State: <span class="font-mono">' + esc(run.human_intervention_state || "none") + '</span>' +
                    (run.next_action ? ' · next: <span class="font-mono">' + esc(run.next_action) + '</span>' : '') + '</p>' +
                (run.worker_question ? '<p class="mt-1 text-[11px] text-gray-300">Worker asks: ' + esc(String(run.worker_question).slice(0, 240)) + '</p>' : '') +
                (handoff.backend_id ? '<p class="mt-1 text-[11px] text-gray-500">Handoff: ' + esc(handoff.backend_id || "") + (handoff.model ? " / " + esc(handoff.model) : "") + (handoff.handoff_event_id ? " · event #" + esc(handoff.handoff_event_id) : "") + '</p>' : '') +
            '</div>';
        }
        var blueprintHtml = renderBlueprintAdherencePanel(run.blueprint || {});
        el.innerHTML = '<div class="flex items-start justify-between gap-3 mb-2">' +
                '<div><p class="text-sm font-semibold text-white">Run command center</p>' +
                '<p class="text-xs text-gray-400">Run #' + esc(run.id) + ' · ' + esc(run.status || "running") +
                (run.waiting_kind ? ' · <span class="text-amber-300">blocked: ' + esc(run.waiting_kind) + '</span>' : '') +
                '</p></div>' +
                '<div class="flex items-center gap-2 flex-shrink-0">' +
                    '<button type="button" class="wf-open-steering-memory px-2 py-1 rounded border border-white/20 text-gray-300 text-xs hover:bg-white/10" data-run-id="' + esc(run.id) + '">View memory</button>' +
                    (run.ide_handoff_pending ? '<span class="rounded bg-amber-500/15 px-2 py-1 text-[11px] text-amber-200">IDE handoff pending</span>' : '') +
                '</div>' +
            '</div>' +
            renderRouteCard(route, {
                pendingApproval: hasPendingRoute,
                skills: workflowCleanStringList(run.current_step_skills).concat(workflowCleanStringList(route.skills)),
                tools: workflowCleanStringList(run.current_step_tools)
                    .concat(workflowCleanStringList(route.tools))
                    .concat(workflowCleanStringList(run.recent_step_tools)),
                context: workflowCleanStringList(run.current_step_context)
                    .concat(workflowCleanStringList(route.context))
                    .concat(workflowCleanStringList(run.recent_step_context))
            }) +
            blueprintHtml +
            approvalHtml +
            humanHtml +
            steerHtml +
            runtimeHtml;
        el.querySelectorAll(".wf-route-approve").forEach(function (btn) {
            btn.addEventListener("click", function () {
                submitRouteApproval(btn.dataset.workflowId, btn.dataset.runId, true);
            });
        });
        el.querySelectorAll(".wf-route-reject").forEach(function (btn) {
            btn.addEventListener("click", function () {
                submitRouteApproval(btn.dataset.workflowId, btn.dataset.runId, false);
            });
        });
        el.querySelectorAll(".wf-provider-model-select").forEach(function (btn) {
            btn.addEventListener("click", function () {
                submitProviderModelSelection(
                    btn.dataset.workflowId,
                    btn.dataset.runId,
                    Number(btn.dataset.candidateIndex || 0)
                );
            });
        });
        el.querySelectorAll(".wf-run-steer-send").forEach(function (btn) {
            btn.addEventListener("click", function () {
                submitHarnessSteer(btn.dataset.workflowId, btn.dataset.runId);
            });
        });
        el.querySelectorAll(".wf-open-steering-memory").forEach(function (btn) {
            btn.addEventListener("click", function () {
                __wf.workflowMemoryRunId = btn.dataset.runId || null;
                switchTab("runs");
                switchRunsSubtab("memory");
            });
        });
        el.querySelectorAll(".wf-run-open-harness").forEach(function (btn) {
            btn.addEventListener("click", function () {
                if (typeof openWorkflowHarnessModal === "function") openWorkflowHarnessModal();
            });
        });
        bindApprovalDecisionButtons(el);
    }

    function submitHarnessSteer(workflowId, runId) {
        var input = document.getElementById("wf-run-steer-input");
        var message = input ? (input.value || "").trim() : "";
        if (!message) {
            snack("Enter a steer message", "error");
            return;
        }
        api("POST", "/workflows/" + encodeURIComponent(workflowId) + "/runs/" + encodeURIComponent(runId) + "/steer", {
            message: message
        }).then(function (resp) {
            snack(resp.delivered ? "Steer delivered to harness" : "Steer queued for harness", "success");
            if (input) input.value = "";
            loadActiveRuns();
            loadOrchestratorTimeline({ quiet: true });
            if (__wf.workflowRunsSubtab === "memory") loadWorkflowSteeringMemory({ quiet: true });
        }).catch(function (e) {
            snack(e.message || "Failed to steer harness", "error");
        });
    }

    function submitRouteApproval(workflowId, runId, approved) {
        if (!workflowId || !runId) return;
        api("POST", "/workflows/" + encodeURIComponent(workflowId) + "/runs/" + encodeURIComponent(runId) + "/route-approval", {
            approved: !!approved
        }).then(function (resp) {
            snack(approved ? "Route override approved" : "Using policy route", "success");
            loadActiveRuns();
            if (__wf.currentWorkflowId) loadDetail(__wf.currentWorkflowId);
            loadOrchestratorTimeline({ quiet: true });
        }).catch(function (e) {
            snack(e.message || "Failed to update route approval", "error");
        });
    }

    function submitProviderModelSelection(workflowId, runId, candidateIndex) {
        if (!workflowId || !runId) return;
        api("POST", "/workflows/" + encodeURIComponent(workflowId) + "/runs/" + encodeURIComponent(runId) + "/provider-model-selection", {
            candidate_index: Number(candidateIndex || 0)
        }).then(function (resp) {
            snack(resp.status === "waiting" ? "That model was unavailable; choose the next recommendation" : "Model ready; retrying this step", resp.status === "waiting" ? "error" : "success");
            loadActiveRuns();
            if (__wf.currentWorkflowId) loadDetail(__wf.currentWorkflowId);
            loadOrchestratorTimeline({ quiet: true });
        }).catch(function (e) {
            snack(e.message || "Failed to readiness-check that model", "error");
        });
    }

    return {
        openIdeHandoffModal: openIdeHandoffModal,
        openWorkflowHarnessModal: openWorkflowHarnessModal,
        renderBlueprintAdherencePanel: renderBlueprintAdherencePanel,
        renderRouteCard: renderRouteCard,
        renderRunCommandCenter: renderRunCommandCenter,
        syncWorkflowHarnessHandoffButton: syncWorkflowHarnessHandoffButton,
        workflowCleanStringList: workflowCleanStringList
    };
    }

    window.DecisionsWorkflowRouteCards = { create: create };
})();
