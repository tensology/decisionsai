/**
 * Shared DecisionsLLMPicker & Upgraded Benchmark Leaderboard Modal
 * Single source of truth for provider/model dropdowns, capability filtering,
 * cross-provider hygiene, interactive Cost-vs-Quality scatter chart,
 * independent benchmark metrics, and cross-provider pricing comparison.
 */
(function () {
    'use strict';

    var IMAGE_CAPABLE_PROVIDERS = { ollama: 1, openai: 1, openrouter: 1, gemini: 1, pixazo: 1, kie: 1 };
    var OPTIONAL_TYPES = { workflow: 1, computer_use: 1, video: 1 };
    var EMPTY_LABELS = {
        workflow: 'Inherit from Coding',
        computer_use: 'Disabled (accessibility tree only)',
        video: 'Disabled',
    };
    var CLOUD_ONLY_MODEL_RE = /^(gpt-|o[1345]-|astra|claude-|gemini-|openai\/|anthropic\/|google\/|deepseek\/|x-ai\/|mistralai\/)/i;
    var PROVIDER_COLORS = {
        openai: '#38bdf8',
        anthropic: '#fb923c',
        google: '#4ade80',
        gemini: '#4ade80',
        deepseek: '#a78bfa',
        openrouter: '#f472b6',
        kilocode: '#facc15',
        kilo: '#facc15',
        groq: '#2dd4bf',
        nvidia: '#84cc16',
        ollama: '#94a3b8',
        meta: '#60a5fa',
        xai: '#f87171',
    };

    var providerCache = { base: null, media: null };
    var modelCache = new Map();
    var modalState = null;

    function esc(text) {
        var div = document.createElement('div');
        div.textContent = text == null ? '' : String(text);
        return div.innerHTML;
    }

    function ensureStyles() {
        if (document.querySelector('link[href*="llm_picker.css"]')) return;
        var link = document.createElement('link');
        link.rel = 'stylesheet';
        link.href = '/static/shared/css/llm_picker.css?v=20261216';
        document.head.appendChild(link);
    }

    function flushCache() {
        providerCache.base = null;
        providerCache.media = null;
        modelCache.clear();
    }

    async function fetchAvailableProviders(type, opts) {
        opts = opts || {};
        if (opts.force) flushCache();
        if (!providerCache.base) {
            providerCache.base = fetch('/api/llms/available-providers')
                .then(function (r) { return r.ok ? r.json() : { providers: [] }; })
                .then(function (d) { return d.providers || []; })
                .catch(function () { return []; });
        }
        var needsMedia = type === 'image' || type === 'video';
        if (needsMedia && !providerCache.media) {
            providerCache.media = fetch('/api/llms/available-media-providers')
                .then(function (r) { return r.ok ? r.json() : { providers: [] }; })
                .then(function (d) { return d.providers || []; })
                .catch(function () { return []; });
        }
        var base = await providerCache.base;
        var media = needsMedia ? await providerCache.media : [];
        if (type === 'video') return media.slice();
        if (type === 'image') {
            var seen = {};
            return base.concat(media).filter(function (p) {
                var pid = String((p && p.id) || '').toLowerCase();
                if (!IMAGE_CAPABLE_PROVIDERS[pid] || seen[pid]) return false;
                seen[pid] = 1;
                return true;
            });
        }
        return base.slice();
    }

    async function fetchModels(type, provider, opts) {
        opts = opts || {};
        var t = String(type || 'conversational').toLowerCase();
        var p = String(provider || '').toLowerCase();
        if (!p) return { models: [], empty_reason: 'disabled' };
        var key = t + '::' + p;
        if (opts.force) modelCache.delete(key);
        if (!modelCache.has(key)) {
            modelCache.set(
                key,
                fetch('/api/llms/models?type=' + encodeURIComponent(t) + '&provider=' + encodeURIComponent(p))
                    .then(function (r) { return r.ok ? r.json() : { models: [], empty_reason: 'error' }; })
                    .catch(function () { return { models: [], empty_reason: 'error' }; })
            );
        }
        return modelCache.get(key);
    }

    function populateProviderSelect(selectEl, providers, opts) {
        if (!selectEl) return '';
        opts = opts || {};
        var type = String(opts.type || '').toLowerCase();
        var optional = opts.optional !== undefined ? !!opts.optional : !!OPTIONAL_TYPES[type];
        var emptyLabel = opts.emptyLabel || EMPTY_LABELS[type] || 'Disabled';
        var html = '';
        if (optional) {
            html += '<option value="">' + esc(emptyLabel) + '</option>';
        }
        if (providers && providers.length) {
            html += providers.map(function (p) {
                return '<option value="' + esc(p.id) + '">' + esc(p.name || p.id) + '</option>';
            }).join('');
        } else if (!optional) {
            html = '<option value="ollama">Ollama</option>';
        }
        selectEl.innerHTML = html;
        return selectEl.value || '';
    }

    function populateModelSelect(selectEl, payload, opts) {
        if (!selectEl) return '';
        opts = opts || {};
        var type = String(opts.type || 'conversational').toLowerCase();
        var provider = String(opts.provider || '').toLowerCase();
        var selectedModel = String(opts.selectedModel || '').trim();
        var providerMismatch = !!opts.providerMismatch;
        var notify = typeof opts.notify === 'function' ? opts.notify : null;

        if (!provider) {
            selectEl.innerHTML = '<option value="">Disabled (select a provider first)</option>';
            selectEl.value = '';
            selectEl.disabled = true;
            return '';
        }

        selectEl.disabled = false;
        var models = (payload && payload.models) || [];
        var emptyReason = (payload && payload.empty_reason) || '';
        selectEl.innerHTML = '<option value="">Select model...</option>';

        if (!models.length) {
            var opt = document.createElement('option');
            opt.value = '';
            opt.disabled = true;
            if (provider === 'ollama') {
                opt.textContent = 'No ' + type + ' models found in Ollama';
            } else if (emptyReason === 'missing_key') {
                opt.textContent = 'Configure ' + provider + ' API key in Third Party Vendors';
                if (notify) notify(provider + ' API key not configured. Go to Third Party Vendors.', 'warning');
            } else {
                opt.textContent = 'No ' + type + ' models available for ' + provider;
                if (notify) notify('No ' + type + ' models available for ' + provider + '.', 'warning');
            }
            selectEl.appendChild(opt);
            selectEl.value = '';
            return '';
        }

        models.forEach(function (m) {
            var opt = document.createElement('option');
            opt.value = (m && typeof m === 'object' && m.id != null) ? m.id : String(m || '');
            opt.textContent = (m && typeof m === 'object' && m.name != null) ? m.name : opt.value;
            selectEl.appendChild(opt);
        });

        var found = false;
        if (selectedModel && !providerMismatch) {
            for (var i = 0; i < selectEl.options.length; i++) {
                if (selectEl.options[i].value === selectedModel) {
                    selectEl.selectedIndex = i;
                    found = true;
                    break;
                }
            }
        }
        var looksCloud = CLOUD_ONLY_MODEL_RE.test(selectedModel);
        var allowFallback = Boolean(selectedModel) && !providerMismatch && !(provider === 'ollama' && looksCloud);
        if (!found && allowFallback) {
            var extra = document.createElement('option');
            extra.value = selectedModel;
            extra.textContent = selectedModel;
            selectEl.appendChild(extra);
            selectEl.value = selectedModel;
        } else if (!found) {
            selectEl.value = '';
        }
        return selectEl.value || '';
    }

    // ------------------------------------------------------------------
    // Upgraded Universal Benchmark Leaderboard + Cost-vs-Quality Chart Modal
    // ------------------------------------------------------------------

    function fmtPrice(val) {
        if (val === 0) return 'Free';
        if (val == null || isNaN(Number(val))) return '-';
        var n = Number(val);
        return n < 1 ? '$' + n.toFixed(3) : '$' + n.toFixed(2);
    }

    function fmtContext(val) {
        var n = Number(val || 0);
        if (!n) return '-';
        if (n >= 1000000) return (n / 1000000).toFixed(n % 1000000 === 0 ? 0 : 1) + 'M';
        if (n >= 1000) return Math.round(n / 1000) + 'K';
        return String(n);
    }

    function fmtSpeed(val) {
        var n = Number(val || 0);
        return n > 0 ? Math.round(n) + ' t/s' : '-';
    }

    function fmtPct(val) {
        if (val == null || val === '') return '-';
        var n = Number(val);
        return isNaN(n) ? '-' : n.toFixed(1) + '%';
    }

    function colorForProvider(provider, label) {
        var p = String(provider || '').toLowerCase();
        if (PROVIDER_COLORS[p]) return PROVIDER_COLORS[p];
        var l = String(label || '').toLowerCase();
        if (l.indexOf('claude') >= 0) return PROVIDER_COLORS.anthropic;
        if (l.indexOf('gpt') >= 0 || l.indexOf('o3') >= 0 || l.indexOf('o4') >= 0) return PROVIDER_COLORS.openai;
        if (l.indexOf('gemini') >= 0) return PROVIDER_COLORS.gemini;
        if (l.indexOf('deepseek') >= 0) return PROVIDER_COLORS.deepseek;
        if (l.indexOf('llama') >= 0) return PROVIDER_COLORS.meta;
        if (l.indexOf('grok') >= 0) return PROVIDER_COLORS.xai;
        return '#38bdf8';
    }

    function ensureModalDom() {
        ensureStyles();
        var el = document.getElementById('llm_benchmark_modal');
        if (el) return el;
        el = document.createElement('div');
        el.id = 'llm_benchmark_modal';
        el.className = 'llm-bm-modal hidden';
        el.setAttribute('aria-hidden', 'true');
        el.innerHTML =
            '<div class="llm-bm-modal__backdrop" data-bm-close="1"></div>' +
            '<div class="llm-bm-modal__dialog" role="dialog" aria-modal="true" aria-label="LLM Leaderboard & Cost Comparison">' +
            '<div id="llm_benchmark_modal_content" style="display:flex;flex-direction:column;height:100%;min-height:0;"></div>' +
            '</div>';
        document.body.appendChild(el);

        el.addEventListener('click', function (ev) {
            if (ev.target && ev.target.getAttribute('data-bm-close') === '1') {
                closeBenchmarkModal();
                return;
            }
            var tabBtn = ev.target.closest('[data-bm-tab]');
            if (tabBtn && modalState) {
                modalState.tab = tabBtn.getAttribute('data-bm-tab') || 'chart';
                if (modalState.payload) renderModal(modalState.payload);
                return;
            }
            var yBtn = ev.target.closest('[data-bm-yaxis]');
            if (yBtn && modalState) {
                modalState.yAxis = yBtn.getAttribute('data-bm-yaxis') || 'performance';
                if (modalState.payload) renderModal(modalState.payload);
                return;
            }
            var sortBtn = ev.target.closest('[data-bm-sort]');
            if (sortBtn && modalState) {
                openBenchmarkModal(modalState.type, {
                    provider: modalState.provider,
                    model: modalState.model,
                    compareProvider: modalState.compareProvider,
                    compareModel: modalState.compareModel,
                    sort: sortBtn.getAttribute('data-bm-sort'),
                    tab: modalState.tab,
                    yAxis: modalState.yAxis,
                });
                return;
            }
            var rowEl = ev.target.closest('[data-bm-compare-model]');
            if (rowEl && modalState) {
                var cm = rowEl.getAttribute('data-bm-compare-model') || '';
                var cp = rowEl.getAttribute('data-bm-compare-provider') || modalState.compareProvider || modalState.provider || '';
                modalState.compareModel = cm;
                modalState.compareProvider = cp;
                modalState.tab = 'compare';
                openBenchmarkModal(modalState.type, {
                    provider: modalState.provider,
                    model: modalState.model,
                    compareProvider: cp,
                    compareModel: cm,
                    sort: modalState.sort,
                    tab: 'compare',
                    yAxis: modalState.yAxis,
                });
            }
        });
        return el;
    }

    function closeBenchmarkModal() {
        var el = document.getElementById('llm_benchmark_modal');
        if (!el) return;
        el.classList.add('hidden');
        el.setAttribute('aria-hidden', 'true');
    }

    function computeParetoFrontier(points) {
        // Points sorted by x (cost ascending); frontier keeps points with strictly higher y (score)
        var sorted = points.slice().sort(function (a, b) {
            return a.xVal !== b.xVal ? a.xVal - b.xVal : b.yVal - a.yVal;
        });
        var frontier = [];
        var bestY = -Infinity;
        sorted.forEach(function (pt) {
            if (pt.yVal > bestY) {
                frontier.push(pt);
                bestY = pt.yVal;
            }
        });
        return frontier;
    }

    function buildScatterChartHtml(rows, yAxis, searchTerm) {
        var yConfig = {
            performance: { label: 'Independent Quality Score (0-100)', get: function (r) { return r.performance_score; } },
            completion: { label: 'Kilo Coding Completion (%)', get: function (r) { return (r.metrics || {}).completion_percent; } },
            speed: { label: 'Output Speed (tokens/sec)', get: function (r) { return (r.metrics || {}).output_speed_tps; } },
        };
        var cfg = yConfig[yAxis] || yConfig.performance;
        var filtered = (rows || []).filter(function (r) {
            if (searchTerm) {
                var hay = ((r.label || '') + ' ' + (r.provider || '') + ' ' + (r.id || '')).toLowerCase();
                if (hay.indexOf(searchTerm) < 0) return false;
            }
            var yv = Number(cfg.get(r));
            var xv = (r.metrics || {}).blended_price_per_1m;
            return !isNaN(yv) && yv > 0 && xv != null && !isNaN(Number(xv));
        });

        if (!filtered.length) {
            return '<div class="llm-bm-chart-wrap"><p style="color:#94a3b8;margin:24px 0;text-align:center;">No models with both cost and ' + esc(cfg.label) + ' data match the current filter.</p></div>';
        }

        var W = 980, H = 330, padL = 56, padR = 26, padT = 22, padB = 42;
        var plotW = W - padL - padR;
        var plotH = H - padT - padB;

        var yVals = filtered.map(function (r) { return Number(cfg.get(r)); });
        var minY = Math.max(0, Math.floor(Math.min.apply(null, yVals) * 0.92));
        var maxY = Math.ceil(Math.max.apply(null, yVals) * 1.04) || 100;
        if (maxY <= minY) maxY = minY + 10;

        // Log scale X for blended cost ($0.05 to maxPrice)
        var maxX = Math.max.apply(null, filtered.map(function (r) { return Number((r.metrics || {}).blended_price_per_1m || 0); }).concat([20]));
        var minLog = Math.log10(0.05);
        var maxLog = Math.log10(Math.max(maxX * 1.15, 1));

        function mapX(price) {
            var p = Number(price || 0);
            if (p <= 0.05) return padL + 8;
            var frac = (Math.log10(p) - minLog) / (maxLog - minLog);
            return padL + Math.max(0, Math.min(1, frac)) * plotW;
        }
        function mapY(val) {
            var frac = (Number(val) - minY) / (maxY - minY);
            return padT + (1 - Math.max(0, Math.min(1, frac))) * plotH;
        }

        var points = filtered.map(function (r, idx) {
            var m = r.metrics || {};
            var xv = Number(m.blended_price_per_1m || 0);
            var yv = Number(cfg.get(r));
            return {
                idx: idx,
                row: r,
                xVal: xv,
                yVal: yv,
                cx: mapX(xv),
                cy: mapY(yv),
                color: colorForProvider(r.provider, r.label),
            };
        });

        var frontier = computeParetoFrontier(points);
        var frontierIds = {};
        frontier.forEach(function (p) { frontierIds[p.row.id] = 1; });

        // Grid lines
        var gridHtml = '';
        for (var g = 0; g <= 4; g++) {
            var gyVal = minY + ((maxY - minY) * g) / 4;
            var gy = mapY(gyVal);
            gridHtml += '<line x1="' + padL + '" y1="' + gy.toFixed(1) + '" x2="' + (W - padR) + '" y2="' + gy.toFixed(1) + '" stroke="rgba(255,255,255,0.08)" stroke-dasharray="3,4"/>';
            gridHtml += '<text x="' + (padL - 8) + '" y="' + (gy + 4).toFixed(1) + '" text-anchor="end" fill="#94a3b8" font-size="10">' + Math.round(gyVal) + '</text>';
        }
        [0.1, 0.5, 1, 3, 10, 30].forEach(function (tick) {
            if (tick > maxX * 1.3) return;
            var gx = mapX(tick);
            gridHtml += '<line x1="' + gx.toFixed(1) + '" y1="' + padT + '" x2="' + gx.toFixed(1) + '" y2="' + (H - padB) + '" stroke="rgba(255,255,255,0.06)"/>';
            gridHtml += '<text x="' + gx.toFixed(1) + '" y="' + (H - padB + 16) + '" text-anchor="middle" fill="#94a3b8" font-size="10">$' + tick + '</text>';
        });

        // Pareto frontier path
        var frontierPath = '';
        if (frontier.length >= 2) {
            var d = frontier.map(function (p, i) {
                return (i === 0 ? 'M' : 'L') + p.cx.toFixed(1) + ',' + p.cy.toFixed(1);
            }).join(' ');
            frontierPath = '<path d="' + d + '" fill="none" stroke="#f97316" stroke-width="1.8" stroke-dasharray="5,4" opacity="0.85"/>';
        }

        // Dots & frontier labels
        var dotsHtml = points.map(function (p) {
            var isF = !!frontierIds[p.row.id];
            var rad = isF ? 6.5 : 4.8;
            var m = p.row.metrics || {};
            var nearRight = p.cx > (W - 170);
            var labelX = nearRight ? (p.cx - 10).toFixed(1) : (p.cx + 9).toFixed(1);
            var labelAnchor = nearRight ? ' text-anchor="end"' : '';
            var labelHtml = isF
                ? '<text x="' + labelX + '" y="' + (p.cy + 3).toFixed(1) + '"' + labelAnchor + ' fill="#f8fafc" font-size="10" font-weight="600">' + esc((p.row.label || p.row.id || '').slice(0, 24)) + '</text>'
                : '';
            return '<g class="llm-bm-dot-group" style="cursor:pointer" ' +
                'data-bm-compare-model="' + esc(p.row.id || '') + '" ' +
                'data-bm-compare-provider="' + esc(p.row.provider || '') + '" ' +
                'data-tip-name="' + esc(p.row.label || p.row.id || '') + '" ' +
                'data-tip-prov="' + esc(p.row.provider || '') + '" ' +
                'data-tip-perf="' + esc(p.row.performance_score != null ? p.row.performance_score : '-') + '" ' +
                'data-tip-val="' + esc(p.row.value_score != null ? p.row.value_score : '-') + '" ' +
                'data-tip-price="' + esc(fmtPrice(m.blended_price_per_1m)) + '" ' +
                'data-tip-kilo="' + esc(fmtPct(m.completion_percent)) + '" ' +
                'data-tip-speed="' + esc(fmtSpeed(m.output_speed_tps)) + '" ' +
                'data-tip-ctx="' + esc(fmtContext(m.context_window)) + '">' +
                '<circle cx="' + p.cx.toFixed(1) + '" cy="' + p.cy.toFixed(1) + '" r="' + rad + '" fill="' + p.color + '" stroke="' + (isF ? '#fff' : '#0a0f26') + '" stroke-width="' + (isF ? '1.6' : '1') + '" opacity="0.92"/>' +
                labelHtml +
                '</g>';
        }).join('');

        return '<div class="llm-bm-chart-wrap">' +
            '<svg class="llm-bm-chart-svg" viewBox="0 0 ' + W + ' ' + H + '" preserveAspectRatio="xMidYMid meet">' +
            gridHtml +
            frontierPath +
            dotsHtml +
            '<text x="' + (padL + plotW / 2) + '" y="' + (H - 6) + '" text-anchor="middle" fill="#cbd5e1" font-size="11" font-weight="600">Blended Cost (USD per 1M tokens, log scale - left is cheaper)</text>' +
            '<text x="14" y="' + (padT + plotH / 2) + '" text-anchor="middle" fill="#cbd5e1" font-size="11" font-weight="600" transform="rotate(-90 14 ' + (padT + plotH / 2) + ')">' + esc(cfg.label) + '</text>' +
            '</svg>' +
            '<div class="llm-bm-tooltip" id="llm_bm_chart_tooltip"></div>' +
            '<div class="llm-bm-chart-legend">' +
            '<span class="llm-bm-legend-item"><span style="display:inline-block;width:16px;border-top:2px dashed #f97316"></span> Best quality-per-dollar frontier</span>' +
            '<span class="llm-bm-legend-item"><span class="llm-bm-legend-dot" style="background:#38bdf8"></span> OpenAI</span>' +
            '<span class="llm-bm-legend-item"><span class="llm-bm-legend-dot" style="background:#fb923c"></span> Anthropic</span>' +
            '<span class="llm-bm-legend-item"><span class="llm-bm-legend-dot" style="background:#4ade80"></span> Google Gemini</span>' +
            '<span class="llm-bm-legend-item"><span class="llm-bm-legend-dot" style="background:#a78bfa"></span> DeepSeek</span>' +
            '<span class="llm-bm-legend-item"><span class="llm-bm-legend-dot" style="background:#facc15"></span> Kilo / OpenRouter</span>' +
            '<span style="margin-left:auto;color:#64748b">Click any dot to compare &amp; inspect cross-provider pricing</span>' +
            '</div>' +
            '</div>';
    }

    function renderPricingComparisonTable(quotes) {
        if (!quotes || !quotes.length) {
            return '<div class="llm-bm-pricing-box"><h4>Cross-Provider Pricing Comparison</h4><p style="font-size:11px;color:#64748b;margin:0;">No multi-provider catalog quotes cached for this model yet. Open Reload on Settings -&gt; LLMs to refresh provider catalogs.</p></div>';
        }
        var rowsHtml = quotes.map(function (q) {
            var deltaCls = (q.is_free || (q.markup_pct != null && Math.abs(q.markup_pct) < 0.5)) ? 'llm-bm-delta-best' : 'llm-bm-delta-markup';
            return '<tr>' +
                '<td><strong>' + esc(q.provider_label || q.provider) + '</strong></td>' +
                '<td class="llm-bm-num">' + esc(fmtPrice(q.input_per_1m)) + '</td>' +
                '<td class="llm-bm-num">' + esc(fmtPrice(q.output_per_1m)) + '</td>' +
                '<td class="llm-bm-num">' + esc(fmtPrice(q.blended_per_1m)) + '</td>' +
                '<td class="' + deltaCls + '">' + esc(q.delta_label || '-') + '</td>' +
                '</tr>';
        }).join('');
        return '<div class="llm-bm-pricing-box">' +
            '<h4>Cross-Provider Pricing (Same Model Across Vendors)</h4>' +
            '<table class="llm-bm-pricing-table"><thead><tr><th>Vendor</th><th>Input /1M</th><th>Output /1M</th><th>Blended /1M</th><th>Difference</th></tr></thead><tbody>' +
            rowsHtml +
            '</tbody></table></div>';
    }

    function renderCompareCard(profile, cardKey, glossary) {
        profile = profile || {};
        var m = profile.benchmark_metrics || profile.metrics || {};
        var p = profile.pricing || {};
        var stats = [
            { k: 'performance_score', label: 'Quality', val: profile.performance_score != null ? profile.performance_score : '-' },
            { k: 'value_score', label: 'Value', val: profile.value_score != null ? profile.value_score : '-' },
            { k: 'completion_percent', label: 'Kilo Coding %', val: fmtPct(m.completion_percent) },
            { k: 'intelligence_index', label: 'AA Index', val: m.intelligence_index != null ? m.intelligence_index : '-' },
            { k: 'blended_price_per_1m', label: 'Blended $/1M', val: fmtPrice(m.blended_price_per_1m != null ? m.blended_price_per_1m : p.blended_per_1m) },
            { k: 'output_speed_tps', label: 'Speed', val: fmtSpeed(m.output_speed_tps) },
            { k: 'context_window', label: 'Context', val: fmtContext(profile.context_window || m.context_window) },
            { k: 'cost_per_attempt_usd', label: 'Cost / Task', val: m.cost_per_attempt_usd != null ? '$' + Number(m.cost_per_attempt_usd).toFixed(3) : '-' },
        ];
        var statsHtml = stats.map(function (st) {
            var tip = (glossary && glossary[st.k] && glossary[st.k].detail) || '';
            var help = tip ? '<span class="llm-bm-help" title="' + esc(tip) + '">?</span>' : '';
            return '<div><dt>' + esc(st.label) + help + '</dt><dd>' + esc(st.val) + '</dd></div>';
        }).join('');

        var sources = (profile.benchmark_sources || profile.sources || []).map(function (s) {
            var rank = s.rank ? ' #' + s.rank : '';
            return '<a class="llm-bm-source-tag" href="' + esc(s.detail_url || s.url || '#') + '" target="_blank" rel="noreferrer">' + esc((s.label || s.id || 'Source') + rank) + '</a>';
        }).join('');

        return '<article class="llm-bm-card ' + (cardKey === 'primary' ? 'llm-bm-card--primary' : '') + '">' +
            '<div>' +
            '<div style="font-size:15px;font-weight:700;color:#f8fafc;">' + esc(profile.model_label || profile.label || profile.model_id || 'Select a model') + '</div>' +
            '<div style="font-size:11px;color:#94a3b8;margin-top:2px;">' + esc(profile.provider_label || profile.provider || '') + (profile.best_for ? ' · ' + esc(profile.best_for) : '') + '</div>' +
            (sources ? '<div class="llm-bm-source-tags" style="margin-top:6px;">' + sources + '</div>' : '') +
            '</div>' +
            '<dl class="llm-bm-stats">' + statsHtml + '</dl>' +
            renderPricingComparisonTable(profile.provider_prices || []) +
            '</article>';
    }

    function renderModal(payload) {
        var modal = ensureModalDom();
        var content = document.getElementById('llm_benchmark_modal_content');
        if (!content) return;

        var activeTab = (modalState && modalState.tab) || 'chart';
        var yAxis = (modalState && modalState.yAxis) || 'performance';
        var sort = payload.sort || 'performance';
        var searchTerm = ((modalState && modalState.search) || '').trim().toLowerCase();
        var glossary = payload.glossary || {};
        var rows = payload.leaderboard || [];

        if (payload.refreshing && !rows.length) {
            content.innerHTML =
                '<header class="llm-bm-header"><div class="llm-bm-header__left"><h3 class="llm-bm-title">LLM Leaderboard &amp; Cost Comparison</h3></div><button type="button" class="llm-bm-close" data-bm-close="1">&times;</button></header>' +
                '<div class="llm-bm-loading"><div class="llm-bm-spinner"></div><div>Fetching fresh independent benchmark data from sources...</div></div>';
            return;
        }

        var filteredRows = rows.filter(function (r) {
            if (!searchTerm) return true;
            var hay = ((r.label || '') + ' ' + (r.provider || '') + ' ' + (r.id || '')).toLowerCase();
            return hay.indexOf(searchTerm) >= 0;
        });

        var tableRowsHtml = filteredRows.map(function (row, idx) {
            var m = row.metrics || {};
            var active = modalState && modalState.compareModel === row.id ? ' is-active' : '';
            var srcs = (row.sources || []).slice(0, 4).map(function (s) {
                return '<span class="llm-bm-source-tag">' + esc(s.label || s.id || '') + (s.rank ? ' #' + s.rank : '') + '</span>';
            }).join('');
            return '<tr class="llm-bm-row' + active + '" data-bm-compare-model="' + esc(row.id || '') + '" data-bm-compare-provider="' + esc(row.provider || '') + '">' +
                '<td class="llm-bm-num">#' + (idx + 1) + '</td>' +
                '<td class="llm-bm-model-cell"><div class="llm-bm-model-title">' + esc(row.label || row.id || '') + '</div>' + (srcs ? '<div class="llm-bm-source-tags">' + srcs + '</div>' : '') + '</td>' +
                '<td class="llm-bm-num llm-bm-score-hi">' + esc(row.performance_score != null ? row.performance_score : '-') + '</td>' +
                '<td class="llm-bm-num">' + esc(fmtPct(m.completion_percent)) + '</td>' +
                '<td class="llm-bm-num ' + (m.blended_price_per_1m === 0 ? 'llm-bm-price-free' : '') + '">' + esc(fmtPrice(m.blended_price_per_1m)) + '</td>' +
                '<td class="llm-bm-num">' + esc(fmtSpeed(m.output_speed_tps)) + '</td>' +
                '<td class="llm-bm-num">' + esc(fmtContext(m.context_window)) + '</td>' +
                '<td class="llm-bm-num">' + esc(row.value_score != null ? row.value_score : '-') + '</td>' +
                '</tr>';
        }).join('');

        function thSort(key, label, tipKey) {
            var tip = (glossary[tipKey] && glossary[tipKey].detail) || '';
            var help = tip ? '<span class="llm-bm-help" title="' + esc(tip) + '">?</span>' : '';
            return '<th><button type="button" class="llm-bm-sort' + (sort === key ? ' is-active' : '') + '" data-bm-sort="' + key + '">' + esc(label) + '</button>' + help + '</th>';
        }

        var refreshBanner = payload.refreshing
            ? '<div class="llm-bm-refresh-banner">Refreshing independent leaderboards in the background. You can keep browsing while new numbers load.</div>'
            : '';

        content.innerHTML =
            '<header class="llm-bm-header">' +
            '<div class="llm-bm-header__left">' +
            '<h3 class="llm-bm-title">LLM Leaderboard &amp; Cost Comparison</h3>' +
            '<span class="llm-bm-badge">' + esc(payload.type || 'conversational') + '</span>' +
            '</div>' +
            '<button type="button" class="llm-bm-close" data-bm-close="1" aria-label="Close">&times;</button>' +
            '</header>' +
            '<div class="llm-bm-tabs">' +
            '<div class="llm-bm-tab-group">' +
            '<button type="button" class="llm-bm-tab' + (activeTab === 'chart' ? ' is-active' : '') + '" data-bm-tab="chart">Cost vs Quality Chart</button>' +
            '<button type="button" class="llm-bm-tab' + (activeTab === 'leaderboard' ? ' is-active' : '') + '" data-bm-tab="leaderboard">Leaderboard (' + filteredRows.length + ')</button>' +
            '<button type="button" class="llm-bm-tab' + (activeTab === 'compare' ? ' is-active' : '') + '" data-bm-tab="compare">Compare &amp; Vendor Pricing</button>' +
            '</div>' +
            '<div class="llm-bm-filters">' +
            '<input type="search" id="llm_bm_search_input" class="llm-bm-search" placeholder="Filter models or vendors..." value="' + esc(searchTerm) + '">' +
            '</div>' +
            '</div>' +
            '<div class="llm-bm-body">' +
            refreshBanner +
            '<section class="llm-bm-panel' + (activeTab === 'chart' ? ' is-active' : '') + '">' +
            '<div class="llm-bm-chart-toolbar">' +
            '<div class="llm-bm-metric-pills">' +
            '<button type="button" class="llm-bm-pill' + (yAxis === 'performance' ? ' is-active' : '') + '" data-bm-yaxis="performance">Quality vs Cost</button>' +
            '<button type="button" class="llm-bm-pill' + (yAxis === 'completion' ? ' is-active' : '') + '" data-bm-yaxis="completion">Kilo Coding % vs Cost</button>' +
            '<button type="button" class="llm-bm-pill' + (yAxis === 'speed' ? ' is-active' : '') + '" data-bm-yaxis="speed">Speed (t/s) vs Cost</button>' +
            '</div>' +
            '<span style="font-size:11px;color:#94a3b8;">Top-left = highest quality at lowest cost</span>' +
            '</div>' +
            buildScatterChartHtml(rows, yAxis, searchTerm) +
            '</section>' +
            '<section class="llm-bm-panel' + (activeTab === 'leaderboard' ? ' is-active' : '') + '">' +
            '<div class="llm-bm-table-wrap"><table class="llm-bm-table"><thead><tr>' +
            '<th>#</th><th>Model &amp; Sources</th>' +
            thSort('performance', 'Quality', 'performance_score') +
            thSort('completion', 'Kilo %', 'completion_percent') +
            thSort('price', 'Blended $/1M', 'blended_price_per_1m') +
            thSort('speed', 'Speed', 'output_speed_tps') +
            '<th>Context<span class="llm-bm-help" title="' + esc((glossary.context_window && glossary.context_window.detail) || '') + '">?</span></th>' +
            thSort('value', 'Value', 'value_score') +
            '</tr></thead><tbody>' + tableRowsHtml + '</tbody></table></div>' +
            '</section>' +
            '<section class="llm-bm-panel' + (activeTab === 'compare' ? ' is-active' : '') + '">' +
            '<div class="llm-bm-compare-grid">' +
            renderCompareCard(payload.primary_profile || payload.selected_model, 'primary', glossary) +
            renderCompareCard(payload.compare_profile || payload.comparison_model, 'compare', glossary) +
            '</div>' +
            '</section>' +
            '</div>';

        modal.classList.remove('hidden');
        modal.setAttribute('aria-hidden', 'false');

        // Wire live search input
        var searchInput = document.getElementById('llm_bm_search_input');
        if (searchInput) {
            searchInput.addEventListener('input', function () {
                if (!modalState) return;
                modalState.search = this.value || '';
                renderModal(payload);
                var refocus = document.getElementById('llm_bm_search_input');
                if (refocus) { refocus.focus(); refocus.setSelectionRange(refocus.value.length, refocus.value.length); }
            });
        }

        // Wire hover tooltip on scatter chart dots
        var tipEl = document.getElementById('llm_bm_chart_tooltip');
        var wrapEl = content.querySelector('.llm-bm-chart-wrap');
        if (tipEl && wrapEl) {
            content.querySelectorAll('.llm-bm-dot-group').forEach(function (g) {
                g.addEventListener('mouseenter', function (ev) {
                    tipEl.innerHTML =
                        '<div class="llm-bm-tooltip__name">' + esc(g.getAttribute('data-tip-name')) + '</div>' +
                        '<div class="llm-bm-tooltip__grid">' +
                        '<span>Quality score</span><strong>' + esc(g.getAttribute('data-tip-perf')) + '</strong>' +
                        '<span>Value score</span><strong>' + esc(g.getAttribute('data-tip-val')) + '</strong>' +
                        '<span>Kilo Coding %</span><strong>' + esc(g.getAttribute('data-tip-kilo')) + '</strong>' +
                        '<span>Blended $/1M</span><strong>' + esc(g.getAttribute('data-tip-price')) + '</strong>' +
                        '<span>Speed</span><strong>' + esc(g.getAttribute('data-tip-speed')) + '</strong>' +
                        '<span>Context</span><strong>' + esc(g.getAttribute('data-tip-ctx')) + '</strong>' +
                        '</div>';
                    tipEl.style.display = 'block';
                    var rect = wrapEl.getBoundingClientRect();
                    var left = Math.min(rect.width - 240, Math.max(8, ev.clientX - rect.left + 14));
                    var top = Math.min(rect.height - 140, Math.max(8, ev.clientY - rect.top - 10));
                    tipEl.style.left = left + 'px';
                    tipEl.style.top = top + 'px';
                });
                g.addEventListener('mouseleave', function () {
                    tipEl.style.display = 'none';
                });
            });
        }
    }

    async function openBenchmarkModal(type, opts) {
        opts = opts || {};
        var modal = ensureModalDom();
        var content = document.getElementById('llm_benchmark_modal_content');
        var providerSelect = document.getElementById(type + '_provider');
        var modelSelect = document.getElementById(type + '_model');
        var provider = opts.provider || (providerSelect ? providerSelect.value : '');
        var model = opts.model || (modelSelect ? modelSelect.value : '');
        var compareProvider = opts.compareProvider || provider;
        var compareModel = opts.compareModel || '';
        var sort = opts.sort || (modalState && modalState.type === type ? modalState.sort : 'performance');
        var tab = opts.tab || (modalState && modalState.type === type ? modalState.tab : 'chart');
        var yAxis = opts.yAxis || (modalState && modalState.yAxis) || 'performance';

        modalState = {
            type: type || 'conversational',
            provider: provider,
            model: model,
            compareProvider: compareProvider,
            compareModel: compareModel,
            sort: sort,
            tab: tab,
            yAxis: yAxis,
            search: (modalState && modalState.search) || '',
            payload: null,
        };
        modal.classList.remove('hidden');
        modal.setAttribute('aria-hidden', 'false');
        content.innerHTML =
            '<header class="llm-bm-header"><div class="llm-bm-header__left"><h3 class="llm-bm-title">LLM Leaderboard &amp; Cost Comparison</h3></div><button type="button" class="llm-bm-close" data-bm-close="1">&times;</button></header>' +
            '<div class="llm-bm-loading"><div class="llm-bm-spinner"></div><div>Loading independent benchmarks &amp; cross-provider pricing...</div></div>';

        try {
            var res = await fetch(
                '/api/llms/benchmark?type=' + encodeURIComponent(modalState.type) +
                '&provider=' + encodeURIComponent(provider || '') +
                '&model=' + encodeURIComponent(model || '') +
                '&compare_model=' + encodeURIComponent(compareModel || '') +
                '&sort=' + encodeURIComponent(sort) +
                '&limit=60'
            );
            if (!res.ok) throw new Error('HTTP ' + res.status);
            var payload = await res.json();
            modalState.payload = payload;
            renderModal(payload);
        } catch (err) {
            console.error('Error loading benchmark modal:', err);
            content.innerHTML =
                '<header class="llm-bm-header"><div class="llm-bm-header__left"><h3 class="llm-bm-title">LLM Leaderboard &amp; Cost Comparison</h3></div><button type="button" class="llm-bm-close" data-bm-close="1">&times;</button></header>' +
                '<div class="llm-bm-loading" style="color:#f87171;">Failed to load benchmark data: ' + esc(err.message) + '</div>';
        }
    }

    // Global event listener so provider_model_info.js works on EVERY page (Settings, Chat, Development)
    window.addEventListener('open-llm-benchmark', function (event) {
        var detail = (event && event.detail) || {};
        openBenchmarkModal(detail.type || 'conversational', detail);
    });
    window.addEventListener('thirdparty-providers-changed', flushCache);

    window.DecisionsLLMPicker = {
        fetchAvailableProviders: fetchAvailableProviders,
        fetchModels: fetchModels,
        flushCache: flushCache,
        populateProviderSelect: populateProviderSelect,
        populateModelSelect: populateModelSelect,
        openBenchmarkModal: openBenchmarkModal,
        closeBenchmarkModal: closeBenchmarkModal,
    };
    window.openLLMBenchmarkModal = openBenchmarkModal;
})();
