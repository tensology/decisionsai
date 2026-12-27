/**
 * Shared DecisionsLLMPicker & Upgraded Benchmark Leaderboard Modal
 * Single source of truth for provider/model dropdowns, capability filtering,
 * cross-provider hygiene, interactive Cost-vs-Quality scatter chart,
 * independent benchmark metrics, and cross-provider pricing comparison.
 */
(function () {
    'use strict';

    var IMAGE_CAPABLE_PROVIDERS = { ollama: 1, openai: 1, openrouter: 1, pixazo: 1, kie: 1 };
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
        link.href = '/static/shared/css/llm_picker.css?v=20261216b';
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

    function fmtLatency(val) {
        if (val == null || val === '' || isNaN(Number(val))) return '-';
        var n = Number(val);
        if (n <= 0) return '-';
        return n < 10 ? n.toFixed(1) + 's' : Math.round(n) + 's';
    }

    function fmtTaskCost(val) {
        if (val == null || val === '' || isNaN(Number(val))) return '-';
        var n = Number(val);
        if (n === 0) return 'Free';
        return n < 1 ? '$' + n.toFixed(3) : '$' + n.toFixed(2);
    }

    function fmtInt(val) {
        if (val == null || val === '' || isNaN(Number(val))) return '-';
        return String(Math.round(Number(val)));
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
        if (el && el.dataset && el.dataset.bmUpgraded === '1') return el;
        if (!el) {
            el = document.createElement('div');
            el.id = 'llm_benchmark_modal';
            document.body.appendChild(el);
        }
        el.className = 'llm-bm-modal hidden';
        el.setAttribute('aria-hidden', 'true');
        el.dataset.bmUpgraded = '1';
        el.innerHTML =
            '<div class="llm-bm-modal__backdrop" data-bm-close="1"></div>' +
            '<div class="llm-bm-modal__dialog" role="dialog" aria-modal="true" aria-label="LLM Leaderboard & Cost Comparison">' +
            '<div id="llm_benchmark_modal_content" style="display:flex;flex-direction:column;max-height:100%;min-height:0;"></div>' +
            '</div>';

        el.addEventListener('click', function (ev) {
            if (ev.target && ev.target.getAttribute('data-bm-close') === '1') {
                closeBenchmarkModal();
                return;
            }
            var ddToggle = ev.target.closest('[data-bm-dd-toggle]');
            if (ddToggle) {
                ev.preventDefault();
                ev.stopPropagation();
                var menuId = ddToggle.getAttribute('data-bm-dd-toggle');
                var menu = menuId ? document.getElementById(menuId) : null;
                var wasOpen = menu && !menu.classList.contains('hidden');
                closeAllCompareMenus();
                if (menu && !wasOpen) {
                    menu.classList.remove('hidden');
                    ddToggle.setAttribute('aria-expanded', 'true');
                }
                return;
            }
            var ddOpt = ev.target.closest('[data-bm-dd-option]');
            if (ddOpt) {
                ev.preventDefault();
                ev.stopPropagation();
                handleCompareDropdownOption(ddOpt);
                return;
            }
            if (!ev.target.closest('.llm-bm-compare-controls')) {
                closeAllCompareMenus();
            }
            var catBtn = ev.target.closest('[data-bm-category]');
            if (catBtn && modalState) {
                var nextCat = catBtn.getAttribute('data-bm-category') || 'all';
                var nextChart = (nextCat === 'video' || nextCat === 'image' || nextCat === 'music') && modalState.chartMode === 'coding_reasoning'
                    ? 'cost_quality'
                    : modalState.chartMode;
                openBenchmarkModal(modalState.type, {
                    provider: modalState.provider,
                    model: modalState.model,
                    compareProvider: '',
                    compareModel: '',
                    sort: modalState.sort,
                    tab: modalState.tab,
                    chartMode: nextChart,
                    category: nextCat,
                    refreshInPlace: true,
                });
                return;
            }
            var tabBtn = ev.target.closest('[data-bm-tab]');
            if (tabBtn && modalState) {
                modalState.tab = tabBtn.getAttribute('data-bm-tab') || 'chart';
                if (modalState.payload) renderModal(modalState.payload);
                return;
            }
            var chartBtn = ev.target.closest('[data-bm-chart]');
            if (chartBtn && modalState) {
                modalState.chartMode = chartBtn.getAttribute('data-bm-chart') || 'cost_quality';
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
                    chartMode: modalState.chartMode,
                    refreshInPlace: true,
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
                    chartMode: modalState.chartMode,
                    refreshInPlace: true,
                });
            }
        });
        document.addEventListener('keydown', function (ev) {
            if (ev.key === 'Escape' && !el.classList.contains('hidden')) {
                closeBenchmarkModal();
            }
        });
        return el;
    }

    function closeBenchmarkModal() {
        var el = document.getElementById('llm_benchmark_modal');
        if (!el) return;
        el.classList.add('hidden');
        el.setAttribute('aria-hidden', 'true');
        document.body.style.overflow = '';
    }

    function computeParetoFrontier(points, xLowerIsBetter) {
        // If xLowerIsBetter: sort x ascending, keep points with strictly higher y.
        // If xHigherIsBetter (e.g. Reasoning vs Coding): sort x descending, keep points with strictly higher y.
        var sorted = points.slice().sort(function (a, b) {
            if (xLowerIsBetter) {
                return a.xVal !== b.xVal ? a.xVal - b.xVal : b.yVal - a.yVal;
            }
            return a.xVal !== b.xVal ? b.xVal - a.xVal : b.yVal - a.yVal;
        });
        var frontier = [];
        var bestY = -Infinity;
        sorted.forEach(function (pt) {
            if (pt.yVal > bestY) {
                frontier.push(pt);
                bestY = pt.yVal;
            }
        });
        if (!xLowerIsBetter) frontier.reverse();
        return frontier;
    }

    var CHART_CONFIGS = {
        cost_quality: {
            title: 'Cost vs Quality',
            hint: 'Top-left = highest independent quality at lowest token cost',
            xLabel: 'Blended Cost (USD per 1M tokens, log scale - left is cheaper)',
            yLabel: 'Independent Quality Score (0-100)',
            xLog: true,
            xLowerIsBetter: true,
            xTicks: [0.1, 0.5, 1, 3, 10, 30],
            fmtXTick: function (t) { return '$' + t; },
            getX: function (r) { return (r.metrics || {}).blended_price_per_1m; },
            getY: function (r) { return r.performance_score; },
        },
        cost_completion: {
            title: 'Cost vs Completion',
            hint: 'Top-left = highest real coding completion at lowest task cost',
            xLabel: 'Cost per Task (USD, log scale - left is cheaper)',
            yLabel: 'Coding Completion (Kilo % / SWE-bench %)',
            xLog: true,
            xLowerIsBetter: true,
            xTicks: [0.2, 1, 3, 10, 30, 100],
            fmtXTick: function (t) { return '$' + t; },
            getX: function (r) {
                var m = r.metrics || {};
                return m.cost_per_attempt_usd != null ? m.cost_per_attempt_usd : m.blended_price_per_1m;
            },
            getY: function (r) {
                var m = r.metrics || {};
                return m.completion_percent != null ? m.completion_percent : m.swe_bench_verified;
            },
        },
        perf_speed: {
            title: 'Performance vs Speed',
            hint: 'Top-left = highest quality with fastest first-token response',
            xLabel: 'First Answer Token Latency (seconds, log scale - left is faster)',
            yLabel: 'Quality / AA Intelligence Score',
            xLog: true,
            xLowerIsBetter: true,
            xTicks: [0.5, 1, 3, 10, 30, 100, 300],
            fmtXTick: function (t) { return t + 's'; },
            getX: function (r) { return (r.metrics || {}).latency_first_chunk_s; },
            getY: function (r) {
                var m = r.metrics || {};
                return m.intelligence_index != null ? m.intelligence_index : r.performance_score;
            },
        },
        coding_reasoning: {
            title: 'Reasoning vs Coding',
            hint: 'Top-right = strongest at both hard science reasoning and real-world coding',
            xLabel: 'GPQA Diamond Reasoning (%) - right is stronger',
            yLabel: 'Coding (SWE-bench / LiveCodeBench %)',
            xLog: false,
            xLowerIsBetter: false,
            xTicks: null,
            fmtXTick: function (t) { return Math.round(t) + '%'; },
            getX: function (r) { return (r.metrics || {}).gpqa_diamond; },
            getY: function (r) {
                var m = r.metrics || {};
                return m.swe_bench_verified != null ? m.swe_bench_verified : m.livecodebench;
            },
        },
    };

    function buildScatterChartHtml(rows, chartMode, searchTerm) {
        var cfg = CHART_CONFIGS[chartMode] || CHART_CONFIGS.cost_quality;
        var filtered = (rows || []).filter(function (r) {
            if (searchTerm) {
                var hay = ((r.label || '') + ' ' + (r.provider || '') + ' ' + (r.id || '')).toLowerCase();
                if (hay.indexOf(searchTerm) < 0) return false;
            }
            var xv = cfg.getX(r);
            var yv = cfg.getY(r);
            return xv != null && yv != null && !isNaN(Number(xv)) && !isNaN(Number(yv)) && Number(xv) > 0 && Number(yv) > 0;
        });

        if (!filtered.length) {
            return '<div class="llm-bm-chart-wrap"><p style="color:#94a3b8;margin:24px 0;text-align:center;">No models with data for ' + esc(cfg.title) + ' match the current filter.</p></div>';
        }

        var W = 980, H = 330, padL = 56, padR = 26, padT = 22, padB = 42;
        var plotW = W - padL - padR;
        var plotH = H - padT - padB;

        var xVals = filtered.map(function (r) { return Number(cfg.getX(r)); });
        var yVals = filtered.map(function (r) { return Number(cfg.getY(r)); });
        var minY = Math.max(0, Math.floor(Math.min.apply(null, yVals) * 0.9));
        var maxY = Math.ceil(Math.max.apply(null, yVals) * 1.05) || 100;
        if (maxY <= minY) maxY = minY + 10;

        var minX = Math.min.apply(null, xVals);
        var maxX = Math.max.apply(null, xVals);
        var minLog = Math.log10(Math.max(minX * 0.75, 0.05));
        var maxLog = Math.log10(Math.max(maxX * 1.2, 1));
        var linMinX = Math.max(0, Math.floor(minX * 0.92));
        var linMaxX = Math.ceil(maxX * 1.05);
        if (linMaxX <= linMinX) linMaxX = linMinX + 10;

        function mapX(val) {
            var v = Number(val || 0);
            if (cfg.xLog) {
                var frac = (Math.log10(Math.max(v, 0.05)) - minLog) / Math.max(0.001, maxLog - minLog);
                return padL + Math.max(0, Math.min(1, frac)) * plotW;
            }
            var lfrac = (v - linMinX) / Math.max(0.001, linMaxX - linMinX);
            return padL + Math.max(0, Math.min(1, lfrac)) * plotW;
        }
        function mapY(val) {
            var frac = (Number(val) - minY) / (maxY - minY);
            return padT + (1 - Math.max(0, Math.min(1, frac))) * plotH;
        }

        var points = filtered.map(function (r, idx) {
            var xv = Number(cfg.getX(r));
            var yv = Number(cfg.getY(r));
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

        var frontier = computeParetoFrontier(points, cfg.xLowerIsBetter);
        var frontierIds = {};
        frontier.forEach(function (p) { frontierIds[p.row.id] = 1; });

        var gridHtml = '';
        for (var g = 0; g <= 4; g++) {
            var gyVal = minY + ((maxY - minY) * g) / 4;
            var gy = mapY(gyVal);
            gridHtml += '<line x1="' + padL + '" y1="' + gy.toFixed(1) + '" x2="' + (W - padR) + '" y2="' + gy.toFixed(1) + '" stroke="rgba(255,255,255,0.08)" stroke-dasharray="3,4"/>';
            gridHtml += '<text x="' + (padL - 8) + '" y="' + (gy + 4).toFixed(1) + '" text-anchor="end" fill="#94a3b8" font-size="10">' + Math.round(gyVal) + '</text>';
        }
        var ticks = cfg.xTicks;
        if (!ticks) {
            ticks = [];
            for (var tx = 0; tx <= 4; tx++) {
                ticks.push(linMinX + ((linMaxX - linMinX) * tx) / 4);
            }
        }
        ticks.forEach(function (tick) {
            if (cfg.xLog && (tick < minX * 0.65 || tick > maxX * 1.35)) return;
            var gx = mapX(tick);
            gridHtml += '<line x1="' + gx.toFixed(1) + '" y1="' + padT + '" x2="' + gx.toFixed(1) + '" y2="' + (H - padB) + '" stroke="rgba(255,255,255,0.06)"/>';
            gridHtml += '<text x="' + gx.toFixed(1) + '" y="' + (H - padB + 16) + '" text-anchor="middle" fill="#94a3b8" font-size="10">' + esc(cfg.fmtXTick(tick)) + '</text>';
        });

        var frontierPath = '';
        if (frontier.length >= 2) {
            var d = frontier.map(function (p, i) {
                return (i === 0 ? 'M' : 'L') + p.cx.toFixed(1) + ',' + p.cy.toFixed(1);
            }).join(' ');
            frontierPath = '<path d="' + d + '" fill="none" stroke="#f97316" stroke-width="1.8" stroke-dasharray="5,4" opacity="0.85"/>';
        }

        // Track placed frontier label boxes to prevent overlap
        var placedLabels = [];
        var dotsHtml = points.map(function (p) {
            var isF = !!frontierIds[p.row.id];
            var rad = isF ? 6.2 : 4.6;
            var m = p.row.metrics || {};
            var labelHtml = '';
            if (isF) {
                var nearRight = p.cx > (W - 180);
                var lx = nearRight ? (p.cx - 10) : (p.cx + 9);
                var ly = p.cy + 3;
                var collides = placedLabels.some(function (box) {
                    return Math.abs(box.y - ly) < 13 && Math.abs(box.x - lx) < 135;
                });
                if (!collides) {
                    placedLabels.push({ x: lx, y: ly });
                    var labelAnchor = nearRight ? ' text-anchor="end"' : '';
                    labelHtml = '<text x="' + lx.toFixed(1) + '" y="' + ly.toFixed(1) + '"' + labelAnchor + ' fill="#f8fafc" font-size="10" font-weight="600">' + esc((p.row.label || p.row.id || '').slice(0, 24)) + '</text>';
                }
            }
            return '<g class="llm-bm-dot-group" style="cursor:pointer" ' +
                'data-bm-compare-model="' + esc(p.row.id || '') + '" ' +
                'data-bm-compare-provider="' + esc(p.row.provider || '') + '" ' +
                'data-tip-name="' + esc(p.row.label || p.row.id || '') + '" ' +
                'data-tip-perf="' + esc(p.row.performance_score != null ? p.row.performance_score : '-') + '" ' +
                'data-tip-val="' + esc(p.row.value_score != null ? p.row.value_score : '-') + '" ' +
                'data-tip-kilo="' + esc(fmtPct(m.completion_percent)) + '" ' +
                'data-tip-swe="' + esc(fmtPct(m.swe_bench_verified)) + '" ' +
                'data-tip-arena="' + esc(fmtInt(m.chatbot_arena)) + '" ' +
                'data-tip-gpqa="' + esc(fmtPct(m.gpqa_diamond)) + '" ' +
                'data-tip-price="' + esc(fmtPrice(m.blended_price_per_1m)) + '" ' +
                'data-tip-taskcost="' + esc(fmtTaskCost(m.cost_per_attempt_usd)) + '" ' +
                'data-tip-lat="' + esc(fmtLatency(m.latency_first_chunk_s)) + '" ' +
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
            '<text x="' + (padL + plotW / 2) + '" y="' + (H - 6) + '" text-anchor="middle" fill="#cbd5e1" font-size="11" font-weight="600">' + esc(cfg.xLabel) + '</text>' +
            '<text x="14" y="' + (padT + plotH / 2) + '" text-anchor="middle" fill="#cbd5e1" font-size="11" font-weight="600" transform="rotate(-90 14 ' + (padT + plotH / 2) + ')">' + esc(cfg.yLabel) + '</text>' +
            '</svg>' +
            '<div class="llm-bm-tooltip" id="llm_bm_chart_tooltip"></div>' +
            '<div class="llm-bm-chart-legend">' +
            '<span class="llm-bm-legend-item"><span style="display:inline-block;width:16px;border-top:2px dashed #f97316"></span> Frontier (' + frontier.length + ' of ' + points.length + ' models)</span>' +
            '<span class="llm-bm-legend-item"><span class="llm-bm-legend-dot" style="background:#38bdf8"></span> OpenAI</span>' +
            '<span class="llm-bm-legend-item"><span class="llm-bm-legend-dot" style="background:#fb923c"></span> Anthropic</span>' +
            '<span class="llm-bm-legend-item"><span class="llm-bm-legend-dot" style="background:#4ade80"></span> Google Gemini</span>' +
            '<span class="llm-bm-legend-item"><span class="llm-bm-legend-dot" style="background:#a78bfa"></span> DeepSeek</span>' +
            '<span class="llm-bm-legend-item"><span class="llm-bm-legend-dot" style="background:#f87171"></span> xAI / Meta</span>' +
            '<span style="margin-left:auto;color:#64748b">Click any dot to compare &amp; check vendor pricing</span>' +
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
            { k: 'swe_bench_verified', label: 'SWE-bench', val: fmtPct(m.swe_bench_verified) },
            { k: 'chatbot_arena', label: 'Arena Elo', val: fmtInt(m.chatbot_arena) },
            { k: 'gpqa_diamond', label: 'GPQA', val: fmtPct(m.gpqa_diamond) },
            { k: 'intelligence_index', label: 'AA Index', val: m.intelligence_index != null ? m.intelligence_index : '-' },
            { k: 'blended_price_per_1m', label: 'Blended $/1M', val: fmtPrice(m.blended_price_per_1m != null ? m.blended_price_per_1m : p.blended_per_1m) },
            { k: 'cost_per_attempt_usd', label: 'Cost / Task', val: fmtTaskCost(m.cost_per_attempt_usd) },
            { k: 'latency_first_chunk_s', label: 'First Token', val: fmtLatency(m.latency_first_chunk_s) },
            { k: 'context_window', label: 'Context', val: fmtContext(profile.context_window || m.context_window) },
            { k: 'livecodebench', label: 'LiveCode', val: fmtPct(m.livecodebench) },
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

    function renderUseCasesGrid(useCases, activeType, searchTerm) {
        var list = (useCases || []).filter(function (uc) {
            if (!searchTerm) return true;
            var hay = ((uc.title || '') + ' ' + (uc.subtitle || '') + ' ' + (uc.picks || []).map(function (p) { return (p.label || '') + ' ' + (p.metric || ''); }).join(' ')).toLowerCase();
            return hay.indexOf(searchTerm) >= 0;
        });
        if (!list.length) {
            return '<p style="color:#94a3b8;text-align:center;margin:24px 0;">No use cases match the current filter.</p>';
        }
        var typeMap = {
            conversational: 'conversational',
            coding: 'coding',
            workflow: 'coding',
            computer_use: 'computer_use',
            vision: 'vision',
            speech_to_text: 'stt',
            image: 'media',
            video: 'media',
        };
        var highlightId = typeMap[String(activeType || '').toLowerCase()] || '';
        return '<div class="llm-bm-usecase-grid">' + list.map(function (uc) {
            var isCur = uc.id === highlightId;
            var picksHtml = (uc.picks || []).map(function (pk, idx) {
                var badgeCls = idx === 0 ? 'llm-bm-pick__badge llm-bm-pick__badge--top' : 'llm-bm-pick__badge';
                var inner =
                    '<div class="llm-bm-pick__main">' +
                    '<div class="llm-bm-pick__name">' + esc(pk.label || '') + '</div>' +
                    '<div class="llm-bm-pick__metric">' + esc(pk.metric || '') + '</div>' +
                    '</div>' +
                    '<span class="' + badgeCls + '">' + esc(pk.badge || '') + '</span>';
                if (pk.comparable && pk.id) {
                    return '<button type="button" class="llm-bm-pick llm-bm-pick--btn" data-bm-compare-model="' + esc(pk.id) + '" data-bm-compare-provider="' + esc(pk.provider || '') + '">' + inner + '</button>';
                }
                return '<div class="llm-bm-pick">' + inner + '</div>';
            }).join('');
            return '<article class="llm-bm-usecase-card' + (isCur ? ' is-current' : '') + '">' +
                '<div class="llm-bm-usecase-card__head">' +
                '<h4 class="llm-bm-usecase-card__title">' + esc(uc.title || '') + '</h4>' +
                (isCur ? '<span class="llm-bm-badge">Current tab</span>' : '') +
                '</div>' +
                '<p class="llm-bm-usecase-card__sub">' + esc(uc.subtitle || '') + '</p>' +
                '<div class="llm-bm-pick-list">' + picksHtml + '</div>' +
                '</article>';
        }).join('') + '</div>';
    }

    function normalizeProviderKey(v) {
        return String(v || '').trim().toLowerCase();
    }

    function compareProviderLabel(prov) {
        var key = normalizeProviderKey(prov);
        var map = {
            'openai': 'OpenAI', 'anthropic': 'Anthropic', 'google': 'Google',
            'google gemini': 'Google Gemini', 'xai': 'xAI', 'meta': 'Meta',
            'deepseek': 'DeepSeek', 'alibaba': 'Alibaba', 'mistral': 'Mistral',
            'amazon': 'Amazon', 'cohere': 'Cohere', 'nvidia': 'NVIDIA',
            'openrouter': 'OpenRouter', 'ollama': 'Ollama', 'groq': 'Groq'
        };
        if (map[key]) return map[key];
        return key ? key.replace(/\b\w/g, function (ch) { return ch.toUpperCase(); }) : 'Select provider';
    }

    function addCompareProvider(catalog, prov, model) {
        var key = normalizeProviderKey(prov) || 'other';
        if (!catalog.byProvider[key]) { catalog.byProvider[key] = []; catalog.providerOrder.push(key); catalog.providerOrder.sort(); }
        if (model && model.id && !catalog.seen[model.id]) {
            catalog.seen[model.id] = true;
            catalog.byProvider[key].push({ id: model.id, label: model.label || model.id });
            catalog.modelProvider[model.id] = key;
        }
    }

    function buildCompareCatalog(payload, primaryProfile, compareProfile) {
        var rows = (payload && payload.leaderboard) || [];
        var catalog = { providerOrder: [], byProvider: {}, seen: {}, modelProvider: {} };
        rows.forEach(function (r) {
            if (!r || !r.id || catalog.seen[r.id]) return;
            var prov = normalizeProviderKey(r.provider) || 'other';
            addCompareProvider(catalog, prov, { id: r.id, label: r.label || r.id });
        });
        var pid = primaryProfile && (primaryProfile.id || primaryProfile.model_id);
        if (pid && !catalog.seen[pid]) addCompareProvider(catalog, primaryProfile.provider || primaryProfile.provider_label || 'other', { id: pid, label: primaryProfile.model_label || primaryProfile.label || pid });
        var cid = compareProfile && (compareProfile.id || compareProfile.model_id);
        if (cid && !catalog.seen[cid]) addCompareProvider(catalog, compareProfile.provider || compareProfile.provider_label || 'other', { id: cid, label: compareProfile.model_label || compareProfile.label || cid });
        return catalog;
    }

    function compareModelLabel(catalog, prov, modelId, profile) {
        var list = catalog.byProvider[normalizeProviderKey(prov)] || [];
        var found = list.find(function (m) { return m.id === modelId; });
        if (found) return found.label;
        return (profile && (profile.model_label || profile.label || profile.id)) || modelId || 'Select model';
    }

    function closeAllCompareMenus() {
        document.querySelectorAll('.llm-bm-picker-menu').forEach(function (m) { m.classList.add('hidden'); });
        document.querySelectorAll('[data-bm-dd-toggle]').forEach(function (b) { b.setAttribute('aria-expanded', 'false'); });
    }

    function handleCompareDropdownOption(opt) {
        if (!modalState) return;
        var side = opt.getAttribute('data-side') || 'primary';
        var field = opt.getAttribute('data-field') || 'model';
        var val = opt.getAttribute('data-value') || '';
        var payload = modalState.payload || {};
        var catalog = buildCompareCatalog(payload, payload.primary_profile || payload.selected_model || {}, payload.compare_profile || payload.comparison_model || {});
        if (field === 'provider') {
            var models = catalog.byProvider[normalizeProviderKey(val)] || [];
            var firstId = models.length ? models[0].id : '';
            if (side === 'primary') {
                modalState.provider = val;
                modalState.model = firstId;
            } else {
                modalState.compareProvider = val;
                modalState.compareModel = firstId;
            }
        } else if (side === 'primary') {
            modalState.model = val;
        } else {
            modalState.compareModel = val;
        }
        closeAllCompareMenus();
        openBenchmarkModal(modalState.type, {
            provider: modalState.provider,
            model: modalState.model,
            compareProvider: modalState.compareProvider,
            compareModel: modalState.compareModel,
            sort: modalState.sort,
            tab: 'compare',
            chartMode: modalState.chartMode,
            category: modalState.category,
            search: modalState.search,
            refreshInPlace: true,
        });
    }

    function renderModal(payload) {
        var modal = ensureModalDom();
        var content = document.getElementById('llm_benchmark_modal_content');
        if (!content) return;

        var activeTab = (modalState && modalState.tab) || 'chart';
        var activeCategory = payload.category || (modalState && modalState.category) || 'all';
        var isMediaCategory = Boolean(payload.is_media_category || activeCategory === 'video' || activeCategory === 'image' || activeCategory === 'music');
        var chartMode = (modalState && modalState.chartMode) || 'cost_quality';
        if (isMediaCategory && chartMode === 'coding_reasoning') chartMode = 'cost_quality';
        var sort = payload.sort || 'performance';
        var searchTerm = ((modalState && modalState.search) || '').trim().toLowerCase();
        var glossary = payload.glossary || {};
        var rows = payload.leaderboard || [];
        var cfg = CHART_CONFIGS[chartMode] || CHART_CONFIGS.cost_quality;
        var categoryPillsHtml = [
            ['all', 'All LLMs'],
            ['tool_calling', 'Tool Calling'],
            ['coding', 'Coding'],
            ['video', 'Video'],
            ['image', 'Image'],
            ['music', 'Music & Sound'],
        ].map(function (pair) {
            return '<button type="button" class="llm-bm-pill' + (activeCategory === pair[0] ? ' is-active' : '') + '" data-bm-category="' + pair[0] + '">' + pair[1] + '</button>';
        }).join('');

        if (payload.refreshing && !rows.length) {
            content.innerHTML =
                '<header class="llm-bm-header"><div class="llm-bm-header__left"><h3 class="llm-bm-title">LLM Leaderboard &amp; Model Guide</h3></div><button type="button" class="llm-bm-close" data-bm-close="1" aria-label="Close">&times;</button></header>' +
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
                '<td class="llm-bm-num">' + esc(fmtPct(m.swe_bench_verified)) + '</td>' +
                '<td class="llm-bm-num">' + esc(fmtInt(m.chatbot_arena)) + '</td>' +
                '<td class="llm-bm-num ' + (m.blended_price_per_1m === 0 ? 'llm-bm-price-free' : '') + '">' + esc(fmtPrice(m.blended_price_per_1m)) + '</td>' +
                '<td class="llm-bm-num">' + esc(fmtTaskCost(m.cost_per_attempt_usd)) + '</td>' +
                '<td class="llm-bm-num">' + esc(fmtLatency(m.latency_first_chunk_s)) + '</td>' +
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
            '<h3 class="llm-bm-title">LLM Leaderboard &amp; Model Guide</h3>' +
            '<span class="llm-bm-badge">' + esc(String(payload.type || 'conversational').replace(/_/g, ' ')) + '</span>' +
            '</div>' +
            '<button type="button" class="llm-bm-close" data-bm-close="1" aria-label="Close">&times;</button>' +
            '</header>' +
            '<div class="llm-bm-tabs">' +
            '<div class="llm-bm-tab-group">' +
            '<button type="button" class="llm-bm-tab' + (activeTab === 'chart' ? ' is-active' : '') + '" data-bm-tab="chart">Charts</button>' +
            '<button type="button" class="llm-bm-tab' + (activeTab === 'leaderboard' ? ' is-active' : '') + '" data-bm-tab="leaderboard">Leaderboard (' + filteredRows.length + ')</button>' +
            '<button type="button" class="llm-bm-tab' + (activeTab === 'use_cases' ? ' is-active' : '') + '" data-bm-tab="use_cases">Best by Use Case</button>' +
            '<button type="button" class="llm-bm-tab' + (activeTab === 'compare' ? ' is-active' : '') + '" data-bm-tab="compare">Compare &amp; Pricing</button>' +
            '</div>' +
            '<div class="llm-bm-filters">' +
            '<input type="search" id="llm_bm_search_input" class="llm-bm-search" aria-label="Filter models or vendors" placeholder="Filter models or vendors..." value="' + esc(searchTerm) + '">' +
            '</div>' +
            '</div>' +
            '<div class="llm-bm-chart-toolbar" style="padding:8px 18px;border-bottom:1px solid rgba(148,163,184,0.12);margin-bottom:0;">' +
            '<div class="llm-bm-metric-pills" role="group" aria-label="Model category filter">' + categoryPillsHtml + '</div>' +
            '</div>' +
            '<div class="llm-bm-body">' +
            refreshBanner +
            '<section class="llm-bm-panel' + (activeTab === 'chart' ? ' is-active' : '') + '">' +
            '<div class="llm-bm-chart-toolbar">' +
            '<div class="llm-bm-metric-pills">' +
            '<button type="button" class="llm-bm-pill' + (chartMode === 'cost_quality' ? ' is-active' : '') + '" data-bm-chart="cost_quality">Cost vs Quality</button>' +
            '<button type="button" class="llm-bm-pill' + (chartMode === 'cost_completion' ? ' is-active' : '') + '" data-bm-chart="cost_completion">' + (isMediaCategory ? 'Cost vs Reliability' : 'Cost vs Completion') + '</button>' +
            '<button type="button" class="llm-bm-pill' + (chartMode === 'perf_speed' ? ' is-active' : '') + '" data-bm-chart="perf_speed">Performance vs Speed</button>' +
            (isMediaCategory ? '' : '<button type="button" class="llm-bm-pill' + (chartMode === 'coding_reasoning' ? ' is-active' : '') + '" data-bm-chart="coding_reasoning">Reasoning vs Coding</button>') +
            '</div>' +
            '<span style="font-size:11px;color:#94a3b8;">' + esc(isMediaCategory ? 'Top-left = highest quality for the lowest cost per clip (dashed Pareto frontier)' : cfg.hint) + '</span>' +
            '</div>' +
            buildScatterChartHtml(rows, chartMode, searchTerm) +
            '</section>' +
            '<section class="llm-bm-panel' + (activeTab === 'leaderboard' ? ' is-active' : '') + '">' +
            '<div class="llm-bm-table-wrap"><table class="llm-bm-table"><thead><tr>' +
            '<th>#</th><th>Model &amp; Sources</th>' +
            thSort('performance', 'Quality', 'performance_score') +
            thSort('completion', 'Kilo %', 'completion_percent') +
            thSort('swe_bench', 'SWE-bench', 'swe_bench_verified') +
            thSort('arena', 'Arena Elo', 'chatbot_arena') +
            thSort('price', 'Blended $/1M', 'blended_price_per_1m') +
            '<th>Cost/Task<span class="llm-bm-help" title="' + esc((glossary.cost_per_attempt_usd && glossary.cost_per_attempt_usd.detail) || '') + '">?</span></th>' +
            thSort('latency', 'First Token', 'latency_first_chunk_s') +
            thSort('context', 'Context', 'context_window') +
            thSort('value', 'Value', 'value_score') +
            '</tr></thead><tbody>' + tableRowsHtml + '</tbody></table></div>' +
            '</section>' +
            '<section class="llm-bm-panel' + (activeTab === 'use_cases' ? ' is-active' : '') + '">' +
            renderUseCasesGrid(payload.use_cases || [], payload.type, searchTerm) +
            '</section>' +
            '<section class="llm-bm-panel' + ((activeTab === 'compare') ? ' is-active' : '') + '">' +
            (function () {
                var primaryProfile = payload.primary_profile || payload.selected_model || {};
                var compareProfile = payload.compare_profile || payload.comparison_model || {};
                var primaryId = primaryProfile.id || primaryProfile.model_id || '';
                var compareId = compareProfile.id || compareProfile.model_id || '';
                var catalog = buildCompareCatalog(payload, primaryProfile, compareProfile);
                var primaryProv = normalizeProviderKey(primaryProfile.provider || primaryProfile.provider_label || '');
                if (!primaryProv) primaryProv = catalog.modelProvider[primaryId] || '';
                if (!catalog.byProvider[primaryProv]) addCompareProvider(catalog, primaryProv, { id: primaryId, label: primaryProfile.model_label || primaryProfile.label || primaryId });
                var compareProv = normalizeProviderKey(compareProfile.provider || compareProfile.provider_label || '');
                if (!compareProv) compareProv = catalog.modelProvider[compareId] || '';
                if (!catalog.byProvider[compareProv]) addCompareProvider(catalog, compareProv, { id: compareId, label: compareProfile.model_label || compareProfile.label || compareId });
                if (modalState) {
                    modalState.provider = primaryProv;
                    modalState.model = primaryId;
                    modalState.compareProvider = compareProv;
                    modalState.compareModel = compareId;
                }
                var chevron = '<svg class="llm-bm-select-chevron" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m5 7.5 5 5 5-5"></path></svg>';
                var pickerHtml = function (side, field, label, options, selectedValue, selectedLabel) {
                    var btnId = 'llm_bm_compare_' + side + '_' + field + '_btn';
                    var menuId = 'llm_bm_compare_' + side + '_' + field + '_menu';
                    var optsHtml = options.map(function (o) {
                        var isSel = o.value === selectedValue;
                        return '<button type="button" class="llm-bm-picker-option' + (isSel ? ' is-selected' : '') + '" data-bm-dd-option="1" data-side="' + esc(side) + '" data-field="' + esc(field) + '" data-value="' + esc(o.value) + '" data-provider="' + esc(o.provider || '') + '" role="option" aria-selected="' + (isSel ? 'true' : 'false') + '">' + esc(o.label) + '</button>';
                    }).join('');
                    return '<div class="llm-bm-select-wrap">' +
                        '<button type="button" id="' + btnId + '" class="llm-bm-picker-btn" data-bm-dd-toggle="' + menuId + '" aria-haspopup="listbox" aria-expanded="false" aria-label="' + esc(label) + '">' +
                            '<span class="llm-bm-picker-value">' + esc(selectedLabel || 'Select…') + '</span>' + chevron +
                        '</button>' +
                        '<div class="llm-bm-picker-menu hidden" id="' + menuId + '" role="listbox" aria-label="' + esc(label) + '">' + optsHtml + '</div>' +
                    '</div>';
                };
                var providerOptions = catalog.providerOrder.map(function (prov) {
                    return { value: prov, label: compareProviderLabel(prov) };
                });
                var primaryModels = catalog.byProvider[primaryProv] || [];
                var compareModels = catalog.byProvider[compareProv] || [];
                var renderPrimary = pickerHtml('primary', 'provider', 'Model A provider', providerOptions, primaryProv, compareProviderLabel(primaryProv)) +
                    pickerHtml('primary', 'model', 'Model A model', primaryModels.map(function (m) { return { value: m.id, label: m.label, provider: primaryProv }; }), primaryId, compareModelLabel(catalog, primaryProv, primaryId, primaryProfile));
                var renderCompare = pickerHtml('compare', 'provider', 'Model B provider', providerOptions, compareProv, compareProviderLabel(compareProv)) +
                    pickerHtml('compare', 'model', 'Model B model', compareModels.map(function (m) { return { value: m.id, label: m.label, provider: compareProv }; }), compareId, compareModelLabel(catalog, compareProv, compareId, compareProfile));
                return '<div class="llm-bm-compare-controls">' +
                    '<div class="llm-bm-compare-field">' +
                        '<span class="llm-bm-compare-label">Model A</span>' +
                        '<div class="llm-bm-dual-select">' + renderPrimary + '</div>' +
                    '</div>' +
                    '<div class="llm-bm-compare-field">' +
                        '<span class="llm-bm-compare-label">Model B</span>' +
                        '<div class="llm-bm-dual-select">' + renderCompare + '</div>' +
                    '</div>' +
                    '</div>' +
                    '<div class="llm-bm-compare-grid">' +
                    renderCompareCard(primaryProfile, 'primary', glossary) +
                    renderCompareCard(compareProfile, 'compare', glossary) +
                    '</div>';
            })() +
            '</section>' +
            '</div>';

        modal.classList.remove('hidden');
        modal.setAttribute('aria-hidden', 'false');
        document.body.style.overflow = 'hidden';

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

        var tipEl = document.getElementById('llm_bm_chart_tooltip');
        var wrapEl = content.querySelector('.llm-bm-chart-wrap');
        if (tipEl && wrapEl) {
            content.querySelectorAll('.llm-bm-dot-group').forEach(function (g) {
                g.addEventListener('mouseenter', function (ev) {
                    tipEl.innerHTML =
                        '<div class="llm-bm-tooltip__name">' + esc(g.getAttribute('data-tip-name')) + '</div>' +
                        '<div class="llm-bm-tooltip__grid">' +
                        '<span>Quality</span><strong>' + esc(g.getAttribute('data-tip-perf')) + '</strong>' +
                        '<span>Value</span><strong>' + esc(g.getAttribute('data-tip-val')) + '</strong>' +
                        '<span>Kilo Coding %</span><strong>' + esc(g.getAttribute('data-tip-kilo')) + '</strong>' +
                        '<span>SWE-bench</span><strong>' + esc(g.getAttribute('data-tip-swe')) + '</strong>' +
                        '<span>Arena Elo</span><strong>' + esc(g.getAttribute('data-tip-arena')) + '</strong>' +
                        '<span>GPQA</span><strong>' + esc(g.getAttribute('data-tip-gpqa')) + '</strong>' +
                        '<span>Blended $/1M</span><strong>' + esc(g.getAttribute('data-tip-price')) + '</strong>' +
                        '<span>Cost / Task</span><strong>' + esc(g.getAttribute('data-tip-taskcost')) + '</strong>' +
                        '<span>First Token</span><strong>' + esc(g.getAttribute('data-tip-lat')) + '</strong>' +
                        '<span>Context</span><strong>' + esc(g.getAttribute('data-tip-ctx')) + '</strong>' +
                        '</div>';
                    tipEl.style.display = 'block';
                    var rect = wrapEl.getBoundingClientRect();
                    var left = Math.min(rect.width - 250, Math.max(8, ev.clientX - rect.left + 14));
                    var top = Math.min(rect.height - 190, Math.max(8, ev.clientY - rect.top - 10));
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
        var chartMode = opts.chartMode || (modalState && modalState.chartMode) || 'cost_quality';
        var defaultCat = (type === 'video' || type === 'image' || type === 'music' || type === 'coding' || type === 'tool_calling')
            ? type
            : (type === 'sound' ? 'music' : 'all');
        var category = opts.category || (modalState && modalState.type === type ? modalState.category : defaultCat) || 'all';
        var refreshInPlace = !!opts.refreshInPlace && modalState && modalState.type === type && modal && !modal.classList.contains('hidden');

        modalState = {
            type: type || 'conversational',
            category: category,
            provider: provider,
            model: model,
            compareProvider: compareProvider,
            compareModel: compareModel,
            sort: sort,
            tab: tab,
            chartMode: chartMode,
            search: opts.search != null ? opts.search : ((modalState && modalState.search) || ''),
            payload: refreshInPlace ? (modalState && modalState.payload) || null : null,
        };
        modal.classList.remove('hidden');
        modal.setAttribute('aria-hidden', 'false');
        document.body.style.overflow = 'hidden';
        if (!refreshInPlace) {
            content.innerHTML =
                '<header class="llm-bm-header"><div class="llm-bm-header__left"><h3 class="llm-bm-title">LLM Leaderboard &amp; Model Guide</h3></div><button type="button" class="llm-bm-close" data-bm-close="1" aria-label="Close">&times;</button></header>' +
                '<div class="llm-bm-loading"><div class="llm-bm-spinner"></div><div>Loading independent benchmarks &amp; cross-provider pricing...</div></div>';
        }

        try {
            var res = await fetch(
                '/api/llms/benchmark?type=' + encodeURIComponent(modalState.type) +
                '&category=' + encodeURIComponent(modalState.category || 'all') +
                '&provider=' + encodeURIComponent(provider || '') +
                '&model=' + encodeURIComponent(model || '') +
                '&compare_model=' + encodeURIComponent(compareModel || '') +
                '&compare_provider=' + encodeURIComponent(compareProvider || '') +
                '&sort=' + encodeURIComponent(sort) +
                '&limit=160'
            );
            if (!res.ok) throw new Error('HTTP ' + res.status);
            var payload = await res.json();
            if (modalState) modalState.payload = payload;
            if (modal && !modal.classList.contains('hidden')) renderModal(payload);
        } catch (err) {
            console.error('Error loading benchmark modal:', err);
            content.innerHTML =
                '<header class="llm-bm-header"><div class="llm-bm-header__left"><h3 class="llm-bm-title">LLM Leaderboard &amp; Model Guide</h3></div><button type="button" class="llm-bm-close" data-bm-close="1" aria-label="Close">&times;</button></header>' +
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
