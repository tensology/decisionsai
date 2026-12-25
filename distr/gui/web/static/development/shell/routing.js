export function developmentBoardPath(boardKey, view) {
    const [provider, ...identityParts] = String(boardKey || '').split(':');
    const identity = identityParts.join(':');
    if (!provider || !identity) return '/development/';
    return `/development/boards/${encodeURIComponent(provider)}/${encodeURIComponent(identity)}/${view ? `${encodeURIComponent(view)}/` : ''}`;
}

export function developmentRoute(developmentModePaths) {
    const url = new URL(window.location.href);
    const query = url.searchParams;
    const ticketId = Number(query.get('ticket_id') || 0) || null;
    const legacyBoard = String(query.get('board') || '');
    if (query.get('chat')) {
        const chatId = Number(query.get('chat') || 0);
        return { kind: 'thread', chatId, path: `/development/threads/${chatId}/` };
    }
    if (query.get('new') === '1') return { kind: 'new', path: '/development/new/' };
    if (legacyBoard) {
        const legacyView = query.get('edit_board') === '1' ? 'settings' : String(query.get('view') || '');
        return {
            kind: 'board',
            boardKey: legacyBoard,
            view: legacyView,
            path: developmentBoardPath(legacyBoard, legacyView)
        };
    }
    const legacyView = String(query.get('view') || '');
    if (legacyView) {
        const mode = legacyView === 'automations' ? 'automations' : legacyView === 'automation_rules' ? 'automation_rules' : legacyView;
        return {
            kind: 'workspace',
            mode,
            path: developmentModePaths[mode] || '/development/'
        };
    }

    const parts = url.pathname
        .split('/')
        .filter(Boolean)
        .map((part) => decodeURIComponent(part));
    if (parts[0] === 'calendar') {
        const automationId = query.get('automation');
        const path = automationId
            ? `/development/calendar/?${new URLSearchParams({ automation: automationId })}`
            : '/development/calendar/';
        return automationId
            ? { kind: 'workspace', mode: 'calendar', automationId, path }
            : { kind: 'workspace', mode: 'calendar', path };
    }
    if (parts[0] !== 'development' || parts.length === 1)
        return query.get('recent') === '1'
            ? { kind: 'recent', path: '/development/?recent=1' }
            : { kind: 'home', path: '/development/' };
    if (parts[1] === 'new') return { kind: 'new', path: '/development/new/' };
    if (parts[1] === 'threads' && Number(parts[2])) {
        const chatId = Number(parts[2]);
        return { kind: 'thread', chatId, path: `/development/threads/${chatId}/` };
    }
    if (parts[1] === 'workflows' && Number(parts[2])) {
        const workflowId = Number(parts[2]);
        return { kind: 'workspace', mode: 'workflows', workflowId, path: `/development/workflows/${workflowId}/` };
    }
    if (parts[1] === 'terminals' && Number(parts[2])) {
        const projectId = Number(parts[2]);
        return {
            kind: 'project_terminals',
            projectId,
            path: `/development/terminals/${projectId}/`
        };
    }
    if (parts[1] === 'boards' && parts[2] && parts[3]) {
        const boardKey = `${parts[2]}:${parts[3]}`;
        const view = parts[4] || '';
        const boardPath = developmentBoardPath(boardKey, view);
        const cutroom = view === 'plan' && query.get('cutroom') === '1';
        let path = ticketId ? `${boardPath}?ticket_id=${ticketId}` : boardPath;
        if (cutroom) path += `${path.includes('?') ? '&' : '?'}cutroom=1`;
        return {
            kind: 'board',
            boardKey,
            view,
            ticketId,
            cutroom,
            path
        };
    }
    const mode =
        parts[1] === 'scheduled-actions' || parts[1] === 'automations'
            ? 'automations'
            : parts[1] === 'automation-rules'
              ? 'automation_rules'
              : parts[1] === 'calendar'
                ? 'calendar'
              : parts[1] === 'terminals'
                ? 'terminals_home'
                : parts[1];
    if (mode === 'incoming') {
        const proposalKey = query.has('proposal_key') ? query.get('proposal_key') : undefined;
        const folder = String(query.get('folder') || query.get('filter') || '');
        const conversation = String(query.get('conversation') || query.get('thread') || '');
        const params = new URLSearchParams();
        if (proposalKey !== undefined) params.set('proposal_key', proposalKey);
        if (['proposals', 'proactive', 'whatsapp', 'gmail', 'mailshot'].includes(folder)) params.set('folder', folder);
        if (conversation) params.set('conversation', conversation);
        const search = params.toString();
        const path = `/development/incoming/${search ? `?${search}` : ''}`;
        return {
            kind: 'workspace',
            mode,
            proposalKey,
            ...(folder ? { folder } : {}),
            ...(conversation ? { conversation } : {}),
            path,
        };
    }
    if ((mode === 'automations' || mode === 'automation_rules' || mode === 'calendar') && query.get('automation')) {
        const automationId = query.get('automation');
        const path = `${developmentModePaths[mode]}?${new URLSearchParams({ automation: automationId })}`;
        return { kind: 'workspace', mode, automationId, path };
    }
    return developmentModePaths[mode] ? { kind: 'workspace', mode, path: developmentModePaths[mode] } : { kind: 'home', path: '/development/' };
}
