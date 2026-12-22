(function() {
    'use strict';

    var _forceShowSetup = false;
    var _lastStatusData = null;
    var _liveProviders = [];
    var _liveModels = [];
    var _currentProfile = 'balanced';
    var _awaitingMacPermissionFocus = false;

    var _PROFILE_PRESETS = {
        reflex: {
            hint: 'Fastest: 5.0s warm socket + <15ms AX menu/local reflexes + speculative click + predictive cursor + ROI crop.',
            socket_mode: 'turn_scoped',
            idle_sleep_s: 5.0,
            capture_max_width: 1280,
            zero_idle_frames: true,
            local_reflexes: true,
            predictive_cursor: true,
            roi_crop_enabled: true,
            deictic_mouse_enabled: true,
            menubar_reflexes_enabled: true
        },
        balanced: {
            hint: 'Balanced: 3.5s idle sleep + ANE OCR + AX menu reflexes + deictic mouse + ROI smart crop.',
            socket_mode: 'turn_scoped',
            idle_sleep_s: 3.5,
            capture_max_width: 1280,
            zero_idle_frames: true,
            local_reflexes: true,
            predictive_cursor: true,
            roi_crop_enabled: true,
            deictic_mouse_enabled: true,
            menubar_reflexes_enabled: true
        },
        saver: {
            hint: 'Lowest spend: 2.0s aggressive idle sleep + 960px + ROI crop + 0-fps idle + $0 local reflexes.',
            socket_mode: 'turn_scoped',
            idle_sleep_s: 2.0,
            capture_max_width: 960,
            zero_idle_frames: true,
            local_reflexes: true,
            predictive_cursor: false,
            roi_crop_enabled: true,
            deictic_mouse_enabled: true,
            menubar_reflexes_enabled: true
        }
    };

    var _REMEDIATION_MAP = {
        accessibility_permission: { action: 'open_accessibility', label: 'Open Settings' },
        screen_recording_permission: { action: 'open_screen_recording', label: 'Open Settings' },
        ane_ocr_grounder: { action: 'build_ane_ocr', label: 'Build ANE' }
    };

    function _fmtUsd(val) {
        var n = Number(val);
        if (!isFinite(n) || n < 0) return '-';
        if (n === 0) return '$0.00';
        if (n < 0.01) return '$' + n.toFixed(4);
        return '$' + n.toFixed(2);
    }

    function _syncCapInputState() {
        var noAuto = document.getElementById('live_no_auto_stop');
        var capInp = document.getElementById('live_budget_cap_usd');
        var capWrap = document.getElementById('live_budget_cap_wrap');
        var disabled = !!(noAuto && noAuto.checked);
        if (capInp) capInp.disabled = disabled;
        if (capWrap) capWrap.style.opacity = disabled ? '0.45' : '1';

        var ttsOn = document.getElementById('live_tts_enabled');
        var routeChk = document.getElementById('live_tts_route_agent');
        var routeWrap = document.getElementById('live_tts_route_agent_wrap');
        var routeDisabled = !(ttsOn && ttsOn.checked);
        if (routeChk) routeChk.disabled = routeDisabled;
        if (routeWrap) routeWrap.style.opacity = routeDisabled ? '0.5' : '1';
    }

    function _renderProfileButtons(profile) {
        _currentProfile = profile || 'balanced';
        document.querySelectorAll('#live_profile_group .live-profile-btn').forEach(function(btn) {
            var active = btn.getAttribute('data-live-profile') === _currentProfile;
            btn.setAttribute('aria-checked', active ? 'true' : 'false');
            btn.classList.toggle('is-active', active);
        });
        var hint = document.getElementById('basejump_profile_hint');
        var preset = _PROFILE_PRESETS[_currentProfile];
        if (hint && preset) {
            hint.textContent = preset.hint;
        }
    }

    function _renderKeyNotice(providerId) {
        var notice = document.getElementById('live_key_notice');
        if (!notice || !_liveProviders.length) return;
        var prov = _liveProviders.find(function(p) { return p.id === providerId; });
        if (prov && !prov.configured) {
            notice.textContent = prov.name + ' API key is not configured. Add it in Third Party Vendors.';
            notice.hidden = false;
        } else if (!_liveProviders.some(function(p) { return p.configured; })) {
            notice.textContent = 'No Live provider API key is configured. Add a Gemini, OpenRouter, or OpenAI key.';
            notice.hidden = false;
        } else {
            notice.textContent = '';
            notice.hidden = true;
        }
    }

    function _populateModelsForProvider(providerId, selectedModel) {
        var modSel = document.getElementById('live_model');
        if (!modSel) return;
        var rows = _liveModels.filter(function(m) { return m.provider === providerId; });
        modSel.innerHTML = '';
        rows.forEach(function(m) {
            var opt = document.createElement('option');
            opt.value = m.model;
            opt.textContent = m.label || m.model;
            modSel.appendChild(opt);
        });
        if (selectedModel && rows.some(function(m) { return m.model === selectedModel; })) {
            modSel.value = selectedModel;
        } else if (rows.length) {
            modSel.selectedIndex = 0;
        }
        modSel.disabled = rows.length === 0;
        _renderKeyNotice(providerId);
    }

    function _hydrateCatalog(data) {
        if (!data || !Array.isArray(data.live_providers)) return;
        _liveProviders = data.live_providers;
        _liveModels = Array.isArray(data.live_models) ? data.live_models : [];
        var provSel = document.getElementById('live_provider');
        if (!provSel) return;
        var desiredProv = data.live_provider || data.effective_provider || provSel.value || '';
        var desiredMod = data.live_model || data.effective_model || '';

        provSel.innerHTML = '';
        _liveProviders.forEach(function(p) {
            var opt = document.createElement('option');
            opt.value = p.id;
            opt.textContent = p.configured ? p.name : (p.name + ' (key missing)');
            provSel.appendChild(opt);
        });
        if (desiredProv && _liveProviders.some(function(p) { return p.id === desiredProv; })) {
            provSel.value = desiredProv;
        }
        _populateModelsForProvider(provSel.value, desiredMod);
    }

    function _renderPricingAndComparison(pricing, billingUrl) {
        pricing = pricing || {};
        var billingLink = document.getElementById('basejump_billing_link');
        if (billingLink && billingUrl) billingLink.href = billingUrl;

        var tierEl = document.getElementById('basejump_pricing_tier');
        var tokEl = document.getElementById('basejump_rate_tokens');
        var sockEl = document.getElementById('basejump_rate_socket');
        var spendEl = document.getElementById('basejump_recent_spend');

        var sockPerMin = Number(pricing.socket_per_min_usd || 0);
        var isLocal = (pricing.input_per_1m == null && pricing.output_per_1m == null);

        if (tierEl) {
            tierEl.textContent = pricing.tier_label || (pricing.provider ? (pricing.provider + ' live rates') : 'Dynamic');
        }
        if (tokEl) {
            tokEl.textContent = isLocal
                ? 'Local / $0.00'
                : (_fmtUsd(pricing.input_per_1m) + ' / ' + _fmtUsd(pricing.output_per_1m) + ' per 1M');
        }
        if (sockEl) {
            sockEl.textContent = sockPerMin > 0 ? (_fmtUsd(sockPerMin) + ' / min') : 'Local / $0.00';
        }
        if (spendEl) {
            var runsCount = Number(pricing.recent_runs_count || 0);
            spendEl.textContent = _fmtUsd(pricing.recent_spend_usd || 0) + ' (' + runsCount + ' run' + (runsCount === 1 ? '' : 's') + ')';
        }

        // Dynamic comparison table numbers based on real socket_per_min_usd rate
        var effectivePerMin = sockPerMin > 0 ? sockPerMin : 0.105;
        var cont3m = isLocal ? 0 : effectivePerMin * 3.0;
        var contHr = isLocal ? 0 : effectivePerMin * 60.0;
        var turn3m = isLocal ? 0 : cont3m * 0.10;
        var turnHr = isLocal ? 0 : contHr * 0.10;

        var elCont3m = document.getElementById('bj_cmp_cont_3m');
        var elContHr = document.getElementById('bj_cmp_cont_hr');
        var elTurn3m = document.getElementById('bj_cmp_turn_3m');
        var elTurnHr = document.getElementById('bj_cmp_turn_hr');
        if (elCont3m) elCont3m.textContent = _fmtUsd(cont3m);
        if (elContHr) elContHr.textContent = _fmtUsd(contHr) + ' / hr';
        if (elTurn3m) elTurn3m.textContent = isLocal ? '$0.00' : ('~' + _fmtUsd(turn3m));
        if (elTurnHr) elTurnHr.textContent = isLocal ? '$0.00 / hr' : ('~' + _fmtUsd(turnHr) + ' / hr');

        // Highlight the active row + update callout copy
        var sockModeSel = document.getElementById('live_socket_mode');
        var activeMode = (sockModeSel && sockModeSel.value) || 'turn_scoped';
        var rowCont = document.getElementById('bj_row_continuous');
        var rowTurn = document.getElementById('bj_row_turn_scoped');
        var rowLocal = document.getElementById('bj_row_local');
        if (rowCont) rowCont.classList.toggle('is-active-row', !isLocal && activeMode === 'continuous');
        if (rowTurn) rowTurn.classList.toggle('is-active-row', !isLocal && activeMode === 'turn_scoped');
        if (rowLocal) rowLocal.classList.toggle('is-active-row', isLocal);

        var headEl = document.getElementById('bj_callout_headline');
        var subEl = document.getElementById('bj_callout_sub');
        var noAuto = document.getElementById('live_no_auto_stop');
        var stopNote = (noAuto && noAuto.checked) ? 'Never auto-stop is ON (cost summary shows when you stop).' : 'Auto-stop cap is active.';
        if (headEl && subEl) {
            if (isLocal) {
                headEl.textContent = '100% Local Execution Active ($0.00 cloud spend)';
                subEl.textContent = stopNote;
            } else if (activeMode === 'turn_scoped') {
                headEl.textContent = 'Turn-Scoped On-Speech + Local ANE OCR Active (~90% lower cost)';
                subEl.textContent = 'Saves ~' + _fmtUsd(cont3m - turn3m) + ' per 3-minute session vs. Always-On Video Socket. ' + stopNote;
            } else {
                headEl.textContent = 'Always-On Video Socket Active (Highest responsiveness, ~' + _fmtUsd(contHr) + '/hr)';
                subEl.textContent = 'Switch Socket Lifecycle to Turn-Scoped On-Speech to cut idle socket burn by ~90%. ' + stopNote;
            }
        }
    }

    async function _runRemediation(action, triggerBtn) {
        if (!action) return;
        var origText = triggerBtn ? triggerBtn.textContent : '';
        if (triggerBtn) {
            triggerBtn.disabled = true;
            triggerBtn.textContent = action === 'build_ane_ocr' ? 'Building...' : 'Opening...';
        }
        try {
            var resp = await fetch('/api/basejump-remediate', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ action: action })
            });
            var data = await resp.json();
            if (data && data.doctor) _renderDoctorChecks(data.doctor);
            if (action === 'open_accessibility' || action === 'open_screen_recording') {
                _awaitingMacPermissionFocus = true;
            }
            if (typeof window.showNotification === 'function') {
                window.showNotification(
                    data && data.ok ? (data.message || 'Done') : (data && data.error ? data.error : 'Action failed'),
                    data && data.ok ? 'success' : 'error'
                );
            }
        } catch (err) {
            console.warn('Remediation failed:', err);
        } finally {
            if (triggerBtn) {
                triggerBtn.disabled = false;
                triggerBtn.textContent = origText;
            }
        }
    }

    function _renderDoctorChecks(doctor) {
        var host = document.getElementById('basejump_doctor_checks');
        if (!host) return;
        host.innerHTML = '';
        var checks = (doctor && Array.isArray(doctor.checks)) ? doctor.checks : [];
        if (!checks.length) {
            host.textContent = 'No readiness checks available.';
            return;
        }
        checks.forEach(function(chk) {
            var pill = document.createElement('span');
            var ok = !!chk.ok;
            var opt = !!chk.optional;
            pill.className = 'bj-badge ' + (ok ? 'bj-badge-ok' : (opt ? 'bj-badge-warn' : 'bj-badge-err'));
            pill.title = chk.fix || chk.detail || '';
            var label = String(chk.name || '').replace(/_/g, ' ');
            var txt = document.createElement('span');
            txt.textContent = (ok ? 'OK: ' : (opt ? 'Warning: ' : 'Action needed: ')) + label;
            pill.appendChild(txt);

            var rem = !ok ? _REMEDIATION_MAP[chk.name] : null;
            if (rem) {
                var btn = document.createElement('button');
                btn.type = 'button';
                btn.className = 'rounded bg-[#f97316] hover:bg-[#fb923c] text-[#0d1642] px-2 py-0.5 text-xs font-semibold transition-colors';
                btn.textContent = rem.label;
                btn.addEventListener('click', function() { _runRemediation(rem.action, btn); });
                pill.appendChild(btn);
            }
            host.appendChild(pill);
        });
    }

    function _syncViewVisibility() {
        var configured = !!(_lastStatusData && _lastStatusData.configured);
        var setupView = document.getElementById('basejump_setup_view');
        var configView = document.getElementById('basejump_config_view');
        var toggleBtn = document.getElementById('basejump_toggle_setup_btn');

        var showSetup = (!configured) || _forceShowSetup;
        if (setupView) {
            setupView.hidden = !showSetup;
            setupView.style.display = showSetup ? '' : 'none';
        }
        if (configView) {
            var showConfig = configured && !_forceShowSetup;
            configView.hidden = !showConfig;
            configView.style.display = showConfig ? '' : 'none';
        }
        if (toggleBtn) {
            toggleBtn.hidden = !configured;
            toggleBtn.style.display = configured ? '' : 'none';
            toggleBtn.textContent = _forceShowSetup ? 'Back to settings' : 'Setup guide';
        }
    }

    function _applyStatusPayload(data) {
        _lastStatusData = data || {};
        var badge = document.getElementById('basejump_status_badge');
        var summary = document.getElementById('basejump_effective_summary');

        var configured = !!(data && data.configured);
        if (badge) {
            badge.textContent = configured ? 'Active & configured' : 'Setup required';
            badge.className = 'bj-badge ' + (configured ? 'bj-badge-ok' : 'bj-badge-warn');
            badge.style.borderRadius = '999px';
        }
        if (summary) {
            summary.textContent = configured
                ? (data.effective_label || (data.effective_provider + ' / ' + data.effective_model))
                : 'Add a Gemini, OpenAI, or OpenRouter API key to activate';
        }

        _hydrateCatalog(data);
        _syncViewVisibility();

        var setChk = function(id, val, defVal) {
            var el = document.getElementById(id);
            if (el) el.checked = (typeof val === 'boolean') ? val : defVal;
        };
        var setVal = function(id, val) {
            var el = document.getElementById(id);
            if (el && val != null) el.value = String(val);
        };

        setChk('live_tts_enabled', data.live_tts_enabled, false);
        setChk('live_tts_route_agent', data.live_tts_route_agent, false);
        setChk('live_voice_captions_enabled', data.live_voice_captions_enabled, false);
        setChk('live_screen_annotations_enabled', data.live_screen_annotations_enabled, true);
        var routeHint = document.getElementById('live_tts_route_agent_hint');
        if (routeHint && data.agent_tts_provider) {
            routeHint.textContent = 'Routes text replies to your Agent TTS (' + data.agent_tts_provider + ') instead of Gemini native audio, cutting live voice output cost.';
        }
        setChk('live_no_auto_stop', data.live_no_auto_stop, true);
        setChk('live_zero_idle_frames', data.live_zero_idle_frames, true);
        setChk('live_local_reflexes', data.live_local_reflexes, true);
        setChk('live_predictive_cursor', data.live_predictive_cursor, true);
        setChk('live_roi_crop_enabled', data.live_roi_crop_enabled, true);
        setChk('live_deictic_mouse_enabled', data.live_deictic_mouse_enabled, true);
        setChk('live_menubar_reflexes_enabled', data.live_menubar_reflexes_enabled, true);
        setVal('live_socket_mode', data.live_socket_mode || 'turn_scoped');
        setVal('live_idle_sleep_s', data.live_idle_sleep_s != null ? Number(data.live_idle_sleep_s).toFixed(1) : '3.5');
        setVal('live_capture_max_width', data.live_capture_max_width || 1280);
        setVal('live_confirm_policy', data.live_confirm_policy || 'destructive');
        if (data.live_budget_cap_usd != null) {
            setVal('live_budget_cap_usd', Number(data.live_budget_cap_usd).toFixed(2));
        }
        var telEl = document.getElementById('basejump_telemetry_summary');
        if (telEl) {
            var tel = data.telemetry || {};
            if (tel.sample_count > 0 && tel.p50_ms != null) {
                var locPart = tel.local_ratio_pct != null ? (' / ' + tel.local_ratio_pct + '% $0') : '';
                telEl.textContent = 'p50 ' + tel.p50_ms + 'ms' + locPart;
            } else {
                telEl.textContent = 'No runs yet';
            }
        }
        _syncCapInputState();
        _renderProfileButtons(data.live_profile || 'balanced');
        _renderPricingAndComparison(data.pricing, data.billing_url);
        _renderDoctorChecks(data.doctor);
    }

    async function saveBaseJumpSettings() {
        try {
            var valOf = function(id) { var el = document.getElementById(id); return el ? el.value : undefined; };
            var chkOf = function(id) { var el = document.getElementById(id); return el ? Boolean(el.checked) : undefined; };

            var payload = {
                live_provider: valOf('live_provider'),
                live_model: valOf('live_model'),
                live_tts_enabled: chkOf('live_tts_enabled'),
                live_tts_route_agent: chkOf('live_tts_route_agent'),
                live_voice_captions_enabled: chkOf('live_voice_captions_enabled'),
                live_screen_annotations_enabled: chkOf('live_screen_annotations_enabled'),
                live_profile: _currentProfile,
                live_confirm_policy: valOf('live_confirm_policy'),
                live_budget_cap_usd: Number(valOf('live_budget_cap_usd')),
                live_no_auto_stop: chkOf('live_no_auto_stop'),
                live_socket_mode: valOf('live_socket_mode'),
                live_idle_sleep_s: Number(valOf('live_idle_sleep_s')),
                live_capture_max_width: Number(valOf('live_capture_max_width')),
                live_zero_idle_frames: chkOf('live_zero_idle_frames'),
                live_local_reflexes: chkOf('live_local_reflexes'),
                live_predictive_cursor: chkOf('live_predictive_cursor'),
                live_roi_crop_enabled: chkOf('live_roi_crop_enabled'),
                live_deictic_mouse_enabled: chkOf('live_deictic_mouse_enabled'),
                live_menubar_reflexes_enabled: chkOf('live_menubar_reflexes_enabled')
            };
            _syncCapInputState();
            var summary = document.getElementById('basejump_effective_summary');
            if (summary && payload.live_provider && payload.live_model) {
                summary.textContent = payload.live_provider + ' / ' + payload.live_model;
            }
            if (_lastStatusData && _lastStatusData.pricing) {
                _renderPricingAndComparison(_lastStatusData.pricing, _lastStatusData.billing_url);
            }
            var resp = await fetch('/api/basejump-settings', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload)
            });
            if (resp.ok) {
                var saved = await resp.json();
                if (saved && saved.pricing) {
                    if (_lastStatusData) _lastStatusData.pricing = saved.pricing;
                    _renderPricingAndComparison(saved.pricing, saved.billing_url);
                }
                if (typeof window.showNotification === 'function') {
                    window.showNotification(
                        saved && saved.hot_applied ? 'Basejump Live settings saved & hot-applied' : 'Basejump Live settings saved',
                        'success'
                    );
                }
            }
        } catch (err) {
            console.warn('Could not save Basejump Live settings:', err);
        }
    }

    async function runBaseJumpBenchmark() {
        var btn = document.getElementById('basejump_benchmark_btn');
        var box = document.getElementById('basejump_benchmark_result');
        if (btn) {
            btn.disabled = true;
            btn.textContent = 'Running test...';
        }
        try {
            var resp = await fetch('/api/basejump-benchmark', { method: 'POST' });
            var data = await resp.json();
            if (box) {
                box.hidden = false;
                box.style.display = '';
                var parts = [];
                if (data.capture_ms != null) parts.push('Capture: ' + data.capture_ms + 'ms');
                if (data.ane_ocr_ms != null) parts.push('ANE OCR: ' + data.ane_ocr_ms + 'ms (' + (data.ane_boxes || 0) + ' boxes)');
                if (data.ax_ms != null) parts.push('AX: ' + data.ax_ms + 'ms');
                if (data.menubar_ms != null) parts.push('MenuBar: ' + data.menubar_ms + 'ms (' + (data.menubar_items || 0) + ' items)');
                if (data.deictic_ms != null) parts.push('Pointer: ' + data.deictic_ms + 'ms');
                parts.push('Total: ' + (data.total_local_ms != null ? data.total_local_ms + 'ms' : '-'));
                box.textContent = parts.join('   |   ');
            }
        } catch (err) {
            if (box) {
                box.hidden = false;
                box.style.display = '';
                box.textContent = 'Speed test failed: ' + err;
            }
        } finally {
            if (btn) {
                btn.disabled = false;
                btn.textContent = 'Run local speed test';
            }
        }
    }

    async function loadBaseJumpSettings(opts) {
        opts = opts || {};
        try {
            var qs = new URLSearchParams();
            if (opts.forceDoctor) qs.set('force_doctor', '1');
            var url = '/api/basejump-status' + (qs.toString() ? ('?' + qs.toString()) : '');
            var resp = await fetch(url);
            if (!resp.ok) return;
            var data = await resp.json();
            _applyStatusPayload(data);
        } catch (err) {
            console.warn('Could not load Basejump Live status:', err);
        }
    }

    function _isBaseJumpTabActive() {
        var pane = document.getElementById('tab-basejump');
        if (!pane) return true;
        return pane.classList.contains('active') || window.location.hash === '#basejump';
    }

    function _initBaseJumpSettings() {
        var toggleBtn = document.getElementById('basejump_toggle_setup_btn');
        if (toggleBtn && toggleBtn.dataset.bjBound !== '1') {
            toggleBtn.dataset.bjBound = '1';
            toggleBtn.addEventListener('click', function() {
                _forceShowSetup = !_forceShowSetup;
                _syncViewVisibility();
            });
        }
        var vendorsBtn = document.getElementById('basejump_goto_vendors_btn');
        if (vendorsBtn && vendorsBtn.dataset.bjBound !== '1') {
            vendorsBtn.dataset.bjBound = '1';
            vendorsBtn.addEventListener('click', function() {
                if (typeof window.switchTab === 'function') window.switchTab('thirdparty');
            });
        }
        var refreshBtn = document.getElementById('basejump_refresh_status_btn');
        if (refreshBtn && refreshBtn.dataset.bjBound !== '1') {
            refreshBtn.dataset.bjBound = '1';
            refreshBtn.addEventListener('click', function() { loadBaseJumpSettings({ forceDoctor: true }); });
        }
        var benchBtn = document.getElementById('basejump_benchmark_btn');
        if (benchBtn && benchBtn.dataset.bjBound !== '1') {
            benchBtn.dataset.bjBound = '1';
            benchBtn.addEventListener('click', runBaseJumpBenchmark);
        }

        var provSel = document.getElementById('live_provider');
        if (provSel && provSel.dataset.bjBound !== '1') {
            provSel.dataset.bjBound = '1';
            provSel.addEventListener('change', function() {
                _populateModelsForProvider(provSel.value, '');
                saveBaseJumpSettings();
            });
        }

        [
            'live_model', 'live_tts_enabled', 'live_tts_route_agent',
            'live_voice_captions_enabled', 'live_screen_annotations_enabled',
            'live_confirm_policy', 'live_budget_cap_usd',
            'live_no_auto_stop', 'live_socket_mode', 'live_idle_sleep_s',
            'live_capture_max_width', 'live_zero_idle_frames', 'live_local_reflexes', 'live_predictive_cursor',
            'live_roi_crop_enabled', 'live_deictic_mouse_enabled', 'live_menubar_reflexes_enabled'
        ].forEach(function(id) {
            var el = document.getElementById(id);
            if (el && el.dataset.bjBound !== '1') {
                el.dataset.bjBound = '1';
                el.addEventListener('change', saveBaseJumpSettings);
            }
        });

        document.querySelectorAll('#live_profile_group .live-profile-btn').forEach(function(btn) {
            if (btn.dataset.bjBound !== '1') {
                btn.dataset.bjBound = '1';
                btn.addEventListener('click', function() {
                    var nextProf = btn.getAttribute('data-live-profile') || 'balanced';
                    var preset = _PROFILE_PRESETS[nextProf];
                    if (preset) {
                        var sm = document.getElementById('live_socket_mode');
                        var sl = document.getElementById('live_idle_sleep_s');
                        var cw = document.getElementById('live_capture_max_width');
                        var zi = document.getElementById('live_zero_idle_frames');
                        var lr = document.getElementById('live_local_reflexes');
                        var pc = document.getElementById('live_predictive_cursor');
                        var rc = document.getElementById('live_roi_crop_enabled');
                        var dm = document.getElementById('live_deictic_mouse_enabled');
                        var mb = document.getElementById('live_menubar_reflexes_enabled');
                        if (sm) sm.value = preset.socket_mode;
                        if (sl) sl.value = Number(preset.idle_sleep_s).toFixed(1);
                        if (cw) cw.value = String(preset.capture_max_width);
                        if (zi) zi.checked = preset.zero_idle_frames;
                        if (lr) lr.checked = preset.local_reflexes;
                        if (pc) pc.checked = preset.predictive_cursor;
                        if (rc) rc.checked = preset.roi_crop_enabled;
                        if (dm) dm.checked = preset.deictic_mouse_enabled;
                        if (mb) mb.checked = preset.menubar_reflexes_enabled;
                    }
                    _renderProfileButtons(nextProf);
                    saveBaseJumpSettings();
                });
            }
        });

        window.addEventListener('focus', function() {
            if (_awaitingMacPermissionFocus) {
                _awaitingMacPermissionFocus = false;
                loadBaseJumpSettings({ forceDoctor: true });
            }
        });

        if (_isBaseJumpTabActive()) {
            loadBaseJumpSettings();
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', _initBaseJumpSettings);
    } else {
        _initBaseJumpSettings();
    }

    window.loadBaseJumpSettings = loadBaseJumpSettings;
    window.saveBaseJumpSettings = saveBaseJumpSettings;
    window.runBaseJumpBenchmark = runBaseJumpBenchmark;
})();
