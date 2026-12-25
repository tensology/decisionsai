// Preview edits against a copy. Only Apply calls the timeline's undoable commit.
export function reviewSelection({layer, time, instruction, request, apply, upload, cues, onApplied}) {
    const dialog = document.createElement('dialog');
    dialog.className = 'cutroom-review';
    dialog.innerHTML = `<form>
        <header><h2></h2><button type="button" class="header-button" data-close-x aria-label="Close">&times;</button></header>
        <select aria-label="Selected line"></select>
        <label data-tts-wrap hidden>Voice engine
            <select data-tts-provider>
                <option value="auto">Auto (Local Kokoro ONNX if available, else Fish Audio)</option>
                <option value="kokoro">Kokoro ONNX (Local offline, zero API key)</option>
                <option value="fishaudio">Fish Audio (Cloud)</option>
                <option value="openai">OpenAI TTS (Cloud)</option>
                <option value="elevenlabs">ElevenLabs (Cloud)</option>
            </select>
        </label>
        <label>Current <output></output></label>
        <div data-fields></div>
        <label data-prompt>Instruction<textarea rows="2" placeholder="Describe the change to this selection"></textarea></label>
        <audio hidden controls></audio><p role="status"></p>
        <footer><button type="button" class="header-button" data-cancel>Cancel</button>
        <button type="button" class="header-button" data-preview></button>
        <button class="header-button primary" disabled>Apply</button></footer>
    </form>`;
    const get = s => dialog.querySelector(s);
    const select = get('select'), proposed = get('[data-fields]'), prompt = get('[data-prompt] textarea');
    const status = get('p'), preview = get('[data-preview]'), save = get('.primary'), audio = get('audio');
    const voice = layer.kind === 'audio', captions = layer.kind === 'captions', card = layer.kind === 'card';
    const lines = voice ? (Array.isArray(layer.lines) ? layer.lines : []) : captions ? cues.map(c => [c.start,c.end,c.text]) : layer.steps;
    const local = time - layer.start + Number(layer.source_start || layer.in_offset || 0);
    const clock = t => Math.floor(t / 60) + ':' + String(Math.floor(t % 60)).padStart(2,'0');
    const single = voice || captions;
    const guide = Boolean(layer.steps);
    const props = guide ? ['x','y','w','h'] : card ? ['title','subtitle','x','y','width_pct','opacity'] : ['x','y','w','h','width_pct','opacity','text'];
    const geo = Object.fromEntries(props.filter(k => layer[k] != null).map(k => [k,layer[k]]));
    get('h2').textContent = voice ? 'Regenerate one line' : captions ? 'Edit caption' : card ? 'Review card change' : 'Review layer change';
    prompt.value = instruction || '';
    get('[data-prompt]').hidden = voice;
    get('[data-tts-wrap]').hidden = !voice;
    preview.textContent = voice ? 'Preview Voice' : 'Ask AI';
    if (lines && lines.length) {
        lines.forEach(([s,e,t],i) => select.add(new Option(clock(s)+'  '+(single?t:e).slice(0,60),i)));
        select.selectedIndex = Math.max(0,lines.findLastIndex(l => l[0] <= local + 1e-6));
    } else select.hidden = true;
    let original, candidate, wav, url, lastDuration = null, revision = 0;
    function resetAudio() {
        audio.pause(); audio.hidden = true;
        if (url) URL.revokeObjectURL(url);
        url = null; wav = null;
    }
    const names = {title:'Heading',subtitle:'Subtitle',body:'Instruction text',text:voice?'Spoken line':'Text',x:'Left %',y:'Top %',w:'Width %',width_pct:'Width %',h:'Height %',opacity:'Opacity'};
    function populate(values) {
        proposed.replaceChildren();
        for (const [key,value] of Object.entries(values)) {
            const numeric = typeof value === 'number';
            const label = document.createElement('label');
            label.textContent = names[key];
            const input = document.createElement(numeric ? 'input' : 'textarea');
            if (numeric) { input.type='number'; input.step='any'; }
            else { input.rows = key === 'title' ? 1 : 2; label.className='wide'; }
            input.name=key;
            input.value=value;
            input.required=true;
            label.append(input);
            proposed.append(label);
        }
    }
    function update() {
        revision++;
        resetAudio();
        status.textContent = '';
        save.disabled = true;
        try {
            candidate = Object.fromEntries([...proposed.querySelectorAll('textarea,input')].map(input => [input.name,input.type==='number'?input.valueAsNumber:input.value.trim()]));
            if (!candidate || Object.keys(original).length !== Object.keys(candidate).length) throw Error();
            for (const [k,v] of Object.entries(original)) {
                const value = candidate[k];
                if (typeof v === 'string' ? typeof value !== 'string' || !value.trim() || value.length > ({title:30,body:105}[k] || 600)
                    : !Number.isFinite(value) || value < 0 || value > (k==='opacity'?1:100)) throw Error();
            }
            if (['w','h'].some((k,i) => candidate[k]!=null && (candidate[k]<8 || candidate[k]+(candidate[i?'y':'x']||0)>100))) throw Error();
            save.disabled = voice || JSON.stringify(candidate) === JSON.stringify(original);
        } catch { candidate = null; status.textContent = 'Check the selected fields and frame boundaries.'; }
    }
    function choose() {
        const line = lines?.[select.selectedIndex];
        if (single && !line) {
            original = {};
            proposed.replaceChildren();
            get('output').textContent = 'No timed lines on this track.';
            preview.disabled = true;
            save.disabled = true;
            status.textContent = 'Transcribe this audio track with Local Parakeet v3 first to edit individual spoken lines.';
            return;
        }
        original = single ? {text:line[2]} : guide ? {title:line[1],body:line[2],...geo} : geo;
        populate(original);
        get('output').textContent = Object.entries(original).map(([k,v]) => typeof v==='number' ? names[k]+' '+v : v).join(' · ');
        update();
    }
    select.onchange = choose;
    proposed.oninput = update;
    preview.onclick = async () => {
        if (!candidate) return;
        const version = revision;
        preview.disabled = true;
        status.textContent = 'Preparing preview…';
        save.disabled = true;
        try {
            const line = lines?.[select.selectedIndex];
            const ttsProvider = get('[data-tts-provider]')?.value || 'auto';
            const result = await request(voice ? {kind:'voice',text:candidate.text,duration:line[1]-line[0],provider:ttsProvider}
                : {kind:'proposal',instruction:prompt.value,fields:original});
            if (!dialog.open || version !== revision) return;
            if (voice) {
                resetAudio();
                lastDuration = Number(result.duration_s) || null;
                wav = new File([Uint8Array.from(atob(result.wav),c=>c.charCodeAt(0))], 'voice-'+crypto.randomUUID()+'.wav',{type:'audio/wav'});
                audio.src = url = URL.createObjectURL(wav);
                audio.hidden = false;
                save.disabled = false;
                const slotLen = (line[1] - line[0]).toFixed(2);
                const takeLen = lastDuration ? lastDuration.toFixed(2) : slotLen;
                status.textContent = `Slot ${slotLen}s · Take ${takeLen}s${result.provider ? ` (${result.provider})` : ''}. Listen before applying.`;
            } else {
                const badKeys = Object.keys(result.patch || {}).filter((k) => !(k in original));
                if (badKeys.length) throw Error(`Rejected out-of-scope fields: ${badKeys.join(', ')}`);
                const change = {...original,...result.patch};
                populate(change);
                update();
                if (candidate) status.textContent = 'Preview ready. Review the proposed value, then Apply.';
            }
        } catch (e) { status.textContent = e.message; }
        finally { preview.disabled = false; if (!voice && candidate) save.disabled = JSON.stringify(candidate)===JSON.stringify(original); }
    };
    get('form').onsubmit = async event => {
        event.preventDefault();
        if (save.disabled || !candidate) return;
        save.disabled = true;
        const i = select.selectedIndex, patch = {...candidate};
        const next = structuredClone(layer);
        try {
            if (voice || captions) {
                const stamp = t => new Date(Math.round(t*1000)).toISOString().slice(11,23);
                const file = voice ? wav : new File(['WEBVTT\n\n'+lines.map(([a,b,text],j) =>
                    stamp(a)+' --> '+stamp(b)+'\n'+(i===j?patch.text:text).replace(/&/g,'&amp;').replace(/</g,'&lt;')+'\n\n').join('')],
                    'captions-'+crypto.randomUUID()+'.vtt',{type:'text/vtt'});
                const result = await upload(file,voice?'audio':'captions');
                if (!dialog.open) return;
                if (voice) {
                    const [a,b] = lines[i], offset = Number(layer.source_start || 0);
                    const start = layer.start+a-offset, end = start+b-a;
                    if (start < layer.start-1e-6 || end > layer.start+layer.duration+1e-6) throw Error('This line crosses a trim.');
                    const parts = [];
                    if (a-offset >= .001) parts.push({...layer,duration:a-offset,lines:lines.slice(0,i)});
                    parts.push({...layer,id:crypto.randomUUID(),media_path:result.rel_path,start,duration:b-a,source_start:0,
                        lines:[[0,b-a,patch.text]],name:patch.text.slice(0,48)});
                    if (layer.start+layer.duration-end >= .001) parts.push({...layer,id:crypto.randomUUID(),start:end,
                        duration:layer.start+layer.duration-end,source_start:b,lines:lines.slice(i+1)});
                    await apply(parts);
                } else { next.media_path=result.rel_path; await apply([next]); }
            } else {
                if (guide) {
                    next.steps[i]=[lines[i][0],patch.title,patch.body];
                    delete patch.title; delete patch.body;
                }
                await apply([{...next,...patch}]);
            }
            dialog.close();
            onApplied?.();
        } catch(e) { status.textContent=e.message; save.disabled=false; }
    };
    get('[data-cancel]').onclick=()=>dialog.close();
    get('[data-close-x]').onclick=()=>dialog.close();
    dialog.addEventListener('mousedown', (e) => { if (e.target === dialog && !preview.disabled) dialog.close(); });
    dialog.onclose=()=>{resetAudio();dialog.remove();};
    document.body.append(dialog);
    choose();
    dialog.showModal();
}
