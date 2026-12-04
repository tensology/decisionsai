/**
 * Loop Step Editor Modal & Loop Presets (extracted from workflows.js).
 */
(function () {
    function create(__wf) {
    var workflowLoopSkillsCatalog = null;
    var workflowLoopSkillsCatalogLoading = null;
    var workflowLoopStepContentTab = "instruction";
    var workflowLoopStepModalBound = false;
    var workflowLoopStepModalState = null;

    function api() { return __wf.api.apply(null, arguments); }
    function confirmDeleteStep() { return __wf.confirmDeleteStep.apply(null, arguments); }
    function esc() { return __wf.esc.apply(null, arguments); }
    function loadDetail() { return __wf.loadDetail.apply(null, arguments); }
    function normalizeStepConfig() { return __wf.normalizeStepConfig.apply(null, arguments); }
    function normalizedRunSettings() { return __wf.normalizedRunSettings.apply(null, arguments); }
    function showConfirmModal() { return __wf.showConfirmModal.apply(null, arguments); }
    function showInputModal() { return __wf.showInputModal.apply(null, arguments); }
    function snack() { return __wf.snack.apply(null, arguments); }
    function switchTab() { return __wf.switchTab.apply(null, arguments); }
    function workflowCliChosenModelKey() { return __wf.workflowCliChosenModelKey.apply(null, arguments); }
    function workflowCliNormalizeChosenModels() { return __wf.workflowCliNormalizeChosenModels.apply(null, arguments); }
    function workflowErrorText() { return __wf.workflowErrorText.apply(null, arguments); }

    function isLoopStepModalOpen() {
        var modal = document.getElementById("wf-loop-step-modal");
        return !!(modal && !modal.classList.contains("hidden"));
    }

    function isStepEditorInteractionActive() {
        if (!isLoopStepModalOpen()) return false;
        var active = document.activeElement;
        if (!active) return false;
        var modal = document.getElementById("wf-loop-step-modal");
        return !!(modal && modal.contains(active));
    }

    function syncLoopStepSelectionUi() {
        document.querySelectorAll(".wf-loop-ring-node").forEach(function (node) {
            var selected = __wf.expandedStepId && String(node.dataset.stepId) === String(__wf.expandedStepId);
            node.classList.toggle("is-selected", !!selected);
        });
        document.querySelectorAll(".wf-loop-list-row").forEach(function (row) {
            var selected = __wf.expandedStepId && String(row.dataset.stepId) === String(__wf.expandedStepId);
            row.classList.toggle("border-[#f97316]/60", !!selected);
            row.classList.toggle("bg-[#f97316]/8", !!selected);
            row.classList.toggle("border-white/15", !selected);
            row.classList.toggle("bg-[#152054]/35", !selected);
        });
    }

    function closeLoopStepModal(options) {
        options = options || {};
        var modal = document.getElementById("wf-loop-step-modal");
        if (modal) modal.classList.add("hidden");
        workflowLoopStepModalState = null;
        if (!options.keepSelection) {
            __wf.expandedStepId = null;
            if (__wf.currentWorkflow) syncLoopStepSelectionUi();
        }
    }

    function loopStepToolOptionById(toolId) {
        return __wf.LOOP_STEP_TOOL_OPTIONS.filter(function (opt) {
            return opt.id === String(toolId || "");
        })[0] || null;
    }

    function normalizeWorkflowToolId(toolId) {
        var t = String(toolId || "").trim().toLowerCase();
        var aliases = {
            browser: "browser_use",
            project_cli: "cli",
            ide: "cli",
            cursor: "cli",
            codex: "cli",
            sidecar: "computer_use",
            vision: "computer_use",
            workflow_agent: "agent",
            orchestrator: "agent",
            other: "agent",
            command: "shell",
            terminal: "shell",
            script: "python",
            python_script: "python",
            request: "http",
            recording: "macro"
        };
        if (loopStepToolOptionById(t)) return t;
        return aliases[t] || "";
    }

    function normalizeWorkflowToolList(tools) {
        var out = [];
        if (!Array.isArray(tools)) return out;
        tools.forEach(function (tool) {
            var normalized = normalizeWorkflowToolId(tool);
            if (normalized && out.indexOf(normalized) < 0) out.push(normalized);
        });
        return out;
    }

    function toolsForLoopStepAction(action) {
        action = String(action || "").trim();
        if (action === "agent_instruction") return ["agent"];
        if (action === "computer_use") return ["computer_use"];
        if (action === "playwright") return ["playwright", "browser_use"];
        if (action === "browser_use") return ["browser_use"];
        if (action === "send_to_project_cli") return ["cli"];
        if (action === "execute_code") return ["python"];
        if (action === "run_command") return ["shell"];
        if (action === "http_request") return ["http"];
        if (action === "play_recording") return ["macro"];
        if (action === "ytdlp") return ["ytdlp", "cli"];
        return [];
    }

    function loopStepToolsFromStep(step) {
        var cfg = normalizeStepConfig(step || {});
        if (Array.isArray(cfg.tools) && cfg.tools.length) {
            return normalizeWorkflowToolList(cfg.tools);
        }
        var action = (step && step.action_type) || "";
        return toolsForLoopStepAction(action);
    }

    function loopStepToolIconsTitle(step) {
        return loopStepToolsFromStep(step || {}).map(function (toolId) {
            var opt = loopStepToolOptionById(toolId);
            return opt ? opt.label : toolId;
        }).join(", ");
    }

    function loopStepToolIconsHtml(step, iconsClass) {
        var tools = loopStepToolsFromStep(step || {});
        if (!tools.length) return "";
        iconsClass = iconsClass || "wf-loop-ring-node-tool-icons";
        var icons = tools.map(function (toolId) {
            var opt = loopStepToolOptionById(toolId);
            if (!opt || !opt.emoji) return "";
            return '<span class="wf-loop-step-tool-icon" aria-hidden="true">' + opt.emoji + "</span>";
        }).join("");
        if (!icons) return "";
        return '<span class="' + iconsClass + '" title="' + esc(loopStepToolIconsTitle(step)) + '">' + icons + "</span>";
    }

    function deriveLoopStepActionType(tools) {
        tools = Array.isArray(tools) ? tools : [];
        if (tools.indexOf("computer_use") >= 0) return "computer_use";
        if (tools.indexOf("playwright") >= 0) return "playwright";
        if (tools.indexOf("browser_use") >= 0) return "browser_use";
        if (tools.indexOf("cli") >= 0) return "send_to_project_cli";
        if (tools.indexOf("python") >= 0) return "execute_code";
        if (tools.indexOf("shell") >= 0) return "run_command";
        if (tools.indexOf("http") >= 0) return "http_request";
        if (tools.indexOf("macro") >= 0) return "play_recording";
        if (tools.indexOf("agent") >= 0) return "agent_instruction";
        return "send_to_project_cli";
    }

    function uiToolsFromHarnessSuggestion(suggestion) {
        if (!suggestion) return [];
        if (Array.isArray(suggestion.ui_tools) && suggestion.ui_tools.length) {
            return suggestion.ui_tools.map(String);
        }
        if (Array.isArray(suggestion.tools) && suggestion.tools.length) {
            var mapped = [];
            suggestion.tools.forEach(function (tool) {
                var t = String(tool || "").toLowerCase();
                if (t === "playwright" || t === "browser") {
                    if (mapped.indexOf("playwright") < 0) mapped.push("playwright");
                    if (mapped.indexOf("browser_use") < 0) mapped.push("browser_use");
                } else if (t === "computer_use" || t === "sidecar" || t === "vision") {
                    if (mapped.indexOf("computer_use") < 0) mapped.push("computer_use");
                } else if (t === "project_cli" || t === "cli" || t === "ide") {
                    if (mapped.indexOf("cli") < 0) mapped.push("cli");
                } else {
                    var normalized = normalizeWorkflowToolId(t);
                    if (normalized && mapped.indexOf(normalized) < 0) mapped.push(normalized);
                }
            });
            return mapped;
        }
        return loopStepToolsFromStep({ action_type: suggestion.action_type || "", config: { tools: [] } });
    }

    function loopStepChosenModels() {
        var settings = normalizedRunSettings(__wf.currentWorkflow || {});
        return workflowCliNormalizeChosenModels(settings.chosen_models || []);
    }

    function loopStepExecutionRouteConfig(cfg) {
        var route = cfg && cfg.execution_route && typeof cfg.execution_route === "object" ? cfg.execution_route : {};
        return {
            enabled: route.enabled === true,
            mode: route.mode === "scoped" ? "scoped" : "scoped",
            scoped_model_key: String(route.scoped_model_key || "").trim(),
            route_snapshot: route.route_snapshot && typeof route.route_snapshot === "object" ? Object.assign({}, route.route_snapshot) : {}
        };
    }

    function loopStepRouteCapabilityText(route) {
        if (!route) return "Inherited";
        var parts = [];
        if (route.intelligence_hint) parts.push(String(route.intelligence_hint));
        if (route.speed_hint) parts.push(String(route.speed_hint));
        if (route.tier) parts.push(String(route.tier));
        if (route.codex_reasoning_effort) parts.push("reasoning " + String(route.codex_reasoning_effort));
        if (route.codex_service_tier) parts.push("service " + String(route.codex_service_tier));
        return parts.length ? parts.join(" · ") : "Default";
    }

    function loopStepScopedRouteSnapshot(model) {
        if (!model) return {};
        return {
            key: workflowCliChosenModelKey(model),
            backend_id: String(model.backend_id || "").trim(),
            provider: String(model.provider || "").trim(),
            model: String(model.id || model.model || "").trim(),
            name: String(model.name || model.id || model.model || "").trim(),
            scope: String(model.scope || "").trim(),
            tier: String(model.tier || "").trim(),
            speed_hint: String(model.speed_hint || "").trim(),
            intelligence_hint: String(model.intelligence_hint || "").trim()
        };
    }

    function findLoopStepScopedModel(routeConfig) {
        routeConfig = routeConfig || loopStepExecutionRouteConfig({});
        var models = loopStepChosenModels();
        var key = String(routeConfig.scoped_model_key || "").trim();
        var snapshot = routeConfig.route_snapshot || {};
        var model = null;
        if (key) {
            model = models.filter(function (item) {
                return workflowCliChosenModelKey(item) === key;
            })[0] || null;
        }
        if (model) return { model: model, missing: false, snapshot: loopStepScopedRouteSnapshot(model) };
        if (snapshot && snapshot.model) return { model: null, missing: !!key, snapshot: snapshot };
        return { model: null, missing: false, snapshot: {} };
    }

    function renderLoopStepExecutionRouteEditor(routeConfig) {
        var enabledEl = document.getElementById("wf-loop-step-route-enabled");
        var selectEl = document.getElementById("wf-loop-step-route-select");
        var emptyEl = document.getElementById("wf-loop-step-route-empty");
        var warningEl = document.getElementById("wf-loop-step-route-warning");
        var previewEl = document.getElementById("wf-loop-step-route-preview");
        var backendEl = document.getElementById("wf-loop-step-route-preview-backend");
        var providerEl = document.getElementById("wf-loop-step-route-preview-provider");
        var modelEl = document.getElementById("wf-loop-step-route-preview-model");
        var capabilitiesEl = document.getElementById("wf-loop-step-route-preview-capabilities");
        var detailsEl = document.getElementById("wf-loop-step-route-preview-details");
        if (!enabledEl || !selectEl) return;
        routeConfig = routeConfig || loopStepExecutionRouteConfig({});
        var scoped = loopStepChosenModels();
        var selected = findLoopStepScopedModel(routeConfig);
        enabledEl.checked = !!routeConfig.enabled;
        selectEl.disabled = !routeConfig.enabled || !scoped.length;
        selectEl.innerHTML = '<option value="">Choose a scoped route</option>' + scoped.map(function (model) {
            var snapshot = loopStepScopedRouteSnapshot(model);
            var detail = [snapshot.backend_id || "cli", snapshot.provider || "provider", snapshot.model || "auto"].filter(Boolean).join(" / ");
            return '<option value="' + esc(snapshot.key) + '">' + esc(snapshot.name || snapshot.model || "Scoped route") + (detail ? " - " + esc(detail) : "") + '</option>';
        }).join("");
        selectEl.value = selected.model ? workflowCliChosenModelKey(selected.model) : (routeConfig.scoped_model_key || "");
        if (emptyEl) emptyEl.classList.toggle("hidden", !!scoped.length);
        if (warningEl) {
            if (routeConfig.enabled && routeConfig.scoped_model_key && selected.missing) {
                warningEl.textContent = "This scoped route is no longer in the workflow chosen-model catalog. The saved snapshot will still be used unless you pick a replacement.";
                warningEl.classList.remove("hidden");
            } else {
                warningEl.textContent = "";
                warningEl.classList.add("hidden");
            }
        }
        var snapshot = selected.snapshot || {};
        var isEnabled = !!routeConfig.enabled;
        if (previewEl) previewEl.classList.toggle("is-disabled", !isEnabled);
        if (backendEl) backendEl.textContent = isEnabled ? (snapshot.backend_id || "Unknown") : "Current run route";
        if (providerEl) providerEl.textContent = isEnabled ? (snapshot.provider || "Inherited provider") : "Inherited";
        if (modelEl) modelEl.textContent = isEnabled ? (snapshot.name || snapshot.model || "Inherited model") : "Inherited";
        if (capabilitiesEl) capabilitiesEl.textContent = isEnabled ? loopStepRouteCapabilityText(snapshot) : "Inherited";
        if (detailsEl) {
            if (!isEnabled) {
                detailsEl.textContent = "This step will continue using the current route until you explicitly switch it.";
            } else {
                var pieces = [];
                if (snapshot.scope) pieces.push("scope " + snapshot.scope);
                if (snapshot.backend_id) pieces.push("CLI " + snapshot.backend_id);
                if (snapshot.provider) pieces.push("provider " + snapshot.provider);
                if (snapshot.model) pieces.push("model " + snapshot.model);
                detailsEl.textContent = pieces.length ? pieces.join(" · ") : "Saved scoped route snapshot";
            }
        }
    }

    function loopStepExecutionRouteValue() {
        var enabledEl = document.getElementById("wf-loop-step-route-enabled");
        var selectEl = document.getElementById("wf-loop-step-route-select");
        var enabled = !!(enabledEl && enabledEl.checked);
        var key = String((selectEl && selectEl.value) || "").trim();
        if (!enabled) return { enabled: false, mode: "scoped", scoped_model_key: "", route_snapshot: {} };
        if (!key) return { enabled: true, mode: "scoped", scoped_model_key: "", route_snapshot: {} };
        var models = loopStepChosenModels();
        var model = models.filter(function (item) {
            return workflowCliChosenModelKey(item) === key;
        })[0] || null;
        var snapshot = model ? loopStepScopedRouteSnapshot(model) : findLoopStepScopedModel({ scoped_model_key: key, route_snapshot: {} }).snapshot;
        return {
            enabled: true,
            mode: "scoped",
            scoped_model_key: key,
            route_snapshot: snapshot || {}
        };
    }

    function switchLoopStepContentTab(tab) {
        tab = tab === "guardrail" || tab === "validation" || tab === "execution-route" ? tab : "instruction";
        workflowLoopStepContentTab = tab;
        document.querySelectorAll(".wf-loop-step-tab").forEach(function (btn) {
            var active = (btn.getAttribute("data-loop-step-tab") || "instruction") === tab;
            btn.classList.toggle("is-active", active);
            btn.setAttribute("aria-selected", active ? "true" : "false");
        });
        document.querySelectorAll(".wf-loop-step-tab-pane").forEach(function (pane) {
            pane.classList.toggle("is-active", pane.id === "wf-loop-step-pane-" + tab);
        });
    }

    function syncLoopStepOrchestratorNote() {
        var noteEl = document.getElementById("wf-loop-step-orchestrator-note");
        if (!noteEl) return;
        var waiting = !!(workflowLoopStepModalState && workflowLoopStepModalState.waitForContinue);
        if (waiting) {
            noteEl.textContent = "Orchestrator will pause this step for your input before continuing.";
            noteEl.classList.remove("hidden");
        } else {
            noteEl.textContent = "";
            noteEl.classList.add("hidden");
        }
    }

    function ensureLoopStepSkillsCatalog() {
        if (workflowLoopSkillsCatalog) return Promise.resolve(workflowLoopSkillsCatalog);
        if (workflowLoopSkillsCatalogLoading) return workflowLoopSkillsCatalogLoading;
        workflowLoopSkillsCatalogLoading = api("GET", "/workflows/skills?limit=200")
            .then(function (resp) {
                workflowLoopSkillsCatalog = Array.isArray(resp && resp.skills) ? resp.skills : [];
                return workflowLoopSkillsCatalog;
            })
            .catch(function () {
                workflowLoopSkillsCatalog = [];
                return workflowLoopSkillsCatalog;
            })
            .finally(function () {
                workflowLoopSkillsCatalogLoading = null;
            });
        return workflowLoopSkillsCatalogLoading;
    }

    function renderLoopStepToolsPicker(selectedTools) {
        var listEl = document.getElementById("wf-loop-step-tools-list");
        if (!listEl) return;
        selectedTools = Array.isArray(selectedTools) ? selectedTools : [];
        listEl.className = "wf-loop-step-picker wf-loop-step-tools-grid";
        listEl.innerHTML = __wf.LOOP_STEP_TOOL_OPTIONS.map(function (tool) {
            var checked = selectedTools.indexOf(tool.id) >= 0;
            return '<div class="wf-loop-step-picker-item wf-loop-step-picker-item--tool">' +
                '<input type="checkbox" class="wf-loop-step-tool accent-[#f97316] shrink-0" id="wf-loop-tool-' + esc(tool.id) + '" value="' + esc(tool.id) + '"' + (checked ? " checked" : "") + '>' +
                '<label for="wf-loop-tool-' + esc(tool.id) + '"><span class="text-sm text-gray-200 leading-tight">' + esc(tool.label) + "</span></label>" +
                '<span class="wf-loop-step-tool-emoji" aria-hidden="true" title="' + esc(tool.label) + '">' + (tool.emoji || "🔧") + "</span>" +
            "</div>";
        }).join("");
    }

    function cleanSkillDescriptionForPicker(desc) {
        desc = String(desc || "").trim().replace(/\s+/g, " ");
        if (!desc) return "";
        desc = desc.replace(/^(?:>\s*)+(?:[-*•]\s*)?/g, "");
        desc = desc.replace(/^[-*•]\s+/, "");
        if (desc.length < 12 || /^[>\-\s•*]+$/.test(desc)) return "";
        if (desc.length > 120) desc = desc.slice(0, 117).trim() + "…";
        return desc;
    }

    function renderLoopStepSkillsPicker(selectedSkills) {
        var listEl = document.getElementById("wf-loop-step-skills-list");
        if (!listEl) return;
        selectedSkills = Array.isArray(selectedSkills) ? selectedSkills.map(String) : [];
        var skills = workflowLoopSkillsCatalog || [];
        if (!skills.length) {
            listEl.innerHTML = '<p class="text-xs text-gray-500 px-1 py-2">No skills in catalog.</p>';
            return;
        }
        listEl.innerHTML = skills.map(function (skill) {
            var id = String(skill.id || skill.name || "");
            if (!id) return "";
            var checked = selectedSkills.indexOf(id) >= 0;
            var desc = cleanSkillDescriptionForPicker(skill.description);
            return '<div class="wf-loop-step-picker-item">' +
                '<input type="checkbox" class="wf-loop-step-skill accent-[#f97316] shrink-0" id="wf-loop-skill-' + esc(id) + '" value="' + esc(id) + '"' + (checked ? " checked" : "") + '>' +
                '<label for="wf-loop-skill-' + esc(id) + '" title="' + esc(desc || (skill.name || id)) + '">' +
                    '<span class="text-sm text-gray-200 leading-tight">' + esc(skill.name || id) + '</span>' +
                    (desc ? '<span class="wf-loop-step-skill-desc">' + esc(desc) + '</span>' : '') +
                '</label>' +
            '</div>';
        }).join("");
    }

    function getSelectedLoopStepSkills() {
        return Array.prototype.slice.call(document.querySelectorAll(".wf-loop-step-skill:checked"))
            .map(function (el) { return String(el.value || "").trim(); })
            .filter(Boolean);
    }

    function getSelectedLoopStepTools() {
        return Array.prototype.slice.call(document.querySelectorAll(".wf-loop-step-tool:checked"))
            .map(function (el) { return String(el.value || "").trim(); })
            .filter(Boolean);
    }

    function loopStepModalBuildConfig() {
        var skills = getSelectedLoopStepSkills();
        var tools = getSelectedLoopStepTools();
        var guardrailEl = document.getElementById("wf-loop-step-guardrail");
        var guardrailText = String((guardrailEl && guardrailEl.value) || "").trim();
        var cfg = { skills: skills, tools: tools };
        if (guardrailText) cfg.guardrail = guardrailText;
        var executionRoute = loopStepExecutionRouteValue();
        if (executionRoute.enabled && executionRoute.scoped_model_key) cfg.execution_route = executionRoute;
        var clarify = (workflowLoopStepModalState && workflowLoopStepModalState.clarifyQuestions) || [];
        if (clarify.length) cfg.clarify_questions = clarify;
        return cfg;
    }

    function applyLoopStepSkillSuggestion(suggestion) {
        if (!suggestion) return;
        var instructionEl = document.getElementById("wf-loop-step-instruction");
        var guardrailEl = document.getElementById("wf-loop-step-guardrail");
        var validationEl = document.getElementById("wf-loop-step-validation");
        var hintEl = document.getElementById("wf-loop-step-determine-hint");
        var clarifyEl = document.getElementById("wf-loop-step-clarify");
        if (instructionEl && suggestion.refined_instruction) {
            instructionEl.value = suggestion.refined_instruction;
        }
        if (guardrailEl && suggestion.guardrail) {
            guardrailEl.value = suggestion.guardrail;
        }
        if (validationEl && suggestion.validation_prompt) {
            validationEl.value = suggestion.validation_prompt;
        }
        if (Array.isArray(suggestion.skills)) {
            renderLoopStepSkillsPicker(suggestion.skills);
        }
        renderLoopStepToolsPicker(uiToolsFromHarnessSuggestion(suggestion));
        if (workflowLoopStepModalState && typeof suggestion.wait_for_continue === "boolean") {
            workflowLoopStepModalState.waitForContinue = !!suggestion.wait_for_continue;
            syncLoopStepOrchestratorNote();
        }
        if (hintEl) {
            hintEl.textContent = suggestion.rationale || (
                suggestion.source === "orchestrator_llm" ? "Step refined by orchestrator." : ""
            );
        }
        if (clarifyEl) {
            var qs = suggestion.clarify_questions || [];
            if (workflowLoopStepModalState) workflowLoopStepModalState.clarifyQuestions = qs;
            if (qs.length) {
                clarifyEl.textContent = "Orchestrator may ask: " + qs.join(" · ");
                clarifyEl.classList.remove("hidden");
            } else {
                clarifyEl.classList.add("hidden");
            }
        }
    }

    function determineLoopStepSkills() {
        var instructionEl = document.getElementById("wf-loop-step-instruction");
        var guardrailEl = document.getElementById("wf-loop-step-guardrail");
        var validationEl = document.getElementById("wf-loop-step-validation");
        var hintEl = document.getElementById("wf-loop-step-determine-hint");
        var btn = document.getElementById("wf-loop-step-determine-skills");
        if (hintEl) hintEl.textContent = "Determining skills and tools…";
        if (btn) btn.disabled = true;
        var loopContract = {};
        try {
            loopContract = JSON.parse((__wf.currentWorkflow && __wf.currentWorkflow.workflow_input) || "{}").loop_contract || {};
        } catch (e) {}
        return api("POST", "/workflows/steps/suggest-harness-llm", {
            instruction: (instructionEl && instructionEl.value) || "",
            guardrail: (guardrailEl && guardrailEl.value) || "",
            validation_prompt: (validationEl && validationEl.value) || "",
            loop_contract: loopContract
        }).then(function (resp) {
            applyLoopStepSkillSuggestion(resp);
            if (hintEl && !hintEl.textContent) {
                hintEl.textContent = resp.source === "orchestrator_llm"
                    ? "Skills and tools selected by orchestrator."
                    : "Used heuristic defaults (orchestrator model unavailable).";
            }
        }).catch(function () {
            if (hintEl) hintEl.textContent = "Could not determine skills and tools.";
        }).finally(function () {
            if (btn) btn.disabled = false;
        });
    }

    function openLoopStepModal(opts) {
        opts = opts || {};
        ensureLoopStepModalBindings();
        var modal = document.getElementById("wf-loop-step-modal");
        if (!modal) return;
        var steps = opts.steps || (__wf.currentWorkflow && __wf.currentWorkflow.steps) || [];
        var mode = opts.mode === "edit" ? "edit" : "create";
        var step = opts.step || null;
        var stepId = step && step.id != null ? step.id : null;
        if (mode === "edit" && stepId != null) __wf.expandedStepId = stepId;

        workflowLoopStepModalState = {
            mode: mode,
            stepId: stepId,
            steps: steps,
            waitForContinue: !!(step && step.wait_for_continue),
            clarifyQuestions: []
        };

        var titleEl = document.getElementById("wf-loop-step-modal-title");
        var metaEl = document.getElementById("wf-loop-step-modal-meta");
        var nameEl = document.getElementById("wf-loop-step-name");
        var instructionEl = document.getElementById("wf-loop-step-instruction");
        var guardrailEl = document.getElementById("wf-loop-step-guardrail");
        var validationEl = document.getElementById("wf-loop-step-validation");
        var hintEl = document.getElementById("wf-loop-step-determine-hint");
        var clarifyEl = document.getElementById("wf-loop-step-clarify");
        var deleteBtn = document.getElementById("wf-loop-step-delete");
        var saveBtn = document.getElementById("wf-loop-step-save");
        var cfg = normalizeStepConfig(step || {});
        var selectedSkills = Array.isArray(cfg.skills) ? cfg.skills.slice() : [];
        var selectedTools = loopStepToolsFromStep(step || {});

        switchLoopStepContentTab("instruction");
        if (hintEl) hintEl.textContent = "";

        if (titleEl) titleEl.textContent = mode === "edit" ? "Edit step" : "Add step";
        if (metaEl) {
            if (mode === "edit" && step) {
                var pos = steps.findIndex(function (s) { return s.id === step.id; });
                metaEl.textContent = "Step " + (pos + 1) + " of " + steps.length;
            } else {
                metaEl.textContent = steps.length + " of " + __wf.WORKFLOW_LOOP_MAX_STEPS + " steps used";
            }
        }
        if (nameEl) {
            nameEl.value = mode === "edit" ? (step.name || "") : (opts.defaultName || ("Step " + (steps.length + 1)));
        }
        if (instructionEl) {
            instructionEl.value = mode === "edit" ? (step.instruction || step.description || "") : "";
        }
        if (guardrailEl) {
            guardrailEl.value = cfg.guardrail || "";
        }
        if (validationEl) {
            validationEl.value = (step && (step.validation_prompt || step.verification)) || "";
        }
        renderLoopStepExecutionRouteEditor(loopStepExecutionRouteConfig(cfg));
        if (clarifyEl) clarifyEl.classList.add("hidden");
        var stored = cfg.clarify_questions || [];
        workflowLoopStepModalState.clarifyQuestions = Array.isArray(stored) ? stored : [];
        if (workflowLoopStepModalState.clarifyQuestions.length && clarifyEl) {
            clarifyEl.textContent = "Orchestrator may ask: " + workflowLoopStepModalState.clarifyQuestions.join(" · ");
            clarifyEl.classList.remove("hidden");
        }
        syncLoopStepOrchestratorNote();
        if (deleteBtn) deleteBtn.classList.toggle("hidden", mode !== "edit");
        if (saveBtn) {
            saveBtn.disabled = false;
            saveBtn.textContent = mode === "edit" ? "Save" : "Add step";
        }

        renderLoopStepToolsPicker(selectedTools);
        ensureLoopStepSkillsCatalog().then(function () {
            renderLoopStepSkillsPicker(selectedSkills);
        });

        syncLoopStepSelectionUi();
        modal.classList.remove("hidden");
        if (nameEl) {
            nameEl.focus();
            if (mode === "create") nameEl.select();
        }
    }

    function saveLoopStepFromModal() {
        if (!workflowLoopStepModalState || !__wf.currentWorkflowId) return;
        var nameEl = document.getElementById("wf-loop-step-name");
        var instructionEl = document.getElementById("wf-loop-step-instruction");
        var validationEl = document.getElementById("wf-loop-step-validation");
        var saveBtn = document.getElementById("wf-loop-step-save");
        var tools = getSelectedLoopStepTools();
        var validationText = String((validationEl && validationEl.value) || "").trim();
        var body = {
            name: String((nameEl && nameEl.value) || "").trim() || "Untitled",
            instruction: (instructionEl && instructionEl.value) || "",
            action_type: deriveLoopStepActionType(tools),
            config: loopStepModalBuildConfig(),
            validation_type: validationText ? "llm_judgment" : "none",
            validation_prompt: validationText,
            wait_for_continue: !!(workflowLoopStepModalState && workflowLoopStepModalState.waitForContinue)
        };
        var state = workflowLoopStepModalState;
        if (saveBtn) saveBtn.disabled = true;

        function finish() {
            if (saveBtn) saveBtn.disabled = false;
        }

        if (state.mode === "create") {
            api("POST", "/workflows/" + __wf.currentWorkflowId + "/steps", body)
                .then(function () {
                    snack("Step added");
                    closeLoopStepModal();
                    loadDetail(__wf.currentWorkflowId);
                    switchTab("loop", { persist: false });
                })
                .catch(function () { snack("Failed to add step", "error"); })
                .finally(finish);
            return;
        }

        api("PATCH", "/workflows/" + __wf.currentWorkflowId + "/steps/" + state.stepId, body)
            .then(function () {
                snack("Step saved");
                closeLoopStepModal({ keepSelection: true });
                __wf.expandedStepId = state.stepId;
                loadDetail(__wf.currentWorkflowId);
            })
            .catch(function () { snack("Failed to save step", "error"); })
            .finally(finish);
    }

    function syncLoopPresetCapacityHint() {
        var hint = document.getElementById("wf-loop-preset-capacity");
        if (!hint) return;
        var count = (__wf.currentWorkflow && Array.isArray(__wf.currentWorkflow.steps)) ? __wf.currentWorkflow.steps.length : 0;
        hint.textContent = count
            ? (count + " / " + __wf.WORKFLOW_LOOP_MAX_STEPS + " steps in this loop")
            : ("Empty loop — presets add up to " + __wf.WORKFLOW_LOOP_MAX_STEPS + " steps");
    }

    function openLoopPresetModal() {
        if (!__wf.currentWorkflowId) {
            snack("Select a workflow first", "error");
            return;
        }
        var modal = document.getElementById("wf-loop-preset-modal");
        var list = document.getElementById("wf-loop-preset-list");
        var modeEl = document.getElementById("wf-loop-preset-mode");
        if (!modal || !list) return;
        if (modeEl) modeEl.value = "replace";
        syncLoopPresetCapacityHint();
        list.innerHTML = '<p class="text-sm text-gray-500">Loading presets…</p>';
        modal.classList.remove("hidden");
        api("GET", "/workflows/loop-presets").then(function (resp) {
            var presets = (resp && resp.presets) || [];
            if (!presets.length) {
                list.innerHTML = '<p class="text-sm text-gray-500">No presets available.</p>';
                return;
            }
            list.innerHTML = presets.map(function (p) {
                var stepCount = Number(p.step_count) || 0;
                var savedBadge = p.source === "user"
                    ? '<span class="text-[10px] text-[#f97316] flex-shrink-0">Saved</span>'
                    : "";
                var roleLabel = p.role ? String(p.role) : "";
                var categoryLine = [p.category || "", roleLabel].filter(Boolean).join(" · ");
                return '<button type="button" class="wf-loop-preset-item w-full text-left rounded border border-white/15 bg-[#152054]/50 hover:border-[#f97316]/50 px-3 py-2" data-preset="' + esc(p.name) + '" data-step-count="' + esc(stepCount) + '">' +
                    '<div class="flex items-center justify-between gap-2">' +
                        '<div class="text-sm text-white font-medium truncate">' + esc(p.name) + '</div>' +
                        '<div class="flex items-center gap-2 flex-shrink-0">' + savedBadge +
                        '<span class="text-[10px] text-gray-400">' + esc(stepCount) + ' steps</span></div>' +
                    '</div>' +
                    '<div class="text-[11px] text-gray-500">' + esc(categoryLine) + (p.description ? " — " + esc(String(p.description).slice(0, 80)) : "") + '</div>' +
                '</button>';
            }).join("");
            list.querySelectorAll(".wf-loop-preset-item").forEach(function (btn) {
                btn.addEventListener("click", function () {
                    applyLoopPreset(btn.getAttribute("data-preset"), parseInt(btn.getAttribute("data-step-count") || "0", 10) || 0);
                });
            });
        }).catch(function () {
            list.innerHTML = '<p class="text-sm text-red-300">Failed to load presets.</p>';
        });
    }

    function closeLoopPresetModal() {
        var modal = document.getElementById("wf-loop-preset-modal");
        if (modal) modal.classList.add("hidden");
    }

    function applyLoopPreset(presetName, presetStepCount) {
        if (!__wf.currentWorkflowId || !presetName) return;
        var modeEl = document.getElementById("wf-loop-preset-mode");
        var mode = (modeEl && modeEl.value) === "append" ? "append" : "replace";
        var currentCount = (__wf.currentWorkflow && Array.isArray(__wf.currentWorkflow.steps)) ? __wf.currentWorkflow.steps.length : 0;
        presetStepCount = Number(presetStepCount) || 0;

        if (mode === "append" && currentCount + presetStepCount > __wf.WORKFLOW_LOOP_MAX_STEPS) {
            snack(
                "Cannot append — " + currentCount + " existing + " + presetStepCount +
                " preset steps exceeds the " + __wf.WORKFLOW_LOOP_MAX_STEPS + " step limit.",
                "error"
            );
            return;
        }

        function runApply() {
            closeLoopPresetModal();
            snack("Applying preset…");
            api("POST", "/workflows/" + __wf.currentWorkflowId + "/apply-loop-preset", {
                preset_name: presetName,
                mode: mode
            }).then(function (resp) {
                var total = resp && resp.total_steps != null ? resp.total_steps : presetStepCount;
                snack(mode === "append"
                    ? ('Loaded preset "' + presetName + '" — ' + total + " steps total")
                    : ('Loaded preset "' + presetName + '"'));
                loadDetail(__wf.currentWorkflowId);
                switchTab("loop", { persist: false });
            }).catch(function (e) {
                snack(workflowErrorText(e, "Failed to apply preset"), "error");
            });
        }

        if (mode === "replace" && currentCount > 0) {
            showConfirmModal({
                title: "Replace current loop?",
                message: "Replace all " + currentCount + " existing steps with this " + presetStepCount + "-step preset?\n\nThis cannot be undone.",
                confirmLabel: "Replace loop",
                onConfirm: runApply
            });
            return;
        }
        if (mode === "append" && presetStepCount > 0) {
            showConfirmModal({
                title: "Append preset?",
                message: "Add " + presetStepCount + " steps after your current " + currentCount + " steps?",
                confirmLabel: "Append steps",
                danger: false,
                onConfirm: runApply
            });
            return;
        }
        runApply();
    }

    function getLoopPresetApplyMode() {
        var modeEl = document.getElementById("wf-loop-preset-mode");
        return (modeEl && modeEl.value) === "append" ? "append" : "replace";
    }

    function exportCurrentLoopPreset() {
        if (!__wf.currentWorkflowId) {
            snack("Select a workflow first", "error");
            return;
        }
        var steps = (__wf.currentWorkflow && __wf.currentWorkflow.steps) || [];
        if (!steps.length) {
            snack("This loop has no steps to export", "error");
            return;
        }
        fetch(__wf.API + "/workflows/" + __wf.currentWorkflowId + "/export-loop-preset")
            .then(function (r) {
                if (!r.ok) {
                    return r.json().then(function (d) {
                        throw new Error((d && d.detail) || "Export failed");
                    });
                }
                var disposition = r.headers.get("Content-Disposition") || "";
                var match = disposition.match(/filename="([^"]+)"/);
                var filename = match ? match[1] : "loop.loop-preset.json";
                return r.blob().then(function (blob) {
                    return { blob: blob, filename: filename };
                });
            })
            .then(function (result) {
                var a = document.createElement("a");
                var url = URL.createObjectURL(result.blob);
                a.href = url;
                a.download = result.filename;
                a.click();
                URL.revokeObjectURL(url);
                snack("Loop exported");
            })
            .catch(function (e) {
                snack((e && e.message) || "Export failed", "error");
            });
    }

    function importLoopPresetFile(file) {
        if (!__wf.currentWorkflowId || !file) return;
        var mode = getLoopPresetApplyMode();
        var currentCount = (__wf.currentWorkflow && Array.isArray(__wf.currentWorkflow.steps)) ? __wf.currentWorkflow.steps.length : 0;

        function runImport() {
            var fd = new FormData();
            fd.append("file", file);
            snack("Importing preset…");
            fetch(__wf.API + "/workflows/" + __wf.currentWorkflowId + "/import-loop-preset?mode=" + encodeURIComponent(mode), {
                method: "POST",
                body: fd
            }).then(function (r) {
                return r.json().then(function (data) {
                    if (!r.ok) throw new Error((data && data.detail) || "Import failed");
                    return data;
                });
            }).then(function (resp) {
                closeLoopPresetModal();
                var total = resp && resp.total_steps != null ? resp.total_steps : "";
                snack(mode === "append"
                    ? ("Imported loop preset — " + total + " steps total")
                    : "Imported loop preset");
                loadDetail(__wf.currentWorkflowId);
                switchTab("loop", { persist: false });
            }).catch(function (e) {
                snack((e && e.message) || "Import failed", "error");
            });
        }

        if (mode === "replace" && currentCount > 0) {
            showConfirmModal({
                title: "Replace current loop?",
                message: "Import will replace all " + currentCount + " existing steps with the preset file.\n\nThis cannot be undone.",
                confirmLabel: "Import and replace",
                onConfirm: runImport
            });
            return;
        }
        if (mode === "append") {
            showConfirmModal({
                title: "Append imported preset?",
                message: "Add the imported steps after your current " + currentCount + " steps?",
                confirmLabel: "Import and append",
                danger: false,
                onConfirm: runImport
            });
            return;
        }
        runImport();
    }

    function saveCurrentLoopAsPreset() {
        if (!__wf.currentWorkflowId) {
            snack("Select a workflow first", "error");
            return;
        }
        var steps = (__wf.currentWorkflow && __wf.currentWorkflow.steps) || [];
        if (!steps.length) {
            snack("Add at least one step before saving", "error");
            return;
        }
        var defaultName = (__wf.currentWorkflow && __wf.currentWorkflow.name) ? String(__wf.currentWorkflow.name) : "";
        showInputModal({
            title: "Save current steps",
            message: "Save this loop as a reusable preset. Choose a name you will recognize in the preset list.",
            placeholder: "Preset name",
            confirmLabel: "Save preset",
            initialValue: defaultName,
            onConfirm: function (name) {
                name = String(name || "").trim();
                if (!name) {
                    snack("Preset name is required", "error");
                    return;
                }
                api("POST", "/workflows/" + __wf.currentWorkflowId + "/save-loop-preset", { name: name })
                    .then(function () {
                        snack("Preset saved — \"" + name + "\"");
                        openLoopPresetModal();
                    })
                    .catch(function (e) {
                        snack(workflowErrorText(e, "Failed to save preset"), "error");
                    });
            }
        });
    }

    function ensureLoopStepModalBindings() {
        if (workflowLoopStepModalBound) return;
        workflowLoopStepModalBound = true;
        var modal = document.getElementById("wf-loop-step-modal");
        if (!modal) return;

        function onClose() {
            closeLoopStepModal();
        }

        var closeBtn = document.getElementById("wf-loop-step-modal-close");
        var cancelBtn = document.getElementById("wf-loop-step-cancel");
        var saveBtn = document.getElementById("wf-loop-step-save");
        var deleteBtn = document.getElementById("wf-loop-step-delete");

        if (closeBtn) closeBtn.addEventListener("click", onClose);
        if (cancelBtn) cancelBtn.addEventListener("click", onClose);
        if (saveBtn) saveBtn.addEventListener("click", saveLoopStepFromModal);
        document.querySelectorAll(".wf-loop-step-tab").forEach(function (btn) {
            btn.addEventListener("click", function () {
                switchLoopStepContentTab(btn.getAttribute("data-loop-step-tab") || "instruction");
            });
        });
        var determineSkillsBtn = document.getElementById("wf-loop-step-determine-skills");
        if (determineSkillsBtn) {
            determineSkillsBtn.addEventListener("click", determineLoopStepSkills);
        }
        var routeEnabled = document.getElementById("wf-loop-step-route-enabled");
        var routeSelect = document.getElementById("wf-loop-step-route-select");
        if (routeEnabled) {
            routeEnabled.addEventListener("change", function () {
                renderLoopStepExecutionRouteEditor({
                    enabled: !!routeEnabled.checked,
                    mode: "scoped",
                    scoped_model_key: String((routeSelect && routeSelect.value) || "").trim(),
                    route_snapshot: loopStepExecutionRouteValue().route_snapshot || {}
                });
            });
        }
        if (routeSelect) {
            routeSelect.addEventListener("change", function () {
                renderLoopStepExecutionRouteEditor(loopStepExecutionRouteValue());
            });
        }
        if (deleteBtn) {
            deleteBtn.addEventListener("click", function () {
                if (!workflowLoopStepModalState || workflowLoopStepModalState.stepId == null) return;
                confirmDeleteStep(workflowLoopStepModalState.stepId);
            });
        }

        modal.addEventListener("click", function (evt) {
            if (evt.target === modal) onClose();
        });

        document.addEventListener("keydown", function (evt) {
            if (!isLoopStepModalOpen()) return;
            if (evt.key === "Escape") {
                evt.preventDefault();
                onClose();
                return;
            }
            if (evt.key === "Enter" && (evt.metaKey || evt.ctrlKey)) {
                evt.preventDefault();
                saveLoopStepFromModal();
            }
        });
    }

    return {
        closeLoopPresetModal: closeLoopPresetModal,
        closeLoopStepModal: closeLoopStepModal,
        exportCurrentLoopPreset: exportCurrentLoopPreset,
        importLoopPresetFile: importLoopPresetFile,
        isStepEditorInteractionActive: isStepEditorInteractionActive,
        loopStepToolIconsHtml: loopStepToolIconsHtml,
        openLoopPresetModal: openLoopPresetModal,
        openLoopStepModal: openLoopStepModal,
        saveCurrentLoopAsPreset: saveCurrentLoopAsPreset,
        syncLoopPresetCapacityHint: syncLoopPresetCapacityHint,
        syncLoopStepSelectionUi: syncLoopStepSelectionUi
    };
    }

    window.DecisionsWorkflowLoopEditor = { create: create };
})();
