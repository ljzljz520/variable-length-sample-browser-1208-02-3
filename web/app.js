/* 变长采样段计量浏览窗前端：无依赖原生 JS + Canvas。 */
"use strict";

const $ = (id) => document.getElementById(id);

const state = {
  tapes: [],
  session: null,            // {sid, kind, tape}
  snapshot: null,
  chunkSize: 1024,
  running: false,
  runToken: 0,
  file: null,
  fileOffset: 0,
  selectedSeg: null,        // 已完成且正在展示曲线的 seg_id
  liveSeg: null,            // 正在跟踪实时前缀的接收中段 seg_id
  lastLiveFetch: 0,
  liveInFlight: false,
  lastDraw: null,
  log: [],
};

/* ------------------------------------------------------------------ utils */

function fmtBytes(n) {
  if (n == null || Number.isNaN(n)) return "–";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KiB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(2)} MiB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GiB`;
}

function fmtInt(n) {
  return n == null ? "–" : Number(n).toLocaleString("zh-CN");
}

function nowTime() {
  const d = new Date();
  const p = (x) => String(x).padStart(2, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

async function getJSON(path) {
  const res = await fetch(path, { cache: "no-store" });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

async function postJSON(path, obj) {
  const res = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(obj || {}),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

async function postRaw(path, buf) {
  const res = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/octet-stream" },
    body: buf,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

/* ------------------------------------------------------------------ log */

function addLogEntries(events) {
  for (const ev of events || []) {
    state.log.push({ time: nowTime(), ...ev });
  }
  if (state.log.length > 220) state.log.splice(0, state.log.length - 220);
  renderLog();
}

function addInfo(text, cls = "info") {
  state.log.push({ time: nowTime(), type: "info", message: text, logClass: cls });
  if (state.log.length > 220) state.log.splice(0, state.log.length - 220);
  renderLog();
}

function eventText(ev) {
  switch (ev.type) {
    case "tape_header":
      return `读取全局头：整带清单 ${ev.manifest_count} 段，整带 ${fmtBytes(ev.tape_len)}`;
    case "manifest":
      return `整带清单解析完成：${ev.count} 段；段号 / 点数 / 偏移作为核对基准`;
    case "segment_start":
      return `开始接收段 #${ev.seg_id}：${fmtInt(ev.points)} 点（${ev.format_name}），载荷 ${fmtBytes(ev.payload_len)}`;
    case "segment_complete":
      return `登记完成 段 #${ev.seg_id}：${fmtInt(ev.points)} 点，CRC ${(ev.crc32 >>> 0).toString(16).padStart(8, "0")} 通过，曲线可展开`;
    case "tape_complete":
      return `整带接收完成：${ev.segments} 段全部登记，末字节与清单 tape_len 对齐`;
    case "error":
      return `接收错误：${ev.message}`;
    default:
      return ev.message || ev.type;
  }
}

function renderLog() {
  const box = $("logBox");
  const frag = document.createDocumentFragment();
  for (const ev of state.log.slice(-140)) {
    const line = document.createElement("div");
    let cls = "log-line";
    if (ev.type === "error") cls += " log-error";
    else if (ev.type === "segment_complete") cls += " log-complete";
    else if (ev.type === "segment_start") cls += " log-start";
    else if (ev.type === "manifest" || ev.type === "tape_header") cls += " log-manifest";
    else if (ev.type === "tape_complete") cls += " log-done";
    line.className = cls + (ev.logClass ? ` log-${ev.logClass}` : "");
    const t = document.createElement("span");
    t.className = "log-time";
    t.textContent = ev.time || nowTime();
    const m = document.createElement("span");
    m.className = "log-msg";
    m.textContent = eventText(ev);
    line.append(t, m);
    frag.appendChild(line);
  }
  box.innerHTML = "";
  box.appendChild(frag);
  box.scrollTop = box.scrollHeight;
}

/* ------------------------------------------------------------------ sessions */

function resetViewState() {
  state.selectedSeg = null;
  state.liveSeg = null;
  state.lastDraw = null;
  state.log = [];
  state.file = null;
  state.fileOffset = 0;
  const empty = $("curveEmpty");
  empty.classList.remove("hidden");
  empty.innerHTML =
    "在左侧清单中点击「展开」查看已完成段的曲线；<br>点击「接收中」的段可查看未收全段的实时前缀曲线。";
  const ctx = $("curveCanvas").getContext("2d");
  ctx.clearRect(0, 0, $("curveCanvas").width, $("curveCanvas").height);
  $("curveTitle").textContent = "曲线浏览";
  $("curveMeta").textContent = "";
}

async function loadTapeListAndStart() {
  const data = await getJSON("/api/tapes");
  state.tapes = data.tapes || [];
  const sel = $("tapeSelect");
  sel.innerHTML = "";
  if (state.tapes.length === 0) {
    const o = document.createElement("option");
    o.value = "";
    o.textContent = "（tapes/ 目录下没有试带，可上传本地 .tape）";
    sel.appendChild(o);
    setModeHint("未发现内置试带：可用「上传本地试带…」送入 STAPETP1 格式文件。", "warn");
    return;
  }
  for (const t of state.tapes) {
    const o = document.createElement("option");
    o.value = t.name;
    const count = t.manifest_count == null ? "清单读取失败" : `${t.manifest_count} 段`;
    o.textContent = `${t.name} · ${fmtBytes(t.size)} · ${count}`;
    sel.appendChild(o);
  }
  const demo = state.tapes.find((t) => t.name.startsWith("demo")) || state.tapes[0];
  sel.value = demo.name;
  await startTapeSession(demo.name);
}

async function startTapeSession(name) {
  stopRun();
  resetViewState();
  const tape = state.tapes.find((t) => t.name === name);
  const wantChunk = name.startsWith("bench") ? 1024 * 1024 : Number($("chunkSelect").value);
  $("chunkSelect").value = String(wantChunk);
  state.chunkSize = wantChunk;

  const data = await postJSON("/api/sessions", { tape: name, chunk_size: wantChunk });
  state.session = { sid: data.sid, kind: data.kind, tape: name };
  state.snapshot = data.snapshot;
  addInfo(`已建立服务端步进会话：${name}（${tape ? fmtBytes(tape.size) : ""}），每块 ${fmtBytes(wantChunk)}；每点一次「送入一块」即在字节边界停下。`);
  setModeHint(`服务端步进模式 · 试带 ${name} · 块大小 ${fmtBytes(wantChunk)} · 暂停后可随时继续`, "ok");
  render();
}

async function handleUpload(file) {
  stopRun();
  resetViewState();
  const chunk = Number($("chunkSelect").value);
  state.chunkSize = chunk;
  const data = await postJSON("/api/sessions", { mode: "push", chunk_size: chunk });
  state.session = { sid: data.sid, kind: "push", tape: file.name };
  state.file = file;
  state.fileOffset = 0;
  state.snapshot = data.snapshot;
  addInfo(`已选择本地试带 ${file.name}（${fmtBytes(file.size)}）；浏览器按 ${fmtBytes(chunk)} 切块推送，块边界即字节边界。`);
  setModeHint(`客户端推送模式 · ${file.name} · 块大小 ${fmtBytes(chunk)}（可选 1 B 实现逐字节停续）`, "ok");
  render();
}

async function stepOnce() {
  if (!state.session) return { eof: true };
  let resp;
  if (state.session.kind === "step") {
    resp = await postJSON(`/api/sessions/${state.session.sid}/step`, {});
  } else {
    if (!state.file) throw new Error("上传文件丢失");
    if (state.fileOffset >= state.file.size) {
      return { events: [], eof: true, snapshot: state.snapshot };
    }
    const end = Math.min(state.file.size, state.fileOffset + state.chunkSize);
    const buf = await state.file.slice(state.fileOffset, end).arrayBuffer();
    state.fileOffset = end;
    resp = await postRaw(`/api/sessions/${state.session.sid}/push`, buf);
  }
  state.snapshot = resp.snapshot;
  if (resp.events && resp.events.length) addLogEntries(resp.events);
  scheduleRender();
  maybeRefreshLiveCurve();
  return resp;
}

async function toggleRun() {
  if (state.running) {
    stopRun();
    addInfo("已暂停：接收状态保留，可「送入一块」单步或再次「连续送入」继续。");
    return;
  }
  if (!state.session) return;
  state.running = true;
  const btn = $("runBtn");
  btn.textContent = "⏸ 暂停";
  btn.classList.add("btn-pause");
  const token = ++state.runToken;
  while (state.running && token === state.runToken) {
    let resp;
    try {
      resp = await stepOnce();
    } catch (err) {
      addLogEntries([{ type: "error", message: String(err && err.message ? err.message : err) }]);
      break;
    }
    const s = state.snapshot;
    if (!s || s.status !== "running" || resp.eof) break;
    await new Promise((resolve) => setTimeout(resolve, state.chunkSize <= 16 ? 0 : 6));
  }
  stopRun();
  render();
}

function stopRun() {
  state.running = false;
  state.runToken += 1;
  const btn = $("runBtn");
  btn.textContent = "▶ 连续送入";
  btn.classList.remove("btn-pause");
}

async function resetCurrent() {
  stopRun();
  if (!state.session) return;
  if (state.session.kind === "step") {
    const d = await postJSON(`/api/sessions/${state.session.sid}/reset`, {});
    state.snapshot = d.snapshot;
  } else {
    const d = await postJSON("/api/sessions", { mode: "push", chunk_size: state.chunkSize });
    state.session = { sid: d.sid, kind: "push", tape: state.session.tape };
    state.fileOffset = 0;
    state.snapshot = d.snapshot;
  }
  resetViewState();
  addInfo("会话已复位：接收器清空，从试带第 0 字节重新分块送入。");
  render();
}

function setModeHint(text, cls) {
  const el = $("modeHint");
  el.innerHTML = "";
  const span = document.createElement("span");
  if (cls) span.className = cls;
  span.textContent = text;
  el.appendChild(span);
}

/* ------------------------------------------------------------------ rendering */

let renderQueued = false;
function scheduleRender() {
  if (renderQueued) return;
  renderQueued = true;
  requestAnimationFrame(() => {
    renderQueued = false;
    render();
  });
}

function render() {
  renderStatusPill();
  renderStats();
  renderTable();
  updateButtons();
}

function renderStatusPill() {
  const pill = $("statusPill");
  const s = state.snapshot;
  pill.className = "pill";
  if (!s) {
    pill.classList.add("pill-idle");
    pill.textContent = "会话未建立";
    return;
  }
  if (s.status === "complete") {
    pill.classList.add("pill-done");
    pill.textContent = `✓ 整带完成 · ${s.completed_count}/${s.manifest_count} 段`;
  } else if (s.status === "error") {
    pill.classList.add("pill-error");
    pill.textContent = `✗ 接收错误`;
  } else if (s.bytes_fed > 0) {
    pill.classList.add("pill-running");
    pill.textContent = state.running ? "● 连续接收中" : "● 已暂停 / 可继续";
  } else {
    pill.classList.add("pill-idle");
    pill.textContent = "等待送入";
  }
}

function renderStats() {
  const s = state.snapshot;
  if (!s) {
    $("statManifest").textContent = "–";
    $("statDone").textContent = "–";
    $("statNext").textContent = "–";
    $("statBytes").textContent = "–";
    $("statAlign").textContent = "等待清单";
    $("statAlign").className = "stat-value stat-small";
    return;
  }
  $("statManifest").textContent = s.manifest_parsed ? `${s.manifest_count} 段` : "解析中…";
  $("statDone").textContent = `${s.completed_count} / ${s.manifest_count || "?"}`;

  const nextEl = $("statNext");
  if (s.next_seg_id == null) {
    nextEl.textContent = `清单结束（共 ${s.manifest_count} 段）`;
    nextEl.classList.add("ended");
  } else {
    nextEl.classList.remove("ended");
    nextEl.textContent = `#${s.next_seg_id} · ${fmtInt(s.next_points)} 点`;
  }

  $("statBytes").textContent = `${fmtBytes(s.bytes_fed)} / ${fmtBytes(s.tape_len)}`;

  const alignEl = $("statAlign");
  if (s.status === "error") {
    alignEl.textContent = "清单/帧核对失败";
    alignEl.className = "stat-value stat-small align-bad";
  } else if (s.manifest_parsed) {
    alignEl.textContent = "段号·点数·偏移一致";
    alignEl.className = "stat-value align-ok";
  } else {
    alignEl.textContent = "等待整带清单";
    alignEl.className = "stat-value stat-small";
  }

  $("listSub").textContent = s.manifest_parsed
    ? `清单 ${s.manifest_count} 段 · 下一段编号 #${s.next_seg_id ?? "—"}`
    : "正在解析整带清单…";
}

function stateBadge(seg) {
  const map = {
    pending: ["badge-pending", "待接收"],
    receiving: ["badge-receiving", "接收中"],
    complete: ["badge-complete", "已登记"],
    error: ["badge-error", "校验失败"],
  };
  const [cls, text] = map[seg.state] || map.pending;
  return `<span class="badge ${cls}"><span class="badge-dot"></span>${text}</span>`;
}

function progressCell(seg) {
  const itemSize = seg.format_name === "float32" ? 4 : 2;
  const pointsGot = Math.floor(seg.payload_received / itemSize);
  let pct = Math.max(0, Math.min(1, seg.progress || 0)) * 100;
  let fillCls = "progress-fill";
  let text;
  if (seg.state === "complete") {
    fillCls += " is-complete";
    pct = 100;
    text = `${fmtInt(seg.points)} 点 · CRC ✓`;
  } else if (seg.state === "receiving") {
    fillCls += " is-receiving";
    if (seg.points === 0) {
      text = `空段 · 帧头/CRC ${seg.header_received}/${seg.header_size || 20}B`;
      pct = Math.min(99, (seg.header_received + 4) / 24 * 100);
    } else {
      text = `${fmtInt(pointsGot)} / ${fmtInt(seg.points)} 点 · ${fmtBytes(seg.payload_received)}`;
    }
  } else {
    text = seg.points === 0 ? "0 点（空段）" : `${fmtInt(seg.points)} 点待收`;
  }
  return `
    <div class="progress-cell">
      <div class="progress-track"><div class="${fillCls}" style="width:${pct.toFixed(1)}%"></div></div>
      <span class="progress-text" title="${seg.payload_received}/${seg.payload_len} B">${text}</span>
    </div>`;
}

function renderTable() {
  const body = $("segBody");
  const s = state.snapshot;
  if (!s || !s.segments.length) {
    body.innerHTML = `<tr><td colspan="6" style="text-align:center;color:var(--text-faint);padding:28px">
      送入试带后，整带清单将在此逐段列出</td></tr>`;
    return;
  }
  const rows = s.segments.map((seg) => {
    const selected = state.selectedSeg === seg.seg_id ? " row-selected" : "";
    const current = seg.state === "receiving" ? " row-current" : "";
    const errCls = seg.state === "error" ? " row-error" : "";
    const canOpen = seg.curve_available;
    const openLabel = state.selectedSeg === seg.seg_id ? "收起" : "展开";
    return `
      <tr data-seg="${seg.seg_id}" data-state="${seg.state}" class="${selected}${current}${errCls}">
        <td class="col-id">
          <span class="seg-id">#${seg.seg_id}</span>
          <span class="seg-index">清单序 ${seg.index + 1}</span>
        </td>
        <td class="col-num num">${fmtInt(seg.points)}</td>
        <td class="col-fmt"><span class="card-sub">${seg.format_name}</span></td>
        <td class="col-progress">${progressCell(seg)}</td>
        <td class="col-state">${stateBadge(seg)}</td>
        <td class="col-curve">
          <button class="curve-btn ${state.selectedSeg === seg.seg_id ? "is-open" : ""}"
                  data-curve="${seg.seg_id}" ${canOpen ? "" : "disabled"} type="button">
            ${canOpen ? openLabel : "未完成"}
          </button>
        </td>
      </tr>`;
  });
  body.innerHTML = rows.join("");
}

function updateButtons() {
  const hasSession = !!state.session;
  const done = state.snapshot && state.snapshot.status !== "running";
  $("stepBtn").disabled = !hasSession || state.running || (state.snapshot && state.snapshot.status === "complete");
  $("runBtn").disabled = !hasSession;
  $("resetBtn").disabled = !hasSession;
  $("tapeSelect").disabled = false;
  if (state.snapshot && state.snapshot.status === "error") {
    $("stepBtn").disabled = true;
  }
}

/* ------------------------------------------------------------------ curves */

async function openSegmentCurve(segId) {
  const s = state.snapshot;
  const seg = s && s.segments.find((x) => x.seg_id === segId);
  if (!seg || !seg.curve_available) return;
  state.selectedSeg = segId;
  state.liveSeg = null;
  renderTable();
  $("curveEmpty").classList.add("hidden");
  $("curveTitle").textContent = `段 #${segId} · 已完成曲线`;
  $("curveMeta").textContent = "加载中…";
  try {
    const d = await getJSON(`/api/sessions/${state.session.sid}/curve/${segId}?limit=2400`);
    if (state.selectedSeg !== segId) return;
    $("curveMeta").textContent =
      `${fmtInt(d.points)} 点 · ${d.format_name} · ` +
      (d.decimated ? `峰值降采样 ${d.curve.length} 点对` : "全量点") +
      ` · CRC 校验通过`;
    drawCurve(d.curve, { partial: false, empty: d.points === 0 });
  } catch (err) {
    $("curveMeta").textContent = `曲线加载失败: ${err.message}`;
  }
}

async function watchLiveSegment(segId) {
  state.liveSeg = segId;
  state.selectedSeg = null;
  renderTable();
  await refreshLiveCurve(true);
}

async function refreshLiveCurve(force = false) {
  if (state.liveSeg == null || !state.session || state.liveInFlight) return;
  const now = performance.now();
  if (!force && now - state.lastLiveFetch < 140) return;
  state.lastLiveFetch = now;
  state.liveInFlight = true;
  try {
    const d = await getJSON(`/api/sessions/${state.session.sid}/partial-curve?limit=1600`);
    if (state.liveSeg !== d.seg_id) return;
    $("curveEmpty").classList.add("hidden");
    $("curveTitle").textContent = `段 #${d.seg_id} · 接收进度曲线（前缀）`;
    $("curveMeta").textContent =
      `已收 ${fmtInt(d.points_received)} / ${fmtInt(d.points_total)} 点 · ${d.format_name}`;
    drawCurve(d.curve || [], { partial: true, empty: (d.curve || []).length === 0 });
  } catch (err) {
    /* 进度轮询失败不打断接收 */
  } finally {
    state.liveInFlight = false;
  }
}

function maybeRefreshLiveCurve() {
  if (state.liveSeg != null) refreshLiveCurve(false);
}

function drawCurve(pairs, opts = {}) {
  state.lastDraw = { pairs, opts };
  const canvas = $("curveCanvas");
  const wrap = $("canvasWrap");
  const dpr = window.devicePixelRatio || 1;
  const w = Math.max(200, wrap.clientWidth);
  const h = Math.max(180, wrap.clientHeight);
  canvas.width = Math.round(w * dpr);
  canvas.height = Math.round(h * dpr);
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);

  const empty = $("curveEmpty");
  if (!pairs || pairs.length === 0) {
    empty.classList.remove("hidden");
    empty.innerHTML = opts.partial
      ? "该段刚开始接收，尚无完整采样点；进度条实时反映字节接收量。"
      : (opts.empty ? "这是一个 0 点空段：清单与帧均核对通过，曲线为空。" : "暂无曲线数据。");
    return;
  }
  empty.classList.add("hidden");

  const pad = { l: 62, r: 18, t: 16, b: 30 };
  const iw = w - pad.l - pad.r;
  const ih = h - pad.t - pad.b;

  let xmin = pairs[0][0];
  let xmax = pairs[pairs.length - 1][0];
  let ymin = Infinity;
  let ymax = -Infinity;
  for (const [x, y] of pairs) {
    if (y < ymin) ymin = y;
    if (y > ymax) ymax = y;
  }
  if (xmax <= xmin) xmax = xmin + 1;
  if (ymax === ymin) { ymax += 1; ymin -= 1; }
  const yPad = (ymax - ymin) * 0.08 || 1;
  ymin -= yPad;
  ymax += yPad;

  const X = (x) => pad.l + ((x - xmin) / (xmax - xmin)) * iw;
  const Y = (y) => pad.t + (1 - (y - ymin) / (ymax - ymin)) * ih;

  // 网格与坐标
  ctx.font = "11px " + getComputedStyle(document.body).fontFamily;
  ctx.textBaseline = "middle";
  const gridN = 5;
  ctx.lineWidth = 1;
  for (let i = 0; i <= gridN; i++) {
    const yVal = ymin + ((ymax - ymin) * i) / gridN;
    const py = Y(yVal);
    ctx.strokeStyle = "rgba(148,163,184,0.14)";
    ctx.beginPath();
    ctx.moveTo(pad.l, py);
    ctx.lineTo(w - pad.r, py);
    ctx.stroke();
    ctx.fillStyle = "#7d8fb0";
    ctx.textAlign = "right";
    ctx.fillText(formatTick(yVal), pad.l - 8, py);
  }
  for (let i = 0; i <= 6; i++) {
    const xVal = xmin + ((xmax - xmin) * i) / 6;
    const px = X(xVal);
    ctx.strokeStyle = "rgba(148,163,184,0.10)";
    ctx.beginPath();
    ctx.moveTo(px, pad.t);
    ctx.lineTo(px, h - pad.b);
    ctx.stroke();
    ctx.fillStyle = "#7d8fb0";
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    ctx.fillText(fmtInt(Math.round(xVal)), px, h - pad.b + 8);
  }

  // 零基线
  if (ymin < 0 && ymax > 0) {
    ctx.strokeStyle = "rgba(226,232,240,0.35)";
    ctx.setLineDash([5, 5]);
    ctx.beginPath();
    ctx.moveTo(pad.l, Y(0));
    ctx.lineTo(w - pad.r, Y(0));
    ctx.stroke();
    ctx.setLineDash([]);
  }

  // 轴标题
  ctx.fillStyle = "#93a4c4";
  ctx.textAlign = "center";
  ctx.textBaseline = "top";
  ctx.fillText("采样点序号", pad.l + iw / 2, h - 12);
  ctx.save();
  ctx.translate(14, pad.t + ih / 2);
  ctx.rotate(-Math.PI / 2);
  ctx.textBaseline = "middle";
  ctx.fillText("采样值", 0, 0);
  ctx.restore();

  // 曲线
  const color = opts.partial ? "#fbbf24" : "#38bdf8";
  ctx.lineJoin = "round";
  ctx.lineCap = "round";
  ctx.beginPath();
  pairs.forEach(([x, y], i) => {
    const px = X(x);
    const py = Y(y);
    if (i === 0) ctx.moveTo(px, py);
    else ctx.lineTo(px, py);
  });
  ctx.strokeStyle = color;
  ctx.lineWidth = opts.partial ? 1.6 : 1.8;
  ctx.shadowColor = color;
  ctx.shadowBlur = opts.partial ? 4 : 7;
  ctx.stroke();
  ctx.shadowBlur = 0;

  // 端点
  const last = pairs[pairs.length - 1];
  ctx.fillStyle = color;
  ctx.beginPath();
  ctx.arc(X(last[0]), Y(last[1]), 3.2, 0, Math.PI * 2);
  ctx.fill();
}

function formatTick(v) {
  if (Math.abs(v) >= 1000) return v.toFixed(0);
  if (Number.isInteger(v)) return String(v);
  return v.toFixed(1);
}

function redrawLast() {
  if (state.lastDraw) drawCurve(state.lastDraw.pairs, state.lastDraw.opts);
}

/* ------------------------------------------------------------------ events binding */

function bindEvents() {
  $("tapeSelect").addEventListener("change", (e) => {
    if (e.target.value) startTapeSession(e.target.value).catch((err) => {
      addLogEntries([{ type: "error", message: String(err) }]);
    });
  });

  $("uploadBtn").addEventListener("click", () => $("fileInput").click());
  $("fileInput").addEventListener("change", (e) => {
    const file = e.target.files && e.target.files[0];
    if (file) handleUpload(file).catch((err) => {
      addLogEntries([{ type: "error", message: String(err) }]);
    });
    e.target.value = "";
  });

  $("chunkSelect").addEventListener("change", async (e) => {
    state.chunkSize = Number(e.target.value);
    if (state.session && state.session.kind === "step") {
      try {
        await postJSON(`/api/sessions/${state.session.sid}/config`, {
          chunk_size: state.chunkSize,
        });
      } catch (err) { /* 配置失败不致命 */ }
    }
    addInfo(`分块大小切换为 ${fmtBytes(state.chunkSize)}（对后续送入的块生效）。`);
  });

  $("stepBtn").addEventListener("click", async () => {
    try {
      await stepOnce();
      render();
    } catch (err) {
      addLogEntries([{ type: "error", message: String(err && err.message ? err.message : err) }]);
      render();
    }
  });

  $("runBtn").addEventListener("click", () => {
    toggleRun().catch((err) => {
      stopRun();
      addLogEntries([{ type: "error", message: String(err) }]);
    });
  });

  $("resetBtn").addEventListener("click", () => {
    resetCurrent().catch((err) => addLogEntries([{ type: "error", message: String(err) }]));
  });

  $("clearLogBtn").addEventListener("click", () => {
    state.log = [];
    renderLog();
  });

  $("redrawBtn").addEventListener("click", redrawLast);

  $("segBody").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-curve]");
    const row = e.target.closest("tr[data-seg]");
    if (!row) return;
    const segId = Number(row.dataset.seg);
    const seg = state.snapshot && state.snapshot.segments.find((x) => x.seg_id === segId);
    if (btn) {
      if (btn.disabled) return;
      if (state.selectedSeg === segId) {
        state.selectedSeg = null;
        renderTable();
      } else {
        openSegmentCurve(segId);
      }
      return;
    }
    if (!seg) return;
    if (seg.state === "complete") {
      if (state.selectedSeg === segId) {
        state.selectedSeg = null;
        renderTable();
      } else {
        openSegmentCurve(segId);
      }
    } else if (seg.state === "receiving") {
      watchLiveSegment(segId);
    }
  });

  let resizeTimer = null;
  window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(redrawLast, 120);
  });
}

/* ------------------------------------------------------------------ boot */

bindEvents();
loadTapeListAndStart().catch((err) => {
  addLogEntries([{ type: "error", message: `初始化失败: ${err && err.message ? err.message : err}` }]);
  setModeHint("无法加载试带列表，请确认服务端 /api/tapes 可用。", "warn");
});
