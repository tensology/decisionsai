/**
 * Ticket modal audit report & run timing panels.
 */
(function () {
    "use strict";

    function formatDuration(totalSeconds) {
        var sec = Math.max(0, Math.floor(Number(totalSeconds) || 0));
        var h = Math.floor(sec / 3600);
        var m = Math.floor((sec % 3600) / 60);
        var s = sec % 60;
        if (h > 0) return h + "h " + m + "m " + s + "s";
        if (m > 0) return m + "m " + s + "s";
        return s + "s";
    }

    window.KanbanAuditReport = {
        formatDuration: formatDuration,
        create: function (deps) {
            var apiFetch = deps.apiFetch;
            var esc = deps.esc;
            var showSnackbar = deps.showSnackbar;
            var showKanbanConfirm = deps.showKanbanConfirm;
            var hideKanbanConfirm = deps.hideKanbanConfirm;
            var getModalTicketId = deps.getModalTicketId;

            function renderModalAuditSummary(report) {
                var container = document.getElementById("kb-modal-audit-summary");
                if (!container) return;
                var runs = Array.isArray(report && report.runs) ? report.runs : [];
                var totalRuns = runs.length;
                var totalEntries = Number(report && report.total_entries) || 0;
                var totalSeconds = 0;
                runs.forEach(function (r) { totalSeconds += Number(r.total_duration_seconds || 0); });
                container.innerHTML =
                    '<div class="p-2 bg-[#152054] border border-white/10 rounded"><div class="text-[11px] text-gray-400">Runs</div><div class="text-sm text-white">' + esc(String(totalRuns)) + "</div></div>" +
                    '<div class="p-2 bg-[#152054] border border-white/10 rounded"><div class="text-[11px] text-gray-400">Audit Entries</div><div class="text-sm text-white">' + esc(String(totalEntries)) + "</div></div>" +
                    '<div class="p-2 bg-[#152054] border border-white/10 rounded"><div class="text-[11px] text-gray-400">Total Runtime</div><div class="text-sm text-white">' + esc(formatDuration(totalSeconds)) + "</div></div>";
            }

            function renderModalAuditRuns(runs) {
                var container = document.getElementById("kb-modal-audit-runs");
                if (!container) return;
                var list = Array.isArray(runs) ? runs : [];
                if (!list.length) {
                    container.innerHTML = '<div class="text-xs text-gray-500">No run report yet.</div>';
                    return;
                }
                container.innerHTML = "";
                list.forEach(function (run) {
                    var row = document.createElement("div");
                    row.className = "p-2 bg-[#152054] border border-white/10 rounded space-y-2";
                    var runId = run.run_id == null ? "n/a" : String(run.run_id);
                    var total = Number(run.total_duration_seconds || 0);
                    var steps = Array.isArray(run.step_breakdown) ? run.step_breakdown : [];
                    var maxStepSeconds = 1;
                    steps.forEach(function (s) { maxStepSeconds = Math.max(maxStepSeconds, Number(s.total_seconds || 0)); });
                    var timelineHtml = steps.map(function (s) {
                        var sec = Number(s.total_seconds || 0);
                        var width = Math.max(8, Math.round((sec / maxStepSeconds) * 100));
                        return '<div class="flex items-center gap-2">' +
                            '<div class="w-16 text-[11px] text-gray-400">Step ' + esc(String(s.step_id)) + '</div>' +
                            '<div class="flex-1 h-2 bg-[#0c153f] rounded overflow-hidden"><div class="h-2 bg-[#f97316]" style="width:' + esc(String(width)) + '%"></div></div>' +
                            '<div class="w-28 text-[11px] text-gray-300 text-right">' + esc(formatDuration(sec)) + "</div>" +
                            "</div>";
                    }).join("");
                    var tableRows = steps.map(function (s) {
                        return "<tr>" +
                            '<td class="py-1 pr-3">Step ' + esc(String(s.step_id)) + "</td>" +
                            '<td class="py-1 pr-3">' + esc(String(s.attempts || 0)) + "</td>" +
                            '<td class="py-1 pr-3">' + esc(formatDuration(Number(s.total_seconds || 0))) + "</td>" +
                            '<td class="py-1">' + esc(formatDuration(Number(s.wait_seconds || 0))) + "</td>" +
                            "</tr>";
                    }).join("");
                    row.innerHTML =
                        '<div class="flex items-center justify-between"><div class="text-xs text-white">Run #' + esc(runId) + '</div><div class="text-[11px] text-gray-400">' + esc(run.started_at || "") + " -> " + esc(run.finished_at || "") + "</div></div>" +
                        '<div class="text-[11px] text-gray-400">Total runtime: ' + esc(formatDuration(total)) + "</div>" +
                        '<div class="space-y-1">' + (timelineHtml || '<div class="text-[11px] text-gray-500">No step timing data.</div>') + "</div>" +
                        '<table class="w-full text-[11px] text-gray-300"><thead><tr class="text-gray-500"><th class="text-left py-1 pr-3">Step</th><th class="text-left py-1 pr-3">Attempts</th><th class="text-left py-1 pr-3">Run Time</th><th class="text-left py-1">Wait Time</th></tr></thead><tbody>' + tableRows + "</tbody></table>";
                    container.appendChild(row);
                });
            }

            function renderModalAuditEntries(entries) {
                var container = document.getElementById("kb-modal-audit-entries");
                if (!container) return;
                var rows = Array.isArray(entries) ? entries : [];
                if (!rows.length) {
                    container.innerHTML = '<div class="text-xs text-gray-500">No audit entries yet.</div>';
                    return;
                }
                container.innerHTML = "";
                rows.forEach(function (entry) {
                    var row = document.createElement("div");
                    row.className = "p-2 bg-[#152054] border border-white/10 rounded";
                    var status = (entry.status || "pending").toString();
                    var lane = (entry.execution_lane || "cursor").toString();
                    var stamp = (entry.created_date || "").toString();
                    var summary = (entry.summary || "").toString();
                    var details = (entry.details || "").toString();
                    var meta = "lane: " + esc(lane) + " | status: " + esc(status);
                    if (entry.step_id != null) meta += " | step: " + esc(String(entry.step_id));
                    if (entry.run_id != null) meta += " | run: " + esc(String(entry.run_id));
                    row.innerHTML =
                        '<div class="text-[11px] text-gray-400">' + esc(stamp || "unknown time") + "</div>" +
                        '<div class="text-xs text-gray-200 mt-0.5">' + esc(summary || "(no summary)") + "</div>" +
                        '<div class="text-[11px] text-gray-500 mt-0.5">' + meta + "</div>" +
                        (details ? '<div class="text-[11px] text-gray-400 mt-1 whitespace-pre-wrap">' + esc(details) + "</div>" : "");
                    container.appendChild(row);
                });
            }

            function loadModalAuditReport(ticketId, fallbackEntries) {
                apiFetch("/api/tickets/tickets/" + ticketId + "/audit-report")
                    .then(function (report) {
                        renderModalAuditEntries(report.entries || []);
                        renderModalAuditSummary(report);
                        renderModalAuditRuns(report.runs || []);
                    })
                    .catch(function () {
                        renderModalAuditEntries(fallbackEntries || []);
                        renderModalAuditSummary({ total_entries: (fallbackEntries || []).length, runs: [] });
                        renderModalAuditRuns([]);
                    });
            }

            function clearModalAuditReport() {
                var ticketId = getModalTicketId();
                if (!ticketId) return;
                showKanbanConfirm({
                    title: "Clear report?",
                    message: "This will remove all report and audit history entries for this ticket.",
                    confirmLabel: "Clear Report",
                    danger: true,
                    onConfirm: function () {
                        hideKanbanConfirm();
                        apiFetch("/api/tickets/tickets/" + ticketId + "/audit-report", { method: "DELETE" })
                            .then(function (res) {
                                var deleted = Number((res && res.deleted_entries) || 0);
                                showSnackbar("Report cleared" + (deleted ? " (" + deleted + " entries)" : ""));
                                loadModalAuditReport(ticketId, []);
                            })
                            .catch(function (e) {
                                showSnackbar("Failed to clear report: " + e.message, "error");
                            });
                    }
                });
            }

            return {
                loadModalAuditReport: loadModalAuditReport,
                clearModalAuditReport: clearModalAuditReport,
                renderModalAuditSummary: renderModalAuditSummary,
                renderModalAuditRuns: renderModalAuditRuns,
                renderModalAuditEntries: renderModalAuditEntries,
                formatDuration: formatDuration,
            };
        }
    };
})();
