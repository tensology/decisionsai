import { esc, openDrawer } from './canvas-chrome.js?v=20261103-ifaces3';

export function openFinalRender({ opener, title, models, duration, candidates, defaultRefs, context, audio, audioLayerCount = 0, closing, latest, submit, videoUrl }) {
    const choices = models.filter((model) => model.kind === 'video' && model.duration_s >= duration);
    const audioParts = [audio ? esc(audio) : '', audioLayerCount ? `${audioLayerCount} audio ${audioLayerCount === 1 ? 'layer' : 'layers'}` : ''].filter(Boolean);
    const audioNote = audioParts.length ? ` Final assembly mixes ${audioParts.join(' + ')}.` : '';
    const { drawer } = openDrawer({ title: 'Render final', opener, className: 'plan-final-render', html: `
        <div class="plan-final-body">
        <div class="plan-final-summary">
            <strong>${esc(title)}</strong>
            <span>${duration.toFixed(3)} s${audioParts.length ? ` · ${audioParts.join(' + ')}` : ''}</span>
        </div>
        <label>Video model<select data-final-model aria-label="Video model">
            <option value="">Choose a video model</option>
            ${choices.map((m) => `<option value="${esc(m.id)}"${m.available ? '' : ' disabled'}>${esc(m.name)}</option>`).join('')}
        </select></label>
        <fieldset>
            <legend>Model input images</legend>
            <p class="plan-final-hint" data-final-limit>Choose a model to see its image limit.</p>
            <div class="plan-final-selected" data-final-selected></div>
            <details><summary>Change input images</summary>
                <div class="plan-final-references">
                    ${candidates.map((frame) => `<label><input type="checkbox" value="${esc(frame.key)}" data-final-reference disabled>
                        <img src="${esc(frame.thumb)}" alt="" loading="lazy"><span>${esc(frame.label)}</span></label>`).join('')}
                </div>
            </details>
        </fieldset>
        ${closing ? `<p class="plan-final-hint">Final assembly holds the last storyboard image from ${closing.at.toFixed(2)} s.${audioNote}</p>`
            : audioNote ? `<p class="plan-final-hint">${audioNote.trim()}</p>` : ''}
        <details><summary>Story context sent to the model</summary><pre tabindex="0">${esc(context)}</pre></details>
        <div class="plan-final-output" data-final-output hidden></div>
        </div>
        <footer><p class="plan-final-hint" role="status" data-final-status></p>
            <button type="button" class="header-button primary" data-final-generate disabled>Generate</button>
        </footer>
    ` });
    const $ = (selector) => drawer.querySelector(selector);
    const picker = $('[data-final-model]');
    const selections = [...drawer.querySelectorAll('[data-final-reference]')];
    const button = $('[data-final-generate]');
    const limit = $('[data-final-limit]');
    const status = $('[data-final-status]');
    let request = null;
    let revision = 0;

    const showResult = (render) => {
        if (!render?.screen_key) return;
        const href = videoUrl(render.screen_key);
        const output = $('[data-final-output]');
        output.innerHTML = `<strong>Latest final render</strong><video controls playsinline preload="metadata" tabindex="0" aria-label="Final render" src="${esc(href)}"></video>
            <a tabindex="0" href="${esc(href)}" download="${esc(render.screen_key)}.mp4">Download MP4</a>`;
        output.hidden = false;
    };
    showResult(latest);
    const modelSelected = () => choices.find((model) => model.id === picker.value);
    const review = async () => {
        const version = ++revision;
        const model = modelSelected();
        const refs = selections.filter((input) => input.checked).map((input) => input.value);
        $('[data-final-selected]').innerHTML = candidates.filter((frame) => refs.includes(frame.key)).map((frame) => `
            <figure><img src="${esc(frame.thumb)}" alt=""><figcaption>${esc(frame.label)}</figcaption></figure>
        `).join('');
        request = null;
        button.disabled = true;
        if (!model) {
            status.textContent = choices.length ? '' : 'The video catalog has no model long enough for this storyboard.';
            return;
        }
        limit.textContent = `${refs.length} selected · up to ${model.max_images} ${model.max_images === 1 ? 'image' : 'images'} in storyboard order. ${model.notes || ''}`.trim();
        if (refs.length > model.max_images || refs.length < model.min_images) {
            status.textContent = `Choose ${model.min_images === model.max_images ? model.min_images : `${model.min_images} to ${model.max_images}`} input images.`;
            return;
        }
        const draft = {
            run_id: crypto.randomUUID().replaceAll('-', ''), model_id: model.id,
            prompt: context, reference_screens: refs, duration_s: duration,
            ...(closing ? { closing_frame: closing.key, closing_at_s: closing.at } : {}),
        };
        status.textContent = 'Checking model and files…';
        try {
            const quote = await submit({ ...draft, dry_run: true });
            if (version !== revision) return;
            if (!quote.available) throw new Error('The selected model is unavailable.');
            request = draft;
            status.textContent = `Estimated cost ${quote.cost_label || 'unavailable'}${quote.reference_files.length ? ` · ${quote.reference_files.join(', ')}` : ''}`;
            button.disabled = false;
        } catch (error) {
            if (version === revision) status.textContent = error.message;
        }
    };
    picker.addEventListener('change', () => {
        const model = modelSelected();
        const defaults = new Set(defaultRefs.slice(0, model?.max_images || 0));
        for (const input of selections) {
            input.checked = defaults.has(input.value);
            input.disabled = !model?.max_images;
        }
        void review();
    });
    for (const input of selections) input.addEventListener('change', review);
    button.addEventListener('click', async () => {
        if (!request || button.disabled) return;
        button.disabled = picker.disabled = true;
        selections.forEach((input) => { input.disabled = true; });
        status.textContent = 'Generating picture and assembling the final video…';
        try {
            const output = await submit({ ...request, dry_run: false });
            if (!output.ok) throw new Error('The runner did not return a completed video.');
            showResult(output);
            $('[data-final-output]').scrollIntoView({ block: 'nearest' });
            request = null;
            status.textContent = 'Final video saved to this storyboard.';
        } catch (error) {
            status.textContent = error.message;
            button.disabled = false;
        } finally {
            picker.disabled = false;
            selections.forEach((input) => { input.disabled = !modelSelected()?.max_images; });
        }
    });
}
