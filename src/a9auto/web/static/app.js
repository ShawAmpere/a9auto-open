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
    configSource: "yaml",
    defaultTomlPath: "",
    garagePositions: {
      mp3: [],
      spotlight: [],
      showroom: [],
    },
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

  const PERIODIC_TASKS = [
    { chk: "cfg-chk-carhunt", inp: "cfg-carhunt-int", key: "car_hunt_interval_min", def: 61 },
    { chk: "cfg-chk-special-hunt", inp: "cfg-special-hunt-int", key: "special_hunt_interval_min", def: 61 },
    { chk: "cfg-chk-showroom", inp: "cfg-showroom-int", key: "showroom_interval_min", def: 61 },
    { chk: "cfg-chk-spotlight", inp: "cfg-spotlight-int", key: "spotlight_interval_min", def: 61 },
    { chk: "cfg-chk-bounty", inp: "cfg-bounty-int", key: "bounty_racing_interval_min", def: 61 },
    { chk: "cfg-chk-free-pack", inp: "cfg-free-pack-int", key: "free_pack_interval_min", def: 182 },
    { chk: "cfg-chk-gp-pack", inp: "cfg-gp-pack-int", key: "gp_pack_interval_min", def: 242 },
    { chk: "cfg-chk-sponsor-pack", inp: "cfg-sponsor-pack-int", key: "sponsor_pack_interval_min", def: 182 },
    { chk: "cfg-chk-vip-pack", inp: "cfg-vip-pack-int", key: "vip_pack_interval_min", def: 182 },
    { chk: "cfg-chk-daily-claim", inp: "cfg-daily-claim-int", key: "daily_claim_interval_min", def: 182 },
    { chk: "cfg-chk-restart", inp: "cfg-restart-int", key: "restart_interval_min", def: 180 },
  ];

  const GARAGE_KEYS = ["mp3", "spotlight", "showroom"];

  function parseIntSafe(val, fallback) {
    const n = parseInt(String(val ?? "").trim(), 10);
    return Number.isFinite(n) ? n : fallback;
  }

  function parseFloatSafe(val, fallback) {
    const n = parseFloat(String(val ?? "").trim());
    return Number.isFinite(n) ? n : fallback;
  }

  function parseCsvList(val) {
    return String(val ?? "")
      .split(/[,，\n]/)
      .map((s) => s.trim())
      .filter(Boolean);
  }

  function normalizeGarageList(raw) {
    if (!Array.isArray(raw)) return [];
    const out = [];
    for (const item of raw) {
      if (Array.isArray(item) && item.length === 2) {
        const r = parseInt(item[0], 10);
        const c = parseInt(item[1], 10);
        if (Number.isFinite(r) && Number.isFinite(c) && r >= 1 && c >= 1) {
          out.push([r, c]);
        }
      }
    }
    return out;
  }

  function parseGarageJsonInput(text) {
    const trimmed = String(text ?? "").trim();
    if (!trimmed) return [];
    try {
      const parsed = JSON.parse(trimmed);
      if (!Array.isArray(parsed)) return null;
      const out = [];
      for (const item of parsed) {
        if (!Array.isArray(item) || item.length !== 2) return null;
        const r = parseInt(item[0], 10);
        const c = parseInt(item[1], 10);
        if (!Number.isFinite(r) || !Number.isFinite(c) || r < 1 || c < 1) return null;
        out.push([r, c]);
      }
      return out;
    } catch {
      return null;
    }
  }

  function setConfigSource(source) {
    state.configSource = source === "toml" ? "toml" : "yaml";
    document.querySelectorAll("#cfg-source-segment .seg-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.cfgSource === state.configSource);
    });
    const tomlPanel = $("cfg-toml-panel");
    if (tomlPanel) {
      tomlPanel.classList.toggle("hidden", state.configSource !== "toml");
    }
  }

  function setActiveMode(mode) {
    const valid = ["mp1", "mp2", "mp3", "custom", "career"].includes(mode) ? mode : "mp2";
    const sel = $("cfg-task-mode");
    if (sel) sel.value = valid;
    document.querySelectorAll("#cfg-mode-segment .seg-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.mode === valid);
    });
    document.querySelectorAll(".mode-card[data-mode-card]").forEach((card) => {
      card.classList.toggle("mode-active", card.dataset.modeCard === valid);
    });
  }

  function syncPeriodicItemStyle(chkEl, enabled) {
    const item = chkEl ? chkEl.closest(".periodic-item") : null;
    if (item) item.classList.toggle("enabled", Boolean(enabled));
  }

  function syncCareerPresetChips() {
    const val = String($("cfg-career-chapter")?.value ?? "").trim();
    document.querySelectorAll("[data-career-preset]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.careerPreset === val);
    });
  }

  function renderGarageGrid(key) {
    const container = $(`garage-grid-${key}`);
    const jsonInput = $(`garage-json-${key}`);
    const extraNote = $(`garage-extra-${key}`);
    if (!container) return;

    const list = state.garagePositions[key] || [];
    const orderMap = new Map();
    const extras = [];
    list.forEach(([r, c], idx) => {
      orderMap.set(`${r},${c}`, idx + 1);
      if (r > 2 || c > 6) extras.push([r, c]);
    });

    let html = "";
    for (let r = 1; r <= 2; r++) {
      let cells = `<span class="garage-row-label">row${r}</span>`;
      for (let c = 1; c <= 6; c++) {
        const order = orderMap.get(`${r},${c}`);
        const selCls = order ? "selected" : "";
        const orderBadge = order ? `<span class="garage-order">#${order}</span>` : "";
        cells += `<button type="button" class="garage-cell ${selCls}" data-garage-key="${key}" data-row="${r}" data-col="${c}" title="第 ${r} 行 第 ${c} 列">${r},${c}${orderBadge}</button>`;
      }
      html += `<div class="garage-row">${cells}</div>`;
    }
    container.innerHTML = html;

    if (jsonInput) {
      jsonInput.value = JSON.stringify(list);
    }
    if (extraNote) {
      if (extras.length > 0) {
        extraNote.textContent = `包含自定义行/列坐标 (已保留): ${JSON.stringify(extras)}`;
        extraNote.classList.remove("hidden");
      } else {
        extraNote.textContent = "";
        extraNote.classList.add("hidden");
      }
    }
  }

  function toggleGarageCell(key, r, c) {
    const list = state.garagePositions[key] || [];
    const idx = list.findIndex(([row, col]) => row === r && col === c);
    if (idx >= 0) {
      list.splice(idx, 1);
    } else {
      list.push([r, c]);
    }
    state.garagePositions[key] = list;
    renderGarageGrid(key);
  }

  async function refreshStatusQuietly() {
    try {
      const st = await apiJson("/api/status");
      renderStatus(st);
    } catch {
      // ignore transient status refresh error
    }
  }

  async function loadConfig() {
    try {
      const res = await apiJson("/api/config");
      state.config = res.config;
      state.defaultTomlPath = res.default_toml_path || "config.toml";
      $("config-path-label").textContent = `路径: ${res.config_path}`;
      const tomlPathInput = $("cfg-toml-path");
      if (tomlPathInput && !tomlPathInput.value.trim()) {
        tomlPathInput.value = res.default_toml_path || "config.toml";
      }
      populateConfigForm(res.config);
      $("config-feedback").classList.add("hidden");
    } catch (err) {
      showConfigFeedback("err", err.message);
    }
  }

  function populateConfigForm(cfg) {
    if (!cfg) return;

    // Task mode & periodic intervals
    setActiveMode(cfg.task?.mode || "mp2");
    PERIODIC_TASKS.forEach(({ chk, inp, key }) => {
      const val = Math.max(0, parseIntSafe(cfg.task?.[key], 0));
      const inpEl = $(inp);
      const chkEl = $(chk);
      if (inpEl) inpEl.value = val;
      if (chkEl) {
        chkEl.checked = val > 0;
        syncPeriodicItemStyle(chkEl, val > 0);
      }
    });
    const clashEl = $("cfg-clash-enabled");
    if (clashEl) {
      clashEl.checked = Boolean(cfg.task?.clash_enabled);
      syncPeriodicItemStyle(clashEl, clashEl.checked);
    }

    // Mode-specific cards
    $("cfg-mp1-cars").value = (cfg.mp1?.car_features || []).join(", ");

    $("cfg-mp2-slipstream").checked = Boolean(cfg.mp2?.slipstream_mode ?? true);
    $("cfg-mp2-cars").value = (cfg.mp2?.car_features || []).join(", ");

    $("cfg-mp3-free-refuel").checked = Boolean(cfg.mp3?.free_refuel ?? false);
    state.garagePositions.mp3 = normalizeGarageList(cfg.mp3?.garage_positions);
    renderGarageGrid("mp3");

    $("cfg-carhunt-blue-tokens").checked = Boolean(cfg.carhunt?.use_blue_tokens ?? false);
    $("cfg-carhunt-free-refuel").checked = Boolean(cfg.carhunt?.free_refuel ?? false);
    $("cfg-carhunt-free-ticket").checked = Boolean(cfg.carhunt?.free_ticket_refill ?? true);
    $("cfg-carhunt-page-feature").value = cfg.carhunt?.page_feature ?? "";
    $("cfg-carhunt-cars").value = (cfg.carhunt?.car_features || []).join(", ");
    $("cfg-carhunt-track-name").value = cfg.carhunt?.track_name ?? "";

    $("cfg-special-hunt-stage").value = cfg.special_hunt?.stage ?? 6;
    $("cfg-special-hunt-blue-tokens").checked = Boolean(cfg.special_hunt?.use_blue_tokens ?? false);
    $("cfg-special-hunt-free-ticket").checked = Boolean(cfg.special_hunt?.free_ticket_refill ?? true);
    $("cfg-special-hunt-page-feature").value = cfg.special_hunt?.page_feature ?? "";
    $("cfg-special-hunt-track-name").value = cfg.special_hunt?.track_name ?? "";

    $("cfg-spotlight-stage").value = cfg.spotlight?.stage ?? 1;
    $("cfg-spotlight-free-ticket").checked = Boolean(cfg.spotlight?.free_ticket_refill ?? true);
    $("cfg-spotlight-page-feature").value = cfg.spotlight?.page_feature ?? "";
    state.garagePositions.spotlight = normalizeGarageList(cfg.spotlight?.garage_positions);
    renderGarageGrid("spotlight");

    $("cfg-showroom-stage").value = cfg.showroom?.stage ?? 1;
    $("cfg-showroom-free-refuel").checked = Boolean(cfg.showroom?.free_refuel ?? true);
    $("cfg-showroom-free-ticket").checked = Boolean(cfg.showroom?.free_ticket_refill ?? true);
    state.garagePositions.showroom = normalizeGarageList(cfg.showroom?.garage_positions);
    renderGarageGrid("showroom");

    $("cfg-career-chapter").value = cfg.career?.chapter_position ?? 6;
    syncCareerPresetChips();
    $("cfg-career-cars").value = (cfg.career?.car_features || []).join(", ");

    $("cfg-custom-event-type").value = cfg.custom?.event_type || "daily";
    $("cfg-custom-position").value = cfg.custom?.position ?? 1;
    $("cfg-custom-page-feature").value = cfg.custom?.page_feature ?? "";
    $("cfg-custom-cars").value = (cfg.custom?.car_features || []).join(", ");
    $("cfg-custom-track-name").value = cfg.custom?.track_name ?? "";

    // Extra config
    $("cfg-extra-enabled").checked = Boolean(cfg.extra?.enabled ?? false);
    $("cfg-extra-schedule").value = (cfg.extra?.task_schedule || []).join(", ");
    $("cfg-extra-time-limit").value = cfg.extra?.time_limit_min ?? 0;
    $("cfg-extra-credit-threshold").value = cfg.extra?.credit_claim_threshold ?? 0;
    $("cfg-extra-showroom-lock").value = cfg.extra?.showroom_stage_lock ?? 0;
    $("cfg-extra-mp3-fallback").value = cfg.extra?.mp3_fallback_mode || "mp2";
    $("cfg-extra-kicked-pause").value = cfg.extra?.kicked_pause_min ?? 0;

    // Runtime
    $("cfg-dry-run").checked = Boolean(cfg.runtime?.dry_run);
    $("cfg-kill-hotkey").value = cfg.runtime?.kill_switch_hotkey || "F12";
    $("cfg-log-level").value = cfg.runtime?.log_level || "INFO";
    $("cfg-data-dir").value = cfg.runtime?.data_dir || "data";
    $("cfg-logs-dir").value = cfg.runtime?.logs_dir || "logs";
    $("cfg-web-host").value = cfg.runtime?.web_host || "127.0.0.1";
    $("cfg-web-port").value = cfg.runtime?.web_port ?? 8765;

    // Window
    $("cfg-win-keywords").value = (cfg.window?.title_keywords || []).join(", ");
    $("cfg-focus-guard").checked = Boolean(cfg.window?.focus_guard ?? true);
    $("cfg-lock-resize").checked = Boolean(cfg.window?.lock_resize ?? false);
    $("cfg-resize-preset").value = cfg.window?.resize_preset || "1920x1080";
    $("cfg-black-timeout").value = cfg.window?.black_screen_timeout_s ?? 30;
    $("cfg-restart-wait").value = cfg.window?.restart_wait_s ?? 10;
    $("cfg-custom-launch-path").value = cfg.window?.custom_launch_path ?? "";

    // Safety
    $("cfg-spend-guard").checked = Boolean(cfg.safety?.spend_guard_enabled ?? true);
    $("cfg-allow-spend").checked = Boolean(cfg.safety?.allow_premium_spend ?? false);
    $("cfg-max-spends").value = cfg.safety?.max_premium_spends_per_session ?? 0;
    $("cfg-confirm-disable-spend").checked = false;

    // Race
    $("cfg-anti-spike").value = cfg.race?.anti_spike_max_jump_per_sec ?? 24.0;
    $("cfg-anti-spike-frames").value = cfg.race?.anti_spike_confirm_frames ?? 2;
    $("cfg-catchup").checked = Boolean(cfg.race?.catchup_enabled ?? true);
    $("cfg-catchup-max-gap").value = cfg.race?.catchup_max_gap ?? 2;
    $("cfg-stall-exit").value = cfg.race?.progress_stall_exit_s ?? 60;
    $("cfg-max-duration").value = cfg.race?.max_race_duration_s ?? 300;
  }

  function collectConfigForm() {
    // Commit any hand-edited garage JSON inputs before collecting
    GARAGE_KEYS.forEach((key) => {
      const jsonInput = $(`garage-json-${key}`);
      if (jsonInput) {
        const parsed = parseGarageJsonInput(jsonInput.value);
        if (parsed !== null) {
          state.garagePositions[key] = parsed;
        }
      }
    });

    const taskCfg = {
      mode: $("cfg-task-mode").value || "mp2",
      clash_enabled: $("cfg-clash-enabled").checked,
    };
    PERIODIC_TASKS.forEach(({ inp, key }) => {
      taskCfg[key] = Math.max(0, parseIntSafe($(inp).value, 0));
    });

    return {
      runtime: {
        dry_run: $("cfg-dry-run").checked,
        kill_switch_hotkey: $("cfg-kill-hotkey").value.trim() || "F12",
        log_level: $("cfg-log-level").value || "INFO",
        data_dir: $("cfg-data-dir").value.trim() || "data",
        logs_dir: $("cfg-logs-dir").value.trim() || "logs",
        web_host: $("cfg-web-host").value.trim() || "127.0.0.1",
        web_port: Math.max(1, Math.min(65535, parseIntSafe($("cfg-web-port").value, 8765))),
      },
      window: {
        title_keywords: parseCsvList($("cfg-win-keywords").value),
        focus_guard: $("cfg-focus-guard").checked,
        lock_resize: $("cfg-lock-resize").checked,
        resize_preset: $("cfg-resize-preset").value || "1920x1080",
        black_screen_timeout_s: Math.max(1, parseIntSafe($("cfg-black-timeout").value, 30)),
        restart_wait_s: Math.max(0, parseIntSafe($("cfg-restart-wait").value, 10)),
        custom_launch_path: $("cfg-custom-launch-path").value.trim(),
      },
      safety: {
        spend_guard_enabled: $("cfg-spend-guard").checked,
        allow_premium_spend: $("cfg-allow-spend").checked,
        max_premium_spends_per_session: Math.max(0, parseIntSafe($("cfg-max-spends").value, 0)),
      },
      race: {
        anti_spike_max_jump_per_sec: parseFloatSafe($("cfg-anti-spike").value, 24.0),
        anti_spike_confirm_frames: Math.max(1, parseIntSafe($("cfg-anti-spike-frames").value, 2)),
        catchup_enabled: $("cfg-catchup").checked,
        catchup_max_gap: Math.max(0, parseIntSafe($("cfg-catchup-max-gap").value, 2)),
        progress_stall_exit_s: Math.max(10, parseIntSafe($("cfg-stall-exit").value, 60)),
        max_race_duration_s: Math.max(30, parseIntSafe($("cfg-max-duration").value, 300)),
      },
      task: taskCfg,
      extra: {
        enabled: $("cfg-extra-enabled").checked,
        task_schedule: parseCsvList($("cfg-extra-schedule").value),
        time_limit_min: Math.max(0, parseIntSafe($("cfg-extra-time-limit").value, 0)),
        credit_claim_threshold: Math.max(0, parseIntSafe($("cfg-extra-credit-threshold").value, 0)),
        showroom_stage_lock: Math.max(0, parseIntSafe($("cfg-extra-showroom-lock").value, 0)),
        mp3_fallback_mode: $("cfg-extra-mp3-fallback").value || "mp2",
        kicked_pause_min: Math.max(0, parseIntSafe($("cfg-extra-kicked-pause").value, 0)),
      },
      mp1: {
        car_features: parseCsvList($("cfg-mp1-cars").value),
      },
      mp2: {
        slipstream_mode: $("cfg-mp2-slipstream").checked,
        car_features: parseCsvList($("cfg-mp2-cars").value),
      },
      mp3: {
        garage_positions: state.garagePositions.mp3.map(([r, c]) => [r, c]),
        free_refuel: $("cfg-mp3-free-refuel").checked,
      },
      carhunt: {
        use_blue_tokens: $("cfg-carhunt-blue-tokens").checked,
        free_refuel: $("cfg-carhunt-free-refuel").checked,
        free_ticket_refill: $("cfg-carhunt-free-ticket").checked,
        page_feature: $("cfg-carhunt-page-feature").value.trim(),
        car_features: parseCsvList($("cfg-carhunt-cars").value),
        track_name: $("cfg-carhunt-track-name").value.trim(),
      },
      special_hunt: {
        stage: Math.max(1, parseIntSafe($("cfg-special-hunt-stage").value, 6)),
        use_blue_tokens: $("cfg-special-hunt-blue-tokens").checked,
        free_ticket_refill: $("cfg-special-hunt-free-ticket").checked,
        page_feature: $("cfg-special-hunt-page-feature").value.trim(),
        track_name: $("cfg-special-hunt-track-name").value.trim(),
      },
      spotlight: {
        stage: Math.max(1, parseIntSafe($("cfg-spotlight-stage").value, 1)),
        free_ticket_refill: $("cfg-spotlight-free-ticket").checked,
        garage_positions: state.garagePositions.spotlight.map(([r, c]) => [r, c]),
        page_feature: $("cfg-spotlight-page-feature").value.trim(),
      },
      showroom: {
        stage: Math.max(1, parseIntSafe($("cfg-showroom-stage").value, 1)),
        free_refuel: $("cfg-showroom-free-refuel").checked,
        free_ticket_refill: $("cfg-showroom-free-ticket").checked,
        garage_positions: state.garagePositions.showroom.map(([r, c]) => [r, c]),
      },
      career: {
        chapter_position: Math.max(1, parseIntSafe($("cfg-career-chapter").value, 6)),
        car_features: parseCsvList($("cfg-career-cars").value),
      },
      custom: {
        position: Math.max(1, parseIntSafe($("cfg-custom-position").value, 1)),
        event_type: $("cfg-custom-event-type").value || "daily",
        page_feature: $("cfg-custom-page-feature").value.trim(),
        car_features: parseCsvList($("cfg-custom-cars").value),
        track_name: $("cfg-custom-track-name").value.trim(),
      },
    };
  }

  function showConfigFeedback(kind, msg) {
    const el = $("config-feedback");
    el.textContent = msg;
    el.className = `alert alert-${kind}`;
    el.classList.remove("hidden");
  }

  function initConfigEditor() {
    $("config-form").addEventListener("submit", (e) => e.preventDefault());

    // Config source switch (yaml vs toml)
    document.querySelectorAll("#cfg-source-segment .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => setConfigSource(btn.dataset.cfgSource));
    });

    // Primary mode segmented switch
    document.querySelectorAll("#cfg-mode-segment .seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => setActiveMode(btn.dataset.mode));
    });
    $("cfg-task-mode").addEventListener("change", (e) => setActiveMode(e.target.value));

    // Periodic task checkboxes <-> minute inputs
    PERIODIC_TASKS.forEach(({ chk, inp, def }) => {
      const chkEl = $(chk);
      const inpEl = $(inp);
      if (chkEl && inpEl) {
        chkEl.addEventListener("change", () => {
          if (chkEl.checked) {
            if (parseIntSafe(inpEl.value, 0) <= 0) {
              inpEl.value = def;
            }
          } else {
            inpEl.value = 0;
          }
          syncPeriodicItemStyle(chkEl, chkEl.checked);
        });
        inpEl.addEventListener("input", () => {
          const val = parseIntSafe(inpEl.value, 0);
          chkEl.checked = val > 0;
          syncPeriodicItemStyle(chkEl, val > 0);
        });
      }
    });

    const clashEl = $("cfg-clash-enabled");
    if (clashEl) {
      clashEl.addEventListener("change", () => syncPeriodicItemStyle(clashEl, clashEl.checked));
    }

    // Career preset chips
    document.querySelectorAll("[data-career-preset]").forEach((btn) => {
      btn.addEventListener("click", () => {
        $("cfg-career-chapter").value = btn.dataset.careerPreset;
        syncCareerPresetChips();
      });
    });
    $("cfg-career-chapter").addEventListener("input", syncCareerPresetChips);

    // Interactive 2x6 garage grids (delegated clicks + JSON input sync + clear)
    GARAGE_KEYS.forEach((key) => {
      const grid = $(`garage-grid-${key}`);
      if (grid) {
        grid.addEventListener("click", (e) => {
          const cell = e.target.closest(".garage-cell");
          if (!cell) return;
          const r = parseInt(cell.dataset.row, 10);
          const c = parseInt(cell.dataset.col, 10);
          if (Number.isFinite(r) && Number.isFinite(c)) {
            toggleGarageCell(key, r, c);
          }
        });
      }
      const jsonInput = $(`garage-json-${key}`);
      if (jsonInput) {
        jsonInput.addEventListener("change", () => {
          const parsed = parseGarageJsonInput(jsonInput.value);
          if (parsed === null) {
            showConfigFeedback("err", `${key} 车库位置 JSON 格式无效，示例: [[1,1],[2,3]]`);
            renderGarageGrid(key);
            return;
          }
          state.garagePositions[key] = parsed;
          renderGarageGrid(key);
        });
      }
      renderGarageGrid(key);
    });

    document.querySelectorAll("[data-garage-clear]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const key = btn.dataset.garageClear;
        if (GARAGE_KEYS.includes(key)) {
          state.garagePositions[key] = [];
          renderGarageGrid(key);
        }
      });
    });

    // Reload button
    $("btn-cfg-reload").addEventListener("click", loadConfig);

    // Reset defaults button
    $("btn-cfg-reset").addEventListener("click", async () => {
      if (!window.confirm("确认将全部配置恢复为 data/config.default.yaml 默认值并热重载？")) {
        return;
      }
      try {
        const res = await apiJson("/api/config/reset-defaults", { method: "POST" });
        state.config = res.config;
        populateConfigForm(res.config);
        await refreshStatusQuietly();
        showConfigFeedback("ok", `已恢复默认配置并热重载：${res.config_path}`);
      } catch (err) {
        showConfigFeedback("err", err.message);
      }
    });

    // Import legacy config.toml button
    $("btn-cfg-import-toml").addEventListener("click", async () => {
      const tomlText = $("cfg-toml-text").value.trim();
      const tomlPath = $("cfg-toml-path").value.trim();
      if (!tomlText && !tomlPath) {
        showConfigFeedback("err", "请填写 config.toml 文件路径或粘贴 TOML 内容。");
        return;
      }
      try {
        const res = await apiJson("/api/config/import-toml", {
          method: "POST",
          body: JSON.stringify({
            path: tomlText ? undefined : tomlPath,
            toml_text: tomlText || undefined,
            save: $("cfg-toml-save-yaml").checked,
            confirm_disable_spend_guard: $("cfg-confirm-disable-spend").checked,
          }),
        });
        state.config = res.config;
        populateConfigForm(res.config);
        await refreshStatusQuietly();
        showConfigFeedback(
          "ok",
          `已成功导入 config.toml (${res.source}) 并热重载${res.saved ? `（已保存至 ${res.config_path}）` : ""}。消费熔断保持开启。`
        );
      } catch (err) {
        showConfigFeedback("err", `导入 config.toml 失败：${err.message}`);
      }
    });

    // Save config button
    $("btn-cfg-save").addEventListener("click", async () => {
      const payload = {
        confirm_disable_spend_guard: $("cfg-confirm-disable-spend").checked,
        config: collectConfigForm(),
      };

      try {
        const res = await apiJson("/api/config", {
          method: "PUT",
          body: JSON.stringify(payload),
        });
        state.config = res.config;
        populateConfigForm(res.config);
        await refreshStatusQuietly();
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
