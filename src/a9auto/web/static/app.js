(() => {
  "use strict";

  const ACTION_ORDER = ["L", "R", "X", "Y", "LL", "RR", "B", "BB", "YY-1", "YY-2", "YY-3"];

  const state = {
    status: null,
    logs: [],
    tracks: [],
    selectedTrackKey: null,
    selectedTrackDetail: null,
    config: null,
    ws: null,
    wsReconnectTimer: null,
  };

  const $ = (id) => document.getElementById(id);

  function fmtTime(ts) {
    if (!ts) return "--";
    const d = new Date(ts * 1000);
    return d.toLocaleTimeString("zh-CN", { hour12: false });
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  async function apiJson(url, options = {}) {
    const resp = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const text = await resp.text();
    let data = null;
    try {
      data = text ? JSON.parse(text) : null;
    } catch {
      data = { detail: text };
    }
    if (!resp.ok) {
      const detail = data?.detail;
      const msg = typeof detail === "string"
        ? detail
        : (detail?.message ? `${detail.message}: ${(detail.errors || []).join("; ")}` : `HTTP ${resp.status}`);
      throw new Error(msg);
    }
    return data;
  }

  // ==================== Tabs ====================

  function initTabs() {
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const target = btn.dataset.tab;
        document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
        document.querySelectorAll(".tab-panel").forEach((p) => {
          p.classList.toggle("active", p.id === `tab-${target}`);
        });
        if (target === "tracks" && state.tracks.length === 0) loadTracks();
        if (target === "stats") loadStatsAndIncidents();
        if (target === "config") loadConfig();
      });
    });
  }

  // ==================== Status & Control ====================

  function renderStatus(st) {
    if (!st) return;
    state.status = st;

    const runState = st.state || "IDLE";
    const badgeState = $("badge-state");
    badgeState.textContent = `状态: ${runState}`;
    badgeState.className = "badge " + (
      runState === "RUNNING" ? "badge-running"
        : runState.startsWith("PAUSED") ? "badge-paused"
          : runState === "STOPPED" ? "badge-stopped" : "badge-idle"
    );

    const badgeDry = $("badge-dryrun");
    badgeDry.textContent = st.dry_run ? "DRY-RUN 空跑" : "REAL 真实输入";
    badgeDry.className = "badge " + (st.dry_run ? "badge-info" : "badge-warn");
    $("ctrl-dryrun-toggle").checked = Boolean(st.dry_run);

    const focused = Boolean(st.focus_ok ?? st.focused);
    const guardOn = Boolean(st.focus?.guard_enabled ?? st.focus_guard_enabled ?? true);
    const badgeFocus = $("badge-focus");
    badgeFocus.textContent = guardOn ? (focused ? "焦点: 游戏前台" : "焦点: 未聚焦") : "焦点守卫: 关闭";
    badgeFocus.className = "badge " + (focused ? "badge-ok" : "badge-muted");

    const spendOn = Boolean(st.spend_guard_enabled);
    const badgeSpend = $("badge-spend");
    badgeSpend.textContent = spendOn ? "消费熔断: 开启" : "消费熔断: 已放开";
    badgeSpend.className = "badge " + (spendOn ? "badge-ok" : "badge-danger");

    const vigemInstalled = Boolean(st.vigem_installed ?? st.vigem?.installed);
    const vigemDriverInstalled = Boolean(st.vigem?.driver_installed);
    const vigemPkgInstalled = Boolean(st.vigem?.vgamepad_installed);
    const vigemMessage = st.vigem?.message || "";
    const badgeVigem = $("badge-vigem");
    if (vigemInstalled) {
      badgeVigem.textContent = "ViGEmBus: 已就绪";
      badgeVigem.className = "badge badge-ok";
    } else if (vigemDriverInstalled && !vigemPkgInstalled) {
      badgeVigem.textContent = "ViGEmBus 驱动已就绪（缺 vgamepad）";
      badgeVigem.className = "badge badge-warn";
    } else {
      badgeVigem.textContent = "ViGEmBus: 未安装";
      badgeVigem.className = "badge badge-warn";
    }
    badgeVigem.title = vigemMessage;

    const vigemAlert = $("vigem-alert");
    if (!vigemInstalled) {
      if (vigemDriverInstalled && !vigemPkgInstalled) {
        const detail = vigemMessage ? `（${escapeHtml(vigemMessage)}）` : "";
        vigemAlert.innerHTML = `<strong>提示：ViGEmBus 驱动已就绪（缺 vgamepad）。</strong> 请安装 <code>vgamepad</code>（<code>pip install vgamepad</code>），或保持 Dry-Run 模式离线运行。${detail}`;
      } else {
        const hint = st.vigem_installer_path
          ? `检测到本地安装包：<code>${escapeHtml(st.vigem_installer_path)}</code>`
          : `请安装 ViGEmBus 驱动（${escapeHtml(st.vigem?.download_url || "https://github.com/nefarius/ViGEmBus/releases")}），或保持 Dry-Run 模式离线运行。`;
        const detail = vigemMessage ? ` <span>${escapeHtml(vigemMessage)}</span>` : "";
        vigemAlert.innerHTML = `<strong>提示：未检测到 ViGEmBus 虚拟手柄驱动。</strong> ${hint}${detail}`;
      }
      vigemAlert.classList.remove("hidden");
    } else {
      vigemAlert.classList.add("hidden");
    }

    $("kill-hotkey-label").textContent = st.kill_switch_hotkey || "F12";
    $("kpi-state").textContent = runState;
    $("kpi-mode").textContent = st.mode || "--";
    $("kpi-track").textContent = st.track_cn || st.track || "未识别";
    $("kpi-page").textContent = st.current_page || st.page || "--";

    const prog = typeof st.progress === "number" && st.progress >= 0 ? st.progress : -1;
    $("kpi-progress").textContent = prog >= 0 ? `${prog}%` : "--";
    $("kpi-progress-fill").style.width = prog >= 0 ? `${Math.min(100, prog)}%` : "0%";

    const blocked = st.spend_guard?.blocked_count ?? 0;
    const uptime = Math.round(st.uptime_s || 0);
    $("kpi-uptime").textContent = `${uptime}s / 拦截 ${blocked} 次`;
  }

  function appendLog(entry) {
    if (!entry) return;
    state.logs.push(entry);
    if (state.logs.length > 500) state.logs.shift();
    renderLogs();
  }

  function renderLogs() {
    const filter = $("log-level-filter").value;
    const box = $("log-console");
    const items = filter === "ALL" ? state.logs : state.logs.filter((l) => (l.level || "INFO") === filter);
    box.innerHTML = items.map((l) => {
      const lvl = escapeHtml(l.level || "INFO");
      const src = l.source ? `[${escapeHtml(l.source)}] ` : "";
      return `<div class="log-line log-${lvl}"><span class="log-ts">${fmtTime(l.timestamp)}</span>[${lvl}] ${src}${escapeHtml(l.message)}</div>`;
    }).join("");
    if ($("log-autoscroll").checked) {
      box.scrollTop = box.scrollHeight;
    }
  }

  function connectWebSocket() {
    if (state.ws && state.ws.readyState === WebSocket.OPEN) return;
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/ws/events`);
    state.ws = ws;

    ws.onopen = () => {
      $("badge-ws").textContent = "WS: 已连接";
      $("badge-ws").className = "badge badge-ok";
    };

    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.type === "init") {
          renderStatus(msg.status);
          state.logs = Array.isArray(msg.logs) ? msg.logs : [];
          renderLogs();
        } else if (msg.type === "status") {
          renderStatus(msg.status || msg.data);
        } else if (msg.type === "log") {
          const entry = msg.message !== undefined ? msg : (msg.data || msg);
          appendLog(entry);
        }
      } catch {
        // ignore malformed frame
      }
    };

    ws.onclose = () => {
      $("badge-ws").textContent = "WS: 重连中";
      $("badge-ws").className = "badge badge-warn";
      clearTimeout(state.wsReconnectTimer);
      state.wsReconnectTimer = setTimeout(connectWebSocket, 2000);
    };

    ws.onerror = () => ws.close();
  }

  function initControls() {
    const bindAction = (id, url, bodyFn) => {
      $(id).addEventListener("click", async () => {
        try {
          const payload = bodyFn ? bodyFn() : undefined;
          const res = await apiJson(url, {
            method: "POST",
            body: payload !== undefined ? JSON.stringify(payload) : undefined,
          });
          if (res?.status) renderStatus(res.status);
        } catch (err) {
          appendLog({ timestamp: Date.now() / 1000, level: "ERROR", source: "ui", message: err.message });
        }
      });
    };

    bindAction("btn-start", "/api/control/start", () => ({ dry_run: $("ctrl-dryrun-toggle").checked }));
    bindAction("btn-pause", "/api/control/pause");
    bindAction("btn-resume", "/api/control/resume");
    bindAction("btn-stop", "/api/control/stop");
    bindAction("btn-kill", "/api/control/kill");

    $("ctrl-dryrun-toggle").addEventListener("change", async (e) => {
      try {
        const res = await apiJson("/api/control/dry-run", {
          method: "POST",
          body: JSON.stringify({ enabled: e.target.checked }),
        });
        if (res?.status) renderStatus(res.status);
      } catch (err) {
        appendLog({ timestamp: Date.now() / 1000, level: "ERROR", source: "ui", message: err.message });
      }
    });

    $("log-level-filter").addEventListener("change", renderLogs);
    $("btn-clear-logs").addEventListener("click", () => {
      state.logs = [];
      renderLogs();
    });
  }

  // ==================== Tracks & Timeline ====================

  async function loadTracks() {
    const q = $("track-search").value.trim();
    const customOnly = $("track-custom-only").checked;
    const params = new URLSearchParams();
    if (q) params.set("q", q);
    if (customOnly) params.set("custom_only", "true");
    try {
      const data = await apiJson(`/api/tracks?${params.toString()}`);
      state.tracks = data.tracks || [];
      $("tracks-count-badge").textContent = `${data.filtered}/${data.total} 条 (自定义 ${data.custom_count})`;
      renderTrackList();
    } catch (err) {
      $("track-list").innerHTML = `<div class="alert alert-err">${escapeHtml(err.message)}</div>`;
    }
  }

  function renderTrackList() {
    const container = $("track-list");
    if (!state.tracks.length) {
      container.innerHTML = `<div class="empty-state">无匹配赛道</div>`;
      return;
    }
    container.innerHTML = state.tracks.map((t) => {
      const active = t.key === state.selectedTrackKey ? "active" : "";
      const tag = t.is_custom ? `<span class="badge badge-ok">custom</span>` : `<span class="badge badge-muted">${escapeHtml(t.source || "bundled")}</span>`;
      return `
        <button class="track-item ${active}" data-key="${escapeHtml(t.key)}">
          <div class="track-item-top">
            <span>${escapeHtml(t.key)}</span>
            ${tag}
          </div>
          <div class="track-item-sub">
            <span>${escapeHtml(t.trackcn || "--")} ${t.location ? `· ${escapeHtml(t.location)}` : ""}</span>
            <span>${t.action_count} 动作</span>
          </div>
        </button>`;
    }).join("");

    container.querySelectorAll(".track-item").forEach((btn) => {
      btn.addEventListener("click", () => selectTrack(btn.dataset.key));
    });
  }

  async function selectTrack(key) {
    state.selectedTrackKey = key;
    renderTrackList();
    try {
      const detail = await apiJson(`/api/tracks/${encodeURIComponent(key)}`);
      state.selectedTrackDetail = detail;
      renderTrackDetail(detail);
    } catch (err) {
      showTrackFeedback("err", err.message);
    }
  }

  function renderTrackDetail(detail) {
    $("track-empty-hint").classList.add("hidden");
    $("track-detail-wrap").classList.remove("hidden");
    $("track-editor-feedback").classList.add("hidden");

    $("track-title").textContent = detail.trackcn ? `${detail.key} (${detail.trackcn})` : detail.key;
    $("track-meta-line").textContent = `地区: ${detail.location || "--"} · 长度: ${detail.length || 0}m · 原始动作: ${detail.action_count} · 生效动作: ${detail.effective_action_count}`;
    $("track-source-badge").textContent = detail.is_custom ? `自定义 (${detail.source})` : `内置 (${detail.source || "bundled"})`;
    $("track-source-badge").className = "badge " + (detail.is_custom ? "badge-ok" : "badge-info");
    $("track-need-improve").checked = Boolean(detail.need_improve);

    renderTimeline(detail);
    renderActionInputs(detail.raw_actions || {});
  }

  function renderTimeline(detail) {
    const showEff = $("track-show-effective").checked;
    const events = showEff ? (detail.effective_events || []) : (detail.events || []);
    const grouped = {};
    ACTION_ORDER.forEach((a) => { grouped[a] = []; });
    events.forEach((ev) => {
      if (!grouped[ev.action]) grouped[ev.action] = [];
      grouped[ev.action].push(ev);
    });

    const lanesEl = $("track-timeline");
    const nonEmpty = ACTION_ORDER.filter((a) => grouped[a].length > 0);
    const toDraw = nonEmpty.length ? nonEmpty : ACTION_ORDER.slice(0, 6);

    lanesEl.innerHTML = toDraw.map((act) => {
      const chips = grouped[act].map((ev) => {
        const pct = Math.max(0, Math.min(100, Number(ev.progress) + Number(ev.delay || 0) * 0.1));
        const widthPct = ev.duration > 0 ? Math.min(25, Math.max(1.2, ev.duration * 1.4)) : 1.1;
        const title = `${act} @ ${ev.progress}%${ev.delay ? ` (+${ev.delay}s)` : ""}${ev.duration ? ` 持续 ${ev.duration}s` : ""}`;
        return `<div class="lane-chip act-${act}" style="left:${pct}%;width:${widthPct}%" title="${escapeHtml(title)}">${ev.progress}</div>`;
      }).join("");
      return `
        <div class="timeline-lane">
          <div class="lane-label">${act}</div>
          <div class="lane-track">${chips}</div>
        </div>`;
    }).join("");
  }

  function renderActionInputs(rawActions) {
    const grid = $("track-action-inputs");
    grid.innerHTML = ACTION_ORDER.map((act) => {
      const arr = Array.isArray(rawActions[act]) ? rawActions[act] : [];
      const val = arr.join(", ");
      return `
        <div class="action-field">
          <label for="act-in-${act}">${act}</label>
          <input id="act-in-${act}" data-action="${act}" class="input" value="${escapeHtml(val)}" placeholder="逗号分隔，例: 12, 24.5-1.16" />
        </div>`;
    }).join("");
  }

  function collectActionInputs() {
    const actions = {};
    ACTION_ORDER.forEach((act) => {
      const el = $(`act-in-${act}`);
      const text = (el ? el.value : "").trim();
      if (!text) {
        actions[act] = [];
        return;
      }
      actions[act] = text.split(",").map((s) => s.trim()).filter(Boolean).map((tok) => {
        if (/^\d+$/.test(tok)) return parseInt(tok, 10);
        if (/^\d+\.\d+$/.test(tok)) return parseFloat(tok);
        return tok;
      });
    });
    return actions;
  }

  function showTrackFeedback(kind, msg) {
    const el = $("track-editor-feedback");
    el.textContent = msg;
    el.className = `alert alert-${kind}`;
    el.classList.remove("hidden");
  }

  function initTrackEditor() {
    let searchTimer = null;
    $("track-search").addEventListener("input", () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(loadTracks, 200);
    });
    $("track-custom-only").addEventListener("change", loadTracks);
    $("track-show-effective").addEventListener("change", () => {
      if (state.selectedTrackDetail) renderTimeline(state.selectedTrackDetail);
    });

    $("btn-qa-add").addEventListener("click", () => {
      const act = $("qa-action").value;
      const tok = $("qa-token").value.trim();
      if (!tok) return;
      const el = $(`act-in-${act}`);
      if (!el) return;
      el.value = el.value.trim() ? `${el.value.trim()}, ${tok}` : tok;
      $("qa-token").value = "";
    });

    $("btn-track-validate").addEventListener("click", async () => {
      if (!state.selectedTrackKey) return;
      try {
        const res = await apiJson(`/api/tracks/${encodeURIComponent(state.selectedTrackKey)}/validate`, {
          method: "POST",
          body: JSON.stringify({ actions: collectActionInputs() }),
        });
        if (res.valid) {
          showTrackFeedback("ok", `校验通过：共展开 ${res.event_count} 个动作事件。`);
        } else {
          showTrackFeedback("err", `校验失败：${(res.errors || []).join("；")}`);
        }
      } catch (err) {
        showTrackFeedback("err", err.message);
      }
    });

    $("btn-track-save").addEventListener("click", async () => {
      if (!state.selectedTrackKey) return;
      try {
        const res = await apiJson(`/api/tracks/${encodeURIComponent(state.selectedTrackKey)}/custom`, {
          method: "PUT",
          body: JSON.stringify({
            actions: collectActionInputs(),
            need_improve: $("track-need-improve").checked,
          }),
        });
        showTrackFeedback("ok", `已保存自定义跑法至：${res.saved_path}`);
        if (res.track) {
          state.selectedTrackDetail = res.track;
          renderTrackDetail(res.track);
        }
        loadTracks();
      } catch (err) {
        showTrackFeedback("err", err.message);
      }
    });
  }

  // ==================== OCR Debugger ====================

  async function refreshRoi(testFrame) {
    const params = new URLSearchParams();
    if (testFrame) params.set("test_frame", "true");
    if ($("roi-include-core").checked) params.set("include_core", "true");
    else params.set("include_core", "false");
    if ($("roi-include-rules").checked) params.set("include_rules", "true");
    const rules = $("roi-rules-input").value.trim();
    if (rules) params.set("rules", rules);

    const jsonParams = new URLSearchParams(params);
    jsonParams.set("format", "json");

    try {
      const meta = await apiJson(`/api/debug/roi?${jsonParams.toString()}`);
      $("roi-mode-badge").textContent = `模式: ${meta.mode || "--"}`;
      $("roi-count-badge").textContent = `${(meta.annotations || []).length} 项`;
      renderRoiTable(meta.annotations || []);

      const img = $("roi-preview-img");
      const ph = $("roi-placeholder");
      if (meta.available) {
        params.set("format", "jpeg");
        params.set("_t", String(Date.now()));
        img.src = `/api/debug/roi?${params.toString()}`;
        img.classList.remove("hidden");
        ph.classList.add("hidden");
      } else {
        img.classList.add("hidden");
        ph.textContent = meta.detail || "当前无实时采集画面，可点击“离线预览 (Test Frame)”查看 ROI 布局。";
        ph.classList.remove("hidden");
      }
    } catch (err) {
      $("roi-placeholder").textContent = `加载失败: ${err.message}`;
      $("roi-placeholder").classList.remove("hidden");
      $("roi-preview-img").classList.add("hidden");
    }
  }

  function renderRoiTable(annotations) {
    const tbody = $("roi-table-body");
    if (!annotations.length) {
      tbody.innerHTML = `<tr><td colspan="5" class="empty-state">暂无 ROI 记录</td></tr>`;
      return;
    }
    tbody.innerHTML = annotations.map((a) => {
      const rect = Array.isArray(a.rect_1080p) ? `[${a.rect_1080p.join(", ")}]` : "--";
      const matchBadge = a.matched === true
        ? `<span class="badge badge-ok">命中</span>`
        : a.matched === false
          ? `<span class="badge badge-danger">未命中</span>`
          : `<span class="badge badge-muted">配置框</span>`;
      return `
        <tr>
          <td><code>${escapeHtml(a.name)}</code></td>
          <td>${escapeHtml(a.category || "--")}</td>
          <td><code>${escapeHtml(rect)}</code></td>
          <td>${escapeHtml(a.text || "")}</td>
          <td>${matchBadge}</td>
        </tr>`;
    }).join("");
  }

  function initOcrDebugger() {
    $("btn-roi-live").addEventListener("click", () => refreshRoi(false));
    $("btn-roi-test").addEventListener("click", () => refreshRoi(true));
  }

  // ==================== Stats & Incidents ====================

  async function loadStatsAndIncidents() {
    try {
      const [stats, inc] = await Promise.all([
        apiJson("/api/stats"),
        apiJson("/api/incidents"),
      ]);
      renderStats(stats);
      renderIncidents(inc);
    } catch (err) {
      $("stats-breakdowns").innerHTML = `<div class="alert alert-err">${escapeHtml(err.message)}</div>`;
    }
  }

  function renderStats(s) {
    $("st-total").textContent = s.total_races ?? 0;
    $("st-counted").textContent = s.counted_races ?? 0;
    $("st-dryrun").textContent = s.dry_run_races ?? 0;
    $("st-duration").textContent = `${s.avg_duration_s ?? 0}s`;
    $("st-rank").textContent = s.avg_rank != null ? `#${s.avg_rank}` : "--";
    $("st-restarts").textContent = `${s.restarts ?? 0} / ${s.unsupported_track_count ?? 0}`;

    const rows = [];
    const byMode = s.by_mode || {};
    Object.entries(byMode).forEach(([k, v]) => rows.push(`模式 · ${k}`, `${v} 场`));
    const ranks = s.ranks || {};
    Object.entries(ranks).forEach(([k, v]) => rows.push(`第 ${k} 名`, `${v} 次`));

    const bk = $("stats-breakdowns");
    if (!rows.length) {
      bk.innerHTML = `<div class="empty-state">暂无比赛统计记录</div>`;
    } else {
      let html = "";
      for (let i = 0; i < rows.length; i += 2) {
        html += `<div class="breakdown-row"><span>${escapeHtml(rows[i])}</span><strong>${escapeHtml(rows[i + 1])}</strong></div>`;
      }
      bk.innerHTML = html;
    }

    const recent = (s.recent_races || []).slice().reverse();
    const tbody = $("stats-recent-body");
    if (!recent.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-state">暂无近期记录</td></tr>`;
    } else {
      tbody.innerHTML = recent.map((r) => `
        <tr>
          <td>${fmtTime(r.timestamp || r.ended_at)}</td>
          <td>${escapeHtml(r.mode || "--")}</td>
          <td>${escapeHtml(r.track_name_cn || r.track_key || "--")}</td>
          <td>${r.duration_s ?? 0}s</td>
          <td>${r.rank != null ? `#${r.rank}` : "--"}</td>
          <td>${escapeHtml(r.exit_reason || "--")}</td>
        </tr>`).join("");
    }
  }

  function renderIncidents(payload) {
    const list = payload.incidents || [];
    $("incidents-count-badge").textContent = `${list.length} 条`;
    const grid = $("incidents-list");
    if (!list.length) {
      grid.innerHTML = `<div class="empty-state">暂无异常快照（触发超时或异常页面时会自动保存在 logs/incidents/）</div>`;
      return;
    }
    grid.innerHTML = list.map((item) => {
      const thumb = item.has_image && item.image_url
        ? `<img class="incident-thumb" src="${escapeHtml(item.image_url)}" data-title="${escapeHtml(item.id)}" alt="快照" />`
        : `<div class="incident-meta">无截图附件</div>`;
      return `
        <div class="incident-card">
          <strong>${escapeHtml(item.reason || item.id)}</strong>
          <div class="incident-meta">${fmtTime(item.timestamp)} · 页面: ${escapeHtml(item.page_name || "--")} · 赛道: ${escapeHtml(item.track_key || "--")}</div>
          ${item.ocr_text ? `<div class="incident-meta">OCR: ${escapeHtml(item.ocr_text.slice(0, 120))}</div>` : ""}
          ${thumb}
        </div>`;
    }).join("");

    grid.querySelectorAll(".incident-thumb").forEach((img) => {
      img.addEventListener("click", () => {
        $("img-modal-title").textContent = img.dataset.title || "现场快照";
        $("img-modal-pic").src = img.src;
        $("img-modal").classList.remove("hidden");
      });
    });
  }

  // ==================== Config Editor ====================

  async function loadConfig() {
    try {
      const res = await apiJson("/api/config");
      state.config = res.config;
      $("config-path-label").textContent = `路径: ${res.config_path}`;
      populateConfigForm(res.config);
      $("config-feedback").classList.add("hidden");
    } catch (err) {
      showConfigFeedback("err", err.message);
    }
  }

  function populateConfigForm(cfg) {
    $("cfg-dry-run").checked = Boolean(cfg.runtime?.dry_run);
    $("cfg-kill-hotkey").value = cfg.runtime?.kill_switch_hotkey || "F12";
    $("cfg-log-level").value = cfg.runtime?.log_level || "INFO";

    $("cfg-win-keywords").value = (cfg.window?.title_keywords || []).join(", ");
    $("cfg-focus-guard").checked = Boolean(cfg.window?.focus_guard);
    $("cfg-lock-resize").checked = Boolean(cfg.window?.lock_resize);
    $("cfg-resize-preset").value = cfg.window?.resize_preset || "1920x1080";
    $("cfg-black-timeout").value = cfg.window?.black_screen_timeout_s ?? 30;
    $("cfg-restart-wait").value = cfg.window?.restart_wait_s ?? 10;

    $("cfg-spend-guard").checked = Boolean(cfg.safety?.spend_guard_enabled ?? true);
    $("cfg-allow-spend").checked = Boolean(cfg.safety?.allow_premium_spend ?? false);
    $("cfg-max-spends").value = cfg.safety?.max_premium_spends_per_session ?? 0;
    $("cfg-confirm-disable-spend").checked = false;

    $("cfg-task-mode").value = cfg.task?.mode || "mp2";
    $("cfg-mp2-slipstream").checked = Boolean(cfg.mp2?.slipstream_mode ?? true);
    $("cfg-carhunt-int").value = cfg.task?.car_hunt_interval_min ?? 61;
    $("cfg-showroom-int").value = cfg.task?.showroom_interval_min ?? 61;

    $("cfg-anti-spike").value = cfg.race?.anti_spike_max_jump_per_sec ?? 24.0;
    $("cfg-catchup").checked = Boolean(cfg.race?.catchup_enabled ?? true);
    $("cfg-stall-exit").value = cfg.race?.progress_stall_exit_s ?? 60;
    $("cfg-max-duration").value = cfg.race?.max_race_duration_s ?? 300;
  }

  function showConfigFeedback(kind, msg) {
    const el = $("config-feedback");
    el.textContent = msg;
    el.className = `alert alert-${kind}`;
    el.classList.remove("hidden");
  }

  function initConfigEditor() {
    $("btn-cfg-reload").addEventListener("click", loadConfig);
    $("btn-cfg-save").addEventListener("click", async () => {
      const keywords = $("cfg-win-keywords").value.split(",").map((s) => s.trim()).filter(Boolean);
      const payload = {
        confirm_disable_spend_guard: $("cfg-confirm-disable-spend").checked,
        config: {
          runtime: {
            dry_run: $("cfg-dry-run").checked,
            kill_switch_hotkey: $("cfg-kill-hotkey").value.trim() || "F12",
            log_level: $("cfg-log-level").value,
          },
          window: {
            title_keywords: keywords,
            focus_guard: $("cfg-focus-guard").checked,
            lock_resize: $("cfg-lock-resize").checked,
            resize_preset: $("cfg-resize-preset").value,
            black_screen_timeout_s: parseInt($("cfg-black-timeout").value, 10) || 30,
            restart_wait_s: parseInt($("cfg-restart-wait").value, 10) || 0,
          },
          safety: {
            spend_guard_enabled: $("cfg-spend-guard").checked,
            allow_premium_spend: $("cfg-allow-spend").checked,
            max_premium_spends_per_session: parseInt($("cfg-max-spends").value, 10) || 0,
          },
          task: {
            mode: $("cfg-task-mode").value,
            car_hunt_interval_min: parseInt($("cfg-carhunt-int").value, 10) || 0,
            showroom_interval_min: parseInt($("cfg-showroom-int").value, 10) || 0,
          },
          mp2: {
            slipstream_mode: $("cfg-mp2-slipstream").checked,
          },
          race: {
            anti_spike_max_jump_per_sec: parseFloat($("cfg-anti-spike").value) || 24.0,
            catchup_enabled: $("cfg-catchup").checked,
            progress_stall_exit_s: parseInt($("cfg-stall-exit").value, 10) || 60,
            max_race_duration_s: parseInt($("cfg-max-duration").value, 10) || 300,
          },
        },
      };

      try {
        const res = await apiJson("/api/config", {
          method: "PUT",
          body: JSON.stringify(payload),
        });
        state.config = res.config;
        $("cfg-confirm-disable-spend").checked = false;
        showConfigFeedback("ok", `配置已保存并热重载：${res.config_path}`);
      } catch (err) {
        showConfigFeedback("err", err.message);
      }
    });
  }

  // ==================== Modal & Bootstrap ====================

  function initModal() {
    $("img-modal-close").addEventListener("click", () => $("img-modal").classList.add("hidden"));
    $("img-modal").addEventListener("click", (e) => {
      if (e.target.id === "img-modal") $("img-modal").classList.add("hidden");
    });
  }

  async function boot() {
    initTabs();
    initControls();
    initTrackEditor();
    initOcrDebugger();
    initConfigEditor();
    initModal();
    $("btn-refresh-stats").addEventListener("click", loadStatsAndIncidents);

    try {
      const [st, logsPayload] = await Promise.all([
        apiJson("/api/status"),
        apiJson("/api/logs?limit=80"),
      ]);
      renderStatus(st);
      state.logs = logsPayload.logs || [];
      renderLogs();
    } catch (err) {
      appendLog({ timestamp: Date.now() / 1000, level: "ERROR", source: "ui", message: `初始化失败: ${err.message}` });
    }
    connectWebSocket();
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
