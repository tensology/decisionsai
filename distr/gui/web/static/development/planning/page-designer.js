import { renderWireframe } from './wireframe.js?v=20270114-deterministic1';
import { addSectionPreset, addWidget, designPage, duplicateWidget, editWidgetLabel, editWidgetLayout, extractNodeSubtree, insertionLayout, insertLibraryWire, lintStencilPage, moveWidget, rankInsertEntries, removeWidget, removeWidgets, renderMiniBlockThumb, SECTION_PRESETS, WIDGETS, wrapWidget, wrapWidgets } from './page-designer-source.js?v=20270114-deterministic1';
import { openSourceDrawer } from './canvas-chrome.js?v=20261125-artboard-continuity';
import { loadLibrary } from './library-panel.js?v=20270114-deterministic1';
export { mountLivePageStudio } from './live-page-studio.js?v=20270114-openpencil1';
import { createSceneEditorApi, mountOpenPencilEditor } from './open-pencil-editor.js?v=20270114-openpencil1';
export { createSceneEditorApi, createSceneHistory, mountOpenPencilEditor, moveNodes, resizeNode, alignNodes, applyNodeProps, addNodeToFrame, deleteNodes, groupNodes, ensureArtboard, artboardFor, snapValue, snapRectToSiblings, selectNode, sceneNodeIndex, rootFrame, cloneScene, SNAP_GRID } from './open-pencil-editor.js?v=20270114-openpencil1';

const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const PALETTE = {
    row: 'Row', stack: 'Stack', card: 'Card', header: 'Header', footer: 'Footer',
    heading: 'Heading', text: 'Text', button: 'Button', input: 'Field', link: 'Link', image: 'Image', note: 'Agent note',
};
const WIDGET_DRAG = 'application/x-decisions-widget';
const labelOf = node => node.label || node.attrs.label || '';
const SPACING = { width: [80, 1600], height: [0, 20000], gap: [0, 80], padding: [0, 80] };
const CONTAINERS = new Set(['screen', 'content', 'main', 'section', 'row', 'stack', 'card', 'form', 'grid', 'header', 'footer', 'hero', 'nav', 'sidebar', 'box']);
const GLYPHS = {
    row: '▥', stack: '▤', card: '▢', header: '▔', footer: '▁',
    heading: 'H', text: 'T', button: '⊡', input: '▭', link: '↗', image: '▧', note: '✎',
};

export function artboardWidthControls({ includeBoth = false, includeSplit = false } = {}) {
    return `<div class="plan-design-viewport" role="group" aria-label="Artboard width">
        <button type="button" data-width="wide">Desktop</button>
        <button type="button" data-width="phone">Phone</button>
        ${includeSplit ? '<button type="button" data-width="split" title="Desktop and Phone side by side">Split</button>' : ''}
        ${includeBoth ? '<button type="button" data-width="both" title="Edit Desktop alongside a live Phone preview">Both</button>' : ''}
    </div>`;
}

export function bindArtboardWidth(group, board, state) {
    const buttons = group.querySelectorAll('[data-width]');
    const apply = () => {
        board.dataset.width = state.width;
        buttons.forEach(button => button.setAttribute('aria-pressed', String(button.dataset.width === state.width)));
    };
    for (const button of buttons) button.onclick = () => {
        state.width = button.dataset.width;
        apply();
    };
    apply();
}

export function setLayoutArtboard(board, page) {
    const desktopWidth = page?.attrs.layout === 'v2' ? Number(page.attrs.vw || 1440) : 0;
    board.classList.toggle('plan-layout-artboard', desktopWidth > 0);
    if (desktopWidth > 0) board.style.setProperty('--layout-desktop-width', `${desktopWidth}px`);
}

export async function standalonePageHTML(source, title, page, assets, stencilBase) {
    const referenced = new Set();
    function collect(node) {
        if (node.type === 'image' && node.attrs.asset) referenced.add(node.attrs.asset);
        node.children.forEach(collect);
    }
    collect(page);
    const embedded = await Promise.all([...referenced].map(async id => {
        const asset = assets.find(entry => String(entry.id) === id);
        if (!asset) throw new Error(`Project image ${id} is unavailable.`);
        const response = await fetch(asset.url);
        if (!response.ok) throw new Error(`Could not load project image ${id}.`);
        const blob = await response.blob();
        return new Promise((resolve, reject) => {
            const reader = new FileReader();
            reader.onload = () => resolve({ ...asset, url: reader.result });
            reader.onerror = () => reject(new Error(`Could not embed project image ${id}.`));
            reader.readAsDataURL(new Blob([blob], { type: asset.mime_type }));
        });
    }));
    const result = renderWireframe(source, title, page.id, embedded, { standalone: true, stencilBase });
    if (result.diagnostics.some(entry => entry.severity === 'error')) {
        throw new Error('Fix the page outline before exporting it.');
    }
    return result.html;
}

export function mountPageDesigner(surface, { item, pageIndex, draft, assets, artboard, stencilBase, fracText = '', workspaceId = null, screenId = '', baseUrl = '/api', onDraft, onSave, onDiscard, onAskAi, onSceneSaved = null, onSceneClose = null }) {
    const source = () => draft.source;
    let selection = draft.line;
    const selectedLines = new Set(selection ? [selection] : []);
    let model;
    let busy = false;
    let scroll = 0;
    let cachedLibrary = null;
    let libraryLoading = false;
    const cleanScreenId = String(screenId || '').trim();
    if (workspaceId && cleanScreenId && typeof globalThis.fetch === 'function') {
        const docUrl = `${baseUrl}/workflows/studio/plan-workspaces/${encodeURIComponent(workspaceId)}/interface-shots/${encodeURIComponent(cleanScreenId)}/scene-document`;
        globalThis.fetch(docUrl, { credentials: 'same-origin' }).then(async (res) => {
            if (!surface.isConnected) return;
            if (!res.ok) {
                const top = surface.querySelector('.plan-design-top');
                if (top && !surface.querySelector('[data-no-saved-pen]')) {
                    const notice = document.createElement('div');
                    notice.className = 'plan-design-no-scene';
                    notice.dataset.noSavedPen = '1';
                    notice.setAttribute('role', 'status');
                    notice.style.cssText = 'padding:8px 12px;background:rgba(245,158,11,0.14);border-bottom:1px solid rgba(245,158,11,0.35);color:#fde68a;font-size:12px';
                    notice.textContent = `No saved Pencil design (${cleanScreenId}.pen) for this page yet. Showing wireframe draft; save a Pencil design before sending to Build.`;
                    top.insertAdjacentElement('afterend', notice);
                }
                return;
            }
            const loaded = await res.json();
            if (!surface.isConnected || !loaded?.scene || !surface.querySelector('.plan-designer')) return;
            const sceneApi = createSceneEditorApi({ baseUrl, workspaceId, screenId: cleanScreenId });
            const tokens = loaded.scene?.document?.design_tokens || {};
            surface.innerHTML = '<div class="plan-pen-inline-host" style="height:100%;min-height:560px;display:flex;flex-direction:column"></div>';
            const hostEl = surface.firstElementChild;
            hostEl.pencil = mountOpenPencilEditor(hostEl, {
                scene: loaded.scene,
                revision: Number(loaded.revision || 1),
                tokens,
                api: sceneApi,
                onSaved: (savedScene, savedRev, savedRes) => {
                    surface.dispatchEvent(new CustomEvent('decisions:scene-revision-changed', {
                        bubbles: true,
                        detail: { workspaceId, screenId: cleanScreenId, revision: savedRev, digest: savedRes?.digest || '' },
                    }));
                    onSceneSaved?.(savedScene, savedRev, savedRes);
                },
                onClose: () => onSceneClose?.(),
            });
        }).catch(() => {});
    }
    surface.innerHTML = `<section class="plan-designer" aria-label="Page designer">
        <div class="plan-design-top">
            <div class="plan-design-template" hidden>
                <span>Inherits <strong data-template-name></strong></span>
                <button type="button" class="header-button" data-template-edit>Edit base template</button>
            </div>
            ${artboardWidthControls({ includeBoth: true })}
            <div class="plan-design-lint-wrap">
                <button type="button" class="plan-lint-badge" data-design-lint aria-expanded="false" title="Inspect stencil lint checks">✓ Clean</button>
                <div class="plan-lint-popover" data-lint-popover hidden role="dialog" aria-label="Stencil lint findings"></div>
            </div>
            <div class="plan-design-save">
                <button type="button" class="header-button" data-design-undo aria-label="Undo" title="Undo (Ctrl+Z)" disabled>Undo</button>
                <button type="button" class="header-button" data-design-redo aria-label="Redo" title="Redo (Ctrl+Shift+Z)" disabled>Redo</button>
                <button type="button" class="header-button" data-design-discard hidden>Discard</button>
                <button type="button" class="header-button primary" data-design-save disabled>Save design</button>
            </div>
        </div>
        <div class="plan-design-workspace">
            <aside class="plan-design-layer" aria-label="Layers">
                <h3>Layers</h3>
                <div class="plan-design-tree" role="tree" aria-label="Page layers"></div>
            </aside>
            <div class="plan-design-board">
                <div class="plan-design-artboard-name"></div>
                <div class="plan-artboard-scroll">
                    <iframe class="plan-artboard-main" title="Design canvas" sandbox="allow-same-origin allow-scripts" referrerpolicy="no-referrer"></iframe>
                    <div class="plan-artboard-phone-pane" aria-label="Live phone preview">
                        <span class="plan-phone-pill">Phone · 390px</span>
                        <iframe class="plan-artboard-phone" title="Live phone preview" sandbox="allow-scripts" referrerpolicy="no-referrer"></iframe>
                    </div>
                </div>
                <div class="plan-preset-popover" data-preset-popover hidden role="dialog" aria-label="Section presets">
                    <div class="plan-preset-head">
                        <strong>Section presets</strong>
                        <small>1-click responsive blocks</small>
                    </div>
                    <div class="plan-preset-grid">
                        ${Object.entries(SECTION_PRESETS).map(([key, p]) => `<button type="button" class="plan-preset-card" data-preset="${key}"><strong>${p.label}</strong><span>${p.desc}</span></button>`).join('')}
                    </div>
                </div>
                <div class="plan-slash-menu" data-slash-menu hidden role="dialog" aria-label="Quick insert">
                    <input type="search" class="plan-slash-input" data-slash-input placeholder="Insert widget, section, or library block…" autocomplete="off" aria-label="Filter insertable items">
                    <div class="plan-slash-list" data-slash-list role="listbox" aria-label="Matching blocks"></div>
                </div>
                <div class="plan-design-palette" role="toolbar" aria-label="Add widgets">
                    <button type="button" class="header-button plan-slash-trigger" data-design-slash aria-expanded="false" title="Quick insert menu (/)"><strong>/</strong><span>Insert</span></button>
                    <button type="button" class="header-button plan-preset-trigger" data-design-presets aria-expanded="false" title="Insert a responsive section block"><strong>+</strong><span>Sections</span></button>
                    <span class="plan-palette-sep" aria-hidden="true"></span>
                    ${Object.keys(WIDGETS).map(type => `<button type="button" class="header-button" data-widget="${type}" draggable="true" aria-label="Add ${PALETTE[type].toLowerCase()}" title="Add ${PALETTE[type].toLowerCase()}"><strong aria-hidden="true">${GLYPHS[type]}</strong><span>${PALETTE[type]}</span></button>`).join('')}
                </div>
            </div>
            <aside class="plan-design-controls" aria-label="Layer inspector">
                <h3>Properties</h3>
                <div class="plan-design-selection"><strong></strong><small></small></div>
                ${onAskAi ? '<button type="button" class="header-button plan-ask-ai-btn" data-design-ask-ai title="Send this selected layer to Plan AI (⌘K)">✦ Ask AI on this layer <kbd>⌘K</kbd></button>' : ''}
                <form class="plan-design-properties">
                    <label>Visible text<input maxlength="160" aria-label="Visible text" autocomplete="off"></label>
                    <button type="submit" class="header-button">Apply text</button>
                </form>
                <form class="plan-design-spec">
                    <h4>Agent instruction &amp; bindings</h4>
                    <label>Change
                        <select name="change" aria-label="Change status">
                            <option value="">Existing (preserve)</option>
                            <option value="add">Add (new)</option>
                            <option value="edit">Edit (changed)</option>
                            <option value="remove">Remove</option>
                        </select>
                    </label>
                    <label>ERD field binding
                        <input name="erd" list="plan-erd-fields" maxlength="120" placeholder="e.g. orders.reference" autocomplete="off" aria-label="ERD field binding">
                        <datalist id="plan-erd-fields"></datalist>
                    </label>
                    <label>UI state
                        <select name="state" aria-label="UI state">
                            <option value="">Default / Populated</option>
                            <option value="empty">Empty</option>
                            <option value="loading">Loading</option>
                            <option value="error">Error</option>
                            <option value="denied">Permission denied</option>
                        </select>
                    </label>
                    <label>Instruction (supports @layer:, @page:, @table:)
                        <textarea name="spec" rows="3" maxlength="600" placeholder="What should the coding agent build or change here?"></textarea>
                    </label>
                    <button type="submit" class="header-button" disabled>Apply instruction</button>
                </form>
                <form class="plan-design-layout">
                    <h4>Auto-Layout &amp; size</h4>
                    <div class="plan-auto-layout" data-v2-only>
                        <div class="plan-al-group" data-al-dir-group>
                            <span class="plan-al-label">Flow</span>
                            <div class="plan-al-seg" role="group" aria-label="Layout direction">
                                <button type="button" data-al-flow="col" title="Stack vertically">Stack</button>
                                <button type="button" data-al-flow="row" title="Arrange horizontally">Row</button>
                                <button type="button" data-al-flow="grid" title="CSS Grid">Grid</button>
                            </div>
                        </div>
                        <div class="plan-al-group" data-al-cols-group hidden>
                            <span class="plan-al-label">Columns</span>
                            <div class="plan-al-seg" role="group" aria-label="Grid columns">
                                <button type="button" data-al-cols="2">2</button>
                                <button type="button" data-al-cols="3">3</button>
                                <button type="button" data-al-cols="4">4</button>
                            </div>
                        </div>
                        <div class="plan-al-group">
                            <span class="plan-al-label">Width</span>
                            <div class="plan-al-seg" role="group" aria-label="Width sizing mode">
                                <button type="button" data-al-width="auto">Auto</button>
                                <button type="button" data-al-width="fill">Fill</button>
                                <button type="button" data-al-width="fixed">Fixed</button>
                            </div>
                        </div>
                    </div>
                    <div class="plan-design-dimensions">
                        ${Object.entries(SPACING).map(([key, [min, max]]) => `<label>${key}<input name="${key}" type="number" min="${min}" max="${max}" step="any" placeholder="Auto"></label>`).join('')}
                        <label data-v2-only>Position
                            <select name="pos" aria-label="Position">
                                <option value="">Normal</option>
                                <option value="sticky">Sticky</option>
                                <option value="fixed">Fixed</option>
                                <option value="abs">Absolute</option>
                            </select>
                        </label>
                        <label data-v2-only>Top<input name="top" type="number" min="-2000" max="20000" step="1" placeholder="Auto"></label>
                        <label data-v2-only>Bottom<input name="bottom" type="number" min="-2000" max="20000" step="1" placeholder="Auto"></label>
                    </div>
                    <button type="submit" class="header-button" disabled>Apply layout</button>
                </form>
                <div class="plan-design-arrange" role="group" aria-label="Arrange layer">
                    <button type="button" class="header-button" data-move="-1" aria-label="Move up" title="Move up">↑</button>
                    <button type="button" class="header-button" data-move="1" aria-label="Move down" title="Move down">↓</button>
                    <button type="button" class="header-button" data-design-dup aria-label="Duplicate layer" title="Duplicate (⌘D)">⧉</button>
                    <button type="button" class="header-button" data-design-wrap="card" aria-label="Wrap in card" title="Wrap in card (⌘G)">▢</button>
                    <button type="button" class="header-button" data-design-wrap-row aria-label="Wrap in row" title="Wrap in row (⇧⌘G)">▥</button>
                    <button type="button" class="header-button" data-design-delete aria-label="Delete widget" title="Delete widget (Delete)">Delete</button>
                </div>
                <div class="plan-design-status" role="status"></div>
            </aside>
        </div>
    </section>`;
    const root = surface.querySelector('.plan-designer');
    const frame = root.querySelector('iframe.plan-artboard-main');
    const phoneFrame = root.querySelector('iframe.plan-artboard-phone');
    const presetBtn = root.querySelector('[data-design-presets]');
    const presetPopover = root.querySelector('[data-preset-popover]');
    const slashBtn = root.querySelector('[data-design-slash]');
    const slashMenu = root.querySelector('[data-slash-menu]');
    const slashInput = root.querySelector('[data-slash-input]');
    const slashList = root.querySelector('[data-slash-list]');
    const askAiBtn = root.querySelector('[data-design-ask-ai]');
    const lintBtn = root.querySelector('[data-design-lint]');
    const lintPopover = root.querySelector('[data-lint-popover]');
    const inheritance = root.querySelector('.plan-design-template');
    const templateName = inheritance.querySelector('[data-template-name]');
    const editTemplate = inheritance.querySelector('button');
    const layers = root.querySelector('[role=tree]');
    const form = root.querySelector('.plan-design-properties');
    const field = form.querySelector('input');
    const applyLabel = form.querySelector('[type=submit]');
    const specForm = root.querySelector('.plan-design-spec');
    const changeSelect = specForm.querySelector('select[name="change"]');
    const erdInput = specForm.querySelector('input[name="erd"]');
    const stateSelect = specForm.querySelector('select[name="state"]');
    const specInput = specForm.querySelector('textarea[name="spec"]');
    const applySpec = specForm.querySelector('button[type="submit"]');
    const layout = root.querySelector('.plan-design-layout');
    const layoutFields = [...layout.querySelectorAll('input, select')];
    const applyLayout = layout.querySelector('button[type="submit"]');
    const alDirGroup = layout.querySelector('[data-al-dir-group]');
    const alColsGroup = layout.querySelector('[data-al-cols-group]');
    const alFlowBtns = [...layout.querySelectorAll('[data-al-flow]')];
    const alColsBtns = [...layout.querySelectorAll('[data-al-cols]')];
    const alWidthBtns = [...layout.querySelectorAll('[data-al-width]')];
    const dupBtn = root.querySelector('[data-design-dup]');
    const wrapBtn = root.querySelector('[data-design-wrap]');
    const wrapRowBtn = root.querySelector('[data-design-wrap-row]');
    const isV2 = () => model?.layers?.values().next().value?.node?.attrs?.layout === 'v2';
    const layoutAttrName = (name) => {
        if (!isV2()) return name;
        return ({ width: 'w', height: 'h', padding: 'pad' })[name] || name;
    };
    const selectionName = root.querySelector('.plan-design-selection strong');
    const selectionType = root.querySelector('.plan-design-selection small');
    const save = root.querySelector('[data-design-save]');
    const discard = root.querySelector('[data-design-discard]');
    const status = root.querySelector('[role=status]');
    const undo = root.querySelector('[data-design-undo]');
    const redo = root.querySelector('[data-design-redo]');
    const remove = root.querySelector('[data-design-delete]');
    draft.undo ||= [];
    draft.redo ||= [];
    const palette = [...root.querySelectorAll('[data-widget]')];
    const movers = [...root.querySelectorAll('[data-move]')];
    const selected = () => model.layers.get(selection);
    const dirty = () => draft.source !== (draft.cleanSource ?? draft.baseSource);

    const selectedNodes = () => [...selectedLines]
        .map(ln => model?.layers?.get(ln))
        .filter(e => e?.parent && !['screen', 'content'].includes(e.node.type));

    function sync(message = '') {
        const entry = selected();
        const node = entry?.node;
        const multiNodes = selectedNodes();
        const multiCount = multiNodes.length;
        layers.querySelectorAll('[role=treeitem]').forEach(row => {
            const ln = Number(row.dataset.line);
            const active = selectedLines.has(ln);
            row.setAttribute('aria-selected', String(active));
            row.tabIndex = ln === selection ? 0 : -1;
        });
        selectionName.textContent = multiCount > 1
            ? `${multiCount} layers selected`
            : (node ? labelOf(node) || node.type : 'No layer selected');
        selectionType.textContent = multiCount > 1 ? 'multi-select' : (node?.type || '');
        layout.hidden = !entry?.parent || multiCount > 1;
        specForm.hidden = !entry?.parent || multiCount > 1;
        const v2 = isV2();
        const isContainer = Boolean(node && CONTAINERS.has(node.type));
        for (const el of layout.querySelectorAll('[data-v2-only]')) el.hidden = !v2;
        if (v2 && node && entry?.parent) {
            const curFlow = node.attrs.flow || (node.type === 'row' ? 'row' : node.type === 'grid' ? 'grid' : 'col');
            if (alDirGroup) alDirGroup.hidden = !isContainer;
            if (alColsGroup) alColsGroup.hidden = !isContainer || curFlow !== 'grid';
            alFlowBtns.forEach(b => { b.setAttribute('aria-pressed', String(b.dataset.alFlow === curFlow)); b.disabled = busy || !model.valid; });
            const curCols = String(node.attrs.columns || '');
            alColsBtns.forEach(b => { b.setAttribute('aria-pressed', String(b.dataset.alCols === curCols)); b.disabled = busy || !model.valid; });
            const rawW = String(node.attrs.w || '');
            const wMode = !rawW ? 'auto' : (rawW === 'fill' ? 'fill' : 'fixed');
            alWidthBtns.forEach(b => { b.setAttribute('aria-pressed', String(b.dataset.alWidth === wMode)); b.disabled = busy || !model.valid; });
        }
        for (const input of layoutFields) {
            const attrKey = layoutAttrName(input.name);
            const rawVal = node?.attrs[attrKey] ?? '';
            input.value = (input.type === 'number' && !/^-?\d+(?:\.\d+)?$/.test(String(rawVal))) ? '' : rawVal;
            input.disabled = busy || !model.valid || !entry?.parent || (input.name === 'gap' && !CONTAINERS.has(node.type));
            if (input.name === 'gap') input.parentElement.hidden = input.disabled;
        }
        applyLayout.disabled = true;
        changeSelect.value = node?.attrs.change || '';
        changeSelect.disabled = busy || !model.valid || !entry?.parent;
        if (erdInput) {
            erdInput.value = node?.attrs.erd || '';
            erdInput.disabled = busy || !model.valid || !entry?.parent;
        }
        if (stateSelect) {
            stateSelect.value = node?.attrs.state || '';
            stateSelect.disabled = busy || !model.valid || !entry?.parent;
        }
        specInput.value = node?.attrs.spec || '';
        specInput.disabled = busy || !model.valid || !entry?.parent;
        applySpec.disabled = true;
        const siblings = entry?.parent?.children || [];
        const position = siblings.indexOf(node);
        field.value = node ? labelOf(node) : '';
        field.disabled = busy || !model.valid || !entry?.parent || node?.type === 'content' || multiCount > 1;
        applyLabel.disabled = true;
        movers[0].disabled = busy || !model.valid || position <= 0 || node?.type === 'content' || multiCount > 1;
        movers[1].disabled = busy || !model.valid || position < 0 || position >= siblings.length - 1 || node?.type === 'content' || multiCount > 1;
        palette.forEach(button => {
            button.disabled = busy || !model.valid;
            button.draggable = !button.disabled;
        });
        save.disabled = busy || !dirty() || !model.valid;
        undo.disabled = busy || !draft.undo.length;
        redo.disabled = busy || !draft.redo.length;
        remove.disabled = busy || !model.valid || !entry?.parent || ['screen', 'content'].includes(node?.type);
        remove.textContent = multiCount > 1 ? `Delete (${multiCount})` : 'Delete';
        if (dupBtn) dupBtn.disabled = remove.disabled || multiCount > 1;
        if (wrapBtn) wrapBtn.disabled = remove.disabled;
        if (wrapRowBtn) wrapRowBtn.disabled = remove.disabled;
        if (askAiBtn) askAiBtn.disabled = busy || !model.valid || !node;
        if (presetBtn) presetBtn.disabled = busy || !model.valid;
        if (slashBtn) slashBtn.disabled = busy || !model.valid;
        discard.hidden = !dirty();
        discard.disabled = busy;
        editTemplate.disabled = busy;
        status.textContent = message || (dirty() ? 'Unsaved changes' : model.valid ? '' : 'Open the page source to fix the stencil before editing.');
        highlight(frame.contentDocument);
    }

    function renderFloatingToolbar(doc, element, entry) {
        doc?.querySelector('.design-float-toolbar')?.remove();
        if (!doc || !element || busy || !model.valid || !entry?.parent) return;
        const multi = selectedNodes();
        const node = entry.node;
        if (['screen', 'content'].includes(node.type) && multi.length <= 1) return;

        const bar = doc.createElement('div');
        bar.className = 'design-float-toolbar';
        bar.setAttribute('role', 'toolbar');
        bar.setAttribute('aria-label', 'Layer actions');
        if (multi.length > 1) {
            bar.innerHTML = `<span class="dft-count">${multi.length} layers</span>
                <button type="button" data-ft="wrap-row" title="Wrap selected in Row">Row</button>
                <button type="button" data-ft="wrap-card" title="Wrap selected in Card">Card</button>
                <button type="button" class="dft-danger" data-ft="delete" title="Delete selected">Delete</button>`;
        } else {
            const v2 = isV2();
            const isContainer = CONTAINERS.has(node.type);
            const curFlow = node.attrs.flow || (node.type === 'row' ? 'row' : node.type === 'grid' ? 'grid' : 'col');
            const curGap = String(node.attrs.gap ?? '');
            const wMode = !node.attrs.w ? 'auto' : (node.attrs.w === 'fill' ? 'fill' : 'fixed');
            const curVariant = node.attrs.variant || (node.attrs.primary === 'true' ? 'primary' : 'default');
            const curFill = node.attrs.fill || '';
            const curChange = node.attrs.change || '';
            const nextChangeLabel = curChange === 'add' ? 'Add' : curChange === 'edit' ? 'Edit' : 'Base';
            bar.innerHTML = `
                ${v2 && isContainer ? `<span class="dft-group" aria-label="Flow">
                    <button type="button" data-ft="flow:col" aria-pressed="${curFlow === 'col'}" title="Stack vertically">Col</button>
                    <button type="button" data-ft="flow:row" aria-pressed="${curFlow === 'row'}" title="Arrange horizontally">Row</button>
                    <button type="button" data-ft="flow:grid" aria-pressed="${curFlow === 'grid'}" title="Grid">Grid</button>
                </span><i class="dft-sep"></i><span class="dft-group" aria-label="Spacing gap">
                    <button type="button" data-ft="gap:0" aria-pressed="${curGap === '0'}" title="Gap 0px">0</button>
                    <button type="button" data-ft="gap:8" aria-pressed="${curGap === '8'}" title="Gap 8px">8</button>
                    <button type="button" data-ft="gap:16" aria-pressed="${curGap === '16'}" title="Gap 16px">16</button>
                    <button type="button" data-ft="gap:24" aria-pressed="${curGap === '24'}" title="Gap 24px">24</button>
                </span><i class="dft-sep"></i>` : ''}
                ${node.type === 'button' ? `<span class="dft-group" aria-label="Button variant">
                    <button type="button" data-ft="variant:primary" aria-pressed="${curVariant === 'primary'}" title="Primary accent button">Primary</button>
                    <button type="button" data-ft="variant:secondary" aria-pressed="${curVariant === 'secondary'}" title="Secondary button">Sec</button>
                    <button type="button" data-ft="variant:default" aria-pressed="${curVariant === 'default'}" title="Default button">Def</button>
                </span><i class="dft-sep"></i>` : ''}
                ${v2 && ['card', 'section', 'box'].includes(node.type) ? `<span class="dft-group" aria-label="Surface fill">
                    <button type="button" data-ft="fill:white" aria-pressed="${curFill === 'white'}" title="White surface">White</button>
                    <button type="button" data-ft="fill:light" aria-pressed="${curFill === 'light'}" title="Light surface">Light</button>
                </span><i class="dft-sep"></i>` : ''}
                ${v2 ? `<span class="dft-group">
                    <button type="button" data-ft="w:auto" aria-pressed="${wMode === 'auto'}" title="Auto width">Auto</button>
                    <button type="button" data-ft="w:fill" aria-pressed="${wMode === 'fill'}" title="Fill container">Fill</button>
                </span><i class="dft-sep"></i>` : ''}
                <button type="button" data-ft="cycle-change" data-change="${curChange}" title="Cycle agent change status">${nextChangeLabel}</button>
                <button type="button" data-ft="dup" title="Duplicate (⌘D)">Dup</button>
                <button type="button" data-ft="wrap-card" title="Wrap in Card (⌘G)">Wrap</button>
                ${onAskAi ? `<button type="button" class="dft-ai" data-ft="ai" title="Ask AI on this layer (⌘K)">✦ AI</button>` : ''}
                <button type="button" class="dft-danger" data-ft="delete" title="Delete">×</button>`;
        }

        const stop = (e) => { e.stopPropagation(); };
        bar.addEventListener('pointerdown', stop);
        bar.addEventListener('dblclick', stop);
        bar.addEventListener('click', (e) => {
            e.preventDefault();
            e.stopPropagation();
            const btn = e.target.closest('[data-ft]');
            if (!btn) return;
            const action = btn.dataset.ft;
            if (action === 'delete') removeSelected();
            else if (action === 'dup') duplicateSelected();
            else if (action === 'wrap-card') wrapSelected('card');
            else if (action === 'wrap-row') wrapSelected('row');
            else if (action === 'ai') askAiOnSelected();
            else if (action === 'cycle-change') {
                const cycle = ['', 'add', 'edit'];
                const next = cycle[(cycle.indexOf(node.attrs.change || '') + 1) % cycle.length];
                change(editWidgetLayout(source(), node, { change: next }));
            } else if (action.startsWith('flow:')) {
                const flow = action.slice(5);
                const patch = { flow };
                if (flow === 'grid' && !node.attrs.columns) patch.columns = '3';
                if (flow !== 'grid' && node.attrs.columns) patch.columns = '';
                change(editWidgetLayout(source(), node, patch));
            } else if (action.startsWith('w:')) {
                const mode = action.slice(2);
                change(editWidgetLayout(source(), node, { w: mode === 'fill' ? 'fill' : '' }));
            } else if (action.startsWith('gap:')) {
                const gap = action.slice(4);
                change(editWidgetLayout(source(), node, { gap: String(node.attrs.gap ?? '') === gap ? '' : gap }));
            } else if (action.startsWith('variant:')) {
                const variant = action.slice(8);
                change(editWidgetLayout(source(), node, { variant: variant === 'default' ? '' : variant, primary: '' }));
            } else if (action.startsWith('fill:')) {
                const fill = action.slice(5);
                change(editWidgetLayout(source(), node, { fill: node.attrs.fill === fill ? '' : fill }));
            }
        });

        bar.style.left = '8px';
        doc.body.append(bar);
        const rect = element.getBoundingClientRect();
        const scrollLeft = doc.scrollingElement.scrollLeft || 0;
        const scrollTop = doc.scrollingElement.scrollTop || 0;
        const bw = bar.offsetWidth || 240;
        const bh = bar.offsetHeight || 30;
        const docW = doc.documentElement.clientWidth || 1000;
        const left = Math.max(8, Math.min(rect.left + scrollLeft, docW - bw - 8));
        const top = rect.top > bh + 12 ? (rect.top + scrollTop - bh - 6) : (rect.bottom + scrollTop + 6);
        bar.style.left = `${Math.round(left)}px`;
        bar.style.top = `${Math.round(Math.max(4, top))}px`;
    }

    function highlight(doc, reveal = false) {
        doc?.querySelectorAll('.design-selected').forEach(el => el.classList.remove('design-selected'));
        doc?.querySelectorAll('.design-selection-controls').forEach(el => el.remove());
        doc?.querySelector('.design-float-toolbar')?.remove();
        for (const ln of selectedLines) {
            doc?.querySelector(`.node[data-line="${ln}"]`)?.classList.add('design-selected');
        }
        const element = doc?.querySelector(`.node[data-line="${selection}"]`);
        if (!element) return;
        element.classList.add('design-selected');
        if (!busy && model.valid && selected()?.parent && selectedLines.size <= 1) {
            const handles = doc.createElement('span');
            handles.className = 'design-selection-controls';
            handles.setAttribute('aria-hidden', 'true');
            handles.innerHTML = '<i></i><i></i><i></i><i data-design-resize="e" title="Resize width"></i><i data-design-resize="s" title="Resize height"></i><i data-design-resize="se" title="Resize width &amp; height"></i>';
            element.append(handles);
        }
        renderFloatingToolbar(doc, element, selected());
        if (!reveal) return;
        const { top, bottom } = element.getBoundingClientRect();
        const frameHeight = doc.documentElement.clientHeight;
        if (top < 0) doc.scrollingElement.scrollTop += top - 8;
        else if (bottom > frameHeight) doc.scrollingElement.scrollTop += Math.min(top, bottom - frameHeight + 8);
    }

    function render() {
        const restoreLayerFocus = layers.contains(document.activeElement);
        model = designPage(source(), pageIndex);
        inheritance.hidden = !model.template && !stencilBase;
        templateName.textContent = model.template?.label || stencilBase?.name || '';
        editTemplate.hidden = !model.template;
        if (!model.layers.has(selection)) selection = model.root?.line ?? 0;
        for (const ln of [...selectedLines]) if (!model.layers.has(ln)) selectedLines.delete(ln);
        if (!selectedLines.size && selection) selectedLines.add(selection);
        layers.replaceChildren(...Array.from(model.layers, ([line, { node, depth }]) => {
            const option = document.createElement('button');
            option.type = 'button';
            option.setAttribute('role', 'treeitem');
            option.setAttribute('aria-level', String(depth + 1));
            option.dataset.line = line;
            option.dataset.container = CONTAINERS.has(node.type) ? '1' : '0';
            option.draggable = depth > 0 && !['screen', 'content'].includes(node.type);
            option.style.setProperty('--layer-depth', Math.min(depth, 7));
            const title = labelOf(node) || PALETTE[node.type] || node.type;
            option.title = title;
            const glyph = document.createElement('i');
            glyph.setAttribute('aria-hidden', 'true');
            glyph.textContent = GLYPHS[node.type] || (CONTAINERS.has(node.type) ? '□' : '·');
            const name = document.createElement('span');
            name.textContent = title;
            option.append(glyph, name);
            return option;
        }));
        const screen = model.layers.values().next().value?.node;
        root.querySelector('.plan-design-artboard-name').textContent = labelOf(screen || { attrs: {} }) || item.title;
        setLayoutArtboard(frame.parentElement, screen);
        if (lintBtn && lintPopover) {
            const findings = lintStencilPage(model, fracText);
            const warnCount = findings.filter(f => f.severity === 'warning').length;
            lintBtn.dataset.state = warnCount > 0 ? 'warn' : (findings.length > 0 ? 'info' : 'ok');
            lintBtn.textContent = warnCount > 0 ? `⚠ ${warnCount} lint` : (findings.length > 0 ? `ℹ ${findings.length} note` : '✓ Clean');
            lintPopover.innerHTML = findings.length
                ? `<div class="plan-lint-head"><strong>Stencil checks (${findings.length})</strong><small>Click to jump</small></div><div class="plan-lint-list">${findings.map(f => `<button type="button" class="plan-lint-item" data-lint-line="${f.line}" data-sev="${f.severity}"><em>${f.code}</em><span>${f.message}</span></button>`).join('')}</div>`
                : '<div class="plan-lint-empty">No layout, breakpoint, or label issues found on this page.</div>';
            lintPopover.querySelectorAll('[data-lint-line]').forEach(btn => {
                btn.onclick = () => {
                    const targetLine = Number(btn.dataset.lintLine);
                    lintPopover.hidden = true;
                    lintBtn.setAttribute('aria-expanded', 'false');
                    if (targetLine && model.layers.has(targetLine)) {
                        choose(targetLine);
                        highlight(frame.contentDocument, true);
                    }
                };
            });
        }
        sync();
        if (restoreLayerFocus) layers.querySelector('[aria-selected="true"]')?.focus({ preventScroll: true });
        // WebKit needs scripting enabled for the host's artboard event handlers.
        // This renderer emits validated markup with script-src 'none' in Design.
        const rawHtml = renderWireframe(source(), item.title, model.id, assets, { stencilBase }).html;
        const cleanedHtml = rawHtml.replace(/<(p|div|span)[^>]*>\s*Route\s+\/[^<]*-\s*group\s+[^<]*<\/\1>/gi, '');
        const themeStyle = `<style data-vp-base-theme>
            body { font-family: Inter, -apple-system, BlinkMacSystemFont, sans-serif; color: #0f172a; background: #f8fafc; -webkit-font-smoothing: antialiased; }
            input, select, textarea { border-radius: 8px !important; border: 1px solid #cbd5e1 !important; padding: 8px 12px !important; font-size: 14px !important; background: #ffffff !important; }
            button, [role="button"] { border-radius: 8px !important; font-weight: 600 !important; font-size: 14px !important; }
            form, section, .card { border-radius: 12px !important; }
        </style>`;
        const finalDoc = cleanedHtml.includes('</head>') ? cleanedHtml.replace('</head>', `${themeStyle}</head>`) : `${themeStyle}${cleanedHtml}`;
        frame.srcdoc = finalDoc;
        if (phoneFrame) phoneFrame.srcdoc = finalDoc;
    }

    editTemplate.onclick = () => {
        if (!model.template) return;
        const stencil = source();
        const { drawer } = openSourceDrawer({
            title: `Edit base template · ${model.template.label}`, text: stencil, opener: editTemplate,
            onApply: (nextSource) => {
                const next = designPage(nextSource, pageIndex);
                if (!next.valid || next.id !== model.id) throw new Error('Keep this page in the stencil and fix any invalid DSL before applying.');
                change({ source: nextSource, line: next.root.line });
            },
        });
        const box = drawer.querySelector('textarea');
        const before = box.value.split('\n').slice(0, model.template.line - 1).join('\n');
        const start = before ? before.length + 1 : 0;
        box.focus();
        box.setSelectionRange(start, box.value.indexOf('\n', start) < 0 ? box.value.length : box.value.indexOf('\n', start));
    };

    function change(edit) {
        if (busy || !edit || edit.source === source()) return;
        if (!designPage(edit.source, pageIndex).valid) {
            sync('That change would make the stencil invalid.');
            return;
        }
        draft.undo.push({ source: draft.source, line: selection });
        if (draft.undo.length > 100) draft.undo.shift();
        draft.redo.length = 0;
        apply(edit);
    }

    function apply(edit) {
        scroll = frame.contentDocument?.scrollingElement?.scrollTop || 0;
        selection = edit.line;
        selectedLines.clear();
        if (selection) selectedLines.add(selection);
        draft.source = edit.source;
        draft.line = selection;
        onDraft(draft);
        render();
    }

    function step(from, to) {
        if (busy || !from.length) return;
        to.push({ source: draft.source, line: selection });
        apply(from.pop());
    }
    const removeSelected = () => {
        const multi = selectedNodes();
        if (remove.disabled) return;
        if (multi.length > 1) {
            change(removeWidgets(source(), multi.map(e => e.node), multi[0].parent));
            return;
        }
        const entry = selected();
        if (entry) change(removeWidget(source(), entry.node, entry.parent));
    };
    const duplicateSelected = () => {
        const entry = selected();
        if (dupBtn && !dupBtn.disabled && entry) change(duplicateWidget(source(), entry.node, entry.parent));
    };
    const wrapSelected = (wrapper = 'card') => {
        const multi = selectedNodes();
        if (wrapBtn?.disabled) return;
        if (multi.length > 1) {
            change(wrapWidgets(source(), multi.map(e => e.node), multi[0].parent, wrapper));
            return;
        }
        const entry = selected();
        if (entry) change(wrapWidget(source(), entry.node, entry.parent, wrapper));
    };
    const askAiOnSelected = () => {
        if (!onAskAi || busy) return;
        const entry = selected();
        const node = entry?.node;
        if (!node) return;
        const screen = model.layers.values().next().value?.node;
        const subtree = extractNodeSubtree(source(), node);
        onAskAi({
            node,
            subtree,
            pageLabel: labelOf(screen || { attrs: {} }) || item.title,
            route: screen?.attrs?.route || '',
        });
    };
    function buildInsertEntries() {
        const base = [
            ...Object.keys(WIDGETS).map(key => ({
                id: `widget:${key}`,
                kind: 'widget',
                label: PALETTE[key] || key,
                desc: `Widget · ${key}`,
                widgetKey: key,
                tags: ['widget', key],
            })),
            ...Object.entries(SECTION_PRESETS).map(([key, preset]) => ({
                id: `preset:${key}`,
                kind: 'preset',
                label: preset.label,
                desc: preset.desc,
                presetKey: key,
                tags: ['section', 'preset', key],
            })),
        ];
        if (Array.isArray(cachedLibrary)) {
            for (const item of cachedLibrary) {
                if (!item?.wire) continue;
                base.push({
                    id: `lib:${item.name}`,
                    kind: 'library',
                    label: item.title || item.name,
                    desc: item.description || `${item.kind || 'library'} block`,
                    wire: item.wire,
                    tags: Array.isArray(item.tags) ? item.tags : [],
                });
            }
        }
        return base;
    }

    let slashActiveIdx = 0;
    let slashCurrentEntries = [];
    function renderSlashList(query = '') {
        if (!slashList) return;
        slashCurrentEntries = rankInsertEntries(query, buildInsertEntries()).slice(0, 24);
        if (slashActiveIdx >= slashCurrentEntries.length) slashActiveIdx = 0;
        if (!slashCurrentEntries.length) {
            slashList.innerHTML = '<div class="plan-slash-empty">No matching blocks.</div>';
            return;
        }
        slashList.innerHTML = slashCurrentEntries.map((entry, idx) => `
            <button type="button" class="plan-slash-item${idx === slashActiveIdx ? ' active' : ''}" role="option" aria-selected="${idx === slashActiveIdx}" data-slash-idx="${idx}">
                <span class="plan-slash-thumb" aria-hidden="true">${renderMiniBlockThumb(entry)}</span>
                <span class="plan-slash-copy"><strong>${esc(entry.label)}</strong><small>${esc(entry.desc || '')}</small></span>
                <span class="plan-slash-kind">${esc(entry.kind)}</span>
            </button>`).join('');
        slashList.querySelectorAll('[data-slash-idx]').forEach(btn => {
            btn.onclick = () => insertSlashEntry(slashCurrentEntries[Number(btn.dataset.slashIdx)]);
        });
    }
    function closeSlashMenu() {
        if (!slashMenu || slashMenu.hidden) return;
        slashMenu.hidden = true;
        slashBtn?.setAttribute('aria-expanded', 'false');
    }
    function insertSlashEntry(entry) {
        if (!entry || busy || !model.valid) return;
        const targetLayout = insertionLayout(model, selection);
        closeSlashMenu();
        if (entry.kind === 'widget') change(addWidget(source(), targetLayout, entry.widgetKey));
        else if (entry.kind === 'preset') change(addSectionPreset(source(), targetLayout, entry.presetKey));
        else if (entry.kind === 'library') change(insertLibraryWire(source(), targetLayout, entry.wire));
    }
    async function openSlashMenu() {
        if (!slashMenu || busy || !model.valid) return;
        slashMenu.hidden = false;
        slashBtn?.setAttribute('aria-expanded', 'true');
        slashActiveIdx = 0;
        if (slashInput) { slashInput.value = ''; slashInput.focus(); }
        renderSlashList('');
        if (workspaceId && cachedLibrary === null && !libraryLoading) {
            libraryLoading = true;
            try {
                const res = await loadLibrary(baseUrl, workspaceId, 'page');
                cachedLibrary = res.entries || [];
            } catch {
                cachedLibrary = [];
            } finally {
                libraryLoading = false;
                if (!slashMenu.hidden) renderSlashList(slashInput?.value || '');
            }
        }
    }

    // Keyboard: Ctrl/Cmd+Z undo, Ctrl/Cmd+Shift+Z or Ctrl+Y redo, Cmd+D duplicate, Cmd+G wrap, Cmd+K Ask AI, / quick-insert, Delete/Backspace removes.
    function shortcut(event) {
        const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(event.target?.tagName || '') || event.target?.isContentEditable;
        const mod = event.metaKey || event.ctrlKey;
        const key = event.key.toLowerCase();
        if (event.key === '/' && !typing && !mod && slashMenu) { event.preventDefault(); openSlashMenu(); return; }
        if (mod && key === 'z' && !typing) { event.preventDefault(); step(event.shiftKey ? draft.redo : draft.undo, event.shiftKey ? draft.undo : draft.redo); }
        else if (mod && key === 'y' && !typing) { event.preventDefault(); step(draft.redo, draft.undo); }
        else if (mod && key === 'd' && !typing) { event.preventDefault(); duplicateSelected(); }
        else if (mod && key === 'g' && !typing) { event.preventDefault(); wrapSelected(event.shiftKey ? 'row' : 'card'); }
        else if (mod && key === 'k' && onAskAi) { event.preventDefault(); askAiOnSelected(); }
        else if (event.key === 'Escape' && slashMenu && !slashMenu.hidden) { event.preventDefault(); closeSlashMenu(); }
        else if (event.key === 'Escape' && presetPopover && !presetPopover.hidden) { event.preventDefault(); presetPopover.hidden = true; presetBtn?.setAttribute('aria-expanded', 'false'); }
        else if ((event.key === 'Delete' || event.key === 'Backspace') && !typing && !mod) { event.preventDefault(); removeSelected(); }
    }
    root.addEventListener('keydown', shortcut);

    function choose(line, additive = false) {
        const entry = model?.layers?.get(line);
        const curEntry = model?.layers?.get(selection);
        if (additive && entry?.parent && curEntry?.parent && entry.parent === curEntry.parent && !['screen', 'content'].includes(entry.node.type)) {
            if (selectedLines.has(line) && selectedLines.size > 1) {
                selectedLines.delete(line);
                if (selection === line) selection = [...selectedLines][0];
            } else {
                selectedLines.add(line);
                selection = line;
            }
        } else {
            selectedLines.clear();
            if (line) selectedLines.add(line);
            selection = line;
        }
        draft.line = selection;
        sync();
    }

    frame.addEventListener('load', () => {
        const doc = frame.contentDocument;
        if (!doc || doc.URL !== 'about:srcdoc') return;
        const style = doc.createElement('style');
        style.textContent = `.node[data-design-layer]{cursor:grab;user-select:none}
            .node[data-design-layer]:hover{outline:1px dashed #4774d0;outline-offset:2px}
            .node.design-selected,.node[data-design-layer].design-selected{outline:1px solid #2866e9;outline-offset:-1px}
            .design-selection-controls{position:absolute;inset:0;z-index:9;pointer-events:none}
            .design-selection-controls i{position:absolute;width:8px;height:8px;border:1px solid #2866e9;background:white}
            .design-selection-controls i:nth-child(1){top:1px;left:1px}
            .design-selection-controls i:nth-child(2){top:1px;right:1px}
            .design-selection-controls i:nth-child(3){bottom:1px;left:1px}
            .design-selection-controls i[data-design-resize="e"]{top:50%;right:-4px;margin-top:-7px;height:14px;width:7px;border-radius:3px;pointer-events:auto;cursor:ew-resize;touch-action:none}
            .design-selection-controls i[data-design-resize="s"]{bottom:-4px;left:50%;margin-left:-7px;width:14px;height:7px;border-radius:3px;pointer-events:auto;cursor:ns-resize;touch-action:none}
            .design-selection-controls i[data-design-resize="se"]{bottom:-3px;right:-3px;width:9px;height:9px;border-radius:2px;pointer-events:auto;cursor:nwse-resize;touch-action:none}
            .design-resize-badge{position:absolute;z-index:10000;padding:2px 6px;border-radius:5px;background:#1b2140;color:#ececf1;border:1px solid rgba(255,255,255,.18);font:600 11px/1.3 ui-monospace,Menlo,monospace;pointer-events:none;white-space:nowrap;box-shadow:0 4px 12px rgba(0,0,0,.28)}
            .design-float-toolbar{position:absolute;z-index:9998;display:inline-flex;flex-wrap:wrap;align-items:center;gap:3px;max-width:calc(100% - 16px);box-sizing:border-box;padding:4px 5px;border-radius:8px;background:#1b2140;color:#ececf1;border:1px solid rgba(255,255,255,.18);box-shadow:0 8px 22px rgba(13,22,66,.32);font:500 11px/1 Inter,system-ui,sans-serif;user-select:none}
            .design-float-toolbar .dft-group{display:inline-flex;gap:2px}
            .design-float-toolbar .dft-sep{width:1px;height:14px;background:rgba(255,255,255,.14);margin:0 2px;display:inline-block}
            .design-float-toolbar .dft-count{padding:0 5px;color:#a5acc5;font-weight:600}
            .design-float-toolbar button{appearance:none;border:1px solid transparent;background:transparent;color:#ececf1;border-radius:5px;padding:4px 6px;font:600 11px/1 Inter,system-ui,sans-serif;cursor:pointer;white-space:nowrap}
            .design-float-toolbar button:hover{background:rgba(255,255,255,.10)}
            .design-float-toolbar button[aria-pressed="true"],.design-float-toolbar button[data-change="add"],.design-float-toolbar button[data-change="edit"]{background:rgba(249,115,22,.18);border-color:rgba(249,115,22,.45);color:#fb923c}
            .design-float-toolbar button.dft-ai{color:#fb923c}
            .design-float-toolbar button.dft-danger:hover{background:rgba(239,68,68,.2);color:#fca5a5}
            .node[data-design-layer].design-target{outline:2px dashed #315fc0;outline-offset:3px}
            .node[data-design-empty]{outline:1px dashed #8298c9}
            .node.design-insert-before{box-shadow:0 -3px 0 #315fc0}
            .node.design-insert-after{box-shadow:0 3px 0 #315fc0}
            .row > .node.design-insert-before, .node.design-row-child.design-insert-before{box-shadow:-3px 0 0 #315fc0}
            .row > .node.design-insert-after, .node.design-row-child.design-insert-after{box-shadow:3px 0 0 #315fc0}
            .design-inline-editor{position:absolute;z-index:9999;box-sizing:border-box;padding:3px 8px;border:2px solid #2563eb;border-radius:6px;background:#ffffff;color:#0f172a;font:600 14px/1.3 Inter,system-ui,sans-serif;box-shadow:0 6px 20px rgba(15,23,42,.22);outline:none}`;
        doc.head.append(style);
        doc.defaultView?.addEventListener('resize', () => highlight(doc));
        doc.scrollingElement.scrollTop = scroll;
        doc.querySelectorAll('a, button, input, select, textarea').forEach(control => { control.tabIndex = -1; });
        function lineAt(event) {
            const target = event.target.closest?.('[data-design-layer]');
            return Number(target?.dataset.line);
        }
        for (const element of doc.querySelectorAll('.node[data-line]')) {
            const entry = model.layers.get(Number(element.dataset.line));
            if (!entry) continue;
            element.dataset.designLayer = '';
            if (['row', 'stack'].includes(entry.node.type) && !entry.node.children.length) element.dataset.designEmpty = '';
        }
        let pointerStart = null;
        let moving = false;
        let ignoreClick = false;
        let resize = null;
        const clearTarget = () => doc.querySelectorAll('.design-target, .design-insert-before, .design-insert-after')
            .forEach(node => node.classList.remove('design-target', 'design-insert-before', 'design-insert-after', 'design-row-child'));
        // Where a drop lands: the layout under the pointer and the child index the pointer is before,
        // so widgets go where they are dropped instead of always at the end.
        function dropPoint(event) {
            const layout = insertionLayout(model, lineAt(event));
            if (!layout) return { layout: null, index: 0 };
            const horizontal = layout.type === 'row';
            const children = layout.children.filter(child => child.type !== 'content');
            let index = layout.children.length;
            for (const child of children) {
                const box = doc.querySelector(`.node[data-line="${child.line}"]`)?.getBoundingClientRect();
                if (!box) continue;
                const middle = horizontal ? box.left + box.width / 2 : box.top + box.height / 2;
                if ((horizontal ? event.clientX : event.clientY) < middle) { index = layout.children.indexOf(child); break; }
            }
            return { layout, index, horizontal };
        }
        function markTarget(event) {
            clearTarget();
            const { layout, index, horizontal } = dropPoint(event);
            doc.querySelector(`.node[data-line="${layout?.line}"]`)?.classList.add('design-target');
            const before = layout?.children[index];
            const marker = before || layout?.children.at(-1);
            const element = marker && doc.querySelector(`.node[data-line="${marker.line}"]`);
            if (!element) return;
            element.classList.add(before ? 'design-insert-before' : 'design-insert-after');
            if (horizontal) element.classList.add('design-row-child');
        }
        doc.addEventListener('click', event => {
            if (event.target?.classList?.contains('design-inline-editor')) return;
            if (event.target?.closest?.('.design-float-toolbar')) return;
            event.preventDefault();
            if (ignoreClick) { ignoreClick = false; return; }
            const line = lineAt(event);
            if (!busy && line) choose(line, Boolean(event.shiftKey || event.metaKey || event.ctrlKey));
        });
        doc.addEventListener('dblclick', event => {
            if (busy || event.target?.classList?.contains('design-inline-editor')) return;
            const line = lineAt(event);
            const entry = model.layers.get(line);
            if (!entry?.parent || ['screen', 'content'].includes(entry.node.type)) return;
            event.preventDefault();
            event.stopPropagation();
            choose(line);
            doc.querySelector('.design-inline-editor')?.remove();
            const targetEl = doc.querySelector(`.node[data-line="${line}"]`);
            if (!targetEl) return;
            const rect = targetEl.getBoundingClientRect();
            const editor = doc.createElement('input');
            editor.type = 'text';
            editor.className = 'design-inline-editor';
            editor.value = labelOf(entry.node);
            editor.maxLength = 160;
            editor.style.left = `${Math.max(4, rect.left + doc.scrollingElement.scrollLeft)}px`;
            editor.style.top = `${Math.max(4, rect.top + doc.scrollingElement.scrollTop)}px`;
            editor.style.width = `${Math.max(140, Math.min(480, rect.width + 20))}px`;
            editor.style.minHeight = `${Math.max(28, Math.min(48, rect.height))}px`;
            let done = false;
            const commit = (saveIt) => {
                if (done) return;
                done = true;
                const val = editor.value.trim();
                editor.remove();
                if (saveIt && val && val !== labelOf(entry.node)) {
                    change(editWidgetLabel(source(), entry.node, val));
                }
            };
            editor.addEventListener('keydown', (ke) => {
                ke.stopPropagation();
                if (ke.key === 'Enter') { ke.preventDefault(); commit(true); }
                else if (ke.key === 'Escape') { ke.preventDefault(); commit(false); }
            });
            editor.addEventListener('blur', () => commit(true));
            doc.body.append(editor);
            editor.focus();
            editor.select();
        });
        doc.addEventListener('pointerdown', event => {
            ignoreClick = false;
            if (event.target?.closest?.('.design-float-toolbar')) return;
            const entry = model.layers.get(lineAt(event));
            const handle = event.target.closest?.('[data-design-resize]');
            if (handle && !busy && event.button === 0 && entry?.parent) {
                event.preventDefault();
                handle.setPointerCapture(event.pointerId);
                const element = handle.closest('.node');
                const rect = element.getBoundingClientRect();
                const dir = handle.dataset.designResize || 'e';
                const badge = doc.createElement('div');
                badge.className = 'design-resize-badge';
                doc.body.append(badge);
                resize = { node: entry.node, x: event.clientX, y: event.clientY, width: rect.width, height: rect.height, dir, handle, element, badge };
                return;
            }
            if (busy || event.pointerType === 'touch' || event.button !== 0 || !entry?.parent || entry.node.type === 'content') return;
            event.preventDefault();
            pointerStart = { node: entry.node, x: event.clientX, y: event.clientY };
        });
        doc.addEventListener('pointermove', event => {
            if (resize) {
                const snap8 = (val) => (event.altKey ? Math.round(val) : Math.round(val / 8) * 8);
                const [minW, maxW] = SPACING.width;
                const [minH, maxH] = SPACING.height;
                const nextW = resize.dir.includes('e')
                    ? Math.max(minW, Math.min(maxW, snap8(resize.width + event.clientX - resize.x)))
                    : Math.round(resize.width);
                const nextH = resize.dir.includes('s')
                    ? Math.max(24, Math.min(maxH, snap8(resize.height + event.clientY - resize.y)))
                    : Math.round(resize.height);
                resize.nextW = nextW;
                resize.nextH = nextH;
                if (resize.dir.includes('e')) resize.handle.parentElement.style.right = `${Math.round(resize.width - nextW)}px`;
                if (resize.dir.includes('s')) resize.handle.parentElement.style.bottom = `${Math.round(resize.height - nextH)}px`;
                if (resize.badge) {
                    const r = resize.element.getBoundingClientRect();
                    resize.badge.textContent = `${nextW} × ${nextH}`;
                    resize.badge.style.left = `${Math.round(r.left + (doc.scrollingElement.scrollLeft || 0) + nextW + 8)}px`;
                    resize.badge.style.top = `${Math.round(r.top + (doc.scrollingElement.scrollTop || 0) + nextH - 12)}px`;
                }
                return;
            }
            if (!pointerStart || !(event.buttons & 1)) return;
            if (Math.hypot(event.clientX - pointerStart.x, event.clientY - pointerStart.y) > 6) moving = true;
            if (moving) markTarget(event);
        });
        doc.addEventListener('pointerup', event => {
            if (resize) {
                const { node, x, y, dir, nextW, nextH, handle, badge } = resize;
                resize = null;
                handle.parentElement.style.right = '';
                handle.parentElement.style.bottom = '';
                badge?.remove();
                ignoreClick = true;
                const movedX = dir.includes('e') && Math.abs(event.clientX - x) >= 3 && Number.isFinite(nextW);
                const movedY = dir.includes('s') && Math.abs(event.clientY - y) >= 3 && Number.isFinite(nextH);
                if (movedX || movedY) {
                    const patch = {};
                    if (movedX) patch[isV2() ? 'w' : 'width'] = String(nextW);
                    if (movedY) patch[isV2() ? 'h' : 'height'] = String(nextH);
                    change(editWidgetLayout(source(), node, patch));
                }
                return;
            }
            const start = pointerStart;
            pointerStart = null;
            clearTarget();
            if (!moving) return;
            moving = false;
            ignoreClick = true;
            const { layout, index } = dropPoint(event);
            if (start && layout) change(moveWidget(source(), start.node, layout, index));
        });
        doc.addEventListener('pointerleave', () => {
            pointerStart = null;
            moving = false;
            clearTarget();
        });
        doc.addEventListener('pointercancel', () => {
            if (resize) {
                resize.handle.parentElement.style.right = '';
                resize.handle.parentElement.style.bottom = '';
                resize.badge?.remove();
            }
            resize = null;
            pointerStart = null;
            moving = false;
            clearTarget();
        });
        doc.addEventListener('keydown', shortcut);
        doc.addEventListener('dragstart', event => event.preventDefault());
        doc.addEventListener('dragover', event => {
            if (busy || !event.dataTransfer.types.includes(WIDGET_DRAG)) return;
            event.preventDefault();
            event.dataTransfer.dropEffect = 'copy';
            markTarget(event);
        });
        doc.addEventListener('dragleave', event => {
            if (!event.relatedTarget) clearTarget();
        });
        doc.addEventListener('drop', event => {
            event.preventDefault();
            clearTarget();
            const { layout, index } = dropPoint(event);
            const widget = event.dataTransfer.getData(WIDGET_DRAG);
            if (widget) change(addWidget(source(), layout, widget, index));
        });
        highlight(doc, true);
    });

    bindArtboardWidth(root.querySelector('.plan-design-viewport'), root.querySelector('.plan-artboard-scroll'), artboard);
    palette.forEach(button => {
        button.onclick = () => change(addWidget(source(), insertionLayout(model, selection), button.dataset.widget));
        button.ondragstart = event => {
            event.dataTransfer.setData(WIDGET_DRAG, button.dataset.widget);
            event.dataTransfer.effectAllowed = 'copy';
        };
    });
    layers.onclick = event => {
        const row = event.target.closest('[role=treeitem]');
        if (!row) return;
        choose(Number(row.dataset.line), Boolean(event.shiftKey || event.metaKey || event.ctrlKey));
        highlight(frame.contentDocument, true);
    };
    let draggedLayerLine = 0;
    const clearLayerDrop = () => layers.querySelectorAll('.layer-drop-before, .layer-drop-after, .layer-drop-inside')
        .forEach(el => el.classList.remove('layer-drop-before', 'layer-drop-after', 'layer-drop-inside'));
    layers.ondragstart = event => {
        const row = event.target.closest('[role=treeitem]');
        if (!row || !row.draggable || busy) return;
        draggedLayerLine = Number(row.dataset.line);
        event.dataTransfer.setData('text/plain', String(draggedLayerLine));
        event.dataTransfer.effectAllowed = 'move';
        row.classList.add('layer-dragging');
    };
    layers.ondragend = () => {
        draggedLayerLine = 0;
        clearLayerDrop();
        layers.querySelectorAll('.layer-dragging').forEach(el => el.classList.remove('layer-dragging'));
    };
    layers.ondragover = event => {
        if (!draggedLayerLine || busy) return;
        const row = event.target.closest('[role=treeitem]');
        if (!row || Number(row.dataset.line) === draggedLayerLine) return;
        event.preventDefault();
        event.dataTransfer.dropEffect = 'move';
        clearLayerDrop();
        const rect = row.getBoundingClientRect();
        const rel = (event.clientY - rect.top) / Math.max(1, rect.height);
        const canNest = row.dataset.container === '1';
        if (canNest && rel > 0.28 && rel < 0.72) row.classList.add('layer-drop-inside');
        else if (rel <= 0.5) row.classList.add('layer-drop-before');
        else row.classList.add('layer-drop-after');
    };
    layers.ondrop = event => {
        if (!draggedLayerLine || busy) return;
        const row = event.target.closest('[role=treeitem]');
        const mode = row?.classList.contains('layer-drop-inside') ? 'inside'
            : (row?.classList.contains('layer-drop-before') ? 'before' : 'after');
        const fromLine = draggedLayerLine;
        draggedLayerLine = 0;
        clearLayerDrop();
        if (!row) return;
        event.preventDefault();
        const targetLine = Number(row.dataset.line);
        if (!targetLine || targetLine === fromLine) return;
        const dragged = model.layers.get(fromLine);
        const target = model.layers.get(targetLine);
        if (!dragged?.parent || !target) return;
        if (mode === 'inside' && CONTAINERS.has(target.node.type)) {
            change(moveWidget(source(), dragged.node, target.node, target.node.children.length));
        } else if (target.parent) {
            const idx = target.parent.children.indexOf(target.node) + (mode === 'after' ? 1 : 0);
            change(moveWidget(source(), dragged.node, target.parent, idx));
        }
    };
    layers.onkeydown = event => {
        const step = { ArrowDown: 1, ArrowUp: -1 }[event.key];
        if (!step) return;
        event.preventDefault();
        const rows = [...layers.children];
        const next = rows[rows.indexOf(event.target) + step];
        if (next) { next.click(); next.focus(); }
    };
    const layoutValues = () => Object.fromEntries(
        layoutFields
            .filter(input => !input.disabled && !input.parentElement.hidden)
            .map(input => [layoutAttrName(input.name), input.value.trim()])
    );
    const syncLayoutDirty = () => {
        const node = selected()?.node;
        applyLayout.disabled = !node || !layout.checkValidity() || Object.entries(layoutValues()).every(([key, value]) => value === String(node.attrs[key] ?? ''));
    };
    const commitLayout = () => {
        if (!applyLayout.disabled) change(editWidgetLayout(source(), selected().node, layoutValues()));
    };
    layout.oninput = syncLayoutDirty;
    layout.onchange = () => { syncLayoutDirty(); commitLayout(); };
    layout.onsubmit = event => {
        event.preventDefault();
        commitLayout();
    };
    alFlowBtns.forEach(btn => {
        btn.onclick = () => {
            const node = selected()?.node;
            if (!node || busy) return;
            const flow = btn.dataset.alFlow;
            const patch = { flow };
            if (flow === 'grid' && !node.attrs.columns) patch.columns = '3';
            if (flow !== 'grid' && node.attrs.columns) patch.columns = '';
            change(editWidgetLayout(source(), node, patch));
        };
    });
    alColsBtns.forEach(btn => {
        btn.onclick = () => {
            const node = selected()?.node;
            if (!node || busy) return;
            change(editWidgetLayout(source(), node, { flow: 'grid', columns: btn.dataset.alCols }));
        };
    });
    alWidthBtns.forEach(btn => {
        btn.onclick = () => {
            const node = selected()?.node;
            if (!node || busy) return;
            const mode = btn.dataset.alWidth;
            if (mode === 'auto') change(editWidgetLayout(source(), node, { w: '' }));
            else if (mode === 'fill') change(editWidgetLayout(source(), node, { w: 'fill' }));
            else {
                const wInput = layout.querySelector('input[name="width"]');
                const val = wInput?.value?.trim() || '320';
                change(editWidgetLayout(source(), node, { w: val }));
                wInput?.focus();
            }
        };
    });
    const commitSpec = () => {
        if (applySpec.disabled) return;
        change(editWidgetLayout(source(), selected().node, {
            change: changeSelect.value,
            erd: erdInput ? erdInput.value.trim() : '',
            state: stateSelect ? stateSelect.value : '',
            spec: specInput.value.trim(),
        }));
    };
    const syncSpecDirty = () => {
        const node = selected()?.node;
        const nextChange = changeSelect.value;
        const nextErd = erdInput ? erdInput.value.trim() : '';
        const nextState = stateSelect ? stateSelect.value : '';
        const nextSpec = specInput.value.trim();
        applySpec.disabled = !node || (
            nextChange === String(node.attrs.change || '')
            && nextErd === String(node.attrs.erd || '')
            && nextState === String(node.attrs.state || '')
            && nextSpec === String(node.attrs.spec || '')
        );
    };
    specForm.oninput = syncSpecDirty;
    specForm.onchange = () => { syncSpecDirty(); commitSpec(); };
    specInput.onblur = () => { syncSpecDirty(); commitSpec(); };
    specForm.onsubmit = event => {
        event.preventDefault();
        commitSpec();
    };
    field.oninput = () => { applyLabel.disabled = !field.value.trim() || field.value.trim() === labelOf(selected().node); };
    field.onblur = () => { if (!applyLabel.disabled) change(editWidgetLabel(source(), selected().node, field.value)); };
    form.onsubmit = event => {
        event.preventDefault();
        if (!applyLabel.disabled) change(editWidgetLabel(source(), selected().node, field.value));
    };
    movers.forEach(button => {
        button.onclick = () => {
            const { node, parent } = selected();
            const index = parent.children.indexOf(node) + (Number(button.dataset.move) < 0 ? -1 : 2);
            change(moveWidget(source(), node, parent, index));
        };
    });
    if (dupBtn) dupBtn.onclick = duplicateSelected;
    if (wrapBtn) wrapBtn.onclick = () => wrapSelected('card');
    if (wrapRowBtn) wrapRowBtn.onclick = () => wrapSelected('row');
    if (askAiBtn) askAiBtn.onclick = askAiOnSelected;
    if (slashBtn && slashMenu && slashInput) {
        slashBtn.onclick = (e) => {
            e.stopPropagation();
            if (slashMenu.hidden) openSlashMenu();
            else closeSlashMenu();
        };
        slashInput.addEventListener('input', () => {
            slashActiveIdx = 0;
            renderSlashList(slashInput.value);
        });
        slashInput.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closeSlashMenu(); return; }
            if (e.key === 'ArrowDown') {
                e.preventDefault();
                if (slashCurrentEntries.length) {
                    slashActiveIdx = (slashActiveIdx + 1) % slashCurrentEntries.length;
                    renderSlashList(slashInput.value);
                }
                return;
            }
            if (e.key === 'ArrowUp') {
                e.preventDefault();
                if (slashCurrentEntries.length) {
                    slashActiveIdx = (slashActiveIdx - 1 + slashCurrentEntries.length) % slashCurrentEntries.length;
                    renderSlashList(slashInput.value);
                }
                return;
            }
            if (e.key === 'Enter') {
                e.preventDefault();
                if (slashCurrentEntries[slashActiveIdx]) insertSlashEntry(slashCurrentEntries[slashActiveIdx]);
            }
        });
    }
    if (presetBtn && presetPopover) {
        presetBtn.onclick = (e) => {
            e.stopPropagation();
            const open = presetPopover.hidden;
            presetPopover.hidden = !open;
            presetBtn.setAttribute('aria-expanded', String(open));
        };
        presetPopover.querySelectorAll('[data-preset]').forEach(btn => {
            btn.onclick = () => {
                presetPopover.hidden = true;
                presetBtn.setAttribute('aria-expanded', 'false');
                change(addSectionPreset(source(), insertionLayout(model, selection), btn.dataset.preset));
            };
        });
        root.addEventListener('click', (e) => {
            if (!presetPopover.hidden && !e.target.closest('[data-preset-popover]') && !e.target.closest('[data-design-presets]')) {
                presetPopover.hidden = true;
                presetBtn.setAttribute('aria-expanded', 'false');
            }
            if (slashMenu && !slashMenu.hidden && !e.target.closest('[data-slash-menu]') && !e.target.closest('[data-design-slash]')) {
                closeSlashMenu();
            }
            if (lintPopover && !lintPopover.hidden && !e.target.closest('[data-lint-popover]') && !e.target.closest('[data-design-lint]')) {
                lintPopover.hidden = true;
                lintBtn?.setAttribute('aria-expanded', 'false');
            }
        });
    }
    if (lintBtn && lintPopover) {
        lintBtn.onclick = (e) => {
            e.stopPropagation();
            const open = lintPopover.hidden;
            lintPopover.hidden = !open;
            lintBtn.setAttribute('aria-expanded', String(open));
        };
    }
    undo.onclick = () => step(draft.undo, draft.redo);
    redo.onclick = () => step(draft.redo, draft.undo);
    remove.onclick = removeSelected;
    discard.onclick = async () => {
        busy = true;
        sync('Loading saved design…');
        try { await onDiscard(); }
        catch (error) {
            busy = false;
            sync(error.message || 'Could not load the saved design.');
        }
    };
    save.onclick = async () => {
        busy = true;
        sync('Saving…');
        try { await onSave(source(), model.id); }
        catch (error) {
            busy = false;
            sync(error.status === 409
                ? 'This stencil has a newer revision. Your draft is still open. Discard to load the latest version.'
                : error.message || 'Could not save the design.');
        }
    };
    render();
}
