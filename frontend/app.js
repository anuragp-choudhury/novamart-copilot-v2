/* NovaMart Analytics Co-Pilot v2 — Zero-build Interactive SPA */

(() => {
  "use strict";

  const state = {
    meta: null,
    samples: [],
    mode: "custom",
    selectedSampleId: null,
    filterState: "All States",
    filterYear: "All Years",
    useAiBrief: true,
    result: null,
    lastQuery: null,
    analysisSeq: 0,
    sortCol: null,
    sortDir: "desc",
    tableFilter: "",
    chartMetric: null,
    chartType: "auto",
    history: loadHistory(),
    activeSvg: null,
  };

  const $ = (id) => document.getElementById(id);

  // ---------- Safe utilities ----------
  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function toast(msg) {
    const c = $("toastContainer");
    const el = document.createElement("div");
    el.className = "toast";
    el.textContent = msg;
    c.appendChild(el);
    setTimeout(() => el.remove(), 3000);
  }

  function loadHistory() {
    try {
      return JSON.parse(localStorage.getItem("novamart_v2_history") || "[]").slice(0, 6);
    } catch {
      return [];
    }
  }

  function saveHistory(entry) {
    const next = [entry, ...state.history.filter((h) => h.question !== entry.question)].slice(0, 6);
    state.history = next;
    try {
      localStorage.setItem("novamart_v2_history", JSON.stringify(next));
    } catch {}
    renderHistory();
  }

  function formatVal(val, type) {
    if (val === null || val === undefined || val === "") return "—";
    if (type === "money") {
      return "R$" + Number(val).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    }
    if (type === "pct") {
      return Number(val).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + "%";
    }
    if (type === "int") {
      return Math.round(Number(val)).toLocaleString("en-US");
    }
    if (type === "float") {
      return Number(val).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    }
    return String(val);
  }

  function formatCompact(val, type) {
    const n = Number(val);
    if (!Number.isFinite(n)) return String(val ?? "");
    const abs = Math.abs(n);
    let s;
    if (abs >= 1e6) s = (n / 1e6).toFixed(1) + "M";
    else if (abs >= 1e3) s = (n / 1e3).toFixed(1) + "k";
    else if (Number.isInteger(n)) s = String(n);
    else s = n.toFixed(1);
    if (type === "money") return "R$" + s;
    if (type === "pct") return s + "%";
    return s;
  }

  function renderMarkdown(md) {
    const lines = esc(md || "").split(/\r?\n/);
    const out = [];
    let inList = false;

    const inline = (t) =>
      t
        .replace(/`([^`]+)`/g, "<code>$1</code>")
        .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
        .replace(/\*([^*]+)\*/g, "<em>$1</em>");

    for (const raw of lines) {
      const line = raw.trim();
      if (!line) {
        if (inList) {
          out.push("</ul>");
          inList = false;
        }
        continue;
      }
      if (/^[-*•]\s+/.test(line)) {
        if (!inList) {
          out.push("<ul>");
          inList = true;
        }
        out.push("<li>" + inline(line.replace(/^[-*•]\s+/, "")) + "</li>");
      } else {
        if (inList) {
          out.push("</ul>");
          inList = false;
        }
        out.push("<p>" + inline(line.replace(/^#+\s+/, "")) + "</p>");
      }
    }
    if (inList) out.push("</ul>");
    return out.join("");
  }

  function highlightSQL(sql) {
    let s = esc(sql || "");
    const tokens = [];
    const stash = (cls, match) => {
      tokens.push(`<span class="${cls}">${match}</span>`);
      return `@@TOK${tokens.length - 1}@@`;
    };
    // Match HTML-escaped single-quoted SQL literals (&#39;...&#39;) so quotes display cleanly in green.
    s = s.replace(/&#39;(?:(?!&#39;).|&#39;&#39;)*&#39;/g, (m) => stash("sql-str", m));
    s = s.replace(
      /\b(SELECT|FROM|WHERE|GROUP BY|ORDER BY|HAVING|LIMIT|JOIN|LEFT JOIN|INNER JOIN|ON|AS|WITH|CASE|WHEN|THEN|ELSE|END|AND|OR|NOT|IS|NULL|IN|BETWEEN|DISTINCT|UNION|ALL|DESC|ASC|COUNT|SUM|AVG|MIN|MAX|ROUND|COALESCE|NULLIF|STRFTIME|CAST|DATE|JULIANDAY|REPLACE|SUBSTR|NTILE|OVER)\b/gi,
      (m) => stash("sql-kw", m.toUpperCase())
    );
    s = s.replace(/\b\d+(?:\.\d+)?\b/g, (m) => stash("sql-num", m));
    return s.replace(/@@TOK(\d+)@@/g, (_, i) => tokens[Number(i)]);
  }

  // ---------- Theme ----------
  function initTheme() {
    const saved = localStorage.getItem("novamart_v2_theme");
    const preferred = saved || (window.matchMedia?.("(prefers-color-scheme: light)").matches ? "light" : "dark");
    applyTheme(preferred);
  }

  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    localStorage.setItem("novamart_v2_theme", theme);
    $("themeIconSun").hidden = theme === "light";
    $("themeIconMoon").hidden = theme === "dark";
    if (state.result && !state.result.empty) renderChart();
  }

  // ---------- Sparklines ----------
  function drawSparkline(svgEl, values, color = "#3b82f6") {
    if (!values || values.length < 2) {
      svgEl.innerHTML = "";
      return;
    }
    const w = 100, h = 26, pad = 2;
    const min = Math.min(...values);
    const max = Math.max(...values);
    const span = max - min || 1;
    const pts = values.map((v, i) => {
      const x = (i / (values.length - 1)) * w;
      const y = h - pad - ((v - min) / span) * (h - pad * 2);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    });
    const gradId = "spg_" + svgEl.id;
    svgEl.innerHTML = `
      <defs>
        <linearGradient id="${gradId}" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="${color}" stop-opacity="0.32"/>
          <stop offset="100%" stop-color="${color}" stop-opacity="0"/>
        </linearGradient>
      </defs>
      <polygon points="0,${h} ${pts.join(" ")} ${w},${h}" fill="url(#${gradId})" />
      <polyline points="${pts.join(" ")}" fill="none" stroke="${color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" />
    `;
  }

  // ---------- Data loading ----------
  async function fetchJson(url, opts) {
    const res = await fetch(url, opts);
    const data = await res.json().catch(() => ({}));
    return { ok: res.ok, status: res.status, data };
  }

  async function init() {
    initTheme();
    bindEvents();

    const [metaRes, sampleRes, aiRes] = await Promise.all([
      fetchJson("/api/meta"),
      fetchJson("/api/samples"),
      fetchJson("/api/ai/status"),
    ]);

    if (metaRes.ok) {
      state.meta = metaRes.data;
      $("datasetLabel").textContent = `${metaRes.data.min_date} → ${metaRes.data.max_date}`;
      const sf = $("stateFilter");
      sf.innerHTML = `<option value="All States">All States</option>` +
        metaRes.data.states.map((s) => `<option value="${esc(s.code)}">${esc(s.label)}</option>`).join("");
      const yf = $("yearFilter");
      yf.innerHTML = `<option value="All Years">All Years</option>` +
        metaRes.data.years.map((y) => `<option value="${esc(y)}">${esc(y)}</option>`).join("");

      if (!metaRes.data.ai_configured) {
        $("aiBriefToggle").checked = false;
        $("aiBriefToggle").disabled = true;
        state.useAiBrief = false;
        setMode("sample");
      }
      renderStarters(metaRes.data.starter_prompts || []);
    }

    if (sampleRes.ok) {
      state.samples = sampleRes.data.samples || [];
      renderQuestionLibrary();
      renderSampleSelect();
      renderQuickCards();
    }

    if (aiRes.ok) updateStatusPill(aiRes.data);
    renderHistory();
    await loadKPIs();
  }

  function updateStatusPill(ai) {
    const dot = $("statusDot");
    const txt = $("statusText");
    dot.className = "status-dot";
    if (!ai.configured) {
      dot.classList.add("off");
      txt.textContent = "Templates only";
      return;
    }
    const readyCount = (ai.providers || []).filter((p) => p.ready).length;
    if (readyCount === 0) {
      dot.classList.add("warn");
      txt.textContent = "AI cooling down";
    } else {
      txt.textContent = `AI ready (${readyCount})`;
    }
  }

  async function loadKPIs() {
    const params = new URLSearchParams({ state: state.filterState, year: state.filterYear });
    const { ok, data } = await fetchJson(`/api/kpis?${params}`);
    if (!ok) {
      toast(data.error || "Failed to load KPIs");
      return;
    }
    $("activeScopePill").textContent = data.scope_label;
    $("valOrders").textContent = data.orders.value.toLocaleString("en-US");
    $("deltaOrders").textContent = data.orders.delta;
    $("deltaOrders").className = "kpi-delta";
    drawSparkline($("sparkOrders"), data.orders.spark, "#3b82f6");

    $("valRevenue").textContent = "R$" + Math.round(data.revenue.value).toLocaleString("en-US");
    $("deltaRevenue").textContent = data.revenue.delta;
    $("deltaRevenue").className = "kpi-delta";
    drawSparkline($("sparkRevenue"), data.revenue.spark, "#38bdf8");

    $("valOtd").textContent = data.otd.value.toFixed(1) + "%";
    $("deltaOtd").textContent = data.otd.delta;
    $("deltaOtd").className = "kpi-delta " + (data.otd.tone === "good" ? "good" : data.otd.tone === "warn" ? "warn" : "");
    drawSparkline($("sparkOtd"), data.otd.spark, data.otd.tone === "warn" ? "#f59e0b" : "#10b981");

    $("valScore").textContent = data.score.value.toFixed(2) + " / 5";
    $("deltaScore").textContent = data.score.delta;
    $("deltaScore").className = "kpi-delta " + (data.score.tone === "good" ? "good" : data.score.tone === "warn" ? "warn" : "");
    drawSparkline($("sparkScore"), data.score.spark, "#8b5cf6");
  }

  function handleFilterChange() {
    loadKPIs();
    const r = state.result;
    const q = state.lastQuery;
    if (!q) return;
    // Skip re-running all-time views (RFM segments, seller rollups) since filters don't apply.
    if (r && r.all_time_only) return;
    runAnalysis({ question: q.question, mode: q.mode, sample_id: q.sample_id || null });
  }

  // ---------- Sidebar & starter rendering ----------
  function renderQuestionLibrary() {
    const groups = {};
    for (const s of state.samples) {
      (groups[s.category] = groups[s.category] || []).push(s);
    }
    const container = $("questionLibrary");
    container.innerHTML = Object.entries(groups)
      .map(
        ([cat, items]) => `
        <div class="qcat">
          <div class="qcat-title">${esc(cat)}</div>
          ${items
            .map(
              (s) => `
              <button class="qitem${state.selectedSampleId === s.id ? " active" : ""}" data-sample-id="${esc(s.id)}">
                <span>${esc(s.question)}</span>
                ${s.all_time_only ? `<span class="qtag" title="Computed across all states & years">All</span>` : ""}
              </button>`
            )
            .join("")}
        </div>`
      )
      .join("");

    container.querySelectorAll(".qitem").forEach((btn) => {
      btn.addEventListener("click", () => {
        const s = state.samples.find((x) => x.id === btn.dataset.sampleId);
        if (!s) return;
        state.selectedSampleId = s.id;
        setSamplePickerValue(s.id);
        setMode("sample");
        renderQuestionLibrary();
        closeMobileSidebar();
        runAnalysis({ question: s.question, mode: "sample", sample_id: s.id });
      });
    });
  }

  function setSamplePickerValue(id) {
    $("sampleSelect").value = id || "";
    const s = state.samples.find((x) => x.id === id);
    $("samplePickerLabel").textContent = s ? s.question : "Select a verified stakeholder question…";
  }

  function closeSamplePicker() {
    const menu = $("samplePickerMenu");
    const btn = $("samplePickerBtn");
    if (menu) menu.hidden = true;
    if (btn) btn.setAttribute("aria-expanded", "false");
  }

  function renderSampleSelect() {
    const menu = $("samplePickerMenu");
    const groups = {};
    for (const s of state.samples) {
      (groups[s.category] = groups[s.category] || []).push(s);
    }
    menu.innerHTML = Object.entries(groups)
      .map(
        ([cat, items]) => `
        <div class="picker-group">
          <div class="picker-group-label">${esc(cat)}</div>
          ${items
            .map(
              (s) => `
              <button type="button" class="picker-option${state.selectedSampleId === s.id ? " active" : ""}" data-id="${esc(s.id)}">
                <span>${esc(s.question)}</span>
                ${s.all_time_only ? `<span class="qtag">All-time</span>` : ""}
              </button>`
            )
            .join("")}
        </div>`
      )
      .join("");

    menu.querySelectorAll(".picker-option").forEach((btn) => {
      btn.addEventListener("click", () => {
        const s = state.samples.find((x) => x.id === btn.dataset.id);
        if (!s) return;
        state.selectedSampleId = s.id;
        setSamplePickerValue(s.id);
        closeSamplePicker();
        renderQuestionLibrary();
        renderSampleSelect();
      });
    });
  }

  function renderStarters(prompts) {
    const row = $("starterRow");
    if (!state.meta?.ai_configured) {
      row.innerHTML = "";
      return;
    }
    row.innerHTML = prompts
      .map((p) => `<button type="button" class="chip" data-prompt="${esc(p)}">${esc(p)}</button>`)
      .join("");
    row.querySelectorAll(".chip").forEach((btn) => {
      btn.addEventListener("click", () => {
        setMode("custom");
        $("questionInput").value = btn.dataset.prompt;
        runAnalysis({ question: btn.dataset.prompt, mode: "custom" });
      });
    });
  }

  function renderQuickCards() {
    const picks = state.samples.slice(0, 6);
    const grid = $("quickGrid");
    grid.innerHTML = picks
      .map(
        (s) => `
        <button type="button" class="quick-card" data-sample-id="${esc(s.id)}">
          <div class="qc-cat">${esc(s.category)}</div>
          <div class="qc-q">${esc(s.question)}</div>
        </button>`
      )
      .join("");
    grid.querySelectorAll(".quick-card").forEach((btn) => {
      btn.addEventListener("click", () => {
        const s = state.samples.find((x) => x.id === btn.dataset.sampleId);
        if (!s) return;
        state.selectedSampleId = s.id;
        setSamplePickerValue(s.id);
        setMode("sample");
        renderQuestionLibrary();
        runAnalysis({ question: s.question, mode: "sample", sample_id: s.id });
      });
    });
  }

  function renderHistory() {
    const lbl = $("historyLabel");
    const list = $("historyList");
    if (!state.history.length) {
      lbl.hidden = true;
      list.innerHTML = "";
      return;
    }
    lbl.hidden = false;
    list.innerHTML = state.history
      .map(
        (h, i) => `
        <button class="hitem" data-idx="${i}">
          <span>${esc(h.question)}</span>
        </button>`
      )
      .join("");
    list.querySelectorAll(".hitem").forEach((btn) => {
      btn.addEventListener("click", () => {
        const h = state.history[Number(btn.dataset.idx)];
        if (!h) return;
        closeMobileSidebar();
        runAnalysis({ question: h.question, mode: h.mode, sample_id: h.sample_id || null });
      });
    });
  }

  function setMode(mode) {
    state.mode = mode;
    $("modeCustomBtn").classList.toggle("active", mode === "custom");
    $("modeSampleBtn").classList.toggle("active", mode === "sample");
    $("customInputWrap").hidden = mode !== "custom";
    $("sampleSelectWrap").hidden = mode !== "sample";
    $("starterRow").hidden = mode !== "custom" || !state.meta?.ai_configured;
  }

  // ---------- Analysis flow ----------
  function setProgress(active, stage = 0, label = "Analyzing your question…") {
    $("progressCard").hidden = !active;
    $("analyzeBtn").disabled = active;
    $("progressTitle").textContent = label;
    const steps = [$("stepSql"), $("stepRun"), $("stepBrief")];
    steps.forEach((el, idx) => {
      el.classList.remove("active", "done");
      if (idx < stage) el.classList.add("done");
      else if (idx === stage) el.classList.add("active");
    });
  }

  async function runAnalysis({ question, mode, sample_id = null, regenerate = false }) {
    const q = (question || "").trim();
    if (!q) {
      toast("Please enter or select a question first.");
      return;
    }
    const seq = ++state.analysisSeq;
    state.lastQuery = { question: q, mode, sample_id };

    $("emptyState").hidden = true;
    $("errorCard").hidden = true;
    $("resultsDeck").hidden = true;

    setProgress(true, 0, mode === "sample" ? "Running verified query…" : "Writing SQL & preparing brief…");
    const timer1 = setTimeout(() => seq === state.analysisSeq && setProgress(true, 1, "Querying database…"), 350);
    const timer2 = setTimeout(() => seq === state.analysisSeq && setProgress(true, 2, "Writing executive brief…"), 900);

    try {
      const { ok, status, data } = await fetchJson("/api/analyze", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          question: q,
          mode,
          sample_id,
          state: state.filterState,
          year: state.filterYear,
          use_ai_brief: state.useAiBrief,
          regenerate,
        }),
      });
      clearTimeout(timer1);
      clearTimeout(timer2);
      if (seq !== state.analysisSeq) return; // A newer filter change superseded this request.
      setProgress(false);

      if (!ok) {
        showError(status, data);
        return;
      }

      state.result = data;
      state.sortCol = null;
      state.sortDir = "desc";
      state.tableFilter = "";
      $("tableSearch").value = "";
      state.chartType = "auto";
      document.querySelectorAll(".ctype-btn").forEach((b) => b.classList.toggle("active", b.dataset.ctype === "auto"));
      const numCols = data.columns.filter((c) => ["money", "pct", "int", "float"].includes(c.type));
      state.chartMetric = numCols[0]?.key || null;

      saveHistory({ question: q, mode, sample_id });
      renderResult();

      fetchJson("/api/ai/status").then((r) => r.ok && updateStatusPill(r.data));
    } catch (err) {
      clearTimeout(timer1);
      clearTimeout(timer2);
      if (seq !== state.analysisSeq) return;
      setProgress(false);
      showError(500, { error: "Could not reach the backend server. Make sure uvicorn is running." });
    }
  }

  function clearAnalysis() {
    state.analysisSeq++;
    setProgress(false);

    state.result = null;
    state.lastQuery = null;
    state.selectedSampleId = null;
    state.sortCol = null;
    state.sortDir = "desc";
    state.tableFilter = "";
    state.chartMetric = null;
    state.chartType = "auto";
    state.activeSvg = null;

    const filtersWereActive =
      state.filterState !== "All States" || state.filterYear !== "All Years";
    state.filterState = "All States";
    state.filterYear = "All Years";
    $("stateFilter").value = "All States";
    $("yearFilter").value = "All Years";

    $("questionInput").value = "";
    $("tableSearch").value = "";
    setSamplePickerValue("");
    closeSamplePicker();
    $("sqlDrawer").open = false;

    $("resultsDeck").hidden = true;
    $("errorCard").hidden = true;
    $("warningsArea").innerHTML = "";
    $("emptyState").hidden = false;
    hideTip();

    renderQuestionLibrary();
    renderSampleSelect();
    if (filtersWereActive) loadKPIs();

    if (state.mode === "custom") {
      $("questionInput").focus();
    }
  }

  function showError(status, data) {
    $("errorCard").hidden = false;
    const detail = Array.isArray(data.details) && data.details.length ? ` (${data.details[0].slice(0, 140)})` : "";
    if (status === 429) {
      $("errorTitle").textContent = "AI rate limit reached — cooling down";
      const wait = data.retry_in ? ` Try again in about ${Math.ceil(data.retry_in)}s.` : "";
      $("errorMessage").textContent =
        (data.error || "Providers are temporarily busy.") +
        wait +
        " Verified sample questions work instantly with zero quota.";
    } else if (status === 503 || data.kind === "unavailable") {
      $("errorTitle").textContent = "AI providers temporarily unavailable";
      $("errorMessage").textContent = (data.error || "Could not get an answer from AI.") + detail + " Verified sample questions work instantly.";
    } else if (data.kind === "blocked") {
      $("errorTitle").textContent = "Blocked by Safety Checks";
      $("errorMessage").textContent = data.error || "Blocked by Safety Checks: This query is not allowed.";
    } else if (data.kind === "cannot_answer") {
      $("errorTitle").textContent = "Couldn't understand that question";
      $("errorMessage").textContent = data.error || "Please ask a clear business question about NovaMart data.";
    } else if (data.kind === "no_key") {
      $("errorTitle").textContent = "API key needed for custom questions";
      $("errorMessage").textContent = data.error;
    } else {
      $("errorTitle").textContent = "Unable to complete analysis";
      $("errorMessage").textContent = data.error || "Unknown error occurred.";
    }
  }

  function renderResult() {
    const r = state.result;
    if (!r) return;
    $("resultsDeck").hidden = false;

    $("warningsArea").innerHTML = (r.warnings || [])
      .map((w) => `<div class="banner banner-warn"><div>${esc(w)}</div></div>`)
      .join("");

    $("resultQuestion").textContent = r.display_question || r.question;
    const isAiBrief = !String(r.brief_source).toLowerCase().includes("built-in");
    $("resultBadges").innerHTML = `
      <span class="badge">${esc(r.scope_label)}</span>
      <span class="badge primary">SQL: ${esc(r.sql_source)}${r.sql_time ? ` (${r.sql_time}s)` : ""}</span>
      <span class="badge ${isAiBrief ? "good" : ""}">Brief: ${esc(r.brief_source)}</span>
    `;
    $("briefContent").innerHTML = renderMarkdown(r.brief);
    $("regenBtn").hidden = !(r.mode === "custom" && state.meta?.ai_configured);
    $("sqlCode").innerHTML = highlightSQL(r.sql);

    if (r.empty) {
      $("chartStage").innerHTML = `<p class="muted" style="padding:24px 0;">No data to plot.</p>`;
      $("tableWrap").innerHTML = `<p class="muted" style="padding:16px;">0 rows returned.</p>`;
      $("tableMeta").textContent = "0 rows";
      $("chartControls").hidden = true;
      return;
    }

    const numCols = r.columns.filter((c) => ["money", "pct", "int", "float"].includes(c.type));
    const sel = $("chartMetricSelect");
    sel.innerHTML = numCols.map((c) => `<option value="${esc(c.key)}">${esc(c.label)}</option>`).join("");
    sel.value = state.chartMetric || numCols[0]?.key || "";
    sel.hidden = numCols.length <= 1;

    renderChart();
    renderTable();
  }

  // ---------- Interactive Custom SVG Chart ----------
  function pickDimColumn(cols, rows) {
    const nonNum = cols.filter((c) => c.type === "text" || c.type === "time");
    if (nonNum.length) return nonNum[0];
    const numTime = cols.filter((c) => c.type === "time");
    if (numTime.length) return numTime[0];
    return cols[0];
  }

  function renderChart() {
    const r = state.result;
    const stage = $("chartStage");
    if (!r || r.empty) return;

    // Single-row KPI grid
    if (r.rows.length === 1) {
      $("chartTitle").textContent = "Summary metrics";
      $("chartControls").hidden = true;
      state.activeSvg = null;
      stage.innerHTML =
        `<div class="scalar-grid">` +
        r.columns
          .map(
            (c, i) => `
          <div class="scalar-tile">
            <div class="st-label">${esc(c.label)}</div>
            <div class="st-val">${esc(formatVal(r.rows[0][i], c.type))}</div>
          </div>`
          )
          .join("") +
        `</div>`;
      return;
    }

    const dimCol = pickDimColumn(r.columns, r.rows);
    const dimIdx = r.columns.indexOf(dimCol);
    const numCols = r.columns.filter((c) => c.key !== dimCol.key && ["money", "pct", "int", "float"].includes(c.type));
    const valCol = numCols.find((c) => c.key === state.chartMetric) || numCols[0];

    if (!dimCol || !valCol) {
      $("chartControls").hidden = true;
      stage.innerHTML = `<p class="muted" style="padding:24px 0;">No numeric metric column available to chart.</p>`;
      return;
    }

    $("chartControls").hidden = false;
    const valIdx = r.columns.indexOf(valCol);
    const autoType = dimCol.type === "time" ? "line" : "bar";
    const chartType = state.chartType === "auto" ? autoType : state.chartType;
    $("chartTitle").textContent =
      chartType === "bar" ? `${valCol.label} by ${dimCol.label}` : `${valCol.label} over ${dimCol.label}`;

    let data = r.rows.map((row) => ({
      label: String(row[dimIdx] ?? "—"),
      value: Number(row[valIdx] ?? 0),
    }));

    if (chartType === "bar") {
      data = data.slice().sort((a, b) => b.value - a.value).slice(0, 25);
      renderHorizontalBarChart(stage, data, dimCol, valCol);
    } else {
      data = data.slice().sort((a, b) => a.label.localeCompare(b.label));
      renderLineOrAreaChart(stage, data, dimCol, valCol, chartType === "area");
    }
  }

  function showTip(e, label, value, type) {
    const tip = $("chartTooltip");
    tip.innerHTML = `<strong>${esc(label)}</strong><br>${esc(formatVal(value, type))}`;
    tip.hidden = false;
    const x = Math.min(window.innerWidth - 180, e.clientX + 14);
    const y = Math.max(10, e.clientY - 46);
    tip.style.left = x + "px";
    tip.style.top = y + "px";
  }

  function hideTip() {
    $("chartTooltip").hidden = true;
  }

  function cssVar(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }

  function renderHorizontalBarChart(stage, data, dimCol, valCol) {
    const width = 620;
    const rowH = 29;
    const topPad = 14;
    const bottomPad = 28;
    const leftPad = 148;
    const rightPad = 76;
    const height = Math.max(260, topPad + bottomPad + data.length * rowH);
    const plotW = width - leftPad - rightPad;
    const maxVal = Math.max(...data.map((d) => d.value), 0) || 1;
    const primary = cssVar("--chart-1") || "#3b82f6";
    const muted = cssVar("--text-muted") || "#94a3b8";
    const text = cssVar("--text") || "#f1f5f9";
    const grid = cssVar("--chart-grid") || "rgba(148,163,184,0.15)";

    const ticks = [0, 0.25, 0.5, 0.75, 1];
    const gridLines = ticks
      .map((t) => {
        const x = leftPad + t * plotW;
        return `
          <line x1="${x}" y1="${topPad}" x2="${x}" y2="${height - bottomPad}" stroke="${grid}" stroke-dasharray="3 3"/>
          <text x="${x}" y="${height - 8}" fill="${muted}" font-size="10.5" text-anchor="middle">${esc(formatCompact(t * maxVal, valCol.type))}</text>`;
      })
      .join("");

    const bars = data
      .map((d, i) => {
        const y = topPad + i * rowH;
        const barW = Math.max(2, (Math.max(0, d.value) / maxVal) * plotW);
        const trunc = d.label.length > 20 ? d.label.slice(0, 19) + "…" : d.label;
        return `
          <g class="bar-row" data-idx="${i}" style="cursor:pointer;">
            <text x="${leftPad - 10}" y="${y + rowH * 0.62}" fill="${text}" font-size="11.5" text-anchor="end">${esc(trunc)}</text>
            <rect x="${leftPad}" y="${y + 4}" width="${barW.toFixed(1)}" height="${rowH - 9}" rx="4" fill="url(#barGrad)" opacity="0.92"/>
            <text x="${leftPad + barW + 7}" y="${y + rowH * 0.62}" fill="${muted}" font-size="10.5">${esc(formatCompact(d.value, valCol.type))}</text>
          </g>`;
      })
      .join("");

    stage.innerHTML = `
      <svg class="chart-svg" viewBox="0 0 ${width} ${height}" role="img" aria-label="${esc(valCol.label)} by ${esc(dimCol.label)}">
        <defs>
          <linearGradient id="barGrad" x1="0" y1="0" x2="1" y2="0">
            <stop offset="0%" stop-color="${primary}" stop-opacity="0.82"/>
            <stop offset="100%" stop-color="${cssVar("--chart-2") || "#38bdf8"}"/>
          </linearGradient>
        </defs>
        ${gridLines}
        ${bars}
      </svg>`;

    const svg = stage.querySelector("svg");
    state.activeSvg = svg;
    svg.querySelectorAll(".bar-row").forEach((g) => {
      const d = data[Number(g.dataset.idx)];
      g.addEventListener("mousemove", (e) => showTip(e, d.label, d.value, valCol.type));
      g.addEventListener("mouseleave", hideTip);
    });
  }

  function renderLineOrAreaChart(stage, data, dimCol, valCol, isArea) {
    const width = 620;
    const height = 300;
    const padL = 62, padR = 20, padT = 18, padB = 42;
    const plotW = width - padL - padR;
    const plotH = height - padT - padB;
    const minVal = Math.min(0, ...data.map((d) => d.value));
    const maxVal = Math.max(...data.map((d) => d.value), 0) || 1;
    const span = maxVal - minVal || 1;
    const primary = cssVar("--chart-1") || "#3b82f6";
    const muted = cssVar("--text-muted") || "#94a3b8";
    const grid = cssVar("--chart-grid") || "rgba(148,163,184,0.15)";

    const pts = data.map((d, i) => ({
      x: padL + (data.length === 1 ? plotW / 2 : (i / (data.length - 1)) * plotW),
      y: padT + plotH - ((d.value - minVal) / span) * plotH,
      ...d,
    }));

    const yTicks = [0, 0.25, 0.5, 0.75, 1];
    const yGrid = yTicks
      .map((t) => {
        const val = minVal + t * span;
        const y = padT + plotH - t * plotH;
        return `
          <line x1="${padL}" y1="${y}" x2="${width - padR}" y2="${y}" stroke="${grid}" stroke-dasharray="3 3"/>
          <text x="${padL - 8}" y="${y + 4}" fill="${muted}" font-size="10.5" text-anchor="end">${esc(formatCompact(val, valCol.type))}</text>`;
      })
      .join("");

    const labelStep = Math.max(1, Math.ceil(pts.length / 8));
    const xLabels = pts
      .filter((_, i) => i % labelStep === 0 || i === pts.length - 1)
      .map(
        (p) =>
          `<text x="${p.x}" y="${height - 14}" fill="${muted}" font-size="10.5" text-anchor="middle">${esc(p.label.length > 10 ? p.label.slice(0, 10) : p.label)}</text>`
      )
      .join("");

    const poly = pts.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");
    const areaPath = isArea
      ? `<polygon points="${pts[0].x},${padT + plotH} ${poly} ${pts[pts.length - 1].x},${padT + plotH}" fill="url(#areaGrad)" />`
      : "";
    const dots = pts
      .map(
        (p, i) =>
          `<circle class="pt-dot" data-idx="${i}" cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="4.5" fill="${primary}" stroke="${cssVar("--surface")}" stroke-width="2" style="cursor:pointer;"/>`
      )
      .join("");

    stage.innerHTML = `
      <svg class="chart-svg" viewBox="0 0 ${width} ${height}" role="img" aria-label="${esc(valCol.label)} over ${esc(dimCol.label)}">
        <defs>
          <linearGradient id="areaGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="${primary}" stop-opacity="0.34"/>
            <stop offset="100%" stop-color="${primary}" stop-opacity="0.02"/>
          </linearGradient>
        </defs>
        ${yGrid}
        ${xLabels}
        ${areaPath}
        <polyline points="${poly}" fill="none" stroke="${primary}" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round"/>
        ${dots}
      </svg>`;

    const svg = stage.querySelector("svg");
    state.activeSvg = svg;
    svg.querySelectorAll(".pt-dot").forEach((c) => {
      const d = pts[Number(c.dataset.idx)];
      c.addEventListener("mousemove", (e) => showTip(e, d.label, d.value, valCol.type));
      c.addEventListener("mouseleave", hideTip);
    });
  }

  function downloadChartPng() {
    const svg = state.activeSvg;
    if (!svg) {
      toast("No chart to export.");
      return;
    }
    const clone = svg.cloneNode(true);
    const vb = svg.viewBox.baseVal;
    const scale = 2;
    const w = vb.width || 620;
    const h = vb.height || 300;
    clone.setAttribute("width", w);
    clone.setAttribute("height", h);
    const serialized = new XMLSerializer().serializeToString(clone);
    const blob = new Blob([serialized], { type: "image/svg+xml;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const img = new Image();
    img.onload = () => {
      const canvas = document.createElement("canvas");
      canvas.width = w * scale;
      canvas.height = h * scale;
      const ctx = canvas.getContext("2d");
      ctx.scale(scale, scale);
      ctx.fillStyle = cssVar("--surface") || "#0f1626";
      ctx.fillRect(0, 0, w, h);
      ctx.drawImage(img, 0, 0, w, h);
      URL.revokeObjectURL(url);
      canvas.toBlob((png) => {
        const a = document.createElement("a");
        a.href = URL.createObjectURL(png);
        a.download = "novamart_chart.png";
        a.click();
        toast("Chart downloaded as PNG");
      });
    };
    img.src = url;
  }

  // ---------- Sortable, searchable table ----------
  function renderTable() {
    const r = state.result;
    if (!r || r.empty) return;

    const filter = state.tableFilter.trim().toLowerCase();
    let rows = r.rows.slice();
    if (filter) {
      rows = rows.filter((row) => row.some((v) => String(v ?? "").toLowerCase().includes(filter)));
    }
    if (state.sortCol !== null) {
      const idx = r.columns.findIndex((c) => c.key === state.sortCol);
      if (idx >= 0) {
        const dir = state.sortDir === "asc" ? 1 : -1;
        rows.sort((a, b) => {
          const av = a[idx], bv = b[idx];
          if (typeof av === "number" && typeof bv === "number") return (av - bv) * dir;
          return String(av ?? "").localeCompare(String(bv ?? "")) * dir;
        });
      }
    }

    $("tableMeta").textContent = `${rows.length.toLocaleString()} row${rows.length === 1 ? "" : "s"}${r.truncated ? " (capped at 2,000)" : ""}`;

    const isNum = (t) => ["money", "pct", "int", "float"].includes(t);
    const thead =
      "<tr>" +
      r.columns
        .map((c) => {
          const arrow = state.sortCol === c.key ? (state.sortDir === "asc" ? " ▲" : " ▼") : "";
          return `<th data-col="${esc(c.key)}" class="${isNum(c.type) ? "num" : ""}">${esc(c.label)}${arrow}</th>`;
        })
        .join("") +
      "</tr>";
    const tbody = rows
      .map(
        (row) =>
          "<tr>" +
          r.columns
            .map((c, i) => `<td class="${isNum(c.type) ? "num" : ""}">${esc(formatVal(row[i], c.type))}</td>`)
            .join("") +
          "</tr>"
      )
      .join("");

    const wrap = $("tableWrap");
    wrap.innerHTML = `<table class="data-table"><thead>${thead}</thead><tbody>${tbody}</tbody></table>`;
    wrap.querySelectorAll("th").forEach((th) => {
      th.addEventListener("click", () => {
        const col = th.dataset.col;
        if (state.sortCol === col) {
          state.sortDir = state.sortDir === "asc" ? "desc" : "asc";
        } else {
          state.sortCol = col;
          state.sortDir = "desc";
        }
        renderTable();
      });
    });
  }

  // ---------- Exports & Modals ----------
  async function downloadCsv() {
    const r = state.result;
    if (!r || r.empty) return;
    const res = await fetch("/api/export/csv", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        columns: r.columns.map((c) => c.key),
        rows: r.rows,
      }),
    });
    if (!res.ok) {
      toast("CSV export failed.");
      return;
    }
    const blob = await res.blob();
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "novamart_results.csv";
    a.click();
    toast("CSV downloaded");
  }

  function downloadMd() {
    const r = state.result;
    if (!r) return;
    const title = r.display_question || r.question;
    const md = `# ${title}\n\n**Scope:** ${r.scope_label}\n**SQL source:** ${r.sql_source}\n\n${r.brief}\n\n## SQL Query\n\`\`\`sql\n${r.sql}\n\`\`\`\n`;
    const blob = new Blob([md], { type: "text/markdown;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "novamart_brief.md";
    a.click();
    toast("Brief downloaded (.md)");
  }

  async function openAdminModal() {
    $("adminModal").hidden = false;
    $("adminBody").innerHTML = "Loading status…";
    const { ok, data } = await fetchJson("/api/ai/status");
    if (!ok) {
      $("adminBody").innerHTML = `<p class="muted">Failed to load system status.</p>`;
      return;
    }
    updateStatusPill(data);
    const providers = (data.providers || [])
      .map(
        (p) => `
        <div class="provider-row">
          <div>
            <strong>${esc(p.name)}</strong>
            ${p.last_error ? `<div class="muted" style="font-size:11px;">${esc(p.last_error)}</div>` : ""}
          </div>
          <span class="badge ${p.ready ? "good" : ""}">${p.ready ? "Ready" : `Cooldown ${p.cooldown_s}s`}</span>
        </div>`
      )
      .join("");

    const views = (state.meta?.views || [])
      .map((v) => `<li><code>${esc(v.name)}</code> — ${esc(v.desc)}</li>`)
      .join("");

    $("adminBody").innerHTML = `
      <div class="admin-grid">
        <div class="admin-stat"><div class="as-k">API Calls (server uptime)</div><div class="as-v">${data.stats.llm_calls}</div></div>
        <div class="admin-stat"><div class="as-k">Cache Hits</div><div class="as-v">${data.stats.cache_hits} (${data.cache_entries} saved)</div></div>
        <div class="admin-stat"><div class="as-k">Rate-Limited Events</div><div class="as-v">${data.stats.rate_limited}</div></div>
        <div class="admin-stat"><div class="as-k">Key Source</div><div class="as-v" style="font-size:13px;">${esc(data.key_source)}</div></div>
      </div>
      <div class="section-label">AI Provider Queue (Sequential Fallback)</div>
      ${providers || `<p class="muted">No API keys configured. Curated templates still work.</p>`}
      <div class="section-label" style="margin-top:16px;">Approved Read-Only Views</div>
      <ul class="info-list">${views}</ul>
    `;
  }

  function closeMobileSidebar() {
    $("sidebar").classList.remove("open");
  }

  // ---------- Event wiring ----------
  function bindEvents() {
    $("themeToggle").addEventListener("click", () => {
      const cur = document.documentElement.getAttribute("data-theme");
      applyTheme(cur === "dark" ? "light" : "dark");
    });

    $("openSidebarBtn").addEventListener("click", () => $("sidebar").classList.add("open"));
    $("closeSidebarBtn").addEventListener("click", closeMobileSidebar);

    $("stateFilter").addEventListener("change", (e) => {
      state.filterState = e.target.value;
      handleFilterChange();
    });
    $("yearFilter").addEventListener("change", (e) => {
      state.filterYear = e.target.value;
      handleFilterChange();
    });
    $("aiBriefToggle").addEventListener("change", (e) => {
      state.useAiBrief = e.target.checked;
    });

    $("modeCustomBtn").addEventListener("click", () => { closeSamplePicker(); setMode("custom"); });
    $("modeSampleBtn").addEventListener("click", () => setMode("sample"));

    $("samplePickerBtn").addEventListener("click", (e) => {
      e.stopPropagation();
      const menu = $("samplePickerMenu");
      const open = menu.hidden;
      menu.hidden = !open;
      $("samplePickerBtn").setAttribute("aria-expanded", String(open));
    });
    document.addEventListener("click", (e) => {
      if (!$("sampleSelectWrap").contains(e.target)) closeSamplePicker();
    });

    $("askForm").addEventListener("submit", (e) => {
      e.preventDefault();
      if (state.mode === "sample") {
        const id = $("sampleSelect").value;
        const s = state.samples.find((x) => x.id === id);
        if (!s) {
          toast("Select a verified question first.");
          return;
        }
        state.selectedSampleId = s.id;
        renderQuestionLibrary();
        runAnalysis({ question: s.question, mode: "sample", sample_id: s.id });
      } else {
        const q = $("questionInput").value.trim();
        runAnalysis({ question: q, mode: "custom" });
      }
    });

    $("clearBtn").addEventListener("click", clearAnalysis);

    $("trySampleBtn").addEventListener("click", () => {
      const first = state.samples[0];
      if (!first) return;
      state.selectedSampleId = first.id;
      setSamplePickerValue(first.id);
      setMode("sample");
      renderQuestionLibrary();
      renderSampleSelect();
      runAnalysis({ question: first.question, mode: "sample", sample_id: first.id });
    });

    $("copyBriefBtn").addEventListener("click", () => {
      if (!state.result) return;
      navigator.clipboard?.writeText(state.result.brief).then(() => toast("Brief copied to clipboard"));
    });
    $("downloadMdBtn").addEventListener("click", downloadMd);
    $("regenBtn").addEventListener("click", () => {
      const r = state.result;
      if (!r) return;
      runAnalysis({ question: r.question, mode: "custom", regenerate: true });
    });

    $("copySqlBtn").addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (!state.result) return;
      navigator.clipboard?.writeText(state.result.sql).then(() => toast("SQL copied to clipboard"));
    });

    $("chartMetricSelect").addEventListener("change", (e) => {
      state.chartMetric = e.target.value;
      renderChart();
    });
    document.querySelectorAll(".ctype-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.chartType = btn.dataset.ctype;
        document.querySelectorAll(".ctype-btn").forEach((b) => b.classList.toggle("active", b === btn));
        renderChart();
      });
    });
    $("downloadPngBtn").addEventListener("click", downloadChartPng);

    $("tableSearch").addEventListener("input", (e) => {
      state.tableFilter = e.target.value;
      renderTable();
    });
    $("downloadCsvBtn").addEventListener("click", downloadCsv);

    $("openGuideBtn").addEventListener("click", () => ($("guideModal").hidden = false));
    $("openAdminBtn").addEventListener("click", openAdminModal);
    $("statusPill").addEventListener("click", openAdminModal);

    document.querySelectorAll("[data-close]").forEach((btn) => {
      btn.addEventListener("click", () => ($(btn.dataset.close).hidden = true));
    });
    document.querySelectorAll(".modal-backdrop").forEach((bd) => {
      bd.addEventListener("click", (e) => {
        if (e.target === bd) bd.hidden = true;
      });
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        $("guideModal").hidden = true;
        $("adminModal").hidden = true;
        closeSamplePicker();
      }
    });
  }

  document.addEventListener("DOMContentLoaded", init);
})();
