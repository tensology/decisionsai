// Pure diff engine: normalizes line kinds, computes intra-line word diffs,
// and applies lightweight, zero-dependency syntax highlighting.

const KEYWORDS = {
    python: new Set([
        'and', 'as', 'assert', 'async', 'await', 'break', 'class', 'continue', 'def', 'del',
        'elif', 'else', 'except', 'False', 'finally', 'for', 'from', 'global', 'if', 'import',
        'in', 'is', 'lambda', 'None', 'nonlocal', 'not', 'or', 'pass', 'raise', 'return',
        'True', 'try', 'while', 'with', 'yield', 'match', 'case',
    ]),
    javascript: new Set([
        'async', 'await', 'break', 'case', 'catch', 'class', 'const', 'continue', 'debugger',
        'default', 'delete', 'do', 'else', 'export', 'extends', 'false', 'finally', 'for',
        'from', 'function', 'if', 'import', 'in', 'instanceof', 'let', 'new', 'null', 'of',
        'return', 'static', 'super', 'switch', 'this', 'throw', 'true', 'try', 'typeof',
        'undefined', 'var', 'void', 'while', 'yield',
    ]),
    typescript: new Set([
        'any', 'as', 'async', 'await', 'boolean', 'break', 'case', 'catch', 'class', 'const',
        'continue', 'default', 'delete', 'do', 'else', 'enum', 'export', 'extends', 'false',
        'finally', 'for', 'from', 'function', 'if', 'implements', 'import', 'in', 'interface',
        'let', 'never', 'new', 'null', 'number', 'of', 'private', 'protected', 'public',
        'readonly', 'return', 'static', 'string', 'super', 'switch', 'this', 'throw', 'true',
        'try', 'type', 'typeof', 'undefined', 'unknown', 'var', 'void', 'while',
    ]),
    rust: new Set([
        'as', 'async', 'await', 'break', 'const', 'continue', 'crate', 'dyn', 'else', 'enum',
        'extern', 'false', 'fn', 'for', 'if', 'impl', 'in', 'let', 'loop', 'match', 'mod',
        'move', 'mut', 'pub', 'ref', 'return', 'self', 'Self', 'static', 'struct', 'super',
        'trait', 'true', 'type', 'unsafe', 'use', 'where', 'while',
    ]),
    sql: new Set([
        'SELECT', 'FROM', 'WHERE', 'INSERT', 'INTO', 'VALUES', 'UPDATE', 'SET', 'DELETE',
        'CREATE', 'TABLE', 'ALTER', 'DROP', 'INDEX', 'JOIN', 'LEFT', 'RIGHT', 'INNER', 'ON',
        'GROUP', 'BY', 'ORDER', 'LIMIT', 'OFFSET', 'AS', 'AND', 'OR', 'NOT', 'NULL', 'IN',
        'IS', 'EXISTS', 'CASE', 'WHEN', 'THEN', 'ELSE', 'END', 'DISTINCT', 'PRIMARY', 'KEY',
    ]),
    bash: new Set([
        'if', 'then', 'else', 'elif', 'fi', 'for', 'in', 'do', 'done', 'while', 'case',
        'esac', 'function', 'return', 'local', 'export', 'readonly', 'set', 'unset', 'shift',
        'exit', 'true', 'false',
    ]),
};

const EXT_LANG = {
    py: 'python',
    pyi: 'python',
    js: 'javascript',
    mjs: 'javascript',
    cjs: 'javascript',
    jsx: 'javascript',
    ts: 'typescript',
    tsx: 'typescript',
    rs: 'rust',
    sql: 'sql',
    sh: 'bash',
    bash: 'bash',
    zsh: 'bash',
    css: 'css',
    scss: 'css',
    html: 'html',
    htm: 'html',
    xml: 'html',
    svg: 'html',
    json: 'json',
    md: 'markdown',
    yml: 'yaml',
    yaml: 'yaml',
    toml: 'toml',
};

export function detectLanguage(path, hint = '') {
    if (hint) return String(hint).toLowerCase();
    const match = String(path || '').toLowerCase().match(/\.([a-z0-9]+)$/);
    return match ? EXT_LANG[match[1]] || '' : '';
}

export function normalizeLineKind(kind) {
    const raw = String(kind || 'context').toLowerCase();
    if (raw === 'add' || raw === 'addition') return 'add';
    if (raw === 'del' || raw === 'deletion') return 'del';
    if (raw === 'meta') return 'meta';
    return 'context';
}

function defaultEscape(str) {
    return String(str == null ? '' : str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
}

export function highlightCode(text, language, esc = defaultEscape) {
    const raw = String(text == null ? '' : text);
    if (!raw || !language || raw.length > 1500) return esc(raw);

    if (language === 'html') {
        return raw.replace(
            /(<!--[\s\S]*?-->)|(<\/?[A-Za-z][A-Za-z0-9:-]*)|(\s[A-Za-z_:][A-Za-z0-9_.:-]*)(=)("[^"]*"|'[^']*')|(\/?>)|([^<]+)/g,
            (_m, com, tag, attr, eq, val, close, plain) => {
                if (com) return `<span class="syn-com">${esc(com)}</span>`;
                if (tag) return `<span class="syn-tag">${esc(tag)}</span>`;
                if (attr) return `<span class="syn-attr">${esc(attr)}</span>${esc(eq)}<span class="syn-str">${esc(val)}</span>`;
                if (close) return `<span class="syn-tag">${esc(close)}</span>`;
                return esc(plain || '');
            }
        );
    }

    if (language === 'css') {
        return raw.replace(
            /(\/\*[\s\S]*?\*\/)|("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|(--[A-Za-z0-9_-]+)|([A-Za-z-]+(?=\s*:))|(#[0-9a-fA-F]{3,8}\b|\b\d+(?:\.\d+)?(?:px|rem|em|%|vh|vw|dvh|ms|s|deg|fr)?\b)|([^/"'\s:#0-9A-Za-z-]+|\s+|.)/g,
            (_m, com, str, cssVar, prop, num, other) => {
                if (com) return `<span class="syn-com">${esc(com)}</span>`;
                if (str) return `<span class="syn-str">${esc(str)}</span>`;
                if (cssVar) return `<span class="syn-attr">${esc(cssVar)}</span>`;
                if (prop) return `<span class="syn-fn">${esc(prop)}</span>`;
                if (num) return `<span class="syn-num">${esc(num)}</span>`;
                return esc(other || '');
            }
        );
    }

    if (language === 'json') {
        return raw.replace(
            /("(?:\\.|[^"\\])*")(\s*:)?|\b(true|false|null)\b|\b(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\b|([^"tfn\d-]+|.)/g,
            (_m, str, colon, boolVal, num, other) => {
                if (str && colon) return `<span class="syn-attr">${esc(str)}</span>${esc(colon)}`;
                if (str) return `<span class="syn-str">${esc(str)}</span>`;
                if (boolVal) return `<span class="syn-kw">${esc(boolVal)}</span>`;
                if (num) return `<span class="syn-num">${esc(num)}</span>`;
                return esc(other || '');
            }
        );
    }

    const kwSet = KEYWORDS[language] || null;
    const hashComment = language === 'python' || language === 'bash' || language === 'yaml' || language === 'toml';
    const slashComment = language === 'javascript' || language === 'typescript' || language === 'rust';
    const sqlComment = language === 'sql';

    let out = '';
    let i = 0;
    const n = raw.length;
    while (i < n) {
        const ch = raw[i];
        const next = raw[i + 1] || '';

        // Line comments
        if ((hashComment && ch === '#') || (slashComment && ch === '/' && next === '/') || (sqlComment && ch === '-' && next === '-')) {
            out += `<span class="syn-com">${esc(raw.slice(i))}</span>`;
            break;
        }
        // Block comment single-line
        if (slashComment && ch === '/' && next === '*') {
            const end = raw.indexOf('*/', i + 2);
            const slice = end >= 0 ? raw.slice(i, end + 2) : raw.slice(i);
            out += `<span class="syn-com">${esc(slice)}</span>`;
            i += slice.length;
            continue;
        }
        // Strings
        if (ch === '"' || ch === "'" || ch === '`') {
            let j = i + 1;
            while (j < n && raw[j] !== ch) {
                if (raw[j] === '\\') j += 1;
                j += 1;
            }
            const slice = raw.slice(i, Math.min(n, j + 1));
            out += `<span class="syn-str">${esc(slice)}</span>`;
            i += slice.length;
            continue;
        }
        // Decorators
        if (language === 'python' && ch === '@' && /[A-Za-z_]/.test(next)) {
            let j = i + 1;
            while (j < n && /[A-Za-z0-9_.]/.test(raw[j])) j += 1;
            out += `<span class="syn-attr">${esc(raw.slice(i, j))}</span>`;
            i = j;
            continue;
        }
        // Numbers
        if (/[0-9]/.test(ch) && (i === 0 || !/[A-Za-z0-9_]/.test(raw[i - 1]))) {
            let j = i;
            while (j < n && /[0-9a-fA-FxXoObB._]/.test(raw[j])) j += 1;
            out += `<span class="syn-num">${esc(raw.slice(i, j))}</span>`;
            i = j;
            continue;
        }
        // Identifiers / keywords / function calls
        if (/[A-Za-z_]/.test(ch)) {
            let j = i + 1;
            while (j < n && /[A-Za-z0-9_]/.test(raw[j])) j += 1;
            const word = raw.slice(i, j);
            const isKw = kwSet && (language === 'sql' ? kwSet.has(word.toUpperCase()) : kwSet.has(word));
            if (isKw) {
                out += `<span class="syn-kw">${esc(word)}</span>`;
            } else if (raw[j] === '(') {
                out += `<span class="syn-fn">${esc(word)}</span>`;
            } else {
                out += esc(word);
            }
            i = j;
            continue;
        }
        out += esc(ch);
        i += 1;
    }
    return out;
}

function tokenizeForWordDiff(str) {
    return String(str || '').match(/[A-Za-z0-9_]+|\s+|[^\sA-Za-z0-9_]/g) || [];
}

export function computeWordDiff(oldText, newText) {
    const a = tokenizeForWordDiff(oldText);
    const b = tokenizeForWordDiff(newText);
    if (!a.length || !b.length) return null;

    // Trim shared prefix and suffix first for O(changed) speed
    let prefix = 0;
    const minLen = Math.min(a.length, b.length);
    while (prefix < minLen && a[prefix] === b[prefix]) prefix += 1;

    let suffix = 0;
    while (
        suffix < minLen - prefix &&
        a[a.length - 1 - suffix] === b[b.length - 1 - suffix]
    ) {
        suffix += 1;
    }

    const midA = a.slice(prefix, a.length - suffix);
    const midB = b.slice(prefix, b.length - suffix);

    // Guard against huge minified lines
    if (midA.length * midB.length > 40000) {
        return {
            oldParts: [
                ...(prefix ? [{ text: a.slice(0, prefix).join(''), changed: false }] : []),
                ...(midA.length ? [{ text: midA.join(''), changed: true }] : []),
                ...(suffix ? [{ text: a.slice(a.length - suffix).join(''), changed: false }] : []),
            ],
            newParts: [
                ...(prefix ? [{ text: b.slice(0, prefix).join(''), changed: false }] : []),
                ...(midB.length ? [{ text: midB.join(''), changed: true }] : []),
                ...(suffix ? [{ text: b.slice(b.length - suffix).join(''), changed: false }] : []),
            ],
        };
    }

    const m = midA.length;
    const n = midB.length;
    const dp = Array.from({ length: m + 1 }, () => new Uint16Array(n + 1));
    for (let i = m - 1; i >= 0; i -= 1) {
        for (let j = n - 1; j >= 0; j -= 1) {
            if (midA[i] === midB[j]) dp[i][j] = dp[i + 1][j + 1] + 1;
            else dp[i][j] = dp[i + 1][j] >= dp[i][j + 1] ? dp[i + 1][j] : dp[i][j + 1];
        }
    }

    const oldParts = [];
    const newParts = [];
    const pushPart = (arr, text, changed) => {
        if (!text) return;
        const last = arr[arr.length - 1];
        if (last && last.changed === changed) last.text += text;
        else arr.push({ text, changed });
    };

    if (prefix) {
        const pre = a.slice(0, prefix).join('');
        pushPart(oldParts, pre, false);
        pushPart(newParts, pre, false);
    }

    let i = 0;
    let j = 0;
    while (i < m && j < n) {
        if (midA[i] === midB[j]) {
            pushPart(oldParts, midA[i], false);
            pushPart(newParts, midB[j], false);
            i += 1;
            j += 1;
        } else if (dp[i + 1][j] >= dp[i][j + 1]) {
            pushPart(oldParts, midA[i], true);
            i += 1;
        } else {
            pushPart(newParts, midB[j], true);
            j += 1;
        }
    }
    while (i < m) {
        pushPart(oldParts, midA[i], true);
        i += 1;
    }
    while (j < n) {
        pushPart(newParts, midB[j], true);
        j += 1;
    }

    if (suffix) {
        const suf = a.slice(a.length - suffix).join('');
        pushPart(oldParts, suf, false);
        pushPart(newParts, suf, false);
    }

    return { oldParts, newParts };
}

export function renderLineHtml(content, language, wordParts, markClass, esc = defaultEscape) {
    if (!wordParts || !wordParts.length) {
        return highlightCode(content, language, esc);
    }
    return wordParts
        .map((part) => {
            const highlighted = highlightCode(part.text, language, esc);
            return part.changed ? `<mark class="${markClass}">${highlighted}</mark>` : highlighted;
        })
        .join('');
}

export function enrichHunkLines(rawLines) {
    const lines = (rawLines || []).map((line) => ({
        ...line,
        kind: normalizeLineKind(line.kind),
        wordParts: null,
    }));
    let i = 0;
    while (i < lines.length) {
        if (lines[i].kind === 'del') {
            const delStart = i;
            while (i < lines.length && lines[i].kind === 'del') i += 1;
            const addStart = i;
            while (i < lines.length && lines[i].kind === 'add') i += 1;
            const pairCount = Math.min(addStart - delStart, i - addStart);
            for (let k = 0; k < pairCount; k += 1) {
                const diff = computeWordDiff(lines[delStart + k].content, lines[addStart + k].content);
                if (diff) {
                    lines[delStart + k].wordParts = diff.oldParts;
                    lines[addStart + k].wordParts = diff.newParts;
                }
            }
        } else {
            i += 1;
        }
    }
    return lines;
}

export function buildSplitPairs(rawLines) {
    const lines = enrichHunkLines(rawLines);
    const pairs = [];
    let i = 0;
    while (i < lines.length) {
        const line = lines[i];
        if (line.kind === 'del') {
            const dels = [];
            const adds = [];
            while (i < lines.length && lines[i].kind === 'del') {
                dels.push(lines[i]);
                i += 1;
            }
            while (i < lines.length && lines[i].kind === 'add') {
                adds.push(lines[i]);
                i += 1;
            }
            const count = Math.max(dels.length, adds.length);
            for (let j = 0; j < count; j += 1) {
                pairs.push({ left: dels[j] || null, right: adds[j] || null });
            }
        } else if (line.kind === 'add') {
            pairs.push({ left: null, right: line });
            i += 1;
        } else {
            pairs.push({ left: line, right: line });
            i += 1;
        }
    }
    return pairs;
}
