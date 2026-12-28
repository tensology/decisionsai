// Settings > Advanced > Agent Tools: compact operational controls for Files, Browser,
// Calendar (Google / iCloud), and Safeguards / Engine flags.
// /api/dev-tools/* calls receive the internal token from the base.html fetch wrapper.
(function () {
    'use strict';
    var BTN = 'dt-btn';
    var BTN_PRIMARY = 'dt-btn dt-btn--primary';
    var INPUT = 'dt-input';
    var SELECT = 'dt-select';

    function esc(s) {
        return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
        });
    }

    function modal(title) {
        if (window.DecisionsUI && typeof window.DecisionsUI.openModal === 'function') {
            return window.DecisionsUI.openModal({ id: 'dev-tools-modal', title: title, size: 'md' }).body;
        }
        var old = document.getElementById('dev-tools-modal');
        if (old) old.remove();
        var wrap = document.createElement('div');
        wrap.id = 'dev-tools-modal';
        wrap.className = 'dui-modal';
        wrap.innerHTML = '<div class="dui-modal__backdrop" data-close></div>' +
            '<div class="dui-modal__dialog dui-modal__dialog--md" role="dialog" aria-modal="true" aria-label="' + esc(title) + '">' +
            '<header class="dui-modal__header"><div class="dui-modal__header-left"><h3 class="dui-modal__title">' + esc(title) + '</h3></div>' +
            '<button type="button" data-close class="dui-modal__close" aria-label="Close" title="Close">&times;</button></header><div class="dui-modal__body" data-body></div></div>';
        wrap.addEventListener('click', function (e) { if (e.target.hasAttribute('data-close')) wrap.remove(); });
        document.body.appendChild(wrap);
        return wrap.querySelector('[data-body]');
    }

    function switchRow(id, label, help, on, compact) {
        return '<label class="dt-switch-row' + (compact ? ' dt-switch-row--compact' : '') + '">' +
            '<span class="min-w-0 flex-1"><span class="block text-sm font-medium text-[#ececf1]">' + esc(label) + '</span>' +
            (help ? '<span class="block text-xs text-[#9ca3af] mt-0.5">' + esc(help) + '</span>' : '') +
            '</span>' +
            '<span class="monk-switch shrink-0"><input type="checkbox" id="' + id + '"' + (on ? ' checked' : '') + '>' +
            '<span class="monk-switch-track"><span class="monk-switch-thumb"></span></span></span></label>';
    }

    function post(path, body) {
        return fetch(path, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body || {})
        }).then(function (r) { return r.json(); });
    }

    function cleanProjects(projects, selectedIds) {
        var seen = {};
        return (projects || []).filter(function (p) {
            if (!p || p.id == null) return false;
            var id = Number(p.id);
            if (seen[id]) return false;
            seen[id] = true;
            var name = String(p.name || '').trim();
            // Hide 1-character placeholder/test rows (e.g. "P") unless already selected.
            if (name.length < 2 && selectedIds.indexOf(id) < 0) return false;
            return true;
        });
    }

    function renderInto(body) {
        if (!body) return;
        body.innerHTML = '<p class="text-sm text-[#9ca3af]">Loading...</p>';
        var uiState = { pickerOpen: false, pickerQuery: '', calOpen: false, engineOpen: false };

        Promise.all([
            fetch('/api/dev-tools/settings', { cache: 'no-store' }).then(function (r) { return r.json(); }),
            fetch('/api/projects', { cache: 'no-store' }).then(function (r) { return r.ok ? r.json() : []; }).catch(function () { return []; }),
            fetch('/api/workflows/studio/trust/health', { cache: 'no-store' }).then(function (r) { return r.ok ? r.json() : {}; }).catch(function () { return {}; })
        ]).then(function (all) {
            draw(all[0], Array.isArray(all[1]) ? all[1] : [], all[2] || {}, '');
        }).catch(function () {
            body.innerHTML = '<p class="text-sm text-red-300">Could not load agent tool settings.</p>';
        });

        function draw(st, projects, trustHealth, flashMsg) {
            var routineIds = (st.dev_routine_auto_approve_projects || []).map(Number);
            var validProjects = cleanProjects(projects, routineIds);
            var selectedProjects = validProjects.filter(function (p) { return routineIds.indexOf(Number(p.id)) >= 0; });

            var gateEvents = (trustHealth && trustHealth.gate_events) || {};
            var gateEntries = Object.keys(gateEvents);
            var gateSummary = gateEntries.length
                ? gateEntries.map(function (key) {
                    var row = gateEvents[key] || {};
                    return key + ': ' + (row.would_deny || 0) + ' would-deny / ' + (row.blocked || 0) + ' blocked';
                }).join(' · ')
                : 'No gate events yet.';

            var prov = st.dev_calendar_provider || 'auto';
            var calBadge = prov === 'icloud'
                ? (st.icloud_apple_id_set ? 'iCloud connected' : 'iCloud')
                : (prov === 'google' ? 'Google' : (st.icloud_apple_id_set ? 'Auto (iCloud saved)' : 'Auto'));

            var trustMode = st.trust_kernel_mode || 'off';
            var trustBadge = { off: 'Off', shadow: 'Shadow', enforce: 'Enforce' }[trustMode] || trustMode;

            var chipsHtml = selectedProjects.length
                ? selectedProjects.map(function (p) {
                    return '<span class="dt-chip">' + esc(p.name) +
                        '<button type="button" class="dt-chip-x" data-devtools-remove-project="' + esc(p.id) + '" aria-label="Remove ' + esc(p.name) + '">&times;</button></span>';
                }).join('')
                : '<span class="text-xs text-[#9ca3af]">Ask before overwriting or moving files</span>';

            var pickerListHtml = validProjects.length
                ? validProjects.map(function (p) {
                    var checked = routineIds.indexOf(Number(p.id)) >= 0;
                    var name = p.name || ('Project #' + p.id);
                    return '<label class="dt-picker-item" data-project-name="' + esc(name.toLowerCase()) + '">' +
                        '<input type="checkbox" class="h-3.5 w-3.5 accent-[#f97316]" data-devtools-routine-project value="' + esc(p.id) + '"' + (checked ? ' checked' : '') + '>' +
                        '<span class="truncate">' + esc(name) + '</span></label>';
                }).join('')
                : '<div class="text-xs text-[#9ca3af]">No projects available.</div>';

            body.innerHTML =
                '<div class="space-y-3">' +
                    // 1. Files + inline routine edit auto-approval chip picker
                    '<div class="dt-card">' +
                        switchRow('devtools-files', 'Files', 'Access Downloads, Desktop, Documents, project folders, and /Volumes. Deletes go to Trash.', st.dev_files_enabled, false) +
                        '<div class="dt-subrow">' +
                            '<div class="flex items-center justify-between gap-3 flex-wrap">' +
                                '<div class="min-w-0 flex-1">' +
                                    '<div class="text-xs font-medium text-[#d1d5db] mb-1">Auto-approve routine edits</div>' +
                                    '<div class="flex flex-wrap items-center gap-1.5">' + chipsHtml + '</div>' +
                                '</div>' +
                                '<button type="button" id="devtools-toggle-picker" class="' + BTN + ' shrink-0">' +
                                    (uiState.pickerOpen ? 'Done' : (selectedProjects.length ? 'Edit projects (' + selectedProjects.length + ')' : 'Select projects')) +
                                '</button>' +
                            '</div>' +
                            '<div id="devtools-project-picker" class="dt-picker' + (uiState.pickerOpen ? '' : ' hidden') + '">' +
                                '<div class="flex items-center gap-2 mb-2">' +
                                    '<input type="text" id="devtools-project-search" class="' + INPUT + '" placeholder="Filter projects..." value="' + esc(uiState.pickerQuery) + '">' +
                                    (selectedProjects.length ? '<button type="button" id="devtools-clear-projects" class="' + BTN + ' shrink-0">Clear all</button>' : '') +
                                '</div>' +
                                '<div class="dt-picker-grid">' + pickerListHtml + '</div>' +
                                '<p class="text-[11px] text-[#9ca3af] mt-2">Trash, files outside the project, browser submits, and Read-only threads still ask.</p>' +
                            '</div>' +
                        '</div>' +
                    '</div>' +

                    // 2. Browser + inline Chrome profile sign-in
                    '<div class="dt-card">' +
                        switchRow('devtools-browser', 'Browser', 'One Chrome window using the isolated Decisions profile. Submits and purchases ask first.', st.dev_browser_enabled, false) +
                        '<div class="dt-subrow flex items-center justify-between gap-3 flex-wrap">' +
                            '<span class="text-xs text-[#9ca3af] min-w-0 truncate" title="' + esc(st.browser_profile || '') + '">Profile: <span class="font-mono text-[#cbd5e1]">' + esc(st.browser_profile || 'Decisions Chrome profile') + '</span></span>' +
                            '<div class="flex items-center gap-2 shrink-0">' +
                                '<span class="text-xs text-[#9ca3af]" id="devtools-signin-msg"></span>' +
                                '<button type="button" class="' + BTN + '" id="devtools-signin">Open Chrome profile</button>' +
                            '</div>' +
                        '</div>' +
                    '</div>' +

                    // 3. Calendar (collapsed disclosure)
                    '<details class="dt-disclosure" id="devtools-cal-disclosure"' + (uiState.calOpen ? ' open' : '') + '>' +
                        '<summary class="dt-disclosure-summary">' +
                            '<span class="min-w-0"><span class="text-sm font-medium text-[#ececf1]">Calendar</span><span class="text-xs text-[#9ca3af] ml-2">Google or iCloud (CalDAV)</span></span>' +
                            '<span class="dt-pill">' + esc(calBadge) + '</span>' +
                        '</summary>' +
                        '<div class="dt-disclosure-body">' +
                            '<div class="dt-form-grid">' +
                                '<label class="dt-field"><span class="dt-field-label">Provider</span>' +
                                    '<select id="devtools-cal-provider" class="' + SELECT + '">' +
                                        ['auto', 'google', 'icloud'].map(function (p) {
                                            return '<option value="' + p + '"' + (p === prov ? ' selected' : '') + '>' +
                                                ({ auto: 'Auto (Google if linked, else iCloud)', google: 'Google', icloud: 'iCloud' })[p] + '</option>';
                                        }).join('') +
                                    '</select></label>' +
                                '<label class="dt-field"><span class="dt-field-label">iCloud calendar name <span class="dt-field-hint">(optional)</span></span>' +
                                    '<input id="devtools-icloud-cal" type="text" class="' + INPUT + '" value="' + esc(st.icloud_calendar_name) + '" placeholder="First calendar"></label>' +
                                '<label class="dt-field"><span class="dt-field-label">Apple ID' + (st.icloud_apple_id_set ? '<span class="dt-field-hint">(saved: ' + esc(st.icloud_apple_id_masked) + ')</span>' : '') + '</span>' +
                                    '<input id="devtools-icloud-id" type="email" autocomplete="off" class="' + INPUT + '" placeholder="' + (st.icloud_apple_id_set ? 'Leave blank to keep' : 'name@icloud.com') + '"></label>' +
                                '<label class="dt-field"><span class="dt-field-label">App-specific password' + (st.icloud_app_password_set ? '<span class="dt-field-hint">(saved)</span>' : '') + '</span>' +
                                    '<input id="devtools-icloud-pw" type="password" autocomplete="new-password" class="' + INPUT + '" placeholder="' + (st.icloud_app_password_set ? 'Leave blank to keep' : 'xxxx-xxxx-xxxx-xxxx') + '"></label>' +
                            '</div>' +
                            '<div class="dt-form-footer">' +
                                '<span class="text-xs text-[#94a3b8]">Generate at account.apple.com -> App-Specific Passwords.</span>' +
                                '<div class="flex items-center gap-2">' +
                                    '<span class="text-xs text-[#4ade80]" id="devtools-msg">' + esc(flashMsg || '') + '</span>' +
                                    (st.icloud_apple_id_set ? '<button type="button" class="' + BTN + '" id="devtools-clear">Remove iCloud</button>' : '') +
                                    '<button type="button" class="' + BTN + '" id="devtools-test">Test iCloud</button>' +
                                    '<button type="button" class="' + BTN_PRIMARY + '" id="devtools-save">Save</button>' +
                                '</div>' +
                            '</div>' +
                        '</div>' +
                    '</details>' +

                    // 4. Safeguards & Engine flags (collapsed disclosure)
                    '<details class="dt-disclosure" id="devtools-engine-disclosure"' + (uiState.engineOpen ? ' open' : '') + '>' +
                        '<summary class="dt-disclosure-summary">' +
                            '<span class="min-w-0"><span class="text-sm font-medium text-[#ececf1]">Safeguards &amp; engine flags</span><span class="text-xs text-[#9ca3af] ml-2">Trust kernel, sandbox, and verification</span></span>' +
                            '<span class="dt-pill">Trust: ' + esc(trustBadge) + '</span>' +
                        '</summary>' +
                        '<div class="dt-disclosure-body">' +
                            '<div class="dt-form-grid">' +
                                '<label class="dt-field"><span class="dt-field-label">Trust Kernel mode</span>' +
                                    '<select id="devtools-trust-mode" class="' + SELECT + '">' +
                                        ['off', 'shadow', 'enforce'].map(function (mode) {
                                            return '<option value="' + mode + '"' + (mode === trustMode ? ' selected' : '') + '>' +
                                                ({ off: 'Off (legacy)', shadow: 'Shadow (record only)', enforce: 'Enforce (block unverified)' })[mode] + '</option>';
                                        }).join('') +
                                    '</select></label>' +
                                '<label class="dt-field"><span class="dt-field-label">Sandbox backend</span>' +
                                    '<select id="devtools-trust-sandbox" class="' + SELECT + '">' +
                                        ['auto', 'worktree', 'container'].map(function (backend) {
                                            return '<option value="' + backend + '"' + (backend === (st.trust_sandbox_backend || 'auto') ? ' selected' : '') + '>' +
                                                ({ auto: 'Auto (container for high-risk)', worktree: 'Local worktree', container: 'Container (docker/podman)' })[backend] + '</option>';
                                        }).join('') +
                                    '</select></label>' +
                            '</div>' +
                            '<p class="text-xs text-[#94a3b8] m-0">Trust health (' + esc((trustHealth && trustHealth.mode) || 'off') + '): ' + esc(gateSummary) + '</p>' +
                            '<div class="dt-switches-box">' +
                                switchRow('devtools-trust-verifier', 'Independent verifier', 'Re-run checks and scope-drift audit before high-risk merges.', st.trust_verifier_enabled, true) +
                                switchRow('devtools-contract-v2', 'Work contract v2', 'Track altitude, depth, non-goals, and readiness on work items.', st.work_contract_v2_enabled, true) +
                                switchRow('devtools-turn-arbiter', 'Turn Arbiter', 'Serialize speech one speaker at a time across dictation and PTT.', st.turn_arbiter_enabled, true) +
                                switchRow('devtools-readiness', 'Readiness gate', 'Ask one batched clarification before starting under-specified work.', st.work_readiness_gate_enabled, true) +
                                switchRow('devtools-recon', 'Reconnaissance scout', 'Build a read-only context packet before editing files.', st.recon_scout_enabled, true) +
                                switchRow('devtools-review', 'Adversarial review', 'Require independent verification before high-risk chunks merge.', st.adversarial_review_enabled, true) +
                                switchRow('devtools-candidates', 'Speculative candidates', 'Run opt-in candidate attempts in isolated worktrees.', st.speculative_candidates_enabled, true) +
                            '</div>' +
                            '<div class="dt-form-grid">' +
                                '<label class="dt-field"><span class="dt-field-label">Candidate count (1-3)</span><input id="devtools-candidate-count" type="number" min="1" max="3" class="' + INPUT + '" value="' + esc(st.speculative_candidate_count || 2) + '"></label>' +
                                '<label class="dt-field"><span class="dt-field-label">Cost cap USD</span><input id="devtools-candidate-cap" type="number" min="0" step="0.1" class="' + INPUT + '" value="' + esc(st.speculative_cost_cap_usd) + '"></label>' +
                            '</div>' +
                        '</div>' +
                    '</details>' +
                '</div>';

            var msg = body.querySelector('#devtools-msg');
            var calDet = body.querySelector('#devtools-cal-disclosure');
            var engDet = body.querySelector('#devtools-engine-disclosure');
            if (calDet) calDet.addEventListener('toggle', function () { uiState.calOpen = calDet.open; });
            if (engDet) engDet.addEventListener('toggle', function () { uiState.engineOpen = engDet.open; });

            function applyFilter() {
                var q = (uiState.pickerQuery || '').trim().toLowerCase();
                Array.prototype.forEach.call(body.querySelectorAll('.dt-picker-item'), function (item) {
                    var name = item.getAttribute('data-project-name') || '';
                    item.style.display = (!q || name.indexOf(q) >= 0) ? '' : 'none';
                });
            }
            applyFilter();

            function currentRoutineIds() {
                return Array.prototype.slice.call(body.querySelectorAll('[data-devtools-routine-project]'))
                    .filter(function (cb) { return cb.checked; })
                    .map(function (cb) { return Number(cb.value); });
            }

            function save(extra, statusText) {
                var payload = Object.assign({
                    dev_files_enabled: body.querySelector('#devtools-files').checked,
                    dev_browser_enabled: body.querySelector('#devtools-browser').checked,
                    dev_routine_auto_approve_projects: currentRoutineIds(),
                    work_contract_v2_enabled: body.querySelector('#devtools-contract-v2').checked,
                    turn_arbiter_enabled: body.querySelector('#devtools-turn-arbiter').checked,
                    work_readiness_gate_enabled: body.querySelector('#devtools-readiness').checked,
                    trust_kernel_mode: body.querySelector('#devtools-trust-mode').value,
                    trust_verifier_enabled: body.querySelector('#devtools-trust-verifier').checked,
                    trust_sandbox_backend: body.querySelector('#devtools-trust-sandbox').value,
                    recon_scout_enabled: body.querySelector('#devtools-recon').checked,
                    adversarial_review_enabled: body.querySelector('#devtools-review').checked,
                    speculative_candidates_enabled: body.querySelector('#devtools-candidates').checked,
                    speculative_candidate_count: Number(body.querySelector('#devtools-candidate-count').value || 2),
                    speculative_cost_cap_usd: Number(body.querySelector('#devtools-candidate-cap').value || 2),
                    dev_calendar_provider: body.querySelector('#devtools-cal-provider').value,
                    icloud_calendar_name: body.querySelector('#devtools-icloud-cal').value,
                    icloud_apple_id: body.querySelector('#devtools-icloud-id').value,
                    icloud_app_password: body.querySelector('#devtools-icloud-pw').value
                }, extra || {});
                return post('/api/dev-tools/settings', payload).then(function (st2) {
                    return fetch('/api/workflows/studio/trust/health', { cache: 'no-store' })
                        .then(function (r) { return r.ok ? r.json() : {}; }).catch(function () { return {}; })
                        .then(function (health) {
                            draw(st2, projects, health || {}, statusText || '');
                            return st2;
                        });
                });
            }

            var togglePickerBtn = body.querySelector('#devtools-toggle-picker');
            if (togglePickerBtn) {
                togglePickerBtn.addEventListener('click', function () {
                    uiState.pickerOpen = !uiState.pickerOpen;
                    draw(st, projects, trustHealth, '');
                });
            }
            var searchInput = body.querySelector('#devtools-project-search');
            if (searchInput) {
                searchInput.addEventListener('input', function () {
                    uiState.pickerQuery = searchInput.value;
                    applyFilter();
                });
            }
            var clearProjectsBtn = body.querySelector('#devtools-clear-projects');
            if (clearProjectsBtn) {
                clearProjectsBtn.addEventListener('click', function () {
                    save({ dev_routine_auto_approve_projects: [] });
                });
            }
            Array.prototype.forEach.call(body.querySelectorAll('[data-devtools-remove-project]'), function (btn) {
                btn.addEventListener('click', function () {
                    var removeId = Number(btn.getAttribute('data-devtools-remove-project'));
                    var next = currentRoutineIds().filter(function (id) { return id !== removeId; });
                    save({ dev_routine_auto_approve_projects: next });
                });
            });

            ['devtools-files', 'devtools-browser', 'devtools-trust-mode', 'devtools-trust-verifier',
                'devtools-trust-sandbox', 'devtools-contract-v2', 'devtools-turn-arbiter',
                'devtools-readiness', 'devtools-recon', 'devtools-review', 'devtools-candidates',
                'devtools-candidate-count', 'devtools-candidate-cap'].forEach(function (id) {
                var el = body.querySelector('#' + id);
                if (el) el.addEventListener('change', function () { save(); });
            });
            Array.prototype.forEach.call(body.querySelectorAll('[data-devtools-routine-project]'), function (cb) {
                cb.addEventListener('change', function () { save(); });
            });
            body.querySelector('#devtools-save').addEventListener('click', function () {
                if (msg) msg.textContent = 'Saving...';
                save({}, 'Saved');
            });
            body.querySelector('#devtools-test').addEventListener('click', function () {
                if (msg) msg.textContent = 'Testing...';
                save().then(function () { return post('/api/dev-tools/icloud/test'); }).then(function (r) {
                    var m = body.querySelector('#devtools-msg');
                    if (m) m.textContent = r.message || (r.ok ? 'Connected' : 'Failed');
                });
            });
            var clr = body.querySelector('#devtools-clear');
            if (clr) {
                clr.addEventListener('click', function () {
                    save({ icloud_clear: true, icloud_apple_id: '', icloud_app_password: '' }, 'Removed');
                });
            }
            body.querySelector('#devtools-signin').addEventListener('click', function () {
                post('/api/dev-tools/browser/signin').then(function (r) {
                    var m = body.querySelector('#devtools-signin-msg');
                    if (m) m.textContent = r.message || '';
                });
            });
        }
    }

    function open() {
        renderInto(modal('Agent tools'));
    }

    function mountInline() {
        var mount = document.getElementById('advanced-agent-tools-mount');
        if (mount && !mount.dataset.loaded) {
            mount.dataset.loaded = '1';
            renderInto(mount);
        }
    }

    window.openDevToolsSettings = open;

    function init() {
        mountInline();
        var tabBtn = document.querySelector('[data-advanced-subtab="agent_tools"]');
        if (tabBtn) tabBtn.addEventListener('click', mountInline);
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();
})();
