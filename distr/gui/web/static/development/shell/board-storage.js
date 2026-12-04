import { escapeHtml } from './http.js';

const EXTERNAL_BOARD_STORE = 'decisions.developmentExternalBoardDetails';

export function normalizeBoards(localBoards, externalBoards) {
    const rows = new Map();
    localBoards.forEach((board) => {
        const provider = String(board.source || 'decisions').toLowerCase();
        const external = ['jira', 'trello'].includes(provider) && board.external_board_id;
        const key = external ? `${provider}:${board.external_board_id}` : `decisions:${board.id}`;
        rows.set(key, {
            ...board,
            key,
            aliases: external ? [`decisions:${board.id}`] : [],
            provider: external ? provider : 'decisions',
            local_id: board.id,
            project_id: board.default_project_id || null
        });
    });
    ['jira', 'trello'].forEach((provider) =>
        (externalBoards[provider] || []).forEach((board) => {
            const key = `${provider}:${board.id}`;
            rows.set(key, {
                ...(rows.get(key) || {}),
                ...board,
                key,
                provider,
                external_id: String(board.id),
                project_id: board.default_project_id || rows.get(key)?.project_id || null
            });
        })
    );
    // A project can own several distinct boards. Merge only identical provider IDs.
    return Array.from(rows.values());
}

export function providerName(provider) {
    return provider === 'jira' ? 'Jira' : provider === 'trello' ? 'Trello' : 'Local';
}

export function systemFileManagerLabel() {
    const platform = String(navigator.userAgentData?.platform || navigator.platform || navigator.userAgent || '').toLowerCase();
    if (/mac|iphone|ipad|ipod/.test(platform)) return 'Finder';
    if (/win/.test(platform)) return 'Explorer';
    return 'File Manager';
}

export function pickerOptionHtml({ key, label, meta, selected }) {
    return `<button type="button" role="option" data-picker-key="${escapeHtml(key)}" aria-selected="${selected}"><span class="picker-option-label">${escapeHtml(label)}</span>${meta ? `<small>${escapeHtml(meta)}</small>` : ''}</button>`;
}

export function boardDisplayMeta(board) {
    const parts = [];
    const projName = String(board?.project_name || '').trim();
    const boardName = String(board?.name || '').trim();
    if (projName && projName.toLowerCase() !== boardName.toLowerCase()) {
        const key = String(board?.project_key || '').trim();
        parts.push(key ? `${projName} (${key})` : projName);
    }
    parts.push(board?.project_id ? 'Linked' : 'Not linked');
    return parts.join(' · ');
}

export function readStoredExternalBoard(boardKey) {
    try {
        const row = JSON.parse(window.localStorage.getItem(EXTERNAL_BOARD_STORE) || '{}')[boardKey];
        if (row && Array.isArray(row.lanes) && row.lanes.length) return row;
    } catch (_) {
        /* quota / parse */
    }
    return null;
}

export function writeStoredExternalBoard(boardKey, detail) {
    if (!detail || !Array.isArray(detail.lanes) || !detail.lanes.length) return;
    try {
        const all = JSON.parse(window.localStorage.getItem(EXTERNAL_BOARD_STORE) || '{}');
        all[boardKey] = {
            name: detail.name || '',
            url: detail.url || '',
            lanes: detail.lanes,
            can_create_ticket: detail.can_create_ticket !== false,
            cache_ready: true
        };
        window.localStorage.setItem(EXTERNAL_BOARD_STORE, JSON.stringify(all));
    } catch (_) {
        /* quota */
    }
}

export function clearStoredExternalBoard(boardKey) {
    try {
        const all = JSON.parse(window.localStorage.getItem(EXTERNAL_BOARD_STORE) || '{}');
        delete all[boardKey];
        window.localStorage.setItem(EXTERNAL_BOARD_STORE, JSON.stringify(all));
    } catch (_) {
        /* ignore */
    }
}
