/**
 * Ticket workflow dispatch modal, active run popover, and live card status badges.
 */
(function () {
    "use strict";

    window.KanbanRunPopover = {
        create: function (deps) {
            var apiFetch = deps.apiFetch;
            var esc = deps.esc;
            var showSnackbar = deps.showSnackbar;
            var showKanbanConfirm = deps.showKanbanConfirm;
            var hideKanbanConfirm = deps.hideKanbanConfirm;
            var getCurrentBoard = deps.getCurrentBoard;
            var getCurrentBoardData = deps.getCurrentBoardData;
            var copyAndPushExternalTicket = deps.copyAndPushExternalTicket;

            var sendWorkflowContext = null;
            var _runPopover = null;
            var _runPopoverRequestGeneration = 0;

            function resolveWorkflowModalDefault(ticket) {
                var currentBoardData = getCurrentBoardData();
                var boardWorkflowId = currentBoardData && currentBoardData.default_workflow_id ? currentBoardData.default_workflow_id : null;
                var ticketWorkflowId = ticket && ticket.linked_workflow_id ? ticket.linked_workflow_id : null;
                if (boardWorkflowId) return { selectedWorkflowId: boardWorkflowId, hint: "Board default workflow is preselected." };
                if (ticketWorkflowId) return { selectedWorkflowId: ticketWorkflowId, hint: "Ticket-linked workflow is preselected." };
                return { selectedWorkflowId: null, hint: "No workflow linked yet. Pick one below." };
            }

            function closeSendWorkflowModal() {
                var modal = document.getElementById("kb-send-workflow-modal");
                var confirmBtn = document.getElementById("kb-send-workflow-confirm");
                var hintEl = document.getElementById("kb-send-workflow-hint");
                if (modal) modal.classList.add("hidden");
                if (confirmBtn) {
                    confirmBtn.disabled = false;
                    confirmBtn.classList.remove("opacity-50", "cursor-not-allowed");
                    confirmBtn.textContent = "Send";
                }
                if (hintEl && sendWorkflowContext && sendWorkflowContext.defaultHint) {
                    hintEl.textContent = sendWorkflowContext.defaultHint;
                }
                sendWorkflowContext = null;
            }

            function confirmSendWorkflowModal() {
                var sel = document.getElementById("kb-send-workflow-select");
                var confirmBtn = document.getElementById("kb-send-workflow-confirm");
                var hintEl = document.getElementById("kb-send-workflow-hint");
                var workflowId = parseInt(sel.value, 10) || null;
                if (!workflowId) {
                    showSnackbar("Please select a workflow first", "error");
                    return;
                }
                if (!sendWorkflowContext) return;
                if (confirmBtn) {
                    confirmBtn.disabled = true;
                    confirmBtn.classList.add("opacity-50", "cursor-not-allowed");
                    confirmBtn.textContent = "Sending...";
                }
                if (hintEl) {
                    hintEl.textContent = "Dispatching ticket to workflow...";
                }
                var targetTicketId = sendWorkflowContext.ticket && sendWorkflowContext.ticket.id ? sendWorkflowContext.ticket.id : null;
                if (sendWorkflowContext.isLocal) {
                    showSnackbar("Sending ticket to workflow...");
                    apiFetch("/api/tickets/tickets/" + sendWorkflowContext.ticket.id + "/send-to-workflow", {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ workflow_id: workflowId }),
                    }).then(function (resp) {
                        if (hintEl) hintEl.textContent = "Ticket sent. Workflow is now running.";
                        showSnackbar(resp.message || "Ticket sent to workflow");
                        if (targetTicketId) {
                            setTicketWorkflowStatusOnCard(targetTicketId, "running");
                        }
                        closeSendWorkflowModal();
                    }).catch(function (e) {
                        if (confirmBtn) {
                            confirmBtn.disabled = false;
                            confirmBtn.classList.remove("opacity-50", "cursor-not-allowed");
                            confirmBtn.textContent = "Send";
                        }
                        if (hintEl && sendWorkflowContext && sendWorkflowContext.defaultHint) {
                            hintEl.textContent = sendWorkflowContext.defaultHint;
                        }
                        showSnackbar("Workflow dispatch failed: " + e.message, "error");
                    });
                    return;
                }
                copyAndPushExternalTicket(sendWorkflowContext.ticket, sendWorkflowContext.source, "workflow", workflowId);
                closeSendWorkflowModal();
            }

            function _closeRunPopover() {
                _runPopoverRequestGeneration += 1;
                if (_runPopover) {
                    _runPopover.remove();
                    _runPopover = null;
                }
            }

            // Global click-outside to close popover.
            document.addEventListener("click", function (e) {
                if ((!_runPopover || !_runPopover.contains(e.target)) && !e.target.closest(".kb-wf-status-badge")) {
                    _closeRunPopover();
                }
            }, true);

            function showRunPopover(badgeEl, ticketId) {
                _closeRunPopover();
                var requestGeneration = _runPopoverRequestGeneration;
                var currentBoard = getCurrentBoard();
                var boardId = currentBoard && currentBoard.source === "database" ? Number(currentBoard.id) : null;
                apiFetch("/api/tickets/tickets/" + ticketId + "/active-run").then(function (data) {
                    var latestBoard = getCurrentBoard();
                    if (requestGeneration !== _runPopoverRequestGeneration) return;
                    if (!badgeEl.isConnected) return;
                    if (!latestBoard || latestBoard.source !== "database" || Number(latestBoard.id) !== boardId) return;
                    if (!data || !data.active) {
                        showSnackbar("No active run found for this ticket");
                        return;
                    }
                    var pop = document.createElement("div");
                    pop.className = "kb-run-popover fixed z-50 bg-[#1a2550] border border-white/20 rounded-lg shadow-xl p-3 text-xs";
                    pop.style.minWidth = "220px";
                    pop.style.maxWidth = "300px";

                    var statusCls = data.status === "waiting" ? "text-amber-300" : "text-sky-300";
                    var stepLine = data.status_summary || data.current_step_name
                        ? '<div class="text-gray-400 mt-1"><span class="text-gray-200">' + esc(data.status_summary || data.current_step_name) + "</span></div>"
                        : "";
                    var phaseLine = data.phase
                        ? '<div class="text-gray-400">Phase: <span class="text-gray-200">' + esc(data.phase) + "</span></div>"
                        : "";
                    var wfName = data.execution_kind === "development"
                        ? (data.ticket_title || "Development task")
                        : (data.workflow_name || ("Workflow #" + data.workflow_id));
                    var cancelUrl = (data.cancellation_target || {}).url || "";
                    var openUrl = data.open_url || "/development/";

                    pop.innerHTML =
                        '<div class="flex items-center justify-between gap-2 mb-2">' +
                            '<span class="font-medium text-white truncate">' + esc(wfName) + "</span>" +
                            '<span class="' + statusCls + ' font-medium shrink-0">' + esc(data.status) + "</span>" +
                            '<details class="relative kb-run-actions"><summary class="list-none cursor-pointer rounded px-2 py-1 hover:bg-white/10" aria-label="Execution actions">•••</summary>' +
                                '<div class="absolute right-0 z-10 mt-1 min-w-40 rounded border border-white/15 bg-[#111936] p-1 shadow-xl">' +
                                    '<a class="block rounded px-3 py-2 text-gray-200 hover:bg-white/10" href="' + esc(openUrl) + '">Open</a>' +
                                    (data.related_ticket_url ? '<a class="block rounded px-3 py-2 text-gray-200 hover:bg-white/10" href="' + esc(data.related_ticket_url) + '">Related ticket</a>' : '') +
                                    (data.status === "waiting" ? '<a class="block rounded px-3 py-2 text-amber-300 hover:bg-white/10" href="' + esc(openUrl) + '">Continue / Respond</a>' : '') +
                                    '<button class="kb-run-pop-cancel block w-full rounded px-3 py-2 text-left text-red-400 hover:bg-red-500/20" data-cancel-url="' + esc(cancelUrl) + '">Cancel</button>' +
                                '</div></details>' +
                        "</div>" +
                        stepLine + phaseLine +
                        '<div class="text-gray-500 mt-2">Use the three-dot menu to open, respond, or cancel this execution.</div>';

                    pop.querySelector(".kb-run-pop-cancel").addEventListener("click", function () {
                        _closeRunPopover();
                        cancelTicketRun(cancelUrl, ticketId);
                    });

                    document.body.appendChild(pop);
                    _runPopover = pop;

                    // Position below the badge, clamp to viewport.
                    var rect = badgeEl.getBoundingClientRect();
                    var top = rect.bottom + 6;
                    var left = rect.left;
                    var popW = 240;
                    if (left + popW > window.innerWidth - 8) left = window.innerWidth - popW - 8;
                    if (top + 140 > window.innerHeight - 8) top = rect.top - 140 - 6;
                    pop.style.top = top + "px";
                    pop.style.left = left + "px";
                }).catch(function (e) {
                    if (requestGeneration !== _runPopoverRequestGeneration) return;
                    showSnackbar("Could not load run info: " + e.message, "error");
                });
            }

            function cancelTicketRun(cancelUrl, ticketId) {
                showKanbanConfirm({
                    title: "Stop workflow run?",
                    message: "The workflow will be cancelled and can be restarted from the ticket.",
                    confirmLabel: "Stop Run",
                    danger: true,
                    onConfirm: function () {
                        hideKanbanConfirm();
                        apiFetch(cancelUrl, { method: "POST" })
                            .then(function () {
                                showSnackbar("Workflow run stopped");
                                setTicketWorkflowStatusOnCard(ticketId, "cancelled");
                            })
                            .catch(function (e) {
                                showSnackbar("Could not stop run: " + e.message, "error");
                            });
                    },
                });
            }

            function setTicketWorkflowStatusOnCard(ticketId, workflowStatus) {
                if (!ticketId) return;
                var cards = document.querySelectorAll(
                    '.kb-card[data-ticket-id="' + String(ticketId) + '"], ' +
                    '.kb-ticket-list-row[data-ticket-id="' + String(ticketId) + '"]'
                );
                if (!cards.length) return;
                var status = String(workflowStatus || "").toLowerCase();
                var isActive = status === "running" || status === "waiting";
                var cls = "bg-gray-500/25 text-gray-200";
                if (isActive) cls = "bg-sky-500/25 text-sky-200 cursor-pointer hover:bg-sky-500/40";
                else if (status === "completed") cls = "bg-green-500/25 text-green-200";
                else if (status === "failed" || status === "cancelled") cls = "bg-red-500/25 text-red-200";
                cards.forEach(function(card) {
                    var badge = card.querySelector(".kb-wf-status-badge");
                    if (!status) {
                        if (badge) badge.remove();
                        return;
                    }
                    if (!badge) {
                        var listBadges = card.querySelector(".kb-ticket-list-badges");
                        if (listBadges) {
                            var listTag = isActive ? "button" : "span";
                            var listWrap = document.createElement("span");
                            listWrap.innerHTML = '<' + listTag + ' class="kb-wf-status-badge text-[10px] px-1.5 py-0.5 rounded font-medium"></' + listTag + '>';
                            badge = listWrap.firstElementChild;
                            listBadges.appendChild(badge);
                        }
                    }
                    if (!badge) {
                        var actionsRow = card.querySelector(".kb-card-actions");
                        if (!actionsRow) return;
                        var wrap = document.createElement("div");
                        wrap.className = "mt-1";
                        var tag = isActive ? "button" : "span";
                        wrap.innerHTML = '<' + tag + ' class="kb-wf-status-badge text-[10px] px-1.5 py-0.5 rounded font-medium"></' + tag + '>';
                        card.insertBefore(wrap, actionsRow);
                        badge = wrap.querySelector(".kb-wf-status-badge");
                    }
                    if (badge && isActive && badge.tagName !== "BUTTON") {
                        var activeButton = document.createElement("button");
                        badge.replaceWith(activeButton);
                        badge = activeButton;
                    } else if (badge && !isActive && badge.tagName === "BUTTON") {
                        var inactiveBadge = document.createElement("span");
                        badge.replaceWith(inactiveBadge);
                        badge = inactiveBadge;
                    }
                    if (badge && isActive && badge.tagName === "BUTTON" && badge.dataset.runPopoverBound !== "1") {
                        badge.dataset.runPopoverBound = "1";
                        badge.addEventListener("click", function (e) {
                            e.stopPropagation();
                            showRunPopover(badge, ticketId);
                        });
                    }
                    badge.className = "kb-wf-status-badge " + cls + " text-[10px] px-1.5 py-0.5 rounded font-medium";
                    badge.textContent = status;
                });
            }

            function openSendWorkflowModal(ticket, source) {
                var isLocal = !source || source === "database";
                var modal = document.getElementById("kb-send-workflow-modal");
                var selectEl = document.getElementById("kb-send-workflow-select");
                var hintEl = document.getElementById("kb-send-workflow-hint");
                if (!modal || !selectEl || !hintEl) return;
                var defaults = resolveWorkflowModalDefault(ticket);
                sendWorkflowContext = {
                    ticket: ticket,
                    source: source || "database",
                    isLocal: isLocal,
                    defaultHint: defaults.hint,
                };
                hintEl.textContent = defaults.hint;
                selectEl.innerHTML = '<option value="">Select workflow...</option>';
                apiFetch("/api/tickets/linkable").then(function (data) {
                    var workflows = (data && data.workflows) || [];
                    workflows.forEach(function (wf) {
                        var opt = document.createElement("option");
                        opt.value = String(wf.id);
                        opt.textContent = wf.title || ("Workflow #" + wf.id);
                        if (defaults.selectedWorkflowId && String(wf.id) === String(defaults.selectedWorkflowId)) {
                            opt.selected = true;
                        }
                        selectEl.appendChild(opt);
                    });
                    modal.classList.remove("hidden");
                }).catch(function (e) {
                    showSnackbar("Failed to load workflows: " + e.message, "error");
                });
            }

            return {
                resolveWorkflowModalDefault: resolveWorkflowModalDefault,
                closeSendWorkflowModal: closeSendWorkflowModal,
                confirmSendWorkflowModal: confirmSendWorkflowModal,
                _closeRunPopover: _closeRunPopover,
                showRunPopover: showRunPopover,
                cancelTicketRun: cancelTicketRun,
                setTicketWorkflowStatusOnCard: setTicketWorkflowStatusOnCard,
                openSendWorkflowModal: openSendWorkflowModal,
            };
        }
    };
})();
