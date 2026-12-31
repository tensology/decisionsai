// In-place text editing for .pen scene nodes in the visual page editor.
// Pure text normalisation is separated from DOM overlay creation so it is unit-testable.
export function applySceneText(node, raw) {
    if (!node || typeof node !== 'object') return null;
    const value = String(raw ?? '').replace(/\r\n/g, '\n').replace(/[ \t]+/g, ' ').trim();
    if (!value) return null;
    const characters = value.slice(0, 500);
    if (characters === String(node.characters ?? '')) return null;
    return { characters };
}

export function startSceneTextEdit({ textEl, value, onCommit, onCancel = () => {} }) {
    if (!textEl) return null;
    const doc = textEl.ownerDocument;
    const input = doc.createElement('textarea');
    input.className = 'ope-inline-text';
    input.value = String(value ?? '');
    input.setAttribute('aria-label', 'Edit text in place');
    input.rows = 2;
    let closed = false;
    const stop = (commit) => {
        if (closed) return;
        closed = true;
        input.remove();
        if (commit) onCommit(input.value);
        else onCancel();
    };
    input.addEventListener('keydown', (event) => {
        event.stopPropagation();
        if (event.key === 'Escape') { event.preventDefault(); stop(false); }
        else if (event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); stop(true); }
        else if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) { event.preventDefault(); stop(true); }
    });
    input.addEventListener('blur', () => stop(true));
    const box = textEl.getBoundingClientRect();
    input.style.position = 'fixed';
    input.style.left = `${Math.max(2, box.left)}px`;
    input.style.top = `${Math.max(2, box.top)}px`;
    input.style.width = `${Math.max(120, box.width + 16)}px`;
    input.style.minHeight = `${Math.max(28, box.height + 4)}px`;
    doc.body.append(input);
    input.focus();
    input.select();
    return { close: () => stop(false) };
}
