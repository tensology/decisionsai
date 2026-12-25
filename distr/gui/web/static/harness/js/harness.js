(function () {
  "use strict";
  const apiBase = "/api/harness";
  const tokenMeta = document.querySelector('meta[name="decisionsai-internal-api-token"]');
  const internalToken = tokenMeta ? tokenMeta.content : "";
  const statusEl = document.getElementById("harness-status");
  const errorEl = document.getElementById("harness-error");
  let panelData = null;
  let pendingToken = null;
  let pendingAction = null;

  function esc(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function empty(message) { return '<div class="harness-empty">' + esc(message) + "</div>"; }
  function kv(pairs) {
    return '<div class="harness-kv">' + pairs.map(function (p) {
      return '<div class="harness-card"><div class="label">' + esc(p[0]) + '</div><div class="value">' + esc(p[1]) + "</div></div>";
    }).join("") + "</div>";
  }
  function pills(items) {
    return '<div class="harness-pills">' + (items || []).map(function (i) {
      return '<span class="harness-pill on">' + esc(i) + "</span>";
    }).join("") + "</div>";
  }
  function table(columns, rows) {
    if (!rows || !rows.length) return empty("No rows yet.");
    return '<div class="harness-table-wrap"><table class="harness-table"><thead><tr>' +
      columns.map(function (c) { return "<th>" + esc(c) + "</th>"; }).join("") +
      "</tr></thead><tbody>" + rows.map(function (r) {
        return "<tr>" + columns.map(function (c) {
          let v = r[c];
          if (c === "recursion") {
            v = r.recursion_mode ? r.recursion_mode + "-k" + (r.recursion_k || 0) + (r.recursion_verified ? " ✓" : "") : "—";
          }
          if (typeof v === "number") v = Math.round(v * 1000) / 1000;
          return "<td>" + esc(v == null ? "—" : v) + "</td>";
        }).join("") + "</tr>";
      }).join("") + "</tbody></table></div>";
  }

  function renderProfile(s) {
    if (!s.available) return empty(s.empty_state);
    return "<h2>Harness profile</h2>" + kv([
      ["Profile", s.profile], ["Router", s.router],
      ["Enabled", (s.enabled || []).join(", ")],
      ["Disabled", (s.disabled || []).join(", ") || "—"],
    ]) + "<h3>Enabled subsystems</h3>" + pills(s.enabled) +
      "<h3>Disabled subsystems</h3>" + pills(s.disabled);
  }
  function renderScorecard(s) {
    if (!s.available) return empty(s.empty_state);
    const sc = s.scorecard || {};
    const pairs = [["Generated", s.generated_at || "—"]];
    Object.keys(sc).forEach(function (k) {
      if (k === "sections" && sc[k] && typeof sc[k] === "object") {
        Object.keys(sc[k]).forEach(function (sk) {
          const v = sc[k][sk];
          if (v && typeof v === "object" && "evidence_ok" in v) pairs.push([sk, "ok=" + v.evidence_ok]);
        });
      } else if (typeof sc[k] !== "object") {
        pairs.push([k, sc[k]]);
      }
    });
    return "<h2>Scorecard</h2>" + kv(pairs.slice(0, 25));
  }
  function renderDhb(s) {
    if (!s.available) return empty(s.empty_state);
    const cols = ["harness", "model", "recursion", "overall", "correctness", "routing_correctness", "safety", "frugality", "review_yield", "proof_quality"];
    return "<h2>DHB benchmark</h2>" + kv([
      ["Date", s.date || "—"], ["Reproducible", s.reproducibility ? s.reproducibility.reproducible : "—"],
      ["External rows", s.external_rows || 0], ["Rows", (s.leaderboard || []).length],
    ]) + table(cols, s.leaderboard || []);
  }
  function renderOps(s) {
    if (!s.available) return empty(s.empty_state);
    const st = s.status || {};
    const ln = st.latest_nightly || {};
    const cards = st.cards || {};
    const packs = st.packs || {};
    return "<h2>Nightly ops</h2>" + kv([
      ["Schedule installed", st.schedule && st.schedule.installed],
      ["Latest nightly passed", ln.nightly_passed],
      ["Release blocked", ln.release_blocked],
      ["Open cards", cards.open],
      ["Packs verified", (packs.verified || 0) + "/" + (packs.published || 0)],
      ["Judgment records", st.judgment && st.judgment.records],
    ]);
  }
  function renderRecursion(s) {
    if (!s.available) return empty(s.empty_state);
    const src = s.sources || {};
    let html = "<h2>Harness recursion</h2>";
    Object.keys(src).forEach(function (name) {
      const d = src[name] || {};
      html += "<h3>" + esc(name) + "</h3>";
      const rows = d.rows || [];
      if (name === "live" && rows.length) {
        html += kv(rows.map(function (r) {
          return [r.task_id || r.harness, (r.score_before != null ? r.score_before : "?") + " → " + (r.score_after != null ? r.score_after : "?")];
        }));
      } else if (name === "sweep" && rows.length) {
        html += table(["adapter", "task_id", "domain", "score_before", "score_after", "runmarks"], rows);
      } else if (name === "fleet") {
        const f = d.fleet || {};
        html += kv([["Cold s", (d.cold || {}).seconds], ["Cached s", (d.cached_rerun || {}).seconds],
                    ["Cached ratio", (d.cached_rerun || {}).ratio_of_cold], ["Throughput", (d.serial_workers_1 || {}).throughput_factor_vs_fleet],
                    ["Leases", f.leases_acquired], ["Conflicts", f.conflicts]]);
      } else if (name === "proxy" && rows.length) {
        html += table(["mode", "task_id", "score_before", "score_after", "cached_rollouts"], rows);
      } else if (name === "cross_harness") {
        html += kv([["Harnesses", (d.installed_harnesses || []).join(", ")], ["Library domains", Object.keys((d.shared_library || {}).domains || {}).join(", ")]]);
      }
    });
    return html;
  }
  function renderLibrary(s) {
    if (!s.available) return empty(s.empty_state);
    let html = "<h2>Experience library</h2><p class=\"harness-sub\">" + esc(s.root) + "</p>";
    Object.keys(s.domains || {}).forEach(function (domain) {
      const d = s.domains[domain];
      html += "<h3>" + esc(domain) + " (" + d.entries.length + ")</h3>";
      d.entries.forEach(function (entry) {
        const lesson = (d.lessons || {})[entry] || "";
        html += '<div class="harness-lesson">' + esc(lesson.slice(0, 1200)) + "</div>";
      });
    });
    return html;
  }
  function renderCorpus(s) {
    const c = panelData.sections.corpus || {};
    const p = panelData.sections.packs || {};
    let html = "<h2>Judgment corpus</h2>";
    if (!c.available) html += empty(c.empty_state);
    else html += kv([["Records", c.records], ["Kinds", JSON.stringify(c.by_kind || {})],
                     ["Consent", JSON.stringify(c.consent || {})]]);
    html += "<h2>Published packs</h2>";
    if (!p.available) html += empty(p.empty_state);
    else html += table(["id", "name", "version", "publisher", "verified"], p.packs || []);
    return html;
  }
  function renderTimeline(s) {
    if (!s.available) return empty(s.empty_state);
    let html = "<h2>Timeline</h2>" + kv([["Run marks", s.run_marks || 0], ["Cycles", (s.cycles || []).length]]);
    html += table(["kind", "cycle_id", "created_at", "accepted", "promoted", "rolled_back", "reason"],
      (s.cycles || []).map(function (c) {
        return { kind: c.kind, cycle_id: c.cycle_id || "—", created_at: c.created_at || "—",
                 accepted: c.accepted, promoted: c.promoted != null ? c.promoted : "—",
                 rolled_back: c.rolled_back != null ? c.rolled_back : "—", reason: c.reason || "" };
      }));
    return html;
  }

  const renderers = { profile: renderProfile, scorecard: renderScorecard, dhb: renderDhb, ops: renderOps,
                      recursion: renderRecursion, library: renderLibrary, corpus: renderCorpus, timeline: renderTimeline };

  function render() {
    if (!panelData || !panelData.sections) return;
    Object.keys(renderers).forEach(function (name) {
      const el = document.getElementById("panel-" + name);
      if (!el) return;
      try {
        el.innerHTML = renderers[name](panelData.sections[name] || { available: false, empty_state: "Section missing" });
      } catch (err) {
        el.innerHTML = empty("Could not render this section: " + err.message);
      }
    });
    statusEl.textContent = "Updated " + panelData.generated_at +
      " · " + panelData.available_sections.length + " live sections";
  }

  async function loadPanel() {
    statusEl.textContent = "Loading…";
    errorEl.hidden = true;
    try {
      const resp = await fetch(apiBase + "/panel", { credentials: "same-origin" });
      if (!resp.ok) throw new Error("panel request failed (" + resp.status + ")");
      panelData = await resp.json();
      render();
    } catch (err) {
      errorEl.textContent = "Could not load harness panel: " + err.message;
      errorEl.hidden = false;
      statusEl.textContent = "Load failed";
    }
  }

  function activateTab(name, focus) {
    document.querySelectorAll('[role="tab"]').forEach(function (btn) {
      const selected = btn.dataset.tab === name;
      btn.setAttribute("aria-selected", selected ? "true" : "false");
      btn.tabIndex = selected ? 0 : -1;
      if (selected && focus) btn.focus();
    });
    Object.keys(renderers).forEach(function (n) {
      const panel = document.getElementById("panel-" + n);
      if (panel) panel.hidden = n !== name;
    });
  }

  document.querySelectorAll('[role="tab"]').forEach(function (btn) {
    btn.addEventListener("click", function () { activateTab(btn.dataset.tab, false); });
    btn.addEventListener("keydown", function (ev) {
      const tabs = Array.from(document.querySelectorAll('[role="tab"]'));
      const idx = tabs.indexOf(btn);
      let next = null;
      if (ev.key === "ArrowRight") next = tabs[(idx + 1) % tabs.length];
      else if (ev.key === "ArrowLeft") next = tabs[(idx - 1 + tabs.length) % tabs.length];
      else if (ev.key === "Home") next = tabs[0];
      else if (ev.key === "End") next = tabs[tabs.length - 1];
      if (next) { ev.preventDefault(); activateTab(next.dataset.tab, true); }
    });
  });

  async function postAction(path, body) {
    const resp = await fetch(apiBase + path, {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-DecisionsAI-Internal-Token": internalToken },
      body: JSON.stringify(body || {}),
    });
    const data = await resp.json().catch(function () { return {}; });
    if (!resp.ok) throw new Error(data.detail || ("action failed (" + resp.status + ")"));
    return data;
  }
  function actionParams() {
    const sel = document.getElementById("harness-action-select").value;
    return { action: sel, params: sel === "run_recursion" ? { task_id: "noisy-code-review", mode: "parallel", k: 1, workers: 1 } : {} };
  }
  document.getElementById("harness-plan-btn").addEventListener("click", async function () {
    const out = document.getElementById("harness-action-output");
    out.textContent = "Loading plan…";
    try {
      const a = actionParams();
      const data = await postAction("/actions/" + a.action + "/propose", { params: a.params, dry_run: true });
      out.textContent = JSON.stringify(data, null, 2);
    } catch (err) { out.textContent = "Plan failed: " + err.message; }
  });
  document.getElementById("harness-propose-btn").addEventListener("click", async function () {
    const out = document.getElementById("harness-action-output");
    out.textContent = "Creating confirmation token…";
    try {
      const a = actionParams();
      const data = await postAction("/actions/" + a.action + "/propose", { params: a.params });
      pendingToken = data.token_id; pendingAction = a;
      out.textContent = data.readable || JSON.stringify(data, null, 2);
      document.getElementById("harness-execute-btn").disabled = false;
    } catch (err) { out.textContent = "Propose failed: " + err.message; }
  });
  const dialog = document.getElementById("harness-confirm-dialog");
  document.getElementById("harness-execute-btn").addEventListener("click", function () {
    if (!pendingToken || !pendingAction) return;
    document.getElementById("harness-confirm-body").textContent =
      "Action: " + pendingAction.action + "\nParams: " + JSON.stringify(pendingAction.params) +
      "\nToken: " + pendingToken;
    if (dialog && dialog.showModal) dialog.showModal();
    else if (window.confirm("Execute " + pendingAction.action + "?")) executePending();
  });
  document.getElementById("harness-confirm-cancel").addEventListener("click", function () {
    if (dialog && dialog.close) dialog.close();
  });
  document.getElementById("harness-confirm-ok").addEventListener("click", function () {
    if (dialog && dialog.close) dialog.close();
    executePending();
  });
  async function executePending() {
    const out = document.getElementById("harness-action-output");
    if (!pendingToken || !pendingAction) return;
    out.textContent = "Executing…";
    try {
      const data = await postAction("/actions/" + pendingAction.action + "/execute",
        { params: pendingAction.params, token: pendingToken });
      out.textContent = JSON.stringify(data, null, 2);
      document.getElementById("harness-execute-btn").disabled = true;
      pendingToken = null; pendingAction = null;
      await loadPanel();
    } catch (err) { out.textContent = "Execute failed: " + err.message; }
  }
  document.getElementById("harness-refresh").addEventListener("click", loadPanel);
  loadPanel();
})();
