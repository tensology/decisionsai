/**
 * WhatsApp Snapshot Ticket Preview & Compose Modal (extracted from workflows.js).
 */
(function () {
    function create(__wf) {
    var workflowWhatsappProgressTimer = null;
    var workflowWhatsappProgressValue = 8;
    var workflowWhatsappTicketDraft = null;

    function api() { return __wf.api.apply(null, arguments); }
    function esc() { return __wf.esc.apply(null, arguments); }
    function loadWorkflowBoardTickets() { return __wf.loadWorkflowBoardTickets.apply(null, arguments); }
    function loadWorkflowTicketQueue() { return __wf.loadWorkflowTicketQueue.apply(null, arguments); }
    function refreshWorkflowCliTabIfVisible() { return __wf.refreshWorkflowCliTabIfVisible.apply(null, arguments); }
    function snack() { return __wf.snack.apply(null, arguments); }

    function stopWorkflowWhatsappProgress(finalValue) {
        if (workflowWhatsappProgressTimer) {
            clearInterval(workflowWhatsappProgressTimer);
            workflowWhatsappProgressTimer = null;
        }
        if (typeof finalValue === "number") {
            workflowWhatsappProgressValue = finalValue;
            var bar = document.getElementById("wf-wa-ticket-loading-bar");
            if (bar) bar.style.width = Math.max(0, Math.min(100, finalValue)) + "%";
        }
    }

    function updateWorkflowWhatsappProgress(step, detail, value) {
        var titleEl = document.getElementById("wf-wa-ticket-loading-title");
        var detailEl = document.getElementById("wf-wa-ticket-loading-detail");
        var stepEl = document.getElementById("wf-wa-ticket-loading-step");
        var bar = document.getElementById("wf-wa-ticket-loading-bar");
        if (titleEl) titleEl.textContent = step || "Preparing WhatsApp Ticket...";
        if (detailEl && detail) detailEl.textContent = detail;
        if (stepEl) stepEl.textContent = step || "Working";
        if (typeof value === "number") workflowWhatsappProgressValue = value;
        if (bar) bar.style.width = Math.max(4, Math.min(96, workflowWhatsappProgressValue)) + "%";
    }

    function startWorkflowWhatsappProgress(step, detail, value) {
        stopWorkflowWhatsappProgress();
        workflowWhatsappProgressValue = typeof value === "number" ? value : 8;
        updateWorkflowWhatsappProgress(step, detail, workflowWhatsappProgressValue);
        workflowWhatsappProgressTimer = setInterval(function () {
            var cap = workflowWhatsappProgressValue < 40 ? 68 : 92;
            if (workflowWhatsappProgressValue < cap) {
                workflowWhatsappProgressValue += workflowWhatsappProgressValue < 40 ? 3 : 1;
                updateWorkflowWhatsappProgress(step, detail, workflowWhatsappProgressValue);
            }
        }, 900);
    }

    function setWorkflowWhatsappTicketLoading(isLoading, detail, step, progress) {
        var overlay = document.getElementById("wf-wa-ticket-loading");
        var saveBtn = document.getElementById("wf-wa-ticket-save");
        if (overlay) overlay.classList.toggle("hidden", !isLoading);
        if (isLoading) {
            if (!workflowWhatsappProgressTimer) startWorkflowWhatsappProgress(step || "Preparing WhatsApp Ticket...", detail || "Working through WhatsApp context.", progress);
            else updateWorkflowWhatsappProgress(step || "Preparing WhatsApp Ticket...", detail || "Working through WhatsApp context.", progress);
        } else {
            stopWorkflowWhatsappProgress(100);
        }
        if (saveBtn) {
            saveBtn.disabled = !!isLoading;
            saveBtn.classList.toggle("opacity-60", !!isLoading);
            saveBtn.classList.toggle("cursor-wait", !!isLoading);
        }
    }

    function closeWorkflowWhatsappTicketModal() {
        var modal = document.getElementById("wf-wa-ticket-modal");
        if (modal) modal.classList.add("hidden");
        workflowWhatsappTicketDraft = null;
        setWorkflowWhatsappLoadOlderVisible(false);
        setWorkflowWhatsappTicketLoading(false);
    }

    function workflowWhatsappQualityText(quality) {
        if (!quality || typeof quality.score === "undefined") return "";
        var bits = ["quality " + quality.score + "/100"];
        var issueCount = Array.isArray(quality.issues) ? quality.issues.length : 0;
        var warningCount = Array.isArray(quality.warnings) ? quality.warnings.length : 0;
        if (issueCount) bits.push(issueCount + " issue" + (issueCount === 1 ? "" : "s"));
        if (warningCount) bits.push(warningCount + " warning" + (warningCount === 1 ? "" : "s"));
        return bits.join(", ");
    }

    function whatsappMediaUrl(item) {
        return item && (item.preview_url || item.media_path || item.download_url || item.local_preview_url || item.url || "");
    }

    function workflowWhatsappMediaKind(item) {
        item = item || {};
        var type = String(item.media_type || "").toLowerCase();
        var mime = String(item.media_mime_type || "").toLowerCase();
        var name = String(item.media_filename || whatsappMediaUrl(item) || "").toLowerCase();
        if (type === "photo" || type === "image" || mime.indexOf("image/") === 0 || /\.(png|jpe?g|webp|gif|bmp|heic|heif)$/i.test(name)) return "image";
        if (type === "audio" || type === "voice" || type === "ptt" || mime.indexOf("audio/") === 0 || /\.(ogg|mp3|m4a|opus|wav|webm)$/i.test(name)) return "audio";
        if (type === "video" || mime.indexOf("video/") === 0 || /\.(mp4|webm|mov|m4v|3gp)$/i.test(name)) return "video";
        if (mime === "application/pdf" || /\.pdf$/i.test(name)) return "pdf";
        if (mime.indexOf("text/") === 0 || /\.(md|markdown|txt|csv|json|log|xml|yaml|yml)$/i.test(name)) return "text";
        return "file";
    }

    function workflowWhatsappMediaIcon(kind) {
        if (kind === "image") return "photo";
        if (kind === "audio") return "audio";
        if (kind === "video") return "video";
        if (kind === "pdf") return "PDF";
        if (kind === "text") return "TXT";
        return "file";
    }

    function closeWorkflowWhatsappMediaPreview() {
        var modal = document.getElementById("wf-wa-media-preview-modal");
        if (modal) modal.classList.add("hidden");
    }

    function openWorkflowWhatsappMediaPreview(item) {
        item = item || {};
        var modal = document.getElementById("wf-wa-media-preview-modal");
        var body = document.getElementById("wf-wa-media-preview-body");
        var title = document.getElementById("wf-wa-media-preview-title");
        var meta = document.getElementById("wf-wa-media-preview-meta");
        var url = whatsappMediaUrl(item);
        if (!modal || !body || !url) return;
        if (title) title.textContent = item.media_filename || "WhatsApp media";
        if (meta) meta.textContent = [item.sender || "", item.timestamp || "", item.media_type || ""].filter(Boolean).join(" / ");
        var kind = workflowWhatsappMediaKind(item);
        if (kind === "image") {
            body.innerHTML = '<img src="' + esc(url) + '" alt="' + esc(item.media_filename || "WhatsApp image") + '" class="max-w-full max-h-[70vh] object-contain rounded border border-white/10">';
        } else if (kind === "audio") {
            body.innerHTML = '<audio controls class="w-full" src="' + esc(url) + '"></audio>';
        } else if (kind === "video") {
            body.innerHTML = '<video controls class="max-w-full max-h-[70vh] rounded border border-white/10" src="' + esc(url) + '"></video>';
        } else if (kind === "pdf") {
            body.innerHTML = '<iframe src="' + esc(url) + '" class="w-full min-h-[70vh] rounded border border-white/10 bg-white"></iframe>';
        } else if (kind === "text") {
            body.innerHTML = '<div class="w-full rounded border border-white/10 bg-black/20 p-3 text-xs text-gray-400">Loading attachment...</div>';
            fetch(url)
                .then(function (resp) {
                    if (!resp.ok) throw new Error("Could not load attachment");
                    return resp.text();
                })
                .then(function (text) {
                    body.innerHTML = '<pre class="w-full max-h-[70vh] overflow-auto whitespace-pre-wrap rounded border border-white/10 bg-black/30 p-3 text-xs text-gray-200">' + esc(text) + '</pre>';
                })
                .catch(function () {
                    body.innerHTML = '<a class="text-blue-300 hover:text-blue-200 underline" href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">Open attachment</a>';
                });
        } else {
            body.innerHTML = '<a class="text-blue-300 hover:text-blue-200 underline" href="' + esc(url) + '" target="_blank" rel="noopener noreferrer">Open attachment</a>';
        }
        modal.classList.remove("hidden");
    }

    function renderWorkflowWhatsappTicketMedia(media) {
        var container = document.getElementById("wf-wa-ticket-media");
        if (!container) return;
        media = Array.isArray(media) ? media : [];
        if (!media.length) {
            container.innerHTML = "";
            return;
        }
        var html = '<div class="text-sm text-gray-400">WhatsApp media that will be attached to the ticket</div>';
        media.forEach(function (item, idx) {
            var kind = workflowWhatsappMediaKind(item);
            var url = whatsappMediaUrl(item);
            var clickable = !!url;
            html += '<button type="button" class="wf-wa-media-preview-btn w-full flex items-center gap-2 p-2 bg-[#0a1030] rounded border border-white/10 text-left transition-colors" data-media-index="' + idx + '"' + (clickable ? "" : " disabled") + '>';
            if (kind === "image" && url) {
                html += '<img src="' + esc(url) + '" class="w-12 h-12 object-cover rounded border border-white/10 bg-black/20" alt="' + esc(item.media_filename || "WhatsApp image") + '" loading="lazy" onerror="this.replaceWith(Object.assign(document.createElement(\'div\'),{className:\'w-12 h-12 flex items-center justify-center bg-white/5 rounded text-[10px] text-gray-400 border border-white/10\',textContent:\'photo\'}))">';
            } else {
                html += '<div class="w-12 h-12 flex items-center justify-center bg-white/5 rounded border border-white/10 text-[10px] text-gray-400">' + esc(workflowWhatsappMediaIcon(kind)) + '</div>';
            }
            var sub = [item.media_type || kind || "media", item.media_mime_type || "", item.sender || "", item.timestamp || ""].filter(Boolean).join(" / ");
            html += '<div class="flex-1 min-w-0"><div class="text-sm text-white truncate">' + esc(item.media_filename || "WhatsApp media") + '</div><div class="text-xs text-gray-500 truncate">' + esc(sub) + '</div>';
            if (item.caption) html += '<div class="mt-1 text-xs text-gray-400 line-clamp-2">' + esc(item.caption) + '</div>';
            html += '</div>';
            html += clickable ? '<span class="text-xs text-[#f97316] flex-shrink-0">View</span>' : '<span class="text-xs text-gray-600 flex-shrink-0">Missing</span>';
            html += '</button>';
        });
        container.innerHTML = html;
        container.querySelectorAll(".wf-wa-media-preview-btn").forEach(function (btn) {
            btn.addEventListener("click", function () {
                var idx = parseInt(btn.dataset.mediaIndex || "-1", 10);
                if (idx >= 0 && media[idx]) openWorkflowWhatsappMediaPreview(media[idx]);
            });
        });
    }

    function setWorkflowWhatsappLoadOlderVisible(show) {
        var btn = document.getElementById("wf-wa-ticket-load-older");
        if (btn) btn.classList.toggle("hidden", !show);
    }

    function workflowWhatsappEmptyStatusText(data) {
        var stats = data && data.intake_stats ? data.intake_stats : {};
        var reason = data && data.empty_reason ? data.empty_reason : "no_unticketed_messages";
        if (reason === "no_unticketed_in_recent_window") {
            var windowHours = stats.since_hours || 48;
            return "No unticketed WhatsApp messages in the last " + windowHours + " hours for this chat. "
                + stats.total_unticketed + " older unticketed message" + (stats.total_unticketed === 1 ? "" : "s")
                + " exist; use Load older unticketed messages if you need to ticket backlog.";
        }
        if (reason === "no_new_messages_since_last_ticket") {
            var parts = ["No new WhatsApp messages since the last ticket for this chat."];
            if (stats.total_ticketed) {
                parts.push(stats.total_ticketed + " message" + (stats.total_ticketed === 1 ? "" : "s") + " already linked to tickets.");
            }
            if (stats.total_unticketed) {
                parts.push(stats.total_unticketed + " older unticketed message" + (stats.total_unticketed === 1 ? "" : "s") + " remain outside the current window.");
            }
            parts.push("Send a new WhatsApp message, sync again, or load older unticketed messages.");
            return parts.join(" ");
        }
        if (stats.total_unticketed) {
            return "No WhatsApp messages matched the current intake window. " + stats.total_unticketed + " unticketed message" + (stats.total_unticketed === 1 ? "" : "s") + " exist for this chat; try loading older messages.";
        }
        return "No unticketed WhatsApp messages found for this board link. Messages may already be linked to tickets, or sync has not pulled new chat activity yet.";
    }

    function applyWorkflowWhatsappPreviewData(data, syncNote) {
        syncNote = syncNote || "";
        workflowWhatsappTicketDraft = {
            board_id: workflowWhatsappTicketDraft.board_id,
            link_id: workflowWhatsappTicketDraft.link_id,
            scope: workflowWhatsappTicketDraft.scope || "new_since_last_ticket",
            message_count: data.message_count || 0,
            message_ids: data.message_ids || []
        };
        var saveBtn = document.getElementById("wf-wa-ticket-save");
        if (data.empty) {
            document.getElementById("wf-wa-ticket-title").value = "";
            document.getElementById("wf-wa-ticket-desc").value = "";
            document.getElementById("wf-wa-ticket-priority").value = "medium";
            document.getElementById("wf-wa-ticket-complexity").value = "medium";
            document.getElementById("wf-wa-ticket-meta").textContent = (data.board_name || "Board") + " / " + (data.lane_name || "Backlog") + " / " + (data.contact_name || "WhatsApp");
            document.getElementById("wf-wa-ticket-status").textContent = workflowWhatsappEmptyStatusText(data) + syncNote;
            renderWorkflowWhatsappTicketMedia([]);
            setWorkflowWhatsappLoadOlderVisible(!!(data.intake_stats && data.intake_stats.older_unticketed_available));
            if (saveBtn) {
                saveBtn.disabled = true;
                saveBtn.classList.add("opacity-60", "cursor-not-allowed");
            }
            setWorkflowWhatsappTicketLoading(false);
            return Promise.resolve();
        }
        setWorkflowWhatsappLoadOlderVisible(false);
        if (saveBtn) {
            saveBtn.disabled = false;
            saveBtn.classList.remove("opacity-60", "cursor-not-allowed");
        }
        document.getElementById("wf-wa-ticket-title").value = data.title || "WhatsApp ticket";
        document.getElementById("wf-wa-ticket-desc").value = data.description || "";
        document.getElementById("wf-wa-ticket-priority").value = data.priority || "medium";
        document.getElementById("wf-wa-ticket-complexity").value = data.complexity || "medium";
        document.getElementById("wf-wa-ticket-meta").textContent = (data.board_name || "Board") + " / " + (data.lane_name || "Backlog") + " / " + (data.contact_name || "WhatsApp");
        var previewQuality = workflowWhatsappQualityText(data.quality);
        document.getElementById("wf-wa-ticket-status").textContent = "Draft ready from " + (data.message_count || 0) + " unticketed WhatsApp message" + ((data.message_count || 0) === 1 ? "" : "s") + (previewQuality ? "; " + previewQuality : "") + "; improving from WhatsApp context...";
        renderWorkflowWhatsappTicketMedia(data.media || []);
        if (!workflowWhatsappTicketDraft.message_ids.length) {
            document.getElementById("wf-wa-ticket-status").textContent = "Draft updated; you can edit before creating." + (previewQuality ? " " + previewQuality + "." : "");
            setWorkflowWhatsappTicketLoading(false);
            return Promise.resolve();
        }
        setWorkflowWhatsappTicketLoading(true, "Composing a clean ticket from the messages, captions, attachments, and voice transcripts. This can take a little while.", "Composing ticket", 68);
        return api("POST", "/tickets/whatsapp/compose-ticket", {
            message_ids: workflowWhatsappTicketDraft.message_ids
        }).then(function (composed) {
            if (composed.title) document.getElementById("wf-wa-ticket-title").value = composed.title;
            if (composed.description) document.getElementById("wf-wa-ticket-desc").value = composed.description;
            if (composed.priority) document.getElementById("wf-wa-ticket-priority").value = composed.priority;
            if (composed.complexity) document.getElementById("wf-wa-ticket-complexity").value = composed.complexity;
            renderWorkflowWhatsappTicketMedia(composed.media || data.media || []);
            var composedQuality = workflowWhatsappQualityText(composed.quality);
            if (composed.fallback) {
                document.getElementById("wf-wa-ticket-status").textContent = "Ticket drafted locally. AI compose failed, but you can edit and create it." + (composedQuality ? " " + composedQuality + "." : "");
            } else {
                document.getElementById("wf-wa-ticket-status").textContent = "Draft updated; you can edit before creating." + (composedQuality ? " " + composedQuality + "." : "");
            }
        }).catch(function () {
            document.getElementById("wf-wa-ticket-status").textContent = "Using quick draft. AI compose request failed, but you can edit and create it.";
        }).finally(function () {
            setWorkflowWhatsappTicketLoading(false);
        });
    }

    function loadWorkflowWhatsappTicketPreview(scope) {
        if (!workflowWhatsappTicketDraft || !workflowWhatsappTicketDraft.board_id) return Promise.resolve();
        var boardId = workflowWhatsappTicketDraft.board_id;
        var linkId = workflowWhatsappTicketDraft.link_id || "";
        workflowWhatsappTicketDraft.scope = scope || "new_since_last_ticket";
        setWorkflowWhatsappTicketLoading(true, "Finding WhatsApp messages for this board.", "Collecting messages", 12);
        return api("POST", "/tickets/boards/" + encodeURIComponent(boardId) + "/whatsapp-snapshot-preview", {
            link_id: linkId ? parseInt(linkId, 10) : null,
            limit: 500,
            scope: workflowWhatsappTicketDraft.scope
        }).then(function (data) {
            setWorkflowWhatsappTicketLoading(true, "Reading messages, attaching media, and transcribing voice notes where needed.", "Preparing media", 42);
            return applyWorkflowWhatsappPreviewData(data, "");
        });
    }

    function openWorkflowWhatsappTicketModal(btn) {
        if (!btn || btn.disabled) return;
        var boardId = btn.dataset.boardId || "";
        var linkId = btn.dataset.linkId || "";
        if (!boardId) {
            snack("This board needs a local board link before WhatsApp intake can create tickets", "error");
            return;
        }
        var modal = document.getElementById("wf-wa-ticket-modal");
        if (!modal) {
            snack("WhatsApp ticket modal not found", "error");
            return;
        }
        workflowWhatsappTicketDraft = { board_id: boardId, link_id: linkId, scope: "new_since_last_ticket" };
        document.getElementById("wf-wa-ticket-title").value = "WhatsApp ticket";
        document.getElementById("wf-wa-ticket-desc").value = "";
        document.getElementById("wf-wa-ticket-priority").value = "medium";
        document.getElementById("wf-wa-ticket-complexity").value = "medium";
        document.getElementById("wf-wa-ticket-meta").textContent = "Board WhatsApp intake";
        document.getElementById("wf-wa-ticket-status").textContent = "Draft ready; loading WhatsApp context...";
        renderWorkflowWhatsappTicketMedia([]);
        setWorkflowWhatsappLoadOlderVisible(false);
        var saveBtn = document.getElementById("wf-wa-ticket-save");
        if (saveBtn) {
            saveBtn.disabled = false;
            saveBtn.classList.remove("opacity-60", "cursor-not-allowed");
        }
        modal.classList.remove("hidden");
        setWorkflowWhatsappTicketLoading(true, "Syncing WhatsApp messages from relay, then loading board context.", "Syncing WhatsApp", 4);
        btn.disabled = true;
        btn.classList.add("opacity-60", "cursor-wait");
        var syncNote = "";
        api("POST", "/tickets/whatsapp/sync", {}).then(function (syncResult) {
            if (syncResult && syncResult.error) {
                syncNote = " Sync skipped: " + syncResult.error + ". Using locally stored messages.";
            } else if (syncResult && typeof syncResult.synced === "number") {
                syncNote = " Synced " + syncResult.synced + " message(s) from relay.";
            }
        }).catch(function () {
            syncNote = " Sync unavailable; using locally stored messages.";
        }).finally(function () {
            setWorkflowWhatsappTicketLoading(true, "Finding new WhatsApp messages for this board." + syncNote, "Collecting messages", 12);
            return api("POST", "/tickets/boards/" + encodeURIComponent(boardId) + "/whatsapp-snapshot-preview", {
                link_id: linkId ? parseInt(linkId, 10) : null,
                limit: 500,
                scope: "new_since_last_ticket"
            });
        }).then(function (data) {
            setWorkflowWhatsappTicketLoading(true, "Reading messages, attaching media, and transcribing voice notes where needed.", "Preparing media", 42);
            return applyWorkflowWhatsappPreviewData(data, syncNote);
        }).catch(function (e) {
            document.getElementById("wf-wa-ticket-status").textContent = e.message || "Could not load WhatsApp messages";
            setWorkflowWhatsappTicketLoading(false);
            snack(e.message || "Could not load WhatsApp messages", "error");
        }).finally(function () {
            btn.disabled = false;
            btn.classList.remove("opacity-60", "cursor-wait");
        });
    }

    function submitWorkflowWhatsappTicketModal() {
        if (!workflowWhatsappTicketDraft || !workflowWhatsappTicketDraft.board_id) return;
        if (!workflowWhatsappTicketDraft.message_ids || !workflowWhatsappTicketDraft.message_ids.length) {
            snack("No WhatsApp messages are selected for this ticket yet", "error");
            return;
        }
        var title = (document.getElementById("wf-wa-ticket-title").value || "").trim();
        if (!title) {
            snack("Title is required", "error");
            return;
        }
        setWorkflowWhatsappTicketLoading(true, "Saving the ticket, attaching media, and recording the WhatsApp audit trail.", "Creating ticket", 72);
        api("POST", "/tickets/boards/" + encodeURIComponent(workflowWhatsappTicketDraft.board_id) + "/whatsapp-snapshot-ticket", {
            link_id: workflowWhatsappTicketDraft.link_id ? parseInt(workflowWhatsappTicketDraft.link_id, 10) : null,
            limit: 500,
            message_ids: workflowWhatsappTicketDraft.message_ids || [],
            title: title,
            description: (document.getElementById("wf-wa-ticket-desc").value || "").trim(),
            priority: document.getElementById("wf-wa-ticket-priority").value || "medium",
            complexity: document.getElementById("wf-wa-ticket-complexity").value || "medium"
        }).then(function (data) {
            var count = data && data.message_count ? data.message_count : workflowWhatsappTicketDraft.message_count || 0;
            snack("Created WhatsApp ticket" + (count ? " from " + count + " messages" : ""));
            closeWorkflowWhatsappTicketModal();
            var select = document.getElementById("wf-board-select");
            if (select && select.value) loadWorkflowBoardTickets(select.value);
            loadWorkflowTicketQueue();
            refreshWorkflowCliTabIfVisible();
        }).catch(function (e) {
            var quality = e.workflowDetail && e.workflowDetail.quality ? e.workflowDetail.quality : null;
            var qualityProblems = quality ? (quality.issues || []).concat(quality.warnings || []) : [];
            var message = e.message || "Could not create WhatsApp ticket";
            if (qualityProblems.length) message += ": " + qualityProblems.slice(0, 2).join("; ");
            var status = document.getElementById("wf-wa-ticket-status");
            if (status) status.textContent = message;
            snack(message, "error");
        }).finally(function () {
            setWorkflowWhatsappTicketLoading(false);
        });
    }

    return {
        closeWorkflowWhatsappMediaPreview: closeWorkflowWhatsappMediaPreview,
        closeWorkflowWhatsappTicketModal: closeWorkflowWhatsappTicketModal,
        loadWorkflowWhatsappTicketPreview: loadWorkflowWhatsappTicketPreview,
        submitWorkflowWhatsappTicketModal: submitWorkflowWhatsappTicketModal
    };
    }

    window.DecisionsWorkflowWhatsappModal = { create: create };
})();
