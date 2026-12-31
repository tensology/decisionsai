// Canonical tool, media, terminal, and swarm icon registry for Development threads.
// All icons use a consistent 16x16 viewBox and 1.45px stroke weight aligned with --studio-* tokens.

const ICON_PATHS = {
    // Nano Banana / Image Generation (sparkling banana + frame cue)
    nano_banana:
        '<path d="M4.2 12.4c3.9.4 7.7-2.4 8.4-6.9.2-1.1-.1-2.1-.6-2.7-.2.9-.8 2.2-2.2 3.6-1.5 1.5-3.4 2.3-5.1 2.5-.9.1-1.6.7-1.6 1.6 0 .9.5 1.8 1.1 1.9z"></path><path d="M3.2 4.2l.6-1.4.6 1.4 1.4.6-1.4.6-.6 1.4-.6-1.4-1.4-.6z"></path>',
    // Video generation / Cutroom / Kling / HyperFrames
    video:
        '<rect x="2.2" y="3.2" width="11.6" height="9.6" rx="1.8"></rect><path d="M6.8 6.1 10.5 8 6.8 9.9z"></path><path d="M2.2 5.7h11.6M5 3.2l1.2 2.5M9.5 3.2l1.2 2.5"></path>',
    // Audio / Voice / TTS
    audio:
        '<path d="M3 9.5V6.5h2.4L8.6 4v8L5.4 9.5z"></path><path d="M11 6.2a2.6 2.6 0 0 1 0 3.6M12.6 4.6a4.8 4.8 0 0 1 0 6.8"></path>',
    // Terminal / Shell command
    commands:
        '<rect x="2.1" y="2.8" width="11.8" height="10.4" rx="2"></rect><path d="M4.7 6.2l2.1 1.8-2.1 1.8M8.3 10h3"></path>',
    // Tests / Verification
    tests:
        '<circle cx="8" cy="8" r="5.5"></circle><path d="M5.5 8.1l1.6 1.6 3.5-3.6"></path>',
    // File edits / patches
    edits:
        '<path d="M3 12l.5-2.3 6.6-6.6a1.4 1.4 0 0 1 2 2L5.5 11.7z"></path><path d="M8.8 4.3l2.9 2.9M3 13.3h10"></path>',
    // File inspection / search / read
    inspection:
        '<circle cx="6.9" cy="6.9" r="3.9"></circle><path d="M9.8 9.8l3.3 3.3"></path>',
    // Browser / Web / Visual QA
    browser:
        '<circle cx="8" cy="8" r="5.6"></circle><path d="M2.6 8h10.8M8 2.4c1.5 1.5 2.2 3.4 2.2 5.6S9.5 12.1 8 13.6C6.5 12.1 5.8 10.2 5.8 8S6.5 3.9 8 2.4z"></path>',
    // Swarm / Subagent / Parallel workers
    swarm:
        '<circle cx="8" cy="3.6" r="1.6"></circle><circle cx="3.8" cy="11.8" r="1.6"></circle><circle cx="12.2" cy="11.8" r="1.6"></circle><path d="M7.1 5L4.6 10.3M8.9 5l2.5 5.3M5.4 11.8h5.2"></path>',
    // Agent / AI reasoning
    agent:
        '<path d="M8 2.1l1.15 3.05L12.2 6.3 9.15 7.45 8 10.5 6.85 7.45 3.8 6.3l3.05-1.15z"></path><path d="M12.1 10.2l.55 1.45 1.45.55-1.45.55-.55 1.45-.55-1.45-1.45-.55 1.45-.55z"></path>',
    // Calendar / Schedule
    calendar:
        '<rect x="2.4" y="3.4" width="11.2" height="10.2" rx="1.8"></rect><path d="M5.4 2.1v2.4M10.6 2.1v2.4M2.4 6.6h11.2"></path>',
    // Mail / Email / Messaging
    mail:
        '<rect x="2.2" y="3.5" width="11.6" height="9" rx="1.6"></rect><path d="M2.8 4.4 8 8.3l5.2-3.9"></path>',
    // Memory / MemPalace / Knowledge Graph
    memory:
        '<path d="M8 2.4 13 5.1v5.8L8 13.6 3 10.9V5.1z"></path><path d="M3 5.1 8 7.8l5-2.7M8 7.8v5.8"></path>',
    // Git / Branch / Diff
    git:
        '<circle cx="4.5" cy="4" r="1.4"></circle><circle cx="4.5" cy="12" r="1.4"></circle><circle cx="11.5" cy="7.5" r="1.4"></circle><path d="M4.5 5.4v5.2M5.9 4.5c2.2.4 3.7 1.2 4.5 2"></path>',
    // Skills / Plugins / Guides
    skills:
        '<path d="M6.25 2.5h3.5v2.25H12v3.5H9.75v2.25h-3.5V8.25H4v-3.5h2.25z"></path>',
    // Guidance / Steering
    guidance:
        '<path d="M3 5.2h7.4M8.2 3l2.2 2.2-2.2 2.2M13 10.8H5.6M7.8 8.6l-2.2 2.2L7.8 13"></path>',
    // File document chip
    file:
        '<path d="M4 2.2h5.2l2.8 2.8v8.8H4z"></path><path d="M9.2 2.2V5H12"></path>',
    // Default fallback
    other:
        '<circle cx="4" cy="8" r="1.1"></circle><circle cx="8" cy="8" r="1.1"></circle><circle cx="12" cy="8" r="1.1"></circle>',
};

export function toolIconSvg(kind, className = '') {
    const key = ICON_PATHS[kind] ? kind : 'other';
    const cls = className ? ` class="${className}"` : '';
    return `<svg${cls} viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round">${ICON_PATHS[key]}</svg>`;
}

export function classifyToolKind(event, command = '') {
    const metadata = event?.metadata || {};
    const toolName = String(metadata.tool_name || event?.tool_name || event?.title || '').toLowerCase();
    const agentName = String(metadata.agent_name || '').toLowerCase();
    const signal = `${toolName} ${command} ${agentName} ${String(event?.summary || '').toLowerCase()}`;

    if (/nano[_ -]?banana|image[-_]?gen|text_to_image|image_to_image|pixazogenerateimage|pixazoeditimage|generate_image/.test(signal)) {
        return 'nano_banana';
    }
    if (/cutroom|kling|hyperframes|text_to_video|image_to_video|video_to_video|omni_ref_video|render_video|ffmpeg/.test(signal)) {
        return 'video';
    }
    if (/tts|text_to_speech|voice|audio|music|transcrib/.test(toolName)) {
        return 'audio';
    }
    if (/swarm|workstream|fanout|subagent|invoke_subagent|spawn_subagent|parallel/.test(`${toolName} ${agentName}`)) {
        return 'swarm';
    }
    if (/pytest|test\b|vitest|jest|playwright test|cypress|lint|ruff|mypy|typecheck|npm run (?:test|check|lint)|pnpm (?:test|check|lint)/.test(`${toolName} ${command}`)) {
        return 'tests';
    }
    if (/calendar|schedule|event_id|google_workspace.*calendar/.test(toolName)) {
        return 'calendar';
    }
    if (/gmail|mailshot|email|whatsapp|telegram/.test(toolName)) {
        return 'mail';
    }
    if (/mempalace|memory|kg_query|drawer/.test(toolName)) {
        return 'memory';
    }
    if (/\bgit\b/.test(command) || /^git_/.test(toolName)) {
        return 'git';
    }
    if (/agent|reviewer|review_agent|tdd|security_review/.test(`${toolName} ${agentName}`)) {
        return 'agent';
    }
    if (/replace_text|write_file|file_change|file_edit|edit_file|edit|patch|apply_patch/.test(toolName)) {
        return 'edits';
    }
    if (/view_image|screenshot|browser|playwright|chrome|web_search|smart_open|open_page|open_url/.test(toolName)) {
        return 'browser';
    }
    if (/run_command|terminal|shell|command|exec|^bash$|^sh$|^zsh$/.test(toolName)) {
        return 'commands';
    }
    if (/read_file|list_files|search_files|search|read|list|\brg\b/.test(toolName)) {
        return 'inspection';
    }
    if (/harness_skill|skill|guide/.test(toolName)) {
        return 'skills';
    }
    return 'other';
}

export function friendlyToolLabel(kind, { running = false, failed = false, waiting = false, agentName = '' } = {}) {
    switch (kind) {
        case 'nano_banana':
            return running ? 'Generating image (Nano Banana)' : failed ? 'Nano Banana failed' : 'Generated image (Nano Banana)';
        case 'video':
            return running ? 'Rendering video' : failed ? 'Video render failed' : 'Rendered video';
        case 'audio':
            return running ? 'Processing audio' : failed ? 'Audio step failed' : 'Processed audio';
        case 'swarm':
            return running ? `Running worker${agentName ? `: ${agentName}` : ''}` : failed ? 'Worker failed' : `Worker finished${agentName ? `: ${agentName}` : ''}`;
        case 'tests':
            return running ? 'Running tests' : failed ? 'Tests failed' : 'Tests passed';
        case 'commands':
            return running ? 'Running command' : failed ? 'Command failed' : 'Ran command';
        case 'edits':
            return running ? 'Updating files' : failed ? 'File update failed' : 'Updated files';
        case 'browser':
            return running ? 'Checking in browser' : failed ? 'Browser check failed' : 'Checked in browser';
        case 'inspection':
            return running ? 'Inspecting project' : failed ? 'Inspection failed' : 'Inspected files';
        case 'calendar':
            return running ? 'Updating calendar' : failed ? 'Calendar update failed' : 'Updated calendar';
        case 'mail':
            return running ? 'Checking messages' : failed ? 'Messaging failed' : 'Checked messages';
        case 'memory':
            return running ? 'Querying memory' : failed ? 'Memory lookup failed' : 'Checked memory';
        case 'git':
            return running ? 'Running git' : failed ? 'Git command failed' : 'Ran git';
        case 'skills':
            return running ? 'Loading guide' : failed ? 'Guide lookup failed' : 'Loaded guide';
        case 'agent':
            return `${agentName || 'Agent'} ${running ? 'working' : waiting ? 'needs input' : failed ? 'failed' : 'finished'}`;
        default:
            return running ? 'Working' : waiting ? 'Needs attention' : failed ? 'Step failed' : 'Completed step';
    }
}
