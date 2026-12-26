// ── Modal: Ollama download + skin picker ──
let _modalSkinSelection = null;

function toggleModalOllamaPullBtn() {
    const btn = document.getElementById('modalOllamaPullBtn');
    const provider = document.getElementById('llmProvider');
    if (!btn || !provider) return;
    btn.style.display = (provider.value === 'ollama') ? '' : 'none';
}

async function pullOllamaModelFromModal() {
    if (typeof openChatOllamaBrowser === 'function') { openChatOllamaBrowser(); return; }
    window.open('/settings#llms', '_blank');
}

async function loadModalSkins() {
    const grid = document.getElementById('modalSkinGrid');
    if (!grid) return;
    try {
        const res = await fetch('/api/skins');
        if (!res.ok) return;
        const data = await res.json();
        const skins = data.skins || [];
        const selected = data.selected_skin || 'oracle';
        _modalSkinSelection = selected;
        await renderSkinCards(grid, skins, selected, skin => {
            _modalSkinSelection = skin;
        }, document.getElementById('modalOracleBackground'));
    } catch (e) {
        console.error('Error loading modal skins:', e);
    }
}

async function renderSkinCards(grid, skins, selected, onSelect, background, saved = '') {
    grid.replaceChildren();
    if (background) {
        background.onchange = null;
        if (background.parentElement) background.parentElement.hidden = selected !== 'oracle';
        await loadOracleBackgrounds(background, saved);
    }
    for (const skin of skins) {
        const isSelected = skin.folder_name === selected;
        const isOracle = skin.folder_name === 'oracle';
        const card = document.createElement('button');
        card.type = 'button';
        card.className = 'empty-state-skin-card' + (isSelected ? ' selected' : '');
        card.setAttribute('aria-pressed', String(isSelected));
        card.dataset.folder = skin.folder_name;
        const preview = document.createElement('div');
        preview.className = 'empty-state-skin-preview' + (skin.type === 'oracle' ? '' : ' avatar-preview');
        const updatePreview = () => {
            const file = (isOracle && background && (background.value || (background.disabled && saved)))
                || (isOracle && skin.idle_animation) || skin.preview_image || skin.idle_animation || 'idle.webm';
            const video = /\.webm$/i.test(file);
            const media = document.createElement(video ? 'video' : 'img');
            if (video) {
                media.autoplay = true;
                media.muted = true;
                media.loop = true;
                media.playsInline = true;
            } else {
                media.alt = '';
            }
            media.src = '/api/skins/' + encodeURIComponent(skin.folder_name) + '/preview/' + encodeURIComponent(file);
            preview.replaceChildren(media);
        };
        if (isOracle && background) background.onchange = updatePreview;
        updatePreview();
        const name = document.createElement('span');
        name.className = 'empty-state-skin-name';
        name.textContent = skin.name || skin.folder_name;
        card.append(preview, name);
        card.addEventListener('click', () => {
            onSelect(skin.folder_name);
            if (background && background.parentElement) background.parentElement.hidden = !isOracle;
            for (const option of grid.children) {
                const active = option === card;
                option.classList.toggle('selected', active);
                option.setAttribute('aria-pressed', String(active));
            }
        });
        grid.append(card);
    }
}

function applyModalSelectedSkin() {
    if (!_modalSkinSelection) return;
    fetch('/api/skins/select', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ skin_name: _modalSkinSelection })
    }).then(function(response) {
        if (response.ok) return loadAssistantAvatarSkin(true);
    }).catch(function(e) { console.error('Failed to apply skin:', e); });
}
