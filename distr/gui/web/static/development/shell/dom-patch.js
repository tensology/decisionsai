// Lightweight keyed DOM patcher that updates changed nodes in place without
// destroying live <video>, <audio>, <img> elements, open <details> disclosures,
// scroll positions, or active text selections.

function syncAttributes(target, source) {
    for (const { name } of Array.from(target.attributes)) {
        if (name === 'open' && target.tagName === 'DETAILS') continue;
        if (!source.hasAttribute(name)) target.removeAttribute(name);
    }
    for (const { name, value } of Array.from(source.attributes)) {
        if (name === 'open' && target.tagName === 'DETAILS') continue;
        if (target.getAttribute(name) !== value) target.setAttribute(name, value);
    }
}

function isStableMediaElement(node) {
    return (
        node &&
        node.nodeType === Node.ELEMENT_NODE &&
        (node.tagName === 'VIDEO' || node.tagName === 'AUDIO' || node.tagName === 'IMG')
    );
}

function nodeKey(node) {
    if (!node || node.nodeType !== Node.ELEMENT_NODE) return '';
    return node.getAttribute('data-patch-key') || node.id || '';
}

function morphElement(target, source) {
    if (isStableMediaElement(target) && target.tagName === source.tagName) {
        const srcA = target.getAttribute('src') || '';
        const srcB = source.getAttribute('src') || '';
        if (srcA && srcA === srcB) {
            syncAttributes(target, source);
            return;
        }
    }
    if (target.isEqualNode(source)) return;
    syncAttributes(target, source);
    morphChildNodes(target, source);
}

function morphChildNodes(targetParent, sourceParent) {
    const existingByKey = new Map();
    for (const child of Array.from(targetParent.childNodes)) {
        const key = nodeKey(child);
        if (key) existingByKey.set(key, child);
    }

    const sourceChildren = Array.from(sourceParent.childNodes);
    let cursor = targetParent.firstChild;

    for (const sourceChild of sourceChildren) {
        const key = nodeKey(sourceChild);
        let match = key ? existingByKey.get(key) || null : null;

        if (!match && cursor) {
            const cursorKey = nodeKey(cursor);
            if (
                !cursorKey &&
                cursor.nodeType === sourceChild.nodeType &&
                (cursor.nodeType !== Node.ELEMENT_NODE || cursor.tagName === sourceChild.tagName)
            ) {
                match = cursor;
            }
        }

        if (match) {
            if (match !== cursor) {
                targetParent.insertBefore(match, cursor);
            }
            if (match.nodeType === Node.ELEMENT_NODE) {
                morphElement(match, sourceChild);
            } else if (match.nodeValue !== sourceChild.nodeValue) {
                match.nodeValue = sourceChild.nodeValue;
            }
            cursor = match.nextSibling;
        } else {
            const clone = sourceChild.cloneNode(true);
            targetParent.insertBefore(clone, cursor);
        }
    }

    while (cursor) {
        const next = cursor.nextSibling;
        targetParent.removeChild(cursor);
        cursor = next;
    }
}

export function patchChildren(container, nextHtml) {
    if (!container) return;
    const tpl = document.createElement('template');
    tpl.innerHTML = String(nextHtml || '');
    morphChildNodes(container, tpl.content);
}
