// Lightweight keyed DOM patcher that updates changed nodes in place without
// destroying live <video>, <audio>, <img> elements, open <details> disclosures,
// scroll positions, or active text selections.

function isRuntimeAttribute(name) {
    return name === 'open' || name.endsWith('-bound');
}

function syncAttributes(target, source) {
    for (const { name } of Array.from(target.attributes)) {
        if (isRuntimeAttribute(name)) continue;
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

function morphElement(target, source, stats) {
    if (isStableMediaElement(target) && target.tagName === source.tagName) {
        const srcA = target.getAttribute('src') || '';
        const srcB = source.getAttribute('src') || '';
        if (srcA && srcA === srcB) {
            const wasLoaded = target.tagName === 'IMG' && target.classList.contains('loaded');
            syncAttributes(target, source);
            if (wasLoaded) target.classList.add('loaded');
            return;
        }
    }
    if (target.isEqualNode(source)) return;
    if (stats) stats.updated += 1;
    syncAttributes(target, source);
    morphChildNodes(target, source, stats);
}

function morphChildNodes(targetParent, sourceParent, stats) {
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
                morphElement(match, sourceChild, stats);
            } else if (match.nodeValue !== sourceChild.nodeValue) {
                match.nodeValue = sourceChild.nodeValue;
                if (stats) stats.updated += 1;
            }
            cursor = match.nextSibling;
        } else {
            const clone = sourceChild.cloneNode(true);
            targetParent.insertBefore(clone, cursor);
            if (stats) stats.inserted += 1;
        }
    }

    while (cursor) {
        const next = cursor.nextSibling;
        targetParent.removeChild(cursor);
        if (stats) stats.removed += 1;
        cursor = next;
    }
}

export function patchChildren(container, nextHtml) {
    const stats = { inserted: 0, updated: 0, removed: 0 };
    if (!container) return stats;
    const tpl = document.createElement('template');
    tpl.innerHTML = String(nextHtml || '');
    morphChildNodes(container, tpl.content, stats);
    return stats;
}
