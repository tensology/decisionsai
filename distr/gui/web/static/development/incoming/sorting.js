export function compareIncomingMessagesNewestFirst(left, right) {
    const time = (item) => Date.parse(item.created_at || '') || 0;
    const difference = time(right) - time(left);
    if (difference) return difference;
    // A batch arrives newest first, so local database ids may run backwards.
    // Use the relay's original sequence when both messages retain it.
    const leftSequence = Number(left.source_sequence);
    const rightSequence = Number(right.source_sequence);
    if (left.source === 'whatsapp' && right.source === 'whatsapp'
        && leftSequence > 0 && rightSequence > 0) return rightSequence - leftSequence;
    return Number(right.database_id || 0) - Number(left.database_id || 0);
}

export function incomingConversationLabel(conversation) {
    const messages = conversation.messages || [];
    const latest = messages[0] || {};
    const linked = messages.find((item) => item.link_id || item.board_id || item.links?.length);
    const synthetic = conversation.syntheticLinks || [];
    const group = (linked?.chat_type || latest.chat_type) === 'group' || String(conversation.threadId || '').endsWith('@g.us');
    // An outbound private message names us, not the person we are talking to.
    const contact = conversation.source === 'whatsapp' && !group && !linked && !synthetic.length
        ? messages.find((item) => !item.from_me)
        : null;
    return linked?.conversation_label || synthetic[0]?.label
        || contact?.conversation_label || contact?.sender
        || latest.conversation_label || latest.thread_label || latest.sender || conversation.threadId;
}

export function proposalSourceStartTime(proposal) {
    const supplied = Date.parse(proposal.source_started_at || '');
    if (Number.isFinite(supplied)) return supplied;
    const values = proposal.message_ids?.length ? proposal.message_ids : proposal.source_message_ids;
    const ids = values?.length ? new Set(values.map(String)) : null;
    const dates = (proposal.evidence || []).filter(row => ids === null || ids.has(String(row.id)))
        .map(row => Date.parse(row.sent_at || '')).filter(Number.isFinite);
    return dates.length ? Math.min(...dates) : null;
}

export function compareIncomingProposalsNewestFirst(left, right) {
    const first = proposalSourceStartTime(left);
    const second = proposalSourceStartTime(right);
    if (first === null && second !== null) return 1;
    if (first !== null && second === null) return -1;
    if (first !== null && second !== null && first !== second) return second - first;
    const leftId = String(left.id || left.dedupe_key || '');
    const rightId = String(right.id || right.dedupe_key || '');
    return leftId < rightId ? -1 : leftId > rightId ? 1 : 0;
}
