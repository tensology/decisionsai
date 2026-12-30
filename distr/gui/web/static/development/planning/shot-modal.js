// Double-click details for a storyboard shot: picture, caption, prompt, start/end time, model, linked assets and
// a Regenerate button. The host (conversation.js) supplies the data and the save/regenerate calls; nothing here
// talks to a server, so it can be tested with stubs and can never spend by itself.
import { esc } from './canvas-chrome.js?v=20261103-ifaces3';
import { moveTab } from './documents.js?v=20261103-ifaces3';
import { DEFAULT_END_HOLD } from './shot-timeline.js?v=20270110-lepton1';

const STEP = 5, DEFAULT_MAX = 300;
const SHOT_TABS = [['frames', 'Frames'], ['direction', 'Direction'], ['references', 'References'], ['generation', 'Generation']];

// 65 -> "01:05"; 3725 -> "01:02:05"; 1.8 -> "00:01.8" (an off-grid stored value keeps its exact seconds).
export function clockLabel(seconds) {
    const value = Math.max(0, Number(seconds) || 0);
    const whole = Math.floor(value + 1e-9);
    const frac = Math.round((value - whole) * 100) / 100;
    const h = Math.floor(whole / 3600), m = Math.floor((whole % 3600) / 60), s = whole % 60;
    const two = (n) => String(n).padStart(2, '0');
    const tail = frac > 0 ? `${s < 10 ? '0' : ''}${+(s + frac).toFixed(2)}` : two(s);
    return h > 0 ? `${two(h)}:${two(m)}:${tail}` : `${two(m)}:${tail}`;
}

// The longest end time on the board, rounded up to the next 5 s step; no timings at all -> 05:00.
export function rangeMax(endTimes) {
    const longest = Math.max(0, ...(endTimes || []).map(Number).filter(Number.isFinite));
    return longest > 0 ? Math.ceil(longest / STEP) * STEP : DEFAULT_MAX;
}

// 5 s steps from 0 to max. A stored value off the grid or beyond max is added (in order) so it is never lost.
export function timeOptions(max, current) {
    const values = [];
    for (let t = 0; t <= max; t += STEP) values.push(t);
    const now = Number(current);
    if (Number.isFinite(now) && now >= 0 && !values.some((v) => Math.abs(v - now) < 1e-9)) values.push(now);
    values.sort((a, b) => a - b);
    return values.map((value) => ({ value, label: clockLabel(value) }));
}

// Cost line for the confirm step. Only a number from the catalog is shown; anything else says so.
export function costText(model) {
    if (!model) return 'cost unknown';
    const usd = model.cost_usd;
    const priced = typeof usd === 'number' && Number.isFinite(usd) && usd >= 0;
    if (!priced) return 'cost unknown';
    return model.cost_label || `~$${usd.toFixed(3)} / frame`;
}

const modelOptionsHtml = (models, current) => {
    const listed = models.some((m) => m.id === current);
    return `${current ? '' : '<option value="" selected>Choose a model…</option>'}`
        + models.map((m) => `<option value="${esc(m.id)}"${m.id === current ? ' selected' : ''}${m.available === false && m.id !== current ? ' disabled' : ''}>${esc(m.name)}${m.available === false ? ' (not configured)' : ''}</option>`).join('')
        + (current && !listed ? `<option value="${esc(current)}" selected>${esc(current)} (unlisted)</option>` : '');
};

// ctx: { node, caption, frameSrc, timing:{start_s,end_s}, boardEnds:[s], stored:{note,model,refs}, models:[catalog],
//        pool:[{id,label,detail}], save(values), regenerate(request), onRegenerated(result), onClose() }
export function openShotModal(ctx) {
    document.querySelector('.plan-shot-modal-backdrop')?.remove();
    const { caption, timing, stored, models, pool } = ctx;
    const max = rangeMax([...(ctx.boardEnds || []), timing.end_s]);
    const refs = [...(stored.refs || [])];
    const poolById = new Map(pool.map((a) => [a.id, a]));
    const timeSelect = (name, label, current) => `<label>${label}<select name="${name}">${timeOptions(max, current).map((o) => `<option value="${o.value}"${Math.abs(o.value - current) < 1e-9 ? ' selected' : ''}>${esc(o.label)}</option>`).join('')}</select></label>`;
    const images = [...(ctx.images || [])];
    const frameFields = [
        { key: 'start_frame', label: 'Start frame', fallback: ctx.baseFrame || '', empty: 'Use storyboard image', record: ctx.startRecord },
        { key: 'mid_frame', label: 'Middle frame', fallback: '', empty: 'No middle frame', record: ctx.midRecord },
        { key: 'end_frame', label: 'End frame', fallback: '', empty: 'No end frame', record: ctx.endRecord },
    ];
    const backdrop = document.createElement('div');
    backdrop.className = 'plan-shot-modal-backdrop';
    backdrop.innerHTML = `<form class="plan-shot-modal" role="dialog" aria-modal="true" aria-label="Shot details: ${esc(caption)}" novalidate>
        <header>
            <div class="plan-shot-modal-head">
                <h2>${esc(caption)}</h2>
                <button type="button" class="plan-shot-modal-close" data-shot-close aria-label="Close" title="Close (Esc)">&times;</button>
            </div>
            <div class="plan-shot-modal-tabs" role="tablist" aria-label="Shot editor">
                ${SHOT_TABS.map(([id, label], i) => `<button type="button" role="tab" id="shot-tab-${id}" aria-controls="shot-panel-${id}" aria-selected="${i === 0}" tabindex="${i === 0 ? 0 : -1}" data-shot-tab="${id}">${label}</button>`).join('')}
            </div>
        </header>
        <div class="plan-shot-modal-body">
            <section class="plan-shot-modal-panel" role="tabpanel" id="shot-panel-frames" aria-labelledby="shot-tab-frames" data-shot-panel="frames">
                <div class="plan-shot-modal-frames">${frameFields.map(({ key, label }) => `
                    <div>
                        <label>${label}<select name="${key}" aria-label="${label}"></select></label>
                        <div class="plan-shot-modal-pic" data-frame-preview="${key}"></div>
                    </div>`).join('')}
                </div>
                <div class="plan-shot-modal-hold">
                    <label>Hold final image (%)
                        <input type="number" name="end_hold" min="0" max="95" step="1" placeholder="Auto" aria-describedby="shot-hold-help shot-hold-time" value="${stored.end_hold == null ? '' : Math.round(stored.end_hold * 100)}">
                    </label>
                    <div class="plan-shot-modal-hold-copy">
                        <p id="shot-hold-help">How long the last image stays fully visible after the fade.</p>
                        <p id="shot-hold-time" data-shot-hold-time></p>
                    </div>
                </div>
            </section>
            <section class="plan-shot-modal-panel" role="tabpanel" id="shot-panel-direction" aria-labelledby="shot-tab-direction" data-shot-panel="direction" hidden>
                <label>Caption<input type="text" name="caption" maxlength="80" value="${esc(caption)}" autocomplete="off"></label>
                <label>Content type
                    <select name="content_type" aria-label="Content type">
                        <option value=""${!stored.content_type ? ' selected' : ''}>Infer from the shot</option>
                        <option value="presentation"${stored.content_type === 'presentation' ? ' selected' : ''}>Presentation / 2D</option>
                        <option value="intro_3d"${stored.content_type === 'intro_3d' ? ' selected' : ''}>3D intro</option>
                        <option value="hybrid"${stored.content_type === 'hybrid' ? ' selected' : ''}>Hybrid</option>
                    </select>
                </label>
                <label>Prompt &amp; shot direction<textarea name="note" rows="5" maxlength="2000" placeholder="Describe the shot and what you want to change…">${esc(stored.note || '')}</textarea></label>
                <div class="plan-shot-modal-times">
                    ${timeSelect('start_s', 'Start time', timing.start_s)}
                    ${timeSelect('end_s', 'End time', timing.end_s)}
                    <label>Duration (s)<input type="number" name="duration_s" min="0.001" step="any" required></label>
                </div>
                ${ctx.discuss ? '<div><button type="button" class="header-button" data-shot-discuss>Discuss in chat</button></div>' : ''}
            </section>
            <section class="plan-shot-modal-panel" role="tabpanel" id="shot-panel-references" aria-labelledby="shot-tab-references" data-shot-panel="references" hidden>
                ${ctx.outputLink ? `<section class="plan-shot-modal-refs plan-shot-modal-output" aria-label="Linked generated output">
                    <h4>Linked generated output</h4>
                    ${ctx.outputLink.hasOutput && ctx.outputLink.url
                        ? (ctx.outputLink.kind === 'video'
                            ? `<video class="plan-shot-modal-output-media" controls preload="metadata" playsinline src="${esc(ctx.outputLink.url)}" aria-label="Generated output from ${esc(ctx.outputLink.label)}"></video>`
                            : `<img class="plan-shot-modal-output-media" src="${esc(ctx.outputLink.url)}" alt="Generated output from ${esc(ctx.outputLink.label)}">`)
                        : '<p class="plan-shot-modal-ref-empty">The linked node has no output yet.</p>'}
                    <p class="plan-shot-modal-output-label">${esc(ctx.outputLink.label)}</p>
                </section>` : ''}
                <section class="plan-shot-modal-refs" aria-label="Image references">
                    <h4>Image references</h4>
                    <ul class="plan-shot-modal-ref-list" data-ref-list></ul>
                    <div class="plan-shot-modal-ref-add">
                        <select aria-label="Asset to link" data-ref-pick></select>
                        <button type="button" class="header-button" data-ref-add-btn>Add</button>
                    </div>
                </section>
                ${ctx.gen ? `<section class="plan-shot-modal-refs" aria-label="Generative board links">
                    <h4>Generative board links</h4>
                    <ul class="plan-shot-modal-ref-list" data-gen-links></ul>
                    <div class="plan-shot-modal-ref-add">
                        <select aria-label="Generative board" data-gen-board></select>
                        <select aria-label="Node on that board" data-gen-node></select>
                        <button type="button" class="header-button" data-gen-link>Link</button>
                    </div>
                    <p class="plan-shot-modal-error" role="alert" data-gen-error hidden></p>
                </section>` : ''}
            </section>
            <section class="plan-shot-modal-panel" role="tabpanel" id="shot-panel-generation" aria-labelledby="shot-tab-generation" data-shot-panel="generation" hidden>
                <label>Model<select name="model" aria-label="Model">${modelOptionsHtml(models, stored.model || '')}</select></label>
                <div class="plan-shot-modal-regenerate">
                    <label>Frame to regenerate
                        <select name="target"><option value="start">Start frame</option><option value="end">End frame</option></select>
                    </label>
                    <button type="button" class="header-button" data-shot-regen>Regenerate</button>
                </div>
                <div class="plan-shot-modal-confirm" data-shot-confirm hidden>
                    <span data-confirm-text></span>
                    <button type="button" class="header-button primary" data-confirm-go>Confirm regenerate</button>
                    <button type="button" class="header-button" data-confirm-cancel>Cancel</button>
                </div>
                <p class="plan-shot-modal-status" role="status" data-shot-status hidden></p>
                <details class="plan-shot-modal-record">
                    <summary>Source and generation history</summary>
                    <div data-shot-records></div>
                </details>
            </section>
        </div>
        <footer class="plan-shot-modal-foot">
            <p class="plan-shot-modal-error" role="alert" data-shot-error hidden></p>
            <button type="submit" class="header-button primary" data-shot-save>Save</button>
        </footer>
    </form>`;
    document.body.append(backdrop);
    const form = backdrop.querySelector('form');
    const $ = (sel) => form.querySelector(sel);
    const errorEl = $('[data-shot-error]'), statusEl = $('[data-shot-status]'), confirmEl = $('[data-shot-confirm]');
    const regenBtn = $('[data-shot-regen]');
    let busy = false;

    const tabs = [...form.querySelectorAll('[data-shot-tab]')];
    const panels = [...form.querySelectorAll('[data-shot-panel]')];
    const body = $('.plan-shot-modal-body');
    const selectTab = (id, focus = false) => {
        for (const tab of tabs) {
            const selected = tab.dataset.shotTab === id;
            tab.setAttribute('aria-selected', String(selected));
            tab.tabIndex = selected ? 0 : -1;
            if (selected && focus) tab.focus();
        }
        for (const panel of panels) panel.hidden = panel.dataset.shotPanel !== id;
        if (id !== 'generation') confirmEl.hidden = true;
        body.scrollTop = 0;
    };
    tabs.forEach((tab, index) => {
        tab.addEventListener('click', () => selectTab(tab.dataset.shotTab));
        tab.addEventListener('keydown', (e) => {
            const next = moveTab(tabs.length, index, e.key);
            if (next < 0) return;
            e.preventDefault();
            selectTab(tabs[next].dataset.shotTab, true);
        });
    });

    const renderFrame = ({ key, label, fallback }) => {
        const select = form.elements[key];
        const id = select.value || fallback;
        const img = images.find((image) => image.id === id);
        select.title = img?.label || '';
        const preview = $(`[data-frame-preview="${key}"]`);
        preview.innerHTML = img?.thumb
            ? `<img src="${esc(img.thumb)}" alt="${esc(label)} of ${esc(caption)}">`
            : `<div class="plan-regen-noimg">${id ? 'Image unavailable' : 'No image selected'}</div>`;
    };
    const fillFrame = (field, current) => {
        const select = form.elements[field.key];
        const missing = current && !images.some((image) => image.id === current);
        select.innerHTML = `<option value="">${esc(field.empty)}</option>`
            + (missing ? `<option value="${esc(current)}">${esc(current)} (unavailable)</option>` : '')
            + images.map(({ id, label }) => `<option value="${esc(id)}">${esc(label)}</option>`).join('');
        select.value = current || '';
        renderFrame(field);
    };
    const renderRecords = () => {
        $('[data-shot-records]').innerHTML = frameFields.map(({ label, record }, index) => {
            if (index && !record?.prompt && !record?.model && !record?.source_video) return '';
            const savedRefs = Array.isArray(record?.reference_assets) ? record.reference_assets : [];
            const source = record?.source_video
                ? `Screenshot from ${record.source_video}, frame ${record.source_frame}`
                : record?.model ? models.find((m) => m.id === record.model)?.name || record.model : 'Image model unrecorded';
            return `<div><strong>${esc(label)}</strong><p>${esc(source)}</p>
                ${record?.prompt ? `<p>${esc(record.prompt)}</p>` : ''}
                ${savedRefs.length ? `<ul>${savedRefs.map((ref) => {
                    const image = images.find((im) => im.name === ref);
                    return image?.thumb
                        ? `<li><a href="${esc(image.thumb)}" target="_blank" rel="noopener">${esc(ref)}</a></li>`
                        : `<li>${esc(ref)} (unavailable as a saved image)</li>`;
                }).join('')}</ul>` : '<p>No references recorded.</p>'}</div>`;
        }).join('');
    };
    for (const field of frameFields) {
        fillFrame(field, stored[field.key]);
        form.elements[field.key].addEventListener('change', () => {
            renderFrame(field);
            syncHold();
        });
    }
    renderRecords();

    const showError = (text) => { errorEl.textContent = text || ''; errorEl.hidden = !text; };
    const showStatus = (text) => { statusEl.textContent = text || ''; statusEl.hidden = !text; };
    const close = () => {
        document.removeEventListener('keydown', onKey, true);
        backdrop.remove();
        ctx.onClose?.();
    };
    const onKey = (e) => {
        if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); if (!busy) close(); }
        if (e.key !== 'Tab') return;
        const focusable = [...form.querySelectorAll('input, textarea, select, button, summary, a[href]')]
            .filter((el) => !el.disabled && el.tabIndex >= 0 && el.getClientRects().length);
        const first = focusable[0], last = focusable.at(-1);
        const active = document.activeElement;
        if (e.shiftKey ? active === first || !form.contains(active) : active === last || !form.contains(active)) {
            e.preventDefault();
            (e.shiftKey ? last : first)?.focus();
        }
    };
    document.addEventListener('keydown', onKey, true);
    backdrop.addEventListener('mousedown', (e) => { if (e.target === backdrop && !busy) close(); });
    $('[data-shot-close]').addEventListener('click', () => { if (!busy) close(); });
    $('[data-shot-discuss]')?.addEventListener('click', () => {
        const draft = { note: form.elements.note.value.trim(), target: form.elements.target.value };
        close();
        ctx.discuss(draft);
    });

    // End can never be before Start: earlier End options are disabled, and a selected one that became invalid is flagged.
    const startSel = form.elements.start_s, endSel = form.elements.end_s;
    const durationInput = form.elements.duration_s;
    const holdInput = form.elements.end_hold;
    const syncHold = () => {
        const defaulted = holdInput.value === '';
        const hold = defaulted ? DEFAULT_END_HOLD : holdInput.valueAsNumber / 100;
        const duration = Number(endSel.value) - Number(startSel.value);
        const chosen = new Set(frameFields.map(({ key, fallback }) => form.elements[key].value || fallback)
            .filter((id) => images.some((image) => image.id === id)));
        const estimate = $('[data-shot-hold-time]');
        if (chosen.size < 2) estimate.textContent = 'Choose another image to use a fade and final hold.';
        else estimate.textContent = holdInput.validity.valid && duration > 0
            ? `${(duration * hold).toFixed(2)} s of this shot${defaulted ? ` (Auto, ${Math.round(hold * 100)}%)` : ''}` : '';
    };
    holdInput.addEventListener('input', syncHold);
    const syncTimes = () => {
        const start = Number(startSel.value);
        if (document.activeElement !== durationInput) durationInput.value = String(+Math.max(0, Number(endSel.value) - start).toFixed(3));
        for (const opt of endSel.options) opt.disabled = Number(opt.value) < start - 1e-9;
        const bad = Number(endSel.value) < start - 1e-9;
        endSel.setAttribute('aria-invalid', String(bad));
        if (bad) showError('End time must not be before the start time.');
        else if (errorEl.dataset.kind === 'times') showError('');
        errorEl.dataset.kind = bad ? 'times' : '';
        syncHold();
        return !bad;
    };
    startSel.addEventListener('change', syncTimes);
    endSel.addEventListener('change', syncTimes);
    durationInput.addEventListener('input', () => {
        if (!durationInput.validity.valid) return;
        const end = Number(startSel.value) + durationInput.valueAsNumber;
        const options = timeOptions(max, end);
        endSel.replaceChildren(...options.map(({ label, value }) =>
            new Option(label, String(value), false, Math.abs(value - end) < 1e-9)));
        syncTimes();
    });
    syncTimes();

    const renderRefs = () => {
        const list = $('[data-ref-list]');
        list.innerHTML = refs.length ? refs.map((id) => {
            const a = poolById.get(id);
            return `<li data-ref="${esc(id)}"><span><strong>${esc(a?.label || id)}</strong> <small>${esc(a ? a.detail : 'no longer in the Assets pool')}</small></span><button type="button" class="header-button" data-ref-remove="${esc(id)}" aria-label="Remove ${esc(a?.label || id)} from this shot">Remove</button></li>`;
        }).join('') : '<li class="plan-shot-modal-ref-empty">No assets linked to this shot.</li>';
        const free = pool.filter((a) => !refs.includes(a.id));
        const pick = $('[data-ref-pick]');
        pick.innerHTML = free.length ? free.map((a) => `<option value="${esc(a.id)}">${esc(a.label)} · ${esc(a.detail)}</option>`).join('')
            : `<option value="">${pool.length ? 'All assets are linked' : 'No assets in the pool yet (Assets tab)'}</option>`;
        pick.disabled = !free.length;
        $('[data-ref-add-btn]').disabled = !free.length;
    };
    renderRefs();
    $('[data-ref-add-btn]').addEventListener('click', () => {
        const id = $('[data-ref-pick]').value;
        if (id && !refs.includes(id)) { refs.push(id); renderRefs(); }
    });
    $('[data-ref-list]').addEventListener('click', (e) => {
        const btn = e.target.closest('[data-ref-remove]');
        if (!btn) return;
        const at = refs.indexOf(btn.dataset.refRemove);
        if (at >= 0) { refs.splice(at, 1); renderRefs(); }   // only the link is removed; the asset itself is untouched
    });

    // Link to: this shot's image becomes an input of a node on a generative board in the same plan. Saved straight
    // away on that board; linking or unlinking runs nothing.
    if (ctx.gen) {
        const gen = ctx.gen;
        const boardSel = $('[data-gen-board]'), nodeSel = $('[data-gen-node]'), linkBtn = $('[data-gen-link]'), genErr = $('[data-gen-error]');
        const showGenErr = (t) => { genErr.textContent = t || ''; genErr.hidden = !t; };
        const renderGen = () => {
            const links = gen.links();
            $('[data-gen-links]').innerHTML = links.length ? links.map((l) => `<li><span>${esc(l.label)}</span><button type="button" class="header-button" data-gen-unlink="${esc(`${l.boardId}|${l.nodeId}`)}" aria-label="Unlink ${esc(l.label)}">Unlink</button></li>`).join('')
                : '<li class="plan-shot-modal-ref-empty">Not linked to any generative node.</li>';
            const targets = gen.targets();
            const keep = boardSel.value;
            boardSel.innerHTML = targets.length ? targets.map((b) => `<option value="${b.boardId}"${String(b.boardId) === keep ? ' selected' : ''}>${esc(b.title)}</option>`).join('') : '<option value="">No generative boards in this plan</option>';
            fillNodes();
        };
        const fillNodes = () => {
            const board = gen.targets().find((b) => String(b.boardId) === boardSel.value);
            const linked = new Set(gen.links().filter((l) => String(l.boardId) === boardSel.value).map((l) => l.nodeId));
            const free = (board?.nodes || []).filter((n) => !linked.has(n.id));
            nodeSel.innerHTML = free.length ? free.map((n) => `<option value="${esc(n.id)}">${esc(n.label)}</option>`).join('') : `<option value="">${board ? 'No more nodes that take an input' : 'No board'}</option>`;
            nodeSel.disabled = boardSel.disabled = !board;
            nodeSel.disabled = !free.length;
            linkBtn.disabled = !free.length;
        };
        boardSel.addEventListener('change', fillNodes);
        linkBtn.addEventListener('click', async () => {
            showGenErr('');
            linkBtn.disabled = true;
            try { await gen.link(Number(boardSel.value), nodeSel.value); renderGen(); }
            catch (error) { showGenErr(error?.message || 'Could not link.'); fillNodes(); }
        });
        $('[data-gen-links]').addEventListener('click', async (e) => {
            const btn = e.target.closest('[data-gen-unlink]');
            if (!btn) return;
            const [boardId, nodeId] = btn.dataset.genUnlink.split('|');
            btn.disabled = true;
            showGenErr('');
            try { await gen.unlink(Number(boardId), nodeId); renderGen(); }
            catch (error) { btn.disabled = false; showGenErr(error?.message || 'Could not unlink.'); }
        });
        renderGen();
    }

    const read = () => {
        const caption = form.elements.caption.value.replace(/["\r\n]+/g, ' ').trim();
        const start = Number(startSel.value), end = Number(endSel.value);
        if (!caption) return { error: 'A shot caption cannot be empty.', field: form.elements.caption };
        if (!Number.isFinite(start) || !Number.isFinite(end)) return { error: 'Pick a start and end time.', field: startSel };
        if (end <= start) return { error: 'End time must be after the start time.', field: endSel };
        if (!durationInput.validity.valid) return { error: 'Enter a positive duration.', field: durationInput };
        if (!holdInput.validity.valid) return { error: 'Enter 0% to 95%, or leave it blank for Auto.', field: holdInput };
        return { values: {
            caption, note: form.elements.note.value.trim(), content_type: form.elements.content_type.value, start_s: start, end_s: end,
            start_frame: form.elements.start_frame.value, mid_frame: form.elements.mid_frame.value, end_frame: form.elements.end_frame.value,
            end_hold: holdInput.value === '' ? null : holdInput.valueAsNumber / 100,
            model: form.elements.model.value, refs: [...refs], target: form.elements.target.value,
        } };
    };
    const showFieldError = (text, field) => {
        selectTab(field.closest('[data-shot-panel]').dataset.shotPanel);
        showError(text);
        field.focus();
    };
    const setBusy = (on) => {
        busy = on;
        for (const el of form.querySelectorAll('input, textarea, select, button')) if (!el.matches('[data-shot-close]')) el.disabled = on;
        if (!on) { renderRefs(); syncTimes(); if (ctx.gen) $('[data-gen-board]').dispatchEvent(new Event('change')); }
    };

    form.addEventListener('submit', async (e) => {
        e.preventDefault();
        if (busy) return;
        showError(''); confirmEl.hidden = true;
        const got = read();
        if (got.error) { showFieldError(got.error, got.field); return; }
        setBusy(true);
        try { await ctx.save(got.values); close(); }
        catch (error) { setBusy(false); showError(error?.message || 'Could not save the shot.'); }
    });

    // Regenerate: first click only shows what it would cost; the second click (Confirm) is the one that spends.
    const chosenModel = () => models.find((m) => m.id === form.elements.model.value) || null;
    regenBtn.addEventListener('click', () => {
        if (busy) return;
        showError(''); showStatus('');
        const got = read();
        if (got.error) { showFieldError(got.error, got.field); return; }
        const model = chosenModel();
        if (!form.elements.model.value) { showError('Choose a model first.'); return; }
        if (!model) { showError('That model is not in the catalog, so it cannot regenerate. Pick a listed model.'); return; }
        if (model.available === false) { showError(`${model.name} is not configured on this server.`); return; }
        if (!got.values.note) { showFieldError('Enter a prompt for this shot.', form.elements.note); return; }
        $('[data-confirm-text]').textContent = `Regenerate the ${got.values.target} frame with ${model.name}? Estimated cost: ${costText(model)}.`;
        confirmEl.hidden = false;
        $('[data-confirm-go]').focus();
    });
    $('[data-confirm-cancel]').addEventListener('click', () => { confirmEl.hidden = true; regenBtn.focus(); });
    $('[data-confirm-go]').addEventListener('click', async () => {
        const got = read();
        const model = chosenModel();
        if (busy || !model) return;
        if (got.error) { showFieldError(got.error, got.field); return; }
        confirmEl.hidden = true; showError('');
        showStatus(`Regenerating with ${model.name}… this can take a minute.`);
        setBusy(true);
        try {
            const res = await ctx.regenerate(got.values);
            const field = frameFields.find(({ key }) => key === `${got.values.target}_frame`);
            images.push({ id: res.screen_key, label: `Generated ${got.values.target} frame`, name: `${res.screen_key}.png`, thumb: res.thumb_url });
            field.record = { model: res.model_id, prompt: got.values.note, reference_assets: res.reference_files };
            for (const option of frameFields) fillFrame(option, option === field ? res.screen_key : form.elements[option.key].value);
            renderRecords();
            setBusy(false);
            showStatus(`Regenerated with ${res?.model_name || model.name} (${res?.cost_label || costText(model)}).`);
            regenBtn.focus();
            ctx.onRegenerated?.(res);
        } catch (error) {
            setBusy(false);
            showStatus('');
            showError(error?.message || 'Could not regenerate the shot.');
        }
    });
    selectTab('frames', true);
    return { close, form, backdrop };
}
