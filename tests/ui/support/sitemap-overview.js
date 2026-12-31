import { sitemapIndex } from './sitemap-tree-layout.js?v=phase5';

const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({
    '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'
})[c]);
const button = (key, label, attrs='') => `<button type="button" data-key="${esc(key)}" ${attrs}>${label}</button>`;
const names = list => [...new Set(list)];
const human = s => esc(String(s || '').replace(/[-_]/g,' '));
const options = (label, field, choices, value) => `<label>${label}<select data-field="${field}">${choices.map(c=>
    `<option value="${esc(c)}" ${c===value?'selected':''}>${human(c)}</option>`).join('')}</select></label>`;

export function mountOverview(host, data, state, imageUrl, canvas) {
    const {pages, groups, byId} = sitemapIndex(data);
    const root = document.createElement('section');
    root.className = 'site-overview';
    root.setAttribute('aria-label','Interactive sitemap');
    host.replaceChildren(root);
    const narrow = () => root.clientWidth < 720;
    const count = pages.reduce((n,p)=>n+p.variants.length,0);
    const prefs = state.prefs ||= {};
    state.view ||= 'Overview';
    state.query ||= '';
    state.zoom ||= 100;
    const selected = () => byId.get(state.id);
    const focus = key => {
        const el = root.querySelector('[data-key="'+CSS.escape(key)+'"]');
        el?.focus({preventScroll:true});
        el?.scrollIntoView({block:'nearest',inline:'nearest'});
    };
    const byRoute = new Map();
    for (const p of pages) for (const route of [p.route,...p.aliases])
        byRoute.set(route,byRoute.has(route)&&byRoute.get(route)!==p ? null : p);
    const tabs = ['Overview','Journeys','Engineering'];
    const evidence = l => ({verified:'Observed',inferred:'Inferred',stale:'Stale'})[l.result] || 'Unverified';
    const matches = (...values) => values.join(' ').toLowerCase().includes(state.query.trim().toLowerCase());
    function reference(route, key, link) {
        const page = byRoute.get(route);
        return page ? button('ref:'+key, esc(page.label), 'data-id="'+esc(page.id)+'" data-link="'+esc(link?.id)+'"')
            : esc(route||'Unknown destination');
    }
    function journeys() {
        const seen = new Map();
        const edges = [...data.transitions.map(t=>({...t,origin:t.route,result:'inferred'})),...data.links]
            .filter(l=>l.kind==='redirect'||byRoute.get(l.destination)||l.flow)
            .sort((a,b)=>Number(b.result==='verified')-Number(a.result==='verified') ||
                Number(b.kind==='redirect')-Number(a.kind==='redirect'));
        const rows = [];
        for (const l of edges) {
            const label = l.kind==='redirect'?'Transition':l.flow || l.action || l.kind;
            const meta = [evidence(l),label,l.flow && l.action,l.role,l.precondition].filter(Boolean).join(' · ');
            if (!matches(meta,l.origin,l.destination,l.action,byRoute.get(l.destination)?.label)) continue;
            const id = JSON.stringify([l.origin,l.destination,meta,l.action]);
            if (!seen.has(id)) seen.set(id,{l,meta,widths:new Set()});
            const group=seen.get(id);
            if (l.viewport) group.widths.add(l.viewport);
            if (l.viewport===(narrow()?'phone':'desktop')) group.l=l;
        }
        for (const {l,meta,widths} of seen.values()) {
            rows.push(`<div class="sm-entry"><small>${esc(meta)}${widths.size?' · '+esc([...widths].join(' / ')):''}</small><div>${reference(l.origin,l.id+'-from',l)}
                → ${reference(l.destination,l.id+'-to',l)}</div>${l.destination && (byRoute.has(l.origin) || byRoute.has(l.destination)) ? `<code>${esc(l.origin)} → ${esc(l.destination)}</code>` : ''}</div>`);
        }
        return '<h3>Routes and transitions</h3>'+ (rows.join('') || '<p>No matching journeys recorded</p>');
    }
    function engineering() {
        const rows = [];
        for (const e of data.technical) {
            if (!matches(e.route,e.method,e.kind,e.owner)) continue;
            rows.push(`<div class="sm-entry"><small>${esc(e.kind)} · ${esc(e.method)}</small>
                <code>${esc(e.route)}</code>${esc(e.owner)}</div>`);
        }
        const owners = pages.filter(p=>matches(p.terms)).map(p=>button('page:'+p.id,
            '<span>'+esc(p.label)+'<code>'+esc(p.route)+' · '+esc(p.owner || 'Unknown handler')+'</code></span>'));
        return '<div class="sm-engineering"><section><h3>Technical entries</h3>'+(rows.join('')||'<p>No matching entries</p>')+
            '</section><section class="sm-list"><h3>Page handlers</h3>'+(owners.join('')||'<p>No matching pages</p>')+'</section></div>';
    }
    function review() {
        const combined = new Map();
        for (const r of [...data.legacy,...data.unresolved]) combined.set(r.id,{...combined.get(r.id),...r});
        const rows = [...combined.values()].filter(r=>matches(r.route,r.kind,r.reasons));
        return '<h3>Legacy and unresolved entries</h3>'+ (rows.map((r,i)=>
            `<div class="sm-entry"><small>${esc(r.kind || 'Unresolved')}</small> ${byRoute.has(r.route)?reference(r.route,'review'+i):''}
            <code>${esc(r.route)}</code>${esc(r.reasons?.join(' · '))}</div>`).join('') || '<p>No matching entries</p>');
    }
    function variant(p) {
        const rows = p.variants;
        const pref = prefs[p.id] ||= {};
        const first = rows.find(v=>v.capture && v.viewport===(narrow()?'phone':'desktop')) || rows.find(v=>v.capture) || rows[0];
        if (!first) return {};
        const role = rows.some(v=>v.role===pref.role) ? pref.role : first.role;
        const subset = rows.filter(v=>v.role===role);
        const available = subset.filter(v=>v.state===pref.state);
        const all = available.length ? available : subset.filter(v=>v.state===(subset.find(r=>r.capture)||subset[0])?.state);
        return all.find(v=>v.viewport===(pref.viewport||first.viewport)) || all[0] || first;
    }
    function inspector(p) {
        const v = variant(p);
        const list = p.variants;
        const requested = prefs[p.id]?.role;
        const media = (key, title) => key ? `<figure class="${v.viewport==='phone'?'sm-phone':''}"><figcaption>${title}</figcaption><img src="${esc(imageUrl(key))}" alt="${esc(p.label)} ${title}"></figure>` : '<p>Outline unavailable</p>';
        const roleRows = list.filter(r=>r.role===v.role);
        const controls = v.role ? `<div class="sm-fields">
            ${options('Role','role',names(list.map(r=>r.role)),v.role)}
            ${options('State','state',names(roleRows.map(r=>r.state)),v.state)}
            ${options('Width','viewport',names(roleRows.filter(r=>r.state===v.state).map(r=>r.viewport)),v.viewport)}</div>` : '';
        const links = data.links.filter(l=>byRoute.get(l.destination)===p && l.origin!==p.route && (!v.role||v.role===l.role) && (!l.viewport||l.viewport===v.viewport));
        const arrival = names(links.sort((a,b)=>Number(b.result==='verified')-Number(a.result==='verified')).map(l=>
            `${evidence(l)} · ${l.origin} · ${l.action||l.kind} · ${l.role||'unknown'}`));
        return `<article class="sm-detail">
            ${button('back',state.compare?'‹ Back to page':'‹ Back to list')}
            <p>Sitemap / ${esc(p.branch)}</p><h2>${esc(p.label)}</h2><code>${esc(p.route)}</code>
            ${requested && requested!==v.role?'<p>Blocked · No '+esc(requested)+' capture. Showing an available role below.</p>':''}
            ${controls}
            <p>${v.capture ? 'Captured'+(v.fixture?' · Test data':'') : 'Blocked · '+human(v.reason||v.status||'No capture')}${v.final&&v.final!==p.route?' → '+esc(v.final):''}
            ${v.warning?' · '+esc(v.warning):''}</p>
            ${!state.compare && v.capture && (v.pencil || v.outline) ? button('compare','Compare','class="sm-accent"'):''}
            <div class="sm-media">${state.compare||!(v.pencil || v.outline)?media(v.capture,'Capture'):''}${(v.pencil || v.outline)?media(v.pencil || v.outline,'Pencil draft'):v.capture?'<p>Outline unavailable</p>':''}</div>
            <h3>How users arrive</h3>${arrival.map(a=>'<p>'+esc(a)+'</p>').join('')||'<p>No incoming link verified</p>'}
            ${p.overlays.length?'<h3>Page states</h3>'+p.overlays.map(esc).join(', '):''}
            </article>`;
    }
    function pageRow(p) {
        const status = p.variants.some(v=>v.capture) ? 'Captured' : 'Blocked';
        return button('page:'+p.id,`<span>${esc(p.label)}<code>${state.query?esc(p.branch)+' · ':''}${esc(p.route)}</code></span><small>${status}</small>`,
            `aria-current="${state.id===p.id}"`);
    }
    function tree() {
        const query = state.query.trim().toLowerCase();
        let term=query;
        if (/^https?:\/\//.test(query)) {
            try {term=new URL(query).pathname;} catch { /* incomplete URL */ }
        }
        const hits = pages.filter(p=>p.terms.includes(term))
            .sort((a,b)=>Number(b.aliases.includes(term))-Number(a.aliases.includes(term)));
        const group = groups.find(g=>g.name===state.branch);
        const rail = groups.map(g=>button('group:'+g.name,`<span>${esc(g.name)}</span><small>${g.pages.length}</small>`,
            `aria-expanded="${group===g}"`)).join('');
        const rows = query ? hits : group?.pages;
        if (!rows) return '<nav class="sm-grid" aria-label="Branches">'+(groups.map(g=>button('group:'+g.name,`<span>${esc(g.name)}<code>${[...new Set(g.pages.map(p=>esc(p.label)))].slice(0,3).join(' · ')}</code></span><small>${g.pages.length}</small>`, 'aria-expanded="false"')).join('') || '<p>No confirmed pages</p>')+'</nav>';
        return `<div class="sm-tree"><nav aria-label="Branches">${rail || '<p>No confirmed pages</p>'}</nav>
            <section class="sm-list"><h3 class="${query?'':'sm-group-name'}">${query?'Search results':esc(group.name)}</h3>${rows.map(pageRow).join('')||'<p>No matching pages</p>'}</section></div>`;
    }

    function draw(key) {
        const p = selected();
        root.innerHTML = `<header><strong>${esc(data.name)} / Sitemap</strong>${button('canvas','Canvas')}
            <div class="sm-counts">${pages.length} ${pages.length===1?"page":"pages"} · ${count} state views · ${data.technical.length} technical · ${data.unresolved.length} unresolved</div>
            ${data.stale.length?'<div>Stale or missing evidence · '+data.stale.map(esc).join(', ')+'</div>':''}
            ${p?'':`<div class="sm-tabs">${tabs.map(t=>button('view:'+t,t,'aria-pressed="'+(state.view===t&&!state.review)+'"')).join('')}
                ${state.view==='Overview'?button('review','Review','aria-pressed="'+!!state.review+'"'):''}</div>
                <div class="sm-tools"><input type="search" aria-label="Find a page" placeholder="Find a page or URL" value="${esc(state.query)}">
                ${button('minus','−','aria-label="Zoom out"')}${button('reset',state.zoom+'%')}${button('plus','+','aria-label="Zoom in"')}</div>`}
            </header><div class="sm-scroll" tabindex="0" style="--sm-size:${14*state.zoom/100}px">
            ${p?inspector(p):state.view==='Journeys'?journeys():state.view==='Engineering'?engineering():state.review?review():tree()}</div>`;
        const scroller=root.querySelector('.sm-scroll');
        scroller.scrollTop=p ? state.detail || 0 : state.scroll || 0;
        scroller.onscroll=()=>{ if (scroller.isConnected) state[p?'detail':'scroll']=scroller.scrollTop; };
        if(key) focus(key);
    }
    function back() {
        if (state.compare) {state.compare=false; state.detail=state.before; draw('compare');}
        else if (state.id) {const id=state.id; state.id=null; draw(state.returnKey||'page:'+id);}
        else {const name=state.branch; state.branch=null; state.query=''; state.scroll=0; draw('group:'+name);}
    }
    root.onclick = e => {
        const key=e.target.closest('button')?.dataset.key;
        if (!key) return;
        const value=key.slice(key.indexOf(':')+1);
        if(key.startsWith('view:') || key==='review') {
            state.review=key==='review'&&!state.review;
            state.view=key==='review'?'Overview':value;
            state.scroll=0; state.query=''; state.branch=null;
            return draw(key);
        }
        if(key==='canvas') return canvas();
        if(key==='back') return back();
        if(key==='compare') {state.before=state.detail; state.detail=0; state.compare=true; return draw('back');}
        if(key.startsWith('group:')) {
            state.branch=state.branch===value&&!state.query?null:value;
            state.query=''; state.scroll=0;
            draw(key);
            if(state.branch) root.querySelector('.sm-list button')?.focus({preventScroll:true});
            return;
        }
        if(key.startsWith('page:') || key.startsWith('ref:')) {
            const {id,link} = e.target.closest('button').dataset;
            const target = byId.get(id||value);
            state.returnKey=key;
            const edge = link && data.links.find(l=>l.id===link);
            if (edge) {
                const match = target.variants.find(v=>v.role===edge.role && v.viewport===edge.viewport &&
                    v.state===edge.precondition && edge.origin===target.route);
                prefs[target.id]={role:edge.role,viewport:edge.viewport,state:match?.state};
            }
            state.scroll=root.querySelector('.sm-scroll').scrollTop;
            state.branch=target.branch;
            state.id=target.id; state.detail=0; return draw('back');
        }
        state.zoom=key==='reset'?100:Math.min(150,Math.max(90,state.zoom+(key==='plus'?10:-10)));
        draw(key);
    };
    root.onchange=e=>{
        const field=e.target.dataset.field;
        if (!field) return;
        const v=variant(selected());
        state.compare=false;
        prefs[state.id]={role:v.role,state:v.state,viewport:v.viewport,[field]:e.target.value};
        draw();
        root.querySelector('[data-field="'+field+'"]').focus();
    };
    root.oninput=e=>{
        if(e.target.type!=='search') return;
        const {value,selectionStart}=e.target;
        state.query=value; state.scroll=0;
        draw();
        const input=root.querySelector('input');
        input.focus(); input.setSelectionRange(selectionStart,selectionStart);
    };
    root.onkeydown=e=>{
        if(e.key==='Escape' && (state.id||state.branch||state.query||state.review)) {
            e.stopPropagation();e.preventDefault();
            if(!state.id && (state.query || state.review)) {
                state.review=false;state.query='';state.scroll=0;
                draw('view:'+state.view);
            } else back();
        }
        if(e.key==='Enter'&&e.target.type==='search') {
            e.preventDefault();
            root.querySelector('[data-key^="page:"],[data-key^="ref:"]')?.click();
        }
    };
    root.addEventListener('error',e=>{
        if(e.target.tagName==='IMG') e.target.replaceWith(document.createTextNode('Evidence unavailable'));
    },true);
    draw();
}

