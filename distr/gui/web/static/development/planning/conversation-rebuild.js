    export function scanWarnings(items, warnings, previous = {}) {
        const out = { ...(previous || {}) };
        for (const raw of Array.isArray(warnings) ? warnings : []) {
            const m = /^([a-z_]+):\s*(.*)$/s.exec(String(raw));
            const item = m && items.find((i) => i.item_type === m[1]);
            if (!item || !m[2]) continue;
            out[item.id] = [...new Set([...(out[item.id] || []), m[2]])];
        }
        return out;
    }

    export function rebuildStatusHtml(percent, label = 'Rebuilding interface') {
        const n = Math.max(0, Math.min(100, Math.round(percent)));
        return `<div class="plan-rebuild-status" role="status">
            <p>${label}</p>
            <div class="plan-rebuild-track" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${n}" aria-valuetext="${n}%">
                <span class="plan-rebuild-bar" style="width:${n}%"></span>
                <span class="plan-rebuild-pct" aria-hidden="true">${n}%</span>
            </div>
        </div>`;
    }
    export function paintRebuildPercent(root, percent) {
        const n = Math.max(0, Math.min(100, Math.round(percent)));
        const track = root.querySelector('#plan-preview .plan-rebuild-track');
        if (!track) return;
        track.setAttribute('aria-valuenow', String(n));
        track.setAttribute('aria-valuetext', `${n}%`);
        const bar = track.querySelector('.plan-rebuild-bar');
        const label = track.querySelector('.plan-rebuild-pct');
        if (bar) bar.style.width = `${n}%`;
        if (label) label.textContent = `${n}%`;
    }
    // The rebuild route is one POST with no progress events. The bar eases toward 90 while that
    // request is in flight and reaches 100 only when the response arrives.
    export function startRebuildProgress(session, root) {
        clearInterval(session.rebuildTimer);
        session.rebuildPercent = 4;
        session.rebuildTimer = setInterval(() => {
            if (!session.rebuildingInterfaces && !session.rescanningImages) { clearInterval(session.rebuildTimer); session.rebuildTimer = 0; return; }
            const current = session.rebuildPercent || 0;
            if (current >= 90) return;
            session.rebuildPercent = Math.min(90, current + Math.max(0.8, (90 - current) * 0.08));
            paintRebuildPercent(root, session.rebuildPercent);
        }, 450);
    }
    export function concretePageRoute(route) {
        const value = String(route || '');
        if (!/^\/[A-Za-z0-9._~/-]*$/.test(value) || value.includes('..')) return '';
        return value;
    }
    export function mountShotEye(root, canvas, text) {
        if (root.querySelector('.iface-shot-eye') || canvas.el.querySelector('.iface-shot-eye')) return;
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'iface-shot-eye';
        button.title = text;
        button.setAttribute('aria-label', text);
        button.innerHTML = '<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true"><path d="M1.5 8S4 3.5 8 3.5 14.5 8 14.5 8 12 12.5 8 12.5 1.5 8 1.5 8Z" fill="none" stroke="currentColor" stroke-width="1.4"/><circle cx="8" cy="8" r="2" fill="none" stroke="currentColor" stroke-width="1.4"/></svg><span></span>';
        button.querySelector('span').textContent = text;
        const rebuild = root.querySelector('#plan-rebuild-sitemap');
        if (rebuild) rebuild.after(button);
        else (root.querySelector('.plan-iface-actions') || canvas.el.querySelector('.erd-body'))?.append(button);
    }
    // Which saved image belongs to a card (generative output first, then the screen key, then name and route guesses).
    export const shotSlug = (value) => String(value || '').normalize('NFKD').replace(/[^\w\s-]/g, ' ').trim().toLowerCase().replace(/[\s_]+/g, '-').replace(/-+/g, '-').replace(/^[^a-z]+/, '');
    export const matchSavedShot = (status, node) => {
        const saved = new Set(status.saved || []);
        const shots = status.shots && typeof status.shots === 'object' ? status.shots : {};
        const route = String(node.route || '').split(/[?#]/)[0].replace(/\/+$/, '') || '/';
        const candidates = [
            node.startFrame,
            node.source ? `gen-${String(node.source).replace(':', '-')}` : '',
            node.screenKey,
            node.screenKey && String(node.screenKey).replace(/^page-/, ''),
            shotSlug(node.label),
            shotSlug(route),
            route.replace(/^\/+/, '').replace(/\//g, '-'),
        ].filter(Boolean);
        for (const name of candidates) {
            if (shots[name] || ['.png', '.jpg', '.jpeg', '.webp'].some((ext) => saved.has(`${name}${ext}`))) return name;
        }
        const norm = (value) => String(value || '').split(/[?#]/)[0].replace(/\/+$/, '') || '/';
        for (const [name, meta] of Object.entries(shots)) {
            const shotRoute = norm(meta?.route || meta?.url || '');
            if (shotRoute === route || shotRoute === route.replace(/\/:[^/]+$/g, '')) return name;
        }
        return '';
    };
    // ---- Export PDF (header button): sitemap for website boards, shots + generative summary for video boards -------
