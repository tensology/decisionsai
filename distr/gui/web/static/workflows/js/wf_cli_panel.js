/**
 * CLI Terminal, Backend/Model Inventory, Recovery & Global Execution Panel (extracted from workflows.js).
 */
(function () {
    function create(__wf) {
    function api() { return __wf.api.apply(null, arguments); }
    function bindWorkflowExecRoutingControls() { return __wf.bindWorkflowExecRoutingControls.apply(null, arguments); }
    function collectRunSettings() { return __wf.collectRunSettings.apply(null, arguments); }
    function collectWorkflowExecRouting() { return __wf.collectWorkflowExecRouting.apply(null, arguments); }
    function currentWorkflowBoardOption() { return __wf.currentWorkflowBoardOption.apply(null, arguments); }
    function esc() { return __wf.esc.apply(null, arguments); }
    function normalizedRunSettings() { return __wf.normalizedRunSettings.apply(null, arguments); }
    function populateCliModelSelect() { return __wf.populateCliModelSelect.apply(null, arguments); }
    function populateWorkflowExecRouting() { return __wf.populateWorkflowExecRouting.apply(null, arguments); }
    function providerForCliModelBackend() { return __wf.providerForCliModelBackend.apply(null, arguments); }
    function renderWorkflowTickets() { return __wf.renderWorkflowTickets.apply(null, arguments); }
    function saveWorkflowExecRouting() { return __wf.saveWorkflowExecRouting.apply(null, arguments); }
    function saveWorkflowRunSettings() { return __wf.saveWorkflowRunSettings.apply(null, arguments); }
    function selectedCliModelProvider() { return __wf.selectedCliModelProvider.apply(null, arguments); }
    function snack() { return __wf.snack.apply(null, arguments); }
    function switchTab() { return __wf.switchTab.apply(null, arguments); }
    function updateWorkflowExecBackendSelects() { return __wf.updateWorkflowExecBackendSelects.apply(null, arguments); }
    function workflowExecBackendIsIde() { return __wf.workflowExecBackendIsIde.apply(null, arguments); }
    function workflowExecRouteHtml() { return __wf.workflowExecRouteHtml.apply(null, arguments); }
    function workflowExecRouteLevels() { return __wf.workflowExecRouteLevels.apply(null, arguments); }

    function workflowBoardProjectId() {
        var opt = currentWorkflowBoardOption();
        return opt && opt.default_project_id ? parseInt(opt.default_project_id, 10) : null;
    }

    function fetchWorkflowProjectCliBackends(projectId) {
        if (projectId) {
            var ctx = workflowCliAreaContext();
            var query = ctx && ctx.board_id ? ("?board_id=" + encodeURIComponent(ctx.board_id)) : "";
            return api("GET", "/projects/" + encodeURIComponent(projectId) + "/cli-backends" + query).catch(function () {
                return api("GET", "/projects/cli-backends");
            });
        }
        return api("GET", "/projects/cli-backends");
    }

    var _wfExecutorInstallContext = { optionalBackends: {}, backendRows: [] };

    function clearWorkflowExecutorInstallCallout() {
        var existing = document.getElementById("wf-executor-install-callout");
        if (existing) existing.remove();
        document.querySelectorAll(".wf-config-exec-pill.is-callout-open").forEach(function (btn) {
            btn.classList.remove("is-callout-open");
        });
    }

    function workflowExecutorInstallCalloutPayload(backendId) {
        var rows = _wfExecutorInstallContext.backendRows || [];
        var row = rows.find(function (b) { return String(b.id) === String(backendId); }) || {};
        var optional = (_wfExecutorInstallContext.optionalBackends || {})[backendId] || {};
        var ready = workflowCliBackendWorkflowReady(row) || optional.ready;
        if (ready) return null;
        var name = row.name || optional.name || backendId;
        var message = optional.message || row.health_message || row.message || row.setup_instructions || (name + " is not installed.");
        var setupCommand = optional.setup_command || row.setup_command || "";
        return { name: name, message: message, setupCommand: setupCommand };
    }

    function showWorkflowExecutorInstallCallout(backendId) {
        var pills = document.getElementById("wf-global-exec-backend-pills");
        if (!pills) return;
        var payload = workflowExecutorInstallCalloutPayload(backendId);
        if (!payload) {
            clearWorkflowExecutorInstallCallout();
            return;
        }
        var existing = document.getElementById("wf-executor-install-callout");
        if (existing && existing.dataset.backendId === String(backendId)) {
            clearWorkflowExecutorInstallCallout();
            return;
        }
        clearWorkflowExecutorInstallCallout();
        var el = document.createElement("div");
        el.id = "wf-executor-install-callout";
        el.className = "wf-config-optional-hint";
        el.dataset.backendId = String(backendId);
        var html = "<span>" + esc(payload.name) + ": " + esc(payload.message) + "</span>";
        if (payload.setupCommand) {
            html += '<button type="button" class="wf-copy-executor-setup">Copy install command</button>';
        }
        el.innerHTML = html;
        pills.insertAdjacentElement("afterend", el);
        var pill = pills.querySelector('.wf-config-exec-pill[data-backend-id="' + backendId + '"]');
        if (pill) pill.classList.add("is-callout-open");
        var copyBtn = el.querySelector(".wf-copy-executor-setup");
        if (copyBtn && payload.setupCommand) {
            copyBtn.addEventListener("click", function () {
                if (navigator.clipboard) {
                    navigator.clipboard.writeText(payload.setupCommand).then(function () { snack("Copied"); });
                }
            });
        }
    }

    function renderWorkflowConfigExecutorPills(container, setup, routeRoot, optionalBackends) {
        if (!container) return;
        setup = setup || {};
        routeRoot = routeRoot || document;
        var backends = [];
        if (Array.isArray(setup.backends)) {
            backends = setup.backends;
        } else if (setup.backends && Array.isArray(setup.backends.backends)) {
            backends = setup.backends.backends;
        }
        var routing = setup.routing || collectWorkflowExecRouting(routeRoot);
        var routeIds = {};
        workflowExecRouteLevels().forEach(function (level) {
            if (routing[level] && routing[level].backend) routeIds[routing[level].backend] = true;
        });
        if (!backends.length) {
            container.innerHTML = '<span class="text-[10px] text-gray-500">Checking executors...</span>';
            return;
        }
        backends = backends.filter(function (row) {
            return row && !workflowExecBackendIsIde(row.id);
        });
        _wfExecutorInstallContext.backendRows = backends;
        if (optionalBackends) {
            _wfExecutorInstallContext.optionalBackends = optionalBackends;
        }
        container.innerHTML = backends.map(function (row) {
            var ready = workflowCliBackendWorkflowReady(row);
            var setupRequired = !!row.setup_required && !ready;
            var cls = "wf-config-exec-pill";
            if (ready) cls += " is-ready";
            if (setupRequired) cls += " is-setup";
            if (routeIds[row.id]) cls += " is-active-route";
            var title = row.health_message || row.message || row.setup_instructions || "";
            return '<button type="button" class="' + cls + '" data-backend-id="' + esc(row.id) + '" title="' + esc(title) + '">' +
                '<span class="wf-config-exec-pill-dot" aria-hidden="true"></span>' +
                '<span>' + esc(row.name || row.id) + "</span>" +
            "</button>";
        }).join("");
        container.querySelectorAll(".wf-config-exec-pill").forEach(function (btn) {
            btn.addEventListener("click", function () {
                if (btn.classList.contains("is-ready")) return;
                showWorkflowExecutorInstallCallout(btn.dataset.backendId || "");
            });
        });
    }

    function refreshWorkflowConfigExecutorPills(routeRoot) {
        routeRoot = routeRoot || document.getElementById("sr-llm-modal") || document;
        var container = routeRoot.querySelector ? routeRoot.querySelector("#wf-global-exec-backend-pills") : document.getElementById("wf-global-exec-backend-pills");
        if (!container) return Promise.resolve();
        var projectId = workflowBoardProjectId();
        return Promise.all([
            api("GET", "/workflows/orchestrator-setup").catch(function () { return {}; }),
            fetchWorkflowProjectCliBackends(projectId)
        ]).then(function (results) {
            var setup = results[0] || {};
            var projectBackends = results[1] || {};
            var backendRows = Array.isArray(projectBackends.backends) ? projectBackends.backends : [];
            if (!backendRows.length && setup.backends && Array.isArray(setup.backends.backends)) {
                backendRows = setup.backends.backends;
            }
            setup.backends = { backends: backendRows };
            renderWorkflowConfigExecutorPills(container, setup, routeRoot, (results[0] || {}).optional_backends || {});
        });
    }

    var _wfCliWs = null;
    var _wfCliProjectId = null;
    var _wfCliAssistantBuffer = "";
    var _wfCliSessionReady = false;
    var _wfCliConnectPromise = null;
    var _wfCliBoundTicket = null;
    var _wfCliTicketTimerStartedAt = null;
    var _wfCliRecoveryActions = [];
    var _wfCliInventoryById = {};
    var _wfCliInventoryMeta = { source: "", message: "" };
    var _wfCliBackendRows = [];
    var _wfCliModelContextTargetId = "";
    var _wfCliDraggedModelId = "";
    var _wfCliDraggedChosenIndex = -1;
    var _wfCliAreaPresent = false;
    var _wfCliAreaHeartbeatTimer = null;
    var _wfCliAreaEnsurePromise = null;
    var WF_CLI_AREA_HEARTBEAT_MS = 30000;
    var WF_CLI_LOCKED_MODEL_STORAGE_KEY = "wf_cli_locked_pi_model_v1";
    var WF_CLI_BOARD_STATE_STORAGE_PREFIX = "wf_cli_board_state_v1";
    var WF_CLI_DISCONNECTED_PLACEHOLDER = "Choose a CLI to load models. DecisionsAI will keep the board session warm while you stay in workflows.";
    var WF_CLI_CONNECTED_PLACEHOLDER = "Send a prompt...";

    function workflowCliBoundTicketLabel() {
        if (!_wfCliBoundTicket || !_wfCliBoundTicket.id) return "";
        return _wfCliBoundTicket.title || ("Ticket #" + _wfCliBoundTicket.id);
    }

    function bindWorkflowCliTicket(ticket) {
        _wfCliBoundTicket = ticket && ticket.id ? {
            id: ticket.id,
            title: ticket.title || "",
            time_spent: ticket.time_spent || ""
        } : null;
        _wfCliTicketTimerStartedAt = null;
        if (_wfCliBoundTicket) appendWorkflowCliLine("system", "Bound CLI session to " + workflowCliBoundTicketLabel() + ".");
    }

    function startWorkflowCliTicketTimer() {
        if (!_wfCliBoundTicket || _wfCliTicketTimerStartedAt) return;
        _wfCliTicketTimerStartedAt = Date.now();
    }

    function flushWorkflowCliTicketTimer() {
        if (!_wfCliBoundTicket || !_wfCliTicketTimerStartedAt) return Promise.resolve();
        var elapsed = Math.max(1, Math.round((Date.now() - _wfCliTicketTimerStartedAt) / 1000));
        _wfCliTicketTimerStartedAt = null;
        return api("POST", "/tickets/tickets/" + encodeURIComponent(_wfCliBoundTicket.id) + "/time-spent/add", {
            seconds: elapsed,
            source: "workflow_cli"
        }).then(function (resp) {
            if (resp && resp.time_spent) {
                _wfCliBoundTicket.time_spent = resp.time_spent;
                var idx = (__wf.workflowQueueTickets || []).findIndex(function (ticket) {
                    return String(ticket.id) === String(_wfCliBoundTicket.id);
                });
                if (idx >= 0) __wf.workflowQueueTickets[idx].time_spent = resp.time_spent;
                renderWorkflowTickets(__wf.workflowQueueTickets);
            }
        }).catch(function () {});
    }

    function workflowCliBackendDisplayName(backend) {
        var name = ((backend && (backend.name || backend.id)) || "").trim();
        return name.replace(/\s+CLI$/i, "") || name;
    }

    function workflowCliBackendWorkflowReady(backend) {
        if (!backend) return false;
        if (typeof backend.workflow_ready === "boolean") return backend.workflow_ready;
        return !!backend.ready;
    }

    function workflowCliBackendVisualState(backend) {
        if (!backend) return "missing";
        if (backend.running) return "running";
        if (backend.connected) return "connected";
        if (backend.health_state) return String(backend.health_state);
        if (workflowCliBackendWorkflowReady(backend)) return "ready";
        if (backend.installed || backend.state === "auth_required" || backend.state === "not_ready") return "setup";
        return "missing";
    }

    function workflowCliBackendDotHtml(state) {
        state = String(state || "missing");
        return '<span class="wf-cli-backend-dot is-' + esc(state) + '" aria-hidden="true"></span>';
    }

    function workflowCliTabBackends(backends) {
        return (backends || []).filter(function (b) {
            return !workflowExecBackendIsIde(b.id) && b.id !== "hermes_agent";
        }).sort(function (a, b) {
            var aId = String((a && a.id) || "").trim();
            var bId = String((b && b.id) || "").trim();
            var aRank = Object.prototype.hasOwnProperty.call(WORKFLOW_CLI_BACKEND_ORDER, aId) ? WORKFLOW_CLI_BACKEND_ORDER[aId] : 50;
            var bRank = Object.prototype.hasOwnProperty.call(WORKFLOW_CLI_BACKEND_ORDER, bId) ? WORKFLOW_CLI_BACKEND_ORDER[bId] : 50;
            if (aRank !== bRank) return aRank - bRank;
            return workflowCliBackendDisplayName(a).localeCompare(workflowCliBackendDisplayName(b));
        });
    }

    function renderWorkflowCliBackendMenu(backends, activeId) {
        var menu = document.getElementById("wf-cli-backend-menu");
        var trigger = document.getElementById("wf-cli-backend-trigger");
        var nameEl = document.getElementById("wf-cli-backend-trigger-name");
        var dotEl = document.getElementById("wf-cli-backend-trigger-dot");
        backends = workflowCliTabBackends(backends);
        _wfCliBackendRows = backends.slice();
        var active = workflowCliBackendRow(backends, activeId) || backends[0] || null;
        if (nameEl) nameEl.textContent = active ? workflowCliBackendDisplayName(active) : "Choose CLI";
        if (dotEl) {
            dotEl.className = "wf-cli-backend-dot";
            dotEl.classList.add("is-" + workflowCliBackendVisualState(active));
        }
        if (!menu) return;
        menu.innerHTML = backends.map(function (backend) {
            var state = workflowCliBackendVisualState(backend);
            var activeClass = String(backend.id) === String(activeId) ? " is-active" : "";
            return '<button type="button" class="wf-cli-backend-menu-item' + activeClass + '" data-wf-cli-backend-option="' + esc(backend.id) + '" role="option" aria-selected="' + (String(backend.id) === String(activeId) ? "true" : "false") + '">' +
                '<span class="wf-cli-backend-menu-item-copy">' +
                    workflowCliBackendDotHtml(state) +
                    '<span class="wf-cli-backend-menu-item-name">' + esc(workflowCliBackendDisplayName(backend)) + '</span>' +
                '</span>' +
                '<span class="wf-cli-backend-menu-item-check">' + (String(backend.id) === String(activeId) ? "✓" : "") + '</span>' +
            '</button>';
        }).join("");
        if (trigger) trigger.disabled = !backends.length || !workflowBoardProjectId();
    }

    function setWorkflowCliBackendMenuOpen(open) {
        var menu = document.getElementById("wf-cli-backend-menu");
        var trigger = document.getElementById("wf-cli-backend-trigger");
        if (!menu || !trigger) return;
        menu.classList.toggle("is-open", !!open);
        trigger.setAttribute("aria-expanded", open ? "true" : "false");
    }

    function workflowCliResolveActiveBackend(backends, preferred) {
        var cliBackends = workflowCliTabBackends(backends);
        var active = (preferred || "pi").trim();
        if (workflowExecBackendIsIde(active)) {
            active = cliBackends.length ? cliBackends[0].id : "pi";
        } else if (!cliBackends.some(function (b) { return b.id === active; })) {
            active = cliBackends.length ? cliBackends[0].id : "pi";
        }
        return active;
    }

    function workflowCliInputPlaceholder(ready) {
        var input = document.getElementById("wf-cli-input");
        if (!input) return;
        input.placeholder = ready ? WF_CLI_CONNECTED_PLACEHOLDER : WF_CLI_DISCONNECTED_PLACEHOLDER;
    }

    function workflowCliActiveBackend() {
        var sel = document.getElementById("wf-cli-backend-select");
        var current = sel ? String(sel.value || "").trim() : "";
        if (sel && !sel.disabled && current) return current;
        var saved = workflowCliStoredState();
        return String(saved.backend_id || current || "pi").trim() || "pi";
    }

    function workflowCliBoardStateStorageKey() {
        var opt = currentWorkflowBoardOption();
        if (!opt) return "";
        var boardKey = String(opt.value || opt.local_id || opt.id || "").trim();
        var workflowKey = String(__wf.currentWorkflowId || 0);
        var projectKey = String(workflowBoardProjectId() || 0);
        if (!boardKey && !projectKey) return "";
        return [WF_CLI_BOARD_STATE_STORAGE_PREFIX, workflowKey, projectKey, boardKey || "board"].join("::");
    }

    function workflowCliStoredState() {
        try {
            var key = workflowCliBoardStateStorageKey();
            if (!key) return {};
            var raw = localStorage.getItem(key) || "";
            if (!raw) return {};
            var parsed = JSON.parse(raw);
            return parsed && typeof parsed === "object" ? parsed : {};
        } catch (e) {
            return {};
        }
    }

    function workflowCliSelectedModelValue() {
        var modelSel = document.getElementById("wf-cli-model-select");
        return modelSel ? String(modelSel.value || "").trim() : "";
    }

    function persistWorkflowCliBoardState(overrides) {
        try {
        var key = workflowCliBoardStateStorageKey();
        if (!key) return;
        var next = workflowCliStoredState();
        var capabilities = workflowCliSelectedCapabilities();
        overrides = overrides || {};
            next.backend_id = String(
                overrides.backend_id != null ? overrides.backend_id : workflowCliActiveBackend()
            ).trim() || "pi";
        next.model = String(
            overrides.model != null ? overrides.model : workflowCliSelectedModelValue()
        ).trim();
        next.codex_reasoning_effort = String(
            overrides.codex_reasoning_effort != null ? overrides.codex_reasoning_effort : capabilities.codex_reasoning_effort
        ).trim();
            next.codex_service_tier = String(
                overrides.codex_service_tier != null ? overrides.codex_service_tier : capabilities.codex_service_tier
            ).trim();
            if (Object.prototype.hasOwnProperty.call(overrides, "connected")) {
                next.connected = !!overrides.connected;
            }
            next.project_id = workflowBoardProjectId() || null;
            next.saved_at = new Date().toISOString();
            localStorage.setItem(key, JSON.stringify(next));
        } catch (e) {}
    }

    function workflowCliTabIsActive() {
        var cliTab = document.getElementById("wf-tab-cli");
        return !!(cliTab && !cliTab.hidden && !cliTab.classList.contains("hidden"));
    }

    function workflowCliShouldWarmOnPresence() {
        return workflowCliTabIsActive();
    }

    function workflowActiveDetailTab() {
        var active = document.querySelector('.tab-btn.active[data-tab]');
        return active ? String(active.dataset.tab || "").trim() : "";
    }

    function fetchWorkflowCliTerminalState(projectId) {
        if (!projectId) return Promise.resolve({ alive: false, connected: false, backend_id: "", external_thread_id: "", supports_rpc: false, buffer: "" });
        var ctx = workflowCliAreaContext();
        var query = "lines=160";
        if (ctx && ctx.board_id) query += "&board_id=" + encodeURIComponent(ctx.board_id);
        return api("GET", "/projects/" + encodeURIComponent(projectId) + "/terminal/buffer?" + query)
            .catch(function () { return { alive: false, connected: false, backend_id: "", external_thread_id: "", supports_rpc: false, buffer: "" }; });
    }

    function workflowCliBufferEntryUserText(entry) {
        if (!entry || String(entry.role || "") !== "user") return "";
        if (typeof entry.content === "string") return entry.content;
        if (Array.isArray(entry.content)) {
            return entry.content.filter(function (block) { return block && block.type === "text"; })
                .map(function (block) { return block.text || ""; }).join("");
        }
        return "";
    }

    function renderWorkflowCliBufferEntry(entry) {
        if (!entry) return;
        var role = String(entry.role || "").trim();
        if (role === "user") {
            appendWorkflowCliLine("user", workflowCliBufferEntryUserText(entry));
            return;
        }
        if (role === "assistant" && entry.content) {
            appendWorkflowCliLine("assistant", entry.content);
        }
    }

    function workflowCliActiveSupportsRpc() {
        var sel = document.getElementById("wf-cli-backend-select");
        if (!sel || !sel.selectedOptions || !sel.selectedOptions.length) return false;
        return sel.selectedOptions[0].dataset.supportsRpc === "true";
    }

    function workflowCliReadyLabel() {
        return workflowCliActiveSupportsRpc() ? "Connected" : "Ready";
    }

    function setWorkflowCliSessionReady(ready) {
        _wfCliSessionReady = !!ready;
        var input = document.getElementById("wf-cli-input");
        var sendBtn = document.getElementById("wf-cli-send");
        var modelSel = document.getElementById("wf-cli-model-select");
        if (input) input.disabled = !ready;
        if (sendBtn) sendBtn.disabled = !ready;
        if (modelSel) modelSel.disabled = !ready;
        workflowCliInputPlaceholder(ready);
    }

    function resetWorkflowCliModelSelect(message) {
        var select = document.getElementById("wf-cli-model-select");
        if (!select) return;
        select.innerHTML = '<option value="">' + esc(message || "Choose a CLI first") + "</option>";
        select.disabled = true;
        _wfCliInventoryById = {};
        _wfCliInventoryMeta = { source: "", message: "" };
        renderWorkflowCliModelInventory({ models: [] }, message || "Choose a CLI to load its models.");
    }

    function workflowCliChosenModelKey(model) {
        if (!model) return "";
        return [
            String(model.backend_id || workflowCliActiveBackend() || "").trim(),
            String(model.provider || "").trim(),
            String(model.id || model.model || "").trim()
        ].join("|");
    }

    function workflowCliSnapshotModelMeta(model, backendId) {
        if (!model) return null;
        var id = String(model.id || model.model || "").trim();
        if (!id) return null;
        return {
            id: id,
            model: id,
            name: String(model.name || id).trim() || id,
            provider: String(model.provider || "").trim(),
            backend_id: String(backendId || model.backend_id || workflowCliActiveBackend() || "").trim() || "pi",
            scope: String(model.scope || "").trim(),
            tier: String(model.tier || "").trim(),
            speed_hint: String(model.speed_hint || model.speed || "").trim(),
            intelligence_hint: String(model.intelligence_hint || model.reasoning_effort || model.intelligence || "").trim(),
            free: !!model.free,
            local: !!model.local,
            usable: model.usable !== false,
            supports_chat: model.supports_chat !== false,
            reason: String(model.reason || "").trim(),
            selected_at: model.selected_at || new Date().toISOString()
        };
    }

    function workflowCliModelPrimaryLabel(model) {
        if (!model) return "Model";
        return String(model.name || model.id || model.model || "Model").trim() || "Model";
    }

    function workflowCliCompactModelLabel(value) {
        return String(value || "")
            .toLowerCase()
            .replace(/[^a-z0-9]+/g, "");
    }

    function workflowCliModelSecondaryLabel(model) {
        if (!model) return "";
        var primary = workflowCliCompactModelLabel(workflowCliModelPrimaryLabel(model));
        var id = String(model.id || model.model || "").trim();
        if (!id) return "";
        var compactId = workflowCliCompactModelLabel(id);
        if (compactId === primary) return "";
        if (compactId.indexOf(primary) >= 0 || primary.indexOf(compactId) >= 0) return "";
        return id;
    }

    function workflowCliLevelLabel(model) {
        var raw = String((model && (model.intelligence_hint || model.tier)) || "").trim().toLowerCase();
        if (raw === "high" || raw === "max" || raw === "deep" || raw === "opus") return "High";
        if (raw === "low" || raw === "fast" || raw === "light" || raw === "haiku") return "Low";
        if (raw === "medium" || raw === "standard" || raw === "balanced" || raw === "sonnet") return "Medium";
        var id = String(model && (model.id || model.model || "") || "").toLowerCase();
        if (/(opus|max|large|70b|gpt-5\.3-codex$|sonnet\[1m\])/.test(id)) return "High";
        if (/(haiku|fast|spark|mini|nano|small|0\.5b|0\.6b|1\.7b)/.test(id)) return "Low";
        return "Medium";
    }

    function workflowCliSpeedLabel(model) {
        var raw = String((model && model.speed_hint) || "").trim().toLowerCase();
        if (raw === "slow" || raw === "deliberate" || raw === "deep") return "Deep";
        if (raw === "fast" || raw === "instant" || raw === "quick") return "Fast";
        if (raw === "balanced" || raw === "medium" || raw === "standard") return "Balanced";
        var tier = String(model && model.tier || "").toLowerCase();
        if (tier === "high") return "Deep";
        if (tier === "low") return "Fast";
        var id = String(model && (model.id || model.model || "") || "").toLowerCase();
        if (/(fast|spark|haiku|mini|nano|small|0\.5b|0\.6b|1\.7b)/.test(id)) return "Fast";
        if (/(opus|max|large|70b)/.test(id)) return "Deep";
        return "Balanced";
    }

    function workflowCliNormalizeChosenModels(models) {
        var seen = {};
        return (Array.isArray(models) ? models : []).map(function (model) {
            return workflowCliSnapshotModelMeta(model, model && model.backend_id);
        }).filter(function (model) {
            if (!model) return false;
            var key = workflowCliChosenModelKey(model);
            if (!key || seen[key]) return false;
            seen[key] = true;
            return true;
        });
    }

    function workflowCliChosenDropzoneHtml(hasItems) {
        if (hasItems) return "";
        return '<div id="wf-cli-chosen-dropzone" class="wf-cli-chosen-dropzone">' +
            "Drag models here to remember the CLI, provider, model, and metadata for this workflow." +
            '</div>';
    }

    function renderWorkflowCliChosenModels() {
        var list = document.getElementById("wf-cli-chosen-list");
        if (!list) return;
        var chosen = workflowCliNormalizeChosenModels(__wf._wfCliChosenModels);
        __wf._wfCliChosenModels = chosen;
        if (!chosen.length) {
            list.innerHTML = workflowCliChosenDropzoneHtml(false);
            return;
        }
        list.innerHTML = '<table class="wf-cli-model-table wf-cli-chosen-table">' +
            '<thead><tr>' +
                '<th>Model</th>' +
                '<th style="width: 4.75rem;">CLI</th>' +
                '<th style="width: 5.75rem;">Provider</th>' +
                '<th style="width: 5.25rem;">Scope</th>' +
                '<th style="width: 2.25rem;"></th>' +
            '</tr></thead><tbody>' +
            chosen.map(function (model, index) {
            var flags = [];
            if (model.scope) flags.push(model.scope);
            if (model.free) flags.push("free");
            if (model.local) flags.push("local");
            if (model.tier) flags.push(model.tier);
            if (model.supports_chat === false) flags.push("no chat");
            var subtitle = workflowCliModelSecondaryLabel(model);
            return '<tr class="wf-cli-chosen-row">' +
                '<td><div class="wf-cli-model-name" title="' + esc(model.name || model.id) + '">' + esc(model.name || model.id) + '</div>' +
                    (subtitle ? ('<div class="wf-cli-model-id" title="' + esc(subtitle) + '">' + esc(subtitle) + '</div>') : '') + '</td>' +
                '<td>' + esc(model.backend_id || "pi") + '</td>' +
                '<td>' + esc(model.provider || "unknown") + '</td>' +
                '<td><span class="wf-cli-model-flags">' + esc(flags.join(" / ") || "saved") + '</span></td>' +
                '<td><button type="button" class="wf-cli-chosen-remove" data-wf-cli-chosen-remove="' + index + '" title="Remove model" aria-label="Remove model">' + __wf.SVG_TRASH + '</button></td>' +
            '</tr>';
        }).join("") + '</tbody></table>';
    }

    function workflowCliChosenModelsFromSettings(data) {
        var settings = normalizedRunSettings(data || __wf.currentWorkflow || {});
        __wf._wfCliChosenModels = workflowCliNormalizeChosenModels(settings.chosen_models || []);
        renderWorkflowCliChosenModels();
    }

    function persistWorkflowCliChosenModels() {
        __wf._wfCliChosenModels = workflowCliNormalizeChosenModels(__wf._wfCliChosenModels);
        renderWorkflowCliChosenModels();
        if (!__wf.currentWorkflow) __wf.currentWorkflow = {};
        __wf.currentWorkflow.run_settings = collectRunSettings();
        return saveWorkflowRunSettings().catch(function () {});
    }

    function workflowCliAddChosenModel(model) {
        var snapshot = workflowCliSnapshotModelMeta(model, model && model.backend_id);
        if (!snapshot) return;
        var key = workflowCliChosenModelKey(snapshot);
        __wf._wfCliChosenModels = workflowCliNormalizeChosenModels(
            [snapshot].concat(__wf._wfCliChosenModels.filter(function (entry) {
                return workflowCliChosenModelKey(entry) !== key;
            }))
        );
        persistWorkflowCliChosenModels();
    }

    function workflowCliMoveChosenModel(fromIndex, toIndex) {
        fromIndex = parseInt(fromIndex, 10);
        toIndex = parseInt(toIndex, 10);
        if (!Number.isFinite(fromIndex) || !Number.isFinite(toIndex)) return;
        if (fromIndex < 0 || toIndex < 0 || fromIndex >= __wf._wfCliChosenModels.length || toIndex >= __wf._wfCliChosenModels.length) return;
        if (fromIndex === toIndex) return;
        var next = __wf._wfCliChosenModels.slice();
        var moved = next.splice(fromIndex, 1)[0];
        next.splice(toIndex, 0, moved);
        __wf._wfCliChosenModels = next;
        persistWorkflowCliChosenModels();
    }

    function workflowCliRemoveChosenModel(index) {
        index = parseInt(index, 10);
        if (!Number.isFinite(index) || index < 0 || index >= __wf._wfCliChosenModels.length) return;
        __wf._wfCliChosenModels = __wf._wfCliChosenModels.filter(function (_entry, i) { return i !== index; });
        persistWorkflowCliChosenModels();
    }

    function workflowCliClearChosenModels() {
        if (!__wf._wfCliChosenModels.length) return;
        __wf._wfCliChosenModels = [];
        persistWorkflowCliChosenModels();
    }

    function renderWorkflowCliModelInventory(data, emptyMessage) {
        var list = document.getElementById("wf-cli-model-list");
        var select = document.getElementById("wf-cli-model-select");
        var activeModel = select ? String(select.value || "") : "";
        if (!list) return;
        var models = Array.isArray(data && data.models) ? data.models : [];
        var message = String(data && data.message || "").trim();
        _wfCliInventoryById = {};
        _wfCliInventoryMeta = {
            source: String(data && data.source || "").trim(),
            message: message
        };
        models.forEach(function (model) {
            var snapshot = workflowCliSnapshotModelMeta(model, workflowCliActiveBackend());
            if (snapshot) _wfCliInventoryById[snapshot.id] = snapshot;
        });
        if (!models.length) {
            list.innerHTML = '<p class="text-xs text-gray-500 italic">' + esc(emptyMessage || "No models returned for this CLI.") + "</p>";
            return;
        }
        var noticeHtml = message
            ? ('<div class="text-[11px] text-amber-200/90 rounded border border-amber-500/25 bg-amber-500/10 px-2 py-1.5 mb-2">' + esc(message) + '</div>')
            : "";
        list.innerHTML = noticeHtml + '<table class="wf-cli-model-table wf-cli-available-table">' +
            '<thead><tr>' +
                '<th>Model</th>' +
                '<th style="width: 4.75rem;">Level</th>' +
                '<th style="width: 5.5rem;">Speed</th>' +
                '<th style="width: 2.5rem;">Add</th>' +
            '</tr></thead><tbody>' +
            models.map(function (model) {
            var name = model.name || model.id || model.model || "Model";
            var disabled = model.supports_chat === false;
            var id = model.id || model.model || "";
            var subtitle = workflowCliModelSecondaryLabel(model);
            var levelLabel = workflowCliLevelLabel(model);
            var speedLabel = workflowCliSpeedLabel(model);
            return '<tr class="wf-cli-model-row' + (disabled ? " is-disabled" : "") + (activeModel === id ? " is-active" : "") + '" role="button" tabindex="' + (disabled ? "-1" : "0") + '" draggable="' + (disabled ? "false" : "true") + '" data-model-id="' + esc(id) + '" data-provider="' + esc(model.provider || "") + '">' +
                '<td><div class="wf-cli-model-name" title="' + esc(name) + '">' + esc(name) + '</div>' +
                    (subtitle ? ('<div class="wf-cli-model-id" title="' + esc(subtitle) + '">' + esc(subtitle) + '</div>') : '') + '</td>' +
                '<td><span class="wf-cli-model-flags">' + esc(levelLabel) + '</span></td>' +
                '<td><span class="wf-cli-model-flags">' + esc(speedLabel) + '</span></td>' +
                '<td><button type="button" class="wf-cli-model-add" data-wf-cli-model-add="' + esc(id) + '" title="Add model" aria-label="Add model">+</button></td>' +
            '</tr>';
        }).join("") + '</tbody></table>';
    }

    function workflowCliCapabilityElements() {
        return {
            row: document.getElementById("wf-cli-model-capability-row"),
            levelField: document.getElementById("wf-cli-capability-level-field"),
            speedField: document.getElementById("wf-cli-capability-speed-field"),
            variantField: document.getElementById("wf-cli-capability-variant-field"),
            level: document.getElementById("wf-cli-capability-level"),
            speed: document.getElementById("wf-cli-capability-speed"),
            variant: document.getElementById("wf-cli-capability-variant"),
            hint: document.getElementById("wf-cli-capability-hint")
        };
    }

    function workflowCliCapabilityConfig(backendId) {
        backendId = String(backendId || "").trim();
        if (backendId === "codex" && _wfCliInventoryMeta.source !== "codex-unverified") {
            return {
                level: [
                    { value: "", label: "Auto" },
                    { value: "low", label: "Low" },
                    { value: "medium", label: "Medium" },
                    { value: "high", label: "High" }
                ],
                speed: [
                    { value: "", label: "Default" },
                    { value: "flex", label: "Flex" },
                    { value: "fast", label: "Fast" }
                ],
                hint: "Codex only. Level maps to reasoning effort and speed maps to service tier for workflow CLI prompts."
            };
        }
        return null;
    }

    function workflowCliFillCapabilitySelect(select, items, selectedValue) {
        if (!select) return;
        select.innerHTML = (items || []).map(function (item) {
            return '<option value="' + esc(item.value || "") + '">' + esc(item.label || item.value || "") + '</option>';
        }).join("");
        select.value = selectedValue != null ? String(selectedValue) : "";
    }

    function workflowCliApplyStoredCapabilities(state) {
        var els = workflowCliCapabilityElements();
        state = state || {};
        if (els.level && state.codex_reasoning_effort != null) {
            els.level.value = String(state.codex_reasoning_effort || "");
        }
        if (els.speed && state.codex_service_tier != null) {
            els.speed.value = String(state.codex_service_tier || "");
        }
    }

    function workflowCliApplyModelSelection(modelId, options) {
        options = options || {};
        var modelSel = document.getElementById("wf-cli-model-select");
        if (!modelSel || !modelId) return;
        modelSel.value = modelId;
        var model = _wfCliInventoryById[modelId] || null;
        syncWorkflowCliCapabilityControls(model);
        refreshWorkflowCliModelCardSelection();
        if (options.persistOnly) {
            persistWorkflowCliBoardState({ model: modelSel.value || "" });
            return;
        }
        modelSel.dispatchEvent(new Event("change", { bubbles: true }));
    }

    function syncWorkflowCliCapabilityControls(model) {
        var els = workflowCliCapabilityElements();
        var config = workflowCliCapabilityConfig(workflowCliActiveBackend());
        var levelGuess = workflowCliLevelLabel(model || {}).toLowerCase();
        var speedGuess = workflowCliSpeedLabel(model || {}).toLowerCase();
        var levelOptions = config && Array.isArray(config.level) ? config.level.filter(function (item) { return String(item.label || item.value || "").trim() !== ""; }) : [];
        var speedOptions = config && Array.isArray(config.speed) ? config.speed.filter(function (item) { return String(item.label || item.value || "").trim() !== ""; }) : [];
        var variantOptions = config && Array.isArray(config.variant) ? config.variant.filter(function (item) { return String(item.label || item.value || "").trim() !== ""; }) : [];
        var showLevel = levelOptions.length > 1;
        var showSpeed = speedOptions.length > 1;
        var showVariant = variantOptions.length > 1;
        if (!els.row) return;
        if (!config || (!showLevel && !showSpeed && !showVariant)) {
            els.row.hidden = true;
            els.row.classList.remove("is-visible");
            if (els.levelField) els.levelField.hidden = true;
            if (els.speedField) els.speedField.hidden = true;
            if (els.variantField) els.variantField.hidden = true;
            return;
        }
        els.row.hidden = false;
        els.row.classList.add("is-visible");
        if (els.levelField) els.levelField.hidden = !showLevel;
        if (els.speedField) els.speedField.hidden = !showSpeed;
        if (els.variantField) els.variantField.hidden = !showVariant;
        if (showLevel) workflowCliFillCapabilitySelect(els.level, levelOptions, /low|medium|high/.test(levelGuess) ? levelGuess : "");
        if (showSpeed) workflowCliFillCapabilitySelect(els.speed, speedOptions, /fast/.test(speedGuess) ? "fast" : "");
        if (showVariant) workflowCliFillCapabilitySelect(els.variant, variantOptions, "");
        if (els.hint) els.hint.textContent = "";
        workflowCliApplyStoredCapabilities(workflowCliStoredState());
    }

    function workflowCliSelectedCapabilities() {
        var els = workflowCliCapabilityElements();
        return {
            codex_reasoning_effort: els.level ? String(els.level.value || "").trim() : "",
            codex_service_tier: els.speed ? String(els.speed.value || "").trim() : ""
        };
    }

    function setWorkflowCliActivity(state, text) {
        var box = document.getElementById("wf-cli-activity");
        var label = document.getElementById("wf-cli-activity-text");
        if (!box) return;
        box.classList.toggle("is-busy", state === "busy");
        box.classList.toggle("is-editing", state === "editing");
        box.classList.toggle("is-ready", state === "ready");
        box.classList.toggle("is-visible", state === "busy" || state === "editing");
        if (label) label.textContent = text || "Idle.";
    }

    function refreshWorkflowCliModelCardSelection() {
        var select = document.getElementById("wf-cli-model-select");
        var active = select ? String(select.value || "") : "";
        document.querySelectorAll(".wf-cli-model-row").forEach(function (item) {
            item.classList.toggle("is-active", String(item.dataset.modelId || "") === active);
        });
    }

    function setWorkflowCliBackendSetupStatus(row) {
        if (!_wfCliSessionReady) {
            setWorkflowCliStatus("idle", "Not connected");
        }
    }

    function setWorkflowCliStatus(state, text) {
        var panel = document.getElementById("wf-cli-panel");
        var dot = document.getElementById("wf-cli-status-dot");
        var label = document.getElementById("wf-cli-status-text");
        var color = state === "connected" || state === "running"
            ? "#22c55e"
            : (state === "connecting" ? "#3b82f6" : (state === "error" ? "#ef4444" : "#6b7280"));
        if (panel) {
            panel.classList.toggle("is-connected", state === "connected");
            panel.classList.toggle("is-running", state === "running");
            panel.classList.toggle("is-error", state === "error");
        }
        if (dot) dot.style.background = color;
        if (dot) dot.title = text || state || "Not connected";
        if (label) label.textContent = text || state || "Idle";
    }

    function appendWorkflowCliLine(kind, text) {
        var transcript = document.getElementById("wf-cli-transcript");
        if (!transcript || !text) return;
        var div = document.createElement("div");
        div.className = "wf-cli-line-" + (kind || "system");
        div.textContent = text;
        transcript.appendChild(div);
        transcript.scrollTop = transcript.scrollHeight;
    }

    function workflowCliRecoveryElements() {
        return {
            panel: document.getElementById("wf-cli-recovery-panel"),
            title: document.getElementById("wf-cli-recovery-title"),
            summary: document.getElementById("wf-cli-recovery-summary"),
            checks: document.getElementById("wf-cli-recovery-checks"),
            actions: document.getElementById("wf-cli-recovery-actions"),
            dismiss: document.getElementById("wf-cli-recovery-dismiss")
        };
    }

    function clearWorkflowCliRecovery() {
        var els = workflowCliRecoveryElements();
        _wfCliRecoveryActions = [];
        if (!els.panel) return;
        els.panel.classList.remove("is-open");
        if (els.summary) els.summary.textContent = "";
        if (els.checks) els.checks.innerHTML = "";
        if (els.actions) els.actions.innerHTML = "";
    }

    function showWorkflowCliRecovery(config) {
        var els = workflowCliRecoveryElements();
        if (!els.panel) return;
        _wfCliRecoveryActions = Array.isArray(config && config.actions) ? config.actions.slice() : [];
        if (els.title) els.title.textContent = (config && config.title) || "CLI setup needs attention";
        if (els.summary) els.summary.textContent = (config && config.summary) || "The CLI needs a little help before it can connect.";
        if (els.checks) {
            var summaryText = String((config && config.summary) || "").trim().toLowerCase();
            var checks = (Array.isArray(config && config.checks) ? config.checks : []).filter(function (check) {
                var label = String((check && check.label) || "").trim();
                var message = String((check && check.message) || "").trim();
                var combined = (label && message) ? (label + ": " + message) : (label || message);
                return combined && combined.trim().toLowerCase() !== summaryText;
            });
            els.checks.innerHTML = checks.map(function (check) {
                var ok = !!check.ok;
                return '<div class="wf-cli-recovery-check' + (ok ? ' is-ok' : '') + '">' +
                    '<span class="wf-cli-recovery-check-mark">' + (ok ? '\u2713' : '\u2717') + '</span>' +
                    '<span>' + esc(check.label || check.message || "") + (check.message && check.label ? ': ' + esc(check.message) : "") + '</span>' +
                '</div>';
            }).join("");
        }
        if (els.actions) {
            els.actions.innerHTML = _wfCliRecoveryActions.map(function (action, idx) {
                return '<button type="button" class="wf-cli-recovery-action" data-wf-cli-recovery-action="' + idx + '">' + esc(action.label || "Fix") + '</button>';
            }).join("");
        }
        els.panel.classList.add("is-open");
    }

    function workflowCliCopyText(text, successMsg) {
        if (!text) return Promise.reject(new Error("Nothing to copy"));
        if (!navigator.clipboard || typeof navigator.clipboard.writeText !== "function") {
            return Promise.reject(new Error("Clipboard is unavailable in this browser"));
        }
        return navigator.clipboard.writeText(text).then(function () {
            snack(successMsg || "Copied", "success");
        });
    }

    function workflowCliLockedModelMap() {
        try {
            var raw = localStorage.getItem(WF_CLI_LOCKED_MODEL_STORAGE_KEY);
            var parsed = raw ? JSON.parse(raw) : {};
            return parsed && typeof parsed === "object" ? parsed : {};
        } catch (e) {
            return {};
        }
    }

    function workflowCliRememberLockedModel(projectId, candidate) {
        if (!projectId || !candidate || !candidate.model) return;
        try {
            var map = workflowCliLockedModelMap();
            map[String(projectId)] = {
                provider: String(candidate.provider || "ollama"),
                model: String(candidate.model || ""),
                saved_at: Date.now()
            };
            localStorage.setItem(WF_CLI_LOCKED_MODEL_STORAGE_KEY, JSON.stringify(map));
        } catch (e) {}
    }

    function workflowCliLockedModel(projectId) {
        if (!projectId) return null;
        var map = workflowCliLockedModelMap();
        var entry = map[String(projectId)];
        if (!entry || !entry.model) return null;
        return {
            provider: String(entry.provider || "ollama"),
            model: String(entry.model || "")
        };
    }

    function workflowCliForgetLockedModel(projectId) {
        if (!projectId) return;
        try {
            var map = workflowCliLockedModelMap();
            delete map[String(projectId)];
            localStorage.setItem(WF_CLI_LOCKED_MODEL_STORAGE_KEY, JSON.stringify(map));
        } catch (e) {}
    }

    function workflowCliPreflightRecovery(pf) {
        var checks = Array.isArray(pf && pf.checks) ? pf.checks : [];
        var actions = [];
        var piMissing = checks.some(function (check) { return check && check.id === "pi_binary" && !check.ok; });
        if (workflowCliActiveBackend() === "pi" && !piMissing) {
            actions.push({ action: "pi_login", label: "Start Pi login" });
        }
        (Array.isArray(pf && pf.fixes) ? pf.fixes : []).forEach(function (fix) {
            actions.push({
                action: fix.action,
                label: fix.label || "Fix",
                payload: fix.payload || {}
            });
        });
        return {
            title: workflowCliActiveBackend() === "pi" ? "Pi connection needs attention" : "CLI setup needs attention",
            summary: (pf && pf.user_message) || "The CLI is blocked by setup or account issues.",
            checks: checks.map(function (check) {
                return {
                    ok: !!check.ok,
                    label: check.id ? String(check.id).replace(/_/g, " ") : "Check",
                    message: check.message || ""
                };
            }),
            actions: actions
        };
    }

    function workflowCliBackendRecovery(row) {
        row = row || {};
        var summary = row.message || row.setup_instructions || ((row.name || "This CLI") + " is not ready yet.");
        var actions = [];
        var piMissing = row.id === "pi" && /not installed|npm install -g/i.test(summary);
        if (row.id === "pi" && /npm install -g/i.test(summary)) {
            actions.push({
                action: "copy_command",
                label: "Copy install command",
                payload: { command: "npm install -g @mariozechner/pi-coding-agent" }
            });
        }
        if (row.id === "pi" && !piMissing) {
            actions.push({ action: "pi_login", label: "Start Pi login" });
        }
        if (row.id === "cursor" || row.id === "codex" || row.id === "claude_code" || row.id === "opencode" || row.id === "cline") {
            actions.push({ action: "open_key_panel", label: "Open key / provider panel" });
        }
        actions.push({ action: "reconnect", label: "Try opening the session again" });
        return {
            title: (row.name || "CLI") + " needs setup",
            summary: summary,
            checks: [],
            actions: actions
        };
    }

    function workflowCliHandleRecoveryAction(action) {
        action = action || {};
        var payload = action.payload || {};
        if (action.action === "open_url" && payload.url) {
            window.open(payload.url, "_blank", "noopener,noreferrer");
            return;
        }
        if (action.action === "copy_command" && payload.command) {
            workflowCliCopyText(payload.command, "Command copied").catch(function (e) {
                snack(e.message || "Could not copy command", "error");
            });
            return;
        }
        if (action.action === "focus_model") {
            var modelSel = document.getElementById("wf-cli-model-select");
            if (modelSel) {
                modelSel.focus();
                modelSel.scrollIntoView({ block: "nearest", behavior: "smooth" });
            }
            return;
        }
        if (action.action === "open_key_panel") {
            setWorkflowCliKeyPanelOpen(true);
            return;
        }
        if (action.action === "pi_login") {
            api("POST", "/pi/login", {}).then(function (resp) {
                snack((resp && resp.message) || "Pi login started", "success");
            }).catch(function (e) {
                snack(workflowCliErrorMessage(e, "Could not start Pi login"), "error");
            });
            return;
        }
        if (action.action === "use_model" && payload.model) {
            var projectId = workflowBoardProjectId();
            if (!projectId) {
                snack("Link the board to a project first", "error");
                return;
            }
            api("POST", "/projects/cli-model", {
                project_id: projectId,
                backend_id: "pi",
                provider: payload.provider || "ollama",
                model: payload.model
            }).then(function () {
                snack("Switched Pi to " + (payload.provider || "ollama") + "/" + payload.model, "success");
                return ensureWorkflowCliSessionForArea({ reason: "model-switch" });
            }).catch(function (e) {
                snack(workflowCliErrorMessage(e, "Could not switch Pi model"), "error");
            });
            return;
        }
        if (action.action === "recheck" || action.action === "reconnect") {
            ensureWorkflowCliSessionForArea({ reason: action.action }).catch(function () {});
        }
    }

    function bindWorkflowCliRecoveryPanel() {
        var els = workflowCliRecoveryElements();
        if (els.dismiss && els.dismiss.dataset.bound !== "1") {
            els.dismiss.dataset.bound = "1";
            els.dismiss.addEventListener("click", clearWorkflowCliRecovery);
        }
        if (els.actions && els.actions.dataset.bound !== "1") {
            els.actions.dataset.bound = "1";
            els.actions.addEventListener("click", function (evt) {
                var btn = evt.target.closest("[data-wf-cli-recovery-action]");
                if (!btn) return;
                var idx = parseInt(btn.getAttribute("data-wf-cli-recovery-action"), 10);
                if (isNaN(idx) || !_wfCliRecoveryActions[idx]) return;
                workflowCliHandleRecoveryAction(_wfCliRecoveryActions[idx]);
            });
        }
    }

    function workflowCliErrorMessage(err, fallback) {
        var msg = (err && err.message) ? String(err.message) : String(err || fallback || "CLI error");
        if (/failed to fetch/i.test(msg)) {
            return "Could not reach the DecisionsAI backend API. Refresh the page after the local server reloads, then try opening the session again.";
        }
        try {
            var parsed = JSON.parse(msg);
            return parsed.user_message || parsed.error || parsed.message || fallback || "CLI error";
        } catch (e) {
            return msg || fallback || "CLI error";
        }
    }

    function clearWorkflowCliTranscript() {
        var transcript = document.getElementById("wf-cli-transcript");
        if (!transcript) return;
        transcript.innerHTML = "";
        _wfCliAssistantBuffer = "";
    }

    function handleWorkflowCliWsMessage(msg) {
        if (!msg || !msg.type) return;
        if (msg.type === "connected") {
            clearWorkflowCliRecovery();
            setWorkflowCliStatus("connected", workflowCliReadyLabel());
            setWorkflowCliActivity("ready", "Connected. Ready for a prompt.");
            if (Array.isArray(msg.buffer)) {
                clearWorkflowCliTranscript();
                msg.buffer.forEach(renderWorkflowCliBufferEntry);
            }
            return;
        }
        if (msg.type === "preflight") {
            if (msg.ok) {
                clearWorkflowCliRecovery();
                markWorkflowCliSessionReady();
            } else {
                _wfCliSessionReady = false;
                setWorkflowCliSessionReady(false);
                resetWorkflowCliModelSelect("Fix CLI setup first");
                appendWorkflowCliLine("system", msg.user_message || "CLI setup check failed.");
                showWorkflowCliRecovery(workflowCliPreflightRecovery(msg));
                setWorkflowCliStatus("error", "Setup required");
                setWorkflowCliActivity("ready", "Setup needs attention before this CLI can work.");
            }
            return;
        }
        if (msg.type === "error") {
            appendWorkflowCliLine("system", msg.message || "CLI error");
            setWorkflowCliStatus("error", "Error");
            setWorkflowCliActivity("ready", "Stopped with an error.");
            return;
        }
        if (msg.type === "agent_start") {
            setWorkflowCliStatus("running", "Running");
            setWorkflowCliActivity("busy", "Working. The CLI agent is running.");
            _wfCliAssistantBuffer = "";
            startWorkflowCliTicketTimer();
            return;
        }
        if (msg.type === "agent_end") {
            if (_wfCliAssistantBuffer) appendWorkflowCliLine("assistant", _wfCliAssistantBuffer);
            _wfCliAssistantBuffer = "";
            setWorkflowCliStatus("connected", workflowCliReadyLabel());
            setWorkflowCliActivity("ready", "Finished. Ready for the next prompt.");
            flushWorkflowCliTicketTimer();
            return;
        }
        if (msg.type === "message_update" && msg.assistantMessageEvent) {
            var evt = msg.assistantMessageEvent;
            var evtType = String(evt.type || "");
            if (/tool|command|shell|exec|browser|search|read/i.test(evtType)) {
                setWorkflowCliActivity("busy", "Using a tool: " + evtType);
            } else if (/file|edit|patch|write/i.test(evtType)) {
                setWorkflowCliActivity("editing", "Editing or inspecting files.");
            }
            if (evt.type === "text_delta" && evt.delta) {
                setWorkflowCliActivity("busy", "Responding.");
                _wfCliAssistantBuffer += evt.delta;
            }
            if (evt.type === "done" && _wfCliAssistantBuffer) {
                appendWorkflowCliLine("assistant", _wfCliAssistantBuffer);
                _wfCliAssistantBuffer = "";
            }
            return;
        }
        if (/tool|command|shell|exec|browser|search|read/i.test(String(msg.type || ""))) {
            setWorkflowCliActivity("busy", "Using a tool: " + msg.type);
        } else if (/file|edit|patch|write/i.test(String(msg.type || ""))) {
            setWorkflowCliActivity("editing", "Editing or inspecting files.");
        } else if (msg.type !== "ping" && msg.type !== "pong") {
            setWorkflowCliActivity("busy", "Working: " + msg.type);
        }
    }

    function disconnectWorkflowCliWs() {
        flushWorkflowCliTicketTimer();
        if (_wfCliWs) {
            try { _wfCliWs.onclose = null; _wfCliWs.close(); } catch (e) {}
            _wfCliWs = null;
        }
        _wfCliProjectId = null;
        _wfCliConnectPromise = null;
        _wfCliSessionReady = false;
        setWorkflowCliSessionReady(false);
        clearWorkflowCliRecovery();
        setWorkflowCliStatus("idle", "Not connected");
        setWorkflowCliActivity("ready", "Idle. This board session will reconnect automatically while you stay in workflows.");
        workflowCliInputPlaceholder(false);
    }

    function workflowCliModelId(model) {
        if (!model) return "";
        if (typeof model === "string") return model.trim();
        return String(model.id || model.model || model.name || "").trim();
    }

    function workflowCliProviderId(model, fallback) {
        if (!model || typeof model === "string") return fallback || "ollama";
        return String(model.provider || fallback || "ollama").trim() || "ollama";
    }

    function workflowCliPiModelUsableNow(model) {
        var id = workflowCliModelId(model);
        if (!id || id === "auto") return false;
        if (model && typeof model === "object" && model.supports_chat === false) return false;
        if (model && typeof model === "object" && model.usable === false) return false;
        return true;
    }

    function workflowCliPushUniqueModelCandidate(out, seen, model, fallbackProvider) {
        var id = workflowCliModelId(model);
        if (!id || seen[id] || !workflowCliPiModelUsableNow(model)) return;
        seen[id] = true;
        out.push({ provider: workflowCliProviderId(model, fallbackProvider), model: id });
    }

    function workflowCliPiFixModelFromPreflight(pf) {
        var fixes = Array.isArray(pf && pf.fixes) ? pf.fixes : [];
        for (var i = 0; i < fixes.length; i++) {
            var payload = fixes[i] && fixes[i].payload;
            if (payload && payload.model && payload.provider) {
                return payload;
            }
        }
        var suggested = Array.isArray(pf && pf.suggested_models) ? pf.suggested_models : [];
        if (suggested.length) return { provider: "ollama", model: suggested[0] };
        return null;
    }

    function workflowCliPiModelCandidatesFromPreflight(pf) {
        var out = [];
        var seen = {};
        var fixes = Array.isArray(pf && pf.fixes) ? pf.fixes : [];
        for (var i = 0; i < fixes.length; i++) {
            var payload = fixes[i] && fixes[i].payload;
            if (payload && payload.model) workflowCliPushUniqueModelCandidate(out, seen, payload, payload.provider || "ollama");
        }
        var suggested = Array.isArray(pf && pf.suggested_models) ? pf.suggested_models : [];
        for (var j = 0; j < suggested.length; j++) {
            workflowCliPushUniqueModelCandidate(out, seen, { provider: "ollama", model: suggested[j] }, "ollama");
        }
        var oldFix = workflowCliPiFixModelFromPreflight(pf);
        if (oldFix) workflowCliPushUniqueModelCandidate(out, seen, oldFix, oldFix.provider || "ollama");
        return out;
    }

    function workflowCliPiModelCandidatesFromCatalog(data) {
        var out = [];
        var seen = {};
        var recommended = data && data.recommended_model;
        if (recommended && recommended.model) workflowCliPushUniqueModelCandidate(out, seen, recommended.model, recommended.provider || "ollama");
        if (recommended && recommended.id) workflowCliPushUniqueModelCandidate(out, seen, recommended, recommended.provider || "ollama");
        var models = Array.isArray(data && data.models) ? data.models : [];
        models
            .slice()
            .sort(function (a, b) {
                function score(model) {
                    var value = 0;
                    if (model.scope === "scoped") value += 40;
                    if (model.local) value += 30;
                    if (model.free) value += 20;
                    if (model.provider === "ollama") value += 10;
                    if (model.supports_chat === false || model.usable === false) value -= 1000;
                    return value;
                }
                return score(b) - score(a);
            })
            .forEach(function (model) {
                workflowCliPushUniqueModelCandidate(out, seen, model, "ollama");
            });
        return out;
    }

    function workflowCliMergeModelCandidates() {
        var out = [];
        var seen = {};
        Array.prototype.slice.call(arguments).forEach(function (group) {
            (group || []).forEach(function (candidate) {
                workflowCliPushUniqueModelCandidate(out, seen, candidate, candidate && candidate.provider || "ollama");
            });
        });
        return out;
    }

    function tryWorkflowCliPiModelCandidates(projectId, candidates, index, originalPf) {
        if (!candidates || index >= candidates.length) {
            throw new Error((originalPf && originalPf.user_message) || "Pi CLI is not ready. No available chat-capable Pi model could be selected automatically.");
        }
        var fix = candidates[index];
        appendWorkflowCliLine("system", "Trying Pi model " + fix.provider + "/" + fix.model + " because the selected model cannot chat.");
        return api("POST", "/projects/cli-model", {
            project_id: projectId,
            backend_id: "pi",
            provider: fix.provider || "ollama",
            model: fix.model
        }).then(function () {
            return api("GET", "/projects/" + encodeURIComponent(projectId) + "/cli/preflight?probe=true");
        }).then(function (retryPf) {
            if (!retryPf || retryPf.ok === false) {
                throw new Error((retryPf && retryPf.user_message) || "Pi CLI is not ready.");
            }
            workflowCliRememberLockedModel(projectId, fix);
            appendWorkflowCliLine("system", "Pi is now using " + (fix.provider || "ollama") + "/" + fix.model + ".");
            return loadWorkflowCliModels("pi", { force: true }).then(function () {
                var modelSel = document.getElementById("wf-cli-model-select");
                if (modelSel && fix.model) {
                    modelSel.value = fix.model;
                    refreshWorkflowCliModelCardSelection();
                    refreshWorkflowCliKeyPanel();
                }
                return retryPf;
            });
        }).catch(function (err) {
            appendWorkflowCliLine("system", "Pi model " + fix.model + " did not work: " + workflowCliErrorMessage(err, "model failed"));
            return tryWorkflowCliPiModelCandidates(projectId, candidates, index + 1, originalPf);
        });
    }

    function retryWorkflowCliPiPreflightWithSuggestedModel(projectId, pf) {
        var params = "backend_id=pi";
        if (projectId) params += "&project_id=" + encodeURIComponent(projectId);
        return api("GET", "/projects/cli-models?" + params).catch(function (err) {
            appendWorkflowCliLine("system", "Could not load Pi model catalog before auto-fix: " + workflowCliErrorMessage(err, "model catalog failed"));
            return { models: [] };
        }).then(function (catalog) {
            renderWorkflowCliModelInventory(catalog, catalog.message || "No models returned for Pi.");
            var remembered = workflowCliLockedModel(projectId);
            var candidates = workflowCliMergeModelCandidates(
                remembered ? [remembered] : [],
                workflowCliPiModelCandidatesFromPreflight(pf),
                workflowCliPiModelCandidatesFromCatalog(catalog)
            ).slice(0, 10);
            if (!candidates.length) {
                throw new Error((pf && pf.user_message) || "Pi CLI is not ready. No chat-capable model was available to try.");
            }
            return tryWorkflowCliPiModelCandidates(projectId, candidates, 0, pf);
        }).catch(function (err) {
            if (err && err.message && /No chat-capable model|No available chat-capable/.test(err.message)) throw err;
            throw err;
        });
    }

    function markWorkflowCliSessionReady() {
        var backendId = workflowCliActiveBackend();
        return loadWorkflowCliModels(backendId, { force: true }).then(function () {
            _wfCliSessionReady = true;
            setWorkflowCliSessionReady(true);
            clearWorkflowCliRecovery();
            persistWorkflowCliBoardState({ connected: true });
            setWorkflowCliStatus("connected", workflowCliReadyLabel());
        });
    }

    function verifyWorkflowCliReady(projectId, backendId) {
        backendId = backendId || "pi";
        if (backendId === "pi") {
            return api("GET", "/projects/" + encodeURIComponent(projectId) + "/cli/preflight?probe=true").then(function (pf) {
                if (!pf || pf.ok === false) {
                    return retryWorkflowCliPiPreflightWithSuggestedModel(projectId, pf).catch(function (err) {
                        var msg = (pf && pf.user_message) || workflowCliErrorMessage(err, "Pi CLI is not ready");
                        var wrapped = new Error(msg);
                        wrapped.workflowCliRecovery = workflowCliPreflightRecovery(pf || { user_message: msg, checks: [] });
                        throw wrapped;
                    });
                }
                return pf;
            });
        }
        return fetchWorkflowProjectCliBackends(projectId).then(function (data) {
            var row = workflowCliBackendRow(data.backends || [], backendId);
            if (row && !workflowCliBackendWorkflowReady(row)) {
                var err = new Error(row.health_message || row.message || row.setup_instructions || (backendId + " is not ready"));
                err.workflowCliRecovery = workflowCliBackendRecovery(row);
                throw err;
            }
            return row;
        });
    }

    function runWorkflowCliBackendSetup(projectId, backendId) {
        return Promise.resolve();
    }

    function openWorkflowCliWebSocket(projectId) {
        if (_wfCliWs && _wfCliProjectId === projectId && _wfCliWs.readyState === WebSocket.OPEN) {
            return Promise.resolve(_wfCliWs);
        }
        if (_wfCliConnectPromise && _wfCliProjectId === projectId) {
            return _wfCliConnectPromise;
        }
        if (_wfCliWs) {
            try { _wfCliWs.onclose = null; _wfCliWs.close(); } catch (e) {}
            _wfCliWs = null;
        }
        _wfCliProjectId = projectId;
        _wfCliConnectPromise = new Promise(function (resolve, reject) {
            var token = (window.DECISIONSAI_INTERNAL_API_TOKEN || "").trim();
            var wsProtocol = window.location.protocol === "https:" ? "wss:" : "ws:";
            var wsUrl = wsProtocol + "//" + window.location.host + "/api/projects/" + projectId + "/terminal/ws";
            var ctx = workflowCliAreaContext();
            var params = [];
            if (token) params.push("internal_token=" + encodeURIComponent(token));
            if (ctx && ctx.board_id) params.push("board_id=" + encodeURIComponent(ctx.board_id));
            if (ctx && ctx.workflow_id) params.push("workflow_id=" + encodeURIComponent(ctx.workflow_id));
            if (params.length) wsUrl += "?" + params.join("&");
            setWorkflowCliStatus("connecting", "Connecting");
            var ws = new WebSocket(wsUrl);
            ws.onopen = function () {
                _wfCliWs = ws;
                resolve(ws);
            };
            ws.onmessage = function (event) {
                try { handleWorkflowCliWsMessage(JSON.parse(event.data)); } catch (e) {}
            };
            ws.onerror = function () {
                setWorkflowCliStatus("error", "Connection failed");
                reject(new Error("CLI connection failed"));
            };
            ws.onclose = function () {
                if (_wfCliWs === ws) {
                    _wfCliWs = null;
                    _wfCliConnectPromise = null;
                    if (_wfCliSessionReady) {
                        flushWorkflowCliTicketTimer();
                        _wfCliSessionReady = false;
                        setWorkflowCliSessionReady(false);
                        setWorkflowCliStatus("idle", "Disconnected");
                    }
                }
            };
        }).finally(function () {
            _wfCliConnectPromise = null;
        });
        return _wfCliConnectPromise;
    }

    function workflowCliAreaContext() {
        var opt = currentWorkflowBoardOption();
        var projectId = workflowBoardProjectId();
        var detail = document.getElementById("wf-detail");
        if (!__wf.currentWorkflowId || !opt || !projectId || !detail || detail.classList.contains("hidden")) return null;
        return {
            workflow_id: parseInt(__wf.currentWorkflowId, 10) || __wf.currentWorkflowId,
            board_id: parseInt(opt.local_id || opt.id || "", 10) || _coerceWorkflowCliInt(opt.local_id || opt.id),
            project_id: projectId,
            backend_id: workflowCliActiveBackend() || "pi",
        };
    }

    function _coerceWorkflowCliInt(value) {
        var n = parseInt(value, 10);
        return Number.isFinite(n) ? n : null;
    }

    function workflowCliAreaShouldPing() {
        return !!workflowCliAreaContext() && !document.hidden;
    }

    function workflowCliSendKeepalive(present) {
        var ctx = workflowCliAreaContext();
        if (!ctx) return Promise.resolve();
        return api("POST", "/projects/" + encodeURIComponent(ctx.project_id) + "/terminal/keepalive", {
            backend_id: ctx.backend_id,
            workflow_id: ctx.workflow_id,
            board_id: ctx.board_id,
            present: present !== false,
        }).catch(function () {});
    }

    function workflowCliAreaHeartbeatTick() {
        if (!_wfCliAreaPresent || !workflowCliAreaShouldPing()) return;
        workflowCliSendKeepalive(true);
    }

    function stopWorkflowCliAreaHeartbeat() {
        if (_wfCliAreaHeartbeatTimer) {
            clearInterval(_wfCliAreaHeartbeatTimer);
            _wfCliAreaHeartbeatTimer = null;
        }
    }

    function startWorkflowCliAreaHeartbeat() {
        stopWorkflowCliAreaHeartbeat();
        if (!_wfCliAreaPresent || !workflowCliAreaShouldPing()) return;
        workflowCliSendKeepalive(true);
        _wfCliAreaHeartbeatTimer = setInterval(workflowCliAreaHeartbeatTick, WF_CLI_AREA_HEARTBEAT_MS);
    }

    function startWorkflowCliSession(options) {
        options = options || {};
        var projectId = workflowBoardProjectId();
        var backendId = workflowCliActiveBackend();
        if (!projectId) {
            snack("Link the board to a project first", "error");
            return Promise.reject(new Error("No project"));
        }
        if (_wfCliWs) {
            try { _wfCliWs.onclose = null; _wfCliWs.close(); } catch (e) {}
            _wfCliWs = null;
        }
        _wfCliConnectPromise = null;
        clearWorkflowCliTranscript();
        clearWorkflowCliRecovery();
        _wfCliSessionReady = false;
        setWorkflowCliSessionReady(false);
        resetWorkflowCliModelSelect("Connecting...");
        setWorkflowCliStatus("connecting", "Starting");
        return fetchWorkflowProjectCliBackends(projectId).then(function (data) {
            var row = workflowCliBackendRow(data.backends || [], backendId);
            if (row && !workflowCliBackendWorkflowReady(row)) {
                var err = new Error(row.health_message || row.message || row.setup_instructions || (backendId + " is not installed or configured"));
                err.workflowCliRecovery = workflowCliBackendRecovery(row);
                throw err;
            }
            return syncWorkflowCliProjectBackend(projectId, backendId);
        }).then(function () {
            return runWorkflowCliBackendSetup(projectId, backendId);
        }).then(function () {
            return openWorkflowCliWebSocket(projectId);
        }).then(function () {
            return verifyWorkflowCliReady(projectId, backendId);
        }).then(function () {
            return markWorkflowCliSessionReady();
        }).then(function () {
            return workflowCliSendKeepalive(true);
        }).catch(function (e) {
            var msg = workflowCliErrorMessage(e, "Could not start CLI");
            disconnectWorkflowCliWs();
            appendWorkflowCliLine("system", msg);
            if (e && e.workflowCliRecovery) showWorkflowCliRecovery(e.workflowCliRecovery);
            setWorkflowCliStatus("error", "Not ready");
            persistWorkflowCliBoardState({ connected: false });
            if (!options.quiet) snack(msg, "error");
            throw e;
        });
    }

    function ensureWorkflowCliSessionForArea(options) {
        options = options || {};
        if (_wfCliAreaEnsurePromise) return _wfCliAreaEnsurePromise;
        if (!workflowCliAreaShouldPing()) return Promise.resolve();
        _wfCliAreaEnsurePromise = loadWorkflowCliBackends().then(function (data) {
            return restoreWorkflowCliBoardState(data, options);
        }).then(function () {
            if (_wfCliSessionReady || _wfCliConnectPromise || (_wfCliWs && _wfCliWs.readyState === WebSocket.OPEN)) {
                return workflowCliSendKeepalive(true);
            }
            return startWorkflowCliSession({ automatic: true, quiet: true });
        }).finally(function () {
            _wfCliAreaEnsurePromise = null;
        });
        return _wfCliAreaEnsurePromise;
    }

    function setWorkflowCliAreaPresence(present, options) {
        options = options || {};
        _wfCliAreaPresent = !!present;
        if (_wfCliAreaPresent) {
            startWorkflowCliAreaHeartbeat();
            if (options.eager || workflowCliShouldWarmOnPresence()) {
                return ensureWorkflowCliSessionForArea(options || {});
            }
            return workflowCliSendKeepalive(true);
        }
        stopWorkflowCliAreaHeartbeat();
        return workflowCliSendKeepalive(false);
    }

    function ensureWorkflowCliWs(projectId) {
        if (_wfCliWs && _wfCliProjectId === projectId && _wfCliWs.readyState === WebSocket.OPEN) {
            return Promise.resolve(_wfCliWs);
        }
        return startWorkflowCliSession().then(function () {
            if (!_wfCliWs || _wfCliWs.readyState !== WebSocket.OPEN) {
                throw new Error("CLI is not connected");
            }
            return _wfCliWs;
        });
    }

    function workflowCliBackendRow(backends, backendId) {
        backends = Array.isArray(backends) ? backends : [];
        return backends.filter(function (row) { return String(row.id) === String(backendId); })[0] || null;
    }

    function syncWorkflowCliProjectBackend(projectId, backendId) {
        return api("PUT", "/projects/" + encodeURIComponent(projectId) + "/coding-backend", {
            coding_backend: backendId || "pi"
        });
    }

    function syncWorkflowCliProjectModel(projectId, backendId) {
        var modelSel = document.getElementById("wf-cli-model-select");
        var model = modelSel ? (modelSel.value || "").trim() : "";
        model = (model || "").trim();
        if (!model || model === "auto") return Promise.resolve();
        var provider = providerForCliModelBackend(backendId, selectedCliModelProvider(modelSel));
        return api("POST", "/projects/cli-model", {
            project_id: projectId,
            backend_id: backendId || "pi",
            model: model,
            provider: provider
        }).catch(function (e) {
            var msg = e.message || "Could not set CLI model";
            snack(msg, "error");
            throw e;
        });
    }

    function prepareWorkflowCliSend(projectId) {
        var backendId = workflowCliActiveBackend();
        var modelSel = document.getElementById("wf-cli-model-select");
        var model = modelSel ? (modelSel.value || "auto") : "auto";
        if (!_wfCliSessionReady) {
            return Promise.reject(new Error("The board session is still starting. Try again in a moment."));
        }
        return syncWorkflowCliProjectModel(projectId, backendId);
    }

    function sendWorkflowCliPrompt() {
        var projectId = workflowBoardProjectId();
        var input = document.getElementById("wf-cli-input");
        var modelSel = document.getElementById("wf-cli-model-select");
        var message = input ? (input.value || "").trim() : "";
        if (!projectId) {
            snack("Link the board to a project first", "error");
            return;
        }
        if (!_wfCliSessionReady) {
            snack("The board session is still starting. Try again in a moment.", "error");
            return;
        }
        if (!message) return;
        flushWorkflowCliTicketTimer();
        appendWorkflowCliLine("user", message);
        setWorkflowCliActivity("busy", "Thinking. Waiting for the CLI agent to respond.");
        if (input) input.value = "";
        var model = modelSel ? (modelSel.value || "auto") : "auto";
        var capabilities = workflowCliSelectedCapabilities();
        prepareWorkflowCliSend(projectId).then(function () {
            if (!_wfCliWs || _wfCliWs.readyState !== WebSocket.OPEN) {
                throw new Error("CLI disconnected — open the session again");
            }
            return _wfCliWs;
        }).then(function (ws) {
            startWorkflowCliTicketTimer();
            ws.send(JSON.stringify({
                type: "prompt",
                message: message,
                model: model && model !== "auto" ? model : "",
                codex_reasoning_effort: capabilities.codex_reasoning_effort || "",
                codex_service_tier: capabilities.codex_service_tier || ""
            }));
        }).catch(function (e) {
            var msg = workflowCliErrorMessage(e, "Could not send to project CLI");
            appendWorkflowCliLine("system", msg);
            setWorkflowCliStatus("error", "Not ready");
            snack(msg, "error");
        });
    }

    function setWorkflowCliBackendAndModel(backendId, model) {
        var backendSel = document.getElementById("wf-cli-backend-select");
        var modelSel = document.getElementById("wf-cli-model-select");
        if (backendSel && backendId) backendSel.value = backendId;
        if (modelSel && model) modelSel.value = model;
    }

    function openTicketInWorkflowCli(ticketId) {
        if (!ticketId) return Promise.reject(new Error("No ticket selected"));
        var ticketPromise = api("GET", "/tickets/tickets/" + encodeURIComponent(ticketId));
        var ctxPromise = api("GET", "/tickets/tickets/" + encodeURIComponent(ticketId) + "/cli-context");
        return Promise.all([ticketPromise, ctxPromise]).then(function (results) {
            var ticket = results[0] || {};
            var ctx = results[1] || {};
            bindWorkflowCliTicket(ticket);
            switchTab("cli", { persist: true });
            return loadWorkflowCliBackends().then(function () {
                setWorkflowCliBackendAndModel(ctx.backend_id || "", ctx.model || "auto");
                return ensureWorkflowCliSessionForArea({ reason: "ticket-open" });
            }).then(function () {
                bindWorkflowCliTicket(ticket);
                setWorkflowCliBackendAndModel(ctx.backend_id || "", ctx.model || "auto");
                var input = document.getElementById("wf-cli-input");
                if (input) input.value = ctx.instruction || "";
                sendWorkflowCliPrompt();
            });
        });
    }

    function loadWorkflowCliModels(backendId, options) {
        options = options || {};
        var select = document.getElementById("wf-cli-model-select");
        if (!select) return Promise.resolve();
        if (!options.force && !options.allowDisconnected && !_wfCliSessionReady) {
            resetWorkflowCliModelSelect("Choose a CLI first");
            return Promise.resolve();
        }
        var projectId = workflowBoardProjectId();
        var params = "backend_id=" + encodeURIComponent(backendId || "pi");
        if (projectId) params += "&project_id=" + encodeURIComponent(projectId);
        return api("GET", "/projects/cli-models?" + params).then(function (data) {
            populateCliModelSelect(select, data, { includeAuto: true });
            var preferredModel = String(options.preferredModel || "").trim();
            if (preferredModel) {
                var hasPreferred = Array.prototype.some.call(select.options || [], function (opt) {
                    return String(opt.value || "").trim() === preferredModel;
                });
                if (hasPreferred) select.value = preferredModel;
            }
            renderWorkflowCliModelInventory(data, data.message || "No models returned for this CLI.");
            syncWorkflowCliCapabilityControls(_wfCliInventoryById[select.value || ""] || null);
            if (!data.models || !data.models.length) {
                if (data.message) appendWorkflowCliLine("system", data.message);
            }
            select.disabled = !_wfCliSessionReady && !options.keepEnabled;
            refreshWorkflowCliKeyPanel();
            refreshWorkflowCliModelCardSelection();
            persistWorkflowCliBoardState({ backend_id: backendId || "pi", model: select.value || "" });
        }).catch(function (e) {
            select.innerHTML = "";
            var opt = document.createElement("option");
            opt.value = "auto";
            opt.textContent = "Auto";
            select.appendChild(opt);
            select.value = "auto";
            select.disabled = !_wfCliSessionReady && !options.keepEnabled;
            renderWorkflowCliModelInventory({ models: [] }, "Could not load models; using Auto.");
            syncWorkflowCliCapabilityControls(null);
            if (!options.quiet) appendWorkflowCliLine("system", (e && e.message) || "Could not load models; using Auto.");
            refreshWorkflowCliKeyPanel();
        });
    }

    function loadWorkflowCliBackends() {
        var projectId = workflowBoardProjectId();
        var select = document.getElementById("wf-cli-backend-select");
        var backendTrigger = document.getElementById("wf-cli-backend-trigger");
        var backendTriggerName = document.getElementById("wf-cli-backend-trigger-name");
        var backendTriggerDot = document.getElementById("wf-cli-backend-trigger-dot");
        if (!projectId) {
            if (select) select.disabled = true;
            if (backendTrigger) backendTrigger.disabled = true;
            disconnectWorkflowCliWs();
            resetWorkflowCliModelSelect("Choose a CLI first");
            return Promise.resolve();
        }
        if (_wfCliProjectId && _wfCliProjectId !== projectId) disconnectWorkflowCliWs();
        if (backendTriggerName) backendTriggerName.textContent = "Connecting...";
        if (backendTriggerDot) {
            backendTriggerDot.className = "wf-cli-backend-dot";
            backendTriggerDot.classList.add("is-missing");
        }
        return fetchWorkflowProjectCliBackends(projectId).then(function (data) {
            var backends = data.backends || [];
            var cliBackends = workflowCliTabBackends(backends);
            var saved = workflowCliStoredState();
            var currentSelection = select && select.value ? select.value : "";
            var preferred = saved.backend_id || currentSelection || data.active_backend || "pi";
            var active = workflowCliResolveActiveBackend(backends, preferred);
            if (select) {
                select.innerHTML = cliBackends.map(function (b) {
                    return '<option value="' + esc(b.id) + '" data-supports-rpc="' + (b.supports_rpc ? "true" : "false") + '" data-ready="' + (workflowCliBackendWorkflowReady(b) ? "true" : "false") + '">' + esc(workflowCliBackendDisplayName(b)) + "</option>";
                }).join("");
                if (!cliBackends.length) {
                    select.innerHTML = '<option value="pi" data-supports-rpc="true">Pi</option>';
                }
                select.value = active;
                select.disabled = false;
            }
            renderWorkflowCliBackendMenu(cliBackends.length ? cliBackends : backends, active);
            var activeRow = workflowCliBackendRow(cliBackends.length ? cliBackends : backends, active);
            if (!_wfCliSessionReady) {
                setWorkflowCliSessionReady(false);
                setWorkflowCliStatus("idle", "Not connected");
                setWorkflowCliBackendSetupStatus(activeRow);
            }
            refreshWorkflowCliKeyPanel();
            persistWorkflowCliBoardState({ backend_id: active });
            return data;
        });
    }

    function restoreWorkflowCliBoardState(backendsData, options) {
        options = options || {};
        var projectId = workflowBoardProjectId();
        var backendSel = document.getElementById("wf-cli-backend-select");
        if (!projectId || !backendSel) return Promise.resolve();
        var saved = workflowCliStoredState();
        var backendId = String(saved.backend_id || backendSel.value || "pi").trim() || "pi";
        return fetchWorkflowCliTerminalState(projectId).then(function (terminalState) {
            var liveBackendId = String(terminalState && terminalState.backend_id || "").trim();
            var shouldReattach = !!(terminalState && (terminalState.connected || terminalState.alive));
            if (liveBackendId) backendId = liveBackendId;
            backendSel.value = backendId;
            renderWorkflowCliBackendMenu(_wfCliBackendRows, backendId);
            return loadWorkflowCliModels(backendId, {
                allowDisconnected: true,
                preferredModel: saved.model || "",
                quiet: true
            }).then(function () {
                if (!shouldReattach) return;
                if (liveBackendId && liveBackendId !== backendId) return;
                appendWorkflowCliLine("system", "Reattached to the saved workflow CLI session.");
                return openWorkflowCliWebSocket(projectId).then(function () {
                    return markWorkflowCliSessionReady();
                }).catch(function (e) {
                    appendWorkflowCliLine("system", workflowCliErrorMessage(e, "Could not reattach CLI session"));
                    persistWorkflowCliBoardState({ connected: false });
                });
            }).finally(function () {
                persistWorkflowCliBoardState({ connected: shouldReattach });
            });
        }).then(function () {
            return;
        });
    }

    function refreshWorkflowCliTab() {
        syncWorkflowCliLayoutHeight();
        return loadWorkflowCliBackends().then(function (data) {
            syncWorkflowCliLayoutHeight();
            return restoreWorkflowCliBoardState(data).then(function () {
                return data;
            });
        });
    }

    function syncWorkflowCliLayoutHeight() {
        var tab = document.getElementById("wf-tab-cli");
        var panel = document.getElementById("wf-cli-panel");
        var workspace = panel ? panel.querySelector(".wf-cli-workspace") : null;
        if (!tab || !panel || !workspace || tab.hidden || tab.classList.contains("hidden")) return;
        var tabRect = tab.getBoundingClientRect();
        var container = document.getElementById("wf-detail-panel") || document.getElementById("wf-detail-tab-scroll") || tab.parentElement;
        var containerRect = container ? container.getBoundingClientRect() : null;
        var bottom = containerRect ? containerRect.bottom : window.innerHeight;
        var available = Math.floor(bottom - tabRect.top - 18);
        if (!Number.isFinite(available) || available < 220) available = 360;
        panel.style.height = available + "px";
        workspace.style.minHeight = "0";
    }

    function workflowCliNormalizeKeyTarget(id) {
        id = String(id || "").trim().toLowerCase();
        if (id === "openai") return "codex";
        if (id === "google gemini") return "gemini";
        if (id === "kilo") return "kilocode";
        if (id === "ollama" || id === "local" || id === "pi") return "pi";
        return id;
    }

    function workflowCliKeyTargetId() {
        var backend = workflowCliNormalizeKeyTarget(workflowCliActiveBackend());
        var modelSel = document.getElementById("wf-cli-model-select");
        var provider = workflowCliNormalizeKeyTarget(selectedCliModelProvider(modelSel));
        if ((backend === "pi" || backend === "opencode") && provider && provider !== "opencode") {
            return provider;
        }
        return backend || "pi";
    }

    function workflowCliKeyPanelElements() {
        return {
            panel: document.getElementById("wf-cli-key-modal"),
            title: document.getElementById("wf-cli-key-title"),
            status: document.getElementById("wf-cli-key-status"),
            copy: document.getElementById("wf-cli-key-copy"),
            input: document.getElementById("wf-cli-key-input"),
            save: document.getElementById("wf-cli-key-save"),
            toggle: document.getElementById("wf-cli-key-toggle")
        };
    }

    function setWorkflowCliKeyPanelOpen(open) {
        var els = workflowCliKeyPanelElements();
        if (!els.panel) return;
        els.panel.classList.toggle("is-open", !!open);
        els.panel.hidden = !open;
        if (open) refreshWorkflowCliKeyPanel();
    }

    function openWorkflowCliKeyModal() {
        setWorkflowCliKeyPanelOpen(true);
    }

    function closeWorkflowCliKeyModal() {
        setWorkflowCliKeyPanelOpen(false);
    }

    function refreshWorkflowCliKeyPanel() {
        var els = workflowCliKeyPanelElements();
        if (!els.panel) return Promise.resolve();
        var target = workflowCliKeyTargetId();
        if (els.toggle) els.toggle.hidden = true;
        if (els.title) els.title.textContent = "Loading key target...";
        if (els.status) els.status.textContent = target;
        if (els.copy) els.copy.textContent = "Save a credential or endpoint for the selected CLI or routed provider.";
        if (els.input) {
            els.input.value = "";
            els.input.placeholder = "Paste replacement credential or endpoint";
            els.input.hidden = false;
            els.input.disabled = false;
        }
        if (els.save) {
            els.save.hidden = false;
            els.save.disabled = false;
            els.save.textContent = "Save & reconnect";
            els.save.dataset.mode = "save";
        }
        return api("GET", "/projects/cli-setup?backend_id=" + encodeURIComponent(target)).then(function (data) {
            var rows = Array.isArray(data && data.clis) ? data.clis : [];
            var row = rows.filter(function (item) { return String(item.id) === String(target); })[0];
            if (!row) {
                if (els.title) els.title.textContent = "No key target";
                if (els.status) els.status.textContent = "This CLI or provider handles auth elsewhere, so there is nothing swappable here.";
                if (els.copy) els.copy.textContent = "This backend does not expose a configurable credential in the workflow CLI.";
                if (els.input) {
                    els.input.disabled = true;
                    els.input.hidden = true;
                }
                if (els.save) els.save.hidden = true;
                return;
            }
            if (els.toggle) els.toggle.hidden = false;
            if (els.title) els.title.textContent = row.name || target;
            var hasOptionalCliAuth = !!row.credential_optional && workflowCliBackendWorkflowReady(row);
            var hasExistingSecret = !!row.key_set;
            var hasExistingAuth = hasExistingSecret || hasOptionalCliAuth;
            if (els.status) {
                var authStatus = "";
                if (hasExistingSecret) {
                    authStatus = "Saved credential: " + (row.masked || "saved");
                } else if (hasOptionalCliAuth) {
                    authStatus = "CLI auth already available";
                } else if (row.credential_optional) {
                    authStatus = "No saved API key";
                } else {
                    authStatus = "No saved credential";
                }
                els.status.textContent = authStatus + (row.credential_label ? " " + row.credential_label : "");
            }
            if (els.copy) {
                els.copy.textContent = hasExistingAuth
                    ? ((row.notes || "This CLI is already authenticated.") + " No new key is needed unless you want to replace or add an override.")
                    : (row.notes || "Save a credential or endpoint for this CLI.");
            }
            if (els.input) {
                els.input.disabled = hasExistingAuth;
                els.input.hidden = hasExistingAuth;
                els.input.placeholder = row.input_placeholder || (row.credential_type === "url" ? "http://localhost:11434/" : "Paste replacement credential");
            }
            if (els.save) {
                els.save.dataset.target = target;
                els.save.dataset.mode = hasExistingAuth ? "reveal" : "save";
                els.save.disabled = false;
                els.save.hidden = false;
                els.save.textContent = hasExistingAuth
                    ? (hasExistingSecret ? "Replace saved key" : "Add API key override")
                    : "Save & reconnect";
            }
        }).catch(function (e) {
            if (els.toggle) els.toggle.hidden = true;
            if (els.title) els.title.textContent = "Key setup unavailable";
            if (els.status) els.status.textContent = workflowCliErrorMessage(e, "Could not load CLI key setup.");
            if (els.copy) els.copy.textContent = "The workflow CLI could not load setup details for this backend right now.";
            if (els.input) {
                els.input.disabled = true;
                els.input.hidden = true;
            }
            if (els.save) els.save.hidden = true;
        });
    }

    function saveWorkflowCliKeyAndReconnect() {
        var els = workflowCliKeyPanelElements();
        var target = workflowCliKeyTargetId();
        if (els.save && els.save.dataset.mode === "reveal") {
            if (els.input) {
                els.input.hidden = false;
                els.input.disabled = false;
                els.input.focus();
            }
            if (els.copy) {
                els.copy.textContent = "Paste the replacement credential you want DecisionsAI to save for this CLI.";
            }
            if (els.save) {
                els.save.dataset.mode = "save";
                els.save.textContent = "Save & reconnect";
            }
            return;
        }
        var value = els.input ? (els.input.value || "").trim() : "";
        if (!value) {
            snack("Paste the replacement key or endpoint first", "error");
            return;
        }
        if (els.save) els.save.disabled = true;
        api("POST", "/projects/cli-setup", {
            id: target,
            enabled: true,
            value: value
        }).then(function () {
            snack("Saved " + target + " credential", "success");
            if (els.input) els.input.value = "";
            disconnectWorkflowCliWs();
            return loadWorkflowCliBackends();
        }).then(function () {
            return loadWorkflowCliModels(workflowCliActiveBackend(), { force: true });
        }).then(function () {
            closeWorkflowCliKeyModal();
            return startWorkflowCliSession();
        }).catch(function (e) {
            var msg = workflowCliErrorMessage(e, "Could not save CLI credential");
            appendWorkflowCliLine("system", msg);
            snack(msg, "error");
        }).finally(function () {
            if (els.save) els.save.disabled = false;
            refreshWorkflowCliKeyPanel();
        });
    }

    function closeWorkflowCliModelContextMenu() {
        var menu = document.getElementById("wf-cli-model-context-menu");
        if (!menu) return;
        menu.classList.remove("is-open");
        menu.style.left = "";
        menu.style.top = "";
        _wfCliModelContextTargetId = "";
    }

    function openWorkflowCliModelContextMenu(evt, modelId) {
        var menu = document.getElementById("wf-cli-model-context-menu");
        if (!menu || !modelId) return;
        evt.preventDefault();
        _wfCliModelContextTargetId = modelId;
        menu.innerHTML = '' +
            '<button type="button" class="wf-cli-model-context-item" data-wf-cli-model-action="select" role="menuitem">Select model</button>' +
            '<button type="button" class="wf-cli-model-context-item" data-wf-cli-model-action="add" role="menuitem">Add to chosen models</button>';
        menu.style.left = Math.max(12, Math.min(window.innerWidth - 220, evt.clientX || 12)) + "px";
        menu.style.top = Math.max(12, Math.min(window.innerHeight - 120, evt.clientY || 12)) + "px";
        menu.classList.add("is-open");
    }

    function bindWorkflowCliTabControls() {
        bindWorkflowCliRecoveryPanel();
        var backendSel = document.getElementById("wf-cli-backend-select");
        var backendTrigger = document.getElementById("wf-cli-backend-trigger");
        var backendMenu = document.getElementById("wf-cli-backend-menu");
        if (backendSel && backendSel.dataset.bound !== "1") {
            backendSel.dataset.bound = "1";
            backendSel.addEventListener("change", function () {
                setWorkflowCliBackendMenuOpen(false);
                disconnectWorkflowCliWs();
                var projectId = workflowBoardProjectId();
                var backend = backendSel.value || "pi";
                persistWorkflowCliBoardState({ backend_id: backend });
                if (!projectId) return;
                fetchWorkflowProjectCliBackends(projectId).then(function (data) {
                    var cliBackends = workflowCliTabBackends(data.backends || []);
                    var row = workflowCliBackendRow(cliBackends.length ? cliBackends : (data.backends || []), backend);
                    setWorkflowCliBackendSetupStatus(row);
                    renderWorkflowCliBackendMenu(cliBackends.length ? cliBackends : (data.backends || []), backend);
                    refreshWorkflowCliKeyPanel();
                    return loadWorkflowCliModels(backend, { allowDisconnected: true, quiet: true });
                }).then(function () {
                    if (_wfCliAreaPresent) return ensureWorkflowCliSessionForArea({ reason: "backend-change" });
                });
            });
        }
        if (backendTrigger && backendTrigger.dataset.bound !== "1") {
            backendTrigger.dataset.bound = "1";
            backendTrigger.addEventListener("click", function () {
                if (backendTrigger.disabled) return;
                setWorkflowCliBackendMenuOpen(!(backendMenu && backendMenu.classList.contains("is-open")));
            });
        }
        if (backendMenu && backendMenu.dataset.bound !== "1") {
            backendMenu.dataset.bound = "1";
            backendMenu.addEventListener("click", function (evt) {
                var btn = evt.target.closest("[data-wf-cli-backend-option]");
                if (!btn || !backendSel) return;
                backendSel.value = btn.getAttribute("data-wf-cli-backend-option") || "pi";
                backendSel.dispatchEvent(new Event("change", { bubbles: true }));
            });
        }
        var keyToggle = document.getElementById("wf-cli-key-toggle");
        if (keyToggle && keyToggle.dataset.bound !== "1") {
            keyToggle.dataset.bound = "1";
            keyToggle.addEventListener("click", function () {
                openWorkflowCliKeyModal();
            });
        }
        var keySave = document.getElementById("wf-cli-key-save");
        if (keySave && keySave.dataset.bound !== "1") {
            keySave.dataset.bound = "1";
            keySave.addEventListener("click", saveWorkflowCliKeyAndReconnect);
        }
        var keyClose = document.getElementById("wf-cli-key-close");
        if (keyClose && keyClose.dataset.bound !== "1") {
            keyClose.dataset.bound = "1";
            keyClose.addEventListener("click", closeWorkflowCliKeyModal);
        }
        var keyCancel = document.getElementById("wf-cli-key-cancel");
        if (keyCancel && keyCancel.dataset.bound !== "1") {
            keyCancel.dataset.bound = "1";
            keyCancel.addEventListener("click", closeWorkflowCliKeyModal);
        }
        var keyModal = document.getElementById("wf-cli-key-modal");
        if (keyModal && keyModal.dataset.bound !== "1") {
            keyModal.dataset.bound = "1";
            keyModal.addEventListener("click", function (evt) {
                if (evt.target === keyModal) closeWorkflowCliKeyModal();
            });
        }
        var modelList = document.getElementById("wf-cli-model-list");
        if (modelList && modelList.dataset.bound !== "1") {
            modelList.dataset.bound = "1";
            modelList.addEventListener("click", function (evt) {
                var addBtn = evt.target.closest("[data-wf-cli-model-add]");
                if (addBtn) {
                    evt.preventDefault();
                    evt.stopPropagation();
                    var addId = String(addBtn.getAttribute("data-wf-cli-model-add") || "");
                    var model = _wfCliInventoryById[addId];
                    if (model) workflowCliAddChosenModel(model);
                    return;
                }
                var item = evt.target.closest(".wf-cli-model-row");
                if (!item || item.classList.contains("is-disabled")) return;
                var modelId = item.dataset.modelId || "";
                if (!modelId) return;
                workflowCliApplyModelSelection(modelId);
            });
            modelList.addEventListener("keydown", function (evt) {
                if (evt.key !== "Enter" && evt.key !== " ") return;
                var item = evt.target.closest(".wf-cli-model-row");
                if (!item || item.classList.contains("is-disabled")) return;
                evt.preventDefault();
                item.click();
            });
            modelList.addEventListener("dblclick", function (evt) {
                var item = evt.target.closest(".wf-cli-model-row");
                if (!item || item.classList.contains("is-disabled")) return;
                evt.preventDefault();
                workflowCliApplyModelSelection(String(item.dataset.modelId || ""));
            });
            modelList.addEventListener("contextmenu", function (evt) {
                var item = evt.target.closest(".wf-cli-model-row");
                if (!item || item.classList.contains("is-disabled")) return;
                openWorkflowCliModelContextMenu(evt, String(item.dataset.modelId || ""));
            });
            modelList.addEventListener("dragstart", function (evt) {
                var item = evt.target.closest(".wf-cli-model-row");
                if (!item || item.classList.contains("is-disabled")) return;
                _wfCliDraggedModelId = String(item.dataset.modelId || "");
                _wfCliDraggedChosenIndex = -1;
                item.classList.add("is-dragging");
                if (evt.dataTransfer) {
                    evt.dataTransfer.effectAllowed = "copyMove";
                    evt.dataTransfer.setData("text/plain", _wfCliDraggedModelId);
                    evt.dataTransfer.setData("application/x-wf-cli-model", _wfCliDraggedModelId);
                }
            });
            modelList.addEventListener("dragend", function (evt) {
                var item = evt.target.closest(".wf-cli-model-row");
                if (item) item.classList.remove("is-dragging");
                _wfCliDraggedModelId = "";
            });
        }
        var chosenList = document.getElementById("wf-cli-chosen-list");
        if (chosenList && chosenList.dataset.bound !== "1") {
            chosenList.dataset.bound = "1";
            chosenList.addEventListener("click", function (evt) {
                var removeBtn = evt.target.closest("[data-wf-cli-chosen-remove]");
                if (!removeBtn) return;
                workflowCliRemoveChosenModel(removeBtn.getAttribute("data-wf-cli-chosen-remove"));
            });
            chosenList.addEventListener("dragover", function (evt) {
                var dropzone = evt.target.closest("#wf-cli-chosen-dropzone");
                if (_wfCliDraggedModelId) {
                    evt.preventDefault();
                    if (evt.dataTransfer) evt.dataTransfer.dropEffect = "copy";
                }
                chosenList.querySelectorAll(".is-over").forEach(function (el) { el.classList.remove("is-over"); });
                if (dropzone) dropzone.classList.add("is-over");
            });
            chosenList.addEventListener("dragleave", function (evt) {
                var dropzone = evt.target.closest("#wf-cli-chosen-dropzone");
                if (dropzone) dropzone.classList.remove("is-over");
            });
            chosenList.addEventListener("drop", function (evt) {
                if (!_wfCliDraggedModelId) return;
                evt.preventDefault();
                chosenList.querySelectorAll(".is-over").forEach(function (el) { el.classList.remove("is-over"); });
                var model = _wfCliInventoryById[_wfCliDraggedModelId];
                if (model) workflowCliAddChosenModel(model);
                _wfCliDraggedModelId = "";
            });
            chosenList.addEventListener("dragend", function () {
                chosenList.querySelectorAll(".is-over").forEach(function (el) { el.classList.remove("is-over"); });
                _wfCliDraggedModelId = "";
            });
        }
        var sendBtn = document.getElementById("wf-cli-send");
        var input = document.getElementById("wf-cli-input");
        if (sendBtn && sendBtn.dataset.bound !== "1") {
            sendBtn.dataset.bound = "1";
            sendBtn.addEventListener("click", sendWorkflowCliPrompt);
        }
        if (input && input.dataset.bound !== "1") {
            input.dataset.bound = "1";
            input.addEventListener("keydown", function (evt) {
                if (evt.key === "Enter") {
                    evt.preventDefault();
                    sendWorkflowCliPrompt();
                }
            });
        }
        var modelSel = document.getElementById("wf-cli-model-select");
        if (modelSel && modelSel.dataset.bound !== "1") {
            modelSel.dataset.bound = "1";
            modelSel.addEventListener("change", function () {
                syncWorkflowCliCapabilityControls(_wfCliInventoryById[modelSel.value || ""] || null);
                refreshWorkflowCliModelCardSelection();
                refreshWorkflowCliKeyPanel();
                var projectId = workflowBoardProjectId();
                if (workflowCliActiveBackend() === "pi") {
                    if (modelSel.value && modelSel.value !== "auto") {
                        workflowCliRememberLockedModel(projectId, {
                            provider: selectedCliModelProvider(modelSel) || "ollama",
                            model: modelSel.value
                        });
                    } else {
                        workflowCliForgetLockedModel(projectId);
                    }
                }
                persistWorkflowCliBoardState({ model: modelSel.value || "" });
                if (!_wfCliSessionReady) return;
                if (!projectId) return;
                syncWorkflowCliProjectModel(
                    projectId,
                    workflowCliActiveBackend(),
                    modelSel.value || "auto"
                ).catch(function () {});
                return;
            });
        }
        ["wf-cli-capability-level", "wf-cli-capability-speed", "wf-cli-capability-variant"].forEach(function (id) {
            var field = document.getElementById(id);
            if (!field || field.dataset.bound === "1") return;
            field.dataset.bound = "1";
            field.addEventListener("change", function () {
                var capabilities = workflowCliSelectedCapabilities();
                persistWorkflowCliBoardState({
                    codex_reasoning_effort: capabilities.codex_reasoning_effort,
                    codex_service_tier: capabilities.codex_service_tier
                });
            });
        });
        if (!document.documentElement.dataset.wfCliGlobalBound) {
            document.documentElement.dataset.wfCliGlobalBound = "1";
            document.addEventListener("click", function (evt) {
                var liveMenu = document.getElementById("wf-cli-backend-menu");
                var liveTrigger = document.getElementById("wf-cli-backend-trigger");
                if (liveMenu && liveMenu.classList.contains("is-open")) {
                    if (!(liveMenu.contains(evt.target) || (liveTrigger && liveTrigger.contains(evt.target)))) {
                        setWorkflowCliBackendMenuOpen(false);
                    }
                }
                var menu = document.getElementById("wf-cli-model-context-menu");
                if (menu && menu.classList.contains("is-open") && !menu.contains(evt.target)) {
                    closeWorkflowCliModelContextMenu();
                }
            });
            document.addEventListener("keydown", function (evt) {
                if (evt.key === "Escape") {
                    setWorkflowCliBackendMenuOpen(false);
                    closeWorkflowCliModelContextMenu();
                    closeWorkflowCliKeyModal();
                }
            });
        }
        var contextMenu = document.getElementById("wf-cli-model-context-menu");
        if (contextMenu && contextMenu.dataset.bound !== "1") {
            contextMenu.dataset.bound = "1";
            contextMenu.addEventListener("click", function (evt) {
                var action = evt.target.closest("[data-wf-cli-model-action]");
                if (!action) return;
                var model = _wfCliInventoryById[_wfCliModelContextTargetId] || null;
                if (!model) return;
                if (action.getAttribute("data-wf-cli-model-action") === "add") {
                    workflowCliAddChosenModel(model);
                } else {
                    workflowCliApplyModelSelection(_wfCliModelContextTargetId);
                }
                closeWorkflowCliModelContextMenu();
            });
        }
    }

    function ensureGlobalConfigExecutionRoutesShell() {
        var modal = document.getElementById("sr-llm-modal");
        if (!modal) return;
        var routesRoot = document.getElementById("wf-global-exec-routes");
        if (routesRoot && !routesRoot.dataset.initialized) {
            routesRoot.innerHTML = workflowExecRouteHtml("wf-global-exec");
            routesRoot.dataset.initialized = "1";
            bindWorkflowExecRoutingControls(modal);
        }
    }

    function refreshWorkflowGlobalExecutionPanel() {
        var modal = document.getElementById("sr-llm-modal");
        if (!modal) return Promise.resolve();
        ensureGlobalConfigExecutionRoutesShell();
        var projectId = workflowBoardProjectId();
        return Promise.all([
            api("GET", "/workflows/orchestrator-setup").catch(function () { return {}; }),
            api("GET", "/llms").catch(function () { return {}; }),
            fetchWorkflowProjectCliBackends(projectId)
        ]).then(function (results) {
            var setup = results[0] || {};
            var projectBackends = results[2] || {};
            var backendRows = Array.isArray(projectBackends.backends) ? projectBackends.backends : [];
            if (!backendRows.length && setup.backends && Array.isArray(setup.backends.backends)) {
                backendRows = setup.backends.backends;
            }
            updateWorkflowExecBackendSelects(modal, backendRows);
            return populateWorkflowExecRouting(setup, results[1] || {}, modal).then(function () {
                clearWorkflowExecutorInstallCallout();
                _wfExecutorInstallContext.optionalBackends = setup.optional_backends || {};
                return refreshWorkflowConfigExecutorPills(modal);
            });
        }).catch(function () {
            populateWorkflowExecRouting({}, {}, modal);
            clearWorkflowExecutorInstallCallout();
            return refreshWorkflowConfigExecutorPills(modal);
        });
    }

    window.ensureGlobalConfigExecutionRoutesShell = ensureGlobalConfigExecutionRoutesShell;

    function saveWorkflowGlobalExecutionRouting() {
        var modal = document.getElementById("sr-llm-modal");
        if (!modal) return Promise.resolve();
        return saveWorkflowExecRouting(modal);
    }

    window.refreshWorkflowGlobalExecutionPanel = refreshWorkflowGlobalExecutionPanel;
    window.saveWorkflowGlobalExecutionRouting = saveWorkflowGlobalExecutionRouting;

    function syncWorkflowConfigTabBodies() {
        var needsWorkflow = !__wf.currentWorkflowId;
        document.querySelectorAll(".wf-config-needs-workflow-hint").forEach(function (el) {
            el.classList.toggle("hidden", !needsWorkflow);
        });
        document.querySelectorAll(".wf-config-tab-body").forEach(function (el) {
            el.classList.toggle("hidden", needsWorkflow);
        });
    }

    function refreshWorkflowCliTabIfVisible() {
        var cliTab = document.getElementById("wf-tab-cli");
        if (cliTab && !cliTab.classList.contains("hidden")) refreshWorkflowCliTab();
    }

    function syncWorkflowCliAreaPresence(options) {
        var shouldBePresent = workflowCliAreaShouldPing();
        return setWorkflowCliAreaPresence(shouldBePresent, options || {});
    }

    return {
        bindWorkflowCliTabControls: bindWorkflowCliTabControls,
        disconnectWorkflowCliWs: disconnectWorkflowCliWs,
        ensureGlobalConfigExecutionRoutesShell: ensureGlobalConfigExecutionRoutesShell,
        openTicketInWorkflowCli: openTicketInWorkflowCli,
        refreshWorkflowCliTab: refreshWorkflowCliTab,
        refreshWorkflowCliTabIfVisible: refreshWorkflowCliTabIfVisible,
        refreshWorkflowConfigExecutorPills: refreshWorkflowConfigExecutorPills,
        refreshWorkflowGlobalExecutionPanel: refreshWorkflowGlobalExecutionPanel,
        renderWorkflowCliChosenModels: renderWorkflowCliChosenModels,
        setWorkflowCliAreaPresence: setWorkflowCliAreaPresence,
        syncWorkflowCliAreaPresence: syncWorkflowCliAreaPresence,
        syncWorkflowCliLayoutHeight: syncWorkflowCliLayoutHeight,
        syncWorkflowConfigTabBodies: syncWorkflowConfigTabBodies,
        workflowActiveDetailTab: workflowActiveDetailTab,
        workflowBoardProjectId: workflowBoardProjectId,
        workflowCliActiveBackend: workflowCliActiveBackend,
        workflowCliAreaContext: workflowCliAreaContext,
        workflowCliBackendWorkflowReady: workflowCliBackendWorkflowReady,
        workflowCliChosenModelKey: workflowCliChosenModelKey,
        workflowCliNormalizeChosenModels: workflowCliNormalizeChosenModels
    };
    }

    window.DecisionsWorkflowCliPanel = { create: create };
})();
