/**
 * Workflow Run Preview Modal (extracted from workflows.js).
 */
(function () {
    function create(__wf) {
    var pendingWorkflowRunTicketId = null;
    var pendingWorkflowRunTicketIds = [];

    function activeRunByTicketId() { return __wf.activeRunByTicketId.apply(null, arguments); }
    function api() { return __wf.api.apply(null, arguments); }
    function esc() { return __wf.esc.apply(null, arguments); }
    function projectNameById() { return __wf.projectNameById.apply(null, arguments); }
    function snack() { return __wf.snack.apply(null, arguments); }
    function startWorkflowTicketGroup() { return __wf.startWorkflowTicketGroup.apply(null, arguments); }
    function startWorkflowTicketRun() { return __wf.startWorkflowTicketRun.apply(null, arguments); }
    function workflowCleanStringList() { return __wf.workflowCleanStringList.apply(null, arguments); }

    function workflowCliTicketById(ticketId) {
        return (__wf.workflowQueueTickets || []).filter(function (ticket) {
            return String(ticket.id) === String(ticketId);
        })[0] || null;
    }

    function workflowExecutorLabel(backend) {
        var b = String(backend || "").toLowerCase();
        if (b === "cursor") return "Cursor IDE";
        if (b === "codex") return "Codex CLI";
        if (b === "claude_code") return "Claude Code CLI";
        if (b === "pi") return "Pi CLI";
        if (b === "opencode") return "OpenCode";
        if (b === "hermes_agent") return "External Agent";
        if (b === "cline") return "Cline CLI";
        if (!b || b === "auto") return "Auto";
        return backend;
    }

    function workflowRunPreviewKvRow(label, value, options) {
        options = options || {};
        var val = value || "-";
        var valueHtml;
        if (options.marquee && val.length > 42) {
            valueHtml = '<span class="wf-run-preview-marquee"><span>' + esc(val) + " · " + esc(val) + "</span></span>";
        } else {
            valueHtml = '<span class="break-words">' + esc(val) + "</span>";
        }
        return '<div class="wf-run-preview-label">' + esc(label) + '</div><div class="wf-run-preview-value">' + valueHtml + "</div>";
    }

    function workflowRunPreviewCtxFromTicket(ticket) {
        ticket = ticket || {};
        var boardData = __wf.workflowBoardRenderState.data || {};
        var projectId = ticket.linked_project_id || ticket.board_default_project_id || boardData.default_project_id || null;
        var projectName = ticket.linked_project_name
            || ticket.board_default_project_name
            || boardData.default_project_name
            || projectNameById(projectId)
            || "";
        var projectFolder = ticket.linked_project_folder
            || ticket.board_default_project_folder
            || boardData.default_project_folder
            || "";
        var route = ticket.cli_route && typeof ticket.cli_route === "object" ? ticket.cli_route : {};
        return {
            ticket_id: ticket.id,
            title: ticket.title || "",
            description: ticket.description || "",
            project_id: projectId,
            project_name: projectName,
            project_folder: projectFolder,
            complexity: ticket.complexity || "medium",
            priority: ticket.priority || "medium",
            context_notes: ticket.context_notes || "",
            backend_id: route.backend || route.backend_id || "",
            model: route.model || "auto",
            route: route,
            skills: route.skills || []
        };
    }

    function workflowRunPreviewCanStart(ticket, ctx) {
        ctx = ctx || workflowRunPreviewCtxFromTicket(ticket);
        if ((ctx.project_folder || "").trim()) return true;
        if (ctx.project_id) return true;
        return false;
    }

    function workflowRunPreviewRouteHtml(ticket, ctx) {
        ticket = ticket || {};
        ctx = ctx || {};
        var projectName = ctx.project_name || ticket.linked_project_name || projectNameById(ticket.linked_project_id) || "";
        var projectFolder = ctx.project_folder || "";
        var route = ctx.route && typeof ctx.route === "object" ? ctx.route : (ticket.cli_route || {});
        var backend = ctx.backend_id || route.backend || route.backend_id || "auto";
        var model = ctx.model || route.model || "auto";
        var complexity = ctx.complexity || ticket.complexity || "medium";
        var priority = ctx.priority || ticket.priority || "medium";
        var executor = workflowExecutorLabel(backend);
        var skills = workflowCleanStringList(ctx.skills || route.skills);
        var ticketTitle = ticket.title || ctx.title || ("Ticket #" + (ticket.id || ctx.ticket_id || ""));
        var ticketDesc = ticket.description || ctx.description || "";
        var contextNotes = ctx.context_notes || ticket.context_notes || "";

        var runPanel = '<div class="wf-run-preview-panel active" data-panel="run">' +
            '<div class="wf-run-preview-kv-row wf-run-preview-kv-row--split">' +
                workflowRunPreviewKvRow("Board", ticket.board_name || "Unknown board") +
                workflowRunPreviewKvRow("Project", projectName || "No linked project") +
            "</div>" +
            '<div class="wf-run-preview-kv-row wf-run-preview-kv-row--split">' +
                workflowRunPreviewKvRow("Complexity", complexity) +
                workflowRunPreviewKvRow("Priority", priority) +
            "</div>" +
            '<div class="wf-run-preview-kv-row wf-run-preview-kv-row--split">' +
                workflowRunPreviewKvRow("Executor", executor) +
                workflowRunPreviewKvRow("Model", model || "auto") +
            "</div>";
        if (projectFolder) {
            runPanel += '<div class="wf-run-preview-kv-row">' +
                workflowRunPreviewKvRow("Folder", projectFolder, { marquee: true }) +
            "</div>";
        }
        if (skills.length) {
            runPanel += '<div class="wf-run-preview-kv-row">' +
                workflowRunPreviewKvRow("Skills", skills.join(", ")) +
            "</div>";
        }
        runPanel += "</div>";

        var infoPanel = '<div class="wf-run-preview-panel" data-panel="info">' +
            '<div class="wf-run-preview-kv-row">' +
                workflowRunPreviewKvRow("Ticket", ticketTitle) +
            "</div>";
        if (ticketDesc) {
            infoPanel += '<div class="text-xs text-gray-400 mt-2 whitespace-pre-wrap break-words max-h-32 overflow-y-auto">' + esc(ticketDesc) + "</div>";
        }
        if (contextNotes) {
            infoPanel += '<div class="wf-run-preview-notes">' + esc(contextNotes) + "</div>";
        } else {
            infoPanel += '<p class="text-xs text-gray-500 mt-2">No orchestrator notes on this ticket yet.</p>';
        }
        infoPanel += "</div>";

        return '<div class="wf-run-preview-tabs">' +
            '<button type="button" class="wf-run-preview-tab active" data-tab="run">Run</button>' +
            '<button type="button" class="wf-run-preview-tab" data-tab="info">Info</button>' +
        "</div>" + runPanel + infoPanel;
    }

    function bindWorkflowRunPreviewTabs(root) {
        if (!root) return;
        var tabs = root.querySelectorAll(".wf-run-preview-tab");
        tabs.forEach(function (tab) {
            tab.onclick = function () {
                var name = tab.getAttribute("data-tab");
                root.querySelectorAll(".wf-run-preview-tab").forEach(function (el) {
                    el.classList.toggle("active", el.getAttribute("data-tab") === name);
                });
                root.querySelectorAll(".wf-run-preview-panel").forEach(function (panel) {
                    panel.classList.toggle("active", panel.getAttribute("data-panel") === name);
                });
            };
        });
    }

    function closeWorkflowRunPreview() {
        pendingWorkflowRunTicketId = null;
        pendingWorkflowRunTicketIds = [];
        var modal = document.getElementById("wf-run-preview-modal");
        if (modal) modal.classList.add("hidden");
    }

    function workflowRunPreviewElements() {
        return {
            modal: document.getElementById("wf-run-preview-modal"),
            subtitle: document.getElementById("wf-run-preview-subtitle"),
            body: document.getElementById("wf-run-preview-body"),
            warning: document.getElementById("wf-run-preview-warning"),
            confirmBtn: document.getElementById("wf-run-preview-confirm")
        };
    }

    function workflowRunPreviewFallback(ticketId) {
        if (pendingWorkflowRunTicketIds.length > 1) startWorkflowTicketGroup(pendingWorkflowRunTicketIds);
        else startWorkflowTicketRun(ticketId);
    }

    function setWorkflowRunPreviewWarning(elements, message) {
        if (!elements.warning) return;
        elements.warning.textContent = message || "";
        elements.warning.classList.toggle("hidden", !message);
    }

    function renderWorkflowRunPreviewContext(elements, ticket, ctx) {
        elements.body.innerHTML = workflowRunPreviewRouteHtml(ticket, ctx);
        bindWorkflowRunPreviewTabs(elements.body);
        setWorkflowRunPreviewWarning(elements, "");
        elements.confirmBtn.disabled = !workflowRunPreviewCanStart(ticket, ctx);
    }

    function renderWorkflowRunPreviewError(elements, ticket, localCtx, error) {
        if (workflowRunPreviewCanStart(ticket, localCtx)) {
            setWorkflowRunPreviewWarning(elements, "");
            elements.confirmBtn.disabled = false;
            return;
        }
        renderWorkflowRunPreviewContext(elements, ticket, localCtx);
        setWorkflowRunPreviewWarning(
            elements,
            error.message || "This ticket does not have a complete project/executor route yet. Link the board or ticket to a project before running."
        );
        elements.confirmBtn.disabled = true;
    }

    function loadWorkflowRunPreviewContext(ticketId, ticket, localCtx, elements) {
        api("GET", "/tickets/tickets/" + encodeURIComponent(ticketId) + "/cli-context?preview=1")
            .then(function (ctx) {
                if (pendingWorkflowRunTicketId === String(ticketId)) renderWorkflowRunPreviewContext(elements, ticket, ctx);
            })
            .catch(function (error) {
                if (pendingWorkflowRunTicketId === String(ticketId)) renderWorkflowRunPreviewError(elements, ticket, localCtx, error);
            });
    }

    function workflowRunPreviewTicket(ticketId) {
        return workflowCliTicketById(ticketId) || __wf.workflowQueueTickets.filter(function (item) {
            return String(item.id) === String(ticketId);
        })[0];
    }

    function workflowCanBeginRunPreview(ticketId) {
        return Boolean(__wf.currentWorkflowId && ticketId);
    }

    function workflowRunPreviewTicketIds(ticketId, ticketIds) {
        return Array.isArray(ticketIds) ? ticketIds.map(String) : [String(ticketId)];
    }

    function beginWorkflowRunPreview(ticketId, ticketIds) {
        if (!workflowCanBeginRunPreview(ticketId)) return;
        var ticket = workflowRunPreviewTicket(ticketId);
        if (activeRunByTicketId(ticketId)) {
            snack("This ticket already has an active workflow run", "error");
            return;
        }
        pendingWorkflowRunTicketId = String(ticketId);
        pendingWorkflowRunTicketIds = workflowRunPreviewTicketIds(ticketId, ticketIds);
        return { ticket: ticket };
    }

    function workflowRunPreviewElementsReady(elements) {
        return Boolean(elements.modal && elements.body && elements.confirmBtn);
    }

    function workflowRunPreviewTicketTitle(ticket, ticketId) {
        if (ticket && ticket.title) return ticket.title;
        return "Ticket #" + ticketId;
    }

    function workflowRunPreviewCountSuffix(count) {
        if (!count) return "";
        return " + " + count + " more ticket" + (count === 1 ? "" : "s");
    }

    function setWorkflowRunPreviewSubtitle(element, ticket, ticketId) {
        if (!element) return;
        var additionalTickets = Math.max(0, pendingWorkflowRunTicketIds.length - 1);
        element.textContent = workflowRunPreviewTicketTitle(ticket, ticketId) + workflowRunPreviewCountSuffix(additionalTickets);
    }

    function openWorkflowRunPreview(ticketId, ticketIds) {
        var state = beginWorkflowRunPreview(ticketId, ticketIds);
        if (!state) return;
        var ticket = state.ticket;
        var elements = workflowRunPreviewElements();
        if (!workflowRunPreviewElementsReady(elements)) {
            workflowRunPreviewFallback(ticketId);
            return;
        }
        setWorkflowRunPreviewSubtitle(elements.subtitle, ticket, ticketId);
        var localCtx = workflowRunPreviewCtxFromTicket(ticket);
        renderWorkflowRunPreviewContext(elements, ticket, localCtx);
        elements.modal.classList.remove("hidden");
        loadWorkflowRunPreviewContext(ticketId, ticket, localCtx, elements);
    }

    function confirmWorkflowRunPreview() {
        var ticketId = pendingWorkflowRunTicketId;
        var ticketIds = pendingWorkflowRunTicketIds.slice();
        closeWorkflowRunPreview();
        if (ticketIds.length > 1) startWorkflowTicketGroup(ticketIds);
        else if (ticketId) startWorkflowTicketRun(ticketId);
    }

    return {
        closeWorkflowRunPreview: closeWorkflowRunPreview,
        confirmWorkflowRunPreview: confirmWorkflowRunPreview,
        openWorkflowRunPreview: openWorkflowRunPreview,
        workflowCliTicketById: workflowCliTicketById
    };
    }

    window.DecisionsWorkflowRunPreview = { create: create };
})();
