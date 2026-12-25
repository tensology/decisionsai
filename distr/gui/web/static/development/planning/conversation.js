import { mountStoryboardNotes } from './storyboard-notes.js?v=20261213-notes2';
import { parseWireframe, renderWireframe, explainWireframeDiagnostics } from './wireframe.js?v=20261207-stencil-v3';
import { artboardWidthControls, bindArtboardWidth, mountPageDesigner, setLayoutArtboard, standalonePageHTML } from './page-designer.js?v=20261213-affine-p2';
import { endpointExample, HTTP_METHODS, openEndpointEditor, saveEndpointExample } from './endpoint-editor.js?v=20261125-canvas-workspace';
import { createPlanPolling } from './polling.js';
import { mountLibraryPanel } from './library-panel.js?v=20261205-plan1';
import { mountPlanPanelTabs, panelTabsHtml } from './panel-tabs.js?v=20261126-library';
import { buildResultsHtml } from './build-results.js';
import { layoutConnectedSitemap, pageAccessGroup, sitemapRouteKey, SITEMAP_ACCESS_GROUPS } from './sitemap.js?v=20261119-preview-routes';
import { pageCaptureFor } from './page-captures.js?v=20261003-sitemap-groups';
import { mountStencilComparison } from './stencil-comparison.js?v=20261130-fit';
import { planningProviderLabel } from './routes.js';
import { createInlineEditor, addUnsavedCheck, isRevisionConflict } from './inline-edit/editor.js?v=20261208-slice3c';
import { markdownToEditableHtml } from './inline-edit/markdown.js';
import { DOCUMENT_ORDER, orderDocuments, documentLabel, openDocument, moveTab, normaliseMode, isUserDocument } from './documents.js?v=20261103-ifaces3';
import { FILM_BIBLE_ID, filmBibleDoc, isFilmBibleDoc, parseReferences, addReference, removeReference, safeReferenceUrl, looksLikeImageUrl, formatVersionTime } from './film-bible.js?v=20261207-slice3b';
import { userDocumentsEnabled, USER_DOCUMENT_TYPE } from './documents-config.js?v=20261103-ifaces3';
import { mountErdItem, isErdMermaid, erdIsDirty } from './erd/mount.js?v=20261112-readable-data';
import { availableBottom, fillToWindow, createCallout, advancedButton, pinDock, openDrawer } from './canvas-chrome.js?v=20261103-ifaces3';
import { readSidecar, nodeIds, writeSidecar, slugId, ensureScreenId, updateNodeMeta, updateFramesMeta } from './flow-meta.js?v=20261214-cutroom3';
import { buildIfaceModel, focusIfaceJourney, layoutIface, newScreenSource, storyboardOrder, SHAPE_KIND, LANES } from './iface-model.js?v=20261213-affine-p2';
import { createShotTimeline, DEFAULT_END_HOLD, layoutShots } from './shot-timeline.js?v=20261225-100x1';
import { openAiLayerSuggestDrawer, openContinuityQaDrawer, openBrandKitDrawer, openProgramRenderDrawer } from './layer-editor.js?v=20261216-cutroom1';
import { openFinalRender } from './final-render.js?v=20261225-100x1';
import { openBlenderPreviz } from './blender-previz.js?v=20261213-previz3d';
import { buildSitemapPdf, buildStoryboardPdf, printPlanPdf, planPdfDateLabel } from './export-pdf.js?v=20261212-export-pdf';
import { createIfaceCanvas } from './iface-canvas.js?v=20261213-affine-p2';
import { openShotModal as openShotModalView } from './shot-modal.js?v=20261216-cutroom1';
import { createGenerativeBoard, isGenerativeContent, isMainBoardContent, setBoardMain, readBoardDuration, setBoardDuration, readBoardMarkers, setBoardMarkers, readBoardLayers, setBoardLayers, readBoardOrder, readBoardTicket, sortStoryboards, readGraph, writeGraph, setBoardType, typeChangeNotes, NODE_KINDS, outputKey } from './generative-board.js?v=20261214-cutroom2';
import { createVisualPlanEditor } from '../threads/composer/visual-plan-editor.js?v=20261207-plan-plus-menu2';
import { mountPagePicker } from './page-picker.js?v=20261207-storyboard-audit';
import { decorateNode, nodeButton, openNodePopover, openNodePicker, closeNodePopover, warningsNotice } from './flow-nodes.js?v=20261212-still-fades';
import { rememberedRoute, rememberRoute, routeStore } from './route-memory.js?v=20261102-verify';
import { chatHeaderHtml, chatStore, rememberChat, rememberedChat, pickActiveChat, validateImageFiles, rejectionMessage, isImageAsset, imageLabel } from './chat-header.js?v=20261113-rebuild-map15';
import { toolCardsHtml, draftsPayload } from './chat-tools.js?v=20261113-rebuild-map15';
import { animateDocumentEdit } from './doc-edit-anim.js?v=20261114-plan-docs9';

// Planning providers are the same for every board: fetch once per page, not per plan open.
let planningProviders = null;

const BASE = '/workflows/studio/plan-workspaces';
const DISCOVERED_PAGES = 'discovered';
// Boards dropdown (storyboard plans): the first option shows every board's strip, one under another.
const ALL_BOARDS = 'all-boards';
const CAMERA_ICON = '<svg aria-hidden="true" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M23 7l-7 5 7 5V7z"/><rect x="1" y="5" width="15" height="14" rx="2"/></svg>';
const ALL_LINKS_BUTTON_HTML = `<button type="button" class="iface-all-links" id="plan-all-links" aria-pressed="false" title="Show all links" aria-label="Show all links"><svg aria-hidden="true" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10 13a5 5 0 0 0 7.54.54l1.83-1.83a5 5 0 0 0-7.07-7.07L10.7 6.24"/><path d="M14 11a5 5 0 0 0-7.54-.54L4.63 12.3a5 5 0 0 0 7.07 7.07L13.3 17.76"/></svg></button>`;
const workspaceScope = (workspace) => JSON.stringify([workspace.id, workspace.project_id, workspace.board_key]);
const draftKey = (session, chatId) => `decisions.plan.draft.${session.scope}.${chatId || 'new'}`;
const TABS = {
    setup: { label: 'Setup', help: 'Plan type, development phase, data strategy, and standing decisions', types: [] },
    wireframes: { label: 'Interfaces', help: 'Page outlines, sitemap, and how screens fit together', types: ['wireframe', 'flows', 'reviewed_stencil'] },
    erd: { label: 'Data', help: 'Entities and relationships (ERD / architecture)', types: ['erd', 'architecture', 'diagram'] },
    // Internal id stays 'requirements' (session.tab, data-plan-tab, data-hub-tab, saved selections); the UI says Documents.
    requirements: { label: 'Documents', help: 'FRAC, brief, PRD and other project documents', types: DOCUMENT_ORDER }
};


export function createPlanConversation(host, root) {
    const sessions = new Map();
    const esc = (value) => host.escapeHtml(String(value ?? ''));
    const api = (path, options) => host.api(path, options);
    let active = null;
    let mermaidReady;
    let diagramId = 0;
    const path = (session, suffix = '') => `${BASE}/${encodeURIComponent(session.id)}${suffix}`;
    // The conversation of the session's active chat (N3 multi-chat); no chat id = the server's newest live chat.
    const conversationPath = (session, chatId = session.chatId) => path(session, '/conversation') + (chatId ? `?chat_id=${encodeURIComponent(chatId)}` : '');
    const current = (session) => active === session && Boolean(root.querySelector('.plan-detail'));
    const tabStore = () => { try { return window.sessionStorage; } catch { return null; } };
    // Provenance ("Generated from the project · date") is metadata: shown as a tooltip, not as a line of content.
    const provenanceText = (item) => (item && !item.is_starter && item.origin_label)
        ? `${item.origin_label}${item.last_generated_at ? ` · ${new Date(`${item.last_generated_at}Z`).toLocaleString()}` : ''}` : '';
    // Collapsible plan chat: starts open by default and remembers expanded/collapsed state.
    const CHAT_COLLAPSE_KEY = 'decisions.plan.chat-collapsed';
    let chatCollapseChoice = null;
    const storedChatCollapse = () => {
        if (chatCollapseChoice !== null) return chatCollapseChoice;
        try {
            const raw = window.localStorage?.getItem(CHAT_COLLAPSE_KEY);
            if (raw === '1') return true;
            if (raw === '0') return false;
        } catch { /* storage unavailable */ }
        return false;
    };
    // Horizontally flipped Development sidebar collapse icon (rail on the right).
    const CHAT_ICON_COLLAPSE = '<svg aria-hidden="true" viewBox="0 0 16 16"><rect x="2.5" y="3" width="11" height="10" rx="1.5"/><path d="M10 3v10"/><path d="M5.5 6l2 2-2 2"/></svg>';
    const CHAT_ICON_EXPAND = '<svg aria-hidden="true" viewBox="0 0 16 16"><rect x="2.5" y="3" width="11" height="10" rx="1.5"/><path d="M10 3v10"/><path d="M7.5 6 5.5 8l2 2"/></svg>';

    function setChatCollapsed(session, collapsed, { remember = false } = {}) {
        session.chatCollapsed = Boolean(collapsed);
        if (remember) {
            chatCollapseChoice = Boolean(collapsed);
            try { window.localStorage?.setItem(CHAT_COLLAPSE_KEY, session.chatCollapsed ? '1' : '0'); } catch { /* storage unavailable */ }
        }
        const body = root.querySelector('.plan-detail-body');
        const toggle = root.querySelector('#plan-chat-toggle');
        if (!body || !toggle) return;
        const was = body.classList.contains('plan-chat-collapsed');
        body.classList.toggle('plan-chat-collapsed', session.chatCollapsed);
        toggle.setAttribute('aria-expanded', String(!session.chatCollapsed));
        toggle.title = session.chatCollapsed ? 'Show conversation' : body.querySelector('.has-story-panel') ? 'Collapse sidebar' : 'Hide conversation';
        toggle.setAttribute('aria-label', toggle.title);
        const icon = session.chatCollapsed ? CHAT_ICON_EXPAND : CHAT_ICON_COLLAPSE;
        const label = toggle.querySelector('.plan-chat-toggle-label');
        toggle.querySelectorAll('svg').forEach((node) => node.remove());
        toggle.insertAdjacentHTML('afterbegin', icon);
        if (label) toggle.append(label);
        if (!session.chatCollapsed) toggle.classList.remove('has-activity');
        if (was !== session.chatCollapsed) requestAnimationFrame(() => window.dispatchEvent(new Event('resize')));
    }
    const items = (session) => (session.tab === 'requirements' ? withFilmBible(session, orderDocuments(session.workspace.items)) : (session.workspace.items || []).filter((item) => TABS[session.tab].types.includes(item.item_type)));
    // Video plans get a "Film bible" entry at the end of Plan docs (a file in .planning, not a plan item).
    const withFilmBible = (session, docs) => (isVideoPlan(session) ? [...docs, filmBibleDoc()] : docs);
    const selected = (session) => (session.tab === 'requirements' ? openDocument(items(session), session.selection.requirements)
        : session.tab === 'wireframes' && session.selection.wireframes === DISCOVERED_PAGES ? null
        : session.tab === 'wireframes' && session.selection.wireframes === ALL_BOARDS ? (items(session).find((item) => !item.is_starter) || items(session)[0] || null)
        : items(session).find((item) => String(item.id) === String(session.selection[session.tab])) || items(session)[0] || null);
    const blocked = (session) => !session.loaded || Boolean(session.pending) || ['running', 'pending', 'processing'].includes(session.conversation.status);
    const savedMessageStatuses = ['complete', 'needs_input', 'sync_pending'];
    const messageReceipt = (conversation, request) => request && conversation.messages?.find(message =>
        message.role === 'user' && message.request_id === request.id);
    const modelAvailable = (session) => (session.models || []).some(model => (typeof model === 'string' ? model : model.id || model.name) === session.model);
    const allStarters = (session) => {
        const rows = session.workspace.items || [];
        return rows.length > 0 && rows.every((item) => item.is_starter);
    };
    const isScaffoldPreview = (item) => {
        if (!item) return false;
        const content = String(item.content || item.body || '');
        return Boolean(
            item.is_starter
            || item.origin === 'scaffold'
            || /Primary screen/i.test(content)
            || /Describe the user journey/i.test(content)
        );
    };
    const triggerGeneratePlan = () => {
        const composer = document.getElementById('plan-composer-input')
            || document.querySelector('.plan-composer textarea, .plan-composer input, #plan-prompt, [data-plan-composer-input]');
        if (composer) {
            composer.focus();
            if ('value' in composer && !String(composer.value || '').trim()) {
                composer.value = 'Generate a plan from this project.';
                composer.dispatchEvent(new Event('input', { bubbles: true }));
            }
        }
        document.querySelector('[data-plan-generate], #plan-generate, [data-plan-build], .plan-scan-generate')?.click();
    };

    function monitor(session) {
        session.polling?.stop();
        if (!current(session) || session.pending || !['running', 'pending', 'processing'].includes(session.conversation.status)) return;
        session.polling = createPlanPolling({
            active: () => current(session) && !session.pending,
            read: () => api(conversationPath(session)),
            apply: async (conversation, valid) => {
                const running = ['running', 'pending', 'processing'].includes(conversation.status);
                const changed = JSON.stringify(session.conversation) !== JSON.stringify(conversation);
                session.conversation = conversation;
                reconcileMessage(session);
                session.pollError = '';
                if (!running) {
                    if (!valid()) return false;
                    await applyCompletedTurn(session);
                    return running;
                }
                if (changed) refresh(session);
                else controls(session);
                return running;
            },
            onError: () => {
                session.pollError = 'Connection interrupted. Reconnecting...';
                controls(session);
            },
        });
        session.polling.start();
    }

    function safeUrl(value) {
        if (!value) return null;
        try {
            const url = new URL(value, window.location.href);
            return url.origin === window.location.origin && ['http:', 'https:'].includes(url.protocol) && !url.username && !url.password ? url.href : null;
        } catch { return null; }
    }

    function assetsHtml(assets) {
        return assets.map((asset) => {
            const url = safeUrl(asset.url);
            const preview = url && /^image\/(png|jpeg|gif|webp|avif|bmp|svg\+xml)$/i.test(asset.mime_type || '')
                ? `<img src="${esc(url)}" alt="" loading="lazy">` : '';
            return `<button type="button" class="plan-asset" data-view-asset="${esc(asset.id)}">${preview}<span>${esc(asset.name)}</span></button>`;
        }).join('');
    }

    function providerOptions(session) {
        const providers = [...(session.providers || [])];
        if (session.provider && !providers.some((provider) => provider.id === session.provider)) providers.unshift({ id: session.provider, name: session.provider });
        return '<option value="">Provider</option>' + providers.map((provider) => `<option value="${esc(provider.id)}"${provider.id === session.provider ? ' selected' : ''}>${esc(planningProviderLabel(provider, session.conversation.provider_routes))}</option>`).join('');
    }

    function modelOptions(session) {
        const choices = (session.models || []).map((model) => typeof model === 'string' ? { id: model, name: model } : { id: model.id || model.name, name: model.name || model.id });
        if (session.model && !choices.some((choice) => choice.id === session.model)) choices.unshift({ id: session.model, name: `${session.model} (unavailable)`, disabled: true });
        return '<option value="">Select model</option>' + choices.map((choice) => `<option value="${esc(choice.id)}"${choice.id === session.model ? ' selected' : ''}${choice.disabled ? ' disabled' : ''}>${esc(choice.name)}</option>`).join('');
    }

    async function loadModels(session) {
        session.models = [];
        if (session.provider) session.models = (await api(`/llms/models?type=planning&provider=${encodeURIComponent(session.provider)}`)).models || [];
        if (current(session)) root.querySelector('#plan-model').innerHTML = modelOptions(session);
    }

    // Mount the Plan sections in the shared header above the workspace.
    let bar = null;
    const planBar = () => bar || root;
    function mountBar() {
        const slot = host.planControlsSlot?.();
        const header = root.querySelector('.plan-detail-header');
        bar = null;
        if (!slot || !header) return;
        header.classList.add('plan-context-controls');
        slot.replaceChildren(header);
        bar = header;
        placePlanHeaderEnd();
    }
    function planHeaderEnd() {
        return document.querySelector('#development-task-header > .plan-header-end');
    }
    function placePlanHeaderEnd() {
        const headerEl = document.getElementById('development-task-header');
        const chrome = document.getElementById('board-chrome-unit');
        if (!headerEl || !chrome) return null;
        let end = planHeaderEnd();
        if (!end) {
            end = document.createElement('div');
            end.className = 'plan-header-end';
            chrome.before(end);
        }
        if (chrome.parentElement !== end) end.append(chrome);
        const build = document.getElementById('plan-build')?.closest('.plan-header-actions');
        const hint = document.querySelector('.plan-scan-hint');
        if (hint) end.insertBefore(hint, chrome);
        if (build) end.insertBefore(build, chrome);
        return end;
    }
    function restorePlanHeaderEnd() {
        const end = planHeaderEnd();
        const chrome = document.getElementById('board-chrome-unit');
        if (end && chrome) end.after(chrome);
        end?.remove();
    }

    // Interfaces actions live on the canvas (not the header). Held here so a preview re-render cannot drop them.
    let ifaceActions = null;
    let ifaceRebuild = null;

    // ⋯ menu (same .board-context-menu popover as the thread header menu). Fixed under its button.
    function closePlanMenu() {
        const menu = ifaceActions?.querySelector('#plan-header-menu');
        if (!menu || menu.classList.contains('hidden')) return;
        menu.classList.add('hidden');
        ifaceActions.querySelector('#plan-more-button')?.setAttribute('aria-expanded', 'false');
    }
    function closeRebuildMenu() {
        const menu = ifaceRebuild?.querySelector('#plan-rebuild-menu');
        if (!menu || menu.classList.contains('hidden')) return;
        menu.classList.add('hidden');
    }
    function openRebuildMenu(event) {
        const menu = ifaceRebuild?.querySelector('#plan-rebuild-menu');
        const button = ifaceRebuild?.querySelector('#plan-rebuild-sitemap');
        if (!menu || !button) return;
        menu.classList.remove('hidden');
        const width = menu.offsetWidth || 176;
        const height = menu.offsetHeight || 64;
        const x = event.clientX ?? button.getBoundingClientRect().left;
        const y = event.clientY ?? button.getBoundingClientRect().bottom;
        menu.style.position = 'fixed';
        menu.style.left = `${Math.max(8, Math.min(x, window.innerWidth - width - 8))}px`;
        menu.style.top = `${Math.max(8, Math.min(y, window.innerHeight - height - 8))}px`;
        menu.style.right = 'auto';
        menu.querySelector('button:not(:disabled)')?.focus({ preventScroll: true });
    }
    function togglePlanMenu() {
        const menu = ifaceActions?.querySelector('#plan-header-menu');
        const button = ifaceActions?.querySelector('#plan-more-button');
        if (!menu || !button) return;
        const opening = menu.classList.contains('hidden');
        if (opening) {
            const rect = button.getBoundingClientRect();
            menu.style.position = 'fixed';
            menu.style.left = 'auto';
            menu.style.top = `${Math.round(rect.bottom + 6)}px`;
            menu.style.right = `${Math.max(8, Math.round(window.innerWidth - rect.right))}px`;
        }
        menu.classList.toggle('hidden', !opening);
        button.setAttribute('aria-expanded', String(opening));
        if (opening) menu.querySelector('button:not(:disabled)')?.focus({ preventScroll: true });
    }
    if (typeof document !== 'undefined') {
        document.addEventListener('click', (event) => {
            if (!event.target.closest?.('#plan-header-menu') && !event.target.closest?.('#plan-more-button')) closePlanMenu();
            if (!event.target.closest?.('#plan-rebuild-menu') && !event.target.closest?.('#plan-rebuild-sitemap')) closeRebuildMenu();
            if (!event.target.closest?.('#plan-doc-tab-menu')) closeDocTabMenu();
            if (!event.target.closest?.('#plan-chat-menu') && !event.target.closest?.('#plan-chat-switch')) {
                root.querySelector('#plan-chat-menu')?.classList.add('hidden');
                root.querySelector('#plan-chat-switch')?.setAttribute('aria-expanded', 'false');
            }
        });
        document.addEventListener('keydown', (event) => {
            if (event.key === 'Escape' && document.getElementById('plan-doc-tab-menu')) { closeDocTabMenu(); return; }
            const menu = ifaceActions?.querySelector('#plan-header-menu');
            if (!menu || menu.classList.contains('hidden')) return;
            if (event.key === 'Escape') { closePlanMenu(); ifaceActions?.querySelector('#plan-more-button')?.focus(); return; }
            if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
            const items = [...menu.querySelectorAll('[role="menuitem"]:not(:disabled)')];
            if (!items.length) return;
            event.preventDefault();
            const at = items.indexOf(document.activeElement);
            items[(at + (event.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length].focus();
        });
    }

    // Interfaces: existing page / sitemap content on the gridded, window-filling canvas surface with the
    // summary call-out. The wire renderers below replace the preview's contents (innerHTML), so the call-out
    // is re-attached whenever it is wiped; the observer and fill-height go away with previewCleanup.
    function interfacesSurface(preview) {
        // The old summary call-out banner was removed (it repeated what the map already shows).
        preview.classList.add('plan-canvas-surface');
        const unfill = fillToWindow(preview);
        return () => { unfill?.(); };
    }

    // Assets tab (video plans): the vault slots the storyboard type describes. Mirrors ASSET_SLOTS in core/planning/stencil_ops.py.
    const ASSET_SLOTS = [
        { id: 'environment', label: 'Default environment (.blend)', kind: 'blend', accept: '.blend', reason: 'A .blend file is uploaded, not generated.' },
        { id: 'characters', label: 'Character sheets', kind: 'image', accept: 'image/png,image/jpeg,image/webp' },
        { id: 'audio', label: 'Audio track', kind: 'audio', accept: 'audio/*,.mp3,.wav,.m4a,.aac,.ogg,.flac', reason: 'Audio is uploaded, not generated.' },
        { id: 'palette', label: 'Palette', kind: 'image', accept: 'image/png,image/jpeg,image/webp' },
    ];
    function boardTypeToPlanType(boardType) {
        const raw = String(boardType || '').trim().toLowerCase();
        if (raw === 'video_production' || raw === 'video') return 'video';
        if (raw === 'application' || raw === 'client_app') return 'client_app';
        return 'website';
    }
    function planTypeToBoardType(planType) {
        const raw = String(planType || '').trim().toLowerCase();
        if (raw === 'video' || raw === 'video_production') return 'video_production';
        if (raw === 'client_app' || raw === 'application') return 'application';
        return 'website';
    }
    function isStoryboardWorkspace(session, model = null) {
        if (session?.board?.board_type === 'video_production') return true;
        if (session?.planSetup?.plan_type === 'video') return true;
        if (model?.nodes?.some((n) => /^\/shot\//i.test(n.route || '') || /^shot_/i.test(n.screenKey || n.key || ''))) return true;
        const items = session?.workspace?.items || [];
        return items.some((it) => it.item_type === 'wireframe' && (/route="\/shot\//i.test(it.content || '') || /\bid=shot_/i.test(it.content || '')));
    }
    // Board type decides the Assets tab: board.board_type wins, then saved plan_type, then storyboard heuristic.
    function isVideoPlan(session) {
        if (session?.board?.board_type) return session.board.board_type === 'video_production';
        const saved = session?.planSetup?.plan_type;
        return saved ? saved === 'video' : isStoryboardWorkspace(session);
    }
    function syncPlanTypeLabels(session) {
        const ptype = session?.planSetup?.plan_type || (isStoryboardWorkspace(session) ? 'video' : 'website');
        const labels = ptype === 'video'
            ? { setup: 'Setup', wireframes: 'Storyboard', erd: 'Assets', requirements: 'Documents' }
            : ptype === 'client_app'
                ? { setup: 'Setup', wireframes: 'Screens', erd: 'Data', requirements: 'Documents' }
                : { setup: 'Setup', wireframes: 'Interfaces', erd: 'Data', requirements: 'Documents' };
        document.querySelectorAll('[data-plan-tab]').forEach((tab) => {
            const next = labels[tab.dataset.planTab];
            if (next) tab.textContent = next;
        });
        const isVideo = ptype === 'video';
        const showWebsiteActions = !isVideo;
        const showErdActions = !isVideo && session?.tab === 'erd';
        for (const id of ['plan-rebuild-sitemap', 'plan-rescan-images', 'plan-base-template', 'plan-fetch-sitemap', 'plan-import-tickets', 'plan-clear-sitemap']) {
            const node = document.getElementById(id);
            if (node) node.hidden = !showWebsiteActions;
        }
        document.querySelectorAll('#plan-actions-dropdown .plan-actions-divider, #plan-actions-dropdown .plan-actions-section-label').forEach((node) => {
            node.hidden = !showWebsiteActions;
        });
        const erdDerive = document.getElementById('plan-erd-derive');
        const erdSync = document.getElementById('plan-erd-db-sync');
        if (erdDerive) erdDerive.hidden = !showErdActions;
        if (erdSync) erdSync.hidden = !showErdActions;
        const pdfBtn = document.getElementById('plan-export-pdf');
        if (pdfBtn) pdfBtn.hidden = Boolean(isVideo && session?.timelineOpen);
        const input = root.querySelector('#plan-language-input');
        if (input) {
            input.placeholder = isVideo
                ? 'Ask about shots, pacing, assets, or storyboard edits.'
                : 'Ask about pages, data, or what to build.';
        }
    }
    async function createNewBoard(session, opener) {
        const isVideo = isVideoPlan(session);
        const ptype = isVideo ? 'video' : (session?.planSetup?.plan_type || boardTypeToPlanType(session?.board?.board_type));
        const drawerTitle = isVideo ? 'New board' : (ptype === 'client_app' ? 'New screen board' : 'New sitemap board');
        const placeholder = isVideo ? 'e.g. Act 2 - Product Demo' : 'e.g. Admin Portal';
        const videoFields = isVideo
            ? `<label>Board type
                    <select name="board_kind" data-new-board-kind>
                        <option value="shot" selected>Shot board (Storyboard)</option>
                        <option value="generative">Generative board (Node canvas)</option>
                    </select>
                </label>
                <label data-new-board-dur-wrap>Target duration (s)
                    <input type="number" name="duration" step="0.01" min="0" placeholder="Auto (from shots)">
                </label>`
            : '';
        const { drawer, close } = openDrawer({
            title: drawerTitle,
            opener,
            className: 'iface-add-drawer',
            html: `<form class="iface-add-form">
                <label>Board name<input name="title" required maxlength="80" placeholder="${placeholder}" autocomplete="off"></label>
                ${videoFields}
                <footer class="plan-drawer-foot"><p class="plan-drawer-error" role="alert" hidden></p>
                    <button type="button" class="header-button plan-drawer-cancel">Cancel</button>
                    <button type="submit" class="header-button primary">Create board</button></footer>
            </form>`,
        });
        const form = drawer.querySelector('form');
        const errEl = drawer.querySelector('.plan-drawer-error');
        const kindSel = form.querySelector('[data-new-board-kind]');
        const durWrap = form.querySelector('[data-new-board-dur-wrap]');
        kindSel?.addEventListener('change', () => {
            if (durWrap) durWrap.hidden = kindSel.value === 'generative';
        });
        drawer.querySelector('.plan-drawer-cancel').onclick = close;
        setTimeout(() => form.elements.title.focus(), 30);
        form.onsubmit = async (ev) => {
            ev.preventDefault();
            const title = form.elements.title.value.trim();
            if (!title) return;
            const submit = form.querySelector('[type="submit"]');
            submit.disabled = true;
            try {
                let firstLine;
                if (isVideo) {
                    const kind = kindSel?.value || 'shot';
                    if (kind === 'generative') {
                        firstLine = writeGraph('', { v: 1, nodes: [], wires: [] });
                    } else {
                        firstLine = `screen "S01 Opening (0.0s-2.0s)" id=shot_01_opening route="/shot/01-opening" layout=v2 vw=1280 ph=720 bg=dark\n  section w=fill pad="24"\n    heading "S01 · Opening Shot" fs=18 tone=light\n`;
                        const rawDur = String(form.elements.duration?.value || '').trim();
                        if (rawDur && Number(rawDur) > 0) firstLine = setBoardDuration(firstLine, Number(rawDur));
                    }
                } else {
                    firstLine = `screen "Home" id=home route="/" layout=v2 vw=1440 ph=900\n  main w=fill pad="24"\n    heading "${title.replace(/"/g, '')}" fs=24\n`;
                }
                const created = await api(path(session, '/items'), {
                    method: 'POST',
                    body: { item_type: 'wireframe', title, content_format: 'wire', content: firstLine },
                });
                session.workspace.items = [...(session.workspace.items || []), created];
                session.selection.wireframes = created.id;
                session.timelineOpen = false;
                session.tab = 'wireframes';
                close();
                host.toast?.(`Created board "${title}".`, 'success');
                if (current(session)) renderArtifacts(session);
            } catch (e) {
                errEl.textContent = e?.message || 'Could not create board.';
                errEl.hidden = false;
                submit.disabled = false;
            }
        };
    }
    const DOC_MODE_KEY = 'decisions.plan.docMode';
    const docMode = () => { try { return normaliseMode(sessionStorage.getItem(DOC_MODE_KEY)); } catch { return 'inline'; } };
    const setDocMode = (mode) => { try { sessionStorage.setItem(DOC_MODE_KEY, normaliseMode(mode)); } catch { /* per view only */ } };
    function documentsBarHtml(session, docs, open) {
        const mode = docMode();
        const extFile = session.viewedProjectFile;
        const activeTitle = extFile ? extFile.path : (open ? documentLabel(open, docs) : 'Documents');
        const videoPlan = isVideoPlan(session);
        return `<div class="plan-docs-bar">
            <strong class="plan-docs-active-file" title="${esc(activeTitle)}">${esc(activeTitle)}</strong>
            <span class="plan-docs-actions">
                ${videoPlan ? '' : '<button type="button" class="header-button" data-docs-sync title="Ask Plan AI to sync FRAC &amp; PRD with recent Interface/Data changes">Sync docs</button>'}
                ${extFile ? '' : `<span class="plan-doc-modes" role="group" aria-label="Editor mode">
                    <button type="button" data-doc-mode="inline" aria-pressed="${mode === 'inline'}">Editor</button>
                    <button type="button" data-doc-mode="raw" aria-pressed="${mode === 'raw'}">Markdown</button>
                </span>`}
                <button type="button" class="header-button plan-doc-print" id="plan-doc-print" aria-label="Print PDF"${open && !extFile ? '' : ' disabled'}>Print PDF</button>
            </span>
        </div>`;
    }
    function documentsSidebarHtml(session, docs, open) {
        const userDocs = userDocumentsEnabled();
        const extPath = session.viewedProjectFile?.path || '';
        const scope = session.projectFileScope || 'planning';
        // The film bible has its own Plan docs entry (video plans), so it is not repeated under Project files.
        const listedFiles = session.projectFiles?.[scope] || null;
        const projFiles = listedFiles && isVideoPlan(session)
            ? listedFiles.filter((f) => !/(^|\/)\.planning\/film-bible\.md$/i.test(String(f.path || '')) && String(f.path || '') !== 'film-bible.md')
            : listedFiles;
        const docIcon = '<svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true"><path d="M4 2h5.5L13 5.5V14H4z" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M9.5 2v3.5H13" fill="none" stroke="currentColor" stroke-width="1.3"/></svg>';
        const planRows = docs.map((doc) => {
            const on = !extPath && String(doc.id) === String(open?.id);
            const unsaved = Boolean(session.inlineDrafts?.[doc.id]);
            return `<button type="button" role="tab" class="plan-doc-tab plan-file-row" id="plan-doc-tab-${esc(doc.id)}" data-doc="${esc(doc.id)}" aria-selected="${on}"${isUserDocument(doc) ? ' data-user-doc="true"' : ''}${unsaved ? ' data-unsaved="true"' : ''} title="${esc(doc.title || '')}">${docIcon}<span class="plan-file-name">${esc(documentLabel(doc, docs))}</span><span class="plan-doc-dot" aria-hidden="true"></span></button>`;
        }).join('');
        const projRows = projFiles === null
            ? '<div class="plan-file-empty">Loading files…</div>'
            : projFiles.length
                ? projFiles.map((f) => {
                    const active = extPath === f.path;
                    return `<button type="button" class="plan-file-row${active ? ' is-active' : ''}" data-project-file="${esc(f.path)}" data-file-ext="${esc(f.ext)}" title="${esc(f.path)}">${docIcon}<span class="plan-file-name">${esc(f.name)}</span><em class="plan-file-ext">${esc(f.ext)}</em></button>`;
                }).join('')
                : '<div class="plan-file-empty">No .md, .pdf, or .docx files here.</div>';
        return `<aside class="plan-docs-sidebar" aria-label="Project documents">
            <div class="plan-file-section">
                <div class="plan-file-section-head">
                    <span>Plan docs</span>
                    ${userDocs ? '<button type="button" class="plan-file-add-btn" id="plan-doc-add" title="Create document">+ New</button>' : ''}
                </div>
                <div class="plan-doc-tabs plan-file-list" role="tablist" aria-label="Plan documents">${planRows || '<div class="plan-file-empty">No plan docs yet.</div>'}</div>
            </div>
            <div class="plan-file-section">
                <div class="plan-file-section-head">
                    <span>Project files</span>
                    <div class="plan-file-scope" role="group" aria-label="Folder scope">
                        <button type="button" data-file-scope="planning" aria-pressed="${scope === 'planning'}">.planning</button>
                        <button type="button" data-file-scope="root" aria-pressed="${scope === 'root'}">Root</button>
                    </div>
                </div>
                <div class="plan-file-list" data-project-file-list>${projRows}</div>
                <button type="button" class="plan-file-scaffold-btn" data-docs-scaffold title="Create missing starter files (AGENTS.md, BRIEF.md, PRD.md, FRAC.md or Video specs)">+ Scaffold starter docs</button>
            </div>
        </aside>`;
    }
    function markDocTabs(session) {
        root.querySelectorAll('.plan-doc-tab[data-doc]').forEach((tab) => {
            const unsaved = Boolean(session.inlineDrafts?.[tab.dataset.doc]);
            if (unsaved) tab.dataset.unsaved = 'true'; else delete tab.dataset.unsaved;
            const label = tab.querySelector('.plan-doc-draft-label');
            if (label) label.textContent = unsaved ? ' (unsaved)' : '';
        });
    }
    function wireDocumentsBar(session, panel, docs, open) {
        const tabs = [...panel.querySelectorAll('.plan-doc-tab[data-doc]')];
        const select = (id) => { session.viewedAsset = null; session.viewedProjectFile = null; session.selection.requirements = id; renderArtifacts(session); panel.querySelector(`.plan-doc-tab[data-doc="${CSS.escape(String(id))}"]`)?.focus(); };
        tabs.forEach((tab, i) => {
            tab.onclick = () => { if (tab.getAttribute('aria-selected') !== 'true' || session.viewedProjectFile) select(tab.dataset.doc); };
            tab.onkeydown = (event) => {
                const next = moveTab(tabs.length, i, event.key);
                if (next < 0) return;
                event.preventDefault();
                select(tabs[next].dataset.doc);        // automatic activation: drafts are kept per document
            };
        });
        const scope = session.projectFileScope || 'planning';
        if (!session.projectFiles?.[scope] && !session.projectFilesLoading?.[scope]) {
            (session.projectFilesLoading ||= {})[scope] = true;
            api(path(session, `/project-files?scope=${encodeURIComponent(scope)}`)).then((res) => {
                (session.projectFiles ||= {})[scope] = Array.isArray(res?.files) ? res.files : [];
            }).catch(() => {
                (session.projectFiles ||= {})[scope] = [];
            }).finally(() => {
                delete session.projectFilesLoading[scope];
                if (current(session) && session.tab === 'requirements') renderArtifacts(session);
            });
        }
        panel.querySelectorAll('[data-file-scope]').forEach((btn) => {
            btn.onclick = () => {
                session.projectFileScope = btn.dataset.fileScope;
                renderArtifacts(session);
            };
        });
        panel.querySelector('[data-docs-scaffold]')?.addEventListener('click', async (ev) => {
            const btn = ev.currentTarget;
            btn.disabled = true;
            try {
                const res = await api(path(session, '/scaffold-docs'), { method: 'POST', body: { plan_type: session.planSetup?.plan_type } });
                const created = res?.created || [];
                host.toast?.(created.length ? `Created ${created.join(', ')}` : 'All starter docs already exist.', 'success');
                delete session.projectFiles;
                renderArtifacts(session);
            } catch (err) {
                host.toast?.(err?.message || 'Could not scaffold starter docs.', 'error');
                btn.disabled = false;
            }
        });
        panel.querySelector('[data-docs-sync]')?.addEventListener('click', () => {
            const chatInput = root.querySelector('#plan-language-input');
            if (!chatInput) return;
            const prompt = 'Review all recent changes in Interfaces (including change=add/edit and spec= notes) and Data (ERD), then update FRAC and PRD so every requirement, route, and acceptance criterion stays in sync without overwriting unchanged production rules.';
            chatInput.value = prompt;
            chatInput.focus();
            chatInput.dispatchEvent(new Event('input', { bubbles: true }));
            host.toast?.('Document sync prompt loaded into Plan chat. Press Enter to run.', 'info');
        });
        panel.querySelectorAll('[data-project-file]').forEach((btn) => {
            btn.onclick = async () => {
                const filePath = btn.dataset.projectFile;
                const ext = btn.dataset.fileExt;
                session.viewedAsset = null;
                if (ext === 'pdf') {
                    session.viewedProjectFile = {
                        path: filePath,
                        kind: 'pdf',
                        url: `/api${path(session, `/project-file?path=${encodeURIComponent(filePath)}`)}`,
                    };
                    renderArtifacts(session);
                    return;
                }
                session.viewedProjectFile = { path: filePath, kind: 'loading', text: '' };
                renderArtifacts(session);
                try {
                    const data = await api(path(session, `/project-file?path=${encodeURIComponent(filePath)}`));
                    session.viewedProjectFile = { path: filePath, kind: data?.kind || 'text', text: data?.text || '' };
                } catch (err) {
                    session.viewedProjectFile = { path: filePath, kind: 'error', text: err?.message || 'Could not open file.' };
                }
                if (current(session) && session.tab === 'requirements') renderArtifacts(session);
            };
        });
        panel.querySelector('.plan-doc-tab[aria-selected="true"]')?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
        // Typing in the open editor updates the unsaved dot on its tab.
        panel.oninput = () => markDocTabs(session);
        panel.querySelectorAll('[data-doc-mode]').forEach((button) => {
            button.onclick = () => {
                if (button.getAttribute('aria-pressed') === 'true') return;
                setDocMode(button.dataset.docMode);
                renderArtifacts(session);
                root.querySelector(`[data-doc-mode="${button.dataset.docMode}"]`)?.focus();
            };
        });
        const print = panel.querySelector('#plan-doc-print');
        if (print && open) print.onclick = () => printDocument(session, isFilmBibleDoc(open) ? { ...open, content: session.filmBible?.content || '' } : open, documentLabel(open, docs));
        const add = panel.querySelector('#plan-doc-add');
        if (add) add.onclick = () => createNamedDocument(session, add);
        tabs.forEach((tab) => {
            if (!tab.hasAttribute('data-user-doc')) return;
            tab.oncontextmenu = (event) => {
                const doc = docs.find((item) => String(item.id) === String(tab.dataset.doc));
                if (doc) openDocTabMenu(event, session, doc);
            };
        });
    }
    function closeDocTabMenu() {
        document.getElementById('plan-doc-tab-menu')?.remove();
    }
    function openDocTabMenu(event, session, doc) {
        event.preventDefault();
        event.stopPropagation();
        closeDocTabMenu();
        const menu = document.createElement('div');
        menu.id = 'plan-doc-tab-menu';
        menu.className = 'board-context-menu plan-doc-tab-menu';
        menu.setAttribute('role', 'menu');
        menu.setAttribute('aria-label', 'Document');
        menu.innerHTML = '<button type="button" role="menuitem" data-doc-menu="rename">Rename</button><button type="button" role="menuitem" class="danger-menu-item" data-doc-menu="delete">Delete</button>';
        document.body.append(menu);
        const width = menu.offsetWidth || 176;
        const height = menu.offsetHeight || 64;
        menu.style.left = `${Math.max(8, Math.min(event.clientX, window.innerWidth - width - 8))}px`;
        menu.style.top = `${Math.max(8, Math.min(event.clientY, window.innerHeight - height - 8))}px`;
        menu.querySelector('[data-doc-menu="rename"]').onclick = () => { closeDocTabMenu(); renameDocument(session, doc); };
        menu.querySelector('[data-doc-menu="delete"]').onclick = () => { closeDocTabMenu(); deleteDocument(session, doc); };
        menu.querySelector('button')?.focus({ preventScroll: true });
    }
    function promptDocumentName({ title = 'New document', value = '', confirmLabel = 'Create' } = {}) {
        closeDocTabMenu();
        document.getElementById('plan-doc-name-overlay')?.remove();
        return new Promise((resolve) => {
            const overlay = document.createElement('div');
            overlay.id = 'plan-doc-name-overlay';
            overlay.className = 'plan-doc-name-overlay';
            overlay.setAttribute('role', 'dialog');
            overlay.setAttribute('aria-modal', 'true');
            overlay.setAttribute('aria-labelledby', 'plan-doc-name-title');
            overlay.innerHTML = `<form class="plan-doc-name-modal"><h3 id="plan-doc-name-title">${esc(title)}</h3><input type="text" id="plan-doc-name-input" aria-label="Document name" value="${esc(value)}" autocomplete="off"><div class="plan-doc-name-actions"><button type="button" class="plan-doc-name-cancel">Cancel</button><button type="submit" class="plan-doc-name-ok">${esc(confirmLabel)}</button></div></form>`;
            document.body.append(overlay);
            const input = overlay.querySelector('#plan-doc-name-input');
            const ok = overlay.querySelector('.plan-doc-name-ok');
            const form = overlay.querySelector('form');
            let settled = false;
            const sync = () => { ok.disabled = !input.value.trim(); };
            const finish = (result) => {
                if (settled) return;
                settled = true;
                document.removeEventListener('keydown', onKey, true);
                overlay.remove();
                resolve(result);
            };
            const onKey = (event) => {
                if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); finish(null); }
            };
            form.addEventListener('submit', (event) => {
                event.preventDefault();
                const name = input.value.trim();
                if (name) finish(name);
            });
            overlay.querySelector('.plan-doc-name-cancel').addEventListener('click', () => finish(null));
            overlay.addEventListener('click', (event) => { if (event.target === overlay) finish(null); });
            document.addEventListener('keydown', onKey, true);
            input.addEventListener('input', sync);
            sync();
            input.focus();
            input.select();
        });
    }
    async function createNamedDocument(session, add) {
        const title = await promptDocumentName({ title: 'New document', confirmLabel: 'Create' });
        if (!title) return;
        if (add) add.disabled = true;
        try {
            const created = await api(path(session, '/items'), { method: 'POST', body: { item_type: USER_DOCUMENT_TYPE, title, content: `# ${title}\n\n`, content_format: 'markdown' } });
            session.workspace.items = [...(session.workspace.items || []), created];
            session.selection.requirements = created.id;
            renderArtifacts(session);
        } catch (error) {
            host.toast?.(`Could not add the document: ${error?.message || 'unknown error'}`, 'error');
            if (add) add.disabled = false;
        }
    }
    // Delete = archive on the server (DELETE .../plan-items/{id}?expected_revision=N): only user documents,
    // history and the moved file are kept. Built-in documents never show the button and the route refuses them.
    async function deleteDocument(session, doc) {
        if (!userDocumentsEnabled() || !isUserDocument(doc)) return;
        const name = doc.title || 'this document';
        const unsaved = session.inlineDrafts?.[doc.id] ? ' Your unsaved changes to it will be lost.' : '';
        const ok = Boolean(await window.DecisionsAPI?.confirm?.({ title: 'Delete document', message: `Delete "${name}"? It is removed from Documents; its history is kept.${unsaved}`, confirmLabel: 'Delete', danger: true }));
        if (!ok) return;
        try {
            await api(`${path(session, `/plan-items/${encodeURIComponent(doc.id)}`)}?expected_revision=${encodeURIComponent(revisionOf(doc) ?? '')}`, { method: 'DELETE' });
        } catch (error) {
            const message = error?.status === 409
                ? 'This document has a newer revision. Review the newer version before deleting it.'
                : `Could not delete the document: ${error?.message || 'unknown error'}`;
            host.toast?.(message, 'error');
            return;
        }
        session.workspace.items = (session.workspace.items || []).filter((item) => String(item.id) !== String(doc.id));
        if (session.inlineDrafts) delete session.inlineDrafts[doc.id];
        if (String(session.selection.requirements) === String(doc.id)) {
            const frac = (session.workspace.items || []).find((item) => item.item_type === 'frac');
            session.selection.requirements = frac ? frac.id : null;
        }
        renderArtifacts(session);
        root.querySelector('.plan-doc-tab[aria-selected="true"]')?.focus();
    }
    // Rename = the existing PATCH with title + expected_revision (a title change is a new revision, so it
    // waits until the document has no unsaved draft).
    async function renameDocument(session, doc) {
        if (!userDocumentsEnabled() || !isUserDocument(doc)) return;
        if (session.inlineDrafts?.[doc.id]) { host.toast?.('Save or undo your changes to this document before renaming it.', 'error'); return; }
        const title = await promptDocumentName({ title: 'Rename document', value: doc.title || '', confirmLabel: 'Rename' });
        if (!title || title === doc.title) {
            root.querySelector(`.plan-doc-tab[data-doc="${CSS.escape(String(doc.id))}"]`)?.focus();
            return;
        }
        try {
            const updated = await api(`/workflows/studio/plan-items/${encodeURIComponent(doc.id)}`, { method: 'PATCH', body: { title, expected_revision: revisionOf(doc) } });
            Object.assign(doc, updated);
        } catch (error) { host.toast?.(`Could not rename: ${error?.message || 'unknown error'}`, 'error'); }
        renderArtifacts(session);
        root.querySelector(`.plan-doc-tab[data-doc="${CSS.escape(String(doc.id))}"]`)?.focus();
    }
    // Print PDF: a print-only container with the open document (its unsaved draft if any) rendered from
    // markdown; @media print hides all app chrome (styles.css "Documents print"). No PDF export route exists.
    function printDocument(session, doc, label) {
        document.getElementById('plan-print-root')?.remove();
        const content = session.inlineDrafts?.[doc.id]?.draft ?? doc.content ?? '';
        const node = document.createElement('article');
        node.id = 'plan-print-root';
        node.className = 'plan-print-root message-markdown';
        node.setAttribute('aria-hidden', 'true');
        node.innerHTML = `<header class="plan-print-head"><span>${esc(session.workspace.board_name || '')}</span><span>${esc(label)}</span></header>${markdownToEditableHtml(content).html}`;
        node.querySelectorAll('[contenteditable]').forEach((n) => n.removeAttribute('contenteditable'));
        document.body.append(node);
        document.body.classList.add('plan-printing');
        const cleanup = () => { node.remove(); document.body.classList.remove('plan-printing'); window.removeEventListener('afterprint', cleanup); };
        window.addEventListener('afterprint', cleanup);
        window.print();
    }

    async function confirmPlanAction({ title = 'Confirm', message = '', confirmLabel = 'Confirm', danger = false } = {}) {
        if (typeof window.DecisionsAPI?.confirm === 'function') {
            return Boolean(await window.DecisionsAPI.confirm({ title, message, confirmLabel, danger }));
        }
        return new Promise((resolve) => {
            const dlg = document.createElement('dialog');
            dlg.className = 'plan-file-dialog plan-confirm-dialog';
            dlg.innerHTML = `<form method="dialog" class="plan-confirm-form">
                <h3>${esc(title)}</h3>
                <p>${esc(message)}</p>
                <div class="plan-confirm-actions">
                    <button type="button" class="header-button" data-cancel>Cancel</button>
                    <button type="submit" class="header-button ${danger ? 'danger' : 'primary'}" data-confirm>${esc(confirmLabel)}</button>
                </div>
            </form>`;
            let settled = false;
            const finish = (ok) => {
                if (settled) return;
                settled = true;
                dlg.close();
                dlg.remove();
                resolve(ok);
            };
            dlg.addEventListener('cancel', (ev) => { ev.preventDefault(); finish(false); });
            dlg.addEventListener('click', (ev) => { if (ev.target === dlg) finish(false); });
            dlg.querySelector('[data-cancel]').onclick = () => finish(false);
            dlg.querySelector('form').onsubmit = (ev) => { ev.preventDefault(); finish(true); };
            document.body.append(dlg);
            dlg.showModal();
            dlg.querySelector('[data-cancel]')?.focus();
        });
    }

    function shell(session) {
        session.shellAbort?.abort();
        session.shellAbort = new AbortController();
        const shellSignal = session.shellAbort.signal;
        bar?.remove();
        const staleEnd = planHeaderEnd();
        if (staleEnd) [...staleEnd.children].forEach((el) => { if (el.id !== 'board-chrome-unit') el.remove(); });
        const isSettings = Boolean(session.settingsMode);
        const visibleTabs = Object.entries(TABS).filter(([tab]) => tab !== 'setup');
        root.innerHTML = `<div class="plan-detail${isSettings ? ' plan-settings-mode' : ''}">
            <header class="plan-detail-header">
                <strong class="plan-project" title="${esc(session.workspace.board_name)}">${esc(session.workspace.board_name)}</strong>
                ${isSettings ? '' : `<nav class="plan-tabs" aria-label="Plan sections">${visibleTabs.map(([tab, info]) => `<button type="button" data-plan-tab="${tab}" title="${esc(info.help || info.label)}" aria-pressed="${session.tab === tab}">${info.label}</button>`).join('')}</nav>`}
            </header>
            <div class="plan-detail-body">
                <section class="plan-artifacts" id="plan-artifacts" aria-label="Artifacts"></section>
                <section class="plan-conversation" id="plan-conversation" aria-label="Plan conversation">
                    <header class="plan-chat-header" id="plan-chat-header" aria-label="Conversation"><button type="button" class="plan-chat-toggle" id="plan-chat-toggle" aria-controls="plan-conversation" aria-expanded="true" title="Hide conversation" aria-label="Hide conversation">${CHAT_ICON_COLLAPSE}<span class="plan-chat-toggle-label">Conversation</span></button><nav class="plan-panel-tabs" id="plan-panel-tabs" role="tablist" aria-label="Chat or library">${panelTabsHtml('chat')}</nav></header>
                    <div class="plan-chat-body" id="plan-chat-body">
                    <div class="composer-drop-overlay plan-drop-overlay" id="plan-drop-overlay" hidden><strong>Drop images to attach</strong><span>PNG, JPEG or WebP, up to 10 MB each</span></div>
                    <div class="plan-messages" id="plan-messages" role="log" aria-label="Messages" aria-live="polite"></div>
                    <div id="plan-operation-status" role="status" aria-live="polite"></div>
                    <div class="plan-composer-wrap">
                        <form class="studio-composer plan-language" id="plan-language">
                            <div id="plan-draft-skills" class="plan-draft-skills" hidden aria-label="Selected skills"></div>
                            <div id="plan-studio-context" class="composer-context" aria-label="Active studio selection"></div>
                            <div id="plan-draft-assets" class="composer-context"></div>
                            <textarea id="plan-language-input" rows="2" placeholder="Ask about pages, data, or what to build." aria-label="Message"></textarea>
                            <div class="composer-toolbar">
                                <div class="plan-attach-wrap">
                                    <button type="button" class="add-button" id="plan-attach" aria-label="Add to message" aria-haspopup="menu" aria-expanded="false" title="Upload file, choose skills, or open Art Studio"><span aria-hidden="true">+</span></button>
                                    <div class="composer-action-menu plan-attach-menu hidden" id="plan-attach-menu" role="menu" aria-label="Add to message">
                                        <button type="button" role="menuitem" data-plan-attach-action="files"><span aria-hidden="true"><svg viewBox="0 0 16 16"><path d="M8 10V2.5M5 5.5 8 2.5l3 3M3 10.5v3h10v-3" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"></path></svg></span><span><strong>Upload a file</strong><small>Attach images or reference files</small></span></button>
                                        <button type="button" role="menuitem" data-plan-attach-action="skills"><span aria-hidden="true"><svg viewBox="0 0 16 16"><path d="M6.25 2.5h3.5v2.25H12v3.5H9.75v2.25h-3.5V8.25H4v-3.5h2.25z" fill="none" stroke="currentColor" stroke-width="1.4"></path><path d="M6.25 4.75h3.5v3.5h-3.5z" fill="none" stroke="currentColor" stroke-width="1.4"></path></svg></span><span><strong>Choose skills</strong><small>Browse and attach installed skills</small></span></button>
                                        <button type="button" role="menuitem" data-plan-attach-action="visual"><span aria-hidden="true"><svg viewBox="0 0 16 16"><rect x="2.75" y="3.25" width="10.5" height="9.5" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.4"></rect><path d="m4.5 10 2.25-2.25 1.8 1.8L10 8l2.25 2.25M10.75 5.5h.01" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"></path></svg></span><span><strong>Art Studio (Visual plan)</strong><small>Sketch artwork or mockups and attach</small></span></button>
                                    </div>
                                </div>
                                <input type="file" id="plan-attachment" hidden multiple>
                                <div class="composer-route">
                                    <select id="plan-provider" aria-label="Provider">${providerOptions(session)}</select>
                                    <select id="plan-model" aria-label="Model">${modelOptions(session)}</select>
                                    <button type="submit" class="send-button" id="plan-send" aria-label="Send message">↑</button>
                                </div>
                            </div>
                        </form>
                    </div>
                    </div>
                    <section class="plan-library" id="plan-library" role="tabpanel" aria-label="Library" hidden></section>
                </section>
            </div>
        </div>`;
        root.querySelector('#plan-chat-toggle').addEventListener('click', () => {
            setChatCollapsed(session, !session.chatCollapsed, { remember: true });
            if (!session.chatCollapsed && !root.querySelector('.show-story-notes')) root.querySelector('#plan-language-input')?.focus({ preventScroll: true });
        });
        session.storyNotes = mountStoryboardNotes(root, {
            esc, setup: () => session.planSetup,
            expand: () => setChatCollapsed(session, false, { remember: true }),
            load: async () => (await api(path(session, '/film-bible')))?.content || '',
            editProject: () => {
                session.selection.requirements = FILM_BIBLE_ID;
                session.viewedProjectFile = null;
                planBar()?.querySelector('[data-plan-tab="requirements"]')?.click();
            },
            reference: ref => {
                if (typeof ref === 'string') {
                    if (ref.startsWith('image:')) {
                        const name = ref.slice(6);
                        const url = '/api' + path(session, '/interface-shots/' + encodeURIComponent(name));
                        return { name, url, thumb: url + '?thumb=1' };
                    }
                    ref = { kind: 'asset', target: ref, name: ASSET_SLOTS.find(slot => slot.id === ref)?.label || ref };
                }
                const thumb = filmBibleThumb(session, ref);
                return { name: ref.name, url: ref.kind === 'asset' ? thumb.replace(/\?thumb=1$/, '') : ref.target, thumb };
            },
        });
        setChatCollapsed(session, storedChatCollapse() ?? session.chatCollapsed ?? false);

        // Chat / Library tabs. The library's contents follow the screen: page
        // templates at sitemap level, widgets once a page is open. Mounted once
        // per render; the panel is not rebuilt on a tab switch, only hidden, so a
        // half-typed message survives.
        try {
            const libraryHost = root.querySelector('#plan-library');
            const libraryPanel = libraryHost
                ? mountLibraryPanel(libraryHost, {
                    workspaceId: session.workspace && session.workspace.id,
                    baseUrl: '/api',
                    screen: 'page',
                    onPick: (entry) => {
                        session.pendingLibraryEntry = entry;
                        root.dispatchEvent(new CustomEvent('plan-library-pick', { detail: entry, bubbles: true }));
                    },
                })
                : null;
            if (libraryPanel) {
                let libraryPlanLoaded = false;
                session.planPanelTabs = mountPlanPanelTabs(root, {
                    session,
                    onLibrary: (screen) => {
                        // The tab strip lives in the header, so the panel has to be
                        // told to switch as well - otherwise it stays in chat mode
                        // and never loads anything.
                        libraryPanel.setMode('library');
                        libraryPanel.setScreen(screen);
                        if (!libraryPlanLoaded) {
                            libraryPlanLoaded = true;
                            api(path(session, '/plan')).then((plan) => {
                                if (plan && !plan.error) libraryPanel.setPlan(plan);
                            }).catch((err) => {
                                libraryPlanLoaded = false;
                                console.warn('[plan] could not load the plan', err);
                            });
                        }
                    },
                });
                // Consume the pick: place the entry in the plan and persist it into
                // the project's planning folder. At sitemap level a page template
                // creates a page; inside a page the canvas names the target page
                // (session.libraryPage) because only it knows which page is open.
                root.addEventListener('plan-library-pick', async (event) => {
                    const entry = (event && event.detail) || {};
                    if (!entry.name) return;
                    const screen = libraryPanel.getScreen();
                    const body = screen === 'sitemap'
                        ? { entry: entry.name, title: entry.title || '' }
                        : { entry: entry.name, page: session.libraryPage || '' };
                    try {
                        const result = await api(path(session, '/plan/place'), { method: 'POST', body });
                        if (!result || result.placed === false) {
                            console.warn('[plan] could not place the entry:', (result && result.error) || 'unknown');
                            return;
                        }
                        session.planDirty = true;
                        // The place response carries the plan, its rendered wire and
                        // the base template's CSS, so the preview updates at once.
                        libraryPanel.setPlan(result);
                        root.dispatchEvent(new CustomEvent('plan-changed', { detail: result, bubbles: true }));
                        controls(session);
                    } catch (err) {
                        console.warn('[plan] place failed', err);
                    }
                });
                // Delegated, so it survives renderChatHeader replacing the header
                // wholesale and never depends on when the tabs were mounted.
                root.addEventListener('click', (event) => {
                    const button = event.target && event.target.closest && event.target.closest('[data-panel-tab]');
                    if (!button) return;
                    session.planPanelTab = session.planPanelTabs?.setTab(button.dataset.panelTab) || 'chat';
                });
            }
        } catch (err) {
            console.warn('[plan] library panel unavailable', err);
        }
        const input = root.querySelector('#plan-language-input');
        input.value = session.draft;
        input.addEventListener('input', () => { session.draft = input.value; session.draftVersion++; controls(session); });
        input.addEventListener('keydown', (event) => {
            if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
                event.preventDefault();
                input.form.requestSubmit();
            }
        });
        root.querySelector('#plan-language').addEventListener('submit', (event) => { event.preventDefault(); send(session); });
        window.DecisionsSeasonalComposer?.refresh?.();
        if (session.settingsMode) {
            restorePlanHeaderEnd();
            host.planControlsSlot?.()?.replaceChildren();
            bar = null;
        } else {
            mountBar();
        }
        ifaceRebuild = null;
        ifaceActions = document.createElement('div');
        ifaceActions.className = 'plan-iface-actions';
        ifaceActions.id = 'plan-header-actions';
        ifaceActions.setAttribute('role', 'group');
        ifaceActions.setAttribute('aria-label', 'Interface link filters');
        ifaceActions.innerHTML = ALL_LINKS_BUTTON_HTML;
        // Plan -> gaps -> tickets (restored 12 Nov 2026): the existing build turn reads the plan and the sitemap's
        // outstanding pages, asks when a decision is open, and creates or reuses tickets on this project's board.
        const buildActions = document.createElement('span');
        buildActions.className = 'plan-header-actions';
        buildActions.innerHTML = `<div class="plan-actions-wrap"><button type="button" class="header-button" id="plan-actions-toggle" aria-haspopup="menu" aria-expanded="false" title="Plan actions">Actions ▾</button><div class="plan-actions-dropdown hidden" id="plan-actions-dropdown" role="menu"><button type="button" role="menuitem" id="plan-rebuild-sitemap" title="Re-scan the project, wipe old shots, and rebuild the sitemap">Rebuild sitemap</button><button type="button" role="menuitem" id="plan-rescan-images" title="Recapture page preview screenshots">Rescan images</button><button type="button" role="menuitem" id="plan-base-template" title="Edit global base template, brand colors, and input style">Base template</button><button type="button" role="menuitem" id="plan-erd-derive" data-erd-derive hidden title="Generate or update the ERD from Interfaces forms, FRAC, and pinned Setup notes">Derive ERD from Interfaces</button><button type="button" role="menuitem" id="plan-erd-db-sync" data-erd-db-sync hidden title="Introspect connected project database links into the ERD">Sync Live DB</button><button type="button" role="menuitem" id="plan-export-pdf" title="Export the sitemap and storyboard as a PDF">Export PDF</button><button type="button" role="menuitem" id="plan-build">Build tickets</button><div class="plan-actions-divider" role="separator"></div><div class="plan-actions-section-label">Folder sync</div><button type="button" role="menuitem" id="plan-fetch-sitemap" title="Export sitemap and page stencils into project planning/ folder">Export to planning/</button><button type="button" role="menuitem" id="plan-import-tickets" title="Import Markdown tickets from project planning/tickets/ into Backlog">Import tickets</button><button type="button" role="menuitem" id="plan-clear-sitemap" title="Clear sitemap and page stencils in project planning/ folder">Clear planning/</button></div></div>`;
        buildActions.querySelector('#plan-export-pdf')?.addEventListener('click', () => { exportPlanPdf(session).catch((err) => host.toast?.(err?.message || 'Could not export the PDF.', 'error')); });
        buildActions.querySelector('#plan-rebuild-sitemap')?.addEventListener('click', () => { closePlanMenu(); rebuildSitemap(session); });
        buildActions.querySelector('#plan-rescan-images')?.addEventListener('click', () => { closePlanMenu(); rescanImages(session); });
        buildActions.querySelector('#plan-erd-derive')?.addEventListener('click', () => {
            const chatInput = root.querySelector('#plan-language-input');
            if (!chatInput) return;
            chatInput.value = 'Analyze all pages, forms, fields, bind= annotations, and spec= notes in Interfaces along with FRAC and our Pinned Decisions, then generate or update the Mermaid ERD in Data so every required entity, field, and relationship is cleanly modelled.';
            chatInput.focus();
            chatInput.dispatchEvent(new Event('input', { bubbles: true }));
            host.toast?.('ERD derivation prompt loaded into Plan chat. Press Enter to run.', 'info');
        });
        buildActions.querySelector('#plan-erd-db-sync')?.addEventListener('click', async (ev) => {
            const btn = ev.currentTarget;
            btn.disabled = true;
            try {
                const data = await api(path(session, '/db-links'));
                const links = Array.isArray(data?.links) ? data.links : (Array.isArray(data) ? data : []);
                if (!links.length) {
                    host.toast?.('No live database connected yet. Use "Derive ERD from Interfaces" for greenfield/no-DB planning.', 'info');
                } else {
                    await api(path(session, `/db-links/${encodeURIComponent(links[0].id)}/introspect`), { method: 'POST' });
                    host.toast?.(`Refreshed live schema snapshot for ${links[0].label || links[0].database || 'database'}.`, 'success');
                    renderArtifacts(session);
                }
            } catch (err) {
                host.toast?.(err?.message || 'Could not sync live database.', 'error');
            } finally {
                btn.disabled = false;
            }
        });
        buildActions.querySelector('#plan-fetch-sitemap')?.addEventListener('click', async (event) => {
            const btn = event.currentTarget;
            const wsId = session?.workspace?.id;
            if (!wsId) return;
            btn.disabled = true;
            btn.textContent = 'Exporting...';
            try {
                const res = await api(`/workflows/studio/plan-workspaces/${wsId}/folder/fetch-sitemap`, { method: 'POST' });
                host.toast?.(`Sitemap saved to planning/ (${res.page_count} pages, ${res.base_template_count} base templates).`, 'success');
            } catch (err) {
                host.toast?.(err?.message || 'Failed to export sitemap.', 'error');
            } finally {
                btn.disabled = false;
                btn.textContent = 'Export to planning/';
            }
        });
        buildActions.querySelector('#plan-clear-sitemap')?.addEventListener('click', async (event) => {
            const btn = event.currentTarget;
            const wsId = session?.workspace?.id;
            if (!wsId) return;
            const confirmed = await confirmPlanAction({
                title: 'Clear planning folder',
                message: 'Remove the exported sitemap and page stencils from this project planning/ folder?',
                confirmLabel: 'Clear planning/',
                danger: true,
            });
            if (!confirmed) return;
            btn.disabled = true;
            try {
                const res = await api(`/workflows/studio/plan-workspaces/${wsId}/folder/sitemap`, { method: 'DELETE' });
                host.toast?.(`Cleared ${res.removed_files || 0} planning files.`, 'success');
            } catch (err) {
                host.toast?.(err?.message || 'Failed to clear sitemap.', 'error');
            } finally {
                btn.disabled = false;
            }
        });
        buildActions.querySelector('#plan-import-tickets')?.addEventListener('click', async (event) => {
            const btn = event.currentTarget;
            const wsId = session?.workspace?.id;
            if (!wsId) return;
            btn.disabled = true;
            btn.textContent = 'Importing...';
            try {
                const res = await api(`/workflows/studio/plan-workspaces/${wsId}/folder/import-tickets`, { method: 'POST' });
                host.toast?.(`Imported ${res.imported?.length || 0} tickets (${res.skipped?.length || 0} already in Backlog).`, 'success');
            } catch (err) {
                host.toast?.(err?.message || 'Failed to import tickets.', 'error');
            } finally {
                btn.disabled = false;
                btn.textContent = 'Import tickets';
            }
        });
        if (!session.settingsMode) {
            (bar || root.querySelector('.plan-detail-header'))?.append(buildActions);
        }
        const planBuildBtn = document.getElementById('plan-build');
        if (planBuildBtn) planBuildBtn.onclick = () => { closePlanMenu(); build(session); };
        const baseTemplateBtn = document.getElementById('plan-base-template');
        if (baseTemplateBtn) {
            baseTemplateBtn.onclick = async () => {
                closePlanMenu();
                const wsId = session?.workspace?.id;
                if (!wsId) return;
                try {
                    const current = await api(`/workflows/studio/plan-workspaces/${wsId}/base-theme`);
                    const dlg = document.createElement('dialog');
                    dlg.className = 'plan-file-dialog plan-base-theme-dialog';
                    dlg.innerHTML = `<form method="dialog" class="plan-base-theme-form">
                        <h3>Base template &amp; theme</h3>
                        <label class="plan-base-theme-row">Primary color<input type="color" name="primary_color" value="${current.primary_color || '#7c3aed'}"></label>
                        <label class="plan-base-theme-row">Secondary color<input type="color" name="secondary_color" value="${current.secondary_color || '#2563eb'}"></label>
                        <label class="plan-base-theme-row">Input label style
                            <select name="input_label_style">
                                <option value="above"${current.input_label_style === 'above' ? ' selected' : ''}>Above field</option>
                                <option value="legend-in-border"${current.input_label_style === 'legend-in-border' ? ' selected' : ''}>Legend in border</option>
                                <option value="left-of-control"${current.input_label_style === 'left-of-control' ? ' selected' : ''}>Left of control</option>
                                <option value="placeholder"${current.input_label_style === 'placeholder' ? ' selected' : ''}>Placeholder</option>
                            </select>
                        </label>
                        <label class="plan-base-theme-check"><input type="checkbox" name="show_header"${current.show_header !== false ? ' checked' : ''}>Include site header</label>
                        <label class="plan-base-theme-check"><input type="checkbox" name="show_footer"${current.show_footer !== false ? ' checked' : ''}>Include site footer</label>
                        <div class="plan-confirm-actions">
                            <button type="button" class="header-button" data-cancel>Cancel</button>
                            <button type="submit" class="header-button primary">Save base template</button>
                        </div>
                    </form>`;
                    const closeDlg = () => { dlg.close(); dlg.remove(); };
                    dlg.addEventListener('cancel', (ev) => { ev.preventDefault(); closeDlg(); });
                    dlg.addEventListener('click', (ev) => { if (ev.target === dlg) closeDlg(); });
                    document.body.appendChild(dlg);
                    dlg.querySelector('[data-cancel]').onclick = closeDlg;
                    dlg.querySelector('form').onsubmit = async (ev) => {
                        ev.preventDefault();
                        const fd = new FormData(ev.currentTarget);
                        await api(`/workflows/studio/plan-workspaces/${wsId}/base-theme`, {
                            method: 'PUT',
                            body: {
                                primary_color: fd.get('primary_color'),
                                secondary_color: fd.get('secondary_color'),
                                input_label_style: fd.get('input_label_style'),
                                show_header: fd.get('show_header') === 'on',
                                show_footer: fd.get('show_footer') === 'on',
                            },
                        });
                        host.toast?.('Saved base template.', 'success');
                        closeDlg();
                    };
                    dlg.showModal();
                } catch (err) {
                    host.toast?.(err?.message || 'Could not load base template.', 'error');
                }
            };
        }
        const actionsToggle = document.getElementById('plan-actions-toggle');
        const actionsDropdown = document.getElementById('plan-actions-dropdown');
        if (actionsToggle && actionsDropdown) {
            actionsToggle.onclick = (e) => {
                e.stopPropagation();
                const open = actionsDropdown.classList.toggle('hidden') === false;
                actionsToggle.setAttribute('aria-expanded', String(open));
            };
            actionsDropdown.addEventListener('click', () => {
                actionsDropdown.classList.add('hidden');
                actionsToggle.setAttribute('aria-expanded', 'false');
            });
            document.addEventListener('click', (e) => {
                if (!e.target.closest('.plan-actions-wrap')) {
                    actionsDropdown.classList.add('hidden');
                    actionsToggle.setAttribute('aria-expanded', 'false');
                }
            }, { signal: shellSignal });
        }
        const wavesBtn = document.getElementById('plan-waves-run');
        if (wavesBtn) {
            wavesBtn.onclick = async () => {
                closePlanMenu();
                const wsId = session?.workspace?.id;
                if (!wsId) return;
                wavesBtn.disabled = true;
                try {
                    const existing = await api(`/workflows/studio/plan-workspaces/${wsId}/waves`);
                    if (!existing?.waves?.length || existing.status === 'completed') {
                        await api(`/workflows/studio/plan-workspaces/${wsId}/waves/plan`, { method: 'POST', body: { batch_size: 3 } });
                    }
                    const res = await api(`/workflows/studio/plan-workspaces/${wsId}/waves/execute`, { method: 'POST', body: { mode: 'live' } });
                    host.toast?.(`Waves: ${res.done_tickets || 0}/${res.total_tickets || 0} tickets dispatched (${res.total_waves || 0} waves).`);
                } catch (err) {
                    host.toast?.(err?.message || 'Could not run ticket waves.', 'error');
                } finally {
                    wavesBtn.disabled = false;
                }
            };
        }
        placePlanHeaderEnd();
        root.querySelector('#plan-provider').onchange = async (event) => {
            session.provider = event.target.value;
            session.model = '';
            rememberRoute(routeStore(), session.id, { provider: session.provider, model: '' });
            session.pending = 'Loading models...';
            session.error = '';
            root.querySelector('#plan-model').innerHTML = '<option value="">Select model</option>';
            controls(session);
            try { await loadModels(session); }
            catch (error) { session.error = error.message || 'Could not load models. Select the provider again to retry.'; }
            finally { session.pending = ''; controls(session); }
        };
        root.querySelector('#plan-model').onchange = (event) => {
            session.model = event.target.value;
            rememberRoute(routeStore(), session.id, { provider: session.provider, model: session.model });
            controls(session);
        };
        wireImageDrop(session, root.querySelector('.plan-conversation'), input);
        const attachBtn = root.querySelector('#plan-attach');
        const attachMenu = root.querySelector('#plan-attach-menu');
        const skillsStrip = root.querySelector('#plan-draft-skills');
        session.selectedSkills ||= [];
        const renderDraftSkills = () => {
            if (!skillsStrip) return;
            const list = session.selectedSkills || [];
            skillsStrip.hidden = !list.length;
            skillsStrip.innerHTML = list.map((sk) => `<span class="plan-skill-chip"><strong>${esc(sk.name || sk.id)}</strong><button type="button" data-remove-plan-skill="${esc(sk.id)}" aria-label="Remove ${esc(sk.name || sk.id)}">&times;</button></span>`).join('');
            skillsStrip.querySelectorAll('[data-remove-plan-skill]').forEach((btn) => {
                btn.onclick = () => {
                    session.selectedSkills = (session.selectedSkills || []).filter((s) => s.id !== btn.dataset.removePlanSkill);
                    renderDraftSkills();
                };
            });
        };
        renderDraftSkills();
        const closeAttachMenu = () => {
            attachMenu?.classList.add('hidden');
            attachBtn?.setAttribute('aria-expanded', 'false');
        };
        attachBtn.onclick = (ev) => {
            ev.stopPropagation();
            if (!attachMenu) { root.querySelector('#plan-attachment').click(); return; }
            const opening = attachMenu.classList.contains('hidden');
            attachMenu.classList.toggle('hidden', !opening);
            attachBtn.setAttribute('aria-expanded', String(opening));
            if (opening) setTimeout(() => attachMenu.querySelector('[role="menuitem"]')?.focus(), 0);
        };
        document.addEventListener('click', (ev) => {
            if (attachMenu && !attachMenu.classList.contains('hidden') && !ev.target.closest('#plan-attach-menu') && !ev.target.closest('#plan-attach')) {
                closeAttachMenu();
            }
        }, { signal: shellSignal });
        attachMenu?.addEventListener('keydown', (ev) => {
            if (ev.key === 'Escape') { ev.preventDefault(); closeAttachMenu(); attachBtn?.focus(); }
        });
        const openPlanSkillsModal = async () => {
            let skills = Array.isArray(host.skills) && host.skills.length ? host.skills : [];
            if (!skills.length) {
                try {
                    const data = await api('/skills');
                    skills = Array.isArray(data?.skills) ? data.skills : (Array.isArray(data) ? data : []);
                } catch { skills = []; }
            }
            let dialog = document.getElementById('plan-skills-dialog');
            if (!dialog) {
                dialog = document.createElement('dialog');
                dialog.id = 'plan-skills-dialog';
                dialog.className = 'skills-browser-dialog';
                dialog.setAttribute('aria-labelledby', 'plan-skills-title');
                dialog.innerHTML = `<header class="skills-browser-head"><div><h2 id="plan-skills-title">Choose skills</h2><p>Attach installed skills to your Plan message.</p></div><button type="button" class="dialog-close" data-plan-skills-close aria-label="Close skills">&times;</button></header>
                    <div class="skills-browser-tools"><label class="composer-skill-search"><input id="plan-skill-search" type="search" placeholder="Search skills" aria-label="Search installed skills"></label></div>
                    <div class="composer-skill-list skills-card-grid" id="plan-skill-list" role="group" aria-label="Installed skills"></div>
                    <footer class="visual-plan-footer skills-browser-footer"><span id="plan-skills-count" aria-live="polite">0 selected</span><button type="button" data-plan-skills-close>Cancel</button><button type="button" id="plan-skills-apply">Add</button></footer>`;
                document.body.append(dialog);
            }
            const pending = new Set((session.selectedSkills || []).map((s) => String(s.id)));
            const searchEl = dialog.querySelector('#plan-skill-search');
            const listEl = dialog.querySelector('#plan-skill-list');
            const countEl = dialog.querySelector('#plan-skills-count');
            const applyBtn = dialog.querySelector('#plan-skills-apply');
            const renderList = () => {
                const q = String(searchEl.value || '').trim().toLowerCase();
                const rows = skills.filter((s) => !q || `${s.name || ''} ${s.id || ''} ${s.description || ''}`.toLowerCase().includes(q));
                listEl.innerHTML = rows.length
                    ? rows.map((s) => {
                        const id = String(s.id || s.name || '');
                        const on = pending.has(id);
                        return `<button type="button" class="skill-card${on ? ' selected' : ''}" role="checkbox" aria-checked="${on}" data-plan-skill-id="${esc(id)}"><header><span class="skill-card-check" aria-hidden="true"></span><strong>${esc(s.name || id)}</strong></header><p>${esc(s.description || 'No description.')}</p></button>`;
                    }).join('')
                    : '<div class="model-menu-note">No matching skills.</div>';
                listEl.querySelectorAll('[data-plan-skill-id]').forEach((card) => {
                    card.onclick = () => {
                        const id = card.dataset.planSkillId;
                        if (pending.has(id)) pending.delete(id); else pending.add(id);
                        renderList();
                    };
                });
                countEl.textContent = `${pending.size} selected`;
                applyBtn.disabled = false;
            };
            searchEl.value = '';
            searchEl.oninput = renderList;
            dialog.onclick = (ev) => {
                if (ev.target === dialog || ev.target.closest('[data-plan-skills-close]')) dialog.close();
            };
            applyBtn.onclick = () => {
                session.selectedSkills = [...pending].map((id) => {
                    const found = skills.find((s) => String(s.id || s.name) === id);
                    return { id, name: found?.name || id };
                });
                renderDraftSkills();
                dialog.close();
                input.focus();
            };
            renderList();
            dialog.showModal();
            searchEl.focus();
        };
        const openPlanVisualStudio = () => {
            const dialog = document.getElementById('visual-plan-dialog');
            if (!dialog) {
                host.toast?.('Art Studio dialog is unavailable on this page.', 'error');
                return;
            }
            const onAttachPlanFile = async (file) => {
                await upload(session, [file]);
            };
            if (!dialog.__visualPlanEditor) {
                dialog.__visualPlanEditor = createVisualPlanEditor(dialog, {
                    toast: (msg, level) => host.toast?.(msg, level),
                    onAttach: onAttachPlanFile,
                });
            }
            dialog.__visualPlanEditor.open({ onAttach: onAttachPlanFile });
        };
        attachMenu?.querySelectorAll('[data-plan-attach-action]').forEach((itemBtn) => {
            itemBtn.onclick = () => {
                const action = itemBtn.dataset.planAttachAction;
                closeAttachMenu();
                if (action === 'files') root.querySelector('#plan-attachment').click();
                else if (action === 'skills') openPlanSkillsModal();
                else if (action === 'visual') openPlanVisualStudio();
            };
        });
        root.querySelector('#plan-attachment').onchange = (event) => {
            const files = [...event.target.files];
            event.target.value = '';
            if (files.length && root.querySelector('[data-canvas-workspace]:not([data-show-project-panels])')) {
                root.querySelector('[data-project-panels]')?.click();
            }
            upload(session, files);
        };
        planBar().querySelectorAll('[data-plan-tab]').forEach((button) => {
            button.onclick = () => {
                session.tab = button.dataset.planTab;
                session.viewedAsset = null;
                planBar().querySelectorAll('[data-plan-tab]').forEach((tab) => tab.setAttribute('aria-pressed', String(tab === button)));
                button.scrollIntoView({ block: 'nearest', inline: 'nearest' });
                renderArtifacts(session);
            };
        });
        refresh(session);
    }

    function syncRebuildButton(session) {
        const rebuild = document.getElementById('plan-rebuild-sitemap');
        const rescan = document.getElementById('plan-rescan-images');
        const rescanning = Boolean(session.rescanningImages);
        const rebuilding = Boolean(session.rebuildingInterfaces);
        const disabled = blocked(session) || rebuilding || rescanning || !modelAvailable(session);
        if (rebuild) {
            rebuild.textContent = rebuilding ? 'Rebuilding sitemap…' : 'Rebuild sitemap';
            rebuild.disabled = disabled;
        }
        if (rescan) {
            rescan.textContent = rescanning ? 'Rescanning images…' : 'Rescan images';
            rescan.disabled = disabled;
        }
    }

    function controls(session) {
        if (!current(session)) return;
        if (session.loaded) saveDraft(session);
        if (!Object.keys(session.inlineDrafts || {}).length && !erdIsDirty(session)) session.planSaveWarning = '';
        const busy = blocked(session);
        root.querySelector('#plan-send').disabled = busy || !modelAvailable(session) || !session.draft.trim();
        const buildButton = document.getElementById('plan-build');
        syncRebuildButton(session);
        if (buildButton) buildButton.disabled = busy || !modelAvailable(session);
        const resetZoom = root.querySelector('[data-iface="reset-zoom"]');
        if (resetZoom) resetZoom.disabled = busy;
        root.querySelector('#plan-model').disabled = busy;
        root.querySelector('#plan-provider').disabled = busy;
        root.querySelector('#plan-attach').disabled = busy;
        root.querySelectorAll('#plan-chat-header button').forEach((button) => {
            if (button.id === 'plan-chat-toggle' || button.hasAttribute('data-story-panel')) { button.disabled = false; return; }
            if (button.dataset.chatSwitch !== undefined || button.id === 'plan-chat-switch') button.disabled = busy;
            else button.disabled = busy || button.dataset.staticDisabled === 'true';
        });
        root.querySelector('#plan-chat-toggle')?.classList.toggle('has-alert', Boolean(session.error || session.planSaveWarning));
        renderOperationStatus(session);
    }

    // Errors, outcomes and the ticket jump are shown in the status line above the composer,
    // so a failed send, rebuild, upload or ticket build is never only a dot on the chat toggle.
    function renderOperationStatus(session) {
        const status = root.querySelector('#plan-operation-status');
        if (!status) return;
        status.replaceChildren();
        if (session.error || session.planSaveWarning) {
            const banner = document.createElement('div');
            banner.className = 'plan-error-banner';
            banner.setAttribute('role', 'alert');
            const error = document.createElement('p');
            error.className = 'plan-error';
            error.textContent = session.error || session.planSaveWarning;
            banner.append(error);
            if (session.error && session.loaded && session.errorSource !== 'load') {
                const dismiss = document.createElement('button');
                dismiss.type = 'button';
                dismiss.className = 'plan-error-dismiss';
                dismiss.setAttribute('aria-label', 'Dismiss error');
                dismiss.textContent = '×';
                dismiss.onclick = () => {
                    session.error = '';
                    session.errorSource = '';
                    controls(session);
                };
                banner.append(dismiss);
            }
            status.append(banner);
        }
        const working = ['running', 'pending', 'processing'].includes(session.conversation?.status) ? 'Assistant is working...' : '';
        const note = session.pollError || (!session.loaded && !session.error ? 'Loading conversation...' : '') || session.outcome || (session.streamText == null ? working : '');
        if (note) {
            const text = document.createElement('p');
            text.textContent = String(note);
            status.append(text);
        }
        const latestBuild = Array.from(root.querySelectorAll('#plan-messages .plan-build-results')).at(-1);
        const firstTicket = latestBuild?.querySelector('[data-plan-ticket]');
        if (firstTicket && !session.pending) {
            const jump = document.createElement('button');
            jump.type = 'button';
            jump.className = 'plan-ticket-jump';
            jump.textContent = 'View generated tickets';
            jump.onclick = () => {
                firstTicket.focus({ preventScroll: true });
                firstTicket.scrollIntoView({ block: 'center', inline: 'nearest' });
            };
            status.append(jump);
        }
        if (!session.pending && (!session.loaded || session.errorSource === 'load')) {
            const retry = document.createElement('button');
            retry.type = 'button';
            retry.className = 'plan-status-retry';
            retry.textContent = 'Refresh conversation';
            retry.onclick = () => load(session);
            status.append(retry);
        }
    }

    function refresh(session) {
        if (!current(session)) return;
        const log = root.querySelector('#plan-messages');
        const nearBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 64;
        let compactedShown = false;
        renderChatHeader(session);
        log.innerHTML = (session.conversation.messages || []).map((message) => {
            const isAssistant = message.role === 'assistant';
            const assistantIdentity = window.DecisionsAssistantIdentity?.html() || '<span class="assistant-avatar-fallback" aria-hidden="true"></span>';
            const author = isAssistant
                ? `<strong class="plan-message-author"><span class="plan-message-avatar" data-assistant-identity>${assistantIdentity}</span><span data-assistant-name>${esc(window.DecisionsAssistantIdentity?.name() || 'Assistant')}</span></strong>`
                : `<strong>${esc(message.role === 'user' ? 'You' : message.role)}</strong>`;
            const images = (message.attachment_ids || []).map((id) => sessionAssets(session).find((asset) => String(asset.id) === String(id))).filter(isImageAsset);
            const thumbs = images.length ? `<div class="plan-message-images">${images.map((asset) => {
                const url = safeUrl(asset.url);
                return url ? `<figure class="plan-message-image"><img src="${esc(url)}" alt="${esc(asset.name)}" loading="lazy"><figcaption>${esc(imageLabel(asset))}</figcaption></figure>` : '';
            }).join('')}</div>` : '';
            const divider = message.compacted && !compactedShown ? (compactedShown = true, '<p class="plan-compacted-note">Earlier turns are summarised for the assistant (compacted). They stay visible here.</p>') : '';
            return `${divider}<article class="plan-message${message.role === 'user' ? ' plan-message-user' : ''}${message.compacted ? ' plan-message-compacted' : ''}">${author}<div class="plan-message-content">${esc(message.role === 'user' ? withoutBoardOutline(message.content) : message.content)}</div>${thumbs}${(message.artifacts || []).map((id) => {
            const item = (session.workspace.items || []).find((item) => String(item.id) === String(id));
            return item ? `<button type="button" data-message-artifact="${esc(item.id)}">${esc(item.title)}</button>` : '';
        }).join('')}${isAssistant ? toolCardsHtml(message, session.workspace.items, esc, session.dismissedCards || new Set()) : ''}${isAssistant && message.memory_used ? `<p class="plan-memory-hint">Used ${esc(message.memory_used)} note${message.memory_used === 1 ? '' : 's'} from earlier chats</p>` : ''}${isAssistant ? buildResultsHtml(message.build_result, esc, { boardKey: session.workspace.board_key }) : ''}</article>`;
        }).join('');
        if (session.optimisticUserText) {
            const lastMsg = (session.conversation.messages || []).at(-1);
            const alreadySaved = lastMsg && lastMsg.role === 'user'
                && withoutBoardOutline(lastMsg.content).trim() === session.optimisticUserText.trim();
            if (!alreadySaved) {
                log.insertAdjacentHTML(
                    'beforeend',
                    `<article class="plan-message plan-message-user" data-plan-optimistic-user><strong>You</strong><div class="plan-message-content">${esc(session.optimisticUserText)}</div></article>`,
                );
            }
        }
        wireToolCards(session, log);
        const messageCount = (session.conversation.messages || []).length;
        if (session.pending && session.chatCollapsed) setChatCollapsed(session, false);
        // Chat starts open; it collapses only when the person hides it (remembered per browser).
        if (session.chatCollapsed && messageCount > (session.chatSeenCount ?? messageCount)) root.querySelector('#plan-chat-toggle')?.classList.add('has-activity');
        session.chatSeenCount = messageCount;
        if (host.openPlanTicket) log.querySelectorAll('[data-plan-ticket]').forEach((link) => {
            link.onclick = async (event) => {
                if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
                event.preventDefault();
                if (link.getAttribute('aria-busy') === 'true') return;
                const status = document.createElement('span');
                status.className = 'plan-task-link-status';
                status.setAttribute('role', 'status');
                link.parentElement.querySelector('.plan-task-link-status')?.remove();
                link.after(status);
                status.textContent = 'Opening task...';
                status.scrollIntoView({ block: 'nearest' });
                link.setAttribute('aria-busy', 'true');
                try {
                    await host.openPlanTicket(session.workspace.board_key, Number(link.dataset.planTicket));
                    status.remove();
                } catch (error) {
                    status.setAttribute('role', 'alert');
                    status.textContent = error.message || 'Could not open this task. Try again.';
                    if (status.isConnected) status.scrollIntoView({ block: 'nearest' });
                } finally { link.removeAttribute('aria-busy'); }
            };
        });
        log.querySelectorAll('[data-message-artifact]').forEach((button) => {
            button.onclick = () => {
                const item = session.workspace.items.find((item) => String(item.id) === button.dataset.messageArtifact);
                const tab = Object.keys(TABS).find((tab) => TABS[tab].types.includes(item.item_type));
                if (!tab) return;
                session.selection[tab] = item.id;
                planBar().querySelector(`[data-plan-tab="${tab}"]`).click();
            };
        });
        const drafts = root.querySelector('#plan-draft-assets');
        drafts.innerHTML = session.attachments.map((asset) => `<span class="context-chip">${isImageAsset(asset) && safeUrl(asset.url) ? `<img class="context-chip-preview" src="${esc(safeUrl(asset.url))}" alt="">` : ''}<span title="${esc(asset.name)}">${esc(isImageAsset(asset) ? `${imageLabel(asset)} · ${asset.name}` : asset.name)}</span><button type="button" data-remove-asset="${esc(asset.id)}" aria-label="Remove ${esc(asset.name)}">Remove</button></span>`).join('');
        drafts.querySelectorAll('[data-remove-asset]').forEach((button) => {
            button.disabled = Boolean(session.pending);
            button.onclick = () => { if (session.pending) return; session.attachments = session.attachments.filter((asset) => String(asset.id) !== button.dataset.removeAsset); refresh(session); };
        });
        paintStudioContext(session);
        controls(session);
        renderArtifacts(session);
        // Status/composer height can change during a turn. Follow only after
        // those layout changes, and preserve position when reading older text.
        if (session.streamText != null) mountStreamBubble(session, log, nearBottom);
        if (nearBottom) log.scrollTop = log.scrollHeight;
    }

    function followSubmittedTurn(session) {
        if (!current(session)) return;
        const log = root.querySelector('#plan-messages');
        log.scrollTop = log.scrollHeight;
    }

    function streamMarkdown(text) {
        try {
            return markdownToEditableHtml(text).html || esc(text);
        } catch {
            return esc(text);
        }
    }

    function findStreamBubble(log) {
        return log.querySelector('[data-plan-stream], [data-plan-thinking], .plan-thinking, .plan-message-thinking');
    }

    function atMessageBottom(log) {
        return Boolean(log) && log.scrollHeight - log.scrollTop - log.clientHeight < 64;
    }

    function mountStreamBubble(session, log, nearBottom) {
        if (!log) return null;
        let article = findStreamBubble(log);
        if (!article) {
            const assistantIdentity = window.DecisionsAssistantIdentity?.html() || '<span class="assistant-avatar-fallback" aria-hidden="true"></span>';
            const name = esc(window.DecisionsAssistantIdentity?.name() || 'Assistant');
            article = document.createElement('article');
            article.className = 'plan-message plan-message-stream';
            article.dataset.planStream = '1';
            article.innerHTML = `<strong class="plan-message-author"><span class="plan-message-avatar" data-assistant-identity>${assistantIdentity}</span><span data-assistant-name>${name}</span></strong><div class="plan-message-content" data-plan-stream-content></div>`;
            log.append(article);
        } else {
            article.dataset.planStream = '1';
            if (!article.querySelector('[data-plan-stream-content], .plan-message-content')) {
                const content = document.createElement('div');
                content.className = 'plan-message-content';
                content.dataset.planStreamContent = '1';
                article.append(content);
            }
        }
        paintStream(session, article, nearBottom);
        return article;
    }

    function paintStream(session, article, nearBottom) {
        const log = root.querySelector('#plan-messages');
        const content = article.querySelector('[data-plan-stream-content], .plan-message-content') || article;
        const text = session.streamText || '';
        const stage = session.streamStage;
        const previews = session.streamPreviews || [];
        let html = text
            ? streamMarkdown(text)
            : `<span class="plan-stream-waiting">${esc(stage?.label || 'Thinking')}</span>`;
        if ((text && stage && (stage.stage === 'streaming_edits' || stage.stage === 'validating')) || previews.length) {
            const label = esc(stage?.label || 'Updating artifacts...');
            const chips = previews.map((p) => {
                const name = esc(p.title || p.item_type || 'Artifact');
                const badge = p.is_patch ? 'patch' : (p.id ? 'update' : 'new');
                return `<span class="plan-stream-preview-chip" data-plan-stream-preview-chip>${name}<em>${badge}</em></span>`;
            }).join('');
            html += `<div class="plan-stream-stage" data-plan-stream-stage><span class="plan-stream-stage-label">${label}</span>${chips ? `<div class="plan-stream-preview-chips">${chips}</div>` : ''}</div>`;
        }
        content.innerHTML = html;
        if (nearBottom ?? atMessageBottom(log)) log.scrollTop = log.scrollHeight;
    }

    function scheduleStreamPaint(session) {
        if (session.streamPaint) return;
        session.streamPaint = setTimeout(() => {
            session.streamPaint = 0;
            if (!current(session) || session.streamText == null) return;
            const log = root.querySelector('#plan-messages');
            const article = mountStreamBubble(session, log);
            if (article) paintStream(session, article);
        }, 40);
    }

    function stopStreamPaint(session) {
        if (session.streamPaint) {
            clearTimeout(session.streamPaint);
            session.streamPaint = 0;
        }
        session.streamText = null;
        session.streamStage = null;
        session.streamPreviews = [];
    }

    async function readSseEvents(response, onEvent) {
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        while (true) {
            const { value, done } = await reader.read();
            buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
            const parts = buffer.split('\n\n');
            buffer = done ? '' : parts.pop();
            for (const block of parts) {
                let event = 'message';
                const data = [];
                for (const line of block.split('\n')) {
                    if (line.startsWith('event:')) event = line.slice(6).trim();
                    else if (line.startsWith('data:')) data.push(line.slice(5).trimStart());
                }
                if (data.length) await onEvent(event, data.join('\n'));
            }
            if (done) break;
        }
    }

    async function postPlanMessage(session, body) {
        const headers = { 'Content-Type': 'application/json', Accept: 'text/event-stream' };
        const token = document.querySelector('meta[name="decisionsai-internal-api-token"]')?.content || '';
        if (token) headers['X-DecisionsAI-Internal-Token'] = token;
        const response = await fetch(`/api${path(session, '/messages/stream')}`, {
            method: 'POST',
            headers,
            body: JSON.stringify(body),
        });
        const type = response.headers.get('content-type') || '';
        if (response.ok && type.includes('text/event-stream') && response.body) {
            let conversation = null;
            let streamError = '';
            session.streamStage = null;
            session.streamPreviews = [];
            // Suppress redundant 1.5s polling while the SSE stream is actively delivering events.
            session.polling?.stop?.();
            await readSseEvents(response, async (event, raw) => {
                let payload = {};
                try { payload = raw ? JSON.parse(raw) : {}; } catch { payload = { detail: raw }; }
                if (event === 'delta' && payload.text) {
                    session.streamText = (session.streamText || '') + payload.text;
                    scheduleStreamPaint(session);
                } else if (event === 'stage' && payload.stage) {
                    session.streamStage = payload;
                    scheduleStreamPaint(session);
                } else if (event === 'edit_preview') {
                    session.streamPreviews = [...(session.streamPreviews || []), payload];
                    const targetTitle = payload.title || payload.item_type || 'artifact';
                    session.streamStage = { stage: 'streaming_edits', label: `Updating ${targetTitle}...` };
                    scheduleStreamPaint(session);
                } else if (event === 'done') {
                    conversation = payload;
                    session.conversation = payload;
                    // Reload artifacts as soon as `done` arrives. Do not wait for the
                    // SSE stream to close — a hung reader would otherwise leave the
                    // open document on stale text after the server has already saved.
                    // Do not await here: a slow workspace GET must not stall the reader.
                    session._completedTurn = applyCompletedTurn(session);
                } else if (event === 'error') {
                    streamError = payload.detail || 'Message failed. Your draft is preserved.';
                }
            });
            stopStreamPaint(session);
            if (streamError) throw new Error(typeof streamError === 'string' ? streamError : 'Message failed. Your draft is preserved.');
            if (!conversation) throw new Error('Message failed. Your draft is preserved.');
            return conversation;
        }
        if (response.status === 404 || response.status === 405 || !type.includes('text/event-stream')) {
            return api(path(session, '/messages'), { method: 'POST', body });
        }
        const text = await response.text();
        let data = {};
        try { data = text ? JSON.parse(text) : {}; } catch { data = { detail: text }; }
        throw new Error(data.detail || data.error || `Request failed (${response.status})`);
    }

    async function renderDiagram(target, content) {
        try {
            if (!mermaidReady) mermaidReady = (async () => {
                if (!window.mermaid) await new Promise((resolve, reject) => {
                    const script = document.createElement('script');
                    script.src = '/static/vendor/mermaid/mermaid.min.js';
                    script.onload = resolve;
                    script.onerror = () => { script.remove(); reject(new Error('Could not load diagram renderer.')); };
                    document.head.append(script);
                });
                window.mermaid.initialize({ startOnLoad: false, securityLevel: 'strict', theme: 'dark' });
            })().catch((error) => { mermaidReady = null; throw error; });
            await mermaidReady;
            if (!target.isConnected) return;
            const result = await window.mermaid.render(`plan-diagram-${++diagramId}`, content);
            if (target.isConnected) target.innerHTML = result.svg;
        } catch (error) {
            if (target.isConnected) target.textContent = error.message || 'Could not render diagram.';
        }
    }


    function openConnectedPage(session, item, screen, preview) {
        if (!screen) return;
        session.sitemapPositions ||= {};
        session.sitemapPositions[item.id] = { left: preview?.scrollLeft || 0, top: preview?.scrollTop || 0 };
        session.sitemap = false;
        session.pages[item.id] = screen.id;
        session.pageLayers ||= {};
        session.pageLayers[item.id] = 'preview';
        renderArtifacts(session);
    }

    function appendPageCapture(target, shot) {
        if (shot?.image) {
            const img = document.createElement('img');
            img.className = 'plan-sitemap-shot';
            img.alt = '';
            img.decoding = 'async';
            img.src = shot.image;
            target.append(img);
            return;
        }
        const blank = document.createElement('span');
        blank.className = 'plan-sitemap-shot plan-sitemap-shot-missing';
        blank.setAttribute('aria-hidden', 'true');
        if (shot?.reason) blank.title = shot.reason;
        target.append(blank);
    }

    function appendPageStencil(target, screen) {
        const stencil = document.createElement('span');
        stencil.className = 'plan-sitemap-stencil';
        stencil.setAttribute('aria-hidden', 'true');
        const flatten = [];
        const walk = (node, depth = 0) => {
            for (const child of node?.children || []) {
                if (flatten.length >= 12) return;
                flatten.push({ type: child.type || 'text', depth });
                if (depth < 3) walk(child, depth + 1);
            }
        };
        walk(screen);
        if (!flatten.length) flatten.push({ type: 'text', depth: 0 }, { type: 'text', depth: 0 }, { type: 'button', depth: 0 });
        for (const block of flatten) {
            const mark = document.createElement('i');
            mark.dataset.type = block.type;
            mark.dataset.depth = String(block.depth);
            stencil.append(mark);
        }
        target.append(stencil);
    }

    const OPEN_MARK = '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="5.25" fill="none" stroke="currentColor" stroke-width="1.5"/></svg>';
    const LOCK_MARK = '<svg viewBox="0 0 16 16" aria-hidden="true"><rect x="3.25" y="7" width="9.5" height="6.25" rx="1.2" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M5.5 7V5.1a2.5 2.5 0 0 1 5 0V7" fill="none" stroke="currentColor" stroke-width="1.5"/></svg>';

    function appendAccessMark(target, access) {
        const mark = document.createElement('span');
        mark.className = 'plan-sitemap-access';
        const open = access === 'public';
        mark.dataset.open = open ? 'true' : 'false';
        mark.title = open ? 'Open' : 'Needs a login';
        mark.innerHTML = open ? OPEN_MARK : LOCK_MARK;
        target.append(mark);
    }

    function appendSitemapCard(parent, node, shot, access, quiet, decorate = null) {
        const el = document.createElement('div');
        el.className = quiet ? 'plan-sitemap-node plan-sitemap-node-quiet' : 'plan-sitemap-node';
        el.dataset.kind = node.kind || 'page';
        el.dataset.status = node.status || '';
        el.dataset.changeState = node.changeState || 'unchanged';
        el.dataset.access = access;
        appendAccessMark(el, access);
        if (!quiet) {
            if (shot) appendPageCapture(el, shot);
            else appendPageStencil(el, null);
        }
        const name = document.createElement('strong');
        name.textContent = node.label;
        const meta = document.createElement('small');
        meta.textContent = node.route;
        el.append(name, meta);
        decorate?.(el, node);
        parent.append(el);
    }

    function renderAccessGroups(preview, layout, captures, decorate = null) {
        const wrap = document.createElement('div');
        wrap.className = 'plan-sitemap-wrap plan-sitemap-groups';
        const buckets = new Map(SITEMAP_ACCESS_GROUPS.map(group => [group.id, []]));
        for (const node of layout.nodes) {
            const shot = captures.pages[node.id] || null;
            const access = pageAccessGroup(node, shot);
            (buckets.get(access) || buckets.get('public')).push({ node, shot, access });
        }
        for (const group of SITEMAP_ACCESS_GROUPS) {
            const rows = buckets.get(group.id) || [];
            const section = document.createElement('section');
            section.className = 'plan-sitemap-group';
            section.dataset.access = group.id;
            const heading = document.createElement('h3');
            heading.textContent = group.label;
            section.append(heading);
            const cards = document.createElement('div');
            cards.className = 'plan-sitemap-cards';
            const quiet = document.createElement('div');
            quiet.className = 'plan-sitemap-quiet';
            const keepLarge = new Set(['/', '/catalogue', '/register', '/activate', '/forgot-password', '/reset-password', '/change-password', '/change-email']);
            const ordered = rows.slice().sort((a, b) => a.node.label.localeCompare(b.node.label) || a.node.route.localeCompare(b.node.route));
            for (const row of ordered) {
                const hidden = Boolean(row.shot?.notFound) && !keepLarge.has(row.node.route);
                appendSitemapCard(hidden ? quiet : cards, row.node, row.shot, row.access, hidden, hidden ? null : decorate);
            }
            if (cards.childNodes.length) section.append(cards);
            if (quiet.childNodes.length) {
                const note = document.createElement('p');
                note.className = 'plan-sitemap-quiet-label';
                note.textContent = 'These routes open the site\u2019s not-found page.';
                section.append(note, quiet);
            }
            wrap.append(section);
        }
        preview.append(wrap);
    }

    function renderProjectSitemap(preview, session, screens, item) {
        const model = session.workspace?.sitemap || {
            coverage: 'missing',
            note: 'Sitemap cache is not available in this session yet. It is built from HTML templates, views, and URL maps, not from React routes.',
            nodes: [],
            edges: [],
            scaffolding: [],
        };
        const layout = layoutConnectedSitemap(model, screens);
        const captures = pageCaptureFor(session.workspace);
        const byScreen = new Map(screens.map(screen => [String(screen.id), screen]));
        const decorate = (el, node) => decorateScreenNode(session, item, el, byScreen.get(node.screenId));
        if (captures) {
            renderAccessGroups(preview, layout, captures, decorate);
            return;
        }
        const wrap = document.createElement('div');
        wrap.className = 'plan-sitemap-wrap';
        if (layout.scaffolding.length) {
            const layer = document.createElement('div');
            layer.className = 'plan-sitemap-scaffolding';
            const title = document.createElement('span');
            title.textContent = 'Scaffolding';
            layer.append(title);
            for (const entry of layout.scaffolding) {
                const chip = document.createElement('span');
                chip.className = 'plan-sitemap-scaffold';
                chip.textContent = entry.label;
                layer.append(chip);
            }
            wrap.append(layer);
        }
        if (!layout.nodes.length) {
            const empty = document.createElement('div');
            empty.className = 'plan-canvas-empty';
            const strong = document.createElement('p');
            const bold = document.createElement('strong');
            bold.textContent = 'No HTML pages in the sitemap';
            strong.append(bold);
            const hint = document.createElement('p');
            hint.className = 'plan-empty-hint';
            hint.textContent = layout.note || 'No HTML templates, views, or URL maps were found. React routes are not used.';
            empty.append(strong, hint);
            wrap.append(empty);
            preview.append(wrap);
            return;
        }
        const canvas = document.createElement('div');
        canvas.className = 'plan-sitemap';
        canvas.setAttribute('role', 'group');
        canvas.setAttribute('aria-label', 'Sitemap');
        canvas.style.width = `${layout.width}px`;
        canvas.style.height = `${layout.height}px`;
        const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        svg.setAttribute('width', String(layout.width));
        svg.setAttribute('height', String(layout.height));
        svg.setAttribute('aria-hidden', 'true');
        const defs = document.createElementNS('http://www.w3.org/2000/svg', 'defs');
        const marker = document.createElementNS('http://www.w3.org/2000/svg', 'marker');
        marker.setAttribute('id', `plan-sitemap-arrow-${item.id}`);
        marker.setAttribute('markerWidth', '8');
        marker.setAttribute('markerHeight', '8');
        marker.setAttribute('refX', '7');
        marker.setAttribute('refY', '4');
        marker.setAttribute('orient', 'auto');
        const arrow = document.createElementNS('http://www.w3.org/2000/svg', 'path');
        arrow.setAttribute('d', 'M0,0 L8,4 L0,8 z');
        arrow.setAttribute('class', 'plan-sitemap-arrow');
        marker.append(arrow);
        defs.append(marker);
        svg.append(defs);
        for (const edge of layout.edges) {
            const line = document.createElementNS('http://www.w3.org/2000/svg', 'line');
            line.setAttribute('x1', String(edge.x1));
            line.setAttribute('y1', String(edge.y1));
            line.setAttribute('x2', String(edge.x2));
            line.setAttribute('y2', String(edge.y2));
            line.setAttribute('data-kind', edge.kind);
            line.setAttribute('class', `plan-sitemap-edge plan-sitemap-edge-${edge.kind}`);
            line.setAttribute('marker-end', `url(#plan-sitemap-arrow-${item.id})`);
            svg.append(line);
        }
        canvas.append(svg);
        const byId = new Map(screens.map(screen => [String(screen.id), screen]));
        for (const node of layout.nodes) {
            const el = document.createElement('div');
            el.className = 'plan-sitemap-node';
            el.dataset.kind = node.kind;
            el.dataset.status = node.status;
            el.dataset.changeState = node.changeState || 'unchanged';
            el.style.left = `${node.x}px`;
            el.style.top = `${node.y}px`;
            const name = document.createElement('strong');
            name.textContent = node.label;
            appendPageStencil(el, byId.get(node.screenId));
            const meta = document.createElement('small');
            meta.textContent = node.route;
            el.append(name, meta);
            decorate(el, node);
            canvas.append(el);
        }
        wrap.append(canvas);
        const legend = document.createElement('div');
        legend.className = 'plan-sitemap-legend';
        for (const kind of ['parent', 'navigation', 'journey', 'auth', 'redirect', 'success', 'failure']) {
            if (!layout.edges.some(edge => edge.kind === kind)) continue;
            const chip = document.createElement('span');
            chip.dataset.kind = kind;
            chip.textContent = kind;
            legend.append(chip);
        }
        if (legend.childNodes.length) wrap.append(legend);
        if (layout.unmappedCount) {
            const note = document.createElement('p');
            note.className = 'plan-sitemap-coverage';
            note.textContent = `${layout.nodes.length} pages. ${layout.unmappedCount} discovered routes are on the sitemap with no page stencil yet.`;
            wrap.append(note);
        }
        preview.append(wrap);
        const saved = session.sitemapPositions?.[item.id];
        if (saved) requestAnimationFrame(() => { preview.scrollLeft = saved.left; preview.scrollTop = saved.top; });
    }

    // ---- Interfaces node metadata (N6): shapes, images, notes, links in the item's trailing sidecar line -----
    const sessionAssets = (session) => [...new Map([...(session.conversation.attachments || []), ...session.attachments].map((asset) => [String(asset.id), asset])).values()];
    function wireTargets(session) {
        const out = [];
        for (const it of (session.workspace.items || []).filter((row) => TABS.wireframes.types.includes(row.item_type) && row.content_format === 'wire')) {
            let screens = [];
            try { screens = parseWireframe(it.content).screens || []; } catch { screens = []; }
            for (const screen of screens) if (screen.attrs?.id && !out.some((t) => t.id === screen.attrs.id)) out.push({ id: screen.attrs.id, label: screen.label || screen.attrs.id, itemId: it.id, screenId: screen.id });
        }
        return out;
    }
    function nodeCtx(session, item) {
        return {
            format: item.content_format,
            item: () => item,
            toast: (message, type) => host.toast?.(message, type),
            asset: (id) => sessionAssets(session).find((asset) => String(asset.id) === String(id) && /^image\//i.test(asset.mime_type || '') && safeUrl(asset.url)) || null,
            assetUrl: (id) => safeUrl(sessionAssets(session).find((asset) => String(asset.id) === String(id))?.url) || '',
            viewAsset: (id) => { closeNodePopover(); session.viewedAsset = String(id); renderArtifacts(session); },
            targets: () => wireTargets(session),
            follow: (id) => {
                const target = wireTargets(session).find((t) => t.id === id);
                if (!target) return;
                closeNodePopover();
                session.viewedAsset = null;
                session.sitemap = false;
                session.selection.wireframes = target.itemId;
                session.pages ||= {}; session.pages[target.itemId] = target.screenId;
                session.pageLayers ||= {}; session.pageLayers[target.itemId] = 'preview';
                renderArtifacts(session);
            },
            upload: async (file) => {
                const body = new FormData();
                body.append('file', file);
                const asset = await api(path(session, '/attachments'), { method: 'POST', body });
                session.conversation.attachments = [...(session.conversation.attachments || []), asset];
                return asset;
            },
            save: async (content) => {
                const before = item.content || '';
                const updated = await api(`/workflows/studio/plan-items/${encodeURIComponent(item.id)}`, { method: 'PATCH', body: { content, expected_revision: revisionOf(item) } });
                Object.assign(item, updated);
                recordIfaceEdit(session, item, before);
                if (!updated?.validation_warnings) delete item.validation_warnings;
                session.flowWarnings ||= {};
                session.flowWarnings[item.id] = updated?.validation_warnings || [];
                renderArtifacts(session);
                return updated;
            },
            reloadLatest: (mine) => reloadLatest(session, item, mine),
        };
    }
    const screenNode = (screen) => ({ key: screen.attrs?.id || null, screenLine: screen.attrs?.id ? null : screen.line, label: screen.label || screen.attrs?.id || 'Page' });
    function decorateScreenNode(session, item, el, screen) {
        if (!screen) return;
        const ctx = nodeCtx(session, item);
        const meta = screen.attrs?.id ? readSidecar(item.content, 'wire').nodes[screen.attrs.id] : null;
        decorateNode(el, meta, ctx);
        el.append(nodeButton(screen.label || 'Page', (opener) => openNodePopover(opener, screenNode(screen), ctx), 'plan-node-open-card'));
    }
    function nodeNotices(session, item, panel, preview) {
        const warnings = [...(session.flowWarnings?.[item.id] || [])];
        const bad = ['wire', 'mermaid'].includes(item.content_format) ? readSidecar(item.content, item.content_format).error : '';
        if (bad) warnings.unshift(`Node metadata was ignored: ${bad}`);
        if (warnings.length) panel.insertBefore(warningsNotice(warnings, () => { if (session.flowWarnings) session.flowWarnings[item.id] = []; }), preview);
    }

    function rememberDocContents(session) {
        const map = new Map();
        for (const row of session.workspace?.items || []) {
            if (row?.id != null) map.set(String(row.id), row.content || '');
        }
        session._docContents = map;
    }
    function rememberDocContent(session, item) {
        if (item?.id == null) return;
        session._docContents ||= new Map();
        session._docContents.set(String(item.id), item.content || '');
    }
    function documentDraft(session, item) {
        if (!item) return null;
        return session.inlineDrafts?.[item.id] ?? session.inlineDrafts?.[String(item.id)] ?? null;
    }
    function takeDocEditAnim(session, item) {
        if (session.tab !== 'requirements' || !item) return null;
        const previous = session._docContents?.get(String(item.id));
        const next = item.content || '';
        if (previous == null || previous === next) return null;
        const stored = documentDraft(session, item);
        const draft = stored?.draft;
        // Skip only when the person has real unsaved edits on the same revision.
        // A leftover draft based on an older revision must not hide an applied agent edit
        // (and must not remount the editor on that stale text).
        if (draft != null && draft !== previous && draft !== next) {
            const base = stored.baseRevision;
            const currentRev = revisionOf(item);
            if (base == null || currentRev == null || Number(base) === Number(currentRev)) return null;
        }
        if (session.inlineDrafts) {
            delete session.inlineDrafts[item.id];
            delete session.inlineDrafts[String(item.id)];
        }
        return { oldText: previous, newText: next };
    }
    function renderArtifacts(session) {
        if (!current(session)) return;
        const itemForAnim = session.tab === 'requirements' ? selected(session) : null;
        const pendingDocAnim = takeDocEditAnim(session, itemForAnim);
        // A later refresh (send finally + monitor, chat title, etc.) must not remount
        // #plan-preview and kill an in-flight agent-edit animation of the same text.
        if (!pendingDocAnim && session._docAnimPlaying
            && itemForAnim && String(session._docAnimPlaying.id) === String(itemForAnim.id)
            && (itemForAnim.content || '') === session._docAnimPlaying.newText) {
            rememberDocContents(session);
            return;
        }
        session.docAnimGen = (session.docAnimGen || 0) + 1;
        const renderGen = session.docAnimGen;
        rememberDocContents(session);
        ifaceActions?.remove();
        session.previewCleanup?.();
        session.previewCleanup = null;
        const panel = root.querySelector('#plan-artifacts');
        const body = panel.closest('.plan-detail-body');
        body.toggleAttribute('data-canvas-workspace', session.tab === 'wireframes');
        body.removeAttribute('data-show-project-panels');
        // Collapsible right-hand chat panel replaces the old Project panels toggle.
        // Artifacts are always shown (the old show/hide toggle was removed in Round 16).
        panel.hidden = false;
        planBar().querySelectorAll('[data-plan-tab]').forEach(button => button.setAttribute('aria-pressed', String(session.tab === button.dataset.planTab)));
        const choices = items(session);
        const showDiscoveryChoice = session.tab === 'wireframes'
            && choices.length > 0 && choices.every(choice => choice.content_format !== 'wire')
            && session.workspace.sitemap?.nodes?.some(node => node.kind === 'page' && node.route);
        if (session.tab === 'wireframes' && !showDiscoveryChoice && session.selection.wireframes === DISCOVERED_PAGES) {
            delete session.selection.wireframes;
        }
        // Storyboard plans: the boards dropdown starts on "View all boards" and never lists the starter board.
        const videoBoards = session.tab === 'wireframes' && isStoryboardWorkspace(session);
        session.storyNotes?.reset(videoBoards);
        const toggle = root.querySelector('#plan-chat-toggle');
        if (toggle && !session.chatCollapsed) {
            toggle.title = videoBoards ? 'Collapse sidebar' : 'Hide conversation';
            toggle.setAttribute('aria-label', toggle.title);
        }
        const realBoards = videoBoards ? choices.filter((choice) => choice.content_format === 'wire' && !choice.is_starter) : [];
        if (videoBoards && realBoards.length) {
            const chosen = choices.find((choice) => String(choice.id) === String(session.selection.wireframes));
            if (session.selection.wireframes == null || chosen?.is_starter) session.selection.wireframes = ALL_BOARDS;
        }
        const allMode = videoBoards && realBoards.length > 0 && session.selection.wireframes === ALL_BOARDS;
        const item = selected(session);
        if (item && !allMode) session.selection[session.tab] = item.id;
        const discoveryOption = showDiscoveryChoice
            ? `<option value="${DISCOVERED_PAGES}"${item ? '' : ' selected'}>Discovered pages</option>` : '';
        const assets = [...new Map([...(session.conversation.attachments || []), ...session.attachments].map((asset) => [String(asset.id), asset])).values()];
        const previewAssets = assets.filter(asset => asset.url === `/api/workflows/studio/plan-workspaces/${session.id}/attachments/${asset.id}`)
            .map(asset => ({...asset, url: new URL(asset.url, window.location.origin).href}));
        const docsTab = session.tab === 'requirements';
        const setupTab = session.tab === 'setup';
        const erdTab = session.tab === 'erd';
        if ((setupTab || erdTab || docsTab) && !session.planSetup && !session.planSetupLoading) {
            session.planSetupLoading = true;
            api(path(session, '/setup')).then((data) => {
                session.planSetup = data || { plan_type: 'website', development_phase: 'spec', db_mode: 'ai_derived', notes: '' };
            }).catch(() => {
                session.planSetup = { plan_type: 'website', development_phase: 'spec', db_mode: 'ai_derived', notes: '' };
            }).finally(() => {
                session.planSetupLoading = false;
                if (current(session) && (session.tab === 'setup' || session.tab === 'erd' || session.tab === 'requirements')) renderArtifacts(session);
            });
        }
        if (setupTab) {
            const baseCfg = session.planSetup || { plan_type: 'website', development_phase: 'spec', db_mode: 'ai_derived', notes: '' };
            const effectivePlanType = session?.board?.board_type
                ? boardTypeToPlanType(session.board.board_type)
                : (baseCfg.plan_type || 'website');
            const cfg = { ...baseCfg, plan_type: effectivePlanType };
            const typeHints = {
                website: 'Scrapes routes & templates into layout=v2 stencils across Public, Auth, App, Admin & API bands.',
                video: 'Uses video production Kanban lanes, storyboard shots (/shot/...), frame thumbnails, and the asset vault.',
                client_app: 'Maps desktop, mobile, or SPA screens, modals, state flows & local services.',
            };
            panel.innerHTML = `<div class="plan-setup-wrap">
                <form class="plan-setup-form" data-setup-form>
                    <div class="plan-setup-grid">
                        <label>Board type
                            <select name="plan_type" data-setup-type-select>
                                <option value="website"${cfg.plan_type === 'website' ? ' selected' : ''}>Website</option>
                                <option value="client_app"${cfg.plan_type === 'client_app' ? ' selected' : ''}>Client-Side Application</option>
                                <option value="video"${cfg.plan_type === 'video' ? ' selected' : ''}>Video Production</option>
                            </select>
                            <small class="plan-setup-help" data-setup-type-help>${esc(typeHints[cfg.plan_type] || typeHints.website)}</small>
                        </label>
                        <label>Development phase
                            <select name="development_phase">
                                <option value="discovery"${cfg.development_phase === 'discovery' ? ' selected' : ''}>Discovery / Idea</option>
                                <option value="spec"${cfg.development_phase === 'spec' ? ' selected' : ''}>Architecture &amp; Spec</option>
                                <option value="build"${cfg.development_phase === 'build' ? ' selected' : ''}>Active Build</option>
                                <option value="maintenance"${cfg.development_phase === 'maintenance' ? ' selected' : ''}>Live / Maintenance</option>
                            </select>
                            <small class="plan-setup-help">Guides how Plan AI asks questions, preserves live baselines, and scopes edits.</small>
                        </label>
                    </div>
                    <label data-setup-db${cfg.plan_type === 'video' ? ' hidden' : ''}>Data / ERD strategy
                        <select name="db_mode">
                            <option value="existing"${cfg.db_mode === 'existing' ? ' selected' : ''}>Live Database Introspection</option>
                            <option value="ai_derived"${cfg.db_mode !== 'existing' ? ' selected' : ''}>AI-Derived ERD from Interfaces &amp; Notes</option>
                        </select>
                    </label>
                    <label>Pinned decisions &amp; standing notes
                        <textarea name="notes" rows="5" placeholder="Standing product rules, constraints, or preferences (always injected into Plan AI across every phase).">${esc(cfg.notes || '')}</textarea>
                    </label>
                    <footer class="plan-setup-foot">
                        <button type="submit" class="header-button primary" data-setup-save>Save settings</button>
                    </footer>
                </form>
            </div>`;
            const setupForm = panel.querySelector('[data-setup-form]');
            const typeSel = setupForm.querySelector('[data-setup-type-select]');
            const typeHelp = setupForm.querySelector('[data-setup-type-help]');
            const dbBox = setupForm.querySelector('[data-setup-db]');
            const syncVideoFields = () => {
                const video = typeSel?.value === 'video';
                if (dbBox) dbBox.hidden = video;
            };
            typeSel?.addEventListener('change', () => {
                if (typeHelp) typeHelp.textContent = typeHints[typeSel.value] || typeHints.website;
                syncVideoFields();
            });
            syncVideoFields();
            setupForm?.addEventListener('submit', async (ev) => {
                ev.preventDefault();
                const saveBtn = setupForm.querySelector('[data-setup-save]');
                if (saveBtn) saveBtn.disabled = true;
                const payload = {
                    plan_type: setupForm.elements.plan_type.value,
                    development_phase: setupForm.elements.development_phase.value,
                    db_mode: setupForm.elements.db_mode.value,
                    notes: setupForm.elements.notes.value || '',
                };
                const nextBoardType = planTypeToBoardType(payload.plan_type);
                session.planSetup = { ...(session.planSetup || cfg), ...payload };
                try {
                    session.planSetup = await api(path(session, '/setup'), { method: 'PUT', body: session.planSetup });
                    const boardKey = session.board?.key || session.workspace?.board_key || '';
                    const localBoardId = Number(session.board?.local_id)
                        || (boardKey.startsWith('decisions:') ? Number(boardKey.split(':')[1]) : 0);
                    if (localBoardId > 0) {
                        await api(`/tickets/boards/${localBoardId}`, {
                            method: 'PUT',
                            body: { board_type: nextBoardType },
                        }).catch(() => {});
                        if (session.board) session.board.board_type = nextBoardType;
                        host.onBoardTypeSaved?.(boardKey, nextBoardType);
                    }
                    syncPlanTypeLabels(session);
                    host.toast?.('Board settings saved.', 'success');
                } catch (err) {
                    syncPlanTypeLabels(session);
                    host.toast?.(err?.message || 'Could not save settings.', 'error');
                } finally {
                    if (saveBtn) saveBtn.disabled = false;
                }
            });
            return;
        }
        if (erdTab && isVideoPlan(session)) {
            syncPlanTypeLabels(session);
            renderVideoAssets(session, panel);
            return;
        }
        syncPlanTypeLabels(session);
        const pickerChoices = videoBoards ? sortStoryboards(choices.filter((choice) => !choice.is_starter)) : choices;
        const inTimeline = Boolean(videoBoards && realBoards.length && session.timelineOpen && !session.viewedAsset);
        const shotBoardChoices = videoBoards ? sortStoryboards(pickerChoices.filter((choice) => !isGenerativeContent(choice.content))) : pickerChoices;
        const activeBoardChoices = inTimeline ? shotBoardChoices : pickerChoices;
        const stepOrder = inTimeline && activeBoardChoices.length > 1 ? [ALL_BOARDS, ...activeBoardChoices.map((c) => String(c.id))] : [];
        const currentStepKey = allMode ? ALL_BOARDS : String(item?.id || '');
        const stepIdx = stepOrder.indexOf(currentStepKey);
        const boardPickerHtml = (session.tab === 'wireframes')
            ? `<div class="plan-artifact-picker plan-artifact-picker-right">${inTimeline
                ? `<div class="plan-cutroom-nav-left"><button type="button" class="header-button plan-timeline-back" data-plan-timeline aria-label="Back to storyboard" title="Back to storyboard">&#8592; Storyboard</button>${activeBoardChoices.length > 1 ? `<button type="button" class="header-button plan-cutroom-step-btn" data-cutroom-prev-board aria-label="Previous storyboard" title="Previous storyboard"${stepIdx <= 0 ? ' disabled' : ''}>&#8249;</button><select id="plan-artifact-select" aria-label="Select storyboard"><option value="${ALL_BOARDS}"${allMode ? ' selected' : ''}>Continuous stream (${activeBoardChoices.length} storyboards)</option>${activeBoardChoices.map((choice) => `<option value="${esc(choice.id)}"${!allMode && String(choice.id) === String(item?.id) ? ' selected' : ''}>${esc(choice.title)}${choice.is_starter ? ' · needs content' : ''}</option>`).join('')}</select><button type="button" class="header-button plan-cutroom-step-btn" data-cutroom-next-board aria-label="Next storyboard" title="Next storyboard"${stepIdx < 0 || stepIdx >= stepOrder.length - 1 ? ' disabled' : ''}>&#8250;</button>` : ''}</div>`
                : `${activeBoardChoices.length > 0 || showDiscoveryChoice ? `<select id="plan-artifact-select" aria-label="Select board">${allMode || (videoBoards && activeBoardChoices.length > 1) ? `<option value="${ALL_BOARDS}"${allMode ? ' selected' : ''}>View all boards</option>` : ''}${activeBoardChoices.map((choice) => `<option value="${esc(choice.id)}"${!allMode && String(choice.id) === String(item?.id) ? ' selected' : ''}>${esc(choice.title)}${choice.is_starter ? ' · needs content' : ''}</option>`).join('')}${discoveryOption}</select>` : ''}${videoBoards && realBoards.length && !allMode && item && !item.is_starter ? boardCogHtml(item) : ''}<button type="button" class="header-button plan-new-board-btn" id="plan-new-board" title="Add a new board (collection of nodes)">+ Board</button>${videoBoards && realBoards.length ? `<button type="button" class="header-button plan-timeline-btn" data-plan-timeline aria-pressed="false" aria-label="Open Cutroom timeline" title="Open Cutroom timeline">${CAMERA_ICON}</button>` : ''}`}</div>`
            : (choices.length > 1 || showDiscoveryChoice ? `<label class="plan-artifact-picker"><select id="plan-artifact-select" aria-label="Select artifact">${choices.map((choice) => `<option value="${esc(choice.id)}"${String(choice.id) === String(item?.id) ? ' selected' : ''}>${esc(choice.title)}${choice.is_starter ? ' · needs content' : ''}</option>`).join('')}${discoveryOption}</select></label>` : '');
        panel.innerHTML = docsTab
            ? `<div class="plan-docs-shell">
                ${documentsSidebarHtml(session, choices, item)}
                <div class="plan-docs-main">
                    ${documentsBarHtml(session, choices, item)}
                    ${item?.file_sync_error && !session.viewedProjectFile ? `<div class="plan-file-status" role="alert">${esc(item.file_sync_error)}<button type="button" id="plan-review-file">Review file changes</button></div>` : ''}
                    <div class="plan-preview" id="plan-preview"></div>
                    ${assets.length ? `<div class="plan-assets" aria-label="Assets">${assetsHtml(assets)}</div>` : ''}
                </div>
            </div>`
            : `${boardPickerHtml}
            ${item?.file_sync_error ? `<div class="plan-file-status" role="alert">${esc(item.file_sync_error)}<button type="button" id="plan-review-file">Review file changes</button></div>` : ''}
            <div class="plan-preview" id="plan-preview"></div>`;
        panel.querySelector('#plan-new-board')?.addEventListener('click', (ev) => createNewBoard(session, ev.currentTarget));
        panel.querySelector('.plan-artifact-picker [data-board-cog]:not(:disabled)')?.addEventListener('click', (ev) => openBoardSettings(session, item, ev.currentTarget));
        if (docsTab) wireDocumentsBar(session, panel, choices, item);
        document.querySelectorAll('[data-plan-tab]').forEach((tab) => {
            const info = TABS[tab.dataset.planTab];
            if (!info) return;
            const origin = tab.dataset.planTab === session.tab && !session.viewedAsset ? provenanceText(item) : '';
            tab.title = `${info.help || info.label}${origin ? ` — ${origin}` : ''}`;
        });
        panel.querySelector('#plan-artifact-select')?.addEventListener('change', (event) => { session.viewedAsset = null; session.selection[session.tab] = event.target.value; renderArtifacts(session); });
        panel.querySelector('[data-cutroom-prev-board]')?.addEventListener('click', () => {
            if (stepIdx > 0) { session.viewedAsset = null; session.selection[session.tab] = stepOrder[stepIdx - 1]; renderArtifacts(session); }
        });
        panel.querySelector('[data-cutroom-next-board]')?.addEventListener('click', () => {
            if (stepIdx >= 0 && stepIdx < stepOrder.length - 1) { session.viewedAsset = null; session.selection[session.tab] = stepOrder[stepIdx + 1]; renderArtifacts(session); }
        });
        panel.querySelector('[data-plan-timeline]')?.addEventListener('click', () => { session.timelineOpen = !session.timelineOpen; host.onCutroomView?.(session.timelineOpen); renderArtifacts(session); });
        panel.querySelectorAll('[data-view-asset]').forEach(button => {
            button.onclick = () => { session.viewedAsset = button.dataset.viewAsset; renderArtifacts(session); };
        });
        const review = panel.querySelector('#plan-review-file');
        if (review) { review.disabled = Boolean(session.pending); review.onclick = () => reviewFile(session, item); }
        const preview = panel.querySelector('#plan-preview');
        if (docsTab && session.viewedProjectFile) {
            const pf = session.viewedProjectFile;
            if (pf.kind === 'pdf') {
                preview.innerHTML = `<iframe class="plan-pdf-frame" src="${esc(pf.url)}" title="${esc(pf.path)}"></iframe>`;
            } else if (pf.kind === 'loading') {
                preview.innerHTML = '<div class="plan-document"><p>Loading file…</p></div>';
            } else if (pf.kind === 'error') {
                preview.innerHTML = `<div class="plan-document"><p>${esc(pf.text)}</p></div>`;
            } else {
                preview.innerHTML = `<div class="plan-document plan-project-file-view"><pre>${esc(pf.text)}</pre></div>`;
            }
            return;
        }
        if (session.tab === 'wireframes' && (session.rebuildingInterfaces || session.rescanningImages)) {
            preview.innerHTML = rebuildStatusHtml(session.rebuildPercent || 0, session.rebuildStatusLabel || (session.rescanningImages ? 'Rescanning images' : 'Rebuilding interface'));
            parkIfaceActions(session, preview);
            return;
        }
        const sourceAsset = assets.find(asset => String(asset.id) === String(session.viewedAsset));
        if (sourceAsset) { renderSourceAsset(session, sourceAsset, preview); parkIfaceActions(session, preview); return; }
        if (docsTab && isFilmBibleDoc(item)) {
            mountFilmBible(session, preview);
            return;
        }
        if (!item) {
            if (session.tab === 'wireframes' && mountIfaceCanvas(session, null, panel, preview, choices)) {
                parkIfaceActions(session, preview);
                return;
            }
            const tips = {
                wireframes: 'HTML templates, views, and URL maps fill the sitemap. Ask Plan to draft a page outline for anything still missing.',
                erd: 'Ask Plan for an ERD once the main entities are clear.',
                requirements: 'Capture FRAC / acceptance criteria after the screens make sense.',
            };
            session.previewCleanup?.();
            session.previewCleanup = null;
            preview.innerHTML = `<div class="plan-canvas-empty"><p><strong>No ${esc(TABS[session.tab].label.toLowerCase())} yet</strong></p><p class="plan-empty-hint">${esc(tips[session.tab] || 'Ask Plan to fill this section.')}</p>
                ${session.tab === 'wireframes' ? '<div class="plan-empty-actions"><button type="button" class="header-button primary" data-first-page>Add page</button><button type="button" class="header-button" data-first-endpoint>Add endpoint</button></div>' : ''}</div>`;
            preview.querySelector('[data-first-page]')?.addEventListener('click', e => addPageDrawer(session, null, { opener: e.currentTarget }));
            preview.querySelector('[data-first-endpoint]')?.addEventListener('click', e => addPageDrawer(session, null, { endpoint: true, opener: e.currentTarget }));
            if (session.tab === 'wireframes') session.previewCleanup = interfacesSurface(preview, '0 pages, 0 documents', 'Ask Plan to draft a page outline, or rescan the project to fill the sitemap.');
            parkIfaceActions(session, preview);
            return;
        }
        if (videoBoards && realBoards.length && session.timelineOpen && !session.viewedAsset) {
            session.previewCleanup?.();
            session.previewCleanup = null;
            mountShotTimeline(session, allMode ? sortStoryboards(realBoards) : [item], preview);
            parkIfaceActions(session, preview);
            return;
        }
        if (allMode) {
            session.previewCleanup?.();
            session.previewCleanup = null;
            mountAllBoards(session, realBoards, panel, preview, choices);
            parkIfaceActions(session, preview);
            return;
        }
        session.previewCleanup?.();
        session.previewCleanup = null;
        if (videoBoards && item && !item.is_starter && isGenerativeContent(item.content) && !session.viewedAsset) {
            preview.classList.add('plan-gen-single');
            mountGenerativeBoard(session, item, preview);
            parkIfaceActions(session, preview);
            return;
        }
        if (item && isScaffoldPreview(item) && !session.viewedAsset) {
            preview.innerHTML = `<div class="plan-canvas-empty" data-plan-empty-starter>
                <p><strong>No preview yet</strong></p>
                <p class="plan-empty-hint">This project does not have a generated plan yet.<br>Generate one from the project, then review the screens here.</p>
                ${isStoryboardWorkspace(session) ? '' : '<button type="button" class="header-button primary" data-plan-empty-generate>Generate plan</button>'}
            </div>`;
            preview.querySelector('[data-plan-empty-generate]')?.addEventListener('click', triggerGeneratePlan);
            parkIfaceActions(session, preview);
            return;
        }
        if (session.tab === 'wireframes') nodeNotices(session, item, panel, preview);
        if (session.tab === 'wireframes' && item.content_format === 'wire' && mountIfaceCanvas(session, item, panel, preview, choices)) { parkIfaceActions(session, preview); return; }
        let ifaceTools = null;
        if (session.tab === 'wireframes' && item.content_format !== 'mermaid') {
            // Interfaces: same chrome as the Data canvas, a bottom-left dock inside the surface holding the
            // Advanced drawer (editable page source, Apply = revision-checked save) and the node opener.
            ifaceTools = document.createElement('div');
            ifaceTools.className = 'erd-dock erd-dock-left plan-interfaces-tools';
            ifaceTools.setAttribute('role', 'toolbar');
            ifaceTools.setAttribute('aria-label', 'Page');
            if (item.content_format === 'wire') {
                const h = ifaceHistory(session, item);
                const mk = (cls, label, title, svg, fn, disabled = false) => { const b = document.createElement('button'); b.type = 'button'; b.className = cls; b.setAttribute('aria-label', label); b.title = title; b.innerHTML = svg; b.disabled = disabled; b.onclick = fn; return b; };
                const ico = (d) => `<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" focusable="false"><path d="${d}" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
                const divider = document.createElement('span'); divider.className = 'erd-dock-divider'; divider.setAttribute('aria-hidden', 'true');
                ifaceTools.append(
                    mk('erd-dock-button erd-dock-wide', 'Add page', 'Add page', `${ico('M8 3v10M3 8h10')}<span class="erd-dock-label">Add page</span>`, (e) => addPageDrawer(session, item, { opener: e.currentTarget })),
                    mk('erd-dock-button', 'Add endpoint', 'Add endpoint', ico('M5.5 4 2 8l3.5 4m5-8L14 8l-3.5 4M9 3 7 13'), (e) => addPageDrawer(session, item, { endpoint: true, opener: e.currentTarget })),
                    divider,
                    mk('erd-dock-button', 'Undo', 'Undo', ico('M6 4 3 7l3 3M3.5 7H10a3 3 0 0 1 0 6H8'), () => ifaceStep(session, item, 'undo'), !h.undo.length),
                    mk('erd-dock-button', 'Redo', 'Redo', ico('M10 4l3 3-3 3M12.5 7H6a3 3 0 0 0 0 6h2'), () => ifaceStep(session, item, 'redo'), !h.redo.length));
            }
            ifaceTools.append(advancedButton({ title: 'Advanced · page source', text: () => item.content || '', onApply: (text) => applyPageSource(session, item, text) }));
            panel.append(ifaceTools);
        }
        if (session.tab === 'wireframes') {
            const surfaceCleanup = interfacesSurface(preview);
            const pageLayer = session.pageLayers?.[item.id] || 'preview';
            const inlineDock = item.content_format === 'wire'
                && (pageLayer === 'design' || (pageLayer === 'preview' && session.previewModes?.[item.id] !== 'svg'));
            if (inlineDock && ifaceTools) {
                ifaceTools.classList.add('plan-preview-dock');
                preview.after(ifaceTools);
            }
            const dockCleanup = inlineDock ? () => ifaceTools?.remove() : ifaceTools ? pinDock(ifaceTools, preview) : null;
            session.previewCleanup = () => { surfaceCleanup?.(); dockCleanup?.(); };
        }
        if (item.content_format === 'wire') {
            try {
                const parsed = parseWireframe(item.content);
                const screens = parsed.screens || [];
                session.pages ||= {};
                session.previewModes ||= {};
                session.pageLayers ||= {};
                session.previewModes[item.id] ||= 'html';
                session.pageLayers[item.id] ||= 'compare';
                const openId = session.openPage?.[item.id];
                const page = screens.length === 1 ? screens[0] : (screens.find((s) => String(s.id) === String(openId)) || null);
                session.pages[item.id] = page?.id;
                const layer = session.pageLayers[item.id];
                const artboard = ((session.artboards ||= {})[item.id] ||= { width: 'wide' });
                const designDraft = session.designerDrafts?.[item.id];
                const screenKey = page?.attrs?.id || session.openScreenKey?.[item.id] || (page ? slugId(page.label || page.attrs?.route || 'page') : '');
                const probed = screenKey ? (session.probedStencils?.[screenKey] || null) : null;
                if (page && screenKey && !probed && !session.probedStencilLoading?.[screenKey]) {
                    session.probedStencilLoading ||= {};
                    session.probedStencilLoading[screenKey] = true;
                    api(path(session, `/interface-shots/${encodeURIComponent(screenKey)}/stencil`)).then(async (data) => {
                        let resolved = data || { has_stencil: false };
                        // If a saved screenshot predates layout_probe (has_stencil=false), capture it once live to get the real layout-v2 stencil.
                        if (!resolved.has_stencil && page.attrs?.route && !(session.probedAutoCaptured ||= {})[screenKey]) {
                            session.probedAutoCaptured[screenKey] = true;
                            try {
                                const lane = page.attrs?.layer || (String(page.attrs.route).startsWith('/admin') ? 'backend' : 'public');
                                await api(path(session, '/interface-shots'), {
                                    method: 'POST',
                                    body: { screen_id: screenKey, route: page.attrs.route, lane, force: true },
                                });
                                const fresh = await api(path(session, `/interface-shots/${encodeURIComponent(screenKey)}/stencil`));
                                if (fresh) resolved = fresh;
                            } catch { /* keep fallback if app/prod is unreachable */ }
                        }
                        (session.probedStencils ||= {})[screenKey] = resolved;
                    }).catch(() => {
                        (session.probedStencils ||= {})[screenKey] = { has_stencil: false };
                    }).finally(() => {
                        delete session.probedStencilLoading[screenKey];
                        if (current(session) && String(session.openPage?.[item.id] || '') === String(page.id)) {
                            renderArtifacts(session);
                        }
                    });
                }
                if (page) {
                    const toolbar = document.createElement('div');
                    toolbar.className = 'plan-preview-toolbar plan-page-toolbar';
                    const activeLayer = layer === 'design' ? 'design' : layer === 'frac' ? 'frac' : 'compare';
                    const pageFracCount = fracMatchesForPage(session, page.attrs?.route, page.label).length;
                    const leftGroup = document.createElement('div');
                    leftGroup.className = 'plan-toolbar-left';
                    if (openId) {
                        const back = document.createElement('button');
                        back.type = 'button';
                        back.className = 'iface-back';
                        back.dataset.ifaceBack = '';
                        back.setAttribute('aria-label', 'Back to all pages');
                        back.textContent = '← All pages';
                        leftGroup.append(back);
                    }
                    const existingPicker = panel.querySelector('.plan-artifact-picker');
                    if (existingPicker) {
                        existingPicker.classList.add('plan-artifact-picker-inline');
                        leftGroup.append(existingPicker);
                    }
                    const rightGroup = document.createElement('div');
                    rightGroup.className = 'plan-toolbar-right';
                    rightGroup.innerHTML = `<div class="plan-page-layers plan-segmented" role="tablist" aria-label="Page view">
                        <button type="button" data-layer="compare" aria-pressed="${activeLayer === 'compare'}">Compare</button>
                        <button type="button" data-layer="design" aria-pressed="${activeLayer === 'design'}">Edit</button>
                        <button type="button" data-layer="frac" aria-pressed="${activeLayer === 'frac'}">FRAC${pageFracCount ? ` (${pageFracCount})` : ''}</button>
                    </div>${activeLayer === 'compare' ? artboardWidthControls() : ''}<button type="button" class="header-button plan-send-build-btn" data-page-send-build title="Create a Development ticket with this page's stencil, specs, and FRAC">Send to Build</button>`;
                    toolbar.append(leftGroup, rightGroup);
                    panel.insertBefore(toolbar, preview);
                    if (item.item_type === 'reviewed_stencil') {
                        mountStencilComparison(toolbar, pageDescription(item.content, page.line - 1), session.id, root);
                    }
                    const ctx = nodeCtx(session, item);
                    const pageMeta = page.attrs.id ? readSidecar(item.content, 'wire').nodes[page.attrs.id] : null;
                    if (pageMeta && Object.keys(pageMeta).length) {
                        const strip = document.createElement('div');
                        strip.className = 'plan-node-strip';
                        strip.setAttribute('aria-label', 'Node');
                        const name = document.createElement('span');
                        name.className = 'plan-node-strip-name';
                        name.textContent = page.label || page.attrs.id;
                        strip.append(name);
                        decorateNode(strip, pageMeta, ctx);
                        if (pageMeta.note) { const note = document.createElement('p'); note.className = 'plan-node-strip-note'; note.textContent = pageMeta.note; strip.append(note); }
                        panel.insertBefore(strip, preview);
                    }
                    function returnToMap() {
                        delete session.openPage[item.id];
                        renderArtifacts(session);
                    }
                    toolbar.querySelector('[data-iface-back]')?.addEventListener('click', () => returnToMap());
                    toolbar.querySelectorAll('[data-layer]').forEach(button => {
                        button.onclick = () => { session.pageLayers[item.id] = button.dataset.layer; renderArtifacts(session); };
                    });
                    toolbar.querySelector('[data-page-send-build]')?.addEventListener('click', async (ev) => {
                        const btn = ev.currentTarget;
                        btn.disabled = true;
                        const origText = btn.textContent;
                        btn.textContent = 'Sending…';
                        try {
                            const route = page.attrs?.route || '';
                            const label = page.label || route || 'Page';
                            const fracs = fracMatchesForPage(session, route, label);
                            const fracBlock = fracs.length
                                ? `\n\n## Linked FRAC Requirements\n${fracs.map((f) => `- **${f.id}** ${f.title}`).join('\n')}`
                                : '';
                            const probed = screenKey ? session.probedStencils?.[screenKey] : null;
                            const stencilText = (session.designerDrafts?.[item.id]?.source || probed?.stencil_source || '').trim();
                            const changeLines = stencilText.split('\n').filter((ln) => /\b(change=(add|edit|remove)|spec=)/.test(ln));
                            const changeBlock = changeLines.length
                                ? `\n\n## Marked Stencil Changes & Agent Instructions\n\`\`\`wire\n${changeLines.slice(0, 40).join('\n')}\n\`\`\``
                                : '';
                            const stencilSnippet = stencilText
                                ? `\n\n## Page Stencil\n\`\`\`wire\n${stencilText.slice(0, 4000)}\n\`\`\``
                                : '';
                            const description = `Route: ${route || '(unrouted)'}\nPage: ${label}\nGenerated from DecisionsAI Plan handoff.${changeBlock}${fracBlock}${stencilSnippet}`;
                            const res = await api(path(session, '/build-sitemap-tickets'), {
                                method: 'POST',
                                body: { pages: [{ route, label, changeState: changeLines.some((l) => l.includes('change=add')) ? 'new' : 'updating', description }] },
                            });
                            const createdTicket = res?.created?.[0] || res?.skipped?.[0] || null;
                            if (createdTicket?.id) {
                                const msg = res?.created?.length
                                    ? `Created Build ticket #${createdTicket.id}: ${createdTicket.title}`
                                    : `Build ticket #${createdTicket.id} already exists on board.`;
                                host.toast?.(msg, 'success');
                            } else {
                                host.toast?.('Sent page handoff to Build backlog.', 'success');
                            }
                        } catch (error) {
                            host.toast?.(error?.message || 'Could not create Build ticket.', 'error');
                        } finally {
                            btn.disabled = false;
                            btn.textContent = origText;
                        }
                    });
                }

                const diagnosticsHtml = (diagnostics) => {
                    const explained = explainWireframeDiagnostics(diagnostics || []);
                    if (!explained.lines.length) return '';
                    const next = explained.steps[0] ? `<p class="plan-diag-next">${esc(explained.steps[0])}</p>` : '';
                    const items = explained.lines.map(line => `<li>${esc(line)}</li>`).join('');
                    return `<div class="plan-wireframe-diagnostics" role="status"><strong>${esc(explained.headline || 'Preview notes')}</strong>${next}<ul>${items}</ul></div>`;
                };

                const collectAnnotations = (node, bag = { binds: [], requirements: [], routes: [] }) => {
                    if (!node) return bag;
                    if (node.attrs?.bind || node.attrs?.binding) bag.binds.push(node.attrs.bind || node.attrs.binding);
                    if (node.attrs?.requirement) bag.requirements.push(node.attrs.requirement);
                    if (node.attrs?.route || node.attrs?.href) {
                        const value = node.attrs.route || node.attrs.href;
                        if (typeof value === 'string' && value.startsWith('/')) bag.routes.push(value);
                    }
                    (node.children || []).forEach(child => collectAnnotations(child, bag));
                    return bag;
                };

                if (!page && screens.length > 1) {
                    renderProjectSitemap(preview, session, screens, item);
                    const docErrors = (parsed.diagnostics || []).filter(d => d.severity === 'error');
                    if (docErrors.length) preview.insertAdjacentHTML('beforeend', diagnosticsHtml(parsed.diagnostics));
                    return;
                }

                const replaceScreenInWire = (fullSource, targetScreen, replacement) => {
                    if (!fullSource || !targetScreen || !replacement) return fullSource;
                    const lines = String(fullSource).split('\n');
                    const start = Math.max(0, (targetScreen.line || 1) - 1);
                    let end = lines.length;
                    for (let i = start + 1; i < lines.length; i += 1) {
                        const t = lines[i].trim();
                        if (/^(screen\b|#\s*@generated\b|#\s*@stale\b|#\s*decisions-flow:)/.test(t)) {
                            end = i;
                            break;
                        }
                    }
                    const nextLines = String(replacement).trimEnd().split('\n');
                    return [...lines.slice(0, start), ...nextLines, '', ...lines.slice(end)].join('\n').replace(/\n{3,}/g, '\n\n');
                };

                if (page && layer === 'frac') {
                    if (ifaceTools) ifaceTools.remove();
                    const frac = fracItemFor(session);
                    const parsedFrac = parseFracSections(frac?.content || '');
                    const matches = fracMatchesForPage(session, page.attrs?.route, page.label);
                    const nextNum = (parsedFrac.sections.reduce((max, s) => Math.max(max, s.num), 0) || 0) + 1;
                    preview.innerHTML = `<div class="plan-page-frac">
                        <header class="plan-page-frac-head">
                            <div>
                                <h3>${esc(page.label || 'Page')} · FRAC</h3>
                                <p class="plan-empty-hint">${page.attrs?.route ? `Route <code>${esc(page.attrs.route)}</code> · ` : ''}${matches.length ? `${matches.length} linked requirement${matches.length === 1 ? '' : 's'}` : 'No linked FRAC requirements yet'}</p>
                            </div>
                            <div class="plan-page-frac-actions">
                                <button type="button" class="header-button" data-open-full-frac>Open full FRAC</button>
                                <button type="button" class="header-button primary" data-add-page-frac>+ Add requirement</button>
                            </div>
                        </header>
                        <div class="plan-page-frac-list">
                            ${matches.length ? matches.map((sec, idx) => `<section class="plan-frac-card" data-frac-idx="${idx}">
                                <div class="plan-frac-card-head"><strong>${esc(sec.id)} · ${esc(sec.title)}</strong></div>
                                <textarea class="plan-frac-editor" rows="9" spellcheck="false">${esc(sec.block)}</textarea>
                                <div class="plan-frac-card-foot">
                                    <span class="plan-frac-status" role="status"></span>
                                    <button type="button" class="header-button primary" data-save-frac="${idx}" disabled>Save requirement</button>
                                </div>
                            </section>`).join('') : `<div class="plan-frac-empty">
                                <p>No Feature Requirements &amp; Acceptance Criteria linked to <strong>${esc(page.label || page.attrs?.route || 'this page')}</strong> yet.</p>
                                <p class="plan-empty-hint">Click <strong>+ Add requirement</strong> to scaffold acceptance criteria for this page right inside FRAC.</p>
                            </div>`}
                        </div>
                    </div>`;
                    preview.querySelector('[data-open-full-frac]')?.addEventListener('click', () => {
                        if (frac) { session.tab = 'requirements'; session.selection.requirements = frac.id; }
                        planBar()?.querySelector('[data-plan-tab="requirements"]')?.click();
                    });
                    const saveFracContent = async (nextContent) => {
                        if (!frac) {
                            await api(path(session, '/items'), {
                                method: 'POST',
                                body: { item_type: 'frac', title: 'FRAC', content: nextContent, content_format: 'markdown' },
                            });
                        } else {
                            await api(`/workflows/studio/plan-items/${encodeURIComponent(frac.id)}`, {
                                method: 'PATCH',
                                body: { content: nextContent, expected_revision: revisionOf(frac) },
                            });
                        }
                        await reload(session);
                        renderArtifacts(session);
                    };
                    preview.querySelector('[data-add-page-frac]')?.addEventListener('click', async (ev) => {
                        const btn = ev.currentTarget;
                        btn.disabled = true;
                        btn.textContent = 'Adding…';
                        try {
                            const draftBlock = scaffoldPageFrac(nextNum, page.label, page.attrs?.route, page);
                            const base = String(frac?.content || '').trimEnd();
                            const nextContent = base ? `${base}\n\n${draftBlock}\n` : `# Functional requirements and acceptance criteria\n\n${draftBlock}\n`;
                            await saveFracContent(nextContent);
                            host.toast?.(`Added FR-${String(nextNum).padStart(3, '0')} to FRAC.`, 'success');
                        } catch (err) {
                            session.error = err?.message || 'Could not add requirement to FRAC.';
                            session.errorSource = 'frac';
                            controls(session);
                        } finally {
                            if (btn.isConnected) { btn.disabled = false; btn.textContent = '+ Add requirement'; }
                        }
                    });
                    preview.querySelectorAll('.plan-frac-card').forEach((card) => {
                        const idx = Number(card.dataset.fracIdx);
                        const sec = matches[idx];
                        const area = card.querySelector('textarea');
                        const saveBtn = card.querySelector('[data-save-frac]');
                        const statusEl = card.querySelector('.plan-frac-status');
                        area.addEventListener('input', () => {
                            saveBtn.disabled = area.value.trimEnd() === sec.block.trimEnd();
                            statusEl.textContent = saveBtn.disabled ? '' : 'Unsaved';
                        });
                        saveBtn.addEventListener('click', async () => {
                            if (saveBtn.disabled || !frac) return;
                            saveBtn.disabled = true;
                            statusEl.textContent = 'Saving…';
                            try {
                                const full = String(frac.content || '');
                                const updated = full.replace(sec.block, area.value.trimEnd());
                                await saveFracContent(updated);
                                host.toast?.(`Saved ${sec.id}.`, 'success');
                            } catch (err) {
                                statusEl.textContent = err?.message || 'Save failed.';
                                saveBtn.disabled = false;
                            }
                        });
                    });
                    return;
                }

                if (page && layer !== 'design') {
                    if (ifaceTools) ifaceTools.remove();
                    const loadingStencil = Boolean(screenKey && (session.probedStencilLoading?.[screenKey] || !probed));
                    const useProbed = Boolean(!designDraft && probed?.has_stencil && probed?.stencil_source);
                    const isDynamicRoute = Boolean(page.attrs?.route && /:[A-Za-z_]|<[^>]+>|\*/.test(page.attrs.route));
                    const stencilSource = useProbed ? probed.stencil_source : (designDraft?.source ?? item.content);
                    const stencilScreens = parseWireframe(stencilSource).screens || [];
                    const stencilPage = useProbed ? stencilScreens[0] : (stencilScreens[screens.indexOf(page)] || page);
                    const stencilBase = session.workspace.stencil_base;
                    const result = !loadingStencil ? renderWireframe(stencilSource, item.title, stencilPage?.id, previewAssets, { interactive: true, stencilBase }) : null;
                    const shotUrl = probed?.image || '';
                    const phoneShotUrl = probed?.phone_image || '';
                    const hasThemedPreview = Boolean(!shotUrl && !loadingStencil && result && stencilBase);
                    const stencilTag = loadingStencil ? 'Probing live layout…' : (useProbed ? 'Live layout stencil' : (page.attrs?.layout === 'v2' ? 'Saved layout stencil' : 'Static outline'));
                    const capturedNote = probed?.captured_at ? `Captured ${new Date(probed.captured_at).toLocaleString()}` : '';
                    const refreshIcon = '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true" focusable="false"><path d="M13.5 8a5.5 5.5 0 1 1-1.4-3.7M13.5 2.8v2.7h-2.7" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';
                    const emptyRenderCopy = loadingStencil
                        ? '<p>Capturing final render…</p>'
                        : isDynamicRoute
                            ? `<p>Dynamic route (<code>${esc(page.attrs.route)}</code>) cannot be captured automatically.</p><p class="plan-empty-hint">Concrete URLs (like <code>/login</code> or <code>/shop/basket</code>) capture automatically.</p>`
                            : '<p>No final render captured for this page yet.</p><p class="plan-empty-hint">Click Refresh capture while the app or production site is reachable.</p>';
                    const rawLines = useProbed ? String(probed?.stencil_source || '').split('\n').filter(Boolean).slice(1) : [];
                    const fidelity = probed?.fidelity || (rawLines.length ? {
                        nodes: rawLines.length,
                        landmarks: ['header', 'nav', 'sidebar', 'main', 'grid', 'form', 'footer']
                            .filter((k) => rawLines.some((ln) => new RegExp(`^\\s*${k}\\b`).test(ln))),
                        has_phone: Boolean(phoneShotUrl || probed?.layout?.phone),
                    } : null);
                    const fidelityCount = Number(fidelity?.nodes || 0);
                    const fidelityRegions = Array.isArray(fidelity?.landmarks) ? fidelity.landmarks : [];
                    const fidelityPillText = fidelityCount > 0
                        ? `${fidelityCount} nodes${fidelityRegions.length ? ` · ${fidelityRegions.length} regions` : ''}${fidelity?.has_phone ? ' · +Phone' : ''}`
                        : '';
                    const fidelitySummary = fidelityCount > 0
                        ? `${fidelityCount} probed layout nodes${fidelityRegions.length ? ` (${fidelityRegions.join(', ')})` : ''}${probed?.layout?.ph ? ` · ${probed.layout.vw || 1440}x${probed.layout.ph}px` : ''}`
                        : '';
                    const fidelityTier = fidelityCount >= 30 && fidelityRegions.length >= 2 ? 'good' : (fidelityCount >= 10 ? 'mid' : 'low');
                    preview.innerHTML = `<div class="plan-page-compare">
                        <section class="plan-compare-pane" aria-label="Stencil layout">
                            <header class="plan-compare-head">
                                <strong>Stencil layout</strong>
                                <div class="plan-compare-head-right">
                                    <span class="plan-compare-score" data-compare-score${fidelityPillText ? ` data-tier="${fidelityTier}" title="${esc(fidelitySummary)}"` : ' hidden'}>${esc(fidelityPillText)}</span>
                                    <span class="plan-compare-badge${useProbed || page.attrs?.layout === 'v2' ? ' is-live' : ''}"${fidelitySummary ? ` title="${esc(fidelitySummary)}"` : ''}>${esc(stencilTag)}</span>
                                </div>
                            </header>
                            <div class="plan-artboard-scroll plan-compare-artboard">${loadingStencil ? '<div class="plan-compare-empty"><p>Probing live page layout…</p></div>' : ''}</div>
                        </section>
                        <section class="plan-compare-pane" aria-label="${hasThemedPreview ? 'Themed preview' : 'Final render'}">
                            <header class="plan-compare-head">
                                <strong>${hasThemedPreview ? 'Themed preview' : 'Final render'}</strong>
                                <div class="plan-compare-head-right">
                                    <span class="plan-compare-meta" data-compare-meta>${esc(capturedNote || (hasThemedPreview ? 'Base template preview' : (probed?.url || page.attrs?.route || '')))}</span>
                                    ${!isDynamicRoute ? `<button type="button" class="plan-refresh-capture plan-refresh-capture-compact" data-recapture-page title="Re-fetch live screenshot and layout stencil">${refreshIcon}<span>Refresh capture</span></button>` : ''}
                                </div>
                            </header>
                            <div class="plan-compare-render">
                                ${shotUrl ? `<img class="plan-compare-shot" src="${esc(shotUrl)}" alt="">` : ''}
                                ${hasThemedPreview ? '<div class="plan-artboard-scroll plan-compare-artboard plan-compare-themed"></div>' : ''}
                                <div class="plan-compare-empty"${(shotUrl || hasThemedPreview) ? ' hidden' : ''}>${emptyRenderCopy}</div>
                            </div>
                        </section>
                    </div>`;
                    const artboardScroll = preview.querySelector('.plan-compare-artboard');
                    const themedScroll = preview.querySelector('.plan-compare-themed');
                    const fitCompareFrame = (scrollEl, frameEl, isPhone) => {
                        if (!scrollEl || !frameEl) return;
                        const avail = Math.max(240, scrollEl.clientWidth - 16);
                        const naturalW = isPhone ? 390 : 1080;
                        const scale = Math.min(1, avail / naturalW);
                        frameEl.style.width = `${naturalW}px`;
                        frameEl.style.transformOrigin = 'top left';
                        frameEl.style.transform = scale < 0.999 ? `scale(${scale.toFixed(4)})` : '';
                        const h = Math.max(760, Math.round(scrollEl.clientHeight / Math.max(0.25, scale)));
                        frameEl.style.height = `${h}px`;
                        scrollEl.classList.toggle('plan-compare-scaled', scale < 0.999);
                    };
                    let compareStencilFrame = null;
                    let compareThemedFrame = null;
                    if (result && artboardScroll) {
                        const frame = document.createElement('iframe');
                        frame.title = `${page?.label || 'Page'} stencil`;
                        frame.setAttribute('sandbox', 'allow-scripts');
                        frame.referrerPolicy = 'no-referrer';
                        frame.srcdoc = result.html;
                        artboardScroll.append(frame);
                        compareStencilFrame = frame;
                        setLayoutArtboard(artboardScroll, stencilPage || page);
                    }
                    if (hasThemedPreview && themedScroll) {
                        const themedResult = renderWireframe(stencilSource, item.title, stencilPage?.id, previewAssets, { interactive: true, stencilBase, themed: true });
                        const tFrame = document.createElement('iframe');
                        tFrame.title = `${page?.label || 'Page'} themed preview`;
                        tFrame.setAttribute('sandbox', 'allow-scripts');
                        tFrame.referrerPolicy = 'no-referrer';
                        tFrame.srcdoc = themedResult.html;
                        themedScroll.append(tFrame);
                        compareThemedFrame = tFrame;
                        setLayoutArtboard(themedScroll, stencilPage || page);
                    }
                    const img = preview.querySelector('.plan-compare-shot');
                    const metaEl = preview.querySelector('[data-compare-meta]');
                    const syncRenderViewport = () => {
                        const isPhone = artboard.width === 'phone';
                        if (compareStencilFrame) fitCompareFrame(artboardScroll, compareStencilFrame, isPhone);
                        if (compareThemedFrame) fitCompareFrame(themedScroll, compareThemedFrame, isPhone);
                        if (themedScroll) themedScroll.dataset.width = artboard.width;
                        if (img) {
                            img.classList.toggle('is-phone', isPhone && Boolean(phoneShotUrl));
                            const nextSrc = (isPhone && phoneShotUrl) ? phoneShotUrl : shotUrl;
                            if (nextSrc && img.getAttribute('src') !== nextSrc) img.src = nextSrc;
                        }
                        if (metaEl && shotUrl) {
                            metaEl.textContent = (isPhone && !phoneShotUrl)
                                ? `${capturedNote || 'Desktop capture'} · Desktop only (Refresh capture for Phone)`
                                : (capturedNote || probed?.url || page.attrs?.route || '');
                        }
                    };
                    const widthControls = panel.querySelector('.plan-preview-toolbar .plan-design-viewport');
                    if (widthControls && artboardScroll) {
                        bindArtboardWidth(widthControls, artboardScroll, artboard);
                        widthControls.addEventListener('click', () => requestAnimationFrame(syncRenderViewport));
                        syncRenderViewport();
                        requestAnimationFrame(syncRenderViewport);
                    }
                    const emptyBox = preview.querySelector('.plan-compare-empty');
                    if (img && emptyBox) {
                        img.addEventListener('error', () => { img.remove(); emptyBox.hidden = false; });
                    }
                    const recaptureBtn = preview.querySelector('[data-recapture-page]');
                    if (recaptureBtn) {
                        recaptureBtn.onclick = async () => {
                            if (!screenKey || !page.attrs?.route) return;
                            recaptureBtn.disabled = true;
                            const labelEl = recaptureBtn.querySelector('span');
                            if (labelEl) labelEl.textContent = 'Refreshing…';
                            try {
                                const lane = page.attrs?.layer || (String(page.attrs?.route || '').startsWith('/admin') ? 'backend' : 'public');
                                await api(path(session, '/interface-shots'), {
                                    method: 'POST',
                                    body: { screen_id: screenKey, route: page.attrs.route, lane, force: true },
                                });
                                delete (session.probedStencils ||= {})[screenKey];
                                session.ifaceShotStatus = null;
                                renderArtifacts(session);
                            } catch (err) {
                                session.error = err?.message || 'Could not capture this page.';
                                session.errorSource = 'capture';
                                controls(session);
                            } finally {
                                if (recaptureBtn.isConnected) {
                                    recaptureBtn.disabled = false;
                                    if (labelEl) labelEl.textContent = 'Refresh capture';
                                }
                            }
                        };
                    }
                    return;
                }

                if (page && layer === 'design') {
                    const pageToolbar = panel.querySelector('.plan-preview-toolbar');
                    if (ifaceTools && pageToolbar) {
                        const pageOptions = document.createElement('div');
                        pageOptions.className = 'plan-design-page-options';
                        pageOptions.append(...ifaceTools.querySelectorAll('.plan-advanced-open, .plan-node-open'));
                        const projectPanels = ifaceActions?.querySelector('[data-project-panels]');
                        if (projectPanels) {
                            const editorToggle = projectPanels.cloneNode(true);
                            editorToggle.onclick = () => {
                                projectPanels.click();
                                editorToggle.textContent = projectPanels.textContent;
                                editorToggle.setAttribute('aria-pressed', projectPanels.getAttribute('aria-pressed'));
                            };
                            pageOptions.append(editorToggle);
                        }
                        if (pageOptions.childElementCount) pageToolbar.append(pageOptions);
                        ifaceTools.remove();
                    }
                    const drafts = session.designerDrafts ||= {};
                    const useProbedForDesign = Boolean(!drafts[item.id] && page.attrs?.layout !== 'v2' && probed?.has_stencil && probed?.stencil_source);
                    const initialSource = useProbedForDesign ? replaceScreenInWire(item.content, page, probed.stencil_source) : item.content;
                    const draft = drafts[item.id] || { source: initialSource, cleanSource: initialSource, baseSource: item.content, revision: revisionOf(item) };
                    const fracItem = (session.workspace.items || []).find((entry) => entry.item_type === 'frac' && !entry.archived_at);
                    mountPageDesigner(preview, {
                        item, pageIndex: screens.indexOf(page), draft, assets: previewAssets, artboard,
                        stencilBase: session.workspace.stencil_base,
                        fracText: fracItem?.content || '',
                        workspaceId: session.workspace?.id,
                        baseUrl: '/api',
                        onAskAi: ({ node, subtree, pageLabel, route }) => {
                            const chatInput = root.querySelector('#plan-language-input');
                            if (!chatInput) return;
                            const header = `Edit selected ${node.type}${node.label ? ` "${node.label}"` : ''} on page "${pageLabel}"${route ? ` (${route})` : ''}:\n\n\`\`\`wire\n${subtree}\n\`\`\`\n\nChange requested: `;
                            chatInput.value = header;
                            chatInput.focus();
                            chatInput.setSelectionRange(header.length, header.length);
                            chatInput.dispatchEvent(new Event('input', { bubbles: true }));
                            host.toast?.('Layer context loaded into Plan chat. Type your change and press Enter.', 'info');
                        },
                        onDraft: (changed) => {
                            if (changed.source === (changed.cleanSource ?? changed.baseSource)) delete drafts[item.id];
                            else drafts[item.id] = changed;
                        },
                        onSave: async (source, pageId) => {
                            const latest = session.workspace.items.find(row => row.id === item.id);
                            if (latest?.id !== item.id || revisionOf(latest) !== draft.revision || latest.content !== draft.baseSource) {
                                throw new Error('The stencil changed while you were editing. Discard this draft to open the latest version.');
                            }
                            await applyPageSource(session, latest, source, () => {
                                delete drafts[item.id];
                                if (session.openPage?.[item.id] === page.id) session.openPage[item.id] = pageId;
                            });
                        },
                        onDiscard: async () => {
                            await reload(session);
                            delete drafts[item.id];
                            renderArtifacts(session);
                        },
                    });
                    return;
                }

                if (page && layer === 'planning') {
                    const ann = collectAnnotations(page);
                    const kids = (page.children || []).length;
                    const uses = page.attrs.uses ? `<li>Layout template: <strong>${esc(page.attrs.uses)}</strong></li>` : '';
                    preview.innerHTML = `<div class="plan-page-hub">
                        <header><h3>${esc(page.label || 'Untitled page')}</h3>
                        ${page.attrs.route ? `<p class="plan-page-route">${esc(page.attrs.route)}</p>` : '<p class="plan-empty-hint">No route set yet</p>'}
                        </header>
                        <section><h4>Stencil summary</h4>
                          <ul><li>${kids} top-level block${kids === 1 ? '' : 's'} on this page</li>${uses}
                          <li>Device: ${esc(page.attrs.device || 'desktop')}</li></ul>
                          <p class="plan-empty-hint">This is the planning view of the page outline — not production UI yet.</p>
                        </section>
                        <section><h4>Linked plan notes</h4>
                          <ul>
                            <li>Requirements mentions: ${ann.requirements.length ? esc([...new Set(ann.requirements)].join(', ')) : 'none on this page yet'}</li>
                            <li>Planned data bindings: ${ann.binds.length ? esc([...new Set(ann.binds)].join(', ')) : 'none on this page yet'}</li>
                          </ul>
                          <div class="plan-hub-actions">
                            <button type="button" data-hub-tab="requirements">Open Documents</button>
                            <button type="button" data-hub-tab="erd">Open Data</button>
                          </div>
                        </section>
                    </div>`;
                    preview.querySelectorAll('[data-hub-tab]').forEach(btn => {
                        btn.onclick = () => planBar().querySelector(`[data-plan-tab="${btn.dataset.hubTab}"]`)?.click();
                    });
                    mountPageDescription(session, item, page, screens.indexOf(page), preview);
                    return;
                }

                if (page && layer === 'development') {
                    const ann = collectAnnotations(page);
                    const binds = [...new Set(ann.binds)];
                    const reqs = [...new Set(ann.requirements)];
                    const routes = [...new Set([page.attrs.route, ...ann.routes].filter(Boolean))];
                    preview.innerHTML = `<div class="plan-page-hub">
                        <header><h3>${esc(page.label || 'Untitled page')} · development</h3>
                        <p class="plan-empty-hint">How this page likely maps to view, model, and business logic. Full wiring lands later — these are planning links.</p></header>
                        <section><h4>View</h4>
                          <ul><li>Route${routes.length === 1 ? '' : 's'}: ${routes.length ? routes.map(r => `<code>${esc(r)}</code>`).join(', ') : '<em>not set</em>'}</li>
                          <li>Screen id: <code>${esc(page.attrs.id || page.id)}</code></li></ul></section>
                        <section><h4>Model</h4>
                          ${binds.length ? '<p class="plan-empty-hint">These bindings are plan annotations. Confirm name-based matches against the implementation.</p>' : ''}
                          <ul>${binds.length ? binds.map(b => `<li><code>${esc(b)}</code></li>`).join('') : '<li>No bind= annotations on this page yet. Add bind=Entity.field in the outline.</li>'}</ul>
                          <button type="button" data-hub-tab="erd">Jump to Data (ERD)</button></section>
                        <section><h4>Business logic / acceptance</h4>
                          <ul>${reqs.length ? reqs.map(r => `<li><code>${esc(r)}</code></li>`).join('') : '<li>No requirement= tags yet. Link FR-### once FRAC exists.</li>'}</ul>
                          <button type="button" data-hub-tab="requirements">Jump to Documents</button></section>
                    </div>`;
                    preview.querySelectorAll('[data-hub-tab]').forEach(btn => {
                        btn.onclick = () => planBar().querySelector(`[data-plan-tab="${btn.dataset.hubTab}"]`)?.click();
                    });
                    return;
                }

                const interactive = session.previewModes[item.id] === 'html';
                const useProbedPreview = Boolean(!designDraft && page?.attrs?.layout !== 'v2' && probed?.has_stencil && probed?.stencil_source);
                const source = useProbedPreview ? probed.stencil_source : (designDraft?.source ?? item.content);
                const previewScreens = (useProbedPreview || designDraft) ? parseWireframe(source).screens : screens;
                const previewPageId = useProbedPreview ? previewScreens[0]?.id : (previewScreens[screens.indexOf(page)]?.id ?? page?.id);
                const stencilBase = session.workspace.stencil_base;
                const result = renderWireframe(source, item.title, previewPageId, previewAssets, { interactive, stencilBase });
                preview.innerHTML = `<div class="plan-wireframe-preview">${result.svg}</div>${diagnosticsHtml(result.diagnostics)}`;
                if (interactive) {
                    const frame = document.createElement('iframe');
                    frame.title = page?.label || item.title || 'Page preview';
                    // The generated preview gets an opaque origin. Only its hash-pinned
                    // navigation script may send messages back to this host.
                    frame.setAttribute('sandbox', 'allow-scripts');
                    frame.referrerPolicy = 'no-referrer';
                    const listen = event => {
                        if (event.source !== frame.contentWindow || event.origin !== 'null' || event.data?.type !== 'decisions-plan-route'
                            || typeof event.data.route !== 'string') return;
                        const route = sitemapRouteKey(event.data.route);
                        if (!route) return;
                        const matches = screens.filter(screen => sitemapRouteKey(screen.attrs.route) === route);
                        if (matches.length !== 1 || matches[0].id === page?.id) return;
                        openIfacePage(session, item, { screenId: matches[0].id });
                        preview.querySelector('iframe')?.focus();
                    };
                    const cleanup = session.previewCleanup;
                    window.addEventListener('message', listen);
                    session.previewCleanup = () => { window.removeEventListener('message', listen); cleanup?.(); };
                    frame.srcdoc = result.html;
                    const artboardScroll = document.createElement('div');
                    artboardScroll.className = 'plan-artboard-scroll plan-preview-artboard';
                    artboardScroll.append(frame);
                    setLayoutArtboard(artboardScroll, previewScreens[screens.indexOf(page)] || page);
                    preview.querySelector('.plan-wireframe-preview').replaceWith(artboardScroll);
                    const widthControls = panel.querySelector('.plan-preview-toolbar .plan-design-viewport');
                    if (widthControls) bindArtboardWidth(widthControls, artboardScroll, artboard);
                    const exportButton = panel.querySelector('[data-export-page]');
                    if (exportButton) {
                        exportButton.disabled = result.diagnostics.some(entry => entry.severity === 'error');
                        exportButton.onclick = async () => {
                            exportButton.disabled = true;
                            try {
                                const html = await standalonePageHTML(source, item.title, previewScreens[screens.indexOf(page)], previewAssets, stencilBase);
                                const url = URL.createObjectURL(new Blob([html], { type: 'text/html' }));
                                const download = document.createElement('a');
                                download.href = url;
                                download.download = `${slugId(page.label || item.title)}.html`;
                                download.click();
                                setTimeout(() => URL.revokeObjectURL(url), 1000);
                            } catch (error) {
                                host.toast?.(error.message || 'Could not export the page.', 'error');
                            } finally {
                                exportButton.disabled = false;
                            }
                        };
                    }
                }
                if (page) mountPageDescription(session, item, page, screens.indexOf(page), preview);
            } catch (error) {
                preview.innerHTML = `<div class="plan-canvas-empty"><p><strong>Could not show this page outline</strong></p><p class="plan-empty-hint">${esc(error.message || 'Try Sitemap or ask Plan to regenerate the wireframes.')}</p></div>`;
            }
        } else if (item.content_format === 'html') {
            const frame = document.createElement('iframe');
            frame.title = item.title || 'Wireframe';
            frame.setAttribute('sandbox', '');
            frame.referrerPolicy = 'no-referrer';
            frame.srcdoc = `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src 'none'; form-action 'none'; base-uri 'none'">${item.content || ''}`;
            preview.append(frame);
        } else if (item.content_format === 'mermaid' && isErdMermaid(item.content)) {
            // Data tab ERD: visual canvas is the only editing surface (DSL stays background, read-only Advanced).
            preview.classList.add('plan-erd');
            mountErdItem({ preview, item, session, api, toast: (m, t) => host.toast?.(m, t), isBlocked: () => blocked(session), reloadLatest: (mine) => reloadLatest(session, item, mine), onSchemaApplied: (updated) => schemaApplied(session, updated) });
            mountProjectAssets(preview, session);
        } else if (item.content_format === 'mermaid') {
            // The Mermaid DSL is a background representation (agents, rebuild, tickets): show the rendered
            // diagram read-only, plus a collapsed, read-only "Advanced" source view (never remembered open).
            const surface = document.createElement('div');
            surface.className = 'plan-canvas-surface plan-diagram-surface';
            const diagram = document.createElement('div');
            diagram.className = 'plan-mermaid';
            const dock = document.createElement('div');
            dock.className = 'erd-dock erd-dock-left';
            dock.setAttribute('role', 'toolbar');
            dock.setAttribute('aria-label', 'Diagram');
            dock.append(session.tab === 'wireframes'
                ? advancedButton({ title: 'Advanced · page source', text: () => item.content || '', onApply: (text) => applyPageSource(session, item, text) })
                : advancedButton({ text: () => item.content || '' }));
            if (session.tab === 'wireframes') {
                // Mermaid flows: native shapes; the sidecar adds image / note / link per node id.
                const ctx = nodeCtx(session, item);
                const nodes = () => { const meta = readSidecar(item.content, 'mermaid').nodes; return nodeIds(item.content, 'mermaid').map((id) => ({ key: id, label: id, meta: meta[id] })); };
                const opener = nodeButton('Mermaid flow', (button) => openNodePicker(button, nodes(), (node, from) => openNodePopover(from, { key: node.key, label: node.label }, ctx)), 'erd-dock-button erd-dock-wide');
                opener.setAttribute('aria-label', 'Node details');
                dock.append(opener);
                const described = nodes().filter((node) => node.meta && Object.keys(node.meta).length);
                if (described.length) {
                    const strip = document.createElement('div');
                    strip.className = 'plan-node-strip plan-node-strip-flow';
                    for (const node of described) {
                        const chip = document.createElement('span');
                        chip.className = 'plan-node-strip-item';
                        const name = document.createElement('span');
                        name.className = 'plan-node-strip-name';
                        name.textContent = node.label;
                        chip.append(name);
                        decorateNode(chip, node.meta, ctx);
                        strip.append(chip);
                    }
                    panel.insertBefore(strip, preview);
                }
            }
            surface.append(diagram, dock);
            preview.append(surface);
            renderDiagram(diagram, item.content);
            session.previewCleanup = fillToWindow(surface);
        } else {
            // Markdown documents are edited in place: rich inline editor + floating toolbar, or (Documents
            // "Edit markdown") a raw textarea. Both share the per-document draft, so switching mode keeps edits.
            const raw = session.tab === 'requirements' && docMode() === 'raw';
            const mountEditor = ({ afterAnim = false } = {}) => {
                const editor = inlineEditorFor(session, item, raw ? 'markdown-raw' : 'markdown', item.title || 'Document', () => markDocTabs(session)).el;
                if (!afterAnim) {
                    preview.replaceChildren();
                    preview.append(editor);
                    return Promise.resolve();
                }
                // Swap over the finished animation in place: mount the editor hidden
                // (out of flow so the preview does not jump), wait two frames, then
                // drop the anim view and reveal. Never leave #plan-preview empty.
                const anim = preview.querySelector('.plan-doc-anim');
                const prevPos = preview.style.position;
                if (getComputedStyle(preview).position === 'static') preview.style.position = 'relative';
                editor.setAttribute('data-plan-editor-handoff', '');
                editor.style.position = 'absolute';
                editor.style.inset = '0';
                editor.style.pointerEvents = 'none';
                preview.append(editor);
                void editor.offsetHeight;
                return new Promise((resolve) => {
                    requestAnimationFrame(() => requestAnimationFrame(() => {
                        if (preview.contains(editor)) {
                            anim?.remove();
                            editor.removeAttribute('data-plan-editor-handoff');
                            editor.style.position = '';
                            editor.style.inset = '';
                            editor.style.pointerEvents = '';
                            preview.style.position = prevPos;
                        }
                        resolve();
                    }));
                });
            };
            if (pendingDocAnim && session.tab === 'requirements') {
                const alive = () => session.docAnimGen === renderGen && current(session) && preview.isConnected;
                session._docAnimPlaying = { id: item.id, newText: pendingDocAnim.newText, gen: renderGen };
                const run = window.__planDocEditAnim?.animateDocumentEdit || animateDocumentEdit;
                Promise.resolve(run(preview, pendingDocAnim.oldText, pendingDocAnim.newText, { alive })).then(async (finished) => {
                    if (finished && alive()) await mountEditor({ afterAnim: true });
                    if (session._docAnimPlaying?.gen === renderGen) session._docAnimPlaying = null;
                });
            } else mountEditor();
            if (item.item_type === 'frac' && session.tab === 'requirements') {
                const parsedFrac = parseFracSections(item.content || '');
                if (parsedFrac.sections.length) {
                    const nav = document.createElement('div');
                    nav.className = 'plan-frac-nav';
                    nav.innerHTML = `<input type="search" placeholder="Filter FRAC…" aria-label="Filter FRAC requirements">${parsedFrac.sections.map((s) => `<button type="button" class="plan-frac-pill" data-frac-jump="${esc(s.id)}" title="${esc(s.title)}">${esc(s.id)}</button>`).join('')}`;
                    (preview.parentElement || panel).insertBefore(nav, preview);
                    const filterInput = nav.querySelector('input');
                    filterInput.addEventListener('input', () => {
                        const q = filterInput.value.trim().toLowerCase();
                        nav.querySelectorAll('[data-frac-jump]').forEach((btn) => {
                            const hit = !q || btn.textContent.toLowerCase().includes(q) || (btn.title || '').toLowerCase().includes(q);
                            btn.hidden = !hit;
                        });
                    });
                    nav.querySelectorAll('[data-frac-jump]').forEach((btn) => {
                        btn.addEventListener('click', () => {
                            const id = btn.dataset.fracJump;
                            const heading = [...preview.querySelectorAll('h1,h2,h3,h4')].find((h) => h.textContent.includes(id));
                            heading?.scrollIntoView({ behavior: 'smooth', block: 'start' });
                        });
                    });
                }
                // Make route chips inside FRAC clickable to jump straight to that stencil page.
                const wireFracRouteLinks = () => {
                    preview.querySelectorAll('code').forEach((el) => {
                        const txt = el.textContent.trim();
                        if (/^\/[A-Za-z0-9._:/-]*$/.test(txt) && !el.dataset.fracRouteWired) {
                            el.dataset.fracRouteWired = '1';
                            el.classList.add('plan-doc-route-link');
                            el.title = `Open ${txt} in Interfaces`;
                            el.addEventListener('click', (ev) => {
                                ev.preventDefault();
                                openRouteInInterfaces(session, txt);
                            });
                        }
                    });
                };
                requestAnimationFrame(wireFracRouteLinks);
                setTimeout(wireFracRouteLinks, 250);
            }
        }
        parkIfaceActions(session, preview);
    }

    // Top-right inside the bordered map (same overlay cell as the zoom dock). Hidden on other plan sections.
    function parkIfaceActions(session, preview) {
        const widgets = [ifaceRebuild, ifaceActions].filter(Boolean);
        if (!widgets.length) return;
        if (session.tab !== 'wireframes' || !preview?.isConnected) {
            for (const el of widgets) el.remove();
            return;
        }
        const anchor = preview.querySelector('.erd-body');
        const callout = preview.querySelector(':scope > .plan-canvas-callout');
        for (const el of widgets) {
            if (anchor) anchor.append(el);
            else if (callout) callout.after(el);
            else preview.prepend(el);
        }
        syncRebuildButton(session);
    }



    // Inline editing: drafts survive re-renders/tab switches per item; saves use the existing
    // PATCH /workflows/studio/plan-items/{id} (new revision + file sync), same content format.
    // A draft remembers the revision it was based on ({ draft, baseRevision }) and always saves against
    // that revision, so a draft restored after refreshWorkspace can never overwrite a newer server version:
    // if the item moved on, the editor opens in conflict mode (draft kept, Save locked, Reload latest offered).
    const revisionOf = (item) => (item?.revision_count == null ? null : Number(item.revision_count));
    function inlineEditorFor(session, item, format, label, onSaved = () => {}) {   // markdown text only (Requirements / Interfaces)
        session.inlineDrafts ||= {};
        const stored = session.inlineDrafts[item.id] ?? null;
        const baseRevision = stored ? stored.baseRevision : revisionOf(item);
        let editor;
        editor = createInlineEditor({
            value: item.content || '', format, label,
            initialDraft: stored?.draft ?? null,
            conflict: Boolean(stored) && stored.baseRevision !== revisionOf(item),
            onReloadLatest: (mine) => reloadLatest(session, item, mine),
            onDraft: (draft) => {
                if (editor && !editor.el.isConnected) return;
                if (draft === null) delete session.inlineDrafts[item.id];
                else session.inlineDrafts[item.id] = { draft, baseRevision: session.inlineDrafts[item.id]?.baseRevision ?? baseRevision };
            },
            toast: (message, type) => host.toast?.(message, type),
            save: async (content) => {
                const base = session.inlineDrafts[item.id]?.baseRevision ?? baseRevision;
                const updated = await api(`/workflows/studio/plan-items/${encodeURIComponent(item.id)}`, {
                    method: 'PATCH', body: { content, expected_revision: base },
                });
                Object.assign(item, updated);
                rememberDocContent(session, item);
                const remaining = session.inlineDrafts[item.id];
                if (remaining?.draft === content) delete session.inlineDrafts[item.id];
                else if (remaining) remaining.baseRevision = revisionOf(updated);
                return updated;
            },
            onSaved: (content) => {
                onSaved(content);
                // A save may finish while another tab owns the preview. Mount
                // against its new revision when the editor has been replaced.
                if (!editor.el.isConnected && current(session)) renderArtifacts(session);
                controls(session);
            },
        });
        return editor;
    }

    // ---- Interfaces: per-page description + editable Advanced source -------------------------------------
    // A page description is markdown kept inside the page outline as "#|" comment lines directly under the
    // `screen` line (comments are ignored by the wire parser, renderer and server validator), so it travels
    // with the page and saves through the same PATCH + expected_revision path as every other edit.
    const DESC_PREFIX = /^(\s*)#\| ?(.*)$/;
    const comparisonMetadata = (line) => line.startsWith('<!-- stencil-comparison:') && line.endsWith('-->');
    function pageDescription(content, at) {
        const lines = String(content || '').split(/\r?\n/);
        const out = [];
        for (let i = at + 1; i < lines.length; i += 1) { const m = DESC_PREFIX.exec(lines[i]); if (!m) break; out.push(m[2]); }
        return out.join('\n');
    }
    function withPageDescription(content, at, markdown) {
        const lines = String(content || '').split('\n');
        if (!/^\s*screen\b/.test(lines[at] || '')) throw new Error('This page outline has no screen to describe.');
        let end = at + 1;
        while (end < lines.length && DESC_PREFIX.test(lines[end].replace(/\r$/, ''))) end += 1;
        const indent = `${/^\s*/.exec(lines[at])[0]}  `;
        const evidence = pageDescription(content, at).split('\n').filter(comparisonMetadata);
        const body = [...evidence, String(markdown || '').trimEnd()].filter(Boolean).join('\n');
        const cr = lines[at].endsWith('\r') ? '\r' : '';
        const desc = body ? body.split(/\r?\n/).map((line) => `${indent}#|${line ? ` ${line}` : ''}${cr}`) : [];
        return [...lines.slice(0, at + 1), ...desc, ...lines.slice(end)].join('\n');
    }
    function mountPageDescription(session, item, page, pageIndex, preview) {
        if (!page.line) return;
        session.inlineDrafts ||= {};
        session.descModes ||= {};
        const prefix = `${item.id}#description/`;
        const key = `${prefix}${page.attrs.id ? `id:${page.attrs.id}` : `index:${pageIndex}`}`;
        const mode = session.descModes[key] === 'raw' ? 'raw' : 'inline';
        const sourceIndex = page.line - 1;
        const stored = session.inlineDrafts[key] ?? null;
        const baseRevision = stored ? stored.baseRevision : revisionOf(item);
        const section = document.createElement('section');
        section.className = 'plan-page-description';
        section.setAttribute('aria-label', 'Page description');
        section.innerHTML = `<div class="plan-page-description-head"><h4>Page description</h4>
            <span class="plan-doc-modes" role="group" aria-label="Description editor mode">
                <button type="button" data-desc-mode="raw" aria-pressed="${mode === 'raw'}">Edit markdown</button>
                <button type="button" data-desc-mode="inline" aria-pressed="${mode === 'inline'}">Inline editor</button></span></div>`;
        let editor;
        editor = createInlineEditor({
            value: pageDescription(item.content, sourceIndex).split('\n').filter(line => !comparisonMetadata(line)).join('\n'), format: mode === 'raw' ? 'markdown-raw' : 'markdown', label: `${page.label || item.title || 'Page'} description`,
            initialDraft: stored?.draft ?? null,
            conflict: Boolean(stored) && stored.baseRevision !== revisionOf(item),
            onReloadLatest: (mine) => reloadLatest(session, item, mine, key),
            onDraft: (draft) => {
                if (editor && !editor.el.isConnected) return;
                if (draft === null) delete session.inlineDrafts[key];
                else session.inlineDrafts[key] = { draft, baseRevision: session.inlineDrafts[key]?.baseRevision ?? baseRevision };
            },
            toast: (message, type) => host.toast?.(message, type),
            save: async (markdown) => {
                const base = session.inlineDrafts[key]?.baseRevision ?? baseRevision;
                const content = withPageDescription(item.content, sourceIndex, markdown);
                const updated = await api(`/workflows/studio/plan-items/${encodeURIComponent(item.id)}`, {
                    method: 'PATCH', body: { content, expected_revision: base },
                });
                Object.assign(item, updated);
                const remaining = session.inlineDrafts[key];
                if (remaining?.draft === markdown) delete session.inlineDrafts[key];
                // This patch changes only the selected description. Drafts based on the same
                // revision can still save against the new revision.
                if (updated.content === content) {
                    for (const [draftKey, draft] of Object.entries(session.inlineDrafts)) {
                        if (draftKey.startsWith(prefix) && draft.baseRevision === base) draft.baseRevision = revisionOf(updated);
                    }
                }
                return updated;
            },
            onSaved: () => {
                if (!editor.el.isConnected && current(session)) renderArtifacts(session);
                controls(session);
            },
        });
        section.append(editor.el);
        section.querySelectorAll('[data-desc-mode]').forEach((button) => {
            button.onclick = () => {
                if (button.getAttribute('aria-pressed') === 'true') return;
                session.descModes[key] = button.dataset.descMode;
                editor.destroy();
                renderArtifacts(session);
                root.querySelector(`[data-desc-mode="${button.dataset.descMode}"]`)?.focus();
            };
        });
        preview.append(section);
        return editor;
    }
    async function applyPageSource(session, item, text, beforeRender, { render = true } = {}) {
        if (item.content_format === 'wire') {
            let errors = [];
            try { errors = (parseWireframe(text).diagnostics || []).filter((d) => d.severity === 'error'); }
            catch (error) { errors = [{ line: 0, message: error?.message || 'Could not read the page outline.' }]; }
            if (errors.length) throw new Error(`Invalid page outline: ${errors.slice(0, 3).map((d) => (d.line ? `line ${d.line}: ${d.message}` : d.message)).join('; ')}`);
        }
        let updated;
        const before = item.content || '';
        try {
            updated = await api(`/workflows/studio/plan-items/${encodeURIComponent(item.id)}`, { method: 'PATCH', body: { content: text, expected_revision: revisionOf(item) } });
        } catch (error) {
            if (error?.status === 409 || isRevisionConflict(error)) {
                throw Object.assign(new Error('This page has a newer revision. Your text is kept here; copy it, then reload the page to see the latest version.'), { status: 409 });
            }
            throw error;
        }
        Object.assign(item, updated);
        recordIfaceEdit(session, item, before);
        beforeRender?.();
        if (render) renderArtifacts(session);
        host.toast?.(updated?.file_sync_error ? 'Applied. The file sync is pending and will retry.' : 'Applied');
    }

    // ---- Interfaces canvas: undo / redo of this tab's saved edits, Add page, page details ----------------
    // Every step is a normal revision-checked PATCH (new revision, server validation); history lives for the
    // browser session only and is dropped when the item changed elsewhere.
    function ifaceHistory(session, item) {
        session.ifaceHistory ||= {};
        return (session.ifaceHistory[item.id] ||= { undo: [], redo: [] });
    }
    function recordIfaceEdit(session, item, before, { keepRedo = false } = {}) {
        if (session.tab !== 'wireframes' || before === (item.content || '')) return;
        const h = ifaceHistory(session, item);
        h.undo.push({ before, after: item.content || '' });
        if (h.undo.length > 50) h.undo.shift();
        if (!keepRedo) h.redo = [];
    }
    async function ifaceStep(session, item, direction) {
        const h = ifaceHistory(session, item);
        const stack = direction === 'undo' ? h.undo : h.redo;
        const step = stack[stack.length - 1];
        if (!step || blocked(session)) return;
        const expected = direction === 'undo' ? step.after : step.before;
        if ((item.content || '') !== expected) {
            h.undo = []; h.redo = [];
            host.toast?.('This page outline changed elsewhere, so undo history was cleared.', 'info');
            renderArtifacts(session);
            return;
        }
        try {
            const updated = await api(`/workflows/studio/plan-items/${encodeURIComponent(item.id)}`, { method: 'PATCH', body: { content: direction === 'undo' ? step.before : step.after, expected_revision: revisionOf(item) } });
            Object.assign(item, updated);
            stack.pop();
            (direction === 'undo' ? h.redo : h.undo).push(step);
            host.toast?.(direction === 'undo' ? 'Undone (saved as a new revision)' : 'Redone (saved as a new revision)');
        } catch (error) {
            host.toast?.(error?.status === 409 || isRevisionConflict(error) ? 'This page outline has a newer revision; reload to see it.' : `Could not ${direction}: ${error?.message || 'unknown error'}`, 'error');
        }
        renderArtifacts(session);
    }
    function addPageDrawer(session, item, { label = '', route = '', endpoint = false, opener = document.activeElement, linkFrom = null, pinAt = null } = {}) {
        const isShot = !endpoint && isStoryboardWorkspace(session);
        const noun = isShot ? 'shot' : 'page';
        const Noun = isShot ? 'Shot' : 'Page';
        const title = endpoint ? 'Add endpoint' : (linkFrom ? `Branch ${noun} from "${linkFrom.label}"` : (label ? `Create ${noun} spec` : `Add ${noun}`));
        const { drawer, close } = openDrawer({ title, opener, className: 'iface-add-drawer', html: `
            <form class="iface-add-form">
                <label>${endpoint ? 'Endpoint name' : `${Noun} name`}<input name="label" required maxlength="80" placeholder="${isShot ? 'e.g. S05 Closing CTA (7.0s-9.0s)' : ''}" value="${esc(label)}" autocomplete="off"></label>
                <label>${isShot ? 'Shot path' : 'Route'}<input name="route" ${endpoint ? 'required' : ''} maxlength="200" placeholder="${endpoint ? '/api/items' : (isShot ? '/shot/05-closing' : '/example')}" value="${esc(route)}" autocomplete="off"></label>
                ${endpoint ? `<label>Method<select name="method">${HTTP_METHODS.map(method => `<option>${method}</option>`).join('')}</select></label>` : ''}
                <footer class="plan-drawer-foot"><p class="plan-drawer-error" role="alert" hidden></p>
                    <button type="button" class="header-button plan-drawer-cancel">Cancel</button>
                    <button type="submit" class="header-button primary">${label && !endpoint ? `Create ${noun}` : title}</button></footer>
            </form>` });
        const form = drawer.querySelector('form');
        const error = drawer.querySelector('.plan-drawer-error');
        drawer.querySelector('.plan-drawer-cancel').onclick = close;
        setTimeout(() => form.elements.label.focus(), 30);
        form.onsubmit = async (event) => {
            event.preventDefault();
            const name = form.elements.label.value.trim();
            if (!name) return;
            const submit = form.querySelector('[type=submit]');
            submit.disabled = true;
            try {
                let taken = [];
                try { taken = (parseWireframe(item?.content || '').screens || []).map((s) => s.attrs?.id).filter(Boolean); } catch { taken = []; }
                const id = slugId(name, taken);
                const sidecar = readSidecar(item?.content || '', 'wire');
                const body = (sidecar.error ? (item?.content || '') : sidecar.body).replace(/\s+$/, '');
                const route = form.elements.route.value.trim();
                if (endpoint && !/^\/(?!\/)[^\s\\#]*$/.test(route)) throw new Error('Use a local endpoint route, such as /api/items.');
                const source = endpoint
                    ? `screen ${JSON.stringify(name)} id=${id} layer=ajax method=${form.elements.method.value} route=${JSON.stringify(route)}\n`
                    : newScreenSource({ label: name, route, id });
                const added = `${body ? `${body}\n` : ''}${source}`;
                let content = !sidecar.error && Object.keys(sidecar.nodes).length ? writeSidecar(added, 'wire', sidecar.nodes) : added;
                if (linkFrom?.screenId) {
                    const parsedNext = parseWireframe(content).screens || [];
                    const srcScreen = parsedNext.find((s) => s.id === linkFrom.screenId || s.attrs?.id === linkFrom.screenId);
                    if (srcScreen) {
                        const links = { ...(linkFrom.links || {}), [id]: '' };
                        const updated = updateNodeMeta(content, 'wire', {
                            key: srcScreen.attrs?.id || srcScreen.id,
                            line: srcScreen.line,
                            label: srcScreen.label,
                            patch: { links },
                        });
                        content = updated.content;
                    }
                }
                if (pinAt && Number.isFinite(pinAt.x) && Number.isFinite(pinAt.y)) {
                    session.ifaceLayout = { ...(session.ifaceLayout || {}), [id]: { x: pinAt.x, y: pinAt.y, pinned: true } };
                    api(path(session, '/interface-layout'), { method: 'PUT', body: { nodes: session.ifaceLayout } }).catch(() => {});
                }
                if (!item) {
                    const created = await api(path(session, '/items'), { method: 'POST', body: { item_type: 'wireframe', title: 'Interfaces', content_format: 'wire', content } });
                    session.workspace.items = [...(session.workspace.items || []), created];
                    session.selection.wireframes = created.id;
                    close();
                    if (current(session)) renderArtifacts(session);
                    return;
                }
                let opened = false;
                await applyPageSource(session, item, content, () => {
                    if (endpoint) delete (session.openPage || {})[item.id];
                    if (!label || endpoint || !current(session) || session.tab !== 'wireframes' || selected(session) !== item
                        || !drawer.closest('.plan-drawer-backdrop.open')) return;
                    const screen = parseWireframe(item.content).screens.find((entry) => entry.attrs.id === id);
                    if (!screen) return;
                    (session.openPage ||= {})[item.id] = screen.id;
                    (session.pageLayers ||= {})[item.id] = 'planning';
                    opened = true;
                });
                close();
                if (opened) {
                    root.querySelector('.plan-detail-body').scrollTop = 0;
                    root.querySelector('[data-iface-back]')?.focus({ preventScroll: true });
                }
            } catch (e) {
                error.textContent = e?.message || (endpoint ? 'Could not add the endpoint.' : 'Could not add the page.');
                error.hidden = false;
                submit.disabled = false;
            }
        };
    }
    function ifaceLinks(model, label, keys) {
        const links = keys.map(key => model.byKey.get(key))
            .filter(Boolean)
            .sort((a, b) => a.label.localeCompare(b.label, undefined, { numeric: true }) || a.route.localeCompare(b.route));
        if (!links.length) return '';
        return `<div class="iface-page-links" role="group" aria-label="${label}">
            <h5>${label}</h5><ul>${links.map(page => `<li><button type="button" data-iface-follow="${esc(page.key)}">
                <strong>${esc(page.label)}</strong>${page.route ? `<small>${esc(page.route)}</small>` : ''}
            </button></li>`).join('')}</ul></div>`;
    }
    function parseFracSections(content) {
        const text = String(content || '');
        const re = /^(#{1,4}\s+)(FR-(\d+))\b([^\n]*)$/gm;
        const hits = [];
        let m;
        while ((m = re.exec(text)) !== null) {
            hits.push({ index: m.index, prefix: m[1], id: m[2], num: Number(m[3]), title: m[4].trim().replace(/^[:\-\s]+/, '') });
        }
        const sections = hits.map((hit, i) => {
            const end = i + 1 < hits.length ? hits[i + 1].index : text.length;
            const block = text.slice(hit.index, end).trimEnd();
            const routeMatch = /\bRoute\s+`?(\/[^\s`]+)`?/i.exec(block);
            return { ...hit, end, block, route: routeMatch ? sitemapRouteKey(routeMatch[1]) : '' };
        });
        return {
            preamble: hits.length ? text.slice(0, hits[0].index).trimEnd() : text.trimEnd(),
            sections: sections.sort((a, b) => a.num - b.num),
            rawSections: sections,
        };
    }

    function fracItemFor(session) {
        return (session?.workspace?.items || []).find((row) => row.item_type === 'frac') || null;
    }

    function fracMatchesForPage(session, route, label) {
        const frac = fracItemFor(session);
        if (!frac) return [];
        const { sections } = parseFracSections(frac.content || '');
        const normRoute = sitemapRouteKey(route || '');
        const normLabel = String(label || '').trim().toLowerCase();
        return sections.filter((s) => (normRoute && s.route === normRoute) || (normLabel && s.title.toLowerCase() === normLabel));
    }

    function scaffoldPageFrac(nextNum, label, route, page) {
        const id = `FR-${String(nextNum).padStart(3, '0')}`;
        const title = String(label || 'Page').trim() || 'Page';
        const r = route || '/';
        const fields = [];
        const walk = (n) => {
            if (!n) return;
            if (['input', 'textarea', 'select'].includes(n.type) && (n.label || n.attrs?.label) && fields.length < 4) {
                fields.push(n.label || n.attrs.label);
            }
            for (const c of n.children || []) walk(c);
        };
        walk(page);
        const lines = [
            `## ${id} ${title}`,
            '',
            `Route \`${r}\``,
            '',
            `- AC-${String(nextNum).padStart(3, '0')}.1: Given the intended actor and access rules, when \`${r}\` is opened, then the ${title} view loads cleanly without errors.`,
        ];
        if (fields.length) {
            lines.push(`- AC-${String(nextNum).padStart(3, '0')}.2: Given valid input for ${fields.map(f => `\`${f}\``).join(', ')}, when the form is submitted, then the action succeeds and confirms the result.`);
            lines.push(`- AC-${String(nextNum).padStart(3, '0')}.3: Given invalid or missing required fields, when submitted, then inline validation errors appear beside each invalid field.`);
        } else {
            lines.push(`- AC-${String(nextNum).padStart(3, '0')}.2: Given the primary user actions on ${title}, when triggered, then each action produces its expected state change and feedback.`);
        }
        return lines.join('\n');
    }

    function openRouteInInterfaces(session, route) {
        const norm = sitemapRouteKey(route || '');
        if (!norm) return false;
        const flow = (session?.workspace?.items || []).find((row) => row.item_type === 'flows' && row.content_format === 'wire');
        if (!flow) return false;
        const parsed = parseWireframe(flow.content || '');
        const screen = (parsed.screens || []).find((s) => sitemapRouteKey(s.attrs?.route || '') === norm);
        if (!screen) return false;
        session.tab = 'wireframes';
        session.selection.wireframes = flow.id;
        session.openPage ||= {};
        session.openPage[flow.id] = screen.id;
        session.openScreenKey ||= {};
        session.openScreenKey[flow.id] = screen.attrs?.id || slugId(screen.label || norm);
        session.pageLayers ||= {};
        session.pageLayers[flow.id] = 'compare';
        planBar()?.querySelector('[data-plan-tab="wireframes"]')?.click();
        renderArtifacts(session);
        return true;
    }

    const FALLBACK_FRAME_MODELS = [
        { id: 'pixazo:sdxl-base', name: 'Pixazo · SDXL Base 1.0', cost_usd: 0, cost_label: '$0.00 (Free)', supports_refs: false, available: true, notes: 'Free fast draft (text-to-image only).' },
        { id: 'ollama:x/flux2-klein:latest', name: 'Ollama Local · Flux2 Klein', cost_usd: 0, cost_label: '$0.00 (Local)', supports_refs: false, available: true, notes: 'Runs locally via Ollama ($0).' },
        { id: 'openai:gpt-image-1-mini:low', name: 'OpenAI · GPT Image 1 Mini (low)', cost_usd: 0.005, cost_label: '~$0.005 / frame', supports_refs: true, available: true, notes: 'Cheapest paid model with reference-image consistency.' },
        { id: 'openai:gpt-image-1:low', name: 'OpenAI · GPT Image 1 (low)', cost_usd: 0.011, cost_label: '~$0.011 / frame', supports_refs: true, available: true, notes: 'Fast OpenAI reference-image edit.' },
        { id: 'kie:nano-banana-pro', name: 'Kie.ai · Nano Banana Pro', cost_usd: 0.02, cost_label: '~$0.020 / frame', supports_refs: true, available: true, notes: 'Cutroom / Kie.ai Nano Banana Pro keyframe model.' },
        { id: 'pixazo:nano-banana-2', name: 'Pixazo · Nano Banana 2', cost_usd: 0.03, cost_label: '~$0.030 / frame', supports_refs: false, available: true, notes: 'Closest visual match to Nano Banana style.' },
        { id: 'openrouter:google/gemini-2.5-flash-image-preview', name: 'OpenRouter · Gemini 2.5 Flash Image', cost_usd: 0.039, cost_label: '~$0.039 / frame', supports_refs: true, available: true, notes: 'Strong character/style continuity with image refs.' },
        { id: 'openai:gpt-image-1:medium', name: 'OpenAI · GPT Image 1 (medium)', cost_usd: 0.042, cost_label: '~$0.042 / frame', supports_refs: true, available: true, notes: 'High-detail OpenAI render with reference-image locks.' },
    ];
    function parseShotTiming(node, itemContent) {
        const key = node?.screenKey || node?.key || '';
        const sidecar = readSidecar(itemContent || '', 'wire');
        const meta = (sidecar.nodes && key && sidecar.nodes[key]) || {};
        if (meta.start_s != null && meta.end_s != null) {
            return { start_s: Number(meta.start_s), end_s: Number(meta.end_s), meta };
        }
        const m = /\((\d+(?:\.\d+)?)s\s*-\s*(\d+(?:\.\d+)?)s\)/i.exec(node?.label || '');
        if (m) return { start_s: Number(m[1]), end_s: Number(m[2]), meta };
        return { start_s: 0.0, end_s: 2.0, meta };
    }
    function fmtSec(n) {
        const v = Number(n);
        if (!Number.isFinite(v)) return '0.0';
        return Number.isInteger(v * 10) ? v.toFixed(1) : v.toFixed(2).replace(/0$/, '');
    }
    async function saveShotTiming(session, item, node, startS, endS) {
        const s = Number(startS), e = Number(endS);
        if (!Number.isFinite(s) || !Number.isFinite(e) || s < 0 || e <= s) {
            throw new Error('End time must be greater than start time (both >= 0).');
        }
        const content = item?.content || '';
        const key = node?.screenKey || node?.key || '';
        const rangeStr = `${fmtSec(s)}s-${fmtSec(e)}s`;
        const baseTitle = String(node.label || '').replace(/\s*\(\d+(?:\.\d+)?s\s*-\s*\d+(?:\.\d+)?s\)\s*$/i, '').trim();
        const nextTitle = `${baseTitle} (${rangeStr})`;
        const lines = content.split('\n');
        const parsed = parseWireframe(content);
        const screen = (parsed.sourceScreens || []).find((sc) => String(sc.id) === String(node.screenId) || sc.attrs?.id === key);
        if (screen && lines[screen.line - 1] != null) {
            lines[screen.line - 1] = lines[screen.line - 1].replace(/^(\s*screen\s+)"[^"]*"/, `$1${JSON.stringify(nextTitle)}`);
            // Also refresh any header timing string inside the next 5 lines of this screen.
            for (let i = screen.line; i < Math.min(lines.length, screen.line + 6); i += 1) {
                if (/^\s*screen\b/.test(lines[i])) break;
                lines[i] = lines[i].replace(/\d+(?:\.\d+)?s\s*-\s*\d+(?:\.\d+)?s/i, rangeStr);
            }
        }
        const updatedBody = lines.join('\n');
        const sidecar = readSidecar(updatedBody, 'wire');
        const nodes = { ...(sidecar.nodes || {}) };
        if (key) nodes[key] = { ...(nodes[key] || {}), start_s: s, end_s: e };
        const finalContent = writeSidecar(sidecar.body, 'wire', nodes);
        await applyPageSource(session, item, finalContent);
        host.toast?.(`Updated timing to ${rangeStr} (${(e - s).toFixed(2)}s).`, 'success');
    }
    // Storyboard frame cards: the manual frame order and the shot details modal are saved on the board itself (page text +
    // its flow-meta sidecar) through the normal page save, one at a time so each save sees the latest revision.
    function frameScreen(content, node) {
        const key = node?.screenKey || node?.key || '';
        return (parseWireframe(content).sourceScreens || []).find((sc) => String(sc.id) === String(node.screenId) || sc.attrs?.id === key) || null;
    }
    function queueFrameSave(session, item, node, work) {
        session.ifaceFocusKey = node?.key || null;
        const run = (session.ifaceFrameSaves || Promise.resolve()).catch(() => {}).then(work);
        session.ifaceFrameSaves = run.catch(() => {});
        return run.catch((error) => {
            session.ifaceFocusKey = null;
            host.toast?.(error?.message || 'Could not save the frame change.', 'error');
            throw error;
        });
    }
    async function saveFrameMeta(session, item, node, patch, { focus = true } = {}) {
        return queueFrameSave(session, item, focus ? node : null, async () => {
            const screen = frameScreen(item.content || '', node);
            const key = screen?.attrs?.id || node.screenKey;
            const next = screen && !screen.attrs?.id ? updateNodeMeta(item.content, 'wire', { screenLine: screen.line, patch }) : updateNodeMeta(item.content, 'wire', { key, patch });
            await applyPageSource(session, item, next.content);
        });
    }
    async function saveFrameOrder(session, item, orderedNodes) {
        return queueFrameSave(session, item, null, async () => {
            let text = item.content || '';
            const lines = new Map();
            for (const node of orderedNodes) lines.set(node.key, frameScreen(item.content || '', node));
            orderedNodes.forEach((node, index) => {
                const screen = lines.get(node.key);
                const patch = { order: index };
                text = screen && !screen.attrs?.id
                    ? updateNodeMeta(text, 'wire', { screenLine: screen.line, patch }).content
                    : updateNodeMeta(text, 'wire', { key: screen?.attrs?.id || node.screenKey, patch }).content;
            });
            await applyPageSource(session, item, text);
        });
    }
    // ---- Film bible (video plans, Documents tab) ------------------------------------------------------
    // Editor: the existing document editor (inline or Markdown mode from the Documents bar) with its Save.
    // Below it: References (add an image via /attachments, pick an Assets-tab slot, or paste a generative
    // output link) and a simple version list from .planning/history/film-bible/.
    // Rich editor view: the reference list lines (and an empty "## References" heading) are shown once, as the
    // References list with thumbnails below. They stay in the markdown source and in Markdown mode.
    function hideFilmBibleReferenceSource(editorEl) {
        const text = editorEl.querySelector('.plan-inline-text');
        if (!text) return;
        const blocks = [...text.children];
        blocks.forEach((block) => {
            if (block.classList.contains('md-e-item') && /^\s*(Image|Asset|Link):\s*.+\s\|\s*\S+\s*$/i.test(block.textContent)) {
                block.classList.add('plan-film-ref-source');
            }
        });
        blocks.forEach((block, i) => {
            if (!block.classList.contains('md-e-h2') || !/^references$/i.test(block.textContent.trim())) return;
            let empty = true;
            for (let j = i + 1; j < blocks.length; j += 1) {
                const next = blocks[j];
                if (/md-e-h[1-2]\b/.test(next.className)) break;
                if (next.classList.contains('md-e-gap')) continue;
                if (!next.classList.contains('plan-film-ref-source')) { empty = false; break; }
            }
            if (empty) block.classList.add('plan-film-ref-heading');
        });
    }

    function filmBibleThumb(session, ref) {
        if (ref.kind === 'asset') {
            const slotId = String(ref.target || '').replace(/^asset-slot:/, '');
            const entry = session.planSetup?.assets?.[slotId] || {};
            if (entry.asset_id) return `/api${path(session, `/attachments/${encodeURIComponent(entry.asset_id)}`)}`;
            if (entry.screen_key) return `/api${path(session, `/interface-shots/${encodeURIComponent(entry.screen_key)}`)}?thumb=1`;
            return '';
        }
        const url = safeReferenceUrl(ref.target);
        return url && looksLikeImageUrl(url) ? url : '';
    }

    function filmBibleReferencesHtml(session, markdown) {
        const refs = parseReferences(markdown);
        const slots = ASSET_SLOTS.map((slot) => `<option value="${esc(slot.id)}">${esc(slot.label)}</option>`).join('');
        const rows = refs.map((ref) => {
            const thumb = filmBibleThumb(session, ref);
            const kindLabel = { image: 'Image', asset: 'Assets slot', link: 'Generative output' }[ref.kind] || 'Link';
            const href = ref.kind === 'asset' ? '' : safeReferenceUrl(ref.target);
            const name = href
                ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(ref.name)}</a>`
                : `<span>${esc(ref.name)}</span>`;
            return `<li class="plan-film-ref" data-film-ref-line="${ref.line}">
                <span class="plan-film-ref-thumb">${thumb ? `<img src="${esc(thumb)}" alt="" loading="lazy">` : ''}</span>
                <span class="plan-film-ref-text">${name}<small class="plan-setup-help">${esc(kindLabel)}</small></span>
                <button type="button" class="header-button" data-film-ref-remove aria-label="Remove reference ${esc(ref.name)}">Remove</button>
            </li>`;
        }).join('');
        return `<section class="plan-film-section" aria-labelledby="plan-film-refs-title">
            <h4 id="plan-film-refs-title">References</h4>
            ${refs.length ? `<ul class="plan-film-refs">${rows}</ul>` : '<p class="plan-setup-help">No references yet.</p>'}
            <div class="plan-film-ref-add">
                <label class="header-button plan-asset-file">Add image<input type="file" accept="image/png,image/jpeg,image/webp,image/gif" data-film-ref-image aria-label="Add reference image"></label>
                <span class="plan-film-ref-slot">
                    <select data-film-ref-slot aria-label="Assets slot">${slots}</select>
                    <button type="button" class="header-button" data-film-ref-add-slot>Add slot</button>
                </span>
                <span class="plan-film-ref-link">
                    <input type="url" data-film-ref-link placeholder="Paste a generative output link" aria-label="Generative output link">
                    <button type="button" class="header-button" data-film-ref-add-link>Add link</button>
                </span>
            </div>
            <p class="plan-film-ref-error plan-setup-help" data-film-ref-error role="alert" hidden></p>
        </section>`;
    }

    function filmBibleVersionsHtml(history) {
        if (history === null) return '<p class="plan-setup-help">Loading versions…</p>';
        if (!history.length) return '<p class="plan-setup-help">No saved versions yet.</p>';
        return `<ol class="plan-film-versions">${history.map((row) => `<li><span>${esc(formatVersionTime(row.saved_at))}</span>${row.revision ? `<small class="plan-setup-help">Version ${esc(row.revision)}</small>` : ''}</li>`).join('')}</ol>`;
    }

    function mountFilmBible(session, preview) {
        const state = (session.filmBible ||= { loaded: false, loading: false, content: '', hash: '', exists: false, history: null, error: '' });
        if (!state.loaded && !state.loading) {
            state.loading = true;
            Promise.all([
                api(path(session, '/film-bible')),
                api(path(session, '/film-bible/history')).catch(() => ({ items: [] })),
            ]).then(([bible, history]) => {
                state.content = typeof bible?.content === 'string' ? bible.content : '';
                state.hash = bible?.hash || '';
                state.exists = Boolean(bible?.exists);
                state.history = Array.isArray(history?.items) ? history.items : [];
                state.error = '';
                state.loaded = true;
            }).catch((err) => {
                state.error = err?.status === 404 || /not found/i.test(err?.message || '')
                    ? 'The film bible is not available yet. Restart Decisions to load it.'
                    : (err?.message || 'Could not load the film bible.');
                state.loaded = true;
            }).finally(() => {
                state.loading = false;
                if (current(session) && session.tab === 'requirements' && isFilmBibleDoc(selected(session))) renderArtifacts(session);
            });
        }
        if (!state.loaded) {
            preview.innerHTML = '<div class="plan-document"><p>Loading film bible…</p></div>';
            return;
        }
        if (state.error) {
            preview.innerHTML = `<div class="plan-document"><p>${esc(state.error)}</p></div>`;
            return;
        }
        session.inlineDrafts ||= {};
        const draftKey = FILM_BIBLE_ID;
        const stored = session.inlineDrafts[draftKey] ?? null;
        const raw = docMode() === 'raw';
        const wrap = document.createElement('div');
        wrap.className = 'plan-film-bible';
        preview.replaceChildren(wrap);
        let editor;
        editor = createInlineEditor({
            value: state.content,
            format: raw ? 'markdown-raw' : 'markdown',
            label: 'Film bible',
            initialDraft: stored?.draft ?? null,
            conflict: Boolean(stored?.baseHash) && stored.baseHash !== state.hash,
            onReloadLatest: () => {
                delete session.inlineDrafts[draftKey];
                state.loaded = false;
                renderArtifacts(session);
            },
            onDraft: (draft) => {
                if (editor && !editor.el.isConnected) return;
                if (draft === null) delete session.inlineDrafts[draftKey];
                else session.inlineDrafts[draftKey] = { draft, baseHash: session.inlineDrafts[draftKey]?.baseHash ?? state.hash };
            },
            toast: (message, type) => host.toast?.(message, type),
            save: async (content) => {
                const expected = session.inlineDrafts[draftKey]?.baseHash ?? state.hash;
                const saved = await api(path(session, '/film-bible'), { method: 'PUT', body: { content, expected_hash: expected || undefined } });
                state.content = typeof saved?.content === 'string' ? saved.content : content;
                state.hash = saved?.hash || state.hash;
                state.exists = true;
                delete session.inlineDrafts[draftKey];
                try {
                    const history = await api(path(session, '/film-bible/history'));
                    state.history = Array.isArray(history?.items) ? history.items : state.history;
                } catch { /* version list keeps its last known entries */ }
                return saved;
            },
            onSaved: () => { if (current(session)) renderArtifacts(session); },
        });
        wrap.append(editor.el);
        hideFilmBibleReferenceSource(editor.el);
        const currentText = () => editor.value;
        const extras = document.createElement('div');
        extras.className = 'plan-film-extras';
        extras.innerHTML = `${filmBibleReferencesHtml(session, stored?.draft ?? state.content)}
            <section class="plan-film-section" aria-labelledby="plan-film-versions-title">
                <h4 id="plan-film-versions-title">Versions</h4>
                ${filmBibleVersionsHtml(state.history)}
            </section>`;
        // Same scroll area as the text, so References and Versions sit under the bible and the Save footer stays at the bottom.
        (editor.el.querySelector('.plan-inline-body') || wrap).append(extras);

        const replaceDraft = (next) => {
            if (next === state.content) delete session.inlineDrafts[draftKey];
            else session.inlineDrafts[draftKey] = { draft: next, baseHash: session.inlineDrafts[draftKey]?.baseHash ?? state.hash };
            renderArtifacts(session);
        };
        const showRefError = (message) => {
            const el = extras.querySelector('[data-film-ref-error]');
            if (!el) return;
            el.textContent = message || '';
            el.hidden = !message;
        };
        extras.querySelector('[data-film-ref-image]')?.addEventListener('change', async (event) => {
            const input = event.currentTarget;
            const file = input.files?.[0];
            if (!file) return;
            const before = currentText();
            input.disabled = true;
            try {
                const body = new FormData();
                body.append('file', file);
                const asset = await api(path(session, '/attachments'), { method: 'POST', body });
                const url = `/api${path(session, `/attachments/${encodeURIComponent(asset.id)}`)}`;
                replaceDraft(addReference(before, { kind: 'image', name: asset.name || file.name, target: url }));
            } catch (err) {
                showRefError(err?.message || 'Could not upload the image.');
                input.disabled = false;
            }
        });
        extras.querySelector('[data-film-ref-add-slot]')?.addEventListener('click', () => {
            const slotId = extras.querySelector('[data-film-ref-slot]')?.value;
            const slot = ASSET_SLOTS.find((entry) => entry.id === slotId);
            if (!slot) return;
            replaceDraft(addReference(currentText(), { kind: 'asset', name: slot.label, target: `asset-slot:${slot.id}` }));
        });
        extras.querySelector('[data-film-ref-add-link]')?.addEventListener('click', () => {
            const input = extras.querySelector('[data-film-ref-link]');
            const url = safeReferenceUrl(input?.value);
            if (!url) { showRefError('Paste a link that starts with http:// or https://.'); return; }
            let name = url;
            try { name = new URL(url, window.location.origin).pathname.split('/').filter(Boolean).pop() || url; } catch { /* keep the url as the name */ }
            replaceDraft(addReference(currentText(), { kind: 'link', name, target: url }));
        });
        extras.querySelectorAll('[data-film-ref-remove]').forEach((button) => {
            button.addEventListener('click', () => {
                const line = Number(button.closest('[data-film-ref-line]')?.dataset.filmRefLine);
                replaceDraft(removeReference(currentText(), line));
            });
        });
    }

    // Assets tab, video plans: the four vault slots (environment .blend, character sheets, audio track, palette) with
    // attach/upload, Generate and status. Same upload and generate routes the old Setup slots used.
    function renderVideoAssets(session, panel) {
        const cfg = session.planSetup || {};
        panel.innerHTML = `<div class="plan-setup-wrap">
            <section class="plan-setup-assets plan-video-assets" data-video-assets aria-label="Assets">
                ${ASSET_SLOTS.map((slot) => {
                    const entry = (cfg.assets || {})[slot.id];
                    const canGenerate = slot.kind === 'image';
                    const hasAsset = Boolean(entry?.asset_id || entry?.screen_key);
                    let previewHtml = '';
                    if (slot.kind === 'image' && hasAsset) {
                        const src = entry.screen_key
                            ? `/api${path(session, `/interface-shots/${encodeURIComponent(entry.screen_key)}`)}?thumb=1`
                            : `/api${path(session, `/attachments/${encodeURIComponent(entry.asset_id)}`)}`;
                        previewHtml = `<img class="plan-asset-thumb" src="${esc(src)}" alt="${esc(slot.label)}" loading="lazy">`;
                    } else if (slot.kind === 'audio' && entry?.asset_id) {
                        const src = `/api${path(session, `/attachments/${encodeURIComponent(entry.asset_id)}`)}`;
                        previewHtml = `<audio class="plan-asset-audio" controls preload="metadata" src="${esc(src)}" aria-label="${esc(slot.label)}"></audio>`;
                    }
                    return `<div class="plan-setup-asset" data-asset-slot="${slot.id}">
                        ${previewHtml}
                        <div class="plan-setup-asset-name"><strong>${esc(slot.label)}</strong><small class="plan-setup-help" data-asset-status>${esc(assetStatusText(entry))}</small></div>
                        <div class="plan-setup-asset-actions">
                            <label class="header-button plan-asset-file">${hasAsset ? 'Replace' : 'Choose file'}<input type="file" accept="${esc(slot.accept)}" data-asset-file aria-label="Upload ${esc(slot.label)}"></label>
                            ${canGenerate ? '<button type="button" class="header-button" data-asset-generate>Generate</button>' : ''}
                            ${hasAsset ? `<button type="button" class="header-button" data-asset-remove aria-label="Remove ${esc(slot.label)}">Remove</button>` : ''}
                        </div>
                    </div>`;
                }).join('')}
            </section>
        </div>`;
        wireSetupAssets(session, panel, cfg);
    }
    function assetStatusText(entry) {
        if (entry?.screen_key) return `Generated image${entry.name ? ` · ${entry.name}` : ''}`;
        return entry?.asset_id ? (entry.name || 'Attached') : 'Not attached yet';
    }
    // Upload and Generate for each asset slot. Uploads use the plan attachments endpoint; the slot -> file mapping is
    // saved in the workspace setup (plan-setup.json "assets"). Generate never spends on its own: the first click only
    // shows the cheapest available model and its cost, the second click generates.
    function wireSetupAssets(session, form, cfg) {
        const saveAssets = async (slotId, entry) => {
            const assets = { ...((session.planSetup || cfg).assets || {}) };
            if (entry) assets[slotId] = entry;
            else delete assets[slotId];
            const saved = await api(path(session, '/setup'), { method: 'PUT', body: { assets } });
            session.planSetup = { ...(session.planSetup || cfg), assets: saved?.assets || assets };
            renderVideoAssets(session, form);
        };
        form.querySelectorAll('[data-asset-slot]').forEach((row) => {
            const slot = ASSET_SLOTS.find((entry) => entry.id === row.dataset.assetSlot);
            const fileInput = row.querySelector('[data-asset-file]');
            const genBtn = row.querySelector('[data-asset-generate]');
            const removeBtn = row.querySelector('[data-asset-remove]');
            removeBtn?.addEventListener('click', async () => {
                removeBtn.disabled = true;
                try {
                    await saveAssets(slot.id, null);
                    host.toast?.(`${slot.label}: removed.`, 'success');
                } catch (err) {
                    removeBtn.disabled = false;
                    host.toast?.(err?.message || `Could not remove ${slot.label}.`, 'error');
                }
            });
            fileInput?.addEventListener('change', async () => {
                const file = fileInput.files?.[0];
                if (!file) return;
                fileInput.disabled = true;
                try {
                    const body = new FormData();
                    body.append('file', file);
                    const asset = await api(path(session, '/attachments'), { method: 'POST', body });
                    await saveAssets(slot.id, { name: asset.name || file.name, asset_id: asset.id });
                    host.toast?.(`${slot.label}: attached ${asset.name || file.name}.`, 'success');
                } catch (err) {
                    host.toast?.(err?.message || `Could not attach ${slot.label}.`, 'error');
                } finally {
                    fileInput.disabled = false;
                    fileInput.value = '';
                }
            });
            if (slot.kind !== 'image' || !genBtn) return;
            let estimate = null;
            const reset = () => { estimate = null; genBtn.textContent = 'Generate'; };
            genBtn.addEventListener('blur', () => { if (!genBtn.disabled) reset(); });
            genBtn.addEventListener('click', async () => {
                const request = { asset_slot: slot.id, board_consistency: session.planSetup?.notes || '' };
                genBtn.disabled = true;
                try {
                    if (!estimate) {
                        const res = await api(path(session, '/regenerate-frame'), { method: 'POST', body: { ...request, dry_run: true } });
                        if (!res?.available) throw new Error('No image model is configured in Settings yet.');
                        estimate = res;
                        genBtn.textContent = `Confirm: ${res.model_name} ${res.cost_label}`;
                        return;
                    }
                    const chosen = estimate;
                    genBtn.textContent = `Generating via ${chosen.model_name}…`;
                    const res = await api(path(session, '/regenerate-frame'), { method: 'POST', body: { ...request, model_id: chosen.model_id, dry_run: false } });
                    await saveAssets(slot.id, { name: res.model_name || chosen.model_name || '', screen_key: `asset_${slot.id}` });
                    host.toast?.(`Generated ${slot.label} via ${res.model_name || chosen.model_name} (${res.cost_label || chosen.cost_label}).`, 'success');
                    reset();
                } catch (err) {
                    reset();
                    host.toast?.(err?.message || `Could not generate ${slot.label}.`, 'error');
                } finally {
                    genBtn.disabled = false;
                }
            });
        });
    }
    // Double-click on a storyboard frame: one modal with the frame's picture and every field it stores
    // (caption, prompt/direction note, start and end seconds, model, linked assets). Saved in one revision through the normal page save.
    async function saveShotDetails(session, item, node, values) {
        return queueFrameSave(session, item, null, async () => {
            const start = Number(values.start_s), end = Number(values.end_s);
            if (!Number.isFinite(start) || !Number.isFinite(end) || start < 0 || end <= start) throw new Error('End time must be greater than start time (both >= 0).');
            const caption = String(values.caption || '').replace(/["\r\n]+/g, ' ').trim();
            if (!caption) throw new Error('A frame caption cannot be empty.');
            const screen = frameScreen(item.content || '', node);
            const lines = String(item.content || '').split('\n');
            const match = screen && /^(\s*screen\s+)"([^"]*)"/.exec(lines[screen.line - 1] || '');
            if (!match) throw new Error('This frame has no editable caption in the board text.');
            const timing = parseShotTiming(node, item.content || '');
            const suffixRe = /\s*\(\d+(?:\.\d+)?s\s*-\s*\d+(?:\.\d+)?s\)\s*$/i;
            const timingChanged = start !== timing.start_s || end !== timing.end_s;
            const rangeStr = `${fmtSec(start)}s-${fmtSec(end)}s`;
            const title = (suffixRe.test(match[2]) || timingChanged) ? `${caption} (${rangeStr})` : caption;
            lines[screen.line - 1] = lines[screen.line - 1].replace(/^(\s*screen\s+)"[^"]*"/, `$1${JSON.stringify(title)}`);
            if (timingChanged) {
                for (let i = screen.line; i < Math.min(lines.length, screen.line + 6); i += 1) {
                    if (/^\s*screen\b/.test(lines[i])) break;
                    lines[i] = lines[i].replace(/\d+(?:\.\d+)?s\s*-\s*\d+(?:\.\d+)?s/i, rangeStr);
                }
            }
            const refs = Array.isArray(values.refs) ? [...new Set(values.refs.map(String))].slice(0, 12) : null;
            const patch = { note: String(values.note || '').trim() || null, start_s: start, end_s: end, model: String(values.model || '').trim().slice(0, 120) || null };
            if (refs) patch.refs = refs;
            for (const field of ['start_frame', 'mid_frame', 'end_frame', 'end_hold', 'content_type', 'fade_in', 'fade_out', 'join']) {
                if (Object.hasOwn(values, field)) patch[field] = values[field] ?? null;
            }
            const text = screen.attrs?.id
                ? updateNodeMeta(lines.join('\n'), 'wire', { key: screen.attrs.id, patch }).content
                : updateNodeMeta(lines.join('\n'), 'wire', { screenLine: screen.line, patch }).content;
            await applyPageSource(session, item, text);
        });
    }
    // Double-click on a frame opens shot-modal.js with this board's data. The modal only calls back here to save or to
    // regenerate (the existing /regenerate-frame route, with the model picked in its dropdown).
    async function openShotModal(session, item, node, canvasEl, model, opener) {
        const timeline = opener?.closest('.shot-tl');
        const request = (session.shotModalRequest || 0) + 1;
        session.shotModalRequest = request;
        const key = node.key;
        const screenKey = node.screenKey || node.key;
        const timing = parseShotTiming(node, item?.content || '');
        const caption = String(node.label || '').replace(/\s*\(\d+(?:\.\d+)?s\s*-\s*\d+(?:\.\d+)?s\)\s*$/i, '');
        const stored = readSidecar(item?.content || '', 'wire').nodes[screenKey] || {};
        const [models, status, setup] = await Promise.all([
            frameModels(session),
            api(path(session, '/interface-shots')).catch(() => ({})),
            session.planSetup || api(path(session, '/setup')).catch(() => null),
        ]);
        if (!current(session)) return;
        session.planSetup ||= setup;
        const images = Object.entries(status.shots || {}).map(([id, row]) => {
            const shotLabel = model?.nodes?.find((n) => n.screenKey === id)?.label;
            const capture = /^intro_(.+)_f(\d+)$/.exec(id);
            const captureLabel = capture && `${capture[1][0].toUpperCase()}${capture[1].slice(1).replaceAll('_', ' ')} · f${capture[2]}`;
            return { id, label: shotLabel?.replace(/\s*\(\d+(?:\.\d+)?s\s*-\s*\d+(?:\.\d+)?s\)\s*$/i, '') || captureLabel || row.name || id,
                thumb: row.thumb, name: row.name };
        });
        const baseFrame = matchSavedShot(status, { ...node, startFrame: '' });
        const readFrameRecord = async (imageKey) => {
            if (!imageKey) return {};
            const dir = String(session.workspace?.root_path || '').split('/').filter(Boolean).at(-1) || '.planning';
            for (const folder of new Set([dir, '.planning', 'planning'])) {
                try {
                    const res = await api(path(session, `/project-file?path=${encodeURIComponent(`${folder}/${imageKey}.json`)}`));
                    return JSON.parse(res.text);
                } catch { /* this saved still may not have a generation record */ }
            }
            return {};
        };
        const [startRecord, midRecord, endRecord] = await Promise.all([
            readFrameRecord(stored.start_frame || baseFrame), readFrameRecord(stored.mid_frame), readFrameRecord(stored.end_frame),
        ]);
        if (!current(session) || session.shotModalRequest !== request || (timeline && !timeline.isConnected)) return;
        const assets = session.planSetup?.assets || {};
        const pool = ASSET_SLOTS.filter((slot) => slot.kind === 'image' && (assets[slot.id]?.asset_id || assets[slot.id]?.screen_key))
            .map((slot) => ({ id: slot.id, label: slot.label, detail: assetStatusText(assets[slot.id]) }));
        pool.push(...images.map((im) => ({ id: `image:${im.id}`, label: im.label, detail: 'Saved image' })));
        const recordedRefs = (record) => (Array.isArray(record?.reference_assets) ? record.reference_assets.filter((name) => typeof name === 'string') : []);
        const reusableRefs = [...new Set([...recordedRefs(startRecord), ...recordedRefs(endRecord)])]
            .flatMap((name) => images.filter((im) => im.name === name).map((im) => `image:${im.id}`));
        const boardEnds = (model?.nodes || []).filter((n) => /^\/shot\//i.test(n.route || '') || /^shot_/i.test(n.screenKey || '')).map((n) => parseShotTiming(n, item?.content || '').end_s);
        openShotModalView({
            node, caption, timing, images, baseFrame, startRecord, midRecord, endRecord,
            stored: { ...stored, note: stored.note || node.note || startRecord.prompt || '', model: stored.model || startRecord.model || '', refs: stored.refs || reusableRefs },
            boardEnds, models, pool,
            gen: genLinkApi(session, item, screenKey),
            save: (values) => saveShotDetails(session, item, node, values),
            discuss: ({ note, target }) => {
                const composer = root.querySelector('#plan-language-input');
                if (!composer) return;
                root.querySelector('[data-story-panel=chat]')?.click();
                setChatCollapsed(session, false);
                const request = `Help refine the ${target} frame prompt for “${caption}” (shot ${screenKey}, board ${item.id}). Keep the existing visual continuity.\n\nCurrent prompt:\n${note}\n\nWhat I want to improve:\n`;
                composer.value = composer.value.trim() ? `${composer.value}\n\n${request}` : request;
                composer.dispatchEvent(new Event('input', { bubbles: true }));
                composer.focus();
                composer.setSelectionRange(composer.value.length, composer.value.length);
            },
            regenerate: async (r) => {
                const linked = r.refs.map((id) => id.startsWith('image:') ? id.slice(6) : assets[id]?.screen_key);
                if (linked.some((id) => !id)) throw new Error('This generator needs saved image references. Replace unavailable or non-image asset links before regenerating.');
                const requested = [...new Set([
                    r.target === 'end' ? r.end_frame : r.start_frame,
                    ...linked,
                    r.target === 'end' ? r.start_frame : r.end_frame,
                    ...(models.find((m) => m.id === r.model)?.supports_refs ? [baseFrame] : []),
                ].filter(Boolean))];
                const output = `${screenKey.slice(0, 48)}-${r.target}-${crypto.randomUUID().slice(0, 8)}`;
                const request = {
                    screen_key: output, shot_label: `${r.caption} (${r.target} frame)`, start_s: r.start_s, end_s: r.end_s,
                    note: r.note, board_consistency: [session.planSetup?.notes, (r.target === 'end' ? endRecord : startRecord).board_consistency].filter(Boolean).join('\n'),
                    model_id: r.model, reference_screens: requested,
                };
                const quote = await api(path(session, '/regenerate-frame'), { method: 'POST', body: { ...request, dry_run: true } });
                if (quote.model_id !== r.model || !quote.available) throw new Error('The selected image model is unavailable.');
                if (requested.length && (!quote.supports_refs || quote.reference_files.length !== requested.length)) {
                    throw new Error('Some references cannot be sent by this model. Choose a compatible model and up to four available saved images, including the frame inputs.');
                }
                if (requested.length && r.model === 'kie:nano-banana-pro' && !quote.kie_image_inputs) {
                    throw new Error('Restart DecisionsAI to enable Kie reference images for this shot.');
                }
                const res = await api(path(session, '/regenerate-frame'), {
                    method: 'POST', body: { ...request, dry_run: false },
                });
                if (res?.screen_key !== output) throw new Error('Generation did not return the expected frame.');
                await saveShotDetails(session, item, node, { ...r, [`${r.target}_frame`]: output });
                return res;
            },
            onRegenerated: (res) => {
                host.toast?.(`Regenerated ${caption} via ${res?.model_name || 'the selected model'} (${res?.cost_label || 'cost unknown'}).`, 'success');
            },
            onClose: () => (opener?.isConnected ? opener : canvasEl?.querySelector(`[data-node="${CSS.escape(key)}"]`)
                || root.querySelector('.shot-tl-cap.is-selected, .shot-tl-clip.is-selected, .shot-tl'))?.focus({ preventScroll: true }),
        });
    }
    async function openRegenerateFrameDrawer(session, item, node, model, opener) {
        const key = node?.screenKey || node?.key || '';
        const { start_s, end_s, meta } = parseShotTiming(node, item?.content || '');
        const dur = Math.max(0, end_s - start_s).toFixed(2);
        const shotSrc = node.shot?.thumb || (node.shot?.image ? `${node.shot.image}${String(node.shot.image).includes('?') ? '&' : '?'}thumb=1` : '');
        const boardConsistency = session?.planSetup?.pinned_notes || '';
        let models = FALLBACK_FRAME_MODELS;
        try {
            const res = await api(path(session, '/frame-models'));
            if (Array.isArray(res?.models) && res.models.length) models = res.models;
        } catch { /* fallback catalog until server restart */ }
        const defaultModel = models.find((m) => m.available && m.supports_refs) || models.find((m) => m.available) || models[0];
        const refCandidates = (model?.nodes || [])
            .filter((n) => n.screenKey && (n.screenKey === key || /explode|canonical|hero/i.test(n.screenKey)))
            .map((n) => n.screenKey);
        const uniqueRefs = [...new Set([key, ...refCandidates].filter(Boolean))];

        const { drawer, close } = openDrawer({
            title: `Regenerate frame · ${node.label}`,
            opener,
            className: 'plan-regen-drawer',
            html: `<form class="plan-regen-form">
                <div class="plan-regen-preview">
                    ${shotSrc ? `<img src="${esc(shotSrc)}" alt="Current frame">` : '<div class="plan-regen-noimg">No frame yet</div>'}
                    <div class="plan-regen-meta">
                        <strong>${esc(node.label)}</strong>
                        <small>${fmtSec(start_s)}s - ${fmtSec(end_s)}s · ${dur}s duration</small>
                        ${meta.model ? `<small>Last model: ${esc(meta.model)}</small>` : ''}
                    </div>
                </div>
                <label>Shot direction &amp; generation note
                    <textarea name="note" rows="5" placeholder="Describe camera, subject, action, lighting, and audio beat cue...">${esc(meta.note || node.note || '')}</textarea>
                </label>
                <label>Board-wide consistency &amp; asset locks
                    <textarea name="consistency" rows="4" placeholder="Style lock, canonical character refs, palette, master .blend environment...">${esc(boardConsistency)}</textarea>
                </label>
                <label class="plan-regen-check"><input type="checkbox" name="save_consistency" checked> Save consistency updates to board Setup (applies to all frames)</label>
                <div class="plan-regen-model-row">
                    <label>Image model (sorted cheapest first)
                        <select name="model_id">
                            ${models.map((m) => `<option value="${esc(m.id)}"${m.id === defaultModel.id ? ' selected' : ''}${m.available ? '' : ' disabled'}>${esc(m.name)} — ${esc(m.cost_label)}${m.supports_refs ? ' · Refs ✓' : ' · Text only'}${m.available ? '' : ' (Not configured)'}</option>`).join('')}
                        </select>
                    </label>
                    <div class="plan-regen-cost-bar">
                        <span class="plan-regen-cost-pill" data-regen-cost>${esc(defaultModel.cost_label)}</span>
                        <span class="plan-regen-cost-note" data-regen-note>${esc(defaultModel.notes || '')}</span>
                    </div>
                </div>
                <label class="plan-regen-check"><input type="checkbox" name="use_refs"${defaultModel.supports_refs ? ' checked' : ''}> Lock consistency with board reference frames (${esc(uniqueRefs.join(', ') || 'none')})</label>
                <footer class="plan-drawer-foot">
                    <p class="plan-drawer-error" role="alert" hidden></p>
                    <button type="button" class="header-button plan-drawer-cancel">Cancel</button>
                    <button type="submit" class="header-button primary" data-regen-submit>Regenerate frame (${esc(defaultModel.cost_label)})</button>
                </footer>
            </form>`,
        });
        const form = drawer.querySelector('form');
        const errEl = drawer.querySelector('.plan-drawer-error');
        const costEl = drawer.querySelector('[data-regen-cost]');
        const noteEl = drawer.querySelector('[data-regen-note]');
        const submitBtn = drawer.querySelector('[data-regen-submit]');
        const modelSel = form.elements.model_id;
        const refsBox = form.elements.use_refs;
        drawer.querySelector('.plan-drawer-cancel').onclick = close;
        modelSel.addEventListener('change', () => {
            const m = models.find((x) => x.id === modelSel.value) || defaultModel;
            costEl.textContent = m.cost_label;
            noteEl.textContent = m.notes || '';
            submitBtn.textContent = `Regenerate frame (${m.cost_label})`;
            refsBox.disabled = !m.supports_refs;
            if (!m.supports_refs) refsBox.checked = false;
        });
        form.onsubmit = async (ev) => {
            ev.preventDefault();
            errEl.hidden = true;
            const nextNote = form.elements.note.value.trim();
            const nextConsistency = form.elements.consistency.value.trim();
            const m = models.find((x) => x.id === modelSel.value) || defaultModel;
            submitBtn.disabled = true;
            submitBtn.textContent = `Generating via ${m.name}…`;
            try {
                // Persist updated shot note in sidecar first so it is never lost.
                if (item && key && nextNote !== (meta.note || '')) {
                    const sidecar = readSidecar(item.content || '', 'wire');
                    const nodes = { ...(sidecar.nodes || {}) };
                    nodes[key] = { ...(nodes[key] || {}), note: nextNote, start_s, end_s, model: m.id };
                    await applyPageSource(session, item, writeSidecar(sidecar.body, 'wire', nodes));
                }
                const res = await api(path(session, '/regenerate-frame'), {
                    method: 'POST',
                    body: {
                        screen_key: key,
                        shot_label: node.label,
                        start_s,
                        end_s,
                        note: nextNote,
                        board_consistency: nextConsistency,
                        save_consistency: Boolean(form.elements.save_consistency.checked),
                        model_id: m.id,
                        reference_screens: refsBox.checked ? uniqueRefs : [],
                        dry_run: false,
                    },
                });
                if (form.elements.save_consistency.checked && nextConsistency) {
                    session.planSetup = { ...(session.planSetup || {}), pinned_notes: nextConsistency };
                }
                if (session.ifaceShotBlobs) delete session.ifaceShotBlobs[key];
                close();
                host.toast?.(`Regenerated ${node.label} via ${res.model_name || m.name} (${res.cost_label || m.cost_label}).`, 'success');
                renderArtifacts(session);
            } catch (err) {
                errEl.textContent = err?.message || 'Could not regenerate frame (restart Decisions server if /regenerate-frame returned 404).';
                errEl.hidden = false;
                submitBtn.disabled = false;
                submitBtn.textContent = `Regenerate frame (${m.cost_label})`;
            }
        };
    }
    function ifacePanelHtml(node, model, fromPicker, hasOutlineItem, itemContent = '') {
        const isShot = /^\/shot\//i.test(node.route || '') || /^shot_/i.test(node.screenKey || node.key || '');
        const lane = isShot ? 'Storyboard Shots' : (LANES.find((l) => l.id === node.lane)?.label || 'Public');
        const timing = isShot ? parseShotTiming(node, itemContent) : null;
        const timingDur = timing ? Math.max(0, timing.end_s - timing.start_s).toFixed(2) : '';
        const row = (k, v) => (v ? `<div><dt>${esc(k)}</dt><dd>${esc(v)}</dd></div>` : '');
        const outgoing = new Set();
        const incoming = new Set();
        for (const { from, to, kind } of model.edges) {
            if (!['link', 'navigation', 'journey'].includes(kind)) continue;
            if (from === node.key) outgoing.add(to);
            if (to === node.key) incoming.add(from);
        }
        const stencilBits = (node.summary || []).slice(0, 12);
        const shotSrc = node.shot?.thumb || (node.shot?.image ? `${node.shot.image}${String(node.shot.image).includes('?') ? '&' : '?'}thumb=1` : '');
        return `<h4 tabindex="-1">${esc(node.label)}</h4>
            ${node.route ? `<p class="iface-selected-route">${esc(node.route)}</p>` : ''}
            ${shotSrc ? `<img class="iface-panel-shot" alt="${isShot ? 'Frame preview' : 'Screenshot'} of ${esc(node.label)}" src="${esc(shotSrc)}">` : ''}
            ${isShot && hasOutlineItem ? `<form class="plan-shot-timing" data-shot-timing-form>
                <label><span>Start</span><input type="number" name="start_s" step="0.05" min="0" value="${esc(fmtSec(timing.start_s))}" aria-label="Start seconds"></label>
                <label><span>End</span><input type="number" name="end_s" step="0.05" min="0.05" value="${esc(fmtSec(timing.end_s))}" aria-label="End seconds"></label>
                <span class="plan-shot-dur" data-shot-dur>${esc(timingDur)}s</span>
                <button type="submit" class="header-button">Set</button>
            </form>` : ''}
            ${stencilBits.length ? `<section class="iface-panel-stencil"><h5>${isShot ? 'Direction' : 'Stencil'}</h5><ul>${stencilBits.map((value) => `<li>${esc(value)}</li>`).join('')}</ul></section>` : ''}
            ${hasOutlineItem || fromPicker || node.kind === 'endpoint' || outgoing.size || incoming.size ? `<div class="erd-panel-actions iface-panel-actions">
                ${node.kind === 'endpoint' ? '<button type="button" class="header-button primary" data-iface-open>Open endpoint</button>' : ''}
                ${hasOutlineItem && node.kind !== 'endpoint' ? (node.screenId ? `<button type="button" class="header-button primary" data-iface-open>Open ${isShot ? 'shot' : 'page'}</button>${isShot ? '<button type="button" class="header-button" data-iface-regen>✦ Regenerate</button>' : ''}<button type="button" class="header-button" data-iface-node>Details & note…</button><button type="button" class="header-button" data-iface-frac>FRAC</button>`
                    : `<button type="button" class="header-button primary" data-iface-create>Create ${isShot ? 'shot spec' : 'page outline'}</button>`) : ''}
                ${outgoing.size || incoming.size ? '<button type="button" class="header-button" data-iface-journey>Focus journey</button>' : ''}
                ${hasOutlineItem ? '<button type="button" class="header-button" data-iface-source>Source</button>' : ''}
                ${fromPicker ? '<button type="button" class="header-button" data-iface-results>Back to results</button>' : ''}
            </div>` : ''}
            ${hasOutlineItem && node.screenId ? `<form class="iface-link-picker" data-iface-link-form>
                <select aria-label="Link to another ${isShot ? 'shot' : 'page'}">
                    <option value="">Link to ${isShot ? 'shot' : 'page'}…</option>
                    ${model.nodes.filter((other) => other.key !== node.key && other.screenId && other.kind !== 'endpoint').sort((a, b) => a.label.localeCompare(b.label)).map((other) => `<option value="${esc(other.key)}">${esc(other.label)}${other.route ? ` (${esc(other.route)})` : ''}</option>`).join('')}
                </select>
                <button type="submit" class="header-button" disabled>Link</button>
            </form>` : ''}
            ${node.template ? `<dl class="iface-facts">${row('Template', node.template)}</dl>` : ''}
            ${ifaceLinks(model, 'Links both ways', [...outgoing].filter(key => incoming.has(key)))}
            ${ifaceLinks(model, 'Links to', [...outgoing].filter(key => !incoming.has(key)))}
            ${ifaceLinks(model, 'Linked from', [...incoming].filter(key => !outgoing.has(key)))}
            <dl class="iface-facts">${row(isShot ? 'Band' : 'Section', lane)}
                ${row('Shape', `${SHAPE_KIND[node.shape] || node.shape}${node.shapeSource === 'default' ? ` (default for this ${isShot ? 'shot' : 'page'} type)` : ''}`)}
                ${row(isShot ? 'Shot spec' : 'Page outline', node.screenId ? (node.screenKey ? `yes · id ${node.screenKey}` : 'yes') : 'not yet')}
                ${row('View', node.view)}${row('Status', node.status)}${row('Method', node.method)}${row('Screenshot', isShot || node.lane === 'ajax' || node.lane === 'guidance' ? '' : (node.shot?.image ? '' : node.shot?.reason || (node.shot ? '' : 'none saved')))}</dl>
            ${node.note ? `<p class="iface-note">${esc(node.note)}</p>` : ''}`;
    }
    function openIfacePage(session, item, node, layer = 'compare') {
        if (node?.kind === 'endpoint') {
            const source = item?.content || '';
            const screen = node.screenId && parseWireframe(source).sourceScreens.find(entry => String(entry.id) === node.screenId);
            let revision = item && revisionOf(item);
            openEndpointEditor({
                label: node.label, route: screen?.attrs.route || node.route, method: node.method,
                projectKey: session.workspace.project_id || session.id,
                example: screen ? endpointExample(source, screen.line) : null,
                onSave: screen ? async (example) => {
                    if (revisionOf(item) !== revision) throw new Error('The stencil changed. Reopen the endpoint before saving.');
                    await applyPageSource(session, item, saveEndpointExample(item.content, screen.line, example));
                    revision = revisionOf(item);
                } : null,
            });
            return true;
        }
        if (!item || !node?.screenId) return false;
        session.openPage ||= {};
        session.openPage[item.id] = node.screenId;
        session.openScreenKey ||= {};
        session.openScreenKey[item.id] = node.screenKey || '';
        session.pageLayers ||= {};
        session.pageLayers[item.id] = layer;
        renderArtifacts(session);
        return true;
    }
    // ---- Generative boards (a board type inside a storyboard plan) -------------------------------------------
    // The board is a normal page-outline item whose text carries a board-type line and a graph line, so it saves through
    // the same revision-checked route as every other board. Shot boards and generative boards of one plan can feed each other.
    const planBoards = (session) => (session.workspace.items || []).filter((it) => TABS.wireframes.types.includes(it.item_type) && it.content_format === 'wire' && !it.is_starter);
    const genBoards = (session) => planBoards(session).filter((it) => isGenerativeContent(it.content));
    const shotBoardItems = (session) => planBoards(session).filter((it) => !isGenerativeContent(it.content));
    function boardShots(board) {
        let screens = [];
        try { screens = parseWireframe(board.content || '').sourceScreens || []; } catch { screens = []; }
        const meta = readSidecar(board.content || '', 'wire').nodes || {};
        return screens.filter((sc) => sc.attrs?.id && (/^\/shot\//i.test(sc.attrs?.route || '') || /^shot_/i.test(sc.attrs.id))).map((sc) => {
            const label = String(sc.label || sc.attrs.id);
            const m = /\((\d+(?:\.\d+)?)s\s*-\s*(\d+(?:\.\d+)?)s\)/i.exec(label);
            const own = meta[sc.attrs.id] || {};
            return { key: sc.attrs.id, label, line: sc.line, source: own.source || '', start_frame: own.start_frame, end_frame: own.end_frame,
                start_s: own.start_s != null ? Number(own.start_s) : (m ? Number(m[1]) : 0), end_s: own.end_s != null ? Number(own.end_s) : (m ? Number(m[2]) : 5) };
        });
    }
    let frameModelsCache = null;
    function frameModels(session) {
        frameModelsCache ||= api(path(session, '/frame-models')).then((res) => (Array.isArray(res?.models) && res.models.length ? res.models : FALLBACK_FRAME_MODELS)).catch(() => { frameModelsCache = null; return FALLBACK_FRAME_MODELS; });
        return frameModelsCache;
    }
    const shotImageCache = {};
    async function shotImageUrl(session, key) {
        if (session.ifaceShotBlobs?.[key]) return session.ifaceShotBlobs[key];
        if (shotImageCache[key]) return shotImageCache[key];
        // Same-origin URL, not a blob: URL - the page's img-src policy allows 'self' but blocks blob:.
        const url = `/api${path(session, `/interface-shots/${encodeURIComponent(key)}`)}?thumb=1`;
        try {
            const res = await fetch(url, { credentials: 'same-origin' });
            return res.ok ? (shotImageCache[key] = url) : '';
        } catch { return ''; }
    }
    // Retime a shot the way the shot modal does: sidecar seconds, plus the "(Xs-Ys)" suffix in its title when it has one.
    function retimeShot(content, shot, start, end) {
        const lines = String(content || '').split('\n');
        const at = shot.line - 1;
        const range = `${fmtSec(start)}s-${fmtSec(end)}s`;
        const suffix = /\s*\(\d+(?:\.\d+)?s\s*-\s*\d+(?:\.\d+)?s\)/i;
        lines[at] = lines[at].replace(/^(\s*screen\s+)"([^"]*)"/, (all, head, title) => (suffix.test(title) ? `${head}${JSON.stringify(title.replace(suffix, ` (${range})`))}` : all));
        return lines.join('\n');
    }
    async function setShotSource(session, boardId, shotKey, patch, start, end) {
        const board = shotBoardItems(session).find((b) => String(b.id) === String(boardId));
        if (!board) throw new Error('That shot board is no longer in this plan.');
        return queueFrameSave(session, board, null, async () => {
            const shot = boardShots(board).find((sh) => sh.key === shotKey);
            if (!shot) throw new Error('That shot is no longer on the board.');
            let text = start == null ? board.content : retimeShot(board.content, shot, start, end);
            text = updateNodeMeta(text, 'wire', { key: shotKey, patch: start == null ? patch : { ...patch, start_s: start, end_s: end } }).content;
            await applyPageSource(session, board, text);
        });
    }
    function genLinkApi(session, shotBoard, shotKey) {
        if (!shotBoard || isGenerativeContent(shotBoard.content)) return null;
        const label = (b, n) => `${b.title} › ${n.title || `${NODE_KINDS[n.kind].label} ${n.id.slice(1)}`}`;
        const links = () => genBoards(session).flatMap((b) => readGraph(b.content).nodes
            .filter((n) => (n.shot_inputs || []).some((x) => x.board === Number(shotBoard.id) && x.shot === shotKey))
            .map((n) => ({ boardId: b.id, nodeId: n.id, label: label(b, n) })));
        const editInputs = (boardId, nodeId, change) => {
            const board = genBoards(session).find((b) => String(b.id) === String(boardId));
            if (!board) return Promise.reject(new Error('That generative board is no longer in this plan.'));
            return queueFrameSave(session, board, null, async () => {
                const graph = readGraph(board.content);
                const node = graph.nodes.find((n) => n.id === nodeId);
                if (!node) throw new Error('That node is no longer on the board.');
                node.shot_inputs = change(node.shot_inputs || []);
                await applyPageSource(session, board, writeGraph(board.content, graph));
            });
        };
        return {
            links,
            targets: () => genBoards(session).map((b) => ({ boardId: b.id, title: b.title, nodes: readGraph(b.content).nodes.filter((n) => NODE_KINDS[n.kind].input).map((n) => ({ id: n.id, label: n.title || `${NODE_KINDS[n.kind].label} ${n.id.slice(1)}` })) })),
            link: (boardId, nodeId) => editInputs(boardId, nodeId, (list) => (list.some((x) => x.board === Number(shotBoard.id) && x.shot === shotKey) ? list : [...list, { board: Number(shotBoard.id), shot: shotKey }])),
            unlink: (boardId, nodeId) => editInputs(boardId, nodeId, (list) => list.filter((x) => !(x.board === Number(shotBoard.id) && x.shot === shotKey))),
        };
    }
    function mountGenerativeBoard(session, item, hostEl) {
        session.genSel ||= {};
        const board = createGenerativeBoard({
            boardId: item.id,
            content: item.content || '',
            models: api(path(session, '/generative-models')).then((res) => (Array.isArray(res?.models) && res.models.length ? res.models : frameModels(session))).catch(() => frameModels(session)),
            selectedKey: session.genSel[item.id] || null,
            onSelect: (id, node) => {
                session.genSel[item.id] = id;
                showNodeNotes(session, item, node);
                setStudioContext(session, 'canvas_node', node ? canvasNodeFields(item.id, node) : null, () => board.el.isConnected);
            },
            onError: (message) => host.toast?.(message, 'error'),
            shotUrl: (key) => shotImageUrl(session, key),
            videoUrl: async (key) => {
                const token = document.querySelector('meta[name="decisionsai-internal-api-token"]')?.content || '';
                const res = await fetch(`/api${path(session, `/generative-video/${encodeURIComponent(key)}`)}`, { headers: token ? { 'X-DecisionsAI-Internal-Token': token } : {}, credentials: 'same-origin' });
                const blob = res.ok ? await res.blob() : null;
                return blob?.size ? URL.createObjectURL(blob) : '';
            },
            audioUrl: async (key) => {
                const token = document.querySelector('meta[name="decisionsai-internal-api-token"]')?.content || '';
                const res = await fetch(`/api${path(session, `/generative-audio/${encodeURIComponent(key)}`)}`, { headers: token ? { 'X-DecisionsAI-Internal-Token': token } : {}, credentials: 'same-origin' });
                const blob = res.ok ? await res.blob() : null;
                return blob?.size ? URL.createObjectURL(blob) : '';
            },
            save: (graph) => queueFrameSave(session, item, null, () => applyPageSource(session, item, writeGraph(item.content || '', graph))),
            run: async (node, req) => {
                const key = outputKey(item.id, node.id);
                if (req.kind === 'video' || req.kind === 'audio' || req.kind === 'llm') {
                    const res = await api(path(session, '/generative-run'), { method: 'POST', body: {
                        screen_key: key, model_id: req.model_id, prompt: req.prompt, reference_screens: req.refs, dry_run: false,
                        ...(req.kind === 'llm' ? { chat_id: session.chatId || null, board_title: item.title || '', node_title: node.title || `${NODE_KINDS[node.kind].label} ${node.id.slice(1)}` } : {}),
                    } });
                    if (req.kind === 'llm' && res?.chat_saved) {
                        try { session.conversation = await api(conversationPath(session)); refresh(session); } catch { /* the turn is saved; the chat shows it on its next load */ }
                    }
                    return res;
                }
                const res = await api(path(session, '/regenerate-frame'), {
                    method: 'POST',
                    body: { screen_key: key, shot_label: node.title || `${NODE_KINDS[node.kind].label} ${node.id.slice(1)}`, note: req.prompt, board_consistency: session.planSetup?.pinned_notes || '', save_consistency: false, model_id: req.model_id, reference_screens: req.refs, dry_run: false },
                });
                delete shotImageCache[res?.screen_key || key];
                if (session.ifaceShotBlobs) delete session.ifaceShotBlobs[res?.screen_key || key];
                return res;
            },
            shotBoards: () => shotBoardItems(session).map((b) => ({ id: b.id, title: b.title, shots: boardShots(b) })),
            shotFrames: (boardId, shotKey) => {
                const board = shotBoardItems(session).find((b) => Number(b.id) === Number(boardId));
                const shot = board && boardShots(board).find((candidate) => candidate.key === shotKey);
                return shot ? [shot.start_frame || shot.key, shot.end_frame].filter(Boolean) : [];
            },
            shotLabel: (boardId, shotKey) => {
                const b = shotBoardItems(session).find((x) => Number(x.id) === Number(boardId));
                const shot = b && boardShots(b).find((sh) => sh.key === shotKey);
                return shot ? `${b.title} › ${shot.label}` : `${shotKey} (no longer on a shot board)`;
            },
            linkedShots: (nodeId) => shotBoardItems(session).flatMap((b) => boardShots(b).filter((sh) => sh.source === `${item.id}:${nodeId}`).map((sh) => ({ boardId: b.id, shotKey: sh.key, label: `${b.title} › ${sh.label}` }))),
            linkToShot: ({ boardId, shotKey, start_s, end_s, nodeId }) => setShotSource(session, boardId, shotKey, { source: `${item.id}:${nodeId}` }, start_s, end_s),
            unlinkShot: ({ boardId, shotKey }) => setShotSource(session, boardId, shotKey, { source: null }),
            linkedAudioLayers: (nodeId) => shotBoardItems(session).flatMap((b) => readBoardLayers(b.content)
                .filter((l) => l?.kind === 'audio' && l.node === `${item.id}:${nodeId}`)
                .map((l) => ({ boardId: b.id, layerId: l.id, label: `${b.title} · ${Number(l.start || 0).toFixed(2)}s` }))),
            sendAudioToTimeline: async ({ boardId, nodeId, screenKey, name, start_s, duration_s }) => {
                const target = shotBoardItems(session).find((b) => Number(b.id) === Number(boardId));
                if (!target) throw new Error('That shot board is no longer in this plan.');
                await queueFrameSave(session, target, null, async () => {
                    const existing = readBoardLayers(target.content);
                    const layer = {
                        id: `aud_${Math.random().toString(36).slice(2, 8)}`,
                        kind: 'audio',
                        name: name || 'Generated audio',
                        screen_key: screenKey,
                        url: `/api${path(session, `/generative-audio/${encodeURIComponent(screenKey)}`)}`,
                        start: Math.max(0, Math.round((Number(start_s) || 0) * 100) / 100),
                        duration: duration_s > 0 ? Math.round(duration_s * 100) / 100 : 0,
                        node: `${item.id}:${nodeId}`,
                    };
                    await applyPageSource(session, target, setBoardLayers(target.content, [...existing, layer]));
                });
                host.toast?.(`Added "${name || 'Generated audio'}" to ${target.title} timeline at ${(Number(start_s) || 0).toFixed(2)}s.`, 'success');
            },
            removeAudioFromTimeline: async ({ boardId, layerId }) => {
                const target = shotBoardItems(session).find((b) => Number(b.id) === Number(boardId));
                if (!target) throw new Error('That shot board is no longer in this plan.');
                await queueFrameSave(session, target, null, async () => {
                    const next = readBoardLayers(target.content).filter((l) => l?.id !== layerId);
                    await applyPageSource(session, target, setBoardLayers(target.content, next));
                });
            },
        });
        hostEl.append(board.el);
        const restored = readGraph(item.content || '').nodes.find((n) => n.id === session.genSel[item.id]);
        if (restored) showNodeNotes(session, item, restored);
        if (restored) setStudioContext(session, 'canvas_node', canvasNodeFields(item.id, restored), () => board.el.isConnected, { restore: true });
        requestAnimationFrame(() => { board.mounted(); paintStudioContext(session); });
        session.previewCleanup = () => board.destroy();
        return true;
    }

    // ---- Board settings cog (storyboard plans): rename, change type, delete ---------------------------------
    // A <select> cannot hold buttons, so the cog sits beside the boards dropdown and acts on the board picked there
    // (disabled while "View all boards" is picked), and each board header in "View all boards" has its own cog.
    // The starter board is never listed, so it never gets a cog.
    const COG_ICON = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>';
    const boardCogHtml = (board) => (board && !board.is_starter
        ? `<button type="button" class="header-button plan-board-cog" data-board-cog="${esc(board.id)}" aria-label="Board settings: ${esc(board.title)}" aria-haspopup="dialog" title="Board settings">${COG_ICON}</button>` : '');
    const TRASH_ICON = '<svg width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 4.25h11M6 4.25V2.75a1 1 0 0 1 1-1h2a1 1 0 0 1 1 1v1.5M12.25 4.25l-.65 9a1.25 1.25 0 0 1-1.25 1.15H5.65a1.25 1.25 0 0 1-1.25-1.15l-.65-9M6.75 7.25v4.25M9.25 7.25v4.25"/></svg>';
    function openBoardSettings(session, board, opener) {
        document.querySelector('.plan-board-pop')?.remove();
        if (!board || board.is_starter) return;
        const generative = isGenerativeContent(board.content);
        const isMain = isMainBoardContent(board.content);
        const targetDur = readBoardDuration(board.content);
        const pop = document.createElement('div');
        pop.className = 'plan-board-pop';
        pop.setAttribute('role', 'dialog');
        pop.setAttribute('aria-label', `Board settings: ${board.title}`);
        pop.innerHTML = `<header class="plan-board-pop-head">
                <strong>Board settings</strong>
                <button type="button" class="plan-board-pop-trash" data-pop-delete title="Delete board" aria-label="Delete board">${TRASH_ICON}</button>
            </header>
            <div class="plan-board-pop-confirm" data-pop-delete-confirm hidden><p>Delete "${esc(board.title)}"? This cannot be undone from here.</p><button type="button" class="header-button primary" data-pop-delete-go>Delete</button><button type="button" class="header-button" data-pop-delete-cancel>Cancel</button></div>
            <form class="plan-board-pop-form" data-pop-form>
                <label>Name<input name="title" maxlength="80" value="${esc(board.title)}" autocomplete="off"></label>
                <label>Type<select name="type" data-pop-type><option value="shot"${generative ? '' : ' selected'}>Shot board</option><option value="generative"${generative ? ' selected' : ''}>Generative board</option></select></label>
                <label>Target duration (s)<input type="number" name="duration" step="0.01" min="0" placeholder="Auto (from shots)" value="${targetDur != null ? esc(targetDur) : ''}"></label>
                <label class="plan-board-pop-check"><input type="checkbox" name="is_main"${isMain ? ' checked' : ''}><span>Set as main board</span></label>
                <div class="plan-board-pop-confirm" data-pop-type-confirm hidden><p data-pop-type-notes></p><button type="button" class="header-button primary" data-pop-type-go>Apply &amp; Save</button><button type="button" class="header-button" data-pop-type-cancel>Cancel</button></div>
                <p class="plan-board-pop-error" role="alert" data-pop-error hidden></p>
                <footer class="plan-board-pop-foot"><button type="submit" class="header-button primary" data-pop-save>Save</button></footer>
            </form>`;
        document.body.append(pop);
        const r = opener.getBoundingClientRect();
        pop.style.top = `${Math.round(r.bottom + 6)}px`;
        pop.style.left = `${Math.round(Math.max(8, Math.min(window.innerWidth - 316, r.right - 300)))}px`;
        const $ = (sel) => pop.querySelector(sel);
        const error = (t) => { $('[data-pop-error]').textContent = t || ''; $('[data-pop-error]').hidden = !t; };
        const close = () => { pop.remove(); document.removeEventListener('keydown', onKey, true); document.removeEventListener('mousedown', onOutside, true); if (opener.isConnected) opener.focus(); };
        const onKey = (e) => { if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(); } };
        const onOutside = (e) => { if (!pop.contains(e.target) && e.target !== opener) close(); };
        document.addEventListener('keydown', onKey, true);
        document.addEventListener('mousedown', onOutside, true);

        const performSave = async (title, toType, nextMain, nextDur) => {
            const saveBtn = $('[data-pop-save]');
            if (saveBtn) saveBtn.disabled = true;
            try {
                const titleChanged = title !== board.title;
                if (titleChanged) {
                    const updated = await api(`/workflows/studio/plan-items/${encodeURIComponent(board.id)}`, {
                        method: 'PATCH',
                        body: { title, expected_revision: revisionOf(board) },
                    });
                    Object.assign(board, updated);
                }
                const typeChanged = toType !== (generative ? 'generative' : 'shot');
                const mainChanged = nextMain !== isMain;
                const durChanged = nextDur !== targetDur;
                if (mainChanged && nextMain) {
                    for (const other of planBoards(session)) {
                        if (String(other.id) !== String(board.id) && isMainBoardContent(other.content)) {
                            await applyPageSource(session, other, setBoardMain(other.content, false));
                        }
                    }
                }
                if (typeChanged || mainChanged || durChanged) {
                    let nextContent = board.content || '';
                    if (typeChanged) nextContent = setBoardType(nextContent, toType);
                    if (mainChanged) nextContent = setBoardMain(nextContent, nextMain);
                    if (durChanged) nextContent = setBoardDuration(nextContent, nextDur);
                    await applyPageSource(session, board, nextContent);
                } else if (titleChanged) {
                    renderArtifacts(session);
                }
                close();
                if (titleChanged || typeChanged || mainChanged || durChanged) {
                    host.toast?.('Board settings saved.', 'success');
                }
            } catch (err) {
                error(err?.status === 409 ? 'This board has a newer revision. Reload, then try again.' : (err?.message || 'Could not save board settings.'));
            } finally {
                if (saveBtn) saveBtn.disabled = false;
            }
        };

        const parseDurInput = (form) => {
            const raw = String(form.elements.duration?.value || '').trim();
            if (!raw) return null;
            const n = Number(raw);
            return Number.isFinite(n) && n > 0 ? Math.round(n * 100) / 100 : null;
        };

        $('[data-pop-form]').addEventListener('submit', async (e) => {
            e.preventDefault();
            error('');
            const form = e.currentTarget;
            const title = form.elements.title.value.replace(/[\r\n]+/g, ' ').trim();
            if (!title) return error('A board needs a name.');
            const toType = form.elements.type.value;
            const nextMain = Boolean(form.elements.is_main.checked);
            const nextDur = parseDurInput(form);
            const typeChanged = toType !== (generative ? 'generative' : 'shot');
            if (typeChanged) {
                const notes = typeChangeNotes(board.content, toType, boardShots(board).length);
                if (notes.length) {
                    $('[data-pop-type-notes]').textContent = `Change "${title}" to a ${toType === 'generative' ? 'generative' : 'shot'} board? Nothing is deleted. ${notes.join(' ')}`;
                    $('[data-pop-type-confirm]').hidden = false;
                    return;
                }
            }
            await performSave(title, toType, nextMain, nextDur);
        });
        $('[data-pop-type-cancel]').addEventListener('click', () => { $('[data-pop-type-confirm]').hidden = true; });
        $('[data-pop-type-go]').addEventListener('click', async () => {
            const form = $('[data-pop-form]');
            const title = form.elements.title.value.replace(/[\r\n]+/g, ' ').trim();
            if (!title) return error('A board needs a name.');
            $('[data-pop-type-confirm]').hidden = true;
            await performSave(title, form.elements.type.value, Boolean(form.elements.is_main.checked), parseDurInput(form));
        });
        $('[data-pop-delete]').addEventListener('click', () => { error(''); $('[data-pop-delete-confirm]').hidden = false; $('[data-pop-delete-go]').focus(); });
        $('[data-pop-delete-cancel]').addEventListener('click', () => { $('[data-pop-delete-confirm]').hidden = true; });
        // Delete uses only the existing plan-item delete route. If it refuses (or 404s), stop and say so: no other endpoint.
        $('[data-pop-delete-go]').addEventListener('click', async () => {
            $('[data-pop-delete-go]').disabled = true;
            try {
                await api(`${path(session, `/plan-items/${encodeURIComponent(board.id)}`)}?expected_revision=${encodeURIComponent(revisionOf(board) ?? '')}`, { method: 'DELETE' });
            } catch (err) {
                $('[data-pop-delete-confirm]').hidden = true;
                $('[data-pop-delete-go]').disabled = false;
                return error(`The server refused to delete this board${err?.status ? ` (${err.status})` : ''}: ${err?.message || 'unknown error'}. Nothing was deleted.`);
            }
            session.workspace.items = (session.workspace.items || []).filter((it) => String(it.id) !== String(board.id));
            if (String(session.selection.wireframes) === String(board.id)) session.selection.wireframes = ALL_BOARDS;
            close();
            renderArtifacts(session);
            host.toast?.(`Deleted "${board.title}".`, 'success');
        });
        $('[data-pop-form] input[name="title"]').focus();
    }

    // "View all boards" (storyboard plans): each real board's strip, stacked inside its own collapsible card with header & far-right cog.
    function mountAllBoards(session, boards, panel, preview, choices) {
        preview.classList.add('plan-all-boards');
        session.ifaceShots = (session.ifaceShots || 0) + 1;
        session.collapsedBoards ||= new Set();
        const cleanups = [];
        const sections = [];
        let toggleAllBtn = null;
        const syncToggleAll = () => {
            if (!toggleAllBtn) return;
            const allCollapsed = sections.length > 0 && sections.every(({ id }) => session.collapsedBoards.has(id));
            toggleAllBtn.textContent = allCollapsed ? 'Expand all' : 'Collapse all';
            toggleAllBtn.setAttribute('aria-pressed', String(allCollapsed));
        };
        panel.querySelector('[data-boards-toggle-all]')?.remove();
        const toolbar = panel.querySelector('.plan-artifact-picker');
        if (boards.length > 1 && toolbar) {
            toggleAllBtn = document.createElement('button');
            toggleAllBtn.type = 'button';
            toggleAllBtn.className = 'header-button plan-all-boards-toggle-all';
            toggleAllBtn.dataset.boardsToggleAll = '';
            toggleAllBtn.setAttribute('aria-pressed', 'false');
            toggleAllBtn.textContent = 'Collapse all';
            toggleAllBtn.addEventListener('click', () => {
                const collapseAll = !sections.every(({ id }) => session.collapsedBoards.has(id));
                for (const entry of sections) entry.setCollapsed(collapseAll);
                syncToggleAll();
            });
            toolbar.prepend(toggleAllBtn);
            cleanups.push(() => toggleAllBtn?.remove());
        }
        for (const board of boards) {
            const section = document.createElement('section');
            section.className = 'plan-all-board';
            const boardKeyId = String(board.id);
            const generative = isGenerativeContent(board.content);
            const isMain = isMainBoardContent(board.content);
            const dur = readBoardDuration(board.content);
            section.innerHTML = `<div class="plan-all-board-host plan-erd plan-iface${generative ? ' plan-gen-host' : ''}"><header class="plan-all-board-head"><button type="button" class="plan-all-board-toggle" data-board-collapse="${esc(boardKeyId)}" aria-expanded="true" title="Collapse or expand ${esc(board.title)}"><svg class="plan-all-board-chevron" width="14" height="14" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 6l4 4 4-4"/></svg><span class="plan-all-board-title">${esc(board.title)}</span></button><div class="plan-all-board-right">${dur != null ? `<span class="plan-board-kind-badge">${dur}s</span>` : ''}${isMain ? '<span class="plan-board-main-badge">Main</span>' : ''}${generative ? '<span class="plan-board-kind-badge">Generative</span>' : ''}${boardCogHtml(board)}</div></header></div>`;
            preview.append(section);
            const hostEl = section.querySelector('.plan-all-board-host');
            const headEl = section.querySelector('.plan-all-board-head');
            const toggleBtn = section.querySelector('[data-board-collapse]');
            const setCollapsed = (collapsed) => {
                if (collapsed) session.collapsedBoards.add(boardKeyId);
                else session.collapsedBoards.delete(boardKeyId);
                section.classList.toggle('is-collapsed', collapsed);
                toggleBtn?.setAttribute('aria-expanded', String(!collapsed));
            };
            toggleBtn?.addEventListener('click', () => {
                setCollapsed(!section.classList.contains('is-collapsed'));
                syncToggleAll();
            });
            section.querySelector('[data-board-cog]')?.addEventListener('click', (e) => {
                e.stopPropagation();
                openBoardSettings(session, board, e.currentTarget);
            });
            session.previewCleanup = null;
            const mounted = generative ? mountGenerativeBoard(session, board, hostEl) : mountIfaceCanvas(session, board, panel, hostEl, choices, { embedded: true });
            if (mounted && session.previewCleanup) {
                cleanups.push(session.previewCleanup);
                if (headEl) hostEl.append(headEl);
            } else {
                hostEl.innerHTML = '';
                if (headEl) hostEl.append(headEl);
                const empty = document.createElement('p');
                empty.className = 'plan-empty-hint';
                empty.textContent = 'This board has no shots yet.';
                hostEl.append(empty);
            }
            if (session.collapsedBoards.has(boardKeyId)) setCollapsed(true);
            sections.push({ id: boardKeyId, setCollapsed });
        }
        syncToggleAll();
        session.ifaceFocusKey = null;
        session.previewCleanup = () => { session.ifaceShots += 1; session.resetZoom = null; cleanups.forEach((fn) => fn()); };
    }
    // The workspace sitemap is browsable before its first outline exists. A single saved
    // outline (or an opened outline) still uses the page view.
    function mountIfaceCanvas(session, item, panel, preview, choices, { embedded = false } = {}) {
        const viewKey = item?.id ?? DISCOVERED_PAGES;
        const content = item?.content || '';
        let parsed;
        try { parsed = item ? parseWireframe(content) : null; } catch { return false; }
        const screens = parsed?.screens || [];
        if (item?.item_type === 'reviewed_stencil' && screens.length === 1) return false;
        const openId = session.openPage?.[viewKey];
        if (!embedded && openId && screens.some((s) => String(s.id) === String(openId))) return false;
        const sitemap = session.workspace?.sitemap;
        const hasDiscoveredRoutes = sitemap?.nodes?.some(node => node.kind === 'page' && node.route);
        const mapScreens = hasDiscoveredRoutes && content.includes('heading "No route table detected"')
            ? screens.filter(screen => screen.label !== 'No routes found' || screen.attrs?.route)
            : screens;
        const sidecar = readSidecar(content, 'wire');
        const fullModel = buildIfaceModel({ sitemap, screens: mapScreens, captures: pageCaptureFor(session.workspace), meta: sidecar.nodes, source: content });
        const journey = (session.ifaceJourney ||= {});
        const pinnedJourney = journey[viewKey];
        const matches = pinnedJourney && !fullModel.byKey.has(pinnedJourney.key)
            ? fullModel.nodes.filter(node => node.route === pinnedJourney.route && node.method === pinnedJourney.method
                && node.kind === pinnedJourney.kind && (node.route || node.label === pinnedJourney.label))
            : [];
        const anchor = matches.length === 1 ? matches[0].key : pinnedJourney?.key;
        const model = focusIfaceJourney(fullModel, anchor);
        const scoped = model !== fullModel;
        const cameraKey = scoped ? `${viewKey}:${anchor}` : viewKey;
        if (!model.nodes.length) return false;
        if (!embedded && screens.length === 1 && mapScreens.length === 1 && model.nodes.length === 1 && model.nodes[0].kind !== 'endpoint') return false;
        if (item) (session.pages ||= {})[item.id] = null;
        const history = item ? ifaceHistory(session, item) : null;
        session.ifaceView ||= {}; session.ifaceSel ||= {};
        const width = Math.max(320, (preview.clientWidth || 900) - 24);
        const height = embedded ? 430 : Math.max(240, Math.round(availableBottom(preview) - Math.max(0, preview.getBoundingClientRect().top) - 40));
        const byScreen = new Map(screens.map((s) => [String(s.id), s]));
        const ctx = item ? nodeCtx(session, item) : null;
        const pickerState = (session.ifacePicker ||= {})[viewKey] ||= {};
        const allLinks = session.ifaceAllLinks ||= {};
        if (allLinks[viewKey] == null) allLinks[viewKey] = false;
        ensureIfaceLayout(session);
        if (session.ifaceLayoutLoaded) session.ifaceLayoutMounted = true;
        const isStoryboard = isStoryboardWorkspace(session, model);
        const panelSource = !isStoryboard && item ? advancedButton({ title: 'Advanced · page source', text: () => item.content || '', onApply: (text) => applyPageSource(session, item, text) }) : null;
        let restoringSelection = false;
        const previewAssetsForCanvas = sessionAssets(session);
        const canRenderLiveMiniStencils = !isStoryboard && item?.content && (model.nodes || []).length <= 80;
        const MINI_STENCIL_CSS = [
            'html,body{margin:0!important;padding:0!important;background:#fff!important;overflow:hidden!important}',
            '.sheet{padding:0!important;margin:0!important;max-width:none!important;width:640px!important}',
            '.canvas{position:static!important;width:640px!important;height:auto!important;display:flex!important;flex-direction:column!important;gap:6px!important;padding:8px!important;box-sizing:border-box!important}',
            '.node{position:static!important;width:auto!important;height:auto!important;min-height:0!important;padding:8px!important;box-sizing:border-box!important}',
            '.node.screen,.node[data-type="screen"]{display:flex!important;flex-direction:column!important;gap:8px!important;padding:0!important;border:0!important;background:transparent!important}',
            '.node.header,.node[data-type="header"],header.node{display:flex!important;flex-direction:row!important;align-items:center!important;justify-content:space-between!important;max-height:34px!important;overflow:hidden!important;padding:5px 10px!important;background:#f1f5f9!important;border:1px solid #cbd5e1!important;border-radius:6px!important}',
            '.node.header .node.image,.node[data-type="header"] .node[data-type="image"],header .node.image{display:none!important}',
            '.node.nav,.node[data-type="nav"],nav.node{display:flex!important;flex-direction:row!important;flex-wrap:nowrap!important;gap:12px!important;padding:0!important;border:0!important;background:transparent!important}',
            '.node.row,.node[data-type="row"]{display:flex!important;flex-direction:row!important;gap:8px!important;align-items:stretch!important}',
            '.node.grid,.node[data-type="grid"]{display:grid!important;grid-template-columns:repeat(var(--columns,3),minmax(0,1fr))!important;gap:8px!important}',
            '.node.card,.node[data-type="card"]{background:#f8fafc!important;border:1.5px solid #cbd5e1!important;border-radius:8px!important;padding:8px!important}',
            '.node.section,.node[data-type="section"],.node.hero,.node[data-type="hero"]{background:#fff!important;border:1px solid #e2e8f0!important;border-radius:8px!important;padding:10px!important;display:flex!important;flex-direction:column!important;gap:6px!important}',
            '.node.image,.node[data-type="image"]{min-height:48px!important;max-height:76px!important;background:#e2e8f0!important;border:1.5px solid #cbd5e1!important;border-radius:6px!important}',
            '.label.heading,.node.heading,.node[data-type="heading"]{font-size:22px!important;line-height:1.2!important;font-weight:800!important;color:#0f172a!important}',
            '.node.button,.node[data-type="button"],button{background:#2563eb!important;color:#fff!important;border-color:#1d4ed8!important;border-radius:6px!important;font-weight:700!important;font-size:14px!important;padding:6px 12px!important}',
            'input,textarea,select{border:2px solid #94a3b8!important;background:#f8fafc!important;border-radius:5px!important;height:26px!important;min-height:26px!important}',
            'textarea{height:44px!important}',
        ].join('');
        const canvas = createIfaceCanvas({
            model, isStoryboard, aspect: Math.min(2.4, Math.max(0.5, width / height)),
            stencilPreviewHtml: canRenderLiveMiniStencils ? (n) => {
                if (!n?.screenId) return '';
                try {
                    return renderWireframe(item.content, item.title || '', n.screenId, previewAssetsForCanvas, { interactive: false, baseCss: MINI_STENCIL_CSS })?.html || '';
                } catch {
                    return '';
                }
            } : null,
            view: session.ifaceView[cameraKey] || null, selectedKey: session.ifaceSel[viewKey] || null,
            focusKey: session.ifaceFocusKey || null,
            pinned: scoped ? {} : session.ifaceLayout || {},
            frames: sidecar.frames || [],
            layoutMode: (session.ifaceLayoutMode ||= {})[viewKey] || 'auto',
            onLayoutModeChange: (mode) => { (session.ifaceLayoutMode ||= {})[viewKey] = mode; },
            showAllLinks: allLinks[viewKey],
            onAddAssets: () => root.querySelector('#plan-attachment')?.click(),
            onPin: (nodes) => {
                if (scoped) return;
                session.ifaceLayout = nodes;
                api(path(session, '/interface-layout'), { method: 'PUT', body: { nodes } }).catch(() => {});
            },
            onAddPage: (opener) => addPageDrawer(session, item, { opener }),
            onAddEndpoint: (opener) => addPageDrawer(session, item, { endpoint: true, opener }),
            ...(item && {
                canUndo: history.undo.length > 0, canRedo: history.redo.length > 0,
                onFramesChange: async (nextFrames) => {
                    try {
                        const updated = updateFramesMeta(item.content || '', 'wire', nextFrames);
                        await applyPageSource(session, item, updated);
                    } catch (error) { host.toast?.(error.message || 'Could not save frames.', 'error'); }
                },
                onConnect: async (from, to) => {
                    try {
                        const target = byScreen.get(to.screenId), source = byScreen.get(from.screenId);
                        if (!target || !source || item.content !== content) throw new Error('The outline changed. Open the map again before connecting pages.');
                        const next = target.attrs.id ? { content, id: target.attrs.id } : ensureScreenId(content, target.line);
                        const links = { ...from.links, [next.id]: from.links?.[next.id] || '' };
                        const updated = updateNodeMeta(next.content, 'wire', { ...screenNode(source), patch: { links } });
                        await applyPageSource(session, item, updated.content);
                        host.toast?.(`Linked ${from.label} to ${to.label}.`, 'success');
                    } catch (error) { host.toast?.(error.message || 'Could not connect pages.', 'error'); }
                },
                onBranch: (from, pos) => addPageDrawer(session, item, { linkFrom: from, pinAt: pos }),
                onEdgeUpdate: async (from, to, edgeLabel) => {
                    try {
                        const target = byScreen.get(to.screenId), source = byScreen.get(from.screenId);
                        if (!target || !source || item.content !== content) throw new Error('The outline changed. Reopen the map before editing links.');
                        const next = target.attrs.id ? { content, id: target.attrs.id } : ensureScreenId(content, target.line);
                        const links = { ...from.links, [next.id]: edgeLabel };
                        const updated = updateNodeMeta(next.content, 'wire', { ...screenNode(source), patch: { links } });
                        await applyPageSource(session, item, updated.content);
                        host.toast?.('Connection label saved.', 'success');
                    } catch (error) { host.toast?.(error.message || 'Could not update connection.', 'error'); }
                },
                onEdgeDelete: async (from, to) => {
                    try {
                        const target = byScreen.get(to.screenId), source = byScreen.get(from.screenId);
                        if (!target || !source || item.content !== content) throw new Error('The outline changed. Reopen the map before removing links.');
                        const targetId = target.attrs.id || to.screenId;
                        const links = { ...from.links };
                        delete links[targetId];
                        const updated = updateNodeMeta(content, 'wire', { ...screenNode(source), patch: { links } });
                        await applyPageSource(session, item, updated.content);
                        host.toast?.(`Removed link from ${from.label} to ${to.label}.`, 'success');
                    } catch (error) { host.toast?.(error.message || 'Could not remove connection.', 'error'); }
                },
                onTidy: () => host.toast?.('Reset cards to organized bands.', 'success'),
                ...(isStoryboard && {
                    onOpenShot: (node) => openShotModal(session, item, node, canvas.el, model),
                    ...(!scoped && { onReorder: (keys) => saveFrameOrder(session, item, keys.map((key) => model.byKey.get(key)).filter(Boolean)) }),
                }),
                onUndo: () => ifaceStep(session, item, 'undo'), onRedo: () => ifaceStep(session, item, 'redo'),
            }),
            onViewChange: (view) => { session.ifaceView[cameraKey] = view; },
            onSelect: (node) => {
                session.ifaceSel[viewKey] = node?.key || null;
                if (!isStoryboard) return;
                const timing = node ? parseShotTiming(node, item?.content || '') : null;
                if (restoringSelection && !canvas.el.isConnected) return;
                const ordered = storyboardOrder(fullModel.nodes);
                const meta = node && readSidecar(content, 'wire').nodes[node.screenKey || node.key];
                showShotNotes(session, ordered, ordered.findIndex(n => n.key === node?.key), meta,
                    opener => openShotModal(session, item, node, canvas.el, model, opener));
                setStudioContext(session, 'storyboard_shot', node ? { board_id: item?.id ?? null, item_id: node.key, title: String(node.label || '').replace(/\s*\(\d+(?:\.\d+)?s\s*-\s*\d+(?:\.\d+)?s\)\s*$/i, ''), notes: studioClip(node.note), start_s: timing.start_s, end_s: timing.end_s } : null, () => canvas.el.isConnected, { restore: restoringSelection });
            },
            onOpen: (node, layer) => { if (!openIfacePage(session, item, node, layer)) canvas.select(node?.key, { focus: true }); },
            panelHtml: (node) => ifacePanelHtml(node, model, pickerState.hasSelection, Boolean(item), item?.content || ''),
            onPanel: (box, node) => {
                const timingForm = box.querySelector('[data-shot-timing-form]');
                if (timingForm && item) {
                    const durEl = timingForm.querySelector('[data-shot-dur]');
                    const recalc = () => {
                        const d = Number(timingForm.elements.end_s.value) - Number(timingForm.elements.start_s.value);
                        if (durEl) durEl.textContent = Number.isFinite(d) && d > 0 ? `${d.toFixed(2)}s` : '—';
                    };
                    timingForm.elements.start_s.addEventListener('input', recalc);
                    timingForm.elements.end_s.addEventListener('input', recalc);
                    timingForm.addEventListener('submit', async (ev) => {
                        ev.preventDefault();
                        const btn = timingForm.querySelector('button[type="submit"]');
                        btn.disabled = true;
                        try {
                            await saveShotTiming(session, item, node, timingForm.elements.start_s.value, timingForm.elements.end_s.value);
                        } catch (err) {
                            host.toast?.(err?.message || 'Could not update shot timing.', 'error');
                            btn.disabled = false;
                        }
                    });
                }
                box.querySelector('[data-iface-regen]')?.addEventListener('click', (ev) => openRegenerateFrameDrawer(session, item, node, model, ev.currentTarget));
                box.querySelector('[data-iface-journey]')?.addEventListener('click', () => {
                    const { key, route, method, kind, label } = node;
                    journey[viewKey] = { key, route, method, kind, label };
                    delete session.ifaceView[`${viewKey}:${node.key}`];
                    session.ifaceSel[viewKey] = null;
                    renderArtifacts(session);
                });
                box.querySelector('[data-iface-results]')?.addEventListener('click', (e) => openPicker(e.currentTarget));
                box.querySelector('[data-iface-open]')?.addEventListener('click', () => openIfacePage(session, item, node, 'compare'));
                box.querySelector('[data-iface-frac]')?.addEventListener('click', () => openIfacePage(session, item, node, 'frac'));
                const linkForm = box.querySelector('[data-iface-link-form]');
                if (linkForm && item && node.screenId) {
                    const sel = linkForm.querySelector('select');
                    const btn = linkForm.querySelector('button[type="submit"]');
                    sel.addEventListener('change', () => { btn.disabled = !sel.value; });
                    linkForm.addEventListener('submit', async (ev) => {
                        ev.preventDefault();
                        const targetNode = model.byKey.get(sel.value);
                        if (!targetNode || !targetNode.screenId) return;
                        btn.disabled = true;
                        try {
                            const target = byScreen.get(targetNode.screenId), source = byScreen.get(node.screenId);
                            if (!target || !source || item.content !== content) throw new Error('The outline changed. Reopen the map before linking.');
                            const next = target.attrs.id ? { content, id: target.attrs.id } : ensureScreenId(content, target.line);
                            const links = { ...node.links, [next.id]: node.links?.[next.id] || '' };
                            const updated = updateNodeMeta(next.content, 'wire', { ...screenNode(source), patch: { links } });
                            await applyPageSource(session, item, updated.content);
                            host.toast?.(`Linked ${node.label} to ${targetNode.label}.`, 'success');
                        } catch (error) {
                            host.toast?.(error.message || 'Could not link pages.', 'error');
                            btn.disabled = false;
                        }
                    });
                }
                box.querySelector('[data-iface-create]')?.addEventListener('click', (e) => addPageDrawer(session, item, { label: node.label, route: node.route, opener: e.currentTarget }));
                box.querySelector('[data-iface-source]')?.addEventListener('click', () => panelSource.click());
                box.querySelectorAll('[data-iface-follow]').forEach(button => button.addEventListener('click', () => {
                    const key = button.dataset.ifaceFollow;
                    canvas.select(key);
                    canvas.reveal(key, { readable: true });
                    box.scrollTop = 0;
                    box.querySelector('h4').focus({ preventScroll: true });
                }));
                const nodeBtn = box.querySelector('[data-iface-node]');
                if (nodeBtn) {
                    nodeBtn.setAttribute('aria-haspopup', 'dialog');
                    nodeBtn.addEventListener('click', () => { const screen = byScreen.get(node.screenId); if (screen) openNodePopover(nodeBtn, screenNode(screen), ctx); });
                }
            },
        });
        if (!embedded) session.ifaceFocusKey = null;
        const finderSlot = canvas.dock.querySelector('[data-iface="finder-slot"]');
        const openPicker = mountPagePicker(finderSlot, fullModel.nodes, node => {
            pickerState.hasSelection = true;
            if (!model.byKey.has(node.key)) {
                delete journey[viewKey];
                session.ifaceSel[viewKey] = node.key;
                renderArtifacts(session);
            } else {
                canvas.select(node.key, { focus: true });
                canvas.reveal(node.key, { readable: true });
            }
        }, pickerState);
        if (scoped) {
            const exit = document.createElement('button');
            exit.className = 'header-button iface-exit-journey';
            exit.type = 'button';
            exit.textContent = 'All routes';
            exit.onclick = () => { delete journey[viewKey]; renderArtifacts(session); };
            canvas.el.querySelector('.erd-body').append(exit);
        }
        if (panelSource) canvas.setAdvanced?.(panelSource);
        const docs = choices.length;
        const endpoints = model.nodes.filter((node) => node.kind === 'endpoint').length;
        const guidance = model.nodes.filter((node) => node.lane === 'guidance').length;
        const pages = model.nodes.filter((node) => node.lane !== 'guidance' && node.kind !== 'endpoint').length;
        // Quiet one-line status at the end of the bottom-left dock; the detail lives in its tooltip.
        const countText = isStoryboard
            ? `${pages} ${pages === 1 ? 'shot' : 'shots'}`
            : `${pages} ${pages === 1 ? 'page' : 'pages'}`;
        const countTitle = [
            `${countText}${endpoints ? ` · ${endpoints} ${endpoints === 1 ? 'endpoint' : 'endpoints'}` : ''}${guidance ? ` · ${guidance} guidance ${guidance === 1 ? 'item' : 'items'}` : ''}${docs ? ` · ${docs} ${docs === 1 ? 'document' : 'documents'}` : ''}`,
            model.hidden?.length ? `${model.hidden.length} placeholder, example, stale or journey-map ${model.hidden.length === 1 ? 'item' : 'items'} hidden` : '',
            provenanceText(item),
        ].filter(Boolean).join('\n');
        canvas.setPageCount?.(countText, countTitle);
        let links = ifaceActions?.querySelector('#plan-all-links');
        if (isStoryboard) { links?.remove(); links = null; }
        else if (!links && ifaceActions) { ifaceActions.insertAdjacentHTML('afterbegin', ALL_LINKS_BUTTON_HTML); links = ifaceActions.querySelector('#plan-all-links'); }
        if (links) {
            links.hidden = !canvas.canFilterLinks;
            links.setAttribute('aria-pressed', String(Boolean(allLinks[viewKey])));
            links.onclick = () => {
                const show = !allLinks[viewKey];
                allLinks[viewKey] = show;
                canvas.setAllLinks(show);
                links.setAttribute('aria-pressed', String(show));
            };
        }
        preview.classList.add('plan-erd', 'plan-iface');
        const hostEl = document.createElement('div');
        hostEl.className = 'erd-host';
        hostEl.append(canvas.el);
        preview.append(hostEl);
        requestAnimationFrame(() => { restoringSelection = true; try { canvas.mounted(); } finally { restoringSelection = false; } paintStudioContext(session); });
        session.resetZoom = () => canvas.resetZoom();
        if (!embedded) session.ifaceShots = (session.ifaceShots || 0) + 1;
        const shotGeneration = session.ifaceShots;
        session.previewCleanup = () => { if (!embedded) session.ifaceShots += 1; session.resetZoom = null; canvas.destroy(); };
        loadIfaceShots(session, model, canvas, shotGeneration);
        const docErrors = (parsed?.diagnostics || []).filter((d) => d.severity === 'error');
        if (docErrors.length) preview.insertAdjacentHTML('beforeend', `<div class="plan-wireframe-diagnostics" role="status"><strong>${docErrors.length} problem(s) in the page outline</strong></div>`);
        return true;
    }

    // "Reload latest (your version is copied)": keep the user's version (clipboard + session copy),
    // drop the stale draft/editor, fetch the workspace and re-render with the newest revision.
    // Databases drawer applied a schema (N5 phase 4): reload, show the ERD it wrote (new per-link ERD or this one).
    async function schemaApplied(session, updated) {
        try { await reload(session); } catch (error) { host.toast?.(`Could not load the updated ERD: ${error?.message || 'unknown error'}`, 'error'); return; }
        if (updated?.id != null) { session.selection ||= {}; session.selection[session.tab] = String(updated.id); }
        renderArtifacts(session);
    }

    async function reloadLatest(session, item, mine, key = item.id) {
        session.conflictCopies ||= {};
        session.conflictCopies[key] = mine;
        let copied = false;
        try { await navigator.clipboard?.writeText(mine); copied = Boolean(navigator.clipboard); } catch { copied = false; }
        delete session.inlineDrafts?.[key];
        const entry = session.erdEditors?.[item.id];
        if (entry) { entry.editor.destroy(); delete session.erdEditors[item.id]; }
        try { await reload(session); } catch (error) { host.toast?.(`Could not load the latest version: ${error?.message || 'unknown error'}`, 'error'); return; }
        renderArtifacts(session);
        host.toast?.(copied ? 'Loaded the latest version. Your version is on the clipboard.' : 'Loaded the latest version. Your version is kept for this session (clipboard unavailable).');
    }

    async function renderSourceAsset(session, asset, preview) {
        const url = safeUrl(asset.url);
        const goBack = () => {
            session.viewedAsset = null;
            renderArtifacts(session);
        };
        const onKeyDown = (event) => {
            if (event.key === 'Escape') {
                event.preventDefault();
                goBack();
            }
        };
        window.addEventListener('keydown', onKeyDown);
        session.previewCleanup = () => window.removeEventListener('keydown', onKeyDown);
        const heading = document.createElement('div');
        heading.className = 'plan-preview-toolbar';
        const backBtn = document.createElement('button');
        backBtn.type = 'button';
        backBtn.className = 'header-button';
        backBtn.id = 'plan-asset-back';
        backBtn.textContent = '← Back to plan';
        backBtn.onclick = goBack;
        const title = document.createElement('span');
        title.textContent = asset.name;
        heading.append(backBtn, title);
        preview.append(heading);
        if (!url) {
            const msg = document.createElement('p');
            msg.textContent = 'This source is unavailable.';
            preview.append(msg);
            return;
        }
        const original = document.createElement('a');
        original.href = url;
        original.target = '_blank';
        original.rel = 'noopener noreferrer';
        original.textContent = 'Open original';
        heading.append(original);
        if (/^image\//i.test(asset.mime_type || '')) {
            const image = document.createElement('img');
            image.className = 'plan-source-image';
            image.src = url;
            image.alt = asset.name;
            preview.append(image);
        } else if (asset.mime_type === 'application/pdf') {
            try {
                const info = await api(path(session, `/attachments/${encodeURIComponent(asset.id)}/preview-info`));
                if (!preview.isConnected) return;
                const image = document.createElement('img');
                image.className = 'plan-source-image';
                const page = document.createElement('select');
                page.setAttribute('aria-label', 'PDF page');
                page.innerHTML = Array.from({length: info.page_count}, (_, index) => `<option value="${index + 1}">Page ${index + 1} of ${info.page_count}</option>`).join('');
                const show = () => { image.alt = `${asset.name}, page ${page.value}`; image.src = `${url}/preview?page=${page.value}`; };
                page.onchange = show;
                image.onerror = () => { image.alt = 'Preview unavailable. Open the original document.'; };
                if (info.page_count > 1) heading.append(page);
                preview.append(image);
                show();
            } catch (error) {
                if (preview.isConnected) {
                    const message = document.createElement('p');
                    message.textContent = error.message || 'PDF preview is unavailable. Open the original document.';
                    preview.append(message);
                }
            }
        } else {
            const message = document.createElement('p');
            message.textContent = 'This source remains available to the planning agent. Open the original to inspect it.';
            preview.append(message);
        }
    }

    async function reload(session) {
        session.workspace = await api(path(session));
        ensureIfaceLayout(session, { refresh: true });
    }

    // Every completed planning turn (SSE `done`, non-stream POST, send() finally,
    // or the monitor noticing the turn left `running`) must reload the workspace
    // and render artifacts so an open document animates to the applied text.
    async function applyCompletedTurn(session) {
        const prior = session._completedTurn;
        const run = (async () => {
            if (prior) {
                try { await prior; } catch { /* still reload so we are not stuck on a failed first pass */ }
            }
            try { await reload(session); }
            catch (error) { session.error = `Response received, but artifacts could not refresh: ${error.message}`; }
            if (!current(session)) return;
            try { refresh(session); }
            catch (error) {
                console.error(error);
                renderArtifacts(session);
            }
        })();
        session._completedTurn = run;
        return run;
    }

    // SSE `done` can lag behind the server marking the turn complete (buffering, a
    // reader waiting on stream close). Poll independently of `session.pending` so
    // an open document still reloads and animates once the turn is saved.
    function watchTurnCompletion(session, request) {
        session.turnWatch?.stop();
        let stopped = false;
        session.turnWatch = { stop() { stopped = true; } };
        const tick = async () => {
            while (!stopped && current(session) && session.messageRequest?.id === request.id) {
                try {
                    const conversation = await api(conversationPath(session));
                    if (stopped) return;
                    const receipt = messageReceipt(conversation, request);
                    // Only this turn's receipt — conversation.status may already be
                    // complete from another chat and must not stop the watcher early.
                    const status = receipt?.status;
                    if (status && (savedMessageStatuses.includes(status) || status === 'error' || status === 'interrupted')) {
                        session.conversation = conversation;
                        if (conversation.chat_id && !session.chatId) {
                            session.chatId = conversation.chat_id;
                            rememberPlanChat(session);
                        }
                        reconcileMessage(session);
                        await applyCompletedTurn(session);
                        return;
                    }
                } catch { /* retry until the turn settles or send() stops the watch */ }
                await new Promise((resolve) => setTimeout(resolve, 250));
            }
        };
        tick();
    }

    function ensureIfaceLayout(session, { refresh = false } = {}) {
        if (!session?.id) return null;
        if (!refresh && session.ifaceLayoutLoaded) return session.ifaceLayoutPromise || null;
        const previous = session.ifaceLayoutPromise;
        session.ifaceLayoutPromise = api(path(session, '/interface-layout')).then((result) => {
            const incoming = result?.nodes && typeof result.nodes === 'object' ? result.nodes : {};
            session.ifaceLayout = { ...incoming, ...(session.ifaceLayout || {}) };
            session.ifaceLayoutLoaded = true;
            if (!session.ifaceLayoutMounted && Object.keys(incoming).length && current(session) && session.tab === 'wireframes') {
                session.ifaceLayoutMounted = true;
                renderArtifacts(session);
            }
            session.ifaceLayoutMounted = true;
            return session.ifaceLayout;
        }).catch(() => {
            session.ifaceLayout ||= {};
            session.ifaceLayoutLoaded = true;
            session.ifaceLayoutMounted = true;
            return session.ifaceLayout;
        });
        return previous || session.ifaceLayoutPromise;
    }

    function rememberPlanChat(session) {
        rememberChat(tabStore(), session.scope, session.chatId);
        rememberChat(chatStore(), session.id, session.chatId);
    }

    function saveDraft(session) {
        const key = draftKey(session, session.chatId);
        try {
            const store = tabStore();
            if (!store) return false;
            if (!session.draft && !session.attachments.length && !session.messageRequest) {
                store.removeItem(key);
                return true;
            }
            const item = selected(session);
            store.setItem(key, JSON.stringify({
                draft: session.draft, draftVersion: session.draftVersion, messageRequest: session.messageRequest,
                attachmentIds: session.attachments.map(asset => asset.id), viewedAsset: session.viewedAsset,
                provider: session.provider, model: session.model, tab: session.tab, itemId: item?.id,
                pageId: session.pages?.[item?.id],
            }));
            return true;
        } catch { return false; }
    }

    function moveFirstDraft(session) {
        if (!saveDraft(session)) return;
        try { tabStore()?.removeItem(draftKey(session, null)); } catch { /* tab storage unavailable */ }
    }

    function readDraft(session, chatId) {
        try {
            const saved = JSON.parse(tabStore()?.getItem(draftKey(session, chatId)) || 'null');
            if (typeof saved?.draft !== 'string' || !Array.isArray(saved.attachmentIds)) return null;
            const assets = new Map((session.conversation.attachments || []).map(asset => [String(asset.id), asset]));
            saved.attachments = saved.attachmentIds.map(id => assets.get(String(id))).filter(Boolean);
            if (!assets.has(String(saved.viewedAsset))) saved.viewedAsset = null;
            return saved;
        } catch { return null; }
    }

    function applyDraft(session, saved) {
        session.draft = saved?.draft || '';
        session.draftVersion = saved?.draftVersion || 0;
        session.messageRequest = saved?.messageRequest || null;
        session.attachments = [...(saved?.attachments || [])];
        session.viewedAsset = saved?.viewedAsset || null;
        if (current(session)) root.querySelector('#plan-language-input').value = session.draft;
        if (!Object.hasOwn(TABS, saved?.tab)) return;
        session.tab = saved.tab;
        session.selection[saved.tab] = saved.itemId;
        if (saved.itemId && saved.tab === 'wireframes') {
            (session.pages ||= {})[saved.itemId] = saved.pageId || null;
            (session.openPage ||= {})[saved.itemId] = saved.pageId || null;
        }
    }

    async function load(session) {
        if (session.pending) return;
        session.polling?.stop();
        const refreshWorkspace = session.loaded;
        session.pending = 'Loading conversation...';
        session.error = '';
        session.errorSource = '';
        controls(session);
        try {
            // Conversation and provider list load in parallel (was a sequential waterfall).
            planningProviders ||= api('/llms/available-providers?type=planning').then((data) => data.providers || []).catch((error) => { planningProviders = null; throw error; });
            const previousChat = session.chatId || null;
            let requestedChat = previousChat || rememberedChat(tabStore(), session.scope) || rememberedChat(chatStore(), session.id);
            let [conversation] = await Promise.all([api(conversationPath(session, requestedChat)).catch((error) => {
                if (error?.status !== 404 || !requestedChat) throw error;
                requestedChat = null;                       // remembered chat no longer exists
                return api(conversationPath(session, null));
            }), planningProviders]);
            const active = pickActiveChat(conversation.chats, requestedChat, conversation.chat_id);
            if (active && active !== conversation.chat_id) conversation = await api(conversationPath(session, active));
            const receivedChat = conversation.chat_id || null;
            const currentFirstReceipt = !previousChat && messageReceipt(conversation, session.messageRequest);
            if (session.loaded && previousChat !== receivedChat && !currentFirstReceipt) {
                activateChatConversation(session, conversation);
            } else {
                session.conversation = conversation;
                if (!currentFirstReceipt) session.chatId = receivedChat;
            }
            let firstDraft = false;
            if (!session.loaded && !session.draftVersion) {
                let saved = readDraft(session, session.chatId);
                if (!saved && session.chatId) {
                    const provisional = readDraft(session, null);
                    if (messageReceipt(conversation, provisional?.messageRequest)) {
                        saved = provisional;
                        firstDraft = true;
                    }
                }
                if (saved) {
                    applyDraft(session, saved);
                    session.provider = saved.provider;
                    session.model = saved.model;
                }
            }
            reconcileMessage(session);
            rememberPlanChat(session);
            if (firstDraft) moveFirstDraft(session);
            const remembered = rememberedRoute(routeStore(), session.id);
            // Server default route (settings) only fills a chat that has no route of its own.
            const fallback = conversation.default_route || {};
            session.provider = session.provider || conversation.provider || remembered?.provider || fallback.provider || '';
            session.model = session.model || conversation.model_name || (remembered?.provider === session.provider ? remembered.model : '') || (fallback.provider === session.provider ? fallback.model_name : '') || '';
            session.loaded = true;
            if (current(session)) {
                root.querySelector('#plan-provider').innerHTML = providerOptions(session);
                root.querySelector('#plan-model').innerHTML = modelOptions(session);
            }
            session.providers = await planningProviders;
            if (current(session)) root.querySelector('#plan-provider').innerHTML = providerOptions(session);
            // Models only need the saved provider, so they load alongside the workspace reload.
            await Promise.all([refreshWorkspace ? reload(session) : null, loadModels(session)]);
        } catch (error) { session.error = error.message || 'Could not load conversation. Refresh to retry.'; session.errorSource = 'load'; }
        finally { session.pending = ''; session.pollError = ''; refresh(session); monitor(session); }
    }

    function restoreFailedDraft(session, request) {
        if (!request?.draft) return;
        if (!session.draft.trim()) {
            session.draft = request.draft;
            session.draftVersion++;
            if (current(session)) {
                const input = root.querySelector('#plan-language-input');
                if (input) input.value = session.draft;
            }
            saveDraft(session);
        }
    }

    function acknowledgeMessage(session, request) {
        if (session.draftVersion === request.version) {
            session.draft = '';
            if (current(session)) root.querySelector('#plan-language-input').value = '';
        }
        session.optimisticUserText = '';
        session.attachments = session.attachments.filter((asset) => !request.attachments.includes(asset.id));
        session.messageRequest = null;
        session.error = '';
        saveDraft(session);
    }

    function reconcileMessage(session) {
        const request = session.messageRequest;
        if (!request) return null;
        const receipt = messageReceipt(session.conversation, request);
        if (!receipt) return null;
        const firstChat = !session.chatId && session.conversation.chat_id;
        session.chatId = session.conversation.chat_id || session.chatId;
        rememberPlanChat(session);
        if (savedMessageStatuses.includes(receipt.status)) {
            acknowledgeMessage(session, request);
        } else if (receipt.status === 'error' || receipt.status === 'interrupted') {
            restoreFailedDraft(session, request);
            session.optimisticUserText = '';
            session.messageRequest = null;
            session.error = receipt.status === 'interrupted'
                ? 'The planning turn was interrupted. Your draft is preserved.'
                : 'The assistant could not complete this request. Your draft is preserved.';
        } else {
            session.error = '';
        }
        if (firstChat) moveFirstDraft(session);
        return receipt.status;
    }

    // ---- Studio selection context -----------------------------------------------------------------------------
    // The node, shot or clip the user last picked on the generative canvas, storyboard or timeline. It shows as a chip above
    // the composer and rides along with the next message as a one-line prefix (the message route takes no extra fields).
    const STUDIO_LABELS = { canvas_node: 'Canvas node', storyboard_shot: 'Storyboard shot', timeline_clip: 'Timeline clip', timeline_audio: 'Timeline audio', timeline_step: 'Guide step', timeline_layer: 'Timeline layer' };
    const studioClip = (text, max = 240) => { const s = String(text ?? '').replace(/\s+/g, ' ').trim(); return s.length > max ? `${s.slice(0, max - 1)}…` : s; };
    function liveStudioContext(session) {
        const ctx = session.studioContext;
        if (!ctx) return null;
        try { return ctx.alive() ? ctx : null; } catch { return null; }
    }
    function paintStudioContext(session) {
        if (!current(session)) return;
        const slot = root.querySelector('#plan-studio-context');
        if (!slot) return;
        const ctx = liveStudioContext(session);
        const outline = buildBoardSitemapSummary(session);
        if (!ctx && !outline) { slot.replaceChildren(); return; }
        const outlineChip = outline ? `<span class="context-chip" data-board-sitemap="${esc(outline.kind)}"><span title="The assistant can see this board's outline">${esc(outline.chip)}</span></span>` : '';
        const label = ctx ? `${STUDIO_LABELS[ctx.surface]} · ${ctx.title}` : '';
        slot.innerHTML = outlineChip + (ctx ? `<span class="context-chip" data-studio-context="${esc(ctx.surface)}"><span title="${esc(label)}">${esc(label)}</span><button type="button" data-clear-studio-context aria-label="Clear ${esc(STUDIO_LABELS[ctx.surface])} context" title="Clear selection context">×</button></span>` : '');
        const clear = slot.querySelector('[data-clear-studio-context]');
        if (clear) clear.onclick = () => { session.studioContext = null; paintStudioContext(session); };
    }
    const canvasNodeFields = (boardId, node) => ({ board_id: boardId, item_id: node.id, title: node.title || `${NODE_KINDS[node.kind].label} ${node.id.slice(1)}`, kind: node.kind, notes: studioClip(node.text) });
    const timelineClipFields = (clip, index) => ({ board_id: clip.board, item_id: clip.node?.key ?? null, title: clip.caption || `Shot ${index + 1}`, notes: studioClip(clip.note), start_s: Math.round(clip.start * 100) / 100, end_s: Math.round(clip.end * 100) / 100 });
    // fields = null means "nothing selected on this surface": it only clears a chip that surface owns.
    // restore: the surface was rebuilt with the same item still selected, so re-attach an existing chip to the new element;
    // it never creates one, so a chip the user cleared stays cleared.
    function setStudioContext(session, surface, fields, alive, { restore = false } = {}) {
        if (restore) {
            const held = session.studioContext;
            if (fields && held && held.surface === surface && String(held.fields.board_id ?? '') === String(fields.board_id ?? '') && held.fields.item_id === fields.item_id) {
                Object.assign(held, { title: studioClip(fields.title, 80) || STUDIO_LABELS[surface], fields, alive });
            }
            paintStudioContext(session);
            return;
        }
        if (!fields) { if (session.studioContext?.surface === surface) session.studioContext = null; }
        else session.studioContext = { surface, title: studioClip(fields.title, 80) || STUDIO_LABELS[surface], fields, alive };
        paintStudioContext(session);
    }
    function studioContextPrefix(ctx) {
        return ctx ? `[Studio context: ${JSON.stringify({ surface: ctx.surface, ...ctx.fields })}]\n\n` : '';
    }

    // ---- Board outline for the agent --------------------------------------------------------------------------------
    // A compact, read-only outline of the board the user is looking at: pages, sections and routes on a website or app board;
    // shots, timings and generative nodes on a video board. It shows as one chip above the composer and rides along with each
    // message as a single-line prefix (the message route takes no extra fields), the same way the studio selection does.
    const OUTLINE_MAX = 1800;
    const OUTLINE_PREFIX = /^\[Board sitemap: [^\n]*\]\n\n/m;
    const CUTROOM_PREFIX = /^\[Cutroom context: [^\n]*\]\n\n/m;
    const withoutBoardOutline = (text) => String(text ?? '').replace(OUTLINE_PREFIX, '').replace(CUTROOM_PREFIX, '');
    const plural = (n, word) => n + ' ' + word + (n === 1 ? '' : 's');
    function websiteSitemapModel(session) {
        const ws = session.workspace;
        const wires = planBoards(session);
        const item = (session.tab === 'wireframes' ? selected(session) : null) || wires.find((it) => it.item_type !== 'reviewed_stencil') || wires[0] || null;
        let parsed = null;
        try { parsed = item ? parseWireframe(item.content || '') : null; } catch { parsed = null; }
        const screens = parsed?.screens || [];
        const hasRoutes = ws.sitemap?.nodes?.some((n) => n.kind === 'page' && n.route);
        const mapScreens = hasRoutes && (item?.content || '').includes('heading "No route table detected"') ? screens.filter((s) => s.label !== 'No routes found' || s.attrs?.route) : screens;
        return buildIfaceModel({ sitemap: ws.sitemap, screens: mapScreens, captures: pageCaptureFor(ws), meta: readSidecar(item?.content || '', 'wire').nodes, source: item?.content || '' });
    }
    // Drops list entries (and says how many) until the one-line JSON fits, so a big board can never flood the context.
    function fitOutline(data, listKeys) {
        for (const key of listKeys) {
            const full = data[key];
            let keep = full.length;
            while (JSON.stringify(data).length > OUTLINE_MAX && keep > 0) {
                keep = Math.floor(keep * 0.8);
                data[key] = full.slice(0, keep);
                data[key + '_omitted'] = full.length - keep;
            }
            if (JSON.stringify(data).length <= OUTLINE_MAX) break;
        }
        return data;
    }
    function computeBoardOutline(session) {
        const ws = session.workspace;
        const name = studioClip(session.board?.title || ws.board_name || 'Plan', 80);
        if (isStoryboardWorkspace(session)) {
            const shots = [];
            let duration = null;
            for (const board of shotBoardItems(session)) {
                let parsed;
                try { parsed = parseWireframe(board.content || ''); } catch { continue; }
                const meta = readSidecar(board.content || '', 'wire').nodes;
                const model = buildIfaceModel({ sitemap: ws.sitemap, screens: parsed?.screens || [], captures: pageCaptureFor(ws), meta, source: board.content || '' });
                if (duration == null && isMainBoardContent(board.content)) duration = readBoardDuration(board.content);
                for (const node of storyboardOrder(model.nodes)) {
                    const timing = parseShotTiming(node, board.content || '');
                    const caption = String(node.label || '').replace(/\s*\(\d+(?:\.\d+)?s\s*-\s*\d+(?:\.\d+)?s\)\s*$/i, '');
                    shots.push(shots.length + 1 + '. ' + studioClip(caption, 60) + ' ' + Math.round(timing.start_s * 100) / 100 + '-' + Math.round(timing.end_s * 100) / 100 + 's');
                }
            }
            const graphs = genBoards(session).map((board) => readGraph(board.content || ''));
            const nodes = graphs.flatMap((graph) => graph.nodes.map((n) => n.id + ' ' + (NODE_KINDS[n.kind]?.label || n.kind) + (n.title ? ': ' + studioClip(n.title, 40) : '')));
            if (!shots.length && !nodes.length) return null;
            const data = { board: name, type: 'video', shots: shots.length, duration_s: duration != null ? Math.round(duration * 100) / 100 : null, generative_nodes: nodes.length, generative_wires: graphs.reduce((sum, graph) => sum + graph.wires.length, 0), shot_list: shots, node_list: nodes };
            const chip = 'Storyboard visible \u00b7 ' + plural(shots.length, 'shot') + (nodes.length ? ' \u00b7 ' + plural(nodes.length, 'node') : '');
            return { kind: 'storyboard', chip, data: fitOutline(data, ['shot_list', 'node_list']) };
        }
        const model = websiteSitemapModel(session);
        const nodes = (model?.nodes || []).filter((n) => n.lane !== 'guidance');
        const pages = nodes.filter((n) => n.kind !== 'endpoint');
        if (!pages.length) return null;
        const keys = new Set(nodes.map((n) => n.key));
        const links = (model.edges || []).filter((e) => e.kind !== 'parent' && !e.chrome && keys.has(e.from) && keys.has(e.to)).length;
        const sections = {};
        for (const n of nodes) sections[n.lane || 'other'] = (sections[n.lane || 'other'] || 0) + 1;
        const routes = [...new Set(pages.map((n) => String(n.route || n.label || '')).filter(Boolean))].sort();
        const data = { board: name, type: session.planSetup?.plan_type || 'website', pages: pages.length, endpoints: nodes.length - pages.length, signed_in_pages: pages.filter((n) => n.access && n.access !== 'public').length, sections, links, routes };
        return { kind: 'sitemap', chip: 'Sitemap visible \u00b7 ' + plural(pages.length, 'page'), data: fitOutline(data, ['routes']) };
    }
    // fresh: true skips the cache (used when sending). The cache key changes whenever a board item, the sitemap or the tab does.
    function buildBoardSitemapSummary(session, { fresh = false } = {}) {
        const ws = session?.workspace;
        if (!ws || !Array.isArray(ws.items)) return null;
        const key = ws.items.map((it) => it.id + ':' + (it.revision_count ?? '') + ':' + (it.content || '').length).join(',') + '|' + (ws.sitemap?.nodes?.length || 0) + '|' + session.tab + '|' + (session.selection?.wireframes ?? '');
        if (!fresh && session.outlineCache?.key === key) return session.outlineCache.value;
        let value = null;
        try { value = computeBoardOutline(session); } catch { value = null; }
        if (value) value.text = '[Board sitemap: ' + JSON.stringify(value.data) + ']\n\n';
        session.outlineCache = { key, value };
        return value;
    }

    function buildCutroomContextPrefix(session) {
        if (!session?.timelineOpen || !session?.activeTimeline) return '';
        let st = null;
        try { st = session.activeTimeline.getState?.(); } catch { st = null; }
        if (!st) return '';
        const t = Number(st.time) || 0;
        const boards = shotBoardItems(session);
        const activeClip = (st.clips || []).find((c) => t >= c.start - 1e-6 && t < c.end - 1e-6) || (st.clips || [])[0] || null;
        const board = boards.find((b) => String(b.id) === String(activeClip?.board)) || boards[0] || null;
        const boardId = board?.id ?? null;
        const activeLayers = (st.layers || []).filter((l) => {
            const ls = Number(l.start) || 0;
            const le = ls + Math.max(0.05, Number(l.duration) || 2);
            return (boardId != null && String(l._boardId ?? boardId) === String(boardId)) || (t >= ls - 1e-6 && t < le - 1e-6);
        });
        const compactLayers = activeLayers.slice(0, 12).map((l) => ({
            id: l.id,
            kind: l.kind,
            lane: l.lane || null,
            name: l.name || null,
            start: Math.round((Number(l.start) || 0) * 100) / 100,
            duration: Math.round((Number(l.duration) || 0) * 100) / 100,
            ...(l.stem ? { stem: l.stem } : {}),
            ...(l.entity_kind ? { entity_kind: l.entity_kind } : {}),
            ...(l.camera_move ? { camera_move: l.camera_move } : {}),
            ...(l.blend_path ? { blend_path: l.blend_path } : {}),
            ...(l.export_media_path || l.mov_path ? { export_media_path: l.export_media_path || l.mov_path } : {}),
            ...(l.webm_path || l.media_path ? { media_path: l.media_path || l.webm_path } : {}),
            ...(Array.isArray(l.lines) ? { lines: l.lines.slice(0, 8) } : {}),
            ...(Array.isArray(l.steps) && (l.id === st.selectedLayerId || String(l._boardId ?? '') === String(boardId ?? ''))
                ? { steps: l.steps.map((s, idx) => ({ index: idx, time: s[0], title: s[1], body: s[2] })) }
                : {}),
        }));
        const pfIssues = Array.isArray(session.cutroomPreflight?.issues) ? session.cutroomPreflight.issues : [];
        const payload = {
            playhead_s: Math.round(t * 100) / 100,
            fps: st.fps || 30,
            production_mode: session.planSetup?.production_mode || null,
            available_3d_templates: ['3d-device-frame', '3d-camera-tilt', '3d-floating-hero'],
            available_blend_files: session.cutroomPreflight?.blend_files || [],
            preflight_warnings: pfIssues.slice(0, 6).map((i) => ({ code: i.code, message: i.detail || i.message || '', time: i.time ?? null })),
            board_id: boardId,
            board_title: board?.title || null,
            expected_revision: board?.revision_count ?? null,
            selected_layer_id: st.selectedLayerId ?? null,
            selected_step_index: st.selectedStepIndex ?? null,
            layers: compactLayers,
        };
        return `[Cutroom context: ${JSON.stringify(payload)}]\n\n`;
    }

    async function send(session) {
        if (blocked(session) || !session.draft.trim() || !modelAvailable(session)) return;
        const attachments = [...new Set([...session.attachments.map((asset) => asset.id), ...(session.viewedAsset ? [Number(session.viewedAsset)] : [])])];
        const selectedItem = session.viewedAsset ? null : selected(session);
        const skillPrefix = (session.selectedSkills || []).length
            ? `[Use skills: ${(session.selectedSkills || []).map((s) => s.id).join(', ')}]\n\n`
            : '';
        const studioPrefix = studioContextPrefix(liveStudioContext(session));
        const cutroomPrefix = buildCutroomContextPrefix(session);
        const outlinePrefix = buildBoardSitemapSummary(session, { fresh: true })?.text || '';
        const submittedDraft = session.draft;
        const submittedText = submittedDraft.trim();
        const body = { message: `${skillPrefix}${outlinePrefix}${cutroomPrefix}${studioPrefix}${submittedText}`, provider: session.provider, model_name: session.model, tab: session.tab, item_id: selectedItem?.id ?? null, page_id: selectedItem?.content_format === 'wire' ? session.pages?.[selectedItem.id] ?? null : null, attachments, chat_id: session.chatId || null, drafts: draftsPayload(session.inlineDrafts) };
        const payload = JSON.stringify(body);
        const previous = session.messageRequest;
        // Clear the composer immediately on submit and show an optimistic user bubble;
        // submittedDraft is kept on request.draft so any error restores it cleanly.
        session.draft = '';
        session.draftVersion++;
        if (current(session)) {
            const inputEl = root.querySelector('#plan-language-input');
            if (inputEl) inputEl.value = '';
        }
        saveDraft(session);
        const request = {
            id: previous?.payload === payload ? previous.id
                : (crypto.randomUUID?.() || Array.from(crypto.getRandomValues(new Uint32Array(4))).join('-')),
            payload, version: session.draftVersion, attachments, draft: submittedDraft,
        };
        session.messageRequest = request;
        session.optimisticUserText = submittedText;
        session.pending = 'Waiting for assistant...';
        session.streamText = '';
        session.error = '';
        session.outcome = '';
        controls(session);
        refresh(session);
        followSubmittedTurn(session);
        watchTurnCompletion(session, request);
        try {
            let recovered = false;
            try {
                session.conversation = await postPlanMessage(session, { ...body, request_id: request.id });
            } catch (error) {
                session.error = error.message || 'Message failed. Your draft is preserved.';
                restoreFailedDraft(session, request);
                recovered = true;
                try {
                    const conversation = await api(conversationPath(session));
                    const sameChat = (conversation.chat_id || null) === (session.chatId || null);
                    if (!sameChat && !messageReceipt(conversation, request)) return;
                    session.conversation = conversation;
                }
                catch { return; }
            }
            const status = reconcileMessage(session);
            if (status) {
                if (!savedMessageStatuses.includes(status)) return;
            } else {
                if (recovered) return;
                const firstChat = !session.chatId && session.conversation.chat_id;
                if (session.conversation.chat_id) {
                    session.chatId = session.conversation.chat_id;
                    rememberPlanChat(session);
                }
                if (session.conversation.status === 'error') {
                    restoreFailedDraft(session, request);
                    session.optimisticUserText = '';
                    session.messageRequest = null;
                    session.error = 'The assistant could not complete this request. Your draft is preserved.';
                    if (firstChat) moveFirstDraft(session);
                    return;
                }
                acknowledgeMessage(session, request);
                if (firstChat) moveFirstDraft(session);
            }
        } finally {
            session.pending = '';
            session.optimisticUserText = '';
            stopStreamPaint(session);
            session.turnWatch?.stop();
            session.turnWatch = null;
            try {
                if (session._completedTurn) await session._completedTurn;
                else await applyCompletedTurn(session);
            } catch (error) {
                session.error = session.error || (error.message || 'Artifacts could not refresh.');
            }
            session._completedTurn = null;
            if (current(session)) refresh(session);
            monitor(session);
        }
    }

    async function upload(session, files) {
        if (blocked(session) || !files.length) return;
        session.pending = 'Uploading attachments...';
        session.error = '';
        controls(session);
        try {
            for (const file of files) {
                const body = new FormData();
                body.append('file', file);
                const asset = await api(path(session, '/attachments'), { method: 'POST', body });
                session.attachments.push(asset);
            }
        } catch (error) { session.error = error.message || 'Attachment upload failed. Successfully uploaded files are retained.'; }
        finally { session.pending = ''; refresh(session); }
    }

    // ---- Item 11: drag/drop and paste images into the chat (same upload route as "+") ------------------
    function wireImageDrop(session, zone, input) {
        const overlay = zone.querySelector('#plan-drop-overlay');
        let depth = 0;
        const hasFiles = (event) => [...(event.dataTransfer?.types || [])].includes('Files');
        const hide = () => { depth = 0; overlay.hidden = true; overlay.classList.remove('is-invalid'); };
        zone.addEventListener('dragenter', (event) => {
            if (!hasFiles(event)) return;
            event.preventDefault();
            depth += 1;
            const items = [...(event.dataTransfer.items || [])];
            const invalid = blocked(session) || items.some((item) => item.kind === 'file' && item.type && !/^image\/(png|jpeg|webp)$/i.test(item.type));
            overlay.classList.toggle('is-invalid', invalid);
            overlay.querySelector('span').textContent = blocked(session) ? 'Wait for the assistant to finish' : invalid ? 'Only PNG, JPEG or WebP images' : 'PNG, JPEG or WebP, up to 10 MB each';
            overlay.hidden = false;
        });
        zone.addEventListener('dragover', (event) => { if (hasFiles(event)) event.preventDefault(); });
        zone.addEventListener('dragleave', (event) => { if (!hasFiles(event)) return; depth -= 1; if (depth <= 0) hide(); });
        zone.addEventListener('drop', (event) => {
            if (!hasFiles(event)) return;
            event.preventDefault();
            hide();
            attachImages(session, [...event.dataTransfer.files]);
        });
        input.addEventListener('paste', (event) => {
            const files = [...(event.clipboardData?.files || [])];
            if (!files.length) return;                     // plain text paste stays native
            event.preventDefault();
            attachImages(session, files);
        });
    }
    function attachImages(session, files) {
        if (blocked(session)) { session.error = 'Wait for the assistant to finish before attaching images.'; controls(session); return; }
        const { accepted, rejected } = validateImageFiles(files, session.attachments.length);
        session.error = rejectionMessage(rejected);
        if (!accepted.length) { controls(session); return; }
        upload(session, accepted).then(() => { if (rejected.length && !session.error) session.error = rejectionMessage(rejected); controls(session); });
    }

    // ---- Items 9/10: chat switcher, new / rename / archive / restore, clear (undoable) and compact ------------
    function renderChatHeader(session) {
        const header = root.querySelector('#plan-chat-header');
        if (!header) return;
        // Keep the collapse toggle even before the chat list arrives.
        const collapse = header.querySelector('#plan-chat-toggle');
        const switcher = header.querySelector('.story-switch');
        header.hidden = false;
        header.innerHTML = Array.isArray(session.conversation.chats) ? chatHeaderHtml(session, esc) : '';
        if (collapse) header.prepend(collapse);
        if (switcher) header.append(switcher);
        // renderChatHeader replaces the header wholesale, so the Chat/Library tab
        // strip has to be re-added here or it is wiped on every refresh.
        {
            const nav = document.createElement('nav');
            nav.className = 'plan-panel-tabs';
            nav.id = 'plan-panel-tabs';
            nav.setAttribute('role', 'tablist');
            nav.setAttribute('aria-label', 'Chat or library');
            nav.innerHTML = panelTabsHtml(session.planPanelTab || 'chat');
            header.append(nav);
        }
        if (!Array.isArray(session.conversation.chats)) return;
        header.querySelectorAll('button:disabled:not(#plan-chat-toggle)').forEach((button) => { button.dataset.staticDisabled = 'true'; });
        const menu = header.querySelector('#plan-chat-menu');
        const toggle = header.querySelector('#plan-chat-switch');
        const close = () => { menu.classList.add('hidden'); toggle.setAttribute('aria-expanded', 'false'); };
        toggle.onclick = (event) => {
            event.stopPropagation();
            const opening = menu.classList.contains('hidden');
            menu.classList.toggle('hidden', !opening);
            toggle.setAttribute('aria-expanded', String(opening));
            if (opening) {
                const rect = toggle.getBoundingClientRect();
                const viewportPadding = 8;
                const gap = 4;
                const below = window.innerHeight - rect.bottom - gap - viewportPadding;
                const above = rect.top - gap - viewportPadding;
                menu.style.maxHeight = '';
                menu.style.maxWidth = 'calc(100vw - 16px)';
                const openAbove = menu.offsetHeight > below && above > below;
                const available = Math.max(0, openAbove ? above : below);
                menu.style.maxHeight = `min(420px, 70vh, ${Math.floor(available)}px)`;
                menu.style.left = `${Math.max(viewportPadding, Math.min(Math.round(rect.left), window.innerWidth - menu.offsetWidth - viewportPadding))}px`;
                menu.style.top = `${openAbove ? Math.floor(rect.top - gap - menu.offsetHeight) : Math.ceil(rect.bottom + gap)}px`;
                menu.querySelector('button:not(:disabled)')?.focus({ preventScroll: true });
            }
        };
        menu.addEventListener('keydown', (event) => { if (event.key === 'Escape') { close(); toggle.focus(); } });
        menu.querySelectorAll('[data-chat-switch]').forEach((button) => { button.onclick = () => { close(); switchChat(session, Number(button.dataset.chatSwitch)); }; });
        menu.querySelectorAll('[data-chat-delete]').forEach((button) => { button.onclick = (event) => { event.stopPropagation(); close(); deleteChat(session, Number(button.dataset.chatDelete)); }; });
        header.querySelector('#plan-chat-new').onclick = () => newChat(session);
    }
    const currentChat = (session) => (session.conversation.chats || []).find((chat) => chat.id === session.chatId) || session.conversation.chat;
    async function chatRequest(session, label, run) {
        if (blocked(session)) return null;
        session.pending = label;
        session.error = '';
        session.outcome = '';
        controls(session);
        try { return await run(); }
        catch (error) {
            session.error = error?.status === 409 ? (error.message || 'This chat changed elsewhere. Reload and try again.') : (error.message || 'The chat action failed.');
            return null;
        } finally { session.pending = ''; }
    }
    async function switchChat(session, chatId) {
        if (!chatId || chatId === session.chatId) return;
        const result = await chatRequest(session, 'Opening chat...', async () => {
            const conversation = await api(`${path(session, '/conversation')}?chat_id=${encodeURIComponent(chatId)}`);
            activateChatConversation(session, conversation);
            await loadModels(session);
            rememberPlanChat(session);
            return conversation;
        });
        refresh(session);
        if (result) { monitor(session); root.querySelector('#plan-language-input')?.focus(); }
    }
    function activateChatConversation(session, conversation) {
        const changed = (conversation.chat_id || null) !== (session.chatId || null);
        if (changed) {
            saveDraft(session);
            session.chatStates ||= new Map();
            session.chatStates.set(String(session.chatId || 'new'), {
                draft: session.draft, draftVersion: session.draftVersion, messageRequest: session.messageRequest,
                attachments: [...session.attachments], viewedAsset: session.viewedAsset || null,
                provider: session.provider, model: session.model,
            });
        }
        session.conversation = conversation;
        session.chatId = conversation.chat_id || null;
        if (!changed) return;
        const saved = session.chatStates.get(String(session.chatId || 'new')) || readDraft(session, session.chatId);
        session.chatStates.delete(String(session.chatId || 'new'));
        const fallback = conversation.default_route || {};
        const remembered = rememberedRoute(routeStore(), session.id);
        applyDraft(session, saved);
        session.provider = saved?.provider || conversation.provider || fallback.provider || remembered?.provider || '';
        session.model = saved?.model || conversation.model_name ||
            (fallback.provider === session.provider ? fallback.model_name : '') ||
            (remembered?.provider === session.provider ? remembered.model : '') || '';
        session.models = [];
        if (current(session)) {
            root.querySelector('#plan-provider').innerHTML = providerOptions(session);
            root.querySelector('#plan-model').innerHTML = modelOptions(session);
            renderArtifacts(session);
        }
        reconcileMessage(session);
    }
    async function openChat(session, chatId) {
        const conversation = await api(chatId ? `${path(session, '/conversation')}?chat_id=${encodeURIComponent(chatId)}` : path(session, '/conversation'));
        const changed = (conversation.chat_id || null) !== (session.chatId || null);
        activateChatConversation(session, conversation);
        if (changed) await loadModels(session);
        rememberPlanChat(session);
    }
    async function newChat(session) {
        await chatRequest(session, 'Starting a new conversation...', async () => {
            const created = await api(path(session, '/conversations'), { method: 'POST', body: {} });
            await openChat(session, created.chat_id);
        });
        refresh(session);
    }
    async function deleteChat(session, chatId) {
        const chat = (session.conversation.chats || []).find((row) => row.id === chatId);
        if (!chatId || !chat) return;
        const confirmDialog = window.DecisionsAPI?.confirm;
        if (confirmDialog && !(await confirmDialog({
            title: 'Delete conversation',
            message: `Delete "${chat.title || 'chat'}"?`,
            confirmLabel: 'Delete',
            danger: true,
        }))) return;
        await chatRequest(session, 'Deleting chat...', async () => {
            const result = await api(path(session, `/conversations/${encodeURIComponent(chatId)}`), { method: 'DELETE' });
            const remaining = (result.chats || []).filter((row) => !row.archived);
            const next = remaining.some((row) => row.id === session.chatId)
                ? session.chatId
                : (remaining.length ? remaining[remaining.length - 1].id : null);
            await openChat(session, next);
        });
        refresh(session);
    }

    function wireToolCards(session, log) {
        log.querySelectorAll('[data-tool-open]').forEach((button) => {
            button.onclick = () => {
                const item = session.workspace.items.find((row) => String(row.id) === button.dataset.toolOpen);
                const tab = item && Object.keys(TABS).find((key) => TABS[key].types.includes(item.item_type));
                if (!tab) return;
                session.selection[tab] = item.id;
                planBar().querySelector(`[data-plan-tab="${tab}"]`).click();
            };
        });
        log.querySelectorAll('[data-tool-undo]').forEach((button) => { button.onclick = () => undoTool(session, cardOf(session, button)); });
        log.querySelectorAll('[data-tool-apply]').forEach((button) => { button.onclick = () => applyAiVersion(session, cardOf(session, button), button); });
        log.querySelectorAll('[data-tool-keep]').forEach((button) => {
            button.onclick = () => { (session.dismissedCards ||= new Set()).add(`${button.dataset.turn}:${button.dataset.card}`); refresh(session); };
        });
    }
    async function undoTool(session, card) {
        if (!card || blocked(session)) return;
        await chatRequest(session, 'Undoing...', async () => {
            await api(path(session, `/plan-items/${encodeURIComponent(card.id)}/restore`), { method: 'POST', body: { revision: card.from_revision, expected_revision: card.to_revision } });
            await reload(session);
            session.outcome = card.from_revision ? `Undone: "${card.title}" is back to revision ${card.from_revision} (saved as a new revision).` : `Undone: "${card.title}" was archived.`;
        });
        refresh(session);
    }
    async function applyAiVersion(session, card, button) {
        if (!card || blocked(session)) return;
        const confirmDialog = window.DecisionsAPI?.confirm;
        const ok = confirmDialog ? Boolean(await confirmDialog({ title: 'Apply AI version', message: `Replace your unsaved changes in "${card.title}" with the AI version? Your draft is discarded; the current saved version stays in history.`, confirmLabel: 'Apply AI version', danger: true })) : true;
        if (!ok) return;
        const item = session.workspace.items.find((row) => String(row.id) === String(card.id));
        await chatRequest(session, 'Applying AI version...', async () => {
            await api(`/workflows/studio/plan-items/${encodeURIComponent(card.id)}`, { method: 'PATCH', body: { content: card.proposed_content, expected_revision: item?.revision_count } });
            for (const key of Object.keys(session.inlineDrafts || {})) if (Number.parseInt(key, 10) === Number(card.id)) delete session.inlineDrafts[key];
            (session.dismissedCards ||= new Set()).add(`${button.dataset.turn}:${button.dataset.card}`);
            await reload(session);
            session.outcome = `Applied the AI version of "${card.title}".`;
        });
        refresh(session);
    }

    // ---- Item 8: memory panel (view, switch on/off, forget chat / project) ------------------------------
    function scanWarnings(items, warnings, previous = {}) {
        const out = { ...(previous || {}) };
        for (const raw of Array.isArray(warnings) ? warnings : []) {
            const m = /^([a-z_]+):\s*(.*)$/s.exec(String(raw));
            const item = m && items.find((i) => i.item_type === m[1]);
            if (!item || !m[2]) continue;
            out[item.id] = [...new Set([...(out[item.id] || []), m[2]])];
        }
        return out;
    }

    function rebuildStatusHtml(percent, label = 'Rebuilding interface') {
        const n = Math.max(0, Math.min(100, Math.round(percent)));
        return `<div class="plan-rebuild-status" role="status">
            <p>${label}</p>
            <div class="plan-rebuild-track" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${n}" aria-valuetext="${n}%">
                <span class="plan-rebuild-bar" style="width:${n}%"></span>
                <span class="plan-rebuild-pct" aria-hidden="true">${n}%</span>
            </div>
        </div>`;
    }
    function paintRebuildPercent(percent) {
        const n = Math.max(0, Math.min(100, Math.round(percent)));
        const track = root.querySelector('#plan-preview .plan-rebuild-track');
        if (!track) return;
        track.setAttribute('aria-valuenow', String(n));
        track.setAttribute('aria-valuetext', `${n}%`);
        const bar = track.querySelector('.plan-rebuild-bar');
        const label = track.querySelector('.plan-rebuild-pct');
        if (bar) bar.style.width = `${n}%`;
        if (label) label.textContent = `${n}%`;
    }
    // The rebuild route is one POST with no progress events. The bar eases toward 90 while that
    // request is in flight and reaches 100 only when the response arrives.
    function startRebuildProgress(session) {
        clearInterval(session.rebuildTimer);
        session.rebuildPercent = 4;
        session.rebuildTimer = setInterval(() => {
            if (!session.rebuildingInterfaces && !session.rescanningImages) { clearInterval(session.rebuildTimer); session.rebuildTimer = 0; return; }
            const current = session.rebuildPercent || 0;
            if (current >= 90) return;
            session.rebuildPercent = Math.min(90, current + Math.max(0.8, (90 - current) * 0.08));
            paintRebuildPercent(session.rebuildPercent);
        }, 450);
    }
    function concretePageRoute(route) {
        const value = String(route || '');
        if (!/^\/[A-Za-z0-9._~/-]*$/.test(value) || value.includes('..')) return '';
        return value;
    }
    function mountShotEye(canvas, text) {
        if (root.querySelector('.iface-shot-eye') || canvas.el.querySelector('.iface-shot-eye')) return;
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'iface-shot-eye';
        button.title = text;
        button.setAttribute('aria-label', text);
        button.innerHTML = '<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true"><path d="M1.5 8S4 3.5 8 3.5 14.5 8 14.5 8 12 12.5 8 12.5 1.5 8 1.5 8Z" fill="none" stroke="currentColor" stroke-width="1.4"/><circle cx="8" cy="8" r="2" fill="none" stroke="currentColor" stroke-width="1.4"/></svg><span></span>';
        button.querySelector('span').textContent = text;
        const rebuild = root.querySelector('#plan-rebuild-sitemap');
        if (rebuild) rebuild.after(button);
        else (root.querySelector('.plan-iface-actions') || canvas.el.querySelector('.erd-body'))?.append(button);
    }
    // Which saved image belongs to a card (generative output first, then the screen key, then name and route guesses).
    const shotSlug = (value) => String(value || '').normalize('NFKD').replace(/[^\w\s-]/g, ' ').trim().toLowerCase().replace(/[\s_]+/g, '-').replace(/-+/g, '-').replace(/^[^a-z]+/, '');
    const matchSavedShot = (status, node) => {
        const saved = new Set(status.saved || []);
        const shots = status.shots && typeof status.shots === 'object' ? status.shots : {};
        const route = String(node.route || '').split(/[?#]/)[0].replace(/\/+$/, '') || '/';
        const candidates = [
            node.startFrame,
            node.source ? `gen-${String(node.source).replace(':', '-')}` : '',
            node.screenKey,
            node.screenKey && String(node.screenKey).replace(/^page-/, ''),
            shotSlug(node.label),
            shotSlug(route),
            route.replace(/^\/+/, '').replace(/\//g, '-'),
        ].filter(Boolean);
        for (const name of candidates) {
            if (shots[name] || ['.png', '.jpg', '.jpeg', '.webp'].some((ext) => saved.has(`${name}${ext}`))) return name;
        }
        const norm = (value) => String(value || '').split(/[?#]/)[0].replace(/\/+$/, '') || '/';
        for (const [name, meta] of Object.entries(shots)) {
            const shotRoute = norm(meta?.route || meta?.url || '');
            if (shotRoute === route || shotRoute === route.replace(/\/:[^/]+$/g, '')) return name;
        }
        return '';
    };
    // ---- Export PDF (header button): sitemap for website boards, shots + generative summary for video boards -------
    async function exportPlanPdf(session) {
        if (!session?.workspace) return;
        const ws = session.workspace;
        const title = session.board?.title || ws.board_name || 'Plan';
        const dateLabel = planPdfDateLabel();
        const abs = (url) => (url ? new URL(url, location.href).href : '');
        let html;
        let kind;
        if (isStoryboardWorkspace(session)) {
            kind = 'storyboard';
            const frameOk = async (url) => { try { return (await fetch(url, { credentials: 'same-origin' })).ok; } catch { return false; } };
            const boards = [];
            for (const board of shotBoardItems(session)) {
                let parsed;
                try { parsed = parseWireframe(board.content || ''); } catch { continue; }
                const meta = readSidecar(board.content || '', 'wire').nodes;
                const model = buildIfaceModel({ sitemap: ws.sitemap, screens: parsed?.screens || [], captures: pageCaptureFor(ws), meta, source: board.content || '' });
                const shots = [];
                for (const node of storyboardOrder(model.nodes)) {
                    const timing = parseShotTiming(node, board.content || '');
                    const settings = meta[node.screenKey || node.key] || {};
                    const frames = [];
                    const primary = node.shot?.thumb || node.shot?.image;
                    if (primary) frames.push({ label: 'Start', src: abs(primary) });
                    for (const [label, key] of [['Middle', settings.mid_frame], ['End', settings.end_frame]]) {
                        if (typeof key !== 'string' || !key) continue;
                        const url = abs('/api' + path(session, '/interface-shots/' + encodeURIComponent(key)) + '?thumb=1');
                        if (await frameOk(url)) frames.push({ label, src: url });
                    }
                    shots.push({ caption: String(node.label || '').replace(/\s*\(\d+(?:\.\d+)?s\s*-\s*\d+(?:\.\d+)?s\)\s*$/i, ''), note: settings.note || node.note || '', start_s: timing.start_s, end_s: timing.end_s, frames });
                }
                boards.push({ title: board.title, main: isMainBoardContent(board.content), duration: readBoardDuration(board.content), shots });
            }
            const generative = genBoards(session).map((board) => {
                const graph = readGraph(board.content || '');
                return { title: board.title, wires: graph.wires.length, nodes: graph.nodes.map((n) => ({ label: (NODE_KINDS[n.kind]?.label || n.kind) + (n.title ? ': ' + n.title : ''), model: n.model || '', text: n.text || n.output_text || '' })) };
            });
            html = buildStoryboardPdf({ title, dateLabel, boards, generative });
        } else {
            kind = 'sitemap';
            const model = websiteSitemapModel(session);
            html = buildSitemapPdf({ title, dateLabel, model });
        }
        await printPlanPdf(html, { kind, title });
    }
    // ---- Storyboard timeline NLE (camera button) ----------------------------------------------------------------
    // Interactive multi-track shot timeline: drag-trim, snap, ripple, split, reorder, beat markers, synced audio, MP4 export.
    function showNodeNotes(session, item, node) {
        const fields = node && canvasNodeFields(item.id, node);
        session.storyNotes.select(fields && { label: 'Block notes', title: fields.title, note: node.text });
    }

    function showShotNotes(session, nodes, index, settings, edit) {
        const node = nodes[index];
        const title = n => String(n?.label || '').replace(/\s*\(\d+(?:\.\d+)?s\s*-\s*\d+(?:\.\d+)?s\)\s*$/i, '');
        const next = nodes[index + 1];
        const transition = node?.links?.[next?.screenKey || next?.key];
        session.storyNotes.select(node && {
            label: 'Shot ' + (index + 1) + ' of ' + nodes.length, title: title(node),
            note: settings?.note || node.note, refs: settings?.refs, edit,
            next: next && [title(next), transition].filter(Boolean).join(' · '),
        });
    }

    function mountShotTimeline(session, boards, preview) {
        const shotBoardsList = sortStoryboards(boards.filter((b) => b && !isGenerativeContent(b.content)));
        const primaryBoard = shotBoardsList.find((b) => isMainBoardContent(b.content)) || shotBoardsList[0] || null;
        const shots = [];
        const boardShotKeys = new Map();
        for (const board of shotBoardsList) {
            let parsed;
            try { parsed = parseWireframe(board.content || ''); } catch { continue; }
            const meta = readSidecar(board.content || '', 'wire').nodes;
            const model = buildIfaceModel({ sitemap: session.workspace?.sitemap, screens: parsed?.screens || [], captures: pageCaptureFor(session.workspace), meta, source: board.content || '' });
            const keysForBoard = [];
            for (const node of storyboardOrder(model.nodes)) {
                const timing = parseShotTiming(node, board.content || '');
                const caption = String(node.label || '').replace(/\s*\(\d+(?:\.\d+)?s\s*-\s*\d+(?:\.\d+)?s\)\s*$/i, '');
                const settings = meta[node.screenKey || node.key] || {};
                const shotKey = node.key || node.screenKey || '';
                if (shotKey) keysForBoard.push(shotKey);
                shots.push({
                    board: board.id, boardTitle: board.title || '', caption, note: settings.note || node.note || '',
                    start_s: timing.start_s, end_s: timing.end_s, node,
                    media_path: settings.media_path || '',
                    source_start: Number(settings.source_start) || 0,
                    muted: Boolean(settings.muted),
                    volume: settings.volume != null ? Number(settings.volume) : 1,
                    ...(Array.isArray(settings.camera_keyframes) ? { camera_keyframes: settings.camera_keyframes } : {}),
                    content_type: settings.content_type || '',
                    fade_in: Number(settings.fade_in) || 0,
                    fade_out: Number(settings.fade_out) || 0,
                    join: settings.join || 'cut',
                    mid_frame: settings.mid_frame, end_frame: settings.end_frame, end_hold: settings.end_hold, refs: settings.refs || [],
                });
            }
            boardShotKeys.set(String(board.id), keysForBoard);
        }
        preview.classList.add('plan-timeline-host');
        if (!shots.length) {
            preview.innerHTML = `<div class="plan-canvas-empty"><p><strong>No shots on the timeline yet</strong></p><p class="plan-empty-hint">${boards.length === 1 && boards[0] && isGenerativeContent(boards[0].content) ? 'This is a generative board. Pick a shot board or Continuous stream to see the timeline.' : 'Add shots to a board and they appear here in order.'}</p></div>`;
            session.previewCleanup = () => preview.classList.remove('plan-timeline-host');
            return;
        }

        const boardById = (id) => shotBoardsList.find((b) => String(b.id) === String(id)) || null;
        const laid = layoutShots(shots);
        const boardOffsetById = new Map();
        const boardSpanById = new Map();
        for (const clip of laid.clips) {
            const bid = String(clip.board);
            if (!boardOffsetById.has(bid)) boardOffsetById.set(bid, clip.boardOffset || 0);
            const cur = boardSpanById.get(bid) || { start: clip.start, end: clip.end };
            cur.start = Math.min(cur.start, clip.start);
            cur.end = Math.max(cur.end, clip.end);
            boardSpanById.set(bid, cur);
        }
        const offsetForBoard = (bid) => boardOffsetById.get(String(bid)) || 0;
        const audioAsset = session.planSetup?.assets?.audio || null;
        const audio = audioAsset?.asset_id
            ? { url: `/api${path(session, `/attachments/${encodeURIComponent(audioAsset.asset_id)}`)}`, name: audioAsset.name || 'Audio track' }
            : null;
        const targetDuration = shotBoardsList.length === 1 && primaryBoard ? readBoardDuration(primaryBoard.content) : null;
        const markers = [];
        const layers = [];
        const scenes = [];
        for (const board of shotBoardsList) {
            const bid = String(board.id);
            const bOff = offsetForBoard(bid);
            for (const m of readBoardMarkers(board.content || '')) {
                markers.push({
                    ...m,
                    time: Math.round(((Number(m.time) || 0) + bOff) * 100) / 100,
                    _boardId: board.id,
                    _boardOffset: bOff,
                });
            }
            for (const l of readBoardLayers(board.content || '')) {
                layers.push({
                    ...l,
                    start: Math.round(((Number(l.start) || 0) + bOff) * 1000) / 1000,
                    _boardId: board.id,
                    _boardOffset: bOff,
                });
            }
            const sidecar = readSidecar(board.content || '', 'wire');
            let addedFrameScene = false;
            if (Array.isArray(sidecar.frames) && sidecar.frames.length) {
                try {
                    const parsed = parseWireframe(board.content || '');
                    const bModel = buildIfaceModel({ sitemap: session.workspace?.sitemap, screens: parsed?.screens || [], captures: pageCaptureFor(session.workspace), meta: sidecar.nodes, source: board.content || '' });
                    layoutIface(bModel, { pinned: sidecar.nodes, strip: true });
                    for (const f of sidecar.frames) {
                        const shotKeys = bModel.nodes
                            .filter((n) => (n.x + n.w / 2) >= f.x && (n.x + n.w / 2) <= f.x + f.w && (n.y + n.h / 2) >= f.y && (n.y + n.h / 2) <= f.y + f.h)
                            .map((n) => n.key);
                        scenes.push({ ...f, shotKeys });
                        addedFrameScene = true;
                    }
                } catch {}
            }
            if (!addedFrameScene && shotBoardsList.length > 1) {
                const bKeys = boardShotKeys.get(bid) || [];
                if (bKeys.length) {
                    scenes.push({ id: `board-${board.id}`, title: board.title || `Storyboard ${board.id}`, color: 'orange', shotKeys: bKeys });
                }
            }
        }
        const picker = root.querySelector('.plan-artifact-picker-right');
        const camera = root.querySelector('[data-plan-timeline]');
        const resolveProdMode = () => session.planSetup?.production_mode || (
            (layers.some((l) => Boolean(l.steps) || l.kind === 'card' || l.kind === 'captions' || l.kind === 'hyperframe') && !genBoards(session).length && !session.planSetup?.blender_previz)
                ? 'presentation'
                : 'cinematic_3d'
        );
        const previzButton = document.createElement('button');
        previzButton.type = 'button';
        previzButton.className = 'header-button plan-blender-previz-button';
        previzButton.textContent = 'Blender previz';
        previzButton.setAttribute('aria-haspopup', 'dialog');
        previzButton.hidden = resolveProdMode() === 'presentation';
        const renderButton = document.createElement('button');
        renderButton.type = 'button';
        renderButton.className = 'header-button primary plan-final-render-button';
        renderButton.textContent = 'Render final';
        renderButton.setAttribute('aria-haspopup', 'dialog');
        if (picker) picker.append(previzButton, renderButton);
        else {
            camera?.insertAdjacentElement('afterend', renderButton);
            renderButton.insertAdjacentElement('beforebegin', previzButton);
        }

        let saveQueue = Promise.resolve();
        const enqueueSave = (fn) => {
            const run = saveQueue.then(fn, fn);
            saveQueue = run.catch(() => {});
            return run;
        };

        const liveOffsetForBoard = (bId) => {
            const liveClips = tl?.getState?.()?.clips;
            if (Array.isArray(liveClips) && liveClips.length) {
                const match = liveClips.find((c) => String(c.board) === String(bId));
                if (match && Number.isFinite(Number(match.boardOffset))) return Number(match.boardOffset);
            }
            return offsetForBoard(bId);
        };

        const saveBatchTimings = (edits) => enqueueSave(async () => {
            const byBoard = new Map();
            for (const ed of edits) {
                const list = byBoard.get(ed.board) || [];
                list.push(ed);
                byBoard.set(ed.board, list);
            }
            for (const [bId, list] of byBoard.entries()) {
                const item = boardById(bId);
                if (!item) continue;
                let content = item.content || '';
                const sidecar = readSidecar(content, 'wire');
                const nodes = { ...(sidecar.nodes || {}) };
                let lines = sidecar.body.split('\n');
                const parsed = parseWireframe(content);
                for (const ed of list) {
                    const key = ed.node?.screenKey || ed.node?.key || '';
                    const rangeStr = `${fmtSec(ed.start_s)}s-${fmtSec(ed.end_s)}s`;
                    const baseTitle = String(ed.node?.label || '').replace(/\s*\(\d+(?:\.\d+)?s\s*-\s*\d+(?:\.\d+)?s\)\s*$/i, '').trim();
                    const nextTitle = `${baseTitle} (${rangeStr})`;
                    const screen = (parsed.sourceScreens || []).find((sc) => String(sc.id) === String(ed.node?.screenId) || sc.attrs?.id === key);
                    if (screen && lines[screen.line - 1] != null) {
                        lines[screen.line - 1] = lines[screen.line - 1].replace(/^(\s*screen\s+)"[^"]*"/, `$1${JSON.stringify(nextTitle)}`);
                        for (let i = screen.line; i < Math.min(lines.length, screen.line + 6); i += 1) {
                            if (/^\s*screen\b/.test(lines[i])) break;
                            lines[i] = lines[i].replace(/\d+(?:\.\d+)?s\s*-\s*\d+(?:\.\d+)?s/i, rangeStr);
                        }
                    }
                    if (key) {
                        const prevNode = nodes[key] || {};
                        const nextNode = { ...prevNode, start_s: ed.start_s, end_s: ed.end_s };
                        if (ed.source_start != null && Number.isFinite(Number(ed.source_start))) {
                            nextNode.source_start = Math.max(0, Math.round(Number(ed.source_start) * 100) / 100);
                        }
                        nodes[key] = nextNode;
                    }
                }
                const finalContent = writeSidecar(lines.join('\n'), 'wire', nodes);
                await applyPageSource(session, item, finalContent, null, { render: false });
            }
        });

        const splitClip = (clip, splitLocal) => enqueueSave(async () => {
            const item = boardById(clip.board);
            if (!item) return;
            const localStart = Math.round((clip.start - (clip.boardOffset || 0)) * 100) / 100;
            const localEnd = Math.round((clip.end - (clip.boardOffset || 0)) * 100) / 100;
            const baseCaption = String(clip.caption || 'Shot').trim();
            const newId = slugId(`${baseCaption}_b_${Date.now().toString(36).slice(-3)}`);
            const rangeA = `${fmtSec(localStart)}s-${fmtSec(splitLocal)}s`;
            const rangeB = `${fmtSec(splitLocal)}s-${fmtSec(localEnd)}s`;
            const sidecar = readSidecar(item.content || '', 'wire');
            const nodes = { ...(sidecar.nodes || {}) };
            const key = clip.node?.screenKey || clip.node?.key || '';
            const prevMeta = (key && nodes[key]) ? nodes[key] : {};
            let lines = sidecar.body.split('\n');
            const parsed = parseWireframe(item.content || '');
            const screen = (parsed.sourceScreens || []).find((sc) => String(sc.id) === String(clip.node?.screenId) || sc.attrs?.id === key);
            if (screen && lines[screen.line - 1] != null) {
                lines[screen.line - 1] = lines[screen.line - 1].replace(/^(\s*screen\s+)"[^"]*"/, `$1${JSON.stringify(`${baseCaption} (${rangeA})`)}`);
            }
            const newBlock = `\nscreen ${JSON.stringify(`${baseCaption} B (${rangeB})`)} id=${newId} route="/shot/${newId}"\n  header ${JSON.stringify(`${baseCaption} B · ${rangeB}`)}\n`;
            const origSourceStart = Number(prevMeta.source_start ?? clip.source_start ?? 0) || 0;
            const splitSourceStart = Math.max(0, Math.round((origSourceStart + Math.max(0, splitLocal - localStart)) * 100) / 100);
            if (key) nodes[key] = { ...prevMeta, start_s: localStart, end_s: splitLocal };
            nodes[newId] = {
                ...prevMeta,
                start_s: splitLocal,
                end_s: localEnd,
                ...(prevMeta.media_path || clip.media_path ? { media_path: prevMeta.media_path || clip.media_path, source_start: splitSourceStart } : {}),
            };
            const finalContent = writeSidecar(`${lines.join('\n').trimEnd()}\n${newBlock}`, 'wire', nodes);
            await applyPageSource(session, item, finalContent);
            host.toast?.(`Split "${baseCaption}" at ${fmtSec(splitLocal)}s.`, 'success');
        });

        const reorderClips = (boardId, orderedKeys) => enqueueSave(async () => {
            const item = boardById(boardId);
            if (!item) return;
            const sidecar = readSidecar(item.content || '', 'wire');
            const nodes = { ...(sidecar.nodes || {}) };
            orderedKeys.forEach((k, idx) => {
                if (k) nodes[k] = { ...(nodes[k] || {}), order: idx };
            });
            const finalContent = writeSidecar(sidecar.body, 'wire', nodes);
            await applyPageSource(session, item, finalContent);
        });

        const boardIdForTime = (t) => {
            for (const b of shotBoardsList) {
                const sp = boardSpanById.get(String(b.id));
                if (sp && t >= sp.start - 1e-6 && t < sp.end + 1e-6) return b.id;
            }
            return primaryBoard?.id ?? shotBoardsList[0]?.id ?? null;
        };

        const saveMarkers = (nextMarkers) => enqueueSave(async () => {
            const grouped = new Map(shotBoardsList.map((b) => [String(b.id), []]));
            for (const m of nextMarkers) {
                const ownerId = m._boardId != null && grouped.has(String(m._boardId)) ? m._boardId : boardIdForTime(m.time || 0);
                if (ownerId == null) continue;
                const bOff = liveOffsetForBoard(ownerId);
                const { _boardId, _boardOffset, ...rest } = m;
                grouped.get(String(ownerId)).push({ ...rest, time: Math.max(0, Math.round(((Number(m.time) || 0) - bOff) * 100) / 100) });
            }
            for (const board of shotBoardsList) {
                const nextList = grouped.get(String(board.id)) || [];
                const prevList = readBoardMarkers(board.content || '');
                if (JSON.stringify(nextList) === JSON.stringify(prevList)) continue;
                await applyPageSource(session, board, setBoardMarkers(board.content || '', nextList), null, { render: false });
            }
        });

        const saveLayers = (nextLayers) => enqueueSave(async () => {
            const grouped = new Map(shotBoardsList.map((b) => [String(b.id), []]));
            for (const layer of nextLayers) {
                const ownerId = layer._boardId != null && grouped.has(String(layer._boardId)) ? layer._boardId : boardIdForTime(layer.start || 0);
                if (ownerId == null) continue;
                const bOff = liveOffsetForBoard(ownerId);
                const { _boardId, _boardOffset, ...rest } = layer;
                grouped.get(String(ownerId)).push({
                    ...rest,
                    start: Math.max(0, Math.round(((Number(layer.start) || 0) - bOff) * 1000) / 1000),
                });
            }
            for (const board of shotBoardsList) {
                const nextList = grouped.get(String(board.id)) || [];
                const prevList = readBoardLayers(board.content || '');
                if (JSON.stringify(nextList) === JSON.stringify(prevList)) continue;
                await applyPageSource(session, board, setBoardLayers(board.content || '', nextList), null, { render: false });
            }
        });

        const uploadAudioTrack = async (file) => {
            try {
                const form = new FormData();
                form.append('file', file);
                const uploaded = await api(path(session, '/attachments'), { method: 'POST', body: form });
                if (!uploaded?.id) return null;
                const nextAssets = { ...(session.planSetup?.assets || {}), audio: { asset_id: uploaded.id, name: uploaded.filename || file.name } };
                session.planSetup = await api(path(session, '/setup'), { method: 'PUT', body: { ...(session.planSetup || {}), assets: nextAssets } });
                host.toast?.(`Attached audio track "${file.name}".`, 'success');
                return { url: `/api${path(session, `/attachments/${encodeURIComponent(uploaded.id)}`)}`, name: uploaded.filename || file.name };
            } catch (err) {
                host.toast?.(err?.message || 'Could not upload audio file.', 'error');
                return null;
            }
        };

        const removeAudioTrack = async () => {
            try {
                const nextAssets = { ...(session.planSetup?.assets || {}) };
                delete nextAssets.audio;
                session.planSetup = await api(path(session, '/setup'), { method: 'PUT', body: { ...(session.planSetup || {}), assets: nextAssets } });
                host.toast?.('Removed audio track.', 'success');
                return true;
            } catch (err) {
                host.toast?.(err?.message || 'Could not remove audio track.', 'error');
                return false;
            }
        };

        const resolveMediaUrl = (relPath) => `/api${path(session, `/media-files/${String(relPath || '').replace(/^\/+/, '').split('/').filter(Boolean).map(encodeURIComponent).join('/')}`)}`;

        const uploadProjectMedia = async (file, category = 'assets') => {
            const form = new FormData();
            form.append('file', file);
            const uploaded = await api(path(session, `/media-files/upload?category=${encodeURIComponent(category)}`), { method: 'POST', body: form });
            try {
                const mediaRes = await api(path(session, '/media-files'));
                if (alive && mediaRes) tl.setProjectMedia(mediaRes);
            } catch {}
            return uploaded;
        };

        const createHyperframeComp = async (spec) => {
            const created = await api(path(session, '/hyperframes'), { method: 'POST', body: spec });
            try {
                const mediaRes = await api(path(session, '/media-files'));
                if (alive && mediaRes) tl.setProjectMedia(mediaRes);
            } catch {}
            return created;
        };

        let exportTimer = null;
        let exportPill = null;
        let ticketLaneSelect = null;
        const clearExportUi = () => {
            if (exportTimer) { clearTimeout(exportTimer); exportTimer = null; }
            exportPill?.remove();
            exportPill = null;
        };
        const renderExportPill = ({ jobId = '', percent = 0, message = 'Preparing...', status = 'running', downloadUrl = '', captionsUrl = '', filename = 'storyboard.mp4' }) => {
            if (!alive) return;
            if (!exportPill) {
                exportPill = document.createElement('div');
                exportPill.className = 'shot-tl-export-pill';
                exportPill.setAttribute('role', 'status');
                preview.append(exportPill);
            }
            const pct = Math.max(0, Math.min(100, Math.round(Number(percent) || 0)));
            if ((status === 'completed' || status === 'done') && downloadUrl) {
                exportPill.innerHTML = `<span class="shot-tl-export-msg">Exported ${esc(filename)}</span><a class="header-button primary" href="${esc(downloadUrl)}" download="${esc(filename)}">Download MP4</a>${captionsUrl ? `<a class="header-button" href="${esc(captionsUrl)}" download>Captions</a>` : ''}<button type="button" class="header-button" data-exp-close>Close</button>`;
                exportPill.querySelector('[data-exp-close]')?.addEventListener('click', clearExportUi);
                return;
            }
            if (status === 'failed' || status === 'error' || status === 'cancelled') {
                exportPill.innerHTML = `<span class="shot-tl-export-msg">${esc(message || (status === 'cancelled' ? 'Export cancelled.' : 'Export failed.'))}</span><button type="button" class="header-button" data-exp-close>Close</button>`;
                exportPill.querySelector('[data-exp-close]')?.addEventListener('click', clearExportUi);
                return;
            }
            exportPill.innerHTML = `<span class="shot-tl-export-msg">Exporting MP4 (${pct}%): ${esc(message || 'Rendering...')}</span><span class="shot-tl-export-bar"><span style="width:${pct}%"></span></span>${jobId ? '<button type="button" class="header-button" data-exp-cancel>Cancel</button>' : ''}`;
            exportPill.querySelector('[data-exp-cancel]')?.addEventListener('click', async (ev) => {
                ev.currentTarget.disabled = true;
                try {
                    const cRes = await api(path(session, `/export-mp4/jobs/${encodeURIComponent(jobId)}/cancel`), { method: 'POST' });
                    if (exportTimer) { clearTimeout(exportTimer); exportTimer = null; }
                    renderExportPill({ jobId, status: cRes?.status || 'cancelled', message: cRes?.message || 'Cancelled export.' });
                } catch (err) {
                    host.toast?.(err?.message || 'Could not cancel export.', 'error');
                }
            });
        };

        const exportTimelineMp4 = async (payload) => {
            clearExportUi();
            renderExportPill({ percent: 2, message: 'Queueing MP4 export...', status: 'running' });
            try {
                const startRes = await api(path(session, '/export-mp4/jobs'), {
                    method: 'POST',
                    body: {
                        board_id: primaryBoard?.id || null,
                        board_name: primaryBoard?.title || session.board?.name || 'storyboard',
                        audio_asset_id: session.planSetup?.assets?.audio?.asset_id || null,
                        ...payload,
                    },
                });
                const jobId = startRes?.job_id;
                if (!jobId) throw new Error('Server did not return an export job ID.');
                renderExportPill({ jobId, percent: startRes.percent ?? 5, message: startRes.message || 'Starting...', status: startRes.status || 'running' });
                const poll = async () => {
                    if (!alive) return;
                    try {
                        const job = await api(path(session, `/export-mp4/jobs/${encodeURIComponent(jobId)}`));
                        if (!alive) return;
                        if (job?.status === 'completed' || job?.status === 'done') {
                            exportTimer = null;
                            const dlUrl = job.download_url || '';
                            const fname = job.filename || 'storyboard.mp4';
                            renderExportPill({ jobId, percent: 100, status: 'completed', downloadUrl: dlUrl, captionsUrl: job.captions_url, filename: fname });
                            if (dlUrl) {
                                const a = document.createElement('a');
                                a.href = dlUrl;
                                a.download = fname;
                                document.body.append(a);
                                a.click();
                                a.remove();
                            }
                            host.toast?.(`Exported ${fname}.`, 'success');
                            return;
                        }
                        if (job?.status === 'failed' || job?.status === 'error' || job?.status === 'cancelled') {
                            exportTimer = null;
                            renderExportPill({ jobId, status: job.status, message: job.error || job.message });
                            if (job.status === 'failed' || job.status === 'error') host.toast?.(job.error || 'Could not export MP4.', 'error');
                            return;
                        }
                        renderExportPill({ jobId, percent: job?.percent ?? 10, message: job?.message || 'Encoding...', status: 'running' });
                        exportTimer = setTimeout(poll, 800);
                    } catch (err) {
                        if (!alive) return;
                        exportTimer = null;
                        renderExportPill({ jobId, status: 'error', message: err?.message || 'Lost export job status.' });
                    }
                };
                exportTimer = setTimeout(poll, 800);
            } catch (err) {
                renderExportPill({ status: 'error', message: err?.message || 'Could not export MP4.' });
                host.toast?.(err?.message || 'Could not export MP4.', 'error');
            }
        };

        const tlKey = shotBoardsList.map((b) => b.id).join(',');
        const heldClip = session.studioContext?.surface === 'timeline_clip' ? session.studioContext.fields : null;
        const heldIndex = heldClip ? shots.findIndex((shot) => String(shot.board) === String(heldClip.board_id) && shot.node?.key === heldClip.item_id) : -1;
        const initialTimelineTime = session.lastTimelineTime?.key === tlKey ? session.lastTimelineTime.time : null;
        const tl = createShotTimeline(preview, {
            shots,
            initialIndex: heldIndex >= 0 ? heldIndex : null,
            initialTime: initialTimelineTime,
            targetDuration,
            markers,
            layers,
            scenes,
            audio,
            resolveMediaUrl,
            resolveWaveformUrl: (relPath) => `/api${path(session, `/media-waveform?path=${encodeURIComponent(relPath)}`)}`,
            onUploadMedia: uploadProjectMedia,
            onCreateHyperframe: createHyperframeComp,
            onRenderBlender3d: (spec) => api(path(session, '/blender-3d-layers/render'), { method: 'POST', body: spec }),
            onExportMp4: exportTimelineMp4,
            onPreviewEdit: body => api(path(session, '/cutroom-preview'), {
                method: 'POST', body: body?.kind === 'voice' ? body : { ...body, provider: session.provider, model: session.model },
            }),
            onApplyEdit: saveLayers,
            onAiSuggestLayers: ({ addLayers }) => openAiLayerSuggestDrawer({
                opener: document.activeElement,
                onGenerate: ({ instruction, use_ai = true }) => {
                    const liveLayers = tl.getState?.()?.layers || layers;
                    const capLayer = liveLayers.find((l) => l.kind === 'captions' && l.media_path);
                    return api(path(session, '/ai-suggest-layers'), {
                        method: 'POST',
                        body: {
                            vtt_path: capLayer?.media_path || '',
                            instruction,
                            duration_s: tl.total,
                            accent_color: session.planSetup?.brand_kit?.accent_color || '#f97316',
                            use_ai: Boolean(use_ai),
                        },
                    });
                },
                onApplyLayers: async (picked) => {
                    addLayers(picked);
                    host.toast?.(`Added ${picked.length} AI-suggested layer(s).`, 'success');
                },
            }),
            onContinuityQa: () => openContinuityQaDrawer({
                opener: document.activeElement,
                onRunQa: ({ use_ai }) => {
                    const qaChapters = shotBoardsList.map((b) => {
                        const bClips = tl.clips.filter((c) => String(c.board) === String(b.id));
                        const firstClip = bClips[0];
                        const bLayers = readBoardLayers(b.content || '');
                        const cap = bLayers.find((l) => l.kind === 'captions' && l.media_path);
                        return {
                            board_id: b.id,
                            title: b.title,
                            media_path: firstClip?.media_path || '',
                            source_start: Number(firstClip?.source_start || 0),
                            duration_s: bClips.reduce((acc, c) => acc + (Number(c.duration) || 0), 0) || readBoardDuration(b.content || '') || 0,
                            vtt_path: cap?.media_path || '',
                        };
                    }).filter((c) => c.media_path);
                    return api(path(session, '/continuity-qa'), { method: 'POST', body: { chapters: qaChapters, use_ai } });
                },
                onJumpTime: (t) => tl.seekTo(t),
            }),
            onBrandKit: async () => {
                let initialKit = session.planSetup?.brand_kit || {};
                try {
                    const r = await api(path(session, '/brand-kit'));
                    if (r?.brand_kit) initialKit = r.brand_kit;
                } catch {}
                if (!alive) return;
                openBrandKitDrawer({
                    opener: document.activeElement,
                    initialKit,
                    initialProductionMode: resolveProdMode(),
                    onSave: async (kit) => {
                        if (kit.production_mode) {
                            const mr = await api(path(session, '/production-mode'), { method: 'PUT', body: { production_mode: kit.production_mode } });
                            if (!session.planSetup) session.planSetup = {};
                            session.planSetup.production_mode = mr?.production_mode || kit.production_mode;
                            previzButton.hidden = session.planSetup.production_mode === 'presentation';
                        }
                        const r = await api(path(session, '/brand-kit'), { method: 'PUT', body: kit });
                        if (session.planSetup) session.planSetup.brand_kit = r?.brand_kit || kit;
                        host.toast?.('Saved Brand Kit defaults.', 'success');
                    },
                    onApplyAll: async (kit) => {
                        if (kit.production_mode) {
                            const mr = await api(path(session, '/production-mode'), { method: 'PUT', body: { production_mode: kit.production_mode } });
                            if (!session.planSetup) session.planSetup = {};
                            session.planSetup.production_mode = mr?.production_mode || kit.production_mode;
                            previzButton.hidden = session.planSetup.production_mode === 'presentation';
                        }
                        const r = await api(path(session, '/brand-kit/apply-all'), { method: 'POST', body: kit });
                        if (session.planSetup) session.planSetup.brand_kit = r?.brand_kit || kit;
                        host.toast?.(`Applied Brand Kit across ${r?.updated_hyperframes ?? 0} HyperFrames and ${r?.updated_boards ?? 0} storyboards.`, 'success');
                        await load(session);
                    },
                });
            },
            onUpdateClips: (edits) => { saveBatchTimings(edits).catch((e) => host.toast?.(e?.message || 'Could not save timing.', 'error')); },
            onSplitClip: (clip, splitLocal) => { splitClip(clip, splitLocal).catch((e) => host.toast?.(e?.message || 'Could not split shot.', 'error')); },
            onReorderClips: (bId, keys) => { reorderClips(bId, keys).catch((e) => host.toast?.(e?.message || 'Could not reorder shots.', 'error')); },
            onMarkersChange: (m) => { saveMarkers(m).catch((e) => host.toast?.(e?.message || 'Could not save markers.', 'error')); },
            onLayersChange: (l) => { saveLayers(l).catch((e) => host.toast?.(e?.message || 'Could not save layers.', 'error')); },
            onUploadAudio: uploadAudioTrack,
            onRemoveAudio: removeAudioTrack,
            onShownClip: (clips, index, edit) => showShotNotes(session, clips.map(c => c.node), index, clips[index], edit),
            onSelectClip: (clip, index, { auto = false } = {}) => {
                if (auto && session.studioContext?.surface !== 'timeline_clip') return;
                setStudioContext(session, 'timeline_clip', timelineClipFields(clip, index), () => tl.el.isConnected);
            },
            onAskLayer: (layer) => {
                const input = document.getElementById('plan-composer-input')
                    || document.querySelector('.plan-composer textarea, .plan-composer input, #plan-prompt, [data-plan-composer-input]');
                if (!input) return;
                const name = layer.name || layer.kind || 'object';
                if (!String(input.value || '').trim()) input.value = `Update the ${name}: `;
                input.focus();
            },
            onShotJoin: (clip) => enqueueSave(async () => {
                const item = boardById(clip.board);
                const key = clip.node?.screenKey || clip.node?.key;
                if (!item || !key) return;
                const patch = {
                    fade_in: Number(clip.fade_in) || 0,
                    fade_out: Number(clip.fade_out) || 0,
                    join: clip.join || 'cut',
                };
                await applyPageSource(session, item, updateNodeMeta(item.content || '', 'wire', { key, patch }).content, null, { render: false });
            }).catch((e) => host.toast?.(e?.message || 'Could not save the shot fade.', 'error')),
            onSelectLayer: (layer, info) => {
                const isStep = Boolean(info?.step);
                setStudioContext(session, isStep ? 'timeline_step' : 'timeline_layer', {
                    board_id: layer._boardId ?? primaryBoard?.id ?? null,
                    item_id: layer.id,
                    layer_id: layer.id,
                    kind: layer.kind,
                    title: isStep ? `Step ${info.stepIndex + 1}: ${info.step[1]}` : (layer.name || layer.kind || 'Layer'),
                    step_index: info?.stepIndex ?? null,
                    time_s: Math.round(((info?.time ?? layer.start) || 0) * 100) / 100,
                }, () => tl.el.isConnected);
            },
            // Generative audio clips (kind 'audio' layers): same-origin URLs, generated audio keys, media_path, or workspace attachments.
            resolveAudioUrl: (layer) => {
                if (layer.screen_key) return `/api${path(session, `/generative-audio/${encodeURIComponent(layer.screen_key)}`)}`;
                if (layer.asset_id) return `/api${path(session, `/attachments/${encodeURIComponent(layer.asset_id)}`)}`;
                if (layer.media_path) return resolveMediaUrl(layer.media_path);
                const url = String(layer.url || '');
                return /^\/(?!\/)/.test(url) || url.startsWith('blob:') ? url : '';
            },
            onSelectAudioClip: (layer, span) => setStudioContext(session, 'timeline_audio', {
                board_id: primaryBoard?.id ?? null, item_id: layer.id, title: layer.name || 'Generative audio', kind: 'audio',
                source_node: layer.node || null, start_s: span.start_s, end_s: span.end_s,
            }, () => tl.el.isConnected),
            onOpenShot: (clip, index, opener) => {
                const board = boardById(clip.board);
                if (!board) return;
                const nodes = shots.filter((shot) => shot.board === clip.board).map((shot) => shot.node);
                openShotModal(session, board, clip.node, null, { nodes }, opener)
                    .catch((error) => host.toast?.(error?.message || 'Could not open the shot.', 'error'));
            },
        });
        const reviewBtn = document.createElement('button');
        reviewBtn.type = 'button';
        reviewBtn.textContent = 'Preview edit';
        reviewBtn.title = 'Review a change to the current guide using the chat draft or selected note';
        reviewBtn.className = 'header-button';
        reviewBtn.onclick = () => {
            const note = root.querySelector('#story-notes:not([hidden]) [data-story-shot] p');
            const selection = window.getSelection();
            const instruction = note ? (note.contains(selection.anchorNode) && selection.toString() || note.textContent) : session.draft;
            Promise.resolve().then(() => tl.reviewCurrent(instruction)).catch(e => host.toast?.(e.message, 'error'));
        };
        if (layers.some(l => l.steps || l.kind === 'captions' || l.kind === 'card' || (l.kind === 'audio' && Array.isArray(l.lines) && l.lines.length))) (previzButton.hidden ? renderButton : previzButton).before(reviewBtn);
        if (heldIndex >= 0) setStudioContext(session, 'timeline_clip', timelineClipFields(tl.clips[heldIndex], heldIndex), () => tl.el.isConnected, { restore: true });
        queueMicrotask(() => paintStudioContext(session));
        session.activeTimeline = tl;
        let alive = true;
        session.previewCleanup = () => {
            alive = false;
            const st = tl.getState?.();
            if (st && Number.isFinite(st.time)) session.lastTimelineTime = { key: tlKey, time: st.time };
            if (session.activeTimeline === tl) session.activeTimeline = null;
            clearExportUi();
            ticketLaneSelect?.remove();
            ticketLaneSelect = null;
            reviewBtn.remove();
            previzButton.remove();
            renderButton.remove();
            tl.destroy();
            preview.classList.remove('plan-timeline-host');
        };
        if (shotBoardsList.length === 1 && primaryBoard) {
            api(path(session, '/storyboard-tickets')).then((tRes) => {
                if (!alive) return;
                const lanes = Array.isArray(tRes?.lanes) ? tRes.lanes : [];
                const targetUrl = `#plan-storyboard:${session.id}:${primaryBoard.id}`;
                const matched = (tRes?.items || []).find((it) => it.source_url === targetUrl || Number(it.source_external_id) === Number(primaryBoard.id));
                const navLeft = root.querySelector('.plan-cutroom-nav-left');
                if (!matched || !lanes.length || !navLeft) return;
                ticketLaneSelect = document.createElement('select');
                ticketLaneSelect.className = 'plan-cutroom-ticket-lane';
                ticketLaneSelect.setAttribute('aria-label', 'Ticket status');
                ticketLaneSelect.title = matched.title ? `Kanban status: ${matched.title}` : 'Kanban ticket status';
                ticketLaneSelect.innerHTML = lanes.map((ln) => `<option value="${ln.id}"${Number(ln.id) === Number(matched.lane_id) ? ' selected' : ''}>${esc(ln.name)}</option>`).join('');
                ticketLaneSelect.addEventListener('change', async () => {
                    const nextLane = Number(ticketLaneSelect.value);
                    ticketLaneSelect.disabled = true;
                    try {
                        const moved = await api(path(session, `/storyboards/${primaryBoard.id}/ticket-lane`), {
                            method: 'PUT',
                            body: { lane_id: nextLane },
                        });
                        host.toast?.(`Moved ticket to ${moved?.lane_name || 'selected lane'}.`, 'success');
                    } catch (err) {
                        host.toast?.(err?.message || 'Could not update ticket status.', 'error');
                    } finally {
                        if (ticketLaneSelect) ticketLaneSelect.disabled = false;
                    }
                });
                navLeft.append(ticketLaneSelect);
            }).catch(() => {});
        }
        const previzEndpoint = primaryBoard ? path(session, `/blender-previz/${primaryBoard.id}`) : '';
        const previzMediaUrl = (ver, kind = 'video', tag = '') => (
            `/api${previzEndpoint}/${encodeURIComponent(ver)}/media/${kind}${tag ? `?t=${encodeURIComponent(tag)}` : ''}`
        );
        const refreshTimelineFrames = async () => {
            let status = null;
            try { status = await api(path(session, '/interface-shots')); } catch { status = null; }
            if (!alive || !status) return;
            const stillsByClip = tl.clips.map((clip) => {
                const start = matchSavedShot(status, clip.node);
                const names = [start, clip.mid_frame, clip.end_frame]
                    .filter((name) => name && (name === start || status.shots?.[name]));
                return names.filter((name, index) => name !== names[index - 1]).map((name) => {
                    const src = `/api${path(session, `/interface-shots/${encodeURIComponent(name)}`)}${status.shots?.[name]?.captured_at ? `?t=${encodeURIComponent(status.shots[name].captured_at)}` : ''}`;
                    return { src, thumb: status.shots?.[name]?.thumb || `/api${path(session, `/interface-shots/${encodeURIComponent(name)}`)}?thumb=1` };
                });
            });
            tl.setFrames(stillsByClip);
        };
        previzButton.onclick = async () => {
            if (!primaryBoard) return;
            previzButton.disabled = true;
            try {
                const state = await api(previzEndpoint);
                if (!alive) return;
                const clips = tl.clips.filter((clip) => String(clip.board) === String(primaryBoard.id));
                const last = clips.at(-1);
                const duration = targetDuration || (last ? last.end - last.boardOffset : 5);
                const previzShots = clips.map((clip) => ({
                    shot_key: clip.node?.screenKey || clip.node?.key || '',
                    caption: clip.caption,
                    start_s: Number((clip.start - clip.boardOffset).toFixed(3)),
                    end_s: Number((clip.end - clip.boardOffset).toFixed(3)),
                    note: clip.note || '',
                    ref_keys: [clip.mid_frame, clip.end_frame, ...(clip.refs || [])].filter(Boolean),
                }));
                openBlenderPreviz({
                    opener: previzButton,
                    title: primaryBoard.title,
                    boardId: primaryBoard.id,
                    duration,
                    shots: previzShots,
                    boardContext: session.planSetup?.notes || '',
                    initialState: state,
                    api,
                    endpointBase: previzEndpoint,
                    toast: host.toast,
                    onPrevizReady: (created, vidUrl) => {
                        if (!alive) return;
                        tl.setPrevizVideo({ url: vidUrl || previzMediaUrl(created.version, 'video', created.created_at), version: created.version }, { switchToPreviz: true });
                    },
                    onKeyframesExported: refreshTimelineFrames,
                });
            } catch (error) {
                host.toast?.(error?.message || 'Could not load Blender previz.', 'error');
            } finally {
                previzButton.disabled = false;
            }
        };
        const openAiVideoRender = async () => {
            renderButton.disabled = true;
            try {
                const endpoint = path(session, `/final-render/${primaryBoard.id}`);
                const [catalog, pictures, setup, bible, previous, previzState] = await Promise.all([
                    api(path(session, '/generative-models')), api(path(session, '/interface-shots')),
                    api(path(session, '/setup')), api(path(session, '/film-bible')).catch(() => null),
                    api(endpoint),
                    previzEndpoint ? api(previzEndpoint).catch(() => null) : Promise.resolve(null),
                ]);
                if (!alive) return;
                const clips = tl.clips.filter((clip) => String(clip.board) === String(primaryBoard.id));
                const last = clips.at(-1);
                const duration = targetDuration || last.end - last.boardOffset;
                const candidates = new Map();
                const boardShots = clips.map((clip) => {
                    const frames = [['Start', matchSavedShot(pictures, clip.node)], ['Middle', clip.mid_frame], ['End', clip.end_frame]];
                    for (const [role, key] of frames) {
                        if (key && !candidates.has(key) && pictures.shots?.[key]) {
                            candidates.set(key, { key, label: `${clip.caption} · ${role}`, thumb: pictures.shots[key].thumb });
                        }
                    }
                    return {
                        ...clip, frames: frames.filter(([, key]) => candidates.has(key)),
                        before: (clip.start - clip.boardOffset).toFixed(3), after: (clip.end - clip.boardOffset).toFixed(3),
                    };
                });
                const extraImages = [
                    ...Object.entries(setup.assets || {}).map(([slot, asset]) => [asset.screen_key, asset.name || slot]),
                    ...boardShots.flatMap((shot) => shot.refs.filter((id) => id.startsWith('image:')).map((id) => [id.slice(6), shot.caption])),
                    ...parseReferences(bible?.content || '').map((ref) => [ref.target.match(/\/interface-shots\/([\w-]+)/)?.[1], ref.name]),
                ];
                for (const [key, name] of extraImages) {
                    if (key && !candidates.has(key) && pictures.shots?.[key]) {
                        candidates.set(key, { key, label: `Reference · ${name}`, thumb: pictures.shots[key].thumb });
                    }
                }
                const graphPrompts = genBoards(session).flatMap((board) => {
                    const graph = readGraph(board.content);
                    const linked = new Set(graph.nodes.filter((node) => node.kind === 'video'
                        && (node.shot_inputs || []).some((entry) => Number(entry.board) === Number(primaryBoard.id))).map((node) => node.id));
                    const promptIds = new Set(graph.wires.filter((wire) => linked.has(wire.to)).map((wire) => wire.from));
                    return graph.nodes.filter((node) => node.kind === 'prompt' && promptIds.has(node.id)).map((node) => node.text);
                });
                const closingAt = Math.round((last.end - last.boardOffset - last.duration * (last.end_hold ?? DEFAULT_END_HOLD)) * 1000) / 1000;
                const closing = candidates.has(last.end_frame) && closingAt > 0 && closingAt < duration
                    ? { key: last.end_frame, at: closingAt } : null;
                const soundtrack = setup.assets?.audio;
                const context = [
                    `Create one continuous ${duration.toFixed(3)}-second storyboard video in 16:9. Use normal speed. Match the approved visual continuity, shot actions and timing below. Timing ranges are the current edit; source frame numbers are cue references.`,
                    soundtrack ? 'Use the beat timing below. The original soundtrack will be added after generation.' : '',
                    closing ? 'The approved closing image will be added during final assembly. Leave generated picture free of lettering where the story calls for a clean plate.' : '',
                    setup.notes, bible?.content?.split(/^##\s+References\b/im)[0].trim(), ...(new Set(graphPrompts)),
                    Object.entries(setup.assets || {}).map(([slot, asset]) => `${slot}: ${asset.name || asset.screen_key || ''}`).join('\n'),
                    boardShots.map((clip) => [
                        `${clip.before} to ${clip.after}s · ${clip.caption}`, clip.note,
                        clip.frames.map(([role, key]) => `${role} image: ${key}`).join('; '),
                        clip.refs.length ? `Linked references: ${clip.refs.join(', ')}` : '',
                        clip.end_hold != null ? `Final image hold: ${Math.round(clip.end_hold * 100)}%` : '',
                    ].filter(Boolean).join('\n')).join('\n\n'),
                    markers.length ? `Beat markers\n${markers.map((marker) => `${marker.time}s · ${marker.title}`).join('\n')}` : '',
                    layers.filter((l) => l.kind !== 'audio').length ? `Overlay direction\n${layers.filter((l) => l.kind !== 'audio').map((layer) => `${layer.start}s for ${layer.duration}s · ${layer.text || layer.name}`).join('\n')}` : '',
                    previzState?.latest?.camera_map_context ? `Approved Blender camera & motion map (${previzState.latest.version})\n${previzState.latest.camera_map_context}` : '',
                ].filter(Boolean).join('\n\n');
                const audioLayerCount = layers.filter((l) => l.kind === 'audio').length;
                const firstRefs = boardShots[0].frames;
                const first = firstRefs.find(([role]) => role === 'End')?.[1] || firstRefs[0]?.[1];
                const lastRefs = boardShots.at(-1).frames;
                const finish = lastRefs.find(([role]) => role === (closing ? 'Start' : 'End'))?.[1] || lastRefs.at(-1)?.[1];
                const finalShots = boardShots.map((clip) => ({
                    shot_key: clip.node?.screenKey || clip.node?.key || '',
                    caption: clip.caption,
                    start_s: Number(clip.before),
                    end_s: Number(clip.after),
                    note: clip.note || '',
                    start_frame: matchSavedShot(pictures, clip.node) || null,
                    mid_frame: clip.mid_frame || null,
                    end_frame: clip.end_frame || null,
                    refs: clip.refs || [],
                }));
                const textLayerCount = layers.filter((l) => l.kind !== 'audio' && String(l.text || l.name || '').trim()).length;
                const openRenderDrawerWithRange = (initialPatchRange = null) => openFinalRender({
                    opener: renderButton, title: primaryBoard.title, models: catalog.models || [], duration,
                    shots: finalShots, context,
                    candidates: [...candidates.values()], defaultRefs: [...new Set([first, finish].filter(Boolean))],
                    audio: soundtrack?.name, audioLayerCount, textLayerCount, closing,
                    latest: previous.render, versions: previous.versions || [], director: previous.director || null,
                    api, endpointBase: endpoint, toast: host.toast,
                    initialPatchRange,
                    submit: (body) => api(endpoint, { method: 'POST', body }),
                    videoUrl: (key) => `/api${path(session, `/generative-video/${encodeURIComponent(key)}`)}`,
                    onFinalReady: (job) => {
                        if (!alive || !job) return;
                        const ver = job.version;
                        const href = ver && /^v\d{3}$/.test(String(ver))
                            ? `/api${endpoint}/jobs/${encodeURIComponent(ver)}/media?t=${encodeURIComponent(job.completed_at || job.created_at || Date.now())}`
                            : (job.screen_key ? `/api${path(session, `/generative-video/${encodeURIComponent(job.screen_key)}`)}` : '');
                        if (href) tl.setFinalVideo({ url: href, version: ver || job.screen_key });
                        if (Array.isArray(job.qa_pins)) {
                            tl.setQaPins(job.qa_pins, { onPinClick: (pin) => openRenderDrawerWithRange(pin.suggested_patch || null) });
                        }
                    },
                    onPromoted: () => {
                        if (alive) refreshTimelineFrames();
                    },
                });
                openRenderDrawerWithRange(null);
            } catch (error) {
                host.toast?.(error?.message || 'Could not load the final render.', 'error');
            } finally {
                renderButton.disabled = false;
            }
        };
        let activeDrawerJobId = null;
        const cancelActiveDrawerJob = async () => {
            if (!activeDrawerJobId) return;
            const jid = activeDrawerJobId;
            activeDrawerJobId = null;
            await api(path(session, `/export-mp4/jobs/${encodeURIComponent(jid)}/cancel`), { method: 'POST' }).catch(() => {});
        };
        const runExportJobAsync = async ({ width, height, fps, burn_captions, scope, onProgress }) => {
            const basePayload = tl.getExportPayload ? tl.getExportPayload() : {};
            const startRes = await api(path(session, '/export-mp4/jobs'), {
                method: 'POST',
                body: {
                    ...basePayload,
                    width: width || basePayload.width || 1280,
                    height: height || basePayload.height || 720,
                    fps: fps || basePayload.fps || 25,
                    burn_captions: Boolean(burn_captions),
                    scope: scope || 'current',
                    audio_asset_id: session.planSetup?.assets?.audio?.asset_id || null,
                    board_id: primaryBoard?.id || null,
                    board_name: primaryBoard?.title || session.board?.name || 'storyboard',
                },
            });
            const jobId = startRes?.job_id;
            if (!jobId) throw new Error('Server did not return an export job ID.');
            activeDrawerJobId = jobId;
            onProgress?.(startRes.percent ?? 10, startRes.message || 'Starting render...');
            try {
                while (alive) {
                    await new Promise((r) => setTimeout(r, 750));
                    if (!alive) break;
                    const job = await api(path(session, `/export-mp4/jobs/${encodeURIComponent(jobId)}`));
                    if (job?.status === 'completed' || job?.status === 'done') {
                        return { url: job.download_url, vtt_url: job.captions_url, filename: job.filename || 'program.mp4' };
                    }
                    if (job?.status === 'failed' || job?.status === 'error' || job?.status === 'cancelled') {
                        throw new Error(job?.error || job?.message || 'Export failed.');
                    }
                    onProgress?.(job?.percent ?? 15, job?.message || 'Encoding...');
                }
            } finally {
                if (activeDrawerJobId === jobId) activeDrawerJobId = null;
            }
            return null;
        };
        renderButton.onclick = async () => {
            const mode = resolveProdMode();
            renderButton.disabled = true;
            try {
                const pf = await api(path(session, '/preflight')).catch(() => session.cutroomPreflight || null);
                if (!alive) return;
                if (pf) session.cutroomPreflight = pf;
                const liveState = tl.getState?.();
                const liveLayers = liveState?.layers || layers;
                openProgramRenderDrawer({
                    opener: renderButton,
                    title: primaryBoard?.title || session.board?.name || 'Cutroom',
                    productionMode: mode,
                    totalDuration: tl.total,
                    currentDuration: tl.total,
                    clipsCount: (liveState?.clips || tl.clips || []).length,
                    chaptersCount: shotBoardsList.length,
                    hasBlender3d: liveLayers.some((l) => l.kind === 'blender_3d'),
                    preflight: pf,
                    onChangeProductionMode: async (nextMode) => {
                        const r = await api(path(session, '/production-mode'), { method: 'PUT', body: { production_mode: nextMode } });
                        if (!session.planSetup) session.planSetup = {};
                        session.planSetup.production_mode = r?.production_mode || nextMode;
                        previzButton.hidden = session.planSetup.production_mode === 'presentation';
                    },
                    onRunExport: runExportJobAsync,
                    onCancelExport: cancelActiveDrawerJob,
                    onJumpTime: (t) => tl.seekTo(t),
                    onOpenAiRender: primaryBoard ? openAiVideoRender : null,
                    toast: host.toast,
                });
            } catch (error) {
                host.toast?.(error?.message || 'Could not open Program Render.', 'error');
            } finally {
                renderButton.disabled = false;
            }
        };
        (async () => {
            if (!session.planSetup) {
                try {
                    session.planSetup = await api(path(session, '/setup'));
                } catch {}
            }
            let mediaRes = null;
            let pfRes = null;
            try {
                [mediaRes, pfRes] = await Promise.all([
                    api(path(session, '/media-files')).catch(() => null),
                    api(path(session, '/preflight')).catch(() => null),
                ]);
                if (alive && pfRes) {
                    session.cutroomPreflight = pfRes;
                    previzButton.hidden = resolveProdMode() === 'presentation';
                }
                if (alive && (mediaRes || pfRes)) {
                    tl.setProjectMedia({
                        ...(mediaRes || { items: [], hyperframes: [] }),
                        blend_files: pfRes?.blend_files || [],
                    });
                }
            } catch {}
            const hasStemOrClipAudio = layers.some((l) => l.kind === 'audio') || shots.some((s) => Boolean(s.media_path));
            if (alive && !audio && session.planSetup?.assets?.audio?.asset_id) {
                const a = session.planSetup.assets.audio;
                tl.setAudio({ url: `/api${path(session, `/attachments/${encodeURIComponent(a.asset_id)}`)}`, name: a.name || 'Audio track' });
            } else if (alive && !audio && !hasStemOrClipAudio && mediaRes) {
                const firstAudio = (mediaRes?.items || []).find((m) => m.kind === 'audio');
                if (firstAudio?.url) tl.setAudio({ url: firstAudio.url, name: firstAudio.name });
            }
            await refreshTimelineFrames();
            if (alive && previzEndpoint) {
                try {
                    const previzState = await api(previzEndpoint);
                    const latest = previzState?.latest;
                    if (alive && latest?.version && latest?.has_video) {
                        tl.setPrevizVideo({ url: previzMediaUrl(latest.version, 'video', latest.created_at), version: latest.version });
                    }
                } catch {}
            }
            if (alive && primaryBoard) {
                const finalEndpoint = path(session, `/final-render/${primaryBoard.id}`);
                try {
                    const finalState = await api(finalEndpoint);
                    const render = finalState?.render;
                    if (alive && render) {
                        const ver = render.version;
                        const href = ver && render.has_video && /^v\d{3}$/.test(String(ver))
                            ? `/api${finalEndpoint}/jobs/${encodeURIComponent(ver)}/media?t=${encodeURIComponent(render.completed_at || render.created_at || '')}`
                            : (render.screen_key ? `/api${path(session, `/generative-video/${encodeURIComponent(render.screen_key)}`)}` : '');
                        if (href) tl.setFinalVideo({ url: href, version: ver || render.screen_key });
                        if (ver && /^v\d{3}$/.test(String(ver))) {
                            try {
                                const qaRes = await api(`${finalEndpoint}/jobs/${encodeURIComponent(ver)}/qa-pins`);
                                if (alive && Array.isArray(qaRes?.pins)) {
                                    tl.setQaPins(qaRes.pins, {
                                        onPinClick: (pin) => {
                                            host.toast?.(`${pin.message || 'QA pin'} - Open Render final -> Patch range (${(pin.suggested_patch || []).join('s-')}s)`, 'info');
                                        },
                                    });
                                }
                            } catch {}
                        }
                    }
                } catch {}
            }
        })();
    }
    async function loadIfaceShots(session, model, canvas, generation) {
        let status;
        const imageUrl = (screenKey) => `/api${path(session, `/interface-shots/${encodeURIComponent(screenKey)}`)}`;
        const shotBlobs = session.ifaceShotBlobs ||= {};
        const shotSrc = async (name) => {
            // The same-origin URL loads directly; blob: URLs are blocked by the page's img-src policy.
            return shotBlobs[name] || imageUrl(name);
        };
        const paintCardShot = (card, href, capturedAt) => {
            if (!card || !href) return;
            const existing = card.querySelector('img.iface-stencil-thumb');
            if (existing && (existing.getAttribute('src') === href || existing.dataset.shotSrc === href)) return;
            const img = document.createElement('img');
            img.className = 'iface-shot iface-stencil-thumb';
            img.alt = '';
            img.draggable = false;
            img.decoding = 'async';
            img.loading = 'eager';
            img.dataset.shotSrc = href;
            img.src = href;
            if (capturedAt) img.title = `Stencil captured ${capturedAt}`;
            const slot = card.querySelector('.iface-shot, .iface-mini-stencil, .iface-card-content');
            if (slot) slot.replaceWith(img);
            else card.querySelector('.iface-node-head')?.insertAdjacentElement('afterend', img);
        };
        let applyingShots = false;
        const applyCachedShots = async (status) => {
            if (applyingShots || !status) return 0;
            applyingShots = true;
            const preview = root.querySelector('#plan-preview');
            const live = preview?.querySelector('.iface-canvas') || (canvas.el.isConnected ? canvas.el : null);
            const shots = status.shots && typeof status.shots === 'object' ? status.shots : {};
            const pageLanes = new Set(['public', 'auth', 'app', 'frontend', 'backend']);
        const pages = model.nodes.filter((node) => pageLanes.has(node.lane) && node.kind !== 'endpoint');
            let applied = 0, skipped = 0, err = '';
            const writeDebug = (extra = '') => {
                const debug = `${applied} applied, ${skipped} unmatched, saved=${(status.saved || []).length}, live=${Boolean(live)}${err ? `, err=${err}` : ''}${extra}`;
                if (live) live.dataset.ifaceShotDebug = debug;
                if (preview) preview.dataset.ifaceShotDebug = debug;
            };
            const cardFor = (node, name) => (live || preview)?.querySelector(`[data-screen-key="${CSS.escape(node.screenKey || name)}"]`)
                || (live || preview)?.querySelector(`[data-screen-key="${CSS.escape(name)}"]`)
                || (live || preview)?.querySelector(`[data-node="${CSS.escape(node.key)}"]`);
            try {
                // Paint API URLs immediately. GET /interface-shots/{id} is a same-origin
                // image/png and does not need a token header, so <img src> works and the
                // browser can decode visible cards first. Waiting to blob-ify every PNG
                // first left cards as placeholders and stalled decode of 2880x1800 shots.
                for (const node of pages) {
                    const name = matchSavedShot(status, node);
                    if (!name) { skipped += 1; continue; }
                    const meta = shots[name];
                    const href = (meta && meta.thumb) || `${imageUrl(name)}?thumb=1`;
                    const isShot = /^\/shot\//i.test(node.route || '') || /^shot_/i.test(node.screenId || name || '');
                    if (canvas.el.isConnected) {
                        canvas.setShot(node.key, {
                            thumb: href,
                            image: href,
                            stencil: meta?.stencil || '',
                            captured_at: meta?.captured_at || '',
                            current: meta ? meta.current !== false : true,
                        });
                    }
                    // Storyboard shot cards show their actual frame thumbnail; web sitemap cards show miniature stencils.
                    if (isShot && href) {
                        const card = cardFor(node, name);
                        paintCardShot(card, href, meta?.captured_at || '');
                        card?.querySelector('img.iface-shot')?.classList.add('iface-shot-frame');
                        applied += 1;
                    } else if (meta?.stencil) {
                        paintCardShot(cardFor(node, name), meta.stencil, meta?.captured_at || '');
                        applied += 1;
                    }
                }
            } catch (error) {
                err = String(error && error.message || error);
            } finally {
                writeDebug();
                applyingShots = false;
            }
            return applied;
        };
        const watchPreviewShots = () => {
            const preview = root.querySelector('#plan-preview');
            if (!preview || preview.dataset.ifaceShotWatch === '1') return;
            preview.dataset.ifaceShotWatch = '1';
            const remountedCanvas = (mutations) => mutations.some((mutation) => {
                for (const node of mutation.addedNodes) {
                    if (node.nodeType !== 1) continue;
                    if (node.matches?.('.iface-canvas, .erd-wrap, .erd-body') || node.querySelector?.('.iface-canvas')) return true;
                }
                return false;
            });
            const obs = new MutationObserver((mutations) => {
                if (applyingShots || !session.ifaceShotStatus) return;
                if (remountedCanvas(mutations)) applyCachedShots(session.ifaceShotStatus);
            });
            obs.observe(preview, { childList: true, subtree: true });
        };
        watchPreviewShots();
        if (session.ifaceShotStatus) applyCachedShots(session.ifaceShotStatus);
        try { status = await api(path(session, '/interface-shots')); }
        catch { return; }
        session.ifaceShotStatus = status;
        await applyCachedShots(status);
        ensureIfaceLayout(session);
        if (session.ifaceLayoutLoaded) session.ifaceLayoutMounted = true;
        const isStoryboard = isStoryboardWorkspace(session, model);
        if (isStoryboard) {
            root.querySelectorAll('.iface-shot-eye').forEach((el) => el.remove());
            canvas.el.querySelectorAll('.iface-shot-eye').forEach((el) => el.remove());
            return;
        }
        const canFetch = Boolean(status.production_url || (status.terminals_up && (status.frontend_url || status.backend_url)));
        if (!canFetch) {
            const reason = status.reason || 'Images cannot be fetched because the terminals are down. If they were up, this could show the frontend and the backend.';
            mountShotEye(canvas, reason);
            return;
        }
        const pageLanes = new Set(['public', 'auth', 'app', 'frontend', 'backend']);
        const pages = model.nodes.filter((node) => pageLanes.has(node.lane) && node.kind !== 'endpoint');
        for (const node of pages) {
            if (session.ifaceShots !== generation || !canvas.el.isConnected) return;
            if (!node.screenKey || !concretePageRoute(node.route)) continue;
            const name = matchSavedShot(status, node);
            // Reload and Rebuild load cached images only. Recapture happens from "Rescan images".
            if (name || node.shot?.image) continue;
            try {
                const result = await api(path(session, '/interface-shots'), { method: 'POST', body: { screen_id: node.screenKey, route: node.route, lane: node.lane } });
                if (session.ifaceShots !== generation || !canvas.el.isConnected) return;
                if (result.image) canvas.setShot(node.key, {
                    image: result.image,
                    captured_at: result.captured_at || '',
                    current: result.current !== false,
                });
                else if (result.reason) canvas.setShot(node.key, { reason: result.reason });
            } catch { /* leave the card placeholder */ }
        }
    }

    function mountProjectAssets(preview, session) {
        const assets = session.workspace?.project_assets || [];
        if (!preview || !assets.length) return;
        preview.querySelector('.plan-erd-assets')?.remove();
        const counts = {};
        for (const asset of assets) {
            const kind = asset.kind || 'file';
            counts[kind] = (counts[kind] || 0) + 1;
        }
        const parts = Object.entries(counts).sort((a, b) => b[1] - a[1]).map(([kind, n]) => `${n} ${kind}${n === 1 ? '' : 's'}`);
        const panel = document.createElement('section');
        panel.className = 'plan-erd-assets';
        panel.innerHTML = `<p>Project files · ${assets.length} (${parts.join(', ')}). Full list is in the plan blueprint.</p>`;
        preview.append(panel);
    }

    function requireSavedPlan(session, action) {
        const ids = [...Object.keys(session.inlineDrafts || {}).map(key => key.split('#')[0]), ...Object.keys(session.designerDrafts || {})];
        const names = [...new Set((session.workspace.items || []).filter((item) => ids.includes(String(item.id))).map((item) => item.title || 'Document'))];
        if (erdIsDirty(session)) names.push('Data');
        if (!ids.length && !names.length) return true;
        session.planSaveWarning = `Save your changes${names.length ? ` in ${names.join(', ')}` : ''} before ${action}.`;
        session.outcome = '';
        controls(session);
        return false;
    }

    function capturableShotPages(session) {
        const item = (session.workspace?.items || []).find((row) => row.item_type === 'flows' && row.content_format === 'wire')
            || (session.workspace?.items || []).find((row) => row.content_format === 'wire');
        if (!item) return [];
        let parsed;
        try { parsed = parseWireframe(item.content || ''); } catch { return []; }
        const model = buildIfaceModel({
            sitemap: session.workspace?.sitemap,
            screens: parsed?.screens || [],
            captures: pageCaptureFor(session.workspace),
            meta: readSidecar(item.content || '', 'wire').nodes,
            source: item.content || '',
        });
        const pageLanes = new Set(['public', 'auth', 'app', 'frontend', 'backend']);
        return model.nodes.filter((node) => pageLanes.has(node.lane) && node.kind !== 'endpoint' && node.screenKey && concretePageRoute(node.route));
    }

    async function rescanImages(session) {
        if (blocked(session) || session.rebuildingInterfaces || session.rescanningImages || !modelAvailable(session)) return;
        closePlanMenu();
        closeRebuildMenu();
        const pages = capturableShotPages(session);
        session.rescanningImages = true;
        session.rebuildingInterfaces = true;
        session.rebuildStatusLabel = 'Rescanning images';
        session.rebuildPercent = 4;
        session.error = '';
        session.outcome = '';
        controls(session);
        if (current(session)) renderArtifacts(session);
        startRebuildProgress(session);
        try {
            await api(path(session, '/interface-shots/rescan'), { method: 'POST', body: {} });
            session.probedStencils = {};
            session.ifaceShotStatus = null;
            for (let i = 0; i < pages.length; i += 1) {
                if (!session.rescanningImages) break;
                const node = pages[i];
                try {
                    await api(path(session, '/interface-shots'), {
                        method: 'POST',
                        body: { screen_id: node.screenKey, route: node.route, lane: node.lane, force: true },
                    });
                } catch { /* leave this page for the next load if capture fails */ }
                session.rebuildPercent = Math.max(session.rebuildPercent || 0, Math.round(((i + 1) / Math.max(pages.length, 1)) * 100));
                paintRebuildPercent(session.rebuildPercent);
            }
            session.rebuildPercent = 100;
            paintRebuildPercent(100);
            session.outcome = pages.length ? `Rescanned ${pages.length} page ${pages.length === 1 ? 'image' : 'images'}.` : 'Cleared cached page images.';
        } catch (error) {
            const message = error.message || 'Could not rescan page images.';
            session.error = /404|405|not found/i.test(message)
                ? 'Rescan images needs a Decisions restart so the new endpoint is available.'
                : message;
        } finally {
            clearInterval(session.rebuildTimer);
            session.rebuildTimer = 0;
            session.rescanningImages = false;
            session.rebuildingInterfaces = false;
            session.rebuildStatusLabel = '';
            refresh(session);
        }
    }

    async function rebuildSitemap(session) {
        const hasProject = Boolean(session.workspace?.project_id);
        if (blocked(session) || session.rebuildingInterfaces || session.rescanningImages) return;
        if (!hasProject && !modelAvailable(session)) return;
        if (!requireSavedPlan(session, 'rebuilding interfaces')) return;
        closePlanMenu();
        closeRebuildMenu();
        session.rebuildingInterfaces = true;
        session.rebuildStatusLabel = 'Rebuilding sitemap';
        session.rebuildPercent = 4;
        session.error = '';
        session.errorSource = '';
        session.outcome = '';
        controls(session);
        if (current(session)) renderArtifacts(session);
        startRebuildProgress(session);
        try {
            // Wipe cached page images and stale pinned positions before rebuilding.
            await Promise.all([
                api(path(session, '/interface-shots/rescan'), { method: 'POST', body: {} }).catch(() => {}),
                api(path(session, '/interface-layout'), { method: 'PUT', body: { nodes: {} } }).catch(() => {}),
            ]);
            session.ifaceLayout = {};
            session.ifaceLayoutLoaded = true;
            session.ifaceShotStatus = null;
            session.probedStencils = {};
            session.rebuildPercent = Math.max(session.rebuildPercent || 0, 18);
            paintRebuildPercent(session.rebuildPercent);

            const result = hasProject
                ? await api(path(session, '/scan'), { method: 'POST', body: {} })
                : await api(path(session, '/rebuild-interfaces'), {
                    method: 'POST',
                    body: { provider: session.provider, model_name: session.model, chat_id: session.chatId || null },
                });
            if (result.workspace) session.workspace = result.workspace;
            else await reload(session);
            session.pages = {};
            session.openPage = {};
            session.sitemap = true;
            session.flowWarnings = scanWarnings(session.workspace?.items || [], result.validation_warnings, session.flowWarnings);
            session.rebuildPercent = Math.max(session.rebuildPercent || 0, 35);
            paintRebuildPercent(session.rebuildPercent);

            // Refetch page screenshots and live layout-v2 stencils for all capturable pages.
            const pages = capturableShotPages(session);
            let captured = 0;
            if (pages.length) {
                session.rebuildStatusLabel = 'Capturing pages & stencils';
                for (let i = 0; i < pages.length; i += 1) {
                    if (!session.rebuildingInterfaces) break;
                    const node = pages[i];
                    try {
                        const shot = await api(path(session, '/interface-shots'), {
                            method: 'POST',
                            body: { screen_id: node.screenKey, route: node.route, lane: node.lane, force: true },
                        });
                        if (shot?.image) captured += 1;
                    } catch { /* leave this page for the next load if capture fails */ }
                    session.rebuildPercent = Math.max(session.rebuildPercent || 0, 35 + Math.round(((i + 1) / pages.length) * 62));
                    paintRebuildPercent(session.rebuildPercent);
                }
            }
            session.rebuildPercent = 100;
            paintRebuildPercent(100);
            const shotNote = pages.length ? ` Refetched ${captured}/${pages.length} page captures.` : '';
            session.outcome = (result.message || 'Rebuilt the interfaces and sitemap.') + shotNote;
        } catch (error) {
            session.error = error.message || 'Could not rebuild the sitemap.';
            session.errorSource = 'rebuild';
        } finally {
            clearInterval(session.rebuildTimer);
            session.rebuildTimer = 0;
            session.rebuildingInterfaces = false;
            session.rebuildStatusLabel = '';
            refresh(session);
        }
    }

    async function build(session) {
        if (blocked(session) || !modelAvailable(session)) return;
        if (!requireSavedPlan(session, 'building tickets')) return;
        session.pending = 'Checking plan...';
        session.error = '';
        session.outcome = '';
        controls(session);
        followSubmittedTurn(session);
        try {
            const result = await api(path(session, '/build'), { method: 'POST', body: { provider: session.provider, model_name: session.model, chat_id: session.chatId || null } });
            if (result.status === 'error') throw new Error(result.error || 'Could not build tickets.');
            session.outcome = result.status === 'needs_input' ? '' : `Tasks: ${result.created} created, ${result.updated || 0} updated, ${result.reused} reused.`;
        } catch (error) { session.error = error.message || 'Could not build tickets.'; }
        finally {
            try { session.conversation = await api(conversationPath(session)); session.chatId = session.conversation.chat_id || session.chatId; }
            catch (error) { session.error = session.error || `Could not refresh build conversation: ${error.message}`; }
            session.pending = '';
            refresh(session);
            monitor(session);
        }
    }

    async function reviewFile(session, item) {
        if (blocked(session)) return;
        session.pending = 'Loading file comparison...';
        controls(session);
        try {
            const endpoint = `/workflows/studio/plan-items/${encodeURIComponent(item.id)}/file-review`;
            const review = await api(endpoint);
            if (!current(session)) return;
            const dialog = document.createElement('dialog');
            dialog.className = 'plan-file-dialog';
            const restoring = review.file_content === null;
            dialog.innerHTML = `<h2>Review file changes</h2><p>${restoring ? 'Restore the saved version to disk.' : 'Import the reviewed project file into this plan.'}</p><div class="plan-file-comparison"><label>Saved in Decisions<pre>${esc(review.saved_content)}</pre></label><label>Project file<pre>${esc(review.file_content ?? 'File is missing.')}</pre></label></div><p role="status"></p><footer><button type="button" data-cancel>Cancel</button><button type="button" data-apply>${restoring ? 'Restore saved file' : 'Import reviewed file'}</button></footer>`;
            root.append(dialog);
            dialog.querySelector('[data-cancel]').onclick = () => dialog.close();
            dialog.addEventListener('close', () => { session.pending = ''; dialog.remove(); refresh(session); }, { once: true });
            dialog.querySelector('[data-apply]').onclick = async () => {
                dialog.querySelector('[data-apply]').disabled = true;
                dialog.querySelector('[data-cancel]').disabled = true;
                const preventClose = (event) => event.preventDefault();
                dialog.addEventListener('cancel', preventClose);
                try {
                    await api(endpoint, { method: 'POST', body: { expected_revision: review.expected_revision, file_hash: review.file_hash, action: restoring ? 'restore' : 'import' } });
                    await reload(session);
                    dialog.close();
                } catch (error) {
                    dialog.querySelector('[role="status"]').textContent = error.message || 'Could not reconcile file.';
                    dialog.querySelector('[data-apply]').disabled = false;
                    dialog.querySelector('[data-cancel]').disabled = false;
                } finally { dialog.removeEventListener('cancel', preventClose); }
            };
            session.pending = 'Review file changes';
            dialog.showModal();
        } catch (error) { session.error = error.message || 'Could not review file.'; session.pending = ''; }
        finally {
            if (!current(session) || !root.querySelector('.plan-file-dialog')) session.pending = '';
            controls(session);
        }
    }

    function open(workspace, options = {}) {
        const id = String(workspace.id);
        const scope = workspaceScope(workspace);
        const settingsMode = Boolean(options?.settingsMode);
        let session = sessions.get(scope);
        if (!session) {
            session = { id, scope, workspace, board: options?.board || null, settingsMode, conversation: { messages: [], attachments: [] }, models: null, loaded: false, draft: '', draftVersion: 0, attachments: [], provider: '', model: '', tab: settingsMode ? 'setup' : 'wireframes', selection: {}, pending: '', error: '', outcome: '' };
            sessions.set(scope, session);
        } else {
            if (!session.pending) session.workspace = workspace;
            if (options?.board) session.board = options.board;
            session.settingsMode = settingsMode;
            session.tab = settingsMode ? 'setup' : (session.tab === 'setup' ? 'wireframes' : (session.tab || 'wireframes'));
        }
        if (options?.storyboardItemId) {
            session.tab = 'wireframes';
            session.viewedAsset = null;
            session.selection.wireframes = String(options.storyboardItemId);
            session.timelineOpen = options?.timelineOpen !== undefined ? Boolean(options.timelineOpen) : true;
        } else if (options?.timelineOpen !== undefined) {
            session.timelineOpen = Boolean(options.timelineOpen);
        }
        active?.polling?.stop();
        active = session;
        shell(session);
        // Breadcrumb is "<project> / Plan" or "<project> / Settings".
        host.setPlanCrumbs?.();
        load(session);
    }
    // Background refresh of an already-open plan: update artifacts without rebuilding the shell.
    // Scan hint lives in the plan toolbar (contextual header area).
    // Red/amber line beside the map status. Redrawn whenever the scan settles, not only on map render.
    function setScanHint(hint) {
        const bar = planBar().querySelector('.plan-detail-header') || planBar();
        let node = bar.querySelector?.('.plan-scan-hint');
        if (active) active.scanHint = hint;
        if (!hint) {
            node?.remove();
            if (active) controls(active);
            return;
        }
        if (active) controls(active);
        if (!node) {
            node = document.createElement('span');
            node.className = 'plan-scan-hint';
            node.setAttribute('role', 'status');
            const end = placePlanHeaderEnd();
            (end || bar).append(node);
            if (end) {
                const chrome = document.getElementById('board-chrome-unit');
                if (chrome && chrome.parentElement === end) end.insertBefore(node, chrome);
            }
        }
        node.dataset.kind = hint.kind || '';
        node.textContent = hint.text || '';
        node.querySelector('.plan-scan-generate')?.remove();
        if (hint.offerGenerate && !isStoryboardWorkspace(active)) {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'plan-scan-generate';
            button.textContent = 'Generate plan';
            button.addEventListener('click', () => {
                const composer = document.getElementById('plan-composer-input')
                    || document.querySelector('.plan-composer textarea, .plan-composer input, #plan-prompt, [data-plan-composer-input]');
                if (composer) {
                    composer.focus();
                    if ('value' in composer && !String(composer.value || '').trim()) {
                        composer.value = 'Generate a plan from this project.';
                        composer.dispatchEvent(new Event('input', { bubbles: true }));
                    }
                }
                document.querySelector('[data-plan-generate], #plan-generate, [data-plan-build]')?.click();
            });
            node.append(' ', button);
        }
    }
    function refreshWorkspace(workspace) {
        const session = sessions.get(workspaceScope(workspace));
        if (!session || session.pending) return;
        session.workspace = workspace;
        if (current(session)) renderArtifacts(session);
    }
    function leave() {
        root.querySelector('.plan-stencil-comparison[open]')?.close();
        root.querySelector('.plan-file-dialog')?.close();
        closeDocTabMenu();
        document.getElementById('plan-doc-name-overlay')?.remove();
        bar?.remove();
        bar = null;
        restorePlanHeaderEnd();
        active?.polling?.stop();
        active = null;
    }
    // Unsaved = chat draft/attachments/pending turn, a stored inline draft, or a dirty ERD canvas.
    const hasArtifactDraft = session => Object.keys(session.inlineDrafts || {}).length || Object.keys(session.designerDrafts || {}).length || erdIsDirty(session);
    const hasDraft = () => [...sessions.values()].some((session) => Boolean(session.draft || session.attachments.length || session.pending
        || [...(session.chatStates?.values() || [])].some(chat => chat.draft || chat.attachments.length)
        || hasArtifactDraft(session)));
    addUnsavedCheck(() => [...sessions.values()].some(hasArtifactDraft));
    const animApi = () => window.__planDocEditAnim;
    if (animApi()) {
        animApi().reloadAndRefresh = async () => {
            const session = active;
            if (!session) throw new Error('no active planning session');
            await reload(session);
            refresh(session);
        };
    }

    const hasUnsavedEdits = () => [...sessions.values()].some(hasArtifactDraft);
    return { open, refreshWorkspace, setScanHint, leave, hasDraft, hasUnsavedEdits };
}


