// Double-click details for a storyboard shot: picture, caption, prompt, start/end time, model, linked assets and
// a Regenerate button. The host (conversation.js) supplies the data and the save/regenerate calls; nothing here
// talks to a server, so it can be tested with stubs and can never spend by itself.
import { esc } from './canvas-chrome.js?v=20261103-ifaces3';

const STEP = 5, DEFAULT_MAX = 300;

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
    const { node, caption, timing, stored, models, pool } = ctx;
    const max = rangeMax([...(ctx.boardEnds || []), timing.end_s]);
    const refs = [...(stored.refs || [])];
    const poolById = new Map(pool.map((a) => [a.id, a]));
    const timeSelect = (name, label, current) => `<label>${label}<select name="${name}">${timeOptions(max, current).map((o) => `<option value="${o.value}"${Math.abs(o.value - current) < 1e-9 ? ' selected' : ''}>${esc(o.label)}</option>`).join('')}</select></label>`;
    const backdrop = document.createElement('div');
    backdrop.className = 'plan-shot-modal-backdrop';
    backdrop.innerHTML = `<form class="plan-shot-modal" role="dialog" aria-modal="true" aria-label="Frame details: ${esc(caption)}" novalidate>
        <button type="button" class="plan-shot-modal-close" data-shot-close aria-label="Close" title="Close (Esc)">&times;</button>
        <div class="plan-shot-modal-pic">${ctx.frameSrc ? `<img src="${esc(ctx.frameSrc)}" alt="Frame preview of ${esc(caption)}">` : '<div class="plan-regen-noimg">No frame yet</div>'}</div>
        <label>Caption<input type="text" name="caption" maxlength="80" value="${esc(caption)}" autocomplete="off"></label>
        <label>Prompt &amp; shot direction<textarea name="note" rows="5" placeholder="Describe camera, subject, action, lighting, and audio beat cue...">${esc(stored.note || '')}</textarea></label>
        <div class="plan-shot-modal-times">
            ${timeSelect('start_s', 'Start', timing.start_s)}
            ${timeSelect('end_s', 'End', timing.end_s)}
            <label>Model<select name="model">${modelOptionsHtml(models, stored.model || '')}</select></label>
        </div>
        <section class="plan-shot-modal-refs" aria-label="References">
            <h4>References</h4>
            <ul class="plan-shot-modal-ref-list" data-ref-list></ul>
            <div class="plan-shot-modal-ref-add" data-ref-add>
                <select aria-label="Asset to link" data-ref-pick></select>
                <button type="button" class="header-button" data-ref-add-btn>Add</button>
            </div>
        </section>
        ${ctx.gen ? `<section class="plan-shot-modal-refs" aria-label="Link to a generative node">
            <h4>Link to</h4>
            <ul class="plan-shot-modal-ref-list" data-gen-links></ul>
            <div class="plan-shot-modal-ref-add">
                <select aria-label="Generative board" data-gen-board></select>
                <select aria-label="Node on that board" data-gen-node></select>
                <button type="button" class="header-button" data-gen-link>Link</button>
            </div>
            <p class="plan-shot-modal-error" role="alert" data-gen-error hidden></p>
        </section>` : ''}
        <p class="plan-shot-modal-error" role="alert" data-shot-error hidden></p>
        <p class="plan-shot-modal-status" role="status" data-shot-status hidden></p>
        <div class="plan-shot-modal-confirm" data-shot-confirm hidden>
            <span data-confirm-text></span>
            <button type="button" class="header-button primary" data-confirm-go>Confirm regenerate</button>
            <button type="button" class="header-button" data-confirm-cancel>Cancel</button>
        </div>
        <footer class="plan-shot-modal-foot">
            <button type="button" class="header-button" data-shot-regen>Regenerate</button>
            <button type="submit" class="header-button primary" data-shot-save>Save</button>
        </footer>
    </form>`;
    document.body.append(backdrop);
    const form = backdrop.querySelector('form');
    const $ = (sel) => form.querySelector(sel);
    const errorEl = $('[data-shot-error]'), statusEl = $('[data-shot-status]'), confirmEl = $('[data-shot-confirm]');
    const regenBtn = $('[data-shot-regen]'), saveBtn = $('[data-shot-save]');
    let busy = false;

    const showError = (text) => { errorEl.textContent = text || ''; errorEl.hidden = !text; };
    const showStatus = (text) => { statusEl.textContent = text || ''; statusEl.hidden = !text; };
    const close = () => {
        document.removeEventListener('keydown', onKey, true);
        backdrop.remove();
        ctx.onClose?.();
    };
    const onKey = (e) => { if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); if (!busy) close(); } };
    document.addEventListener('keydown', onKey, true);
    backdrop.addEventListener('mousedown', (e) => { if (e.target === backdrop && !busy) close(); });
    $('[data-shot-close]').addEventListener('click', () => { if (!busy) close(); });

    // End can never be before Start: earlier End options are disabled, and a selected one that became invalid is flagged.
    const startSel = form.elements.start_s, endSel = form.elements.end_s;
    const syncTimes = () => {
        const start = Number(startSel.value);
        for (const opt of endSel.options) opt.disabled = Number(opt.value) < start - 1e-9;
        const bad = Number(endSel.value) < start - 1e-9;
        endSel.setAttribute('aria-invalid', String(bad));
        if (bad) showError('End time must not be before the start time.');
        else if (errorEl.dataset.kind === 'times') showError('');
        errorEl.dataset.kind = bad ? 'times' : '';
        return !bad;
    };
    startSel.addEventListener('change', syncTimes);
    endSel.addEventListener('change', syncTimes);
    syncTimes();

    const renderRefs = () => {
        const list = $('[data-ref-list]');
        list.innerHTML = refs.length ? refs.map((id) => {
            const a = poolById.get(id);
            return `<li data-ref="${esc(id)}"><span><strong>${esc(a?.label || id)}</strong> <small>${esc(a ? a.detail : 'no longer in the Assets pool')}</small></span><button type="button" class="header-button" data-ref-remove="${esc(id)}" aria-label="Remove ${esc(a?.label || id)} from this shot">Remove</button></li>`;
        }).join('') : '<li class="plan-shot-modal-ref-empty">No assets linked to this shot.</li>';
        const free = pool.filter((a) => !refs.includes(a.id));
        const pick = $('[data-ref-pick]');
        pick.innerHTML = free.length ? free.map((a) => `<option value="${esc(a.id)}">${esc(a.label)} — ${esc(a.detail)}</option>`).join('')
            : `<option value="">${pool.length ? 'All assets are linked' : 'No assets in the pool yet (Setup › Assets)'}</option>`;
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
        if (!caption) return { error: 'A frame caption cannot be empty.' };
        if (!Number.isFinite(start) || !Number.isFinite(end)) return { error: 'Pick a start and end time.' };
        if (end < start) return { error: 'End time must not be before the start time.' };
        if (end === start) return { error: 'End time must be after the start time.' };
        return { values: { caption, note: form.elements.note.value.trim(), start_s: start, end_s: end, model: form.elements.model.value, refs: [...refs] } };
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
        if (got.error) { showError(got.error); return; }
        setBusy(true);
        try { await ctx.save(got.values); close(); }
        catch (error) { setBusy(false); showError(error?.message || 'Could not save the frame.'); }
    });

    // Regenerate: first click only shows what it would cost; the second click (Confirm) is the one that spends.
    const chosenModel = () => models.find((m) => m.id === form.elements.model.value) || null;
    regenBtn.addEventListener('click', () => {
        if (busy) return;
        showError(''); showStatus('');
        const got = read();
        if (got.error) { showError(got.error); return; }
        const model = chosenModel();
        if (!form.elements.model.value) { showError('Choose a model first.'); return; }
        if (!model) { showError('That model is not in the catalog, so it cannot regenerate. Pick a listed model.'); return; }
        if (model.available === false) { showError(`${model.name} is not configured on this server.`); return; }
        $('[data-confirm-text]').textContent = `Regenerate this frame with ${model.name}? Estimated cost: ${costText(model)}.`;
        confirmEl.hidden = false;
        $('[data-confirm-go]').focus();
    });
    $('[data-confirm-cancel]').addEventListener('click', () => { confirmEl.hidden = true; regenBtn.focus(); });
    $('[data-confirm-go]').addEventListener('click', async () => {
        const got = read();
        const model = chosenModel();
        if (busy || got.error || !model) { if (got.error) showError(got.error); return; }
        confirmEl.hidden = true; showError('');
        showStatus(`Regenerating with ${model.name}… this can take a minute.`);
        setBusy(true);
        try {
            const res = await ctx.regenerate({ model_id: model.id, note: got.values.note, start_s: got.values.start_s, end_s: got.values.end_s, shot_label: got.values.caption, refs: [...refs] });
            const img = $('.plan-shot-modal-pic img');
            if (img && res?.thumb_url) img.src = res.thumb_url;
            else if (!img && res?.thumb_url) $('.plan-shot-modal-pic').innerHTML = `<img src="${esc(res.thumb_url)}" alt="Frame preview of ${esc(got.values.caption)}">`;
            setBusy(false);
            showStatus(`Regenerated with ${res?.model_name || model.name} (${res?.cost_label || costText(model)}).`);
            ctx.onRegenerated?.(res);
        } catch (error) {
            setBusy(false);
            showStatus('');
            showError(error?.message || 'Could not regenerate the frame.');
        }
    });
    form.elements.caption.focus();
    return { close, form, backdrop };
}
