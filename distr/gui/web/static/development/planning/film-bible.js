// Film bible (video plans): one markdown file per project, .planning/film-bible.md, edited in the Documents tab
// with the existing document editor, plus a References list and a simple version list.
// References live inside the bible's "## References" section as plain list lines, so they are saved,
// hashed and versioned with the rest of the bible:
//   - Image: <name> | <same-origin attachment url>
//   - Asset: <slot label> | asset-slot:<slot id>
//   - Link: <name> | <generative output url>

export const FILM_BIBLE_ID = 'film-bible';
export const filmBibleDoc = () => ({ id: FILM_BIBLE_ID, item_type: FILM_BIBLE_ID, title: 'Film bible', content: '', content_format: 'markdown', filmBible: true });
export const isFilmBibleDoc = (item) => Boolean(item?.filmBible) || String(item?.id) === FILM_BIBLE_ID;

const REF_HEADING = /^##\s+references\s*$/i;
const ANY_HEADING = /^#{1,2}\s+/;
const REF_LINE = /^\s*[-*]\s+(Image|Asset|Link):\s*(.*?)\s*\|\s*(\S+)\s*$/i;

/** Index range [start, end) of the lines inside the References section (after its heading). start -1 when missing. */
function referencesRange(lines) {
    const start = lines.findIndex((line) => REF_HEADING.test(line.trim()));
    if (start < 0) return [-1, -1];
    let end = lines.length;
    for (let i = start + 1; i < lines.length; i += 1) {
        if (ANY_HEADING.test(lines[i].trim())) { end = i; break; }
    }
    return [start + 1, end];
}

export function parseReferences(markdown) {
    const lines = String(markdown || '').split('\n');
    const [start, end] = referencesRange(lines);
    if (start < 0) return [];
    const refs = [];
    for (let i = start; i < end; i += 1) {
        const m = REF_LINE.exec(lines[i]);
        if (m) refs.push({ kind: m[1].toLowerCase(), name: m[2], target: m[3], line: i });
    }
    return refs;
}

const cleanText = (value) => String(value || '').replace(/[|\r\n]+/g, ' ').trim();

export function referenceLine(ref) {
    const label = { image: 'Image', asset: 'Asset', link: 'Link' }[ref.kind] || 'Link';
    return `- ${label}: ${cleanText(ref.name) || label} | ${String(ref.target || '').trim()}`;
}

export function addReference(markdown, ref) {
    const lines = String(markdown || '').split('\n');
    const [start, end] = referencesRange(lines);
    const line = referenceLine(ref);
    if (start < 0) {
        const tail = lines.length && lines[lines.length - 1].trim() ? [''] : [];
        return [...lines, ...tail, '## References', '', line, ''].join('\n');
    }
    // Insert after the last non-empty line of the section.
    let at = end;
    while (at > start && !lines[at - 1].trim()) at -= 1;
    lines.splice(at, 0, line);
    return lines.join('\n');
}

export function removeReference(markdown, lineIndex) {
    const lines = String(markdown || '').split('\n');
    if (lineIndex >= 0 && lineIndex < lines.length && REF_LINE.test(lines[lineIndex])) lines.splice(lineIndex, 1);
    return lines.join('\n');
}

/** Same-origin or http(s) only; blob:, javascript:, data: never load here. */
export function safeReferenceUrl(value) {
    const v = String(value || '').trim();
    if (/^\/(?!\/)/.test(v)) return v;
    if (/^https?:\/\//i.test(v)) return v;
    return '';
}

export function looksLikeImageUrl(value) {
    return /\.(png|jpe?g|gif|webp|avif|bmp|svg)(\?|#|$)/i.test(String(value || '')) || /\/attachments\/\d+(\?|$)/.test(String(value || '')) || /\/interface-shots\//.test(String(value || ''));
}

export function formatVersionTime(stamp) {
    const m = /^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})$/.exec(String(stamp || ''));
    if (!m) return String(stamp || '');
    const date = new Date(Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +m[6]));
    const months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
    const pad = (n) => String(n).padStart(2, '0');
    return `${date.getDate()} ${months[date.getMonth()]} ${date.getFullYear()}, ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}
