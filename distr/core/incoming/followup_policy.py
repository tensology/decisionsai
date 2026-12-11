"""Portable incoming follow-up policy, kept identical in Tensology and DecisionsAI."""
import re

POLICY_VERSION = 'incoming-followup-v4'
_FOLLOWUP = re.compile(r'\b(any idea|how (?:did|has|this|that)|why (?:did|does|is|was|has)|following up|follow[ -]?up|still (?:not|broken|wrong)|happened|same (?:issue|problem)|thanks.{0,30}\bbut)\b', re.I)
_STOP = set('the a an this that it is was are be to of and in on for with please investigate check request customer reply update about how why did has any idea happened from not still'.split())
_GENERIC_TOPIC_TERMS = set('follow following issue problem error incorrect wrong same order'.split())


def _tokens(text):
    return set(re.findall(r'[a-z0-9]{3,}', str(text or '').lower())) - _STOP


def rank_followups(proposal, candidates):
    """Rank related work in the exact project and source conversation.

    A named topic needs a source reference, a shared topic in the titles, or
    multiple topic words in the older work. Generic questions still use cues.
    """
    title = str(proposal.get('title') or '')
    title_terms = _tokens(title)
    named_topic = title_terms - _GENERIC_TOPIC_TERMS
    text = f"{title} {proposal.get('description') or ''}"
    bodies = ' '.join(str(row.get('body') or '') for row in proposal.get('evidence') or []
                      if isinstance(row, dict) and not row.get('context_only') and row.get('direction') != 'outbound')
    followup = bool(_FOLLOWUP.search(text + ' ' + bodies))
    explicit_followup = bool(_FOLLOWUP.search(title + ' ' + bodies))
    tokens = _tokens(text + ' ' + bodies)
    context = set(map(str, proposal.get('source_context_message_ids') or []))
    out = []
    for candidate in candidates:
        if (candidate.get('project_id') != proposal.get('project_id')
                or candidate.get('source') != proposal.get('source')
                or not proposal.get('source_thread_id')
                or candidate.get('source_thread_id') != proposal['source_thread_id']):
            continue
        previous = set(map(str, candidate.get('message_ids') or []))
        candidate_title = str(candidate.get('title') or '')
        candidate_title_terms = _tokens(candidate_title) | _tokens(re.sub(r'(?<=[a-zA-Z])(?=\d)', ' ', candidate_title))
        candidate_terms = _tokens(f"{candidate_title} {candidate.get('description') or ''}")
        overlap = len(tokens & candidate_terms)
        references = len(context & previous)
        if named_topic and not (references or named_topic & candidate_title_terms
                                or len(named_topic & candidate_terms) >= 2):
            continue
        corroborated = bool(references or title_terms & candidate_terms)
        if not explicit_followup and not (corroborated and (followup or overlap >= 2)):
            continue
        score = references * 100 + overlap * 10 + int(followup)
        out.append({**candidate, 'match_score': score, 'match_policy': POLICY_VERSION,
                    'match_reason': 'source context' if references else 'same conversation and topic' if overlap >= 2 else 'follow-up in same conversation'})
    return sorted(out, key=lambda row: (row['match_score'], str(row.get('created_at') or ''), int(row.get('thread_id') or row.get('id') or 0)), reverse=True)
