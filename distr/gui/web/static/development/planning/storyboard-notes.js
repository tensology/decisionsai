import { parseReferences, safeReferenceUrl } from './film-bible.js?v=20261207-slice3b';
import { markdownToEditableHtml } from './inline-edit/markdown.js';

const icons = {
    chat: '<path d="M4 4h16v12H9l-5 4zM8 9h8m-8 3h5"/>',
    notes: '<path d="M5 3h14v13l-5 5H5zM14 21v-5h5M9 8h6m-6 4h6"/>',
};

export function mountStoryboardNotes(root, { esc, expand, load, editProject, reference, setup }) {
    const panel = root.querySelector('#plan-conversation');
    const switcher = document.createElement('div');
    switcher.className = 'story-switch';
    switcher.setAttribute('role', 'group');
    switcher.setAttribute('aria-label', 'Storyboard sidebar');
    switcher.innerHTML = ['Chat', 'Notes'].map(label => {
        const key = label.toLowerCase();
        return `<button type="button" data-story-panel="${key}" title="${label}" aria-label="${label}" aria-controls="${key === 'chat' ? 'plan-chat-body' : 'story-notes'}"><svg viewBox="0 0 24 24" aria-hidden="true">${icons[key]}</svg><span>${label}</span></button>`;
    }).join('');
    panel.querySelector('header').append(switcher);
    const notes = document.createElement('aside');
    notes.id = 'story-notes';
    notes.setAttribute('aria-label', 'Storyboard notes');
    notes.innerHTML = '<section data-story-shot></section><section data-story-project></section>';
    panel.append(notes);
    const shot = notes.firstElementChild, project = notes.lastElementChild;
    let active = false, enabled = false, loading = false, selection;
    function show() {
        const visible = enabled && active;
        panel.classList.toggle('has-story-panel', enabled);
        panel.classList.toggle('show-story-notes', visible);
        switcher.hidden = !enabled;
        notes.hidden = !visible;
        for (const button of switcher.children) button.setAttribute('aria-pressed', String((button.dataset.storyPanel === 'notes') === visible));
        if (visible) renderShot(selection);
        if (visible && !project.childElementCount && !loading) refresh();
    }
    switcher.onclick = event => {
        const button = event.target.closest('button');
        if (!button) return;
        active = button.dataset.storyPanel === 'notes';
        show();
        expand();
    };
    function links(refs) {
        return refs.map(ref => {
            const { name, url, thumb } = reference(ref);
            const href = safeReferenceUrl(url);
            const image = safeReferenceUrl(thumb);
            if (!href) return `<span>${esc(name)}</span>`;
            return `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${image ? `<img loading="lazy" src="${esc(image)}" alt="">` : ''}${esc(name)}</a>`;
        }).join('');
    }
    notes.addEventListener('error', e => { if (e.target.matches('img')) e.target.hidden = true; }, true);
    async function refresh() {
        loading = true;
        project.textContent = 'Loading project notes…';
        try {
            const content = await load();
            const refs = parseReferences(content);
            const skip = new Set(refs.map(ref => ref.line));
            const text = content.split('\n').filter((line, i) => !skip.has(i) && !/^# Film bible\s*$|^##\s+References\s*$/i.test(line)).join('\n').trim();
            const global = [...new Set([setup()?.pinned_notes, setup()?.notes].filter(Boolean))];
            project.innerHTML = `<header>Project notes<button type="button">Edit project</button></header>
                ${global.map(note => `<p>${esc(note)}</p>`).join('')}
                ${refs.length ? `<h3>References</h3><div class="story-links">${links(refs)}</div>` : ''}
                ${text ? markdownToEditableHtml(text).html : global.length ? '' : '<p>No project notes yet.</p>'}`;
            project.querySelector('button').onclick = editProject;
        } catch {
            project.innerHTML = '<p>Could not load project notes.</p><button type="button">Retry</button>';
            project.querySelector('button').onclick = refresh;
        } finally { loading = false; }
    }
    function select(card) {
        selection = card;
        if (!notes.hidden) renderShot(card);
    }
    function renderShot(card) {
        shot.scrollTop = 0;
        const editShot = card?.edit;
        if (!card) {
            shot.innerHTML = '<header>Shot notes</header><p>Select a storyboard card to see its direction.</p>';
            return;
        }
        const { label, title, note, next, refs } = card;
        shot.innerHTML = `<header>${esc(label)}${editShot ? '<button type="button" aria-haspopup="dialog">Edit shot</button>' : ''}</header>
            <h2>${esc(title)}</h2><p>${esc(note || 'No notes yet.')}</p>
            ${refs?.length ? `<div class="story-links">${links(refs)}</div>` : ''}
            ${next ? `<div class="story-next">Next <strong>${esc(next)}</strong></div>` : ''}`;
        if (editShot) shot.querySelector('button').onclick = e => editShot(e.currentTarget);
    }
    return { select, reset(value) {
        enabled = value;
        selection = null;
        if (!enabled) project.replaceChildren();
        show();
    } };
}
