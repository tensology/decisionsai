// Skins Settings JavaScript
var _skinsList = [];
var _selectedSkin = null;
var _loadedSkin = null;
var _defaultSkinScale = 5;
var _loadedSkinScale = _defaultSkinScale;
var _selectedSkinScale = _defaultSkinScale;
var _editingSkin = null;
var _editingSkinConfig = null;
var _skinFiles = [];
var _selectedHook = null;
var _skinsBusyDepth = 0;
var _skinArchiveImporting = false;

var EVENT_HOOKS = [
    "idle", "hands_free_listening", "ptt_active", "dictation",
    "ticket_dictation", "recording_action", "file_drop_success", "tts_response", "talking",
    "running_action", "running_step_runner", "snippet_copied",
    "thinking", "needs_attention"
];
var PLAYBACK_MODES = ["loop", "pingpong"];
var _skinCardBaseClass = 'relative flex flex-col items-center gap-2 p-2.5 rounded-xl border-2 cursor-pointer transition-all';
var _visPreviewCanvas = null;
var _visEditorBound = false;
var _char3dEditorController = null;
var _char3dEditorBound = false;
var _char3dGridControllers = [];
// Selection reads as a white border on a black card. The old green wash made a
// selected skin look tinted, and chroma-keyed skins showed it through as a halo.
var _skinCardSelectedClass = 'border-white bg-[#0d1117] shadow-lg shadow-black/40';
var _skinCardLoadedClass = 'border-[#565869] bg-[#0d1117]';
var _skinCardIdleClass = 'border-[#565869] bg-[#0d1117] hover:border-[#7a7c8c]';
var _skinsSectionTitle = 'Skins';
var _skinsSectionSubtitle = 'Select and customize your oracle-avatar skin';

function _setLoadButtonState(busy) {
    var loadBtn = document.getElementById('skin_detail_load');
    var loadLabel = document.getElementById('skin_detail_load_label');
    var loadIcon = document.getElementById('skin_detail_load_icon');
    if (!loadBtn) return;
    if (loadLabel) {
        loadLabel.textContent = busy ? 'Loading...' : 'Load';
    } else {
        loadBtn.textContent = busy ? 'Loading...' : 'Load';
    }
    if (loadIcon) {
        loadIcon.classList.toggle('hidden', !!busy);
    }
}

function _replaceSkinsUrl(nextSkinFolder) {
    if (!window.history || !window.history.replaceState) return;
    var params = new URLSearchParams(window.location.search);
    if (nextSkinFolder) params.set('skin', nextSkinFolder);
    else params.delete('skin');
    var nextSearch = params.toString();
    var nextUrl = window.location.pathname + (nextSearch ? '?' + nextSearch : '') + window.location.hash;
    var currentUrl = window.location.pathname + window.location.search + window.location.hash;
    if (nextUrl === currentUrl) return;
    window.history.replaceState({}, '', nextUrl);
}

function _getSkinFromUrl() {
    var params = new URLSearchParams(window.location.search);
    return params.get('skin') || '';
}

function _syncSkinsSectionHeader(isEditorOpen, skinType, skinName) {
    var titleEl = document.getElementById('skins_section_title');
    var subtitleEl = document.getElementById('skins_section_subtitle');
    var headerRow = document.getElementById('skins_editor_header');
    var editorTitle = document.getElementById('skin_editor_title');
    var backBtn = document.getElementById('skins_section_back');
    if (titleEl) titleEl.textContent = _skinsSectionTitle;
    if (subtitleEl) {
        subtitleEl.textContent = skinType === 'oracle'
            ? 'Select and customize your oracle skin'
            : _skinsSectionSubtitle;
    }
    if (headerRow) headerRow.classList.toggle('hidden', !isEditorOpen);
    if (backBtn) backBtn.classList.toggle('hidden', !isEditorOpen);
    if (editorTitle) editorTitle.textContent = isEditorOpen ? (skinName || '') : '';
}

function _setSkinsBusy(busy, message, showOverlay, showButtons) {
    showOverlay = (showOverlay !== false);
    showButtons = (showButtons !== false);
    if (busy) _skinsBusyDepth += 1;
    else _skinsBusyDepth = Math.max(0, _skinsBusyDepth - 1);
    var effectiveBusy = _skinsBusyDepth > 0;
    var overlay = document.getElementById('skins_loading_overlay');
    var textEl = document.getElementById('skins_loading_text');
    var loadBtn = document.getElementById('skin_detail_load');
    var saveBtn = document.getElementById('skin_detail_save');
    if (overlay) {
        if (showOverlay) {
            overlay.classList.toggle('hidden', !effectiveBusy);
        } else {
            overlay.classList.add('hidden');
        }
    }
    if (textEl && showOverlay) textEl.textContent = effectiveBusy ? (message || 'Loading...') : '';
    if (showButtons && loadBtn) {
        loadBtn.disabled = !!effectiveBusy;
        loadBtn.classList.toggle('opacity-50', !!effectiveBusy);
        loadBtn.classList.toggle('cursor-not-allowed', !!effectiveBusy);
        _setLoadButtonState(!!effectiveBusy);
    }
    if (showButtons && saveBtn) {
        saveBtn.disabled = !!effectiveBusy;
        saveBtn.classList.toggle('opacity-50', !!effectiveBusy);
        saveBtn.classList.toggle('cursor-not-allowed', !!effectiveBusy);
        saveBtn.textContent = effectiveBusy ? 'Saving...' : 'Save';
    }
}

function _updateSkinCardSelectionState() {
    var grid = document.getElementById('skins_grid');
    if (!grid) return;

    Array.prototype.forEach.call(grid.querySelectorAll('[data-skin-card]'), function(card) {
        var folderName = card.dataset.folder;
        var isSelected = folderName === _selectedSkin;
        var isLoaded = folderName === _loadedSkin;
        var badge = card.querySelector('[data-skin-badge]');
        var previewWrap = card.querySelector('[data-skin-preview-wrap]');

        if (isSelected) {
            card.className = _skinCardBaseClass + ' ' + _skinCardSelectedClass;
        } else if (isLoaded) {
            card.className = _skinCardBaseClass + ' ' + _skinCardLoadedClass;
        } else {
            card.className = _skinCardBaseClass + ' ' + _skinCardIdleClass;
        }

        if (previewWrap) {
            // Keep the backdrop black for every state. Selection is shown by the
            // card border, not by a green wash that chroma-keyed skins show through.
            previewWrap.classList.add('bg-[#0d1117]');
            previewWrap.classList.remove('bg-[#10a37f]/12', 'bg-[#10a37f]/18');
        }

        if (badge) {
            badge.textContent = '';
            badge.className = 'hidden';
        }
    });
}

function _getOraclePlaybackMode() {
    if (_editingSkinConfig && _editingSkinConfig.events && _editingSkinConfig.events.idle) {
        return _editingSkinConfig.events.idle.playback || 'loop';
    }
    return 'loop';
}

function _applyPingPongToVideo(vid, isPingPong) {
    // Clean up any previous ping-pong state
    if (vid._ppCleanup) vid._ppCleanup();
    if (vid._ppEndHandler) vid.removeEventListener('ended', vid._ppEndHandler);
    if (vid._ppRafId) cancelAnimationFrame(vid._ppRafId);
    vid._ppEndHandler = null;
    vid._ppRafId = null;
    vid._ppDirection = null;

    // For WebM (VP8/VP9) videos, true reverse playback is not possible
    // because these codecs only decode forward (keyframe compression).
    // playbackRate=-1 and currentTime stepping both produce visible stutter.
    // The only smooth option is native forward loop.
    // We set loop=true for both modes — ping-pong skins will loop
    // forward seamlessly. The playback mode is stored in skin.json so
    // the Qt/desktop renderer can do proper ping-pong, but in the web
    // preview we always use smooth forward looping.
    vid.loop = true;
    vid.playbackRate = 1;
}

function bindSkinVoicePlayerSwitch() {
    var cb = document.getElementById('skin_voice_player_checkbox');
    if (!cb || cb._vpBound) return;
    cb._vpBound = true;
    cb.addEventListener('change', function() { saveSkinVoicePlayer(this.checked); });
}

async function loadSkinsSettings() {
    try {
        var responses = await Promise.all([
            fetch('/api/skins'),
            fetch('/api/general'),
        ]);
        if (!responses[0].ok) throw new Error('Failed to load skins');
        var data = await responses[0].json();
        var general = responses[1].ok ? await responses[1].json() : {};
        _skinsList = data.skins || [];
        var oracle = _skinsList.find(function(skin) { return skin.folder_name === 'oracle'; });
        if (oracle && data.selected_oracle_background) {
            oracle.idle_animation = data.selected_oracle_background;
            oracle.preview_image = null;
        }
        _selectedSkin = data.selected_skin || 'oracle';
        _loadedSkin = data.selected_skin || 'oracle';
        var rawSize = data.sphere_size ?? _defaultSkinScale * 20;
        var scale = rawSize > 16 ? Math.max(4, Math.min(16, Math.round(rawSize / 20))) : Math.max(4, Math.min(16, parseInt(rawSize, 10) || _defaultSkinScale));
        _loadedSkinScale = scale;
        _selectedSkinScale = scale;
        var slider = document.getElementById('skins_oracle_size');
        if (slider) slider.value = scale;
        updateSkinsOracleSizeLabel(scale);

        // Oracle settings now live in this tab.
        var restoreEl = document.getElementById('restore_position');
        if (restoreEl) restoreEl.checked = general.restore_position !== undefined ? general.restore_position : true;
        var positionEl = document.getElementById('oracle_position');
        if (positionEl) positionEl.value = general.oracle_position || 'custom';

        renderSkinsGrid();
        var skinFromUrl = _getSkinFromUrl();
        var shouldOpenEditor = skinFromUrl && (window.location.hash || '').toLowerCase() === '#skins';
        if (shouldOpenEditor && _skinsList.some(function(skin) { return skin.folder_name === skinFromUrl; })) {
            await openSkinEditor(skinFromUrl);
        } else {
            closeSkinEditor();
            if (skinFromUrl && !_skinsList.some(function(skin) { return skin.folder_name === skinFromUrl; })) {
                _replaceSkinsUrl('');
            }
        }
    } catch (e) {
        console.error('Error loading skins:', e);
    }
}

async function _saveSkinEditorState(showToast) {
    _setSkinsBusy(true, 'Loading selected skin...');
    try {
        if (!(_selectedSkin || _loadedSkin)) {
            throw new Error('No skin selected');
        }

        if (_editingSkin && _editingSkinConfig && !document.getElementById('avatar_detail').classList.contains('hidden')) {
            await _persistAvatarConfig(false);
        }
        if (_editingSkin && _editingSkinConfig && document.getElementById('visualizer_detail') && !document.getElementById('visualizer_detail').classList.contains('hidden')) {
            await _persistVisualizerConfig(false);
        }

        var restoreEl = document.getElementById('restore_position');
        var positionEl = document.getElementById('oracle_position');
        var restorePosition = restoreEl ? restoreEl.checked : true;
        var oraclePosition = positionEl ? positionEl.value : 'custom';

        // Preserve all existing general settings fields, only override oracle ones.
        var currentGeneralResp = await fetch('/api/general');
        if (!currentGeneralResp.ok) throw new Error('Failed to load current general settings');
        var payload = await currentGeneralResp.json();
        payload.restore_position = restorePosition;
        payload.oracle_position = oraclePosition;

        var response = await fetch('/api/general', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });

        if (!response.ok) {
            var err = await response.json().catch(function() { return {}; });
            throw new Error(err.detail || 'Failed to save skins settings');
        }

        if (_editingSkin && _editingSkinConfig && document.getElementById('oracle_detail') && !document.getElementById('oracle_detail').classList.contains('hidden')) {
            // Oracle editor writes are already persisted as fields change; nothing extra needed here.
        }

        var slider = document.getElementById('skins_oracle_size');
        var stagedScale = slider ? parseInt(slider.value, 10) || _selectedSkinScale : _selectedSkinScale;
        var sizeSaveResp = await fetch('/api/skins/' + encodeURIComponent(_selectedSkin || _loadedSkin || 'oracle') + '/size', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ sphere_size: stagedScale })
        });
        if (!sizeSaveResp.ok) {
            throw new Error('Failed to save skin size');
        }

        _selectedSkinScale = stagedScale;
        if ((_selectedSkin || _loadedSkin) === _loadedSkin) {
            var liveSizeResp = await fetch('/api/oracle/size', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ sphere_size: stagedScale })
            });
            if (!liveSizeResp.ok) {
                throw new Error('Failed to update loaded size');
            }
            _loadedSkinScale = stagedScale;
        }

        if (typeof loadVoicePlayerPrefs === 'function') await loadVoicePlayerPrefs();

        if (showToast && typeof showNotification === 'function') showNotification('Skin settings saved', 'success');
        return {
            selectedSkin: _selectedSkin || _loadedSkin || 'oracle',
            stagedScale: stagedScale
        };
    } catch (e) {
        console.error('Error saving skins settings:', e);
        if (typeof showNotification === 'function') showNotification('Failed to save skin settings', 'error');
        return null;
    } finally {
        _setSkinsBusy(false);
    }
}

async function saveSkinsSettings() {
    var saved = await _saveSkinEditorState(false);
    if (!saved) return;

    await _loadSkinByName(saved.selectedSkin, saved.stagedScale, true);
}

async function _loadSkinByName(folderName, skinScale, showToast) {
    _setSkinsBusy(true, 'Loading selected skin...');
    try {
        var resolvedScale = skinScale;
        if (resolvedScale === undefined || resolvedScale === null) {
            var sizeRespForSkin = await fetch('/api/skins/' + encodeURIComponent(folderName) + '/size');
            if (!sizeRespForSkin.ok) throw new Error('Failed to load skin size');
            var sizeData = await sizeRespForSkin.json();
            resolvedScale = parseInt(sizeData.sphere_size, 10) || _loadedSkinScale;
        }

        var selectResp = await fetch('/api/skins/select', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ skin_name: folderName })
        });

        if (!selectResp.ok) {
            var selectErr = await selectResp.json().catch(function() { return {}; });
            throw new Error(selectErr.detail || 'Failed to load selected skin');
        }

        var sizeResp = await fetch('/api/oracle/size', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ sphere_size: resolvedScale })
        });
        if (!sizeResp.ok) {
            throw new Error('Failed to load selected size');
        }

        _selectedSkin = folderName;
        _loadedSkin = folderName;
        _selectedSkinScale = resolvedScale;
        _loadedSkinScale = resolvedScale;
        _updateSkinCardSelectionState();

        if (showToast && typeof showNotification === 'function') showNotification('Skin loaded', 'success');
    } catch (e) {
        console.error('Error loading selected skin:', e);
        if (typeof showNotification === 'function') showNotification('Failed to load skin', 'error');
    } finally {
        _setSkinsBusy(false);
    }
}

function showSkinArchiveStatus(message, error) {
    var status = document.getElementById('skin_archive_status');
    if (!status) return;
    status.textContent = message;
    status.hidden = !message;
    status.dataset.error = Boolean(error);
}

async function requireSkinArchiveResponse(response, fallback) {
    if (response.ok) return response;
    var body = await response.json().catch(function() { return {}; });
    throw new Error(typeof body.detail === 'string' ? body.detail : fallback);
}

async function importSkinArchive(files) {
    if (_skinArchiveImporting) return;
    if (files.length !== 1 || !/\.zip$/i.test(files[0].name)) {
        showSkinArchiveStatus('Choose one skin ZIP file.', true);
        return;
    }
    _skinArchiveImporting = true;
    showSkinArchiveStatus('Importing skin ZIP…');
    try {
        var response = await fetch('/api/skins/import', {
            method: 'POST',
            headers: {'Content-Type': 'application/zip'},
            body: files[0]
        });
        await requireSkinArchiveResponse(response, 'Could not import the skin ZIP.');
        var skin = await response.json();
        await loadSkinsSettings();
        showSkinArchiveStatus(skin.name + ' imported and loaded.');
    } catch (error) {
        showSkinArchiveStatus(error.message || 'Could not import the skin ZIP.', true);
    } finally {
        _skinArchiveImporting = false;
    }
}

async function exportCurrentSkin() {
    var name = _editingSkin;
    if (!name) return;
    var button = document.getElementById('skin_detail_export');
    button.disabled = true;
    showSkinArchiveStatus('Preparing skin ZIP…');
    try {
        var response = await fetch('/api/skins/' + encodeURIComponent(name) + '/export');
        await requireSkinArchiveResponse(response, 'Could not export the skin ZIP.');
        var blob = await response.blob();
        var url = URL.createObjectURL(blob);
        var link = document.createElement('a');
        link.href = url;
        link.download = name + '.zip';
        document.body.appendChild(link);
        link.click();
        link.remove();
        setTimeout(function() { URL.revokeObjectURL(url); }, 1000);
        showSkinArchiveStatus('Skin ZIP downloaded.');
    } catch (error) {
        showSkinArchiveStatus(error.message || 'Could not export the skin ZIP.', true);
    } finally {
        button.disabled = false;
    }
}

function renderSkinsGrid() {
    var grid = document.getElementById('skins_grid');
    if (!grid) return;
    Array.prototype.forEach.call(grid.querySelectorAll('[data-skin-video-preview]'), window.DecisionsSkinVideo.dispose);
    if (window.DecisionsMistVisualizer) {
        Array.prototype.forEach.call(grid.querySelectorAll('[data-mist-visualizer]'), window.DecisionsMistVisualizer.dispose);
    }
    _char3dGridControllers.forEach(function(ctrl) { try { ctrl.dispose(); } catch (_) {} });
    _char3dGridControllers = [];
    grid.innerHTML = '';
    _skinsList.forEach(function(skin) {
        var sel = skin.folder_name === _selectedSkin;
        var isLoaded = skin.folder_name === _loadedSkin;
        var card = document.createElement('div');
        card.className = _skinCardBaseClass + ' ' + (sel ? _skinCardSelectedClass : (isLoaded ? _skinCardLoadedClass : _skinCardIdleClass));
        card.dataset.folder = skin.folder_name;
        card.dataset.skinCard = 'true';

        // Preview image/video/canvas
        var idleFile = skin.idle_animation || 'idle.webm';
        var previewUrl = '/api/skins/' + encodeURIComponent(skin.folder_name) + '/preview/' + encodeURIComponent(idleFile);
        var previewEl;
        var ext = idleFile.split('.').pop().toLowerCase();
        var isVideo = (ext === 'webm');

        if (skin.type === 'visualizer' && window.DecisionsMistVisualizer) {
            previewEl = window.DecisionsMistVisualizer.create(skin.visualization || {}, {
                size: 144,
                compact: true,
                demoPulse: true,
                style: 'width:100%; height:100%; display:block;'
            });
        } else if (skin.type === '3d') {
            previewEl = document.createElement('div');
            previewEl.className = 'w-full h-full';
            var modelFile = skin.model_3d || skin.idle_animation || 'character.glb';
            var modelUrl = '/api/skins/' + encodeURIComponent(skin.folder_name) + '/preview/' + encodeURIComponent(modelFile);
            (function(host, url) {
                function tryMount(attempts) {
                    if (window.DecisionsCharacter3D && window.DecisionsCharacter3D.mount) {
                        var ctrl = window.DecisionsCharacter3D.mount(host, {
                            modelUrl: url,
                            compact: true,
                            framing: 'bust',
                            size: 160
                        });
                        _char3dGridControllers.push(ctrl);
                    } else if (attempts > 0) {
                        setTimeout(function() { tryMount(attempts - 1); }, 80);
                    }
                }
                tryMount(25);
            })(previewEl, modelUrl);
        } else if (skin.type === 'oracle') {
            // Oracle: round preview with cover
            var scale = (Number(skin.image_scale) || 1) * 100 + '%';
            var previewStyle = 'width:' + scale + '; height:' + scale + '; object-fit:cover; border-radius:50%';
            if (isVideo) {
                previewEl = window.DecisionsSkinVideo.create(
                    previewUrl, skin.chroma_key, skin.chroma_threshold,
                    previewStyle
                );
                _applyPingPongToVideo(previewEl._skinPreviewVideo || previewEl, skin.idle_playback === 'pingpong');
            } else {
                previewEl = document.createElement('img');
                previewEl.src = previewUrl;
                previewEl.onerror = function() { this.style.display = 'none'; };
            }
            if (!isVideo) previewEl.style.cssText = previewStyle;
        } else if (isVideo) {
            previewEl = window.DecisionsSkinVideo.create(
                previewUrl, skin.chroma_key, skin.chroma_threshold,
                'width:100%; height:100%; aspect-ratio:1; object-fit:contain'
            );
        } else {
            // Static image (png, jpg, webp)
            previewEl = document.createElement('img');
            previewEl.src = previewUrl;
            previewEl.style.cssText = 'width:100%; aspect-ratio:1; object-fit:contain;';
        }

        var previewWrap = document.createElement('div');
        // Always black behind the skin, and show selection with a white border.
        // The old green tint leaked through chroma-keyed skins as a green halo,
        // which made a selected skin look broken instead of selected.
        var selectionRing = sel ? ' border-2 border-white' : ' border border-[#565869]';
        if (skin.type === 'oracle') {
            previewWrap.className = 'w-full aspect-square overflow-hidden rounded-full flex items-center justify-center bg-[#0d1117]' + selectionRing;
        } else if (skin.type === 'visualizer' || skin.type === '3d') {
            previewWrap.className = 'w-full aspect-square overflow-hidden rounded-lg flex items-center justify-center bg-[#0d1117]';
        } else {
            previewWrap.className = 'w-full aspect-square overflow-hidden rounded-lg flex items-center justify-center bg-[#0d1117]' + selectionRing;
        }
        previewWrap.dataset.skinPreviewWrap = 'true';
        previewWrap.appendChild(previewEl);
        card.appendChild(previewWrap);

        var titleRow = document.createElement('div');
        titleRow.className = 'flex w-full items-center justify-between gap-1.5';

        var nameEl = document.createElement('span');
        nameEl.className = 'min-w-0 flex-1 truncate text-xs font-medium text-white';
        nameEl.textContent = skin.name;
        nameEl.title = skin.name;
        titleRow.appendChild(nameEl);

        var editButton = document.createElement('button');
        editButton.type = 'button';
        editButton.className = 'absolute top-3 right-3 flex h-8 w-8 items-center justify-center rounded-full border border-[#565869] bg-[#1a1f3a]/95 text-[#ececf1] transition-colors hover:border-[#10a37f] hover:text-white';
        editButton.setAttribute('aria-label', 'Edit ' + skin.name);
        editButton.innerHTML = '' +
            '<svg viewBox="0 0 24 24" class="h-4 w-4" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
            '<path d="m14.7 5.3 4 4"></path>' +
            '<path d="M4 20l3.8-.8L19 8a2.8 2.8 0 1 0-4-4L3.8 15.2 3 19.9Z"></path>' +
            '<path d="M13.5 6.5 17.5 10.5"></path>' +
            '</svg>';
        editButton.addEventListener('click', function(e) {
            e.stopPropagation();
            openSkinEditor(skin.folder_name);
        });
        card.appendChild(editButton);

        var loadButton = document.createElement('button');
        loadButton.type = 'button';
        loadButton.className = 'flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-[#f97316] text-white shadow-md shadow-[#f97316]/20 transition-colors hover:bg-[#ea580c]';
        loadButton.setAttribute('aria-label', 'Load ' + skin.name);
        loadButton.innerHTML = '' +
            '<svg viewBox="0 0 16 16" class="h-4 w-4" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
            '<path d="M3 8h8"></path>' +
            '<path d="m8 4 4 4-4 4"></path>' +
            '</svg>';
        loadButton.addEventListener('click', function(e) {
            e.stopPropagation();
            _loadSkinByName(skin.folder_name, null, true);
        });
        titleRow.appendChild(loadButton);
        card.appendChild(titleRow);

        // Selected indicator
        var badge = document.createElement('span');
        badge.dataset.skinBadge = 'true';
        badge.className = 'hidden';
        card.appendChild(badge);

        card.addEventListener('click', function() { selectSkin(skin.folder_name); });
        card.addEventListener('dblclick', function(e) {
            e.preventDefault();
            openSkinEditor(skin.folder_name);
        });
        grid.appendChild(card);
    });

    var importCard = document.createElement('div');
    importCard.id = 'import_skin_card';
    importCard.className = 'flex flex-col items-center justify-center gap-1.5 p-2.5 rounded-xl border-2 border-dashed border-[#565869] transition-all hover:border-[#10a37f] hover:bg-[#10a37f]/5 min-h-0';

    var picker = document.createElement('input');
    picker.type = 'file';
    picker.accept = '.zip,application/zip';
    picker.hidden = true;
    picker.addEventListener('change', function() {
        importSkinArchive(picker.files);
        picker.value = '';
    });
    importCard.appendChild(picker);

    var importButton = document.createElement('button');
    importButton.type = 'button';
    importButton.className = 'flex w-full flex-col items-center gap-1.5 rounded-lg text-xs font-medium text-[#ececf1] focus-visible:outline focus-visible:outline-2 focus-visible:outline-[#10a37f]';
    var plusIcon = document.createElement('span');
    plusIcon.className = 'w-full aspect-square rounded-lg bg-[#0d1117] flex items-center justify-center text-2xl';
    plusIcon.textContent = '+';
    plusIcon.setAttribute('aria-hidden', 'true');
    importButton.appendChild(plusIcon);
    importButton.append('Import Skin ZIP');
    importButton.addEventListener('click', function() { picker.click(); });
    importCard.appendChild(importButton);

    var dropHint = document.createElement('span');
    dropHint.className = 'text-center text-[11px] text-[#a5acc5]';
    dropHint.textContent = 'Or drop ZIP here';
    importCard.appendChild(dropHint);

    importCard.addEventListener('dragover', function(event) {
        if (!Array.from(event.dataTransfer.types).includes('Files')) return;
        event.preventDefault();
        event.dataTransfer.dropEffect = 'copy';
        importCard.style.outline = '2px solid #10a37f';
    });
    importCard.addEventListener('dragleave', function(event) {
        if (!importCard.contains(event.relatedTarget)) importCard.style.outline = '';
    });
    importCard.addEventListener('drop', function(event) {
        event.preventDefault();
        event.stopPropagation();
        importCard.style.outline = '';
        importSkinArchive(event.dataTransfer.files);
    });

    grid.appendChild(importCard);
}

function escapeHtml(s) { var d = document.createElement('div'); d.textContent = s; return d.innerHTML; }

async function selectSkin(folderName) {
    if (_selectedSkin === folderName) {
        closeSkinEditor();
        return;
    }
    _selectedSkin = folderName;
    _updateSkinCardSelectionState();
    closeSkinEditor();
}

async function openSkinEditor(folderName) {
    _setSkinsBusy(true, 'Loading skin editor...');
    var panel = document.getElementById('skin_detail_panel');
    var oracleDetail = document.getElementById('oracle_detail');
    var avatarDetail = document.getElementById('avatar_detail');
    var visDetail = document.getElementById('visualizer_detail');
    var visPromptCallout = document.getElementById('vis_prompt_callout');
    var char3dDetail = document.getElementById('character_3d_detail');
    if (folderName !== _selectedSkin) {
        await selectSkin(folderName);
    }
    var grid = document.getElementById('skins_grid');
    if (grid) grid.classList.add('hidden');
    if (panel) panel.classList.remove('hidden');
    if (oracleDetail) oracleDetail.classList.add('hidden');
    if (avatarDetail) avatarDetail.classList.add('hidden');
    if (visDetail) visDetail.classList.add('hidden');
    if (visPromptCallout) visPromptCallout.classList.add('hidden');
    if (char3dDetail) char3dDetail.classList.add('hidden');
    try {
        await loadSkinSize(folderName);
        await showEditorForSkin(folderName);
    } finally {
        _setSkinsBusy(false);
    }
}

async function loadSkinSize(folderName) {
    try {
        var resp = await fetch('/api/skins/' + encodeURIComponent(folderName) + '/size');
        if (!resp.ok) throw new Error('Failed');
        var data = await resp.json();
        var scale = parseInt(data.sphere_size, 10) || _loadedSkinScale;
        _selectedSkinScale = scale;
        var slider = document.getElementById('skins_oracle_size');
        if (slider) slider.value = scale;
        updateSkinsOracleSizeLabel(scale);
    } catch (e) {
        console.error('Error loading skin size:', e);
    }
}

function closeSkinEditor() {
    var grid = document.getElementById('skins_grid');
    var panel = document.getElementById('skin_detail_panel');
    var oracleDetail = document.getElementById('oracle_detail');
    var avatarDetail = document.getElementById('avatar_detail');
    var visDetail = document.getElementById('visualizer_detail');
    var visPromptCallout = document.getElementById('vis_prompt_callout');
    var char3dDetail = document.getElementById('character_3d_detail');

    if (_visPreviewCanvas && window.DecisionsMistVisualizer) {
        window.DecisionsMistVisualizer.dispose(_visPreviewCanvas);
        _visPreviewCanvas.remove();
        _visPreviewCanvas = null;
    }
    if (_char3dEditorController) {
        try { _char3dEditorController.dispose(); } catch (_) {}
        _char3dEditorController = null;
    }

    if (grid) grid.classList.remove('hidden');
    if (panel) panel.classList.add('hidden');
    if (oracleDetail) oracleDetail.classList.add('hidden');
    if (avatarDetail) avatarDetail.classList.add('hidden');
    if (visDetail) visDetail.classList.add('hidden');
    if (visPromptCallout) visPromptCallout.classList.add('hidden');
    if (char3dDetail) char3dDetail.classList.add('hidden');
    _replaceSkinsUrl('');
    _syncSkinsSectionHeader(false);
}

async function showEditorForSkin(folderName) {
    var skin = _skinsList.find(function(s) { return s.folder_name === folderName; });
    if (!skin) return;

    var panel = document.getElementById('skin_detail_panel');
    var grid = document.getElementById('skins_grid');
    var oracleDetail = document.getElementById('oracle_detail');
    var avatarDetail = document.getElementById('avatar_detail');
    var visDetail = document.getElementById('visualizer_detail');
    var visPromptCallout = document.getElementById('vis_prompt_callout');
    var char3dDetail = document.getElementById('character_3d_detail');

    if (grid) grid.classList.add('hidden');
    panel.classList.remove('hidden');
    _replaceSkinsUrl(folderName);
    _syncSkinsSectionHeader(true, skin.type, skin.name);

    if (folderName === 'oracle') {
        avatarDetail.classList.add('hidden');
        if (visDetail) visDetail.classList.add('hidden');
        if (visPromptCallout) visPromptCallout.classList.add('hidden');
        if (char3dDetail) char3dDetail.classList.add('hidden');
        oracleDetail.classList.remove('hidden');
        document.getElementById('oracle_detail_name').textContent = skin.name;
        await loadOracleEditor(folderName);
    } else if (skin.type === 'visualizer' && visDetail) {
        oracleDetail.classList.add('hidden');
        avatarDetail.classList.add('hidden');
        if (char3dDetail) char3dDetail.classList.add('hidden');
        visDetail.classList.remove('hidden');
        if (visPromptCallout) visPromptCallout.classList.remove('hidden');
        await loadVisualizerEditor(folderName, skin.name);
    } else if (skin.type === '3d' && char3dDetail) {
        oracleDetail.classList.add('hidden');
        avatarDetail.classList.add('hidden');
        if (visDetail) visDetail.classList.add('hidden');
        if (visPromptCallout) visPromptCallout.classList.add('hidden');
        char3dDetail.classList.remove('hidden');
        await loadCharacter3DEditor(folderName, skin.name);
    } else {
        oracleDetail.classList.add('hidden');
        if (visDetail) visDetail.classList.add('hidden');
        if (visPromptCallout) visPromptCallout.classList.add('hidden');
        if (char3dDetail) char3dDetail.classList.add('hidden');
        avatarDetail.classList.remove('hidden');
        await loadAvatarEditor(folderName, skin.name);
    }
}

// ---------------------------------------------------------------------------
// Oracle editor
// ---------------------------------------------------------------------------

async function loadOracleEditor(folderName) {
    try {
        var r = await Promise.all([
            fetch('/api/skins/' + encodeURIComponent(folderName) + '/config'),
            fetch('/api/skins/' + encodeURIComponent(folderName) + '/files'),
            fetch('/api/skins/oracle/background')
        ]);
        if (r.some(function(response) { return !response.ok; })) throw new Error('Failed');
        _editingSkin = folderName;
        _editingSkinConfig = await r[0].json();
        var allFiles = (await r[1].json()).files || [];
        _skinFiles = allFiles;

        // Oracle skin files: numbered animations (webm or gif)
        var skinFiles = allFiles.filter(function(f) {
            var name = f.replace(/\.[^.]+$/, '');
            return /^\d+$/.test(name) && /\.(webm|gif)$/i.test(f);
        });
        skinFiles.sort(function(a, b) {
            var na = parseInt(a.replace(/\.[^.]+$/, ''), 10);
            var nb = parseInt(b.replace(/\.[^.]+$/, ''), 10);
            return (isNaN(na) ? 9999 : na) - (isNaN(nb) ? 9999 : nb);
        });

        var sel = document.getElementById('oracle_gif_select');
        sel.innerHTML = '';
        var cur = (_editingSkinConfig.events && _editingSkinConfig.events.idle) ? _editingSkinConfig.events.idle.animation : '0.webm';
        var background = (await r[2].json()).filename;
        if (skinFiles.includes(background)) cur = background;
        skinFiles.forEach(function(f, i) {
            var o = document.createElement('option');
            o.value = f; o.textContent = 'Background ' + (i + 1);
            if (f === cur) o.selected = true;
            sel.appendChild(o);
        });
        sel.onchange = async function() {
            sel.disabled = true;
            try {
                await saveOracleGif(sel.value);
                cur = sel.value;
                renderSkinsGrid();
            } catch (error) {
                sel.value = cur;
                if (typeof showNotification === 'function') showNotification(error.message, 'error');
            } finally {
                sel.disabled = false;
            }
            previewOracleGif(cur);
        };

        // Ping-pong checkbox
        var ppCb = document.getElementById('oracle_pingpong_checkbox');
        var curPlayback = (_editingSkinConfig.events && _editingSkinConfig.events.idle) ? (_editingSkinConfig.events.idle.playback || 'loop') : 'loop';
        if (ppCb) {
            ppCb.checked = (curPlayback === 'pingpong');
            ppCb.onchange = function() { saveOraclePlayback(this.checked ? 'pingpong' : 'loop'); previewOracleGif(sel.value); renderSkinsGrid(); };
        }

        // Unfocused opacity controls
        var uoCb = document.getElementById('oracle_unfocused_opacity_checkbox');
        var uoSlider = document.getElementById('oracle_unfocused_opacity_slider');
        var uoWrap = document.getElementById('oracle_unfocused_opacity_slider_wrap');
        var uoLabel = document.getElementById('oracle_unfocused_opacity_value');
        var rendering = _editingSkinConfig.rendering || {};
        var uoEnabled = rendering.unfocused_opacity_enabled || false;
        var uoVal = rendering.unfocused_opacity !== undefined ? rendering.unfocused_opacity : 0.5;
        if (uoCb) {
            uoCb.checked = uoEnabled;
            if (uoWrap) uoWrap.classList.toggle('hidden', !uoEnabled);
            uoCb.onchange = function() {
                if (uoWrap) uoWrap.classList.toggle('hidden', !this.checked);
                saveOracleUnfocusedOpacity(this.checked, parseFloat(uoSlider.value) / 100);
            };
        }
        if (uoSlider) {
            uoSlider.value = Math.round(uoVal * 100);
            if (uoLabel) uoLabel.textContent = Math.round(uoVal * 100) + '%';
            uoSlider.oninput = function() { if (uoLabel) uoLabel.textContent = this.value + '%'; };
            uoSlider.onchange = function() { saveOracleUnfocusedOpacity(uoCb.checked, parseFloat(this.value) / 100); };
        }

        previewOracleGif(cur);
        _syncVoicePlayerSwitch();
        await loadVoicePlayerPrefs();
    } catch (e) { console.error('Error loading oracle editor:', e); }
}

function previewOracleGif(filename) {
    var container = document.getElementById('oracle_preview_container');
    var ph = document.getElementById('oracle_preview_placeholder');
    if (!container) return;
    container.style.setProperty('background-color', '#000000', 'important');
    container.classList.remove('bg-black');

    // Remove any existing preview element and enforce black background.
    var oldImg = container.querySelector('img');
    var oldVid = container.querySelector('video');
    var oldKeyedPreview = container.querySelector('[data-skin-video-preview]');
    if (oldImg) oldImg.remove();
    if (oldKeyedPreview) {
        window.DecisionsSkinVideo.dispose(oldKeyedPreview);
        oldKeyedPreview.remove();
        oldVid = null;
    }
    if (oldVid) {
        if (oldVid._ppCleanup) oldVid._ppCleanup();
        if (oldVid._ppEndHandler) oldVid.removeEventListener('ended', oldVid._ppEndHandler);
        if (oldVid._ppRafId) cancelAnimationFrame(oldVid._ppRafId);
        oldVid.remove();
    }

    if (!filename || !_editingSkin) {
        if (ph) {
            ph.style.display = 'block';
            ph.style.color = '#9ca3af';
        }
        return;
    }

    if (ph) ph.style.display = 'none';

    var url = '/api/skins/' + encodeURIComponent(_editingSkin) + '/preview/' + encodeURIComponent(filename);
    var ext = filename.split('.').pop().toLowerCase();
    var isPingPong = (_getOraclePlaybackMode() === 'pingpong');

    if (ext === 'webm') {
        var rendering = (_editingSkinConfig && _editingSkinConfig.rendering) || {};
        var keyedPreview = window.DecisionsSkinVideo.create(
            url, rendering.chroma_key, rendering.chroma_threshold,
            'width:155%; height:155%; object-fit:cover; border-radius:50%'
        );
        _applyPingPongToVideo(keyedPreview._skinPreviewVideo || keyedPreview, isPingPong);
        container.appendChild(keyedPreview);
    } else {
        var img = document.createElement('img');
        img.src = url;
        img.style.cssText = 'width:155%; height:155%; object-fit:cover; border-radius:50%; background:#000000; background-color:#000000;';
        container.appendChild(img);
    }
}

async function saveOracleGif(filename) {
    var response = await fetch('/api/skins/oracle/background', {
        method: 'PUT', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({filename: filename})
    });
    if (!response.ok) {
        var error = await response.json().catch(function() { return {}; });
        throw new Error(error.detail || 'Could not save Oracle background');
    }
    var skin = _skinsList.find(function(item) { return item.folder_name === 'oracle'; });
    if (skin) {
        skin.idle_animation = filename;
        skin.preview_image = null;
    }
}

async function saveOraclePlayback(mode) {
    if (!_editingSkinConfig) return;
    for (var h in _editingSkinConfig.events) _editingSkinConfig.events[h].playback = mode;
    // Update local skins list so grid re-renders correctly
    _skinsList.forEach(function(s) { if (s.folder_name === _editingSkin) s.idle_playback = mode; });
    try {
        await fetch('/api/skins/' + encodeURIComponent(_editingSkin) + '/config', {
            method: 'PUT', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(_editingSkinConfig)
        });
    } catch (e) { console.error(e); }
}

async function saveOracleUnfocusedOpacity(enabled, value) {
    if (!_editingSkinConfig || !_editingSkinConfig.rendering) return;
    _editingSkinConfig.rendering.unfocused_opacity_enabled = enabled;
    _editingSkinConfig.rendering.unfocused_opacity = value;
    try {
        await fetch('/api/skins/' + encodeURIComponent(_editingSkin) + '/config', {
            method: 'PUT', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(_editingSkinConfig)
        });
    } catch (e) { console.error(e); }
}

// ---------------------------------------------------------------------------
// Avatar editor
// ---------------------------------------------------------------------------

async function loadAvatarEditor(folderName, displayName) {
    document.getElementById('avatar_editor_name').textContent = displayName;
    try {
        var r = await Promise.all([
            fetch('/api/skins/' + encodeURIComponent(folderName) + '/config'),
            fetch('/api/skins/' + encodeURIComponent(folderName) + '/files')
        ]);
        if (!r[0].ok || !r[1].ok) throw new Error('Failed');
        _editingSkin = folderName;
        _editingSkinConfig = await r[0].json();
        _skinFiles = (await r[1].json()).files || [];
        renderAvatarHooksTable();
        _syncVoicePlayerSwitch();
        await loadVoicePlayerPrefs();
        _selectedHook = 'idle'; highlightHookRow('idle');
        var idleAnim = (_editingSkinConfig.events && _editingSkinConfig.events.idle) ? _editingSkinConfig.events.idle.animation : null;
        if (idleAnim) previewAnimation(idleAnim);
    } catch (e) { console.error('Error loading avatar editor:', e); }
}

function renderAvatarHooksTable() {
    var tbody = document.getElementById('avatar_hooks_tbody');
    if (!tbody || !_editingSkinConfig) return;
    tbody.innerHTML = '';
    var events = _editingSkinConfig.events || {};
    var webmFiles = _skinFiles.filter(function(filename) {
        return /\.webm$/i.test(filename);
    });
    var lipSync = _editingSkinConfig.lip_sync || null;
    var lipSyncHooks = (lipSync && lipSync.enabled && Array.isArray(lipSync.hooks)) ? lipSync.hooks : [];
    EVENT_HOOKS.forEach(function(hook) {
        var resp = events[hook] || {};
        var tr = document.createElement('tr');
        tr.className = 'border-b border-[#565869]/50 cursor-pointer hover:bg-[#565869]/20 transition-colors';
        tr.dataset.hook = hook;
        tr.addEventListener('click', function(e) {
            if (e.target.tagName === 'SELECT' || e.target.tagName === 'INPUT') return;
            _selectedHook = hook; highlightHookRow(hook);
            var a = events[hook] ? events[hook].animation : null;
            if (a) previewAnimation(a);
        });

        var td1 = document.createElement('td'); td1.className = 'py-2 px-2 text-[#ececf1] text-xs font-mono truncate'; td1.textContent = hook; tr.appendChild(td1);

        var td2 = document.createElement('td'); td2.className = 'py-2 px-2';
        var as = document.createElement('select'); as.className = 'w-full bg-[#0d1117] border border-[#565869] rounded px-2 py-1 text-white text-xs';
        as.dataset.hook = hook; as.dataset.field = 'animation';
        var animationFiles = webmFiles.length ? webmFiles.slice() : _skinFiles.slice();
        if (resp.animation && animationFiles.indexOf(resp.animation) < 0) {
            // Preserve a legacy skin's current static mapping without offering
            // every obsolete still as a choice once animated WebMs exist.
            animationFiles.unshift(resp.animation);
        }
        animationFiles.forEach(function(f) {
            var o = document.createElement('option'); o.value = f;
            o.textContent = f.replace(/\.[^.]+$/, '');
            if (f === resp.animation) o.selected = true; as.appendChild(o);
        });
        as.addEventListener('change', function() { _selectedHook = hook; highlightHookRow(hook); previewAnimation(this.value); });
        td2.appendChild(as); tr.appendChild(td2);

        var td3 = document.createElement('td'); td3.className = 'py-2 px-2';
        var ps = document.createElement('select'); ps.className = 'w-full bg-[#0d1117] border border-[#565869] rounded px-2 py-1 text-white text-xs';
        ps.dataset.hook = hook; ps.dataset.field = 'playback';
        PLAYBACK_MODES.forEach(function(m) { var o = document.createElement('option'); o.value = m; o.textContent = m; if (m === (resp.playback || 'pingpong')) o.selected = true; ps.appendChild(o); });
        td3.appendChild(ps); tr.appendChild(td3);

        var td4 = document.createElement('td'); td4.className = 'py-2 px-2 text-center';
        var lcb = document.createElement('input');
        lcb.type = 'checkbox';
        lcb.dataset.hook = hook;
        lcb.dataset.field = 'lip_sync';
        lcb.setAttribute('aria-label', 'Lip sync for ' + hook);
        lcb.className = 'h-4 w-4 accent-[#f97316] rounded border border-[#565869] bg-[#0d1117] align-middle';
        if (lipSync) {
            lcb.checked = lipSyncHooks.indexOf(hook) >= 0;
            lcb.classList.add('cursor-pointer');
            lcb.title = 'Enable lip-sync mouth movement during ' + hook;
            lcb.addEventListener('change', function() {
                _syncEditingLipSyncFromTable();
            });
        } else {
            lcb.checked = false;
            lcb.disabled = true;
            lcb.classList.add('opacity-40', 'cursor-not-allowed');
            lcb.title = 'No lip-sync mouth rig configured for this skin';
        }
        td4.appendChild(lcb); tr.appendChild(td4);

        tbody.appendChild(tr);
    });
}

function _syncEditingLipSyncFromTable() {
    if (!_editingSkinConfig || !_editingSkinConfig.lip_sync) return null;
    var checkedHooks = [];
    EVENT_HOOKS.forEach(function(hook) {
        var cb = document.querySelector('[data-hook="' + hook + '"][data-field="lip_sync"]');
        if (cb && !cb.disabled && cb.checked) {
            checkedHooks.push(hook);
        }
    });
    var next = JSON.parse(JSON.stringify(_editingSkinConfig.lip_sync));
    if (checkedHooks.length > 0) {
        next.enabled = true;
        next.hooks = checkedHooks;
    } else {
        next.enabled = false;
        if (!Array.isArray(next.hooks) || next.hooks.length === 0) {
            next.hooks = ['talking', 'tts_response'];
        }
    }
    _editingSkinConfig.lip_sync = next;
    return next;
}

function highlightHookRow(hook) {
    document.querySelectorAll('#avatar_hooks_tbody tr').forEach(function(r) {
        r.classList.toggle('bg-[#10a37f]/10', r.dataset.hook === hook);
    });
}

// ---------------------------------------------------------------------------
// Preview
// ---------------------------------------------------------------------------

function previewAnimation(filename) {
    if (!_editingSkin || !filename) { clearPreview(); return; }
    var video = document.getElementById('skin_preview_video');
    var ph = document.getElementById('skin_preview_placeholder');
    var fnEl = document.getElementById('skin_preview_filename');
    var container = document.getElementById('skin_preview_container');
    var oldImg = container ? container.querySelector('img') : null;
    if (oldImg) oldImg.remove();
    var oldKeyedPreview = container ? container.querySelector('[data-skin-video-preview]') : null;
    if (oldKeyedPreview) {
        window.DecisionsSkinVideo.dispose(oldKeyedPreview);
        oldKeyedPreview.remove();
    }
    var url = '/api/skins/' + encodeURIComponent(_editingSkin) + '/preview/' + encodeURIComponent(filename);
    var ext = filename.split('.').pop().toLowerCase();
    var videoExts = ['webm'];
    var imageExts = ['gif', 'webp', 'png', 'jpg', 'jpeg'];
    if (videoExts.indexOf(ext) >= 0) {
        var rendering = (_editingSkinConfig && _editingSkinConfig.rendering) || {};
        if (Array.isArray(rendering.chroma_key) && rendering.chroma_key.length === 3) {
            video.pause(); video.removeAttribute('src'); video.style.display = 'none';
            var keyedPreview = window.DecisionsSkinVideo.create(
                url, rendering.chroma_key, rendering.chroma_threshold,
                'width:100%; height:100%; object-fit:contain'
            );
            container.appendChild(keyedPreview);
        } else {
            video.src = url; video.style.display = 'block';
            video.play().catch(function() {});
        }
        ph.style.display = 'none';
    } else if (imageExts.indexOf(ext) >= 0) {
        video.style.display = 'none'; ph.style.display = 'none';
        var img = document.createElement('img'); img.src = url; img.className = 'w-full h-full object-contain';
        container.appendChild(img);
    } else { clearPreview(); }
    if (fnEl) fnEl.textContent = filename.replace(/\.[^.]+$/, '');
}

function clearPreview() {
    var v = document.getElementById('skin_preview_video');
    var p = document.getElementById('skin_preview_placeholder');
    var f = document.getElementById('skin_preview_filename');
    if (v) { v.src = ''; v.style.display = 'none'; }
    if (p) p.style.display = 'block';
    if (f) f.textContent = '';
    var c = document.getElementById('skin_preview_container');
    if (c) {
        var i = c.querySelector('img'); if (i) i.remove();
        var keyedPreview = c.querySelector('[data-skin-video-preview]');
        if (keyedPreview) {
            window.DecisionsSkinVideo.dispose(keyedPreview);
            keyedPreview.remove();
        }
    }
}

// ---------------------------------------------------------------------------
// Voice player switch (per skin) + player size controls (global)
// ---------------------------------------------------------------------------

var _voicePlayerPrefs = null;

function _paintLockIcon(locked) {
    var btn = document.getElementById('voice_player_lock');
    var shackle = document.getElementById('voice_player_lock_shackle');
    if (btn) {
        btn.setAttribute('aria-pressed', locked ? 'true' : 'false');
        btn.title = locked
            ? 'Locked: the player keeps the proportion you set when the avatar is resized'
            : 'Unlocked: the player keeps its own size when the avatar is resized';
        btn.classList.toggle('bg-[#10a37f]/20', locked);
        btn.classList.toggle('border-[#10a37f]', locked);
    }
    if (shackle) {
        // Open shackle when unlocked.
        shackle.setAttribute('d', locked
            ? 'M8.5 10.5V8a3.5 3.5 0 1 1 7 0v2.5'
            : 'M8.5 10.5V8a3.5 3.5 0 0 1 6.2-2.4');
    }
}

function _stagedAvatarPx() {
    // The avatar slider is staged until Save, so the player readout must use
    // the size being edited, not the one still saved.
    var el = document.getElementById('skins_oracle_size');
    var scale = el ? parseInt(el.value, 10) : NaN;
    if (!scale || isNaN(scale)) scale = _defaultSkinScale;
    return scale * 20;
}

function _visiblePlayerPx(prefs) {
    var px = prefs.player_px || 300;
    if (prefs.locked) {
        px = Math.round(prefs.proportion * _stagedAvatarPx());
        px = Math.max(180, Math.min(760, px));
    }
    return px;
}

function _paintVoicePlayerPrefs(prefs) {
    if (!prefs) return;
    _voicePlayerPrefs = prefs;
    var px = _visiblePlayerPx(prefs);
    px = Math.round(px / 20) * 20;
    var slider = document.getElementById('voice_player_size');
    var value = document.getElementById('voice_player_size_value');
    if (slider) slider.value = String(px);
    if (value) value.textContent = px + 'px';
    _paintLockIcon(!!prefs.locked);
}

function _refreshVoicePlayerSizeIfLocked() {
    if (!_voicePlayerPrefs || !_voicePlayerPrefs.locked) return;
    _paintVoicePlayerPrefs(_voicePlayerPrefs);
}

async function loadVoicePlayerPrefs() {
    try {
        var resp = await fetch('/api/skins/voice-player/prefs');
        if (!resp.ok) throw new Error('Failed to load player size');
        _paintVoicePlayerPrefs(await resp.json());
    } catch (e) { console.error(e); }
}

async function saveVoicePlayerPrefs(patch) {
    try {
        var resp = await fetch('/api/skins/voice-player/prefs', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(patch)
        });
        if (!resp.ok) { var err = await resp.json(); throw new Error(err.detail || 'Failed'); }
        _paintVoicePlayerPrefs(await resp.json());
    } catch (e) {
        console.error(e);
        if (typeof showNotification === 'function') showNotification(e.message, 'error');
    }
}

function bindVoicePlayerSizeControls() {
    var slider = document.getElementById('voice_player_size');
    var lock = document.getElementById('voice_player_lock');
    if (slider && !slider._vpBound) {
        slider._vpBound = true;
        slider.addEventListener('input', function() {
            var value = document.getElementById('voice_player_size_value');
            if (value) value.textContent = this.value + 'px';
        });
        slider.addEventListener('change', function() {
            var px = parseInt(this.value, 10) || 300;
            var locked = _voicePlayerPrefs ? !!_voicePlayerPrefs.locked : true;
            var patch = { px: px };
            if (locked) {
                // Locked means "keep this proportion": derive it from the size
                // the user just chose against the avatar being edited.
                patch.proportion = px / Math.max(1, _stagedAvatarPx());
            }
            saveVoicePlayerPrefs(patch);
        });
    }
    if (lock && !lock._vpBound) {
        lock._vpBound = true;
        lock.addEventListener('click', function() {
            var prefs = _voicePlayerPrefs || {};
            var nowLocked = !prefs.locked;
            var patch = { locked: nowLocked };
            if (nowLocked) {
                // Locking captures the current size as the proportion to keep.
                patch.proportion = (prefs.player_px || 300) / Math.max(1, _stagedAvatarPx());
            } else {
                // Unlocking pins the pill at the size currently on screen.
                var slider = document.getElementById('voice_player_size');
                patch.px = (slider && parseInt(slider.value, 10)) || prefs.player_px || 300;
            }
            saveVoicePlayerPrefs(patch);
        });
    }
}

function _syncVoicePlayerSwitch() {
    var cb = document.getElementById('skin_voice_player_checkbox');
    if (!cb) return;
    var events = (_editingSkinConfig && _editingSkinConfig.events) || {};
    var resp = events.tts_response || events.talking || {};
    cb.checked = !!resp.show_player;
}

async function saveSkinVoicePlayer(enabled) {
    if (!_editingSkin || !_editingSkinConfig) return;
    var events = JSON.parse(JSON.stringify(_editingSkinConfig.events || {}));
    var source = events.tts_response || events.talking || events.idle || {};
    events.tts_response = Object.assign({
        animation: source.animation || 'idle.webm',
        playback: source.playback || 'loop',
        show_chat_bubble: !!source.show_chat_bubble,
        glow: !!source.glow,
        glow_color: source.glow_color || [0, 0, 0],
        glow_speed: source.glow_speed || 1000,
        glow_style: source.glow_style || 'breathing',
        tray_icon: source.tray_icon || 'default'
    }, events.tts_response || {});
    events.tts_response.show_player = !!enabled;
    var payload = {
        type: _editingSkinConfig.type,
        name: _editingSkinConfig.name,
        rendering: _editingSkinConfig.rendering,
        events: events,
        transitions: _editingSkinConfig.transitions || {}
    };
    if (_editingSkinConfig.visualization) {
        payload.visualization = _editingSkinConfig.visualization;
    }
    if (_editingSkinConfig.model_3d) {
        payload.model_3d = _editingSkinConfig.model_3d;
    }
    if (_editingSkinConfig.lip_sync) {
        payload.lip_sync = _editingSkinConfig.lip_sync;
    }
    try {
        var resp = await fetch('/api/skins/' + encodeURIComponent(_editingSkin) + '/config', {
            method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)
        });
        if (!resp.ok) {
            var err = await resp.json();
            throw new Error(err.detail || 'Failed to save voice player switch');
        }
        _editingSkinConfig.events = events;
    } catch (e) {
        console.error(e);
        var cb = document.getElementById('skin_voice_player_checkbox');
        if (cb) cb.checked = !enabled;
        if (typeof showNotification === 'function') showNotification(e.message, 'error');
    }
}

// ---------------------------------------------------------------------------
// Visualizer editor (Mist)
// ---------------------------------------------------------------------------

var _VIS_SLIDER_IDS = [
    'tts_reactivity', 'speed', 'turbulence', 'smoke_density',
    'hue_offset', 'color_saturation', 'hue_shift_speed', 'glow_intensity',
    'trail_decay', 'edge_feather', 'border_thickness', 'scale'
];

var _VIS_COLOR_THEMES = {
    mist: {
        idle_palette: ['#94a3b8', '#cbd5e1', '#64748b', '#e2e8f0'],
        tts_palette: ['#ff00cc', '#00f5ff', '#a855f7', '#ffe600', '#00ff88']
    },
    aurora: {
        idle_palette: ['#2dd4bf', '#38bdf8', '#818cf8', '#34d399'],
        tts_palette: ['#00ff9d', '#00f5ff', '#a855f7', '#38bdf8', '#f472b6']
    },
    cyberpunk: {
        idle_palette: ['#c084fc', '#38bdf8', '#f472b6', '#64748b'],
        tts_palette: ['#ff00cc', '#00f5ff', '#f97316', '#a855f7', '#ffe600']
    },
    ocean: {
        idle_palette: ['#0ea5e9', '#38bdf8', '#1e40af', '#7dd3fc'],
        tts_palette: ['#00f5ff', '#00ff88', '#3b82f6', '#22d3ee', '#818cf8']
    },
    fire: {
        idle_palette: ['#f97316', '#ef4444', '#fbbf24', '#9a3412'],
        tts_palette: ['#ff3d00', '#ffea00', '#ff0080', '#ff9100', '#fffbeb']
    },
    violet: {
        idle_palette: ['#a855f7', '#c084fc', '#6d28d9', '#e9d5ff'],
        tts_palette: ['#ff00cc', '#a855f7', '#f472b6', '#818cf8', '#00f5ff']
    },
    emerald: {
        idle_palette: ['#10b981', '#34d399', '#065f46', '#a7f3d0'],
        tts_palette: ['#00ff88', '#a3e635', '#00f5ff', '#fde047', '#10b981']
    },
    acid: {
        idle_palette: ['#a3e635', '#22d3ee', '#e879f9', '#fde047'],
        tts_palette: ['#39ff14', '#ff00cc', '#00f5ff', '#ffe600', '#ff4d00']
    },
    sunset: {
        idle_palette: ['#fb7185', '#f59e0b', '#a855f7', '#fda4af'],
        tts_palette: ['#ff006e', '#ffbe0b', '#fb5607', '#8338ec', '#ff70a6']
    },
    monochrome: {
        idle_palette: ['#64748b', '#94a3b8', '#cbd5e1', '#f8fafc'],
        tts_palette: ['#94a3b8', '#e2e8f0', '#ffffff', '#cbd5e1']
    }
};

function _defaultVisConfig() {
    return window.DecisionsMistVisualizer
        ? window.DecisionsMistVisualizer.normalizeConfig({})
        : {};
}

function _setVisTab(tabName) {
    var isJson = tabName === 'json';
    var ctrlPanel = document.getElementById('vis_tab_controls');
    var jsonPanel = document.getElementById('vis_tab_json');
    var ctrlBtn = document.getElementById('vis_tab_btn_controls');
    var jsonBtn = document.getElementById('vis_tab_btn_json');
    if (ctrlPanel) ctrlPanel.classList.toggle('hidden', isJson);
    if (jsonPanel) jsonPanel.classList.toggle('hidden', !isJson);
    if (ctrlBtn) {
        ctrlBtn.setAttribute('aria-selected', isJson ? 'false' : 'true');
        ctrlBtn.className = isJson
            ? 'px-3 py-1.5 rounded-md text-sm font-medium bg-[#0d1117] border border-[#565869] text-[#ececf1] hover:border-[#7a7c8c]'
            : 'px-3 py-1.5 rounded-md text-sm font-medium bg-[#f97316] text-white';
    }
    if (jsonBtn) {
        jsonBtn.setAttribute('aria-selected', isJson ? 'true' : 'false');
        jsonBtn.className = isJson
            ? 'px-3 py-1.5 rounded-md text-sm font-medium bg-[#f97316] text-white'
            : 'px-3 py-1.5 rounded-md text-sm font-medium bg-[#0d1117] border border-[#565869] text-[#ececf1] hover:border-[#7a7c8c]';
    }
}

function _syncVisControlsFromConfig(vis, skipJsonTextarea) {
    if (!vis) return;
    var modeEl = document.getElementById('vis_mode');
    var shapeEl = document.getElementById('vis_shape');
    var styleEl = document.getElementById('vis_tts_style');
    var bgModeEl = document.getElementById('vis_bg_mode');
    var bgColorEl = document.getElementById('vis_bg_color');
    var bgColorWrap = document.getElementById('vis_bg_color_wrap');
    var themeEl = document.getElementById('vis_color_theme');
    var psychEl = document.getElementById('vis_psychedelic');

    if (modeEl) modeEl.value = vis.mode || 'mist';
    if (shapeEl) shapeEl.value = vis.shape || 'freeform';
    if (styleEl) styleEl.value = vis.tts_style || 'bloom';
    if (themeEl) themeEl.value = _VIS_COLOR_THEMES[vis.color_theme] ? vis.color_theme : (vis.color_theme === 'custom' ? 'custom' : 'mist');
    if (bgModeEl) bgModeEl.value = vis.background_mode || 'transparent';
    if (bgColorEl) bgColorEl.value = vis.background_color || '#070913';
    if (bgColorWrap) bgColorWrap.classList.toggle('opacity-40', (vis.background_mode || 'transparent') !== 'fixed');
    if (psychEl) psychEl.checked = vis.psychedelic_mode !== false;

    _VIS_SLIDER_IDS.forEach(function(key) {
        var el = document.getElementById('vis_' + key);
        var valEl = document.getElementById('vis_' + key + '_val');
        if (el && vis[key] !== undefined) {
            el.value = String(vis[key]);
            if (valEl) {
                var formatted = Number(vis[key]).toFixed(2).replace(/\.00$/, '').replace(/(\.\d)0$/, '$1');
                valEl.textContent = key === 'hue_offset' ? (Math.round(Number(vis[key])) + '°') : formatted;
            }
        }
    });

    if (!skipJsonTextarea) {
        var jsonEl = document.getElementById('vis_json_editor');
        var errEl = document.getElementById('vis_json_error');
        if (jsonEl) jsonEl.value = JSON.stringify(vis, null, 2);
        if (errEl) { errEl.textContent = ''; errEl.classList.add('hidden'); }
    }

    if (_visPreviewCanvas && _visPreviewCanvas._mistController) {
        _visPreviewCanvas._mistController.setConfig(vis);
    }
}

function _syncGridVisualizerCard(folderName, vis) {
    if (!folderName || !vis) return;
    var skin = _skinsList.find(function(item) { return item.folder_name === folderName; });
    if (skin) {
        skin.visualization = JSON.parse(JSON.stringify(vis));
    }
    var card = document.querySelector('#skins_grid [data-folder="' + folderName + '"] canvas[data-mist-visualizer]');
    if (card && card._mistController) {
        card._mistController.setConfig(vis);
    }
}

function _applyVisUpdate(patch, skipJsonTextarea) {
    if (!_editingSkinConfig) return;
    var current = _editingSkinConfig.visualization || _defaultVisConfig();
    var next = Object.assign({}, current, patch || {});
    if (window.DecisionsMistVisualizer) {
        next = window.DecisionsMistVisualizer.normalizeConfig(next);
    }
    _editingSkinConfig.visualization = next;
    if (_editingSkinConfig.rendering && next.shape) {
        _editingSkinConfig.rendering.shape = next.shape;
    }
    _syncVisControlsFromConfig(next, skipJsonTextarea);
    _syncGridVisualizerCard(_editingSkin, next);
}

function _bindVisualizerEditorControls() {
    if (_visEditorBound) return;
    _visEditorBound = true;

    var ctrlBtn = document.getElementById('vis_tab_btn_controls');
    var jsonBtn = document.getElementById('vis_tab_btn_json');
    if (ctrlBtn) ctrlBtn.addEventListener('click', function() { _setVisTab('controls'); });
    if (jsonBtn) jsonBtn.addEventListener('click', function() { _setVisTab('json'); });

    var bindSelect = function(id, key) {
        var el = document.getElementById(id);
        if (!el) return;
        el.addEventListener('change', function() {
            var patch = {};
            patch[key] = el.value;
            if (key === 'shape') {
                patch.aspect_ratio = el.value === 'oval' ? 1.45 : 1.0;
            }
            _applyVisUpdate(patch);
        });
    };
    bindSelect('vis_mode', 'mode');
    bindSelect('vis_shape', 'shape');
    bindSelect('vis_tts_style', 'tts_style');
    bindSelect('vis_bg_mode', 'background_mode');

    var themeEl = document.getElementById('vis_color_theme');
    if (themeEl) {
        themeEl.addEventListener('change', function() {
            var key = themeEl.value;
            var preset = _VIS_COLOR_THEMES[key];
            if (preset) {
                _applyVisUpdate({
                    color_theme: key,
                    idle_palette: preset.idle_palette.slice(),
                    tts_palette: preset.tts_palette.slice()
                });
            } else {
                _applyVisUpdate({ color_theme: key });
            }
        });
    }

    var bgColorEl = document.getElementById('vis_bg_color');
    if (bgColorEl) {
        bgColorEl.addEventListener('input', function() {
            _applyVisUpdate({ background_color: bgColorEl.value, background_mode: 'fixed' });
        });
    }

    var psychEl = document.getElementById('vis_psychedelic');
    if (psychEl) {
        psychEl.addEventListener('change', function() {
            _applyVisUpdate({ psychedelic_mode: psychEl.checked });
        });
    }

    _VIS_SLIDER_IDS.forEach(function(key) {
        var el = document.getElementById('vis_' + key);
        if (!el) return;
        el.addEventListener('input', function() {
            var patch = {};
            patch[key] = parseFloat(el.value);
            _applyVisUpdate(patch);
        });
    });

    var jsonEl = document.getElementById('vis_json_editor');
    if (jsonEl) {
        jsonEl.addEventListener('input', function() {
            var errEl = document.getElementById('vis_json_error');
            try {
                var parsed = JSON.parse(jsonEl.value);
                if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
                    throw new Error('Visualization config must be a JSON object.');
                }
                if (errEl) { errEl.textContent = ''; errEl.classList.add('hidden'); }
                _applyVisUpdate(parsed, true);
            } catch (err) {
                if (errEl) {
                    errEl.textContent = err.message || 'Invalid JSON';
                    errEl.classList.remove('hidden');
                }
            }
        });
    }

    var ttsBtn = document.getElementById('vis_test_tts_btn');
    if (ttsBtn) {
        ttsBtn.addEventListener('click', function() {
            if (!_visPreviewCanvas || !_visPreviewCanvas._mistController) return;
            var next = !_visPreviewCanvas._mistController.isSpeaking();
            _visPreviewCanvas._mistController.setSpeaking(next);
            ttsBtn.setAttribute('aria-pressed', next ? 'true' : 'false');
            ttsBtn.textContent = next ? 'Stop preview' : 'Preview voice';
            ttsBtn.classList.toggle('border-[#f97316]', next);
            ttsBtn.classList.toggle('bg-[#f97316]/20', next);
        });
    }

    var resetBtn = document.getElementById('vis_reset_defaults_btn');
    if (resetBtn) {
        resetBtn.addEventListener('click', function() {
            _applyVisUpdate(_defaultVisConfig());
            var statusEl = document.getElementById('vis_prompt_status');
            if (statusEl) {
                statusEl.textContent = 'Reset to default Mist configuration.';
                statusEl.classList.remove('hidden');
            }
        });
    }

    var promptInput = document.getElementById('vis_prompt_input');
    var promptBtn = document.getElementById('vis_prompt_apply');
    var runPrompt = async function() {
        if (!_editingSkin || !promptInput) return;
        var text = (promptInput.value || '').trim();
        if (!text) return;
        var statusEl = document.getElementById('vis_prompt_status');
        if (promptBtn) {
            promptBtn.disabled = true;
            promptBtn.textContent = 'Applying...';
        }
        try {
            var resp = await fetch('/api/skins/' + encodeURIComponent(_editingSkin) + '/prompt-config', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    prompt: text,
                    current_visualization: _editingSkinConfig ? _editingSkinConfig.visualization : null
                })
            });
            var body = await resp.json().catch(function() { return {}; });
            if (!resp.ok) throw new Error(body.detail || 'Could not apply prompt');
            if (body.visualization) {
                _applyVisUpdate(body.visualization);
            }
            if (statusEl) {
                statusEl.textContent = body.summary || 'Updated Mist configuration.';
                statusEl.classList.remove('hidden');
            }
        } catch (err) {
            if (statusEl) {
                statusEl.textContent = err.message || 'Could not apply prompt.';
                statusEl.classList.remove('hidden');
            }
        } finally {
            if (promptBtn) {
                promptBtn.disabled = false;
                promptBtn.textContent = 'Apply prompt';
            }
        }
    };
    if (promptBtn) promptBtn.addEventListener('click', runPrompt);
    if (promptInput) {
        promptInput.addEventListener('keydown', function(e) {
            if (e.key === 'Enter') { e.preventDefault(); runPrompt(); }
        });
    }
}

async function loadVisualizerEditor(folderName, displayName) {
    _bindVisualizerEditorControls();
    var titleEl = document.getElementById('vis_editor_name');
    if (titleEl) titleEl.textContent = displayName || 'Mist';
    _setVisTab('controls');
    try {
        var resp = await fetch('/api/skins/' + encodeURIComponent(folderName) + '/config');
        if (!resp.ok) throw new Error('Failed to load visualizer config');
        _editingSkin = folderName;
        _editingSkinConfig = await resp.json();
        var vis = _editingSkinConfig.visualization || _defaultVisConfig();
        _editingSkinConfig.visualization = window.DecisionsMistVisualizer
            ? window.DecisionsMistVisualizer.normalizeConfig(vis)
            : vis;

        var stage = document.getElementById('vis_preview_stage');
        if (stage && window.DecisionsMistVisualizer) {
            if (_visPreviewCanvas) {
                window.DecisionsMistVisualizer.dispose(_visPreviewCanvas);
                _visPreviewCanvas.remove();
            }
            _visPreviewCanvas = window.DecisionsMistVisualizer.create(_editingSkinConfig.visualization, {
                size: 224,
                interactive: true,
                style: 'width:100%; height:100%; display:block;'
            });
            stage.innerHTML = '';
            stage.appendChild(_visPreviewCanvas);
        }

        var ttsBtn = document.getElementById('vis_test_tts_btn');
        if (ttsBtn) {
            ttsBtn.setAttribute('aria-pressed', 'false');
            ttsBtn.textContent = 'Preview voice';
            ttsBtn.classList.remove('border-[#f97316]', 'bg-[#f97316]/20');
        }
        var statusEl = document.getElementById('vis_prompt_status');
        if (statusEl) { statusEl.textContent = ''; statusEl.classList.add('hidden'); }

        _syncVisControlsFromConfig(_editingSkinConfig.visualization);
        _syncVoicePlayerSwitch();
        await loadVoicePlayerPrefs();
    } catch (e) {
        console.error('Error loading visualizer editor:', e);
    }
}

async function _persistVisualizerConfig(showToast) {
    if (!_editingSkin || !_editingSkinConfig) return;
    var errEl = document.getElementById('vis_json_error');
    if (errEl && !errEl.classList.contains('hidden')) {
        throw new Error('Fix JSON errors before saving.');
    }
    var payload = {
        type: _editingSkinConfig.type,
        name: _editingSkinConfig.name,
        rendering: _editingSkinConfig.rendering,
        events: _editingSkinConfig.events,
        transitions: _editingSkinConfig.transitions || {},
        visualization: _editingSkinConfig.visualization
    };
    var resp = await fetch('/api/skins/' + encodeURIComponent(_editingSkin) + '/config', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
    });
    if (!resp.ok) {
        var err = await resp.json().catch(function() { return {}; });
        throw new Error(err.detail || 'Failed to save visualizer config');
    }
    _syncGridVisualizerCard(_editingSkin, _editingSkinConfig.visualization);
    if (showToast && typeof showNotification === 'function') showNotification('Saved', 'success');
}

// ---------------------------------------------------------------------------
// 3D Character editor (minimal)
// ---------------------------------------------------------------------------

function _bindCharacter3DEditorControls() {
    if (_char3dEditorBound) return;
    _char3dEditorBound = true;

    var voiceBtn = document.getElementById('char3d_test_voice_btn');
    if (voiceBtn) {
        voiceBtn.addEventListener('click', function() {
            if (!_char3dEditorController) return;
            var next = !_char3dEditorController.isSpeaking();
            _char3dEditorController.setSpeaking(next);
            voiceBtn.setAttribute('aria-pressed', next ? 'true' : 'false');
            voiceBtn.textContent = next ? 'Stop preview' : 'Preview voice';
            voiceBtn.classList.toggle('border-[#f97316]', next);
            voiceBtn.classList.toggle('bg-[#f97316]/20', next);
        });
    }

    var blinkBtn = document.getElementById('char3d_blink_btn');
    if (blinkBtn) {
        blinkBtn.addEventListener('click', function() {
            if (_char3dEditorController) _char3dEditorController.triggerBlink();
        });
    }

    var framingSel = document.getElementById('char3d_framing_select');
    if (framingSel) {
        framingSel.addEventListener('change', function() {
            if (_char3dEditorController) _char3dEditorController.setFraming(framingSel.value);
        });
    }
}

async function loadCharacter3DEditor(folderName) {
    _bindCharacter3DEditorControls();
    try {
        var resp = await fetch('/api/skins/' + encodeURIComponent(folderName) + '/config');
        if (!resp.ok) throw new Error('Failed to load 3D skin config');
        _editingSkin = folderName;
        _editingSkinConfig = await resp.json();

        var stage = document.getElementById('char3d_preview_stage');
        var modelFile = _editingSkinConfig.model_3d || 'character.glb';
        var modelUrl = '/api/skins/' + encodeURIComponent(folderName) + '/preview/' + encodeURIComponent(modelFile);
        if (_char3dEditorController) {
            try { _char3dEditorController.dispose(); } catch (_) {}
            _char3dEditorController = null;
        }
        var framingSel = document.getElementById('char3d_framing_select');
        if (framingSel) framingSel.value = 'bust';
        var voiceBtn = document.getElementById('char3d_test_voice_btn');
        if (voiceBtn) {
            voiceBtn.setAttribute('aria-pressed', 'false');
            voiceBtn.textContent = 'Preview voice';
            voiceBtn.classList.remove('border-[#f97316]', 'bg-[#f97316]/20');
        }
        if (stage) {
            (function tryMount(attempts) {
                if (window.DecisionsCharacter3D && window.DecisionsCharacter3D.mount) {
                    _char3dEditorController = window.DecisionsCharacter3D.mount(stage, {
                        modelUrl: modelUrl,
                        framing: 'bust',
                        interactive: true,
                        size: 288
                    });
                } else if (attempts > 0) {
                    setTimeout(function() { tryMount(attempts - 1); }, 80);
                }
            })(25);
        }

        _syncVoicePlayerSwitch();
        await loadVoicePlayerPrefs();
    } catch (e) {
        console.error('Error loading 3D character editor:', e);
    }
}

// ---------------------------------------------------------------------------
// Save avatar config
// ---------------------------------------------------------------------------

async function _persistAvatarConfig(showToast) {
    if (!_editingSkin || !_editingSkinConfig) return;
    var events = {};
    EVENT_HOOKS.forEach(function(hook) {
        var aEl = document.querySelector('[data-hook="' + hook + '"][data-field="animation"]');
        var pEl = document.querySelector('[data-hook="' + hook + '"][data-field="playback"]');
        if (!aEl) return;
        var ex = (_editingSkinConfig.events && _editingSkinConfig.events[hook]) || {};
        events[hook] = {
            animation: aEl.value, playback: pEl ? pEl.value : 'pingpong',
            show_player: ex.show_player || false, show_chat_bubble: ex.show_chat_bubble || false,
            glow: ex.glow || false, glow_color: ex.glow_color || [0,0,0],
            glow_speed: ex.glow_speed || 1000, glow_style: ex.glow_style || 'breathing',
            tray_icon: ex.tray_icon || 'default'
        };
    });
    var payload = { type: _editingSkinConfig.type, name: _editingSkinConfig.name,
        rendering: _editingSkinConfig.rendering, events: events,
        transitions: _editingSkinConfig.transitions || {} };
    if (_editingSkinConfig.lip_sync) {
        payload.lip_sync = _syncEditingLipSyncFromTable() || _editingSkinConfig.lip_sync;
    }
    try {
        var resp = await fetch('/api/skins/' + encodeURIComponent(_editingSkin) + '/config', {
            method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)
        });
        if (!resp.ok) { var err = await resp.json(); throw new Error(err.detail || 'Failed'); }
        if (showToast && typeof showNotification === 'function') showNotification('Saved', 'success');
    } catch (e) { console.error(e); }
}

async function saveAvatarConfig() {
    await _persistAvatarConfig(true);
}

// ---------------------------------------------------------------------------
// Size slider
// ---------------------------------------------------------------------------

function updateSkinsOracleSizeLabel(v) {
    var el = document.getElementById('skins_oracle_size_value');
    if (el) el.textContent = (parseInt(v, 10) * 20) + 'px';
}

function setupSkinsSliders() {
    var slider = document.getElementById('skins_oracle_size');
    if (slider) {
        slider.addEventListener('input', function() {
            var scale = parseInt(this.value, 10) || _selectedSkinScale;
            _selectedSkinScale = scale;
            updateSkinsOracleSizeLabel(scale);
            _refreshVoicePlayerSizeIfLocked();
            if ((_selectedSkin || _loadedSkin) === _loadedSkin) {
                fetch('/api/oracle/size', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({ sphere_size: scale })
                }).then(function(resp) {
                    if (resp.ok) _loadedSkinScale = scale;
                }).catch(function(e) { console.error(e); });
            }
        });
        slider.addEventListener('change', function() {
            var scale = parseInt(this.value, 10) || _selectedSkinScale;
            _selectedSkinScale = scale;
            updateSkinsOracleSizeLabel(scale);
        });
    }
}

// ---------------------------------------------------------------------------
// Avatar Pack Hub (on-demand downloadable skins)
// ---------------------------------------------------------------------------

function _formatPackSize(bytes) {
    if (!bytes || bytes <= 0) return '';
    return (bytes / 1000000).toFixed(1) + ' MB';
}

function loadAvatarHub() {
    var section = document.getElementById('avatar_hub_section');
    var grid = document.getElementById('avatar_hub_grid');
    var statusEl = document.getElementById('avatar_hub_status');
    if (!section || !grid) return;

    fetch('/api/skins/hub')
        .then(function(r) { return r.ok ? r.json() : null; })
        .then(function(data) {
            if (!data || !data.available || !Array.isArray(data.packs) || data.packs.length === 0) {
                section.classList.add('hidden');
                return;
            }
            var downloadable = data.packs.filter(function(p) { return !p.builtin; });
            if (downloadable.length === 0) {
                section.classList.add('hidden');
                return;
            }
            section.classList.remove('hidden');
            grid.innerHTML = '';
            downloadable.forEach(function(pack) {
                var card = document.createElement('div');
                card.className = 'flex items-center justify-between gap-3 rounded-lg border border-[#565869] bg-[#0d1117] px-3 py-2.5';

                var meta = document.createElement('div');
                meta.className = 'min-w-0';
                var title = document.createElement('div');
                title.className = 'text-sm font-medium text-white truncate';
                title.textContent = pack.name || pack.slug;
                var sub = document.createElement('div');
                sub.className = 'text-xs text-[#a5acc5]';
                sub.textContent = _formatPackSize(pack.bytes);
                meta.appendChild(title);
                if (sub.textContent) meta.appendChild(sub);

                var btn = document.createElement('button');
                btn.type = 'button';
                btn.dataset.hubSlug = pack.slug;
                if (pack.installed) {
                    btn.className = 'flex-shrink-0 px-2.5 py-1 rounded-md text-xs font-medium border border-[#565869] text-[#ececf1] hover:border-red-400 hover:text-red-300 transition-colors';
                    btn.textContent = 'Remove';
                    btn.addEventListener('click', function() {
                        btn.disabled = true;
                        btn.textContent = 'Removing...';
                        fetch('/api/skins/hub/' + encodeURIComponent(pack.slug), { method: 'DELETE' })
                            .then(function(resp) {
                                if (!resp.ok) throw new Error('Remove failed');
                                if (statusEl) statusEl.textContent = 'Removed ' + (pack.name || pack.slug);
                                loadSkinsSettings();
                                loadAvatarHub();
                            })
                            .catch(function() {
                                btn.disabled = false;
                                btn.textContent = 'Remove';
                                if (statusEl) statusEl.textContent = 'Could not remove pack.';
                            });
                    });
                } else {
                    btn.className = 'flex-shrink-0 px-2.5 py-1 rounded-md text-xs font-medium bg-[#f97316] text-white hover:bg-[#ea580c] transition-colors';
                    btn.textContent = 'Install';
                    btn.addEventListener('click', function() {
                        btn.disabled = true;
                        btn.textContent = 'Installing...';
                        if (statusEl) statusEl.textContent = 'Downloading ' + (pack.name || pack.slug) + '...';
                        fetch('/api/skins/hub/' + encodeURIComponent(pack.slug) + '/install', { method: 'POST' })
                            .then(function(resp) {
                                if (!resp.ok) throw new Error('Install failed');
                                if (statusEl) statusEl.textContent = 'Installed ' + (pack.name || pack.slug);
                                loadSkinsSettings();
                                loadAvatarHub();
                            })
                            .catch(function() {
                                btn.disabled = false;
                                btn.textContent = 'Install';
                                if (statusEl) statusEl.textContent = 'Download failed.';
                            });
                    });
                }

                card.appendChild(meta);
                card.appendChild(btn);
                grid.appendChild(card);
            });
        })
        .catch(function() {
            section.classList.add('hidden');
        });
}

// ---------------------------------------------------------------------------
// Init
// ---------------------------------------------------------------------------

function _initSkins() {
    var grid = document.getElementById('skins_grid');
    if (!grid || grid.dataset.initialized === '1') return;
    grid.dataset.initialized = '1';
    loadSkinsSettings(); loadAvatarHub(); setupSkinsSliders(); bindSkinVoicePlayerSwitch();
    bindVoicePlayerSizeControls(); loadVoicePlayerPrefs();
    var saveBtn = document.getElementById('skin_detail_save');
    if (saveBtn) saveBtn.addEventListener('click', function() { _saveSkinEditorState(true); });
    var loadBtn = document.getElementById('skin_detail_load');
    if (loadBtn) loadBtn.addEventListener('click', saveSkinsSettings);
    var exportBtn = document.getElementById('skin_detail_export');
    if (exportBtn) exportBtn.addEventListener('click', exportCurrentSkin);
    var backBtn = document.getElementById('skin_detail_back');
    if (backBtn) backBtn.addEventListener('click', closeSkinEditor);
    var sectionBackBtn = document.getElementById('skins_section_back');
    if (sectionBackBtn) sectionBackBtn.addEventListener('click', closeSkinEditor);
    _syncSkinsSectionHeader(false);
}

if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', _initSkins);
else _initSkins();

window.loadSkinsSettings = loadSkinsSettings;
window.saveSkinsSettings = saveSkinsSettings;
