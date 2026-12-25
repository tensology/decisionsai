// Third party > "Development agent tools" card: files / browser toggles, calendar provider,
// iCloud (CalDAV) Apple ID + app-specific password (write-only, never shown), and the
// "sign in once" helper for the dedicated Decisions Chrome profile.
// /api/dev-tools/* calls get the internal token from the base.html fetch wrapper.
(function () {
    'use strict';
    var CARD_ID = 'thirdparty_connect_card_dev_tools';
    var BTN = 'px-3 py-1.5 rounded-md text-xs font-medium bg-[#0d1117] border border-[#565869] text-[#ececf1] hover:border-[#f97316] hover:text-white transition-colors';
    var INPUT = 'w-full rounded-md border border-[#565869] bg-[#0d1117] px-3 py-2 text-sm text-white';
    function esc(s) {
        return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
        });
    }
    function modal(title) {
        if (window.DecisionsUI && typeof window.DecisionsUI.openModal === 'function') {
            return window.DecisionsUI.openModal({ id: 'dev-tools-modal', title: title, size: 'md' }).body;
        }
        var old = document.getElementById('dev-tools-modal'); if (old) old.remove();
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
    function toggle(id, label, help, on) {
        return '<label class="mb-3 flex items-center justify-between gap-4 rounded-lg border border-[#565869] bg-[#111827] p-3 cursor-pointer">' +
            '<span><span class="block text-sm font-medium text-white">' + esc(label) + '</span><span class="block text-xs text-[#9ca3af]">' + esc(help) + '</span></span>' +
            '<input type="checkbox" id="' + id + '" class="h-5 w-5 accent-[#f97316]"' + (on ? ' checked' : '') + '></label>';
    }
    function post(path, body) {
        return fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) }).then(function (r) { return r.json(); });
    }
    function renderInto(body) {
        if (!body) return;
        body.innerHTML = '<p class="text-sm text-[#9ca3af]">Loading...</p>';
        Promise.all([
            fetch('/api/dev-tools/settings', { cache: 'no-store' }).then(function (r) { return r.json(); }),
            fetch('/api/projects', { cache: 'no-store' }).then(function (r) { return r.ok ? r.json() : []; }).catch(function () { return []; }),
            fetch('/api/workflows/studio/trust/health', { cache: 'no-store' }).then(function (r) { return r.ok ? r.json() : {}; }).catch(function () { return {}; })
        ]).then(function (all) { draw(all[0], Array.isArray(all[1]) ? all[1] : [], all[2] || {}); })
            .catch(function () { body.innerHTML = '<p class="text-sm text-red-300">Could not load settings.</p>'; });
        function draw(st, projects, trustHealth) {
            var gateEvents = (trustHealth && trustHealth.gate_events) || {};
            var gateEntries = Object.keys(gateEvents);
            var gateSummary = gateEntries.length
                ? gateEntries.map(function (key) { var row = gateEvents[key] || {}; return key + ': ' + (row.would_deny || 0) + ' would-deny / ' + (row.blocked || 0) + ' blocked'; }).join(' · ')
                : 'No gate evaluations recorded yet.';
            var prov = st.dev_calendar_provider || 'auto';
            var routineIds = (st.dev_routine_auto_approve_projects || []).map(Number);
            var routineHtml = '<div class="mb-4 rounded-lg border border-[#565869] bg-[#111827] p-3"><div class="mb-2 text-sm font-medium text-white">Routine file changes</div>' +
                '<div class="mb-2 text-xs text-[#9ca3af]">Auto-approve overwriting or moving files inside these project folders so ordinary edits do not ask every time. Trash, files outside the project, calendar, browser and client messages still ask. Threads set to Read only always ask.</div>' +
                ((projects || []).length
                    ? projects.map(function (p) {
                        return '<label class="mb-1 flex items-center gap-2 text-sm text-[#ececf1]"><input type="checkbox" class="h-4 w-4 accent-[#f97316]" data-devtools-routine-project value="' + esc(p.id) + '"' + (routineIds.indexOf(Number(p.id)) >= 0 ? ' checked' : '') + '><span>' + esc(p.name || ('Project #' + p.id)) + '</span></label>';
                    }).join('')
                    : '<div class="text-xs text-[#9ca3af]">No projects available.</div>') +
                '</div>';
            body.innerHTML =
                toggle('devtools-files', 'Files', 'Downloads, Desktop, Documents, the project folder and /Volumes. Deletes go to the Trash; trash, move and overwrite ask you first.', st.dev_files_enabled) +
                toggle('devtools-browser', 'Browser', 'One Chrome window using the separate Decisions profile (not your main profile). Off by default; submits and purchases ask you first.', st.dev_browser_enabled) +
                routineHtml +
                '<div class="mb-4 rounded-lg border border-[#565869] bg-[#111827] p-3"><div class="mb-2 text-sm font-medium text-white">Altitude-depth work engine</div>' +
                '<div class="mb-2 text-xs text-[#9ca3af]">Contract altitude/depth, readiness clarification, read-only reconnaissance, adversarial review, and optional candidate tournaments. Turn Arbiter schedules speech/cueing.</div>' +
                '<label class="mb-2 block text-xs text-[#d1d5db]">Trust Kernel mode<select id="devtools-trust-mode" class="' + INPUT + '">' +
                ['off', 'shadow', 'enforce'].map(function (mode) { return '<option value="' + mode + '"' + (mode === (st.trust_kernel_mode || 'off') ? ' selected' : '') + '>' + ({ off: 'Off (legacy)', shadow: 'Shadow (record only)', enforce: 'Enforce (block unverified)' })[mode] + '</option>'; }).join('') +
                '</select></label>' +
                '<p class="mb-2 text-xs text-[#9ca3af]">Trust health (' + esc((trustHealth && trustHealth.mode) || 'off') + '): ' + esc(gateSummary) + '</p>' +
                toggle('devtools-trust-verifier', 'Independent verifier', 'Re-run verification commands, scope-drift and test-integrity checks independently before deep/high-risk chunks merge.', st.trust_verifier_enabled) +
                '<label class="mb-2 block text-xs text-[#d1d5db]">Sandbox backend<select id="devtools-trust-sandbox" class="' + INPUT + '">' +
                ['auto', 'worktree', 'container'].map(function (backend) { return '<option value="' + backend + '"' + (backend === (st.trust_sandbox_backend || 'auto') ? ' selected' : '') + '>' + ({ auto: 'Auto (container for high-risk/read-only)', worktree: 'Local worktree (low-risk)', container: 'Container (docker/podman)' })[backend] + '</option>'; }).join('') +
                '</select></label>' +
                toggle('devtools-contract-v2', 'Work contract v2', 'Track altitude, depth, non-goals, open questions, readiness and turn IDs on work items.', st.work_contract_v2_enabled) +
                toggle('devtools-turn-arbiter', 'Turn Arbiter', 'Serialize speech one speaker at a time and cue/resume responses across dictation/PTT.', st.turn_arbiter_enabled) +
                toggle('devtools-readiness', 'Readiness gate', 'Ask one batched clarification before starting under-specified plan/deep work.', st.work_readiness_gate_enabled) +
                toggle('devtools-recon', 'Reconnaissance scout', 'Read-only bounded Context Packet before edits (files, symbols, callers, tests, invariants).', st.recon_scout_enabled) +
                toggle('devtools-review', 'Adversarial review', 'Require independent verification + review before deep/high-risk chunks merge.', st.adversarial_review_enabled) +
                toggle('devtools-candidates', 'Speculative candidates', 'Opt-in candidate attempts in isolated worktrees for deep/high-risk chunks; only a verified winner merges.', st.speculative_candidates_enabled) +
                '<div class="mb-2 grid grid-cols-2 gap-2"><label class="block text-xs text-[#d1d5db]">Candidate count (1-3)<input id="devtools-candidate-count" type="number" min="1" max="3" class="' + INPUT + '" value="' + esc(st.speculative_candidate_count || 2) + '"></label>' +
                '<label class="block text-xs text-[#d1d5db]">Cost cap USD<input id="devtools-candidate-cap" type="number" min="0" step="0.1" class="' + INPUT + '" value="' + esc(st.speculative_cost_cap_usd) + '"></label></div></div>' +
                '<div class="mb-4 rounded-lg border border-[#565869] bg-[#111827] p-3"><div class="mb-2 text-sm font-medium text-white">Decisions Chrome profile</div>' +
                '<div class="mb-2 text-xs text-[#9ca3af]">Sign in once to the sites the agent should use. Stored in ' + esc(st.browser_profile) + '.</div>' +
                '<button type="button" class="' + BTN + '" id="devtools-signin">Open profile to sign in</button> <span class="text-xs text-[#9ca3af]" id="devtools-signin-msg"></span></div>' +
                '<div class="mb-4 rounded-lg border border-[#565869] bg-[#111827] p-3"><div class="mb-2 text-sm font-medium text-white">Calendar</div>' +
                '<label class="mb-2 block text-xs text-[#d1d5db]">Provider <select id="devtools-cal-provider" class="' + INPUT + '">' +
                ['auto', 'google', 'icloud'].map(function (p) { return '<option value="' + p + '"' + (p === prov ? ' selected' : '') + '>' + ({ auto: 'Auto (Google if linked, else iCloud)', google: 'Google', icloud: 'iCloud' })[p] + '</option>'; }).join('') + '</select></label>' +
                '<label class="mb-2 block text-xs text-[#d1d5db]">Apple ID ' + (st.icloud_apple_id_set ? '(saved: ' + esc(st.icloud_apple_id_masked) + ')' : '') +
                '<input id="devtools-icloud-id" type="email" autocomplete="off" class="' + INPUT + '" placeholder="' + (st.icloud_apple_id_set ? 'Leave blank to keep' : 'name@icloud.com') + '"></label>' +
                '<label class="mb-2 block text-xs text-[#d1d5db]">App-specific password ' + (st.icloud_app_password_set ? '(saved)' : '') +
                '<input id="devtools-icloud-pw" type="password" autocomplete="new-password" class="' + INPUT + '" placeholder="' + (st.icloud_app_password_set ? '••••••••  (leave blank to keep)' : 'xxxx-xxxx-xxxx-xxxx') + '"></label>' +
                '<div class="mb-2 text-xs text-[#9ca3af]">Create one at account.apple.com -> Sign-In and Security -> App-Specific Passwords.</div>' +
                '<label class="mb-2 block text-xs text-[#d1d5db]">iCloud calendar name (optional)<input id="devtools-icloud-cal" class="' + INPUT + '" value="' + esc(st.icloud_calendar_name) + '" placeholder="First calendar"></label>' +
                '<div class="flex flex-wrap gap-2"><button type="button" class="' + BTN + '" id="devtools-save">Save</button><button type="button" class="' + BTN + '" id="devtools-test">Test iCloud</button>' +
                (st.icloud_apple_id_set ? '<button type="button" class="' + BTN + '" id="devtools-clear">Remove iCloud</button>' : '') +
                '<span class="text-xs text-[#9ca3af]" id="devtools-msg"></span></div></div>';
            var msg = body.querySelector('#devtools-msg');
            function save(extra) {
                var routineProjects = Array.prototype.slice.call(body.querySelectorAll('[data-devtools-routine-project]'))
                    .filter(function (cb) { return cb.checked; })
                    .map(function (cb) { return Number(cb.value); });
                var payload = Object.assign({
                    dev_files_enabled: body.querySelector('#devtools-files').checked,
                    dev_browser_enabled: body.querySelector('#devtools-browser').checked,
                    dev_routine_auto_approve_projects: routineProjects,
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
                        .then(function (health) { draw(st2, projects, health || {}); return st2; });
                });
            }
            body.querySelector('#devtools-files').addEventListener('change', function () { save(); });
            body.querySelector('#devtools-browser').addEventListener('change', function () { save(); });
            body.querySelector('#devtools-trust-mode').addEventListener('change', function () { save(); });
            body.querySelector('#devtools-trust-verifier').addEventListener('change', function () { save(); });
            body.querySelector('#devtools-trust-sandbox').addEventListener('change', function () { save(); });
            ['devtools-contract-v2', 'devtools-turn-arbiter', 'devtools-readiness', 'devtools-recon', 'devtools-review', 'devtools-candidates'].forEach(function (id) {
                var el = body.querySelector('#' + id);
                if (el) el.addEventListener('change', function () { save(); });
            });
            Array.prototype.forEach.call(body.querySelectorAll('[data-devtools-routine-project]'), function (cb) {
                cb.addEventListener('change', function () { save(); });
            });
            body.querySelector('#devtools-save').addEventListener('click', function () { msg.textContent = 'Saving...'; save().then(function () { var m = body.querySelector('#devtools-msg'); if (m) m.textContent = 'Saved'; }); });
            body.querySelector('#devtools-test').addEventListener('click', function () {
                msg.textContent = 'Testing...';
                save().then(function () { return post('/api/dev-tools/icloud/test'); }).then(function (r) { var m = body.querySelector('#devtools-msg'); if (m) m.textContent = r.message || (r.ok ? 'Connected' : 'Failed'); });
            });
            var clr = body.querySelector('#devtools-clear');
            if (clr) clr.addEventListener('click', function () { save({ icloud_clear: true, icloud_apple_id: '', icloud_app_password: '' }); });
            body.querySelector('#devtools-signin').addEventListener('click', function () {
                post('/api/dev-tools/browser/signin').then(function (r) { body.querySelector('#devtools-signin-msg').textContent = r.message || ''; });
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
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init); else init();
})();
