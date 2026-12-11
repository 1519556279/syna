/* 通感 SYNA · desktop web UI
   约定：所有动效只动 transform/opacity；数据全部来自本机 /api/*。 */
"use strict";

const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
const TOKEN = window.__MB_TOKEN__ || "";
const REDUCE = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
const VIEWS = ["overview", "search", "graph", "precip", "gates", "settings"];

/* 主题：L 晨雾纸（默认）/ A 冷静仪器 / B 深海蓝 / C 暖夜棕；只换 token，不改布局 */
const THEMES = {
  l: { name: "晨雾纸", note: "纸白底 + 松墨青" },
  a: { name: "冷静仪器", note: "深石墨底 + 信号青" },
  b: { name: "深海蓝", note: "墨蓝底 + 冷蓝信号" },
  c: { name: "暖夜棕", note: "暖炭底 + 琥珀信号" },
};
function setGStyle(k) {
  if (!GSTYLES[k]) k = "night";
  S.gstyle = k;
  try { localStorage.setItem("mb.ui.gstyle", k); } catch (e) {}
  $$("[data-gstyle]").forEach((b) => {
    const on = b.dataset.gstyle === k;
    b.classList.toggle("on", on);
    b.setAttribute("aria-pressed", on ? "true" : "false");
  });
  $$("#glegend button").forEach((b) => { b.style.setProperty("--c", glegendColor(b.dataset.cat)); });
  Graph.draw();
}
function applyTheme(name) {
  const k = THEMES[name] ? name : "l";
  if (k === "l") document.documentElement.removeAttribute("data-theme");
  else document.documentElement.setAttribute("data-theme", k);
  try { localStorage.setItem("mb.ui.theme2", k); } catch (e) {}
  $$("[data-theme-opt]").forEach((b) => {
    const on = b.dataset.themeOpt === k;
    b.classList.toggle("on", on);
    b.setAttribute("aria-pressed", on ? "true" : "false");
  });
  const t = THEMES[k];
  const line = $("#themeLine");
  if (line) line.textContent = `当前主题 · ${t.name}（${k.toUpperCase()}）`;
  if (typeof loadRuntime === "function" && $("#runtimeKV")) loadRuntime();
}

const S = {
  stats: null,
  cards: [],
  byId: new Map(),
  gates: [],
  gateAt: null,
  results: [],
  sorted: [],
  sel: -1,
  catSort: localStorage.getItem("mb.ui.catSort") || "count",
  resSort: localStorage.getItem("mb.ui.resSort") || "score",
  gateSort: localStorage.getItem("mb.ui.gateSort") || "index",
  draftSort: localStorage.getItem("mb.ui.draftSort") || "time",
  gstyle: localStorage.getItem("mb.ui.gstyle") || "night",
  drafts: [],
  review: [],
  mcp: null,
  mcpDry: null,
  inited: new Set(),
  weekCache: null,
};

/* ───────────────────────── utils ───────────────────────── */
function escapeHtml(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function safeHref(u) {
  const s = String(u || "").trim();
  if (!s) return "";
  if (/^(https?:|mailto:)/i.test(s)) return s;
  if (/^[./#]/.test(s) && !s.startsWith("//")) return s;
  return "";
}
function escRe(s) { return String(s).replace(/[.*+?^${}()|[\]\\]/g, "\\$&"); }
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));

function catGroup(cat) {
  const c = String(cat || "");
  if (/前端|界面|UI|Web|交互/i.test(c)) return "前端与界面";
  if (/后端|可靠|并发|存储|数据库/i.test(c)) return "后端与可靠性";
  if (/测试|验收|质量|闸门/i.test(c)) return "测试与验收";
  if (/Windows|桌面|GUI|托盘|pywebview/i.test(c)) return "Windows 与桌面";
  if (/部署|运维|发布|升级/i.test(c)) return "部署与运维";
  if (/逆向|安全|破解|脱壳/i.test(c)) return "逆向与安全";
  if (/知识库|检索|向量|记忆|经验/i.test(c)) return "知识库与检索";
  return c ? "其他经验" : "其他经验";
}
function hue(s) {
  let h = 0;
  for (const ch of String(s || "")) h = (h * 31 + ch.charCodeAt(0)) % 360;
  return 160 + (h % 100);
}
const PALETTE = [175, 210, 264, 38, 330, 148, 240, 12];
function hueOf(g) {
  let h = 0;
  for (const ch of String(g || "")) h = (h * 31 + ch.charCodeAt(0)) % 997;
  return PALETTE[h % PALETTE.length];
}
const GROUP_COLOR = (g) => `hsl(${hueOf(g)} 64% 58%)`;
const GROUP_SOFT = (g) => `hsla(${hueOf(g)} 64% 58% / .14)`;

function timeAgo(ts) {
  if (!ts) return "—";
  const t = new Date(ts).getTime();
  if (!isFinite(t)) return String(ts).slice(0, 10);
  const d = (Date.now() - t) / 1000;
  if (d < 60) return "刚刚";
  if (d < 3600) return `${Math.floor(d / 60)} 分钟前`;
  if (d < 86400) return `${Math.floor(d / 3600)} 小时前`;
  if (d < 86400 * 30) return `${Math.floor(d / 86400)} 天前`;
  return new Date(t).toISOString().slice(0, 10);
}
const shortDate = (s) => String(s || "").slice(5, 10).replace("-", "/");

/* ───────────────────────── api ───────────────────────── */
async function API(path, opts) {
  const o = Object.assign({ headers: {} }, opts || {});
  if (TOKEN) o.headers["X-MB-Token"] = TOKEN;
  if (o.body) o.headers["Content-Type"] = "application/json";
  const res = await fetch(path, o);
  if (!res.ok) {
    const err = new Error(`${res.status} ${res.statusText} · ${path}`);
    err.status = res.status;
    throw err;
  }
  const ct = res.headers.get("content-type") || "";
  return ct.includes("json") ? res.json() : res.text();
}
const API_POST = (p, body) => API(p, { method: "POST", body: JSON.stringify(body || {}) });

/* ───────────────────────── toast / error ───────────────────────── */
let toastTimer = 0;
function toast(msg, kind) {
  const el = $("#toast");
  el.textContent = msg;
  el.className = "on " + (kind || "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.className = kind || ""; }, 2600);
}
function mbConfirm(msg, okText) {
  return new Promise((resolve) => {
    const wrap = document.createElement("div");
    wrap.className = "mb-modal";
    wrap.innerHTML = `<div class="mb-dialog" role="dialog" aria-modal="true" aria-labelledby="mbDlgMsg">
      <p id="mbDlgMsg">${escapeHtml(msg)}</p>
      <div class="mb-dialog-acts"><button class="btn ghost" type="button" data-no>取消</button>
      <button class="btn primary" type="button" data-yes>${escapeHtml(okText || "确定")}</button></div></div>`;
    document.body.appendChild(wrap);
    const done = (v) => { document.removeEventListener("keydown", onKey); wrap.remove(); resolve(v); };
    const onKey = (e) => { if (e.key === "Escape") done(false); };
    wrap.addEventListener("click", (e) => { if (e.target === wrap) done(false); });
    wrap.querySelector("[data-no]").onclick = () => done(false);
    wrap.querySelector("[data-yes]").onclick = () => done(true);
    document.addEventListener("keydown", onKey);
    wrap.querySelector("[data-yes]").focus();
  });
}
function showErr(msg, retry) {
  const bar = $("#errBar");
  $("#errMsg").textContent = msg;
  bar.hidden = false;
  const btn = $("#errRetry");
  btn.onclick = () => { clearErr(); if (retry) retry(); };
}
function clearErr() { $("#errBar").hidden = true; }

/* ───────────────────────── router ───────────────────────── */
function show(v) {
  if (!VIEWS.includes(v)) v = "overview";
  $$(".nav button").forEach((b) => {
    const on = b.dataset.v === v;
    b.classList.toggle("on", on);
    if (on) b.setAttribute("aria-current", "page"); else b.removeAttribute("aria-current");
  });
  $$(".view").forEach((s) => s.classList.toggle("on", s.id === "v-" + v));
  $("#content").scrollTop = 0;
  location.hash = v === "overview" ? "" : "#" + v;
  if (!S.inited.has(v)) {
    S.inited.add(v);
    initView(v);
  }
  if (v === "graph") requestAnimationFrame(() => Graph.resize());
  if (v === "search") setTimeout(() => $("#q").focus(), 40);
}
function initView(v) {
  if (v === "graph") { Graph.init(); loadGraph(); }
  else if (v === "precip") { loadInbox(); }
  else if (v === "gates") { loadGates(); loadVerify(); }
  else if (v === "settings") { loadSettings(); loadMcp(); loadSkills(); loadRuntime(); }
  else if (v === "search") { renderSuggest(); renderRecent(); }
}

/* ───────────────────────── overview ───────────────────────── */
async function loadOverview() {
  try {
    const [st, cs] = await Promise.all([API("/api/stats"), API("/api/cards")]);
    S.stats = st;
    S.cards = (cs.cards || []).filter((c) => c && c.id);
    S.byId = new Map(S.cards.map((c) => [c.id, c]));
    S.weekCache = null;
    renderHero(st);
    renderCats();
    renderGrowth(st);
    renderFeed();
    loadReview();
  } catch (e) {
    showErr("读取统计失败：" + e.message, loadOverview);
  }
}

function countUp(el, to) {
  if (REDUCE) { el.textContent = to; return; }
  const from = 0, dur = 620, t0 = performance.now();
  (function step(t) {
    const k = clamp((t - t0) / dur, 0, 1);
    const e = 1 - Math.pow(1 - k, 3);
    el.textContent = Math.round(from + (to - from) * e);
    if (k < 1) requestAnimationFrame(step);
  })(t0);
}

function renderHero(st) {
  const box = $("#heroTotal");
  box.innerHTML = '<span id="heroNum">0</span><em>张经验卡</em>';
  countUp($("#heroNum"), Number(st.notes || 0));

  const week = weekCount();
  const days = Math.max(1, Math.min(30, Number(st.days || 0) || 7));
  $("#heroCap").textContent = `近 7 天新增 ${week} · 日均 ${(Number(st.notes || 0) / days).toFixed(1)} 张`;
  renderHeroRecent();

  const gates = st.gates || null;
  const pctVec = Number(st.notes) ? Math.round((Number(st.vectors || 0) / Number(st.notes)) * 100) : 0;
  setStat("#sVectors", `${st.vectors || 0}/${st.notes || 0}`, pctVec / 100, $("#mVectors"));
  setStat("#sInbox", String(st.inbox || 0), clamp(Number(st.inbox || 0) / 12, 0, 1), $("#mInbox"));
  setStat("#sWeek", String(week), clamp(week / 12, 0, 1), $("#mWeek"));
  $("#engineDot").style.background = "var(--ok)";
  $("#engineState").textContent = st.readonly ? "只读模式" : "引擎在线";

  // 闸门数字由 loadGates 统一写入（单一数据源），这里只占位
  if (gates && gates.length) applyGates(gates, null);
  renderEq();
}

function renderHeroRecent() {
  const box = $("#heroRecent");
  if (!box) return;
  const rows = S.cards.slice().sort((a, b) =>
    new Date(b.created || b.updated || 0) - new Date(a.created || a.updated || 0)).slice(0, 3);
  if (!rows.length) { box.innerHTML = ""; return; }
  box.innerHTML = rows.map((c, i) => {
    const g = catGroup(c.category);
    const t = new Date(c.created || c.updated || 0);
    const rel = isFinite(t) ? `${t.getMonth() + 1}/${t.getDate()}` : "";
    return `<div class="hr-item" style="animation-delay:${i * 60}ms"><i style="background:${GROUP_COLOR(g)}"></i>
      <span class="hr-t" title="${escapeHtml(c.title || "")}">${escapeHtml(c.title || "（无标题）")}</span>
      <span class="hr-m">${escapeHtml(g)} · ${rel}</span></div>`;
  }).join("");
}

function setStat(sel, text, ratio, mini) {
  const el = $(sel);
  if (el) el.textContent = text;
  if (mini) {
    mini.style.width = "100%";
    mini.style.transform = `scaleX(${clamp(ratio, 0, 1)})`;
  }
}

function weekCount() {
  if (S.weekCache != null) return S.weekCache;
  const cut = Date.now() - 7 * 86400e3;
  S.weekCache = S.cards.filter((c) => {
    const t = new Date(c.created || c.updated || 0).getTime();
    return isFinite(t) && t >= cut;
  }).length;
  return S.weekCache;
}

function renderEq() {
  const box = $("#heroEq"), lbl = $("#heroEqLbl");
  if (!box) return;
  const days = [];
  const now = new Date();
  for (let i = 6; i >= 0; i--) {
    const d = new Date(now.getFullYear(), now.getMonth(), now.getDate() - i);
    days.push({ key: d.toDateString(), label: "日一二三四五六"[d.getDay()], n: 0 });
  }
  const idx = new Map(days.map((d) => [d.key, d]));
  for (const c of S.cards) {
    const t = new Date(c.created || c.updated || 0);
    const rec = idx.get(t.toDateString());
    if (rec) rec.n++;
  }
  const max = Math.max(...days.map((d) => d.n), 1);
  box.innerHTML = days.map((d, i) => {
    const h = d.n ? 0.16 + 0.84 * (d.n / max) : 0.05;
    const del = REDUCE ? 0 : i * 40;
    return `<i class="${d.n ? "" : "zero"}" style="height:${(h * 100).toFixed(1)}%;animation-delay:${del}ms" title="${d.n} 张"></i>`;
  }).join("");
  if (lbl) lbl.innerHTML = days.map((d, i) =>
    `<span class="${i === 6 ? "today" : ""}">${d.label}</span>`).join("");
}

function catStats() {
  const map = new Map();
  for (const c of S.cards) {
    const g = catGroup(c.category);
    const rec = map.get(g) || { name: g, n: 0, week: 0 };
    rec.n++;
    const t = new Date(c.created || c.updated || 0).getTime();
    if (isFinite(t) && t >= Date.now() - 7 * 86400e3) rec.week++;
    map.set(g, rec);
  }
  if (!map.size && S.stats && S.stats.categories) {
    for (const [k, v] of Object.entries(S.stats.categories)) {
      map.set(catGroup(k), { name: catGroup(k), n: Number(v) || 0, week: 0 });
    }
  }
  return Array.from(map.values());
}

function renderCats() {
  const box = $("#catList");
  const rows = catStats();
  if (!rows.length) { box.innerHTML = '<div class="none">暂无分类数据</div>'; return; }
  const mode = S.catSort;
  rows.sort((a, b) => {
    if (mode === "alpha") return a.name.localeCompare(b.name, "zh");
    if (mode === "week") return b.week - a.week || b.n - a.n;
    return b.n - a.n || a.name.localeCompare(b.name, "zh");
  });
  const max = Math.max(...rows.map((r) => (mode === "week" ? r.week : r.n)), 1);
  box.innerHTML = rows.map((r) => {
    const v = mode === "week" ? r.week : r.n;
    const pct = (v / max) * 100;
    const color = GROUP_COLOR(r.name);
    return `<button class="cat${v ? "" : " empty"}" type="button" data-cat="${escapeHtml(r.name)}">
      <span class="ct"><span class="nm"><b>${escapeHtml(r.name)}</b>
        <span>${mode === "week" ? "7d " + r.week : r.n + " 张"}</span></span>
        <span class="track"><i style="width:100%;transform:scaleX(${(pct / 100).toFixed(3)});background:${color}"></i></span>
      </span>
      <span class="n">${v}</span>
    </button>`;
  }).join("");
  $$(".cat", box).forEach((b) => b.addEventListener("click", () => {
    $("#q").value = b.dataset.cat;
    show("search");
    doSearch();
  }));
}

function renderGrowth(st) {
  const box = $("#growthChart");
  const rows = catStats().sort((a, b) => b.n - a.n).slice(0, 6);
  const total = rows.reduce((a, r) => a + r.n, 0) || 1;
  if (!rows.length) { box.innerHTML = '<div class="none">暂无数据</div>'; return; }
  let acc = 0;
  const segs = rows.map((r) => {
    const a = (acc / total) * 360, b = ((acc + r.n) / total) * 360;
    acc += r.n;
    return `${GROUP_COLOR(r.name)} ${a.toFixed(2)}deg ${b.toFixed(2)}deg`;
  });
  box.innerHTML = `
    <div class="donut">
      <div class="ring" style="background:conic-gradient(${segs.join(",")})"></div>
      <div class="hole"><b>${st.notes || 0}</b><span>CARDS</span></div>
    </div>
    <div class="dlegend">${rows.map((r) => `<div class="dl"><i style="background:${GROUP_COLOR(r.name)}"></i>
      <span>${escapeHtml(r.name)}</span><b>${Math.round((r.n / total) * 100)}%</b></div>`).join("")}</div>`;
}

async function renderFeed() {
  const box = $("#feed");
  try {
    const d = await API("/api/activity?limit=7");
    const rows = d.activity || [];
    if (!rows.length) { box.innerHTML = '<div class="none">暂无动态</div>'; return; }
    box.innerHTML = rows.map((a) => {
      const ic = (a.kind || "?").slice(0, 2).toUpperCase();
      const extra = a.kind === "search" ? `${a.hits || 0} 命中 · ${a.ms || 0}ms` : "";
      return `<div class="fi"><div class="ic">${escapeHtml(ic)}</div>
        <div class="tx"><b>${escapeHtml(a.detail || a.kind || "")}</b><span>${escapeHtml(extra || a.kind || "")}</span></div>
        <div class="ts">${escapeHtml(timeAgo(a.ts))}</div></div>`;
    }).join("");
  } catch (e) {
    box.innerHTML = `<div class="none">动态读取失败（${escapeHtml(e.message)}）</div>`;
  }
}

async function loadReview() {
  const card = $("#reviewCard");
  let d;
  try {
    d = await API("/api/review/daily");
  } catch (e) {
    card.hidden = true;            // 接口未上线（404）→ 静默隐藏，不报错
    return;
  }
  const items = (d && (d.cards || d.items || d.review)) || [];
  if (!items.length) { card.hidden = true; return; }
  S.review = items.slice(0, 3);
  card.hidden = false;
  $("#reviewTag").textContent = `${S.review.length} 张 · 按遗忘曲线抽取`;
  $("#reviewList").innerHTML = S.review.map((it, i) => {
    const g = catGroup(it.category);
    return `<button class="review" type="button" data-id="${escapeHtml(it.id || "")}" data-i="${i}">
      <span class="rc"><span class="chip" style="background:${GROUP_SOFT(g)};color:${GROUP_COLOR(g)}">${escapeHtml(g)}</span>
        ${it.due || it.interval ? `<span class="chip">${escapeHtml(it.due || it.interval)}</span>` : ""}</span>
      <h4>${escapeHtml(it.title || it.name || "未命名")}</h4>
      <p>${escapeHtml(it.summary || it.excerpt || "")}</p>
      <span class="go">回看 →</span>
    </button>`;
  }).join("");
  $$(".review", $("#reviewList")).forEach((b) => b.addEventListener("click", () => {
    const it = S.review[Number(b.dataset.i)] || {};
    if (it.id) openCard(it.id);
  }));
}

/* ───────────────────────── gates (single source) ───────────────────────── */
async function loadGates() {
  try {
    const d = await API("/api/gates");
    const audit = (d && d.audit) || {};
    const gates = Array.isArray(audit.gates) ? audit.gates : [];
    applyGates(gates, d.updated);
  } catch (e) {
    applyGates([], null);
    showErr("质检闸门读取失败：" + e.message, loadGates);
  }
}

function applyGates(gates, updated) {
  S.gates = gates.map((g) => ({ name: g.name || "未命名闸门", passed: !!g.passed }));
  S.gateAt = updated || null;
  const n = S.gates.length;
  const ok = S.gates.filter((g) => g.passed).length;
  const pct = n ? Math.round((ok / n) * 100) : 0;

  setStat("#sGates", n ? `${ok}/${n}` : "—", n ? ok / n : 0, $("#mGates"));

  const ring = $("#ringFill");
  ring.style.strokeDashoffset = String(100 - pct);
  ring.style.stroke = !n ? "var(--surface-3)" : ok === n ? "var(--ok)" : "var(--warn)";
  $("#ringPct").textContent = n ? pct + "%" : "—";
  $("#ringLbl").textContent = n ? `${ok}/${n}` : "GATES";
  $("#gateTag").textContent = n ? `${n} GATES · ${ok} PASS` : "11 GATES";
  const sum = $("#gateSum");
  if (sum) { sum.textContent = n ? `${ok}/${n} 通过` : "—"; sum.className = "tag " + (n && ok === n ? "ok" : "amber"); }

  const strip = (box, cls) => {
    box.innerHTML = S.gates.map((g) =>
      `<i class="${g.passed ? "pass" : "fail"}" title="${escapeHtml(g.name)}"></i>`).join("") ||
      Array.from({ length: 11 }, () => '<i class="na"></i>').join("");
  };
  strip($("#gateStrip"));
  strip($("#gateStripFull"));

  renderGateList();
  $("#gateRunAt").textContent = S.gateAt ? "run " + String(S.gateAt).slice(0, 16).replace("T", " ") : "—";
  renderGateMini();
}

function orderedGates() {
  const list = S.gates.map((g, i) => Object.assign({ i }, g));
  if (S.gateSort === "fail") {
    list.sort((a, b) => (a.passed === b.passed ? a.i - b.i : a.passed ? 1 : -1));
  }
  return list;
}
function renderGateList() {
  const box = $("#gateFull");
  if (!box) return;
  const list = orderedGates();
  box.innerHTML = list.length ? list.map((g) => `<div class="gl ${g.passed ? "pass" : "fail"}">
      <span class="dot"></span><span class="nm">${escapeHtml(g.name)}</span>
      <span class="st">${g.passed ? "PASS" : "FAIL"}</span></div>`).join("")
    : '<div class="none">暂无闸门数据</div>';
}
function renderGateMini() {
  const box = $("#gateMini");
  if (!box) return;
  const list = orderedGates().slice(0, 4);
  box.innerHTML = list.map((g) => `<div class="gl ${g.passed ? "pass" : "fail"}">
      <span class="dot"></span><span class="nm">${escapeHtml(g.name)}</span>
      <span class="st">${g.passed ? "PASS" : "FAIL"}</span></div>`).join("");
}

const VERIFY_ROWS = [
  { n: "dev 集", v: "1.000", u: "hit@1 · n=35" },
  { n: "test 集", v: "1.000", u: "hit@1 · n=28" },
  { n: "holdout", v: "0.833", u: "hit@1 · n=36" },
  { n: "holdout@3", v: "0.944", u: "hit@3 · MRR .879" },
  { n: "短查询", v: "0.947", u: "hit@1 · n=19" },
];
function loadVerify() {
  const box = $("#verifyBox");
  if (!box) return;
  box.innerHTML = VERIFY_ROWS.map((r) => `<div class="vrow"><span class="vn">${escapeHtml(r.n)}</span>
    <span class="vv">${escapeHtml(r.v)}</span><span class="vu">${escapeHtml(r.u)}</span></div>`).join("")
    + `<div class="vnote">hit@1 首位命中 · hit@3 前三命中 · MRR 平均倒数排名；样本取自真实库回归集，不参与调参。</div>`;
}

/* ───────────────────────── search ───────────────────────── */
const SUGGEST = [
  "pywebview 托盘最小化怎么处理",
  "向量索引重建失败",
  "Windows 打包后找不到图标",
  "SQLite 并发写锁",
  "前端配色对比度不足",
  "记忆库检索命中率低",
];
function renderSuggest() {
  const box = $("#suggestBox");
  box.innerHTML = SUGGEST.map((s) => `<button type="button">${escapeHtml(s)}</button>`).join("");
  $$("button", box).forEach((b) => b.addEventListener("click", () => {
    $("#q").value = b.textContent;
    doSearch();
  }));
  renderRecent();
}
function recentList() {
  try { return JSON.parse(localStorage.getItem("mb.recent") || "[]").slice(0, 6); } catch (e) { return []; }
}
function renderRecent() {
  const box = $("#recentBox");
  const list = recentList();
  if (!list.length) { box.hidden = true; return; }
  box.hidden = false;
  box.innerHTML = '<span class="lbl">RECENT</span>' + list.map((q) =>
    `<button type="button">${escapeHtml(q)}</button>`).join("");
  $$("button", box).forEach((b) => b.addEventListener("click", () => {
    $("#q").value = b.textContent;
    doSearch();
  }));
}
function pushRecent(q) {
  const list = recentList().filter((x) => x !== q);
  list.unshift(q);
  localStorage.setItem("mb.recent", JSON.stringify(list.slice(0, 6)));
}

let searchSeq = 0;
async function doSearch() {
  const q = ($("#q").value || "").trim();
  if (!q) { resetSearch(); return; }
  const seq = ++searchSeq;
  $("#resCnt").textContent = "检索中…";
  $("#resMs").hidden = true;
  try {
    const d = await API("/api/search?q=" + encodeURIComponent(q) + "&limit=12");
    if (seq !== searchSeq) return;
    S.results = (d.results || []).map((r) => Object.assign({ _q: q }, r));
    S.sel = -1;
    $("#searchEmpty").hidden = true;
    $("#resMs").hidden = !d.ms;
    $("#resMs").textContent = (d.ms || 0) + " ms";
    $("#resNotes").hidden = !d.notes;
    $("#resNotes").textContent = d.notes || "";
    pushRecent(q);
    renderResults();
  } catch (e) {
    if (seq !== searchSeq) return;
    showErr("检索失败：" + e.message, doSearch);
    $("#resCnt").textContent = "检索失败";
  }
}
function resetSearch() {
  searchSeq++;
  S.results = []; S.sel = -1;
  $("#resList").innerHTML = "";
  $("#resCnt").textContent = "输入关键词开始";
  $("#resMs").hidden = true;
  $("#resNotes").hidden = true;
  $("#searchEmpty").hidden = false;
  renderRecent();
}

function sortResults() {
  const mode = S.resSort;
  const arr = S.results.slice();
  const dt = (r) => {
    const c = S.byId.get(r.id) || {};
    return new Date(c.updated || c.created || 0).getTime() || 0;
  };
  arr.sort((a, b) => {
    if (mode === "semantic") return (b.semantic || 0) - (a.semantic || 0) || (b.score || 0) - (a.score || 0);
    if (mode === "lexical") return (b.lexical || 0) - (a.lexical || 0) || (b.score || 0) - (a.score || 0);
    if (mode === "new") return dt(b) - dt(a);
    if (mode === "category") return String(a.category || "").localeCompare(String(b.category || ""), "zh") || (b.score || 0) - (a.score || 0);
    return (b.score || 0) - (a.score || 0);
  });
  return arr;
}

function hl(text, q) {
  const src = escapeHtml(text);
  const toks = String(q || "").split(/\s+/).filter((t) => t.length >= 2).slice(0, 6);
  if (!toks.length) return src;
  let out = src;
  for (const t of toks) out = out.replace(new RegExp(escRe(escapeHtml(t)), "gi"), (m) => `<mark>${m}</mark>`);
  return out;
}

function renderResults() {
  const box = $("#resList");
  const arr = sortResults();
  S.sorted = arr;
  $("#resCnt").textContent = arr.length ? `命中 ${arr.length} 张 · 按${labelOfSort()}排序` : "没有命中";
  if (!arr.length) {
    box.innerHTML = "";
    $("#searchEmpty").hidden = false;
    return;
  }
  $("#searchEmpty").hidden = true;
  box.innerHTML = arr.map((r, i) => {
    const g = catGroup(r.category);
    const cov = Math.round((r.coverage || 0) * 100);
    return `<button class="res${i === S.sel ? " sel" : ""}" type="button" role="button" data-id="${escapeHtml(r.id)}" data-i="${i}"
      aria-label="${escapeHtml(r.title || "经验卡")}">
      <div class="rt"><h4>${hl(r.title || "未命名", r._q)}</h4>
        <span class="chip" style="background:${GROUP_SOFT(g)};color:${GROUP_COLOR(g)}">${escapeHtml(g)}</span>
        ${r.status ? `<span class="chip">${escapeHtml(r.status)}</span>` : ""}</div>
      <div class="rp">${hl(r.summary || "", r._q)}</div>
      <div class="rm">
        <span class="chip acc">综合 ${(r.score || 0).toFixed(2)}</span>
        <span class="chip">语义 ${(r.semantic || 0).toFixed(2)}</span>
        <span class="chip">词面 ${(r.lexical || 0).toFixed(2)}</span>
        <span class="chip">覆盖 ${cov}%</span>
        <span class="bar" aria-hidden="true"><i style="width:100%;transform:scaleX(${clamp(r.score || 0, 0, 1)})"></i></span>
      </div>
    </button>`;
  }).join("");
  $$(".res", box).forEach((b) => {
    b.addEventListener("click", () => openCard(b.dataset.id, (S.sorted || [])[Number(b.dataset.i)]));
    b.addEventListener("mouseenter", () => { S.sel = Number(b.dataset.i); markSel(); });
  });
}
function labelOfSort() {
  return { score: "综合", semantic: "语义", lexical: "词面", new: "最新", category: "类别" }[S.resSort] || "综合";
}
function markSel() {
  const items = $$("#resList .res");
  items.forEach((el, i) => el.classList.toggle("sel", i === S.sel));
  if (S.sel >= 0 && items[S.sel]) items[S.sel].scrollIntoView({ block: "nearest" });
}

/* ───────────────────────── inspector ───────────────────────── */
let lastFocus = null;
async function openCard(id, meter) {
  if (!id) return;
  lastFocus = document.activeElement;
  const insp = $("#inspector");
  insp.classList.add("on");
  insp.setAttribute("aria-hidden", "false");
  $("#iTitle").textContent = "读取中…";
  $("#iMeta").innerHTML = ""; $("#iChan").hidden = true; $("#iBody").innerHTML = ""; $("#iPath").textContent = ""; $("#iAct").innerHTML = "";
  try {
    const d = await API("/api/card?id=" + encodeURIComponent(id));
    const c = d.card || d;
    $("#iTitle").textContent = c.title || "未命名";
    const g = catGroup(c.category);
    $("#iMeta").innerHTML = [
      `<span class="chip" style="background:${GROUP_SOFT(g)};color:${GROUP_COLOR(g)}">${escapeHtml(g)}</span>`,
      c.status ? `<span class="chip">${escapeHtml(c.status)}</span>` : "",
      c.updated ? `<span class="chip">更新 ${escapeHtml(timeAgo(c.updated))}</span>` : "",
      ...(c.tags || []).slice(0, 4).map((t) => `<span class="chip">#${escapeHtml(t)}</span>`),
    ].join("");
    if (meter) {
      $("#iChan").hidden = false;
      const ch = [["综合", meter.score], ["语义", meter.semantic], ["词面", meter.lexical], ["覆盖", meter.coverage]];
      $("#iChan").innerHTML = ch.map(([n, v]) =>
        `<span class="c">${n} ${(v || 0).toFixed(2)}<i><b style="width:${clamp((v || 0) * 100, 2, 100)}%"></b></i></span>`).join("");
    }
    $("#iBody").innerHTML = mdToHtml(c.raw || c.summary || "");
    $("#iPath").textContent = c.path || "";
    $("#iAct").innerHTML = `<button class="btn" id="iCopy" type="button">复制路径</button>
      ${safeHref(c.url) ? `<a class="btn ghost" href="${escapeHtml(safeHref(c.url))}" target="_blank" rel="noopener">打开链接</a>` : ""}`;
    const cp = $("#iCopy");
    if (cp) cp.addEventListener("click", async () => {
      try { await navigator.clipboard.writeText(c.path || id); toast("路径已复制", "ok"); }
      catch (e) { toast("复制失败", "err"); }
    });
  } catch (e) {
    $("#iTitle").textContent = "读取失败";
    $("#iBody").innerHTML = `<p>${escapeHtml(e.message)}</p>`;
  }
  $("#iClose").focus();
}
function closeCard() {
  const insp = $("#inspector");
  insp.classList.remove("on");
  insp.setAttribute("aria-hidden", "true");
  if (lastFocus && lastFocus.focus) lastFocus.focus();
}

function parseFM(raw) {
  const out = { meta: {}, body: raw || "" };
  const m = /^---\n([\s\S]*?)\n---\n?/.exec(raw || "");
  if (!m) return out;
  out.body = raw.slice(m[0].length);
  m[1].split("\n").forEach((ln) => {
    const i = ln.indexOf(":");
    if (i > 0) out.meta[ln.slice(0, i).trim()] = ln.slice(i + 1).trim();
  });
  return out;
}
function mdToHtml(raw) {
  const { body } = parseFM(raw);
  const lines = body.split("\n");
  const out = [];
  let inCode = false, list = null, para = [];
  const flushP = () => { if (para.length) { out.push("<p>" + inline(para.join(" ")) + "</p>"); para = []; } };
  const flushL = () => { if (list) { out.push(`<${list}>` + listItems.join("") + `</${list}>`); list = null; listItems = []; } };
  let listItems = [];
  const inline = (s) => escapeHtml(s)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (m0, t, u) => {
      const h = safeHref(u);
      return h ? `<a href="${escapeHtml(h)}" target="_blank" rel="noopener">${t}</a>` : t;
    });
  for (const ln of lines) {
    if (/^```/.test(ln)) {
      if (inCode) { out.push("</code></pre>"); inCode = false; }
      else { flushP(); flushL(); out.push("<pre><code>"); inCode = true; }
      continue;
    }
    if (inCode) { out.push(escapeHtml(ln) + "\n"); continue; }
    if (/^\s*$/.test(ln)) { flushP(); flushL(); continue; }
    if (/^#{1,6}\s/.test(ln)) {
      flushP(); flushL();
      const lv = Math.min(3, ln.match(/^#+/)[0].length);
      out.push(`<h${lv}>${inline(ln.replace(/^#+\s*/, ""))}</h${lv}>`);
      continue;
    }
    if (/^\s*[-*]\s+/.test(ln) || /^\s*\d+\.\s+/.test(ln)) {
      flushP();
      const want = /^\s*\d+\./.test(ln) ? "ol" : "ul";
      if (list !== want) { flushL(); list = want; }
      listItems.push("<li>" + inline(ln.replace(/^\s*(?:[-*]|\d+\.)\s+/, "")) + "</li>");
      continue;
    }
    if (/^>\s?/.test(ln)) { flushP(); flushL(); out.push("<blockquote>" + inline(ln.replace(/^>\s?/, "")) + "</blockquote>"); continue; }
    if (/^---+$/.test(ln)) { flushP(); flushL(); out.push("<hr>"); continue; }
    para.push(ln.trim());
  }
  flushP(); flushL();
  if (inCode) out.push("</code></pre>");
  return out.join("");
}

/* ───────────────────────── graph ───────────────────────── */
/* 8 色分类调色板：OKLCH L .72–.78 / C .03–.12，teal·amber·coral·violet·blue·pink·lime·slate */
const GPAL = ["#58C5C1", "#E0AE62", "#E5886F", "#B39AE2", "#7CAFE8", "#DD95B4", "#A2C580", "#99B0C1"];
const GCAT_SLOT = {
  "知识库与检索": 0, "前端与界面": 4, "后端与可靠性": 3, "测试与验收": 1,
  "Windows 与桌面": 7, "部署与运维": 6, "逆向与安全": 2, "其他经验": 5,
};
function gslot(g) {
  const fixed = GCAT_SLOT[g];
  if (fixed != null) return fixed;
  let h = 0;
  for (const ch of String(g || "")) h = (h * 31 + ch.charCodeAt(0)) % 997;
  return h % GPAL.length;
}
const gcolor = (g) => GPAL[gslot(g)];
/* 图谱风格：夜航（单色，Obsidian 风）/ 商务暗（4 色）/ 深空（8 色 + 微光） */
const GSTYLES = { night: "夜航", business: "商务暗", deep: "深空" };
const GPAL4 = ["#58C5C1", "#E0AE62", "#7CAFE8", "#B39AE2"];
function gstyle() {
  const k = S.gstyle;
  return GSTYLES[k] ? k : "night";
}
function glegendColor(g) {
  const st = gstyle();
  if (st === "business") return GPAL4[gslot(g) % 4];
  return gcolor(g);
}
function galpha(g, a) {
  const v = parseInt(gcolor(g).slice(1), 16);
  return `rgba(${(v >> 16) & 255},${(v >> 8) & 255},${v & 255},${a})`;
}
function rrect(ctx, x, y, w, h, r) {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.arcTo(x + w, y, x + w, y + h, r);
  ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r);
  ctx.arcTo(x, y, x + w, y, r);
  ctx.closePath();
}

const Graph = (() => {
  const cv = () => $("#graph");
  const PAD = 48;
  let nodes = [], edges = [], cats = [], perCat = new Map(), orbit = { rx: 0, ry: 0 }, topCats = new Set();
  let scale = 1, tx = 0, ty = 0;
  let drag = null, hover = null, active = null, W = 0, H = 0, dpr = 1, ready = false;
  let animT0 = 0, animOn = false;
  const FONT = () => getComputedStyle(document.body).fontFamily;

  function resize() {
    const c = cv();
    if (!c) return;
    const r = c.getBoundingClientRect();
    W = Math.max(1, Math.round(r.width));
    H = Math.max(1, Math.round(r.height));
    dpr = Math.min(2, window.devicePixelRatio || 1);
    c.width = Math.round(W * dpr);
    c.height = Math.round(H * dpr);
    const ctx = c.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    if (ready) { fit(); draw(); }
  }

  /* 自动 fit：包围盒 + 48px 留白，标签高度计入上边界 */
  function fit() {
    if (!nodes.length) { scale = 1; tx = 0; ty = 0; return; }
    let minX = 1e9, maxX = -1e9, minY = 1e9, maxY = -1e9;
    for (const n of nodes) {
      const lr = n.hub ? n.r + 18 : n.r + 3;
      minX = Math.min(minX, n.x - lr); maxX = Math.max(maxX, n.x + lr);
      const up = n.hub && (n.ly || 0) < 0 ? 30 : 10;
      const dn = n.hub && (n.ly || 0) > 0 ? 30 : 8;
      minY = Math.min(minY, n.y - lr - up); maxY = Math.max(maxY, n.y + lr + dn);
    }
    const bw = Math.max(90, maxX - minX), bh = Math.max(90, maxY - minY);
    const padB = W < 520 ? PAD + 30 : PAD;
    scale = clamp(Math.min((W - PAD * 2) / bw, (H - PAD - padB) / bh), 0.24, 2.6);
    tx = -((minX + maxX) / 2) * scale;
    ty = -((minY + maxY) / 2) * scale;
  }

  /* 椭圆上按弧长等分：hub 间距均匀，不随分类数量挤在一侧 */
  function ellipseSlots(rx, ry, n) {
    const N = 720, pts = [], acc = [0];
    for (let i = 0; i <= N; i++) {
      const t = (i / N) * Math.PI * 2 - Math.PI / 2;
      pts.push({ x: Math.cos(t) * rx, y: Math.sin(t) * ry });
      if (i) acc.push(acc[i - 1] + Math.hypot(pts[i].x - pts[i - 1].x, pts[i].y - pts[i - 1].y));
    }
    const total = acc[N] || 1, out = [];
    let j = 0;
    for (let i = 0; i < n; i++) {
      const s = (i / n) * total;
      while (j < N - 1 && acc[j + 1] < s) j++;
      const seg = acc[j + 1] - acc[j] || 1;
      const f = clamp((s - acc[j]) / seg, 0, 1);
      out.push({
        x: pts[j].x + (pts[j + 1].x - pts[j].x) * f,
        y: pts[j].y + (pts[j + 1].y - pts[j].y) * f,
      });
    }
    return out;
  }

  function build(cards) {
    nodes = []; edges = []; perCat = new Map();
    const groups = new Map();
    for (const c of cards) {
      const g = catGroup(c.category);
      if (!groups.has(g)) groups.set(g, []);
      groups.get(g).push(c);
    }
    cats = Array.from(groups.keys()).sort((a, b) =>
      groups.get(b).length - groups.get(a).length || a.localeCompare(b, "zh"));
    const cw = cv() ? cv().clientWidth : 900;
    const chh = cv() ? cv().clientHeight : 600;
    const n = Math.max(1, cats.length);
    const disc = cw >= 720 ? 74 : 48;        // 簇半径
    const depth = disc + 14;
    let rx = Math.max(cw >= 720 ? 150 : 96, (cw - 96) / 2 - depth);
    let ry = Math.max(90, (chh - 96) / 2 - depth);
    if (rx / ry > 2.2) rx = ry * 2.2;
    const need = n * (cw >= 720 ? 150 : 96);
    const circ = Math.PI * (3 * (rx + ry) - Math.sqrt((3 * rx + ry) * (rx + 3 * ry)));
    if (circ < need) { const s = need / Math.max(1, circ); rx *= s; ry *= s; }
    orbit = { rx, ry };
    const spots = ellipseSlots(rx, ry, n);
    const tagIndex = new Map();

    cats.forEach((g, gi) => {
      const members = groups.get(g);
      perCat.set(g, members.length);
      const spot = spots[gi];
      const hub = {
        id: "__hub_" + gi, hub: true, label: g, cat: g, deg: members.length,
        x: spot.x, y: spot.y, vx: 0, vy: 0, r: 0,
      };
      hub.r = 10 + 4 * clamp(members.length / 12, 0, 1);
      hub.home = { x: hub.x, y: hub.y };
      nodes.push(hub);

      /* 标签沿椭圆外法线放到簇外，避开叶子 */
      const outAng = Math.atan2(spot.y / (ry * ry), spot.x / (rx * rx));
      hub.lx = Math.cos(outAng) * (hub.r + 18);
      hub.ly = Math.sin(outAng) * (hub.r + 18);

      const tags = members.map((c) => new Set((c.tags || []).map(String)));
      members.forEach((c, i) => {
        /* 黄金角叶序盘：均匀铺满簇内，无重叠 */
        const a = i * 2.39996;
        const rr = Math.max(hub.r + 10, disc * Math.sqrt((i + 1.4) / members.length));
        let deg = 0;
        for (let j = 0; j < tags.length; j++) {
          if (j === i) continue;
          for (const t of tags[i]) if (tags[j].has(t)) { deg++; break; }
        }
        const node = {
          id: c.id, label: c.title || "未命名", cat: g, hub: false, deg,
          x: spot.x + Math.cos(a) * rr, y: spot.y + Math.sin(a) * rr, vx: 0, vy: 0,
          r: 3.1 + 1.4 * clamp(deg / 4, 0, 1),
        };
        node.home = { x: node.x, y: node.y };
        nodes.push(node);
        edges.push({ a: node, b: hub });
        for (const t of tags[i]) {
          if (!tagIndex.has(t)) tagIndex.set(t, []);
          tagIndex.get(t).push(node);
        }
      });
    });
    /* 标签共现：跨簇弱连线，让「关联」有真实含义（限流，避免糊成毛线） */
    const seen = new Set();
    for (const [, list] of tagIndex) {
      if (list.length < 2 || list.length > 6) continue;
      for (let i = 0; i < list.length; i++) for (let j = i + 1; j < list.length; j++) {
        const a = list[i], b = list[j];
        const key = a.id < b.id ? a.id + "\u0000" + b.id : b.id + "\u0000" + a.id;
        if (seen.has(key)) continue;
        seen.add(key);
        if (edges.filter((e) => e.soft).length >= 120) break;
        edges.push({ a, b, soft: true });
      }
    }
    const total = Math.max(1, nodes.length);
    nodes.forEach((n, i) => { n.delay = (i * 300) / total; });
    return perCat;
  }

  /* 力导向：hub 钉在等分椭圆上（保证最小间距），叶子受强斥力 + 锚点向心力，预热后停 */
  function settle(iters) {
    const REP = 520, ANCHOR = 0.085, HUBK = 0.03, CENTER = 0.0006, K = 0.14;
    for (let step = 0; step < iters; step++) {
      for (let i = 0; i < nodes.length; i++) {
        const a = nodes[i];
        if (a.hub) continue;
        for (let j = i + 1; j < nodes.length; j++) {
          const b = nodes[j];
          if (b.hub) continue;
          let dx = a.x - b.x, dy = a.y - b.y;
          let d2 = dx * dx + dy * dy;
          if (d2 < 1) { dx = 0.6 + i * 0.01; dy = 0.6; d2 = 1; }
          const d = Math.sqrt(d2);
          const f = Math.min(6, REP / d2);
          const ux = dx / d, uy = dy / d;
          a.vx += ux * f; a.vy += uy * f;
          b.vx -= ux * f; b.vy -= uy * f;
        }
      }
      for (const e of edges) {
        if (e.soft) continue;
        const dx = e.b.x - e.a.x, dy = e.b.y - e.a.y;
        const d = Math.hypot(dx, dy) || 1;
        const f = (d - 78) * HUBK;
        e.a.vx += (dx / d) * f; e.a.vy += (dy / d) * f;
      }
      for (const nd of nodes) {
        if (nd.hub) { nd.x = nd.home.x; nd.y = nd.home.y; nd.vx = 0; nd.vy = 0; continue; }
        nd.vx += (nd.home.x - nd.x) * ANCHOR;
        nd.vy += (nd.home.y - nd.y) * ANCHOR;
        nd.vx -= nd.x * CENTER; nd.vy -= nd.y * CENTER;
        nd.x += nd.vx * K; nd.y += nd.vy * K;
        nd.vx *= 0.72; nd.vy *= 0.72;
      }
    }
  }

  function xf(p) { return [W / 2 + (p.x * scale) + tx, H / 2 + (p.y * scale) + ty]; }
  function inv(px, py) { return { x: (px - W / 2 - tx) / scale, y: (py - H / 2 - ty) / scale }; }
  const prog = (n) => (REDUCE || !animOn ? 1 : clamp((performance.now() - animT0 - n.delay) / 380, 0, 1));
  const leafR = (n) => clamp(n.r * scale * 0.95, 3, 7);

  function draw() {
    const c = cv(); if (!c) return;
    const ctx = c.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);
    const st = gstyle();
    const hexA = (hex, a) => {
      const v = parseInt(hex.slice(1), 16);
      return `rgba(${(v >> 16) & 255},${(v >> 8) & 255},${v & 255},${a})`;
    };
    const tone = (n, a) => {
      if (st === "deep") return galpha(n.cat, a);
      if (st === "business") return hexA(GPAL4[gslot(n.cat) % 4], a);
      const lit = hover === n || active === n.cat;
      return lit ? galpha(n.cat, a) : `rgba(166,180,197,${a})`;
    };
    const dimmed = (n) => (hover && n.cat !== hover.cat) || (active && n.cat !== active);
    const growOf = (n) => (hover === n ? 1.35 : 1);

    /* 极淡虚线轨道：把 8 个簇串成体系，压住中心留白 */
    if (orbit.rx > 0) {
      ctx.save();
      ctx.setLineDash([2, 7]);
      ctx.strokeStyle = "rgba(126,168,170,.12)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.ellipse(0, 0, orbit.rx, orbit.ry, 0, 0, Math.PI * 2);
      ctx.stroke();
      ctx.restore();
    }

    /* 连线：统一中性青灰，簇内 hover/选中才提亮 */
    ctx.lineWidth = 1;
    for (const e of edges) {
      const p = Math.min(prog(e.a), prog(e.b));
      if (p <= 0.01) continue;
      const [ax, ay] = xf(e.a), [bx, by] = xf(e.b);
      const on = active ? (e.a.cat === active || e.b.cat === active) : (hover ? (e.a === hover || e.b === hover || e.a.cat === hover.cat) : false);
      ctx.globalAlpha = p;
      if (e.soft) ctx.strokeStyle = on ? "rgba(126,168,170,.26)" : (active ? "rgba(126,168,170,.025)" : "rgba(126,168,170,.05)");
      else ctx.strokeStyle = on ? "rgba(126,168,170,.38)" : (active ? "rgba(126,168,170,.05)" : (st === "deep" ? "rgba(126,168,170,.10)" : "rgba(126,168,170,.13)"));
      ctx.beginPath(); ctx.moveTo(ax, ay); ctx.lineTo(bx, by); ctx.stroke();
    }
    ctx.globalAlpha = 1;

    /* 叶子：同色 55% 透明 + 深色描边 */
    for (const n of nodes) {
      if (n.hub) continue;
      const p = prog(n); if (p <= 0) continue;
      const [x, y] = xf(n);
      if (x < -40 || y < -40 || x > W + 40 || y > H + 40) continue;
      const r = Math.max(2, leafR(n) * (0.55 + 0.45 * p) * growOf(n));
      ctx.globalAlpha = p * (dimmed(n) ? 0.22 : 1);
      ctx.beginPath(); ctx.arc(x, y, r, 0, Math.PI * 2);
      ctx.fillStyle = tone(n, hover === n ? 0.95 : (st === "night" ? 0.78 : 0.62));
      ctx.fill();
      ctx.lineWidth = 1; ctx.strokeStyle = "rgba(9,12,16,.85)"; ctx.stroke();
      if (hover === n) {
        ctx.beginPath(); ctx.arc(x, y, r + 3.5, 0, Math.PI * 2);
        ctx.strokeStyle = galpha(n.cat, 0.5); ctx.stroke();
      }
    }

    /* 分类 hub：实心 + 外发光环 */
    for (const n of nodes) {
      if (!n.hub) continue;
      const p = prog(n); if (p <= 0) continue;
      const [x, y] = xf(n);
      const r = n.r * (0.6 + 0.4 * p) * growOf(n);
      ctx.globalAlpha = p * (dimmed(n) ? 0.3 : 1);
      ctx.beginPath(); ctx.arc(x, y, r + 7, 0, Math.PI * 2);
      ctx.strokeStyle = tone(n, 0.22); ctx.lineWidth = 1; ctx.stroke();
      if (st === "deep") {
        ctx.save();
        ctx.shadowColor = galpha(n.cat, 0.55); ctx.shadowBlur = 16;
        ctx.beginPath(); ctx.arc(x, y, r, 0, Math.PI * 2);
        ctx.fillStyle = galpha(n.cat, 0.98); ctx.fill();
        ctx.restore();
      } else {
        ctx.beginPath(); ctx.arc(x, y, r, 0, Math.PI * 2);
        ctx.fillStyle = st === "night" ? "rgba(228,235,244,.94)" : tone(n, 0.95);
        ctx.fill();
        ctx.beginPath(); ctx.arc(x, y, Math.max(1, r - 1.4), 0, Math.PI * 2);
        ctx.fillStyle = st === "night" ? galpha(n.cat, 0.9) : "rgba(9,12,16,.55)";
        ctx.fill();
      }
      ctx.beginPath(); ctx.arc(x, y, Math.max(1, r - 0.5), 0, Math.PI * 2);
      ctx.strokeStyle = "rgba(9,12,16,.45)"; ctx.stroke();
      ctx.globalAlpha = 1;
    }

    /* 标签：只标 hub，深色药丸 + 矩形碰撞避让（上下错位） */
    ctx.font = "600 11px " + FONT();
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    const placed = [];
    for (const n of nodes) {
      if (!n.hub) continue;
      if (W < 520 && !topCats.has(n.cat)) continue;
      const p = prog(n);
      if (p < 0.55) continue;
      const [x, y] = xf(n);
      const w = ctx.measureText(n.label).width + 16, h = 18;
      const bx = x;
      const baseY = y > H * 0.72 ? y - n.r * scale - 18 : y + n.r * scale + 18;
      let cy = baseY, box = null;
      for (const off of [0, -21, 21, -42, 42, -63]) {
        const cand = { l: bx - w / 2, r: bx + w / 2, t: baseY + off - h / 2, b: baseY + off + h / 2 };
        if (!placed.some((q) => !(q.r < cand.l || q.l > cand.r || q.b < cand.t || q.t > cand.b))) {
          box = cand; cy = baseY + off; break;
        }
      }
      if (!box) { box = { l: bx - w / 2, r: bx + w / 2, t: baseY - h / 2, b: baseY + h / 2 }; cy = baseY; }
      placed.push(box);
      const cx = clamp(bx, w / 2 + 6, Math.max(w / 2 + 6, W - w / 2 - 6));
      const yy = clamp(cy, h / 2 + 6, Math.max(h / 2 + 6, H - h / 2 - 6));
      ctx.globalAlpha = p * (dimmed(n) ? 0.4 : 1);
      rrect(ctx, cx - w / 2, yy - h / 2, w, h, 9);
      ctx.fillStyle = "rgba(9,12,16,.86)"; ctx.fill();
      ctx.strokeStyle = galpha(n.cat, 0.34); ctx.lineWidth = 1; ctx.stroke();
      ctx.fillStyle = "#E9EEF4";
      ctx.fillText(n.label, cx, yy + 0.5);
      ctx.globalAlpha = 1;
    }
  }

  function tick() {
    if (!animOn) return;
    draw();
    if (performance.now() - animT0 > 720) animOn = false;
    else requestAnimationFrame(tick);
  }
  function startAnim() {
    animOn = false;
    if (REDUCE) { draw(); return; }
    animT0 = performance.now();
    animOn = true;
    requestAnimationFrame(tick);
  }

  function pick(px, py) {
    let best = null, bd = 1e9;
    for (const n of nodes) {
      const [x, y] = xf(n);
      const d = Math.hypot(x - px, y - py);
      const r = (n.hub ? n.r : leafR(n)) + (n.hub ? 8 : 6);
      if (d < r && d < bd) { bd = d; best = n; }
    }
    return best;
  }

  function setTip(n, px, py) {
    const tip = $("#gtip");
    if (!n || n.hub) { tip.classList.remove("on"); return; }
    tip.textContent = String(n.label);
    tip.style.left = Math.min(W - 20, Math.max(10, px + 12)) + "px";
    tip.style.top = Math.min(H - 20, Math.max(10, py + 12)) + "px";
    tip.classList.add("on");
  }

  function init() {
    const c = cv(); if (!c || c.dataset.bound) { resize(); return; }
    c.dataset.bound = "1";
    new ResizeObserver(() => resize()).observe(c);

    c.addEventListener("pointerdown", (e) => {
      const r = c.getBoundingClientRect();
      const px = e.clientX - r.left, py = e.clientY - r.top;
      drag = { x: px, y: py, tx, ty, moved: false, node: pick(px, py) };
      c.classList.add("drag");
      c.setPointerCapture(e.pointerId);
    });
    c.addEventListener("pointermove", (e) => {
      const r = c.getBoundingClientRect();
      const px = e.clientX - r.left, py = e.clientY - r.top;
      if (drag) {
        const dx = px - drag.x, dy = py - drag.y;
        if (Math.hypot(dx, dy) > 3) drag.moved = true;
        tx = drag.tx + dx; ty = drag.ty + dy;
        draw();
        return;
      }
      const hit = pick(px, py);
      if (hit !== hover) { hover = hit; }
      setTip(hover, px, py);
      c.style.cursor = hover ? "pointer" : "grab";
      draw();
    });
    c.addEventListener("pointerup", (e) => {
      const r = c.getBoundingClientRect();
      const px = e.clientX - r.left, py = e.clientY - r.top;
      if (drag && !drag.moved) {
        const n = drag.node;
        if (n && n.hub) { active = active === n.cat ? null : n.cat; syncLegend(); draw(); }
        else if (n && n.id) openCard(n.id);
      }
      drag = null;
      c.classList.remove("drag");
      setTip(null);
    });
    c.addEventListener("pointerleave", () => { hover = null; setTip(null); draw(); });
    c.addEventListener("wheel", (e) => {
      e.preventDefault();
      const r = c.getBoundingClientRect();
      const px = e.clientX - r.left, py = e.clientY - r.top;
      const before = inv(px, py);
      scale = clamp(scale * (e.deltaY < 0 ? 1.12 : 0.89), 0.3, 3.2);
      const after = inv(px, py);
      tx += (after.x - before.x) * scale;
      ty += (after.y - before.y) * scale;
      draw();
    }, { passive: false });
    c.addEventListener("dblclick", () => { fit(); draw(); });
  }

  function syncLegend() {
    $$("#glegend button").forEach((b) => {
      const on = active === b.dataset.cat;
      b.classList.toggle("on", on);
      b.setAttribute("aria-pressed", on ? "true" : "false");
      b.style.background = on ? galpha(b.dataset.cat, 0.16) : "";
      b.style.borderColor = on ? galpha(b.dataset.cat, 0.5) : "";
      b.style.color = on ? "#E9EEF4" : "";
    });
  }

  function load(cards) {
    const per = build(cards);
    topCats = new Set([...per.entries()].sort((a, b) => b[1] - a[1]).slice(0, 4).map((e) => e[0]));
    $("#gnNodes").textContent = String(nodes.filter((n) => !n.hub).length);
    $("#gnEdges").textContent = String(edges.length);
    $("#gnCats").textContent = String(cats.length);
    const legend = $("#glegend");
    legend.innerHTML = cats.map((g) =>
      `<button type="button" data-cat="${escapeHtml(g)}" aria-pressed="false" style="--c:${glegendColor(g)}">
        <i></i><span>${escapeHtml(g)}</span><b>${per.get(g)}</b></button>`).join("");
    $$("button", legend).forEach((b) => b.addEventListener("click", () => {
      active = active === b.dataset.cat ? null : b.dataset.cat;
      syncLegend(); draw();
    }));
    settle(nodes.length > 140 ? 220 : 300);
    ready = true;
    resize();
    fit();
    draw();
    startAnim();
  }

  return { init, load, resize, draw, view: () => ({ W, H, scale, tx, ty }), get nodes() { return nodes; } };
})();

async function loadGraph() {
  try {
    if (!S.cards.length) {
      const cs = await API("/api/cards");
      S.cards = (cs.cards || []).filter((c) => c && c.id);
      S.byId = new Map(S.cards.map((c) => [c.id, c]));
    }
    Graph.load(S.cards);
  } catch (e) {
    showErr("图谱数据读取失败：" + e.message, loadGraph);
  }
}

/* ───────────────────────── precipitate ───────────────────────── */
async function loadInbox(newTitle) {
  const box = $("#draftList");
  try {
    const d = await API("/api/inbox?limit=12");
    S.drafts = (d.inbox || []).slice();
    renderDrafts(newTitle);
  } catch (e) {
    box.innerHTML = `<div class="empty-note">候选池读取失败：${escapeHtml(e.message)}</div>`;
  }
}
function shortPath(f) {
  if (!f) return "";
  const parts = f.split(/[\\/]/).filter(Boolean);
  if (parts.length < 2) return f;
  const dir = parts[parts.length - 2], file = parts[parts.length - 1];
  if (file.length <= 32) return `…/${dir}/${file}`;
  return `…/${dir}/${file.slice(0, 12)}…${file.slice(-12)}`;
}
function renderDrafts(newTitle) {
  const box = $("#draftList");
  const arr = S.drafts.slice();
  if (S.draftSort === "cat") arr.sort((a, b) => String(a.category || "").localeCompare(String(b.category || ""), "zh"));
  else arr.sort((a, b) => new Date(b.staged_at || 0) - new Date(a.staged_at || 0));
  const n = S.drafts.length;
  $("#inboxTag").textContent = `${n} DRAFTS`;
  const bump = $("#inboxCount");
  bump.textContent = String(n);
  if (!arr.length) { box.innerHTML = '<div class="empty-note">候选池是空的 —— 让 Agent 干完活，它会自己沉淀过来。</div>'; return; }
  box.innerHTML = arr.map((d, i) => {
    const g = catGroup(d.category);
    const fresh = newTitle && (d.title === newTitle) && i === 0;
    return `<div class="draft${fresh ? " new" : ""}" data-file="${escapeHtml(d.file || "")}">
      <div class="dl">
        <h4>${escapeHtml(d.title || "未命名草稿")}
          <span class="chip" style="background:${GROUP_SOFT(g)};color:${GROUP_COLOR(g)}">${escapeHtml(g)}</span></h4>
        <p>${escapeHtml(d.summary || "")}</p>
        <div class="dm"><span class="chip">${escapeHtml(timeAgo(d.staged_at))}</span>
          <span class="chip" title="${escapeHtml(d.file || "")}">${escapeHtml(shortPath(d.file || ""))}</span></div>
      </div>
      <div class="da"><button class="btn ghost" type="button" data-act="copy">复制路径</button>
        <button class="btn ghost danger" type="button" data-act="del">删除</button></div>
    </div>`;
  }).join("");
  $$(".draft .btn", box).forEach((b) => b.addEventListener("click", async () => {
    const f = b.closest(".draft").dataset.file;
    if (b.dataset.act === "del") {
      if (!(await mbConfirm("删除这张候选卡？只删候选池文件，不影响已入库经验。", "删除"))) return;
      b.setAttribute("aria-busy", "true");
      try {
        await API_POST("/api/inbox/delete", { file: f });
        toast("候选卡已删除", "ok");
        await loadInbox();
        loadOverview();
      } catch (e) {
        toast("删除失败：" + e.message, "err");
        b.removeAttribute("aria-busy");
      }
      return;
    }
    try { await navigator.clipboard.writeText(f); toast("路径已复制：" + f, "ok"); }
    catch (e) { toast("复制失败", "err"); }
  }));
}

async function demoPrecipitate() {
  const btn = $("#demoBtn");
  const err = $("#demoErr");
  err.hidden = true;
  btn.setAttribute("aria-busy", "true");
  btn.querySelector(".btxt").textContent = "沉淀中…";
  const d0 = new Date(), p2 = (v) => String(v).padStart(2, "0");
  const stamp = `${d0.getFullYear()}-${p2(d0.getMonth() + 1)}-${p2(d0.getDate())} ${p2(d0.getHours())}:${p2(d0.getMinutes())}:${p2(d0.getSeconds())}`;
  const title = `演示经验 · ${stamp}`;
  try {
    await API_POST("/api/precipitate", {
      card: {
        id: "demo-" + Date.now().toString(36),
        title,
        category: "知识库与检索",
        aliases: [],
        tags: ["演示", "UI 链路"],
        summary: "演示用候选卡：验证「提交 → 候选池顶部插入 → 计数跳动 → toast」链路，可随时删除。",
        steps: ["点开沉淀页", "点一下示例按钮", "看候选池与计数"],
        verification: "候选池出现新卡片，计数 +1，toast 提示成功。",
        limitations: "演示数据，不含真实结论。",
        source: "desktop/web 演示按钮",
      },
    });
    const before = S.drafts.length;
    await loadInbox(title);
    const bump = $("#inboxCount");
    if (S.drafts.length !== before) {
      bump.classList.remove("up");
      void bump.offsetWidth;
      bump.classList.add("up");
    }
    toast("已沉淀 1 张候选卡", "ok");
  } catch (e) {
    err.hidden = false;
    err.innerHTML = `写入失败：${escapeHtml(e.message)} <button class="btn ghost" type="button" id="demoRetry">重试</button>`;
    const r = $("#demoRetry");
    if (r) r.addEventListener("click", demoPrecipitate);
    toast("沉淀失败", "err");
  } finally {
    btn.removeAttribute("aria-busy");
    btn.querySelector(".btxt").textContent = "＋ 沉淀一张示例卡";
  }
}

/* ───────────────────────── settings ───────────────────────── */
async function loadSettings() {
  try {
    const [au, ver] = await Promise.all([
      API("/api/autostart").catch(() => ({ enabled: false })),
      API("/api/version").catch(() => ({})),
    ]);
    setSwitch("#swAutostart", !!au.enabled);
    $("#verLine").textContent = ver.app_version
      ? `当前版本 ${ver.app_version}${ver.built ? " · 构建 " + ver.built : ""}`
      : "版本信息不可用";
  } catch (e) {
    $("#verLine").textContent = "版本信息不可用";
  }
}
function setSwitch(sel, on) {
  const el = $(sel);
  el.classList.toggle("on", on);
  el.setAttribute("aria-checked", on ? "true" : "false");
}
async function bindSettings() {
  const au = $("#swAutostart");
  const toggle = async () => {
    const next = !au.classList.contains("on");
    setSwitch("#swAutostart", next);
    try { await API_POST("/api/autostart", { enabled: next }); toast(next ? "已开启开机自启" : "已关闭开机自启", "ok"); }
    catch (e) { setSwitch("#swAutostart", !next); toast("设置失败：" + e.message, "err"); }
  };
  au.addEventListener("click", toggle);
  au.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(); } });

  const up = $("#swUpdate");
  up.addEventListener("click", () => {
    const next = !up.classList.contains("on");
    setSwitch("#swUpdate", next);
    localStorage.setItem("mb.ui.autoUpdate", next ? "1" : "0");
  });
  if (localStorage.getItem("mb.ui.autoUpdate") === "0") setSwitch("#swUpdate", false);

  $("#btnUpdate").addEventListener("click", async (e) => {
    const b = e.currentTarget;
    b.setAttribute("aria-busy", "true");
    try {
      const d = await API_POST("/api/update/check", {});
      if (d && d.available) { $("#btnUpdateApply").hidden = false; toast(`发现新版本 ${d.version || ""}`, "ok"); }
      else toast("已是最新版本", "ok");
    } catch (err) { toast("检查更新失败：" + err.message, "err"); }
    finally { b.removeAttribute("aria-busy"); }
  });
  $("#btnUpdateApply").addEventListener("click", async (e) => {
    const b = e.currentTarget;
    b.setAttribute("aria-busy", "true");
    try { await API_POST("/api/update/apply", {}); toast("已开始更新，完成后自动重启", "ok"); }
    catch (err) { toast("更新失败：" + err.message, "err"); b.removeAttribute("aria-busy"); }
  });

  $("#btnExport").addEventListener("click", async (e) => {
    const b = e.currentTarget;
    b.setAttribute("aria-busy", "true");
    try {
      const res = await fetch("/api/export", { method: "POST", headers: TOKEN ? { "X-MB-Token": TOKEN } : {} });
      if (!res.ok) throw new Error(res.status + " " + res.statusText);
      const blob = await res.blob();
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = `knowledge-export-${new Date().toISOString().slice(0, 10)}.zip`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 4000);
      toast("已导出 zip", "ok");
    } catch (err) { toast("导出失败：" + err.message, "err"); }
    finally { b.removeAttribute("aria-busy"); }
  });

  $("#fileImport").addEventListener("change", async (e) => {
    const f = e.target.files && e.target.files[0];
    if (!f) return;
    try {
      const res = await fetch("/api/import", {
        method: "POST",
        headers: Object.assign({ "Content-Type": "application/zip" }, TOKEN ? { "X-MB-Token": TOKEN } : {}),
        body: f,
      });
      if (!res.ok) throw new Error(res.status + " " + res.statusText);
      toast("导入完成", "ok");
      loadOverview();
    } catch (err) { toast("导入失败：" + err.message, "err"); }
    e.target.value = "";
  });

  $$("[data-theme-opt]").forEach((b) => b.addEventListener("click", () => {
    applyTheme(b.dataset.themeOpt);
    toast(`已切换主题：${THEMES[b.dataset.themeOpt].name}`, "ok");
  }));
  $("#btnSkillInstall").addEventListener("click", installSkills);
}

const MCP_LABEL = { claude: "Claude Code", dsh: "DSH", cursor: "Cursor", generic: "通用 MCP" };
const AGENT_LABEL = {
  agents: "通用 Agent（~/.agents）", claude: "Claude Code Skill", codex: "Codex Skill",
  cursor: "Cursor Skill", dsh: "DSH 规则段", claude_md: "Claude 规则段",
};
async function loadSkills() {
  const box = $("#skillStatus");
  if (!box) return;
  try {
    const d = await API("/api/agent/status");
    const t = d.targets || [];
    const live = t.filter((x) => x.present);
    const installed = live.filter((x) => x.installed).length;
    $("#skillTag").textContent = `${installed} 已装 / ${live.length} 检测到`;
    box.innerHTML = t.map((x) => {
      const chip = !x.present ? ["", "未检测到"] : (x.installed ? ["ok", "已接入"] : ["amber", "可安装"]);
      return `<div class="mcprow"><span class="mcpname"><b>${escapeHtml(AGENT_LABEL[x.agent] || x.agent)}</b>
      <code title="${escapeHtml(x.skill || x.rule || "")}">${escapeHtml((x.skill || x.rule || "").replace(/^.*[\\/]([^\\/]+)[\\/][^\\/]+$/, "…/$1"))}</code></span>
      <span class="chip ${chip[0]}">${chip[1]}</span></div>`;
    }).join("");
  } catch (e) {
    box.innerHTML = `<div class="mcprow"><span class="mcpname">状态读取失败：${escapeHtml(e.message)}</span></div>`;
  }
}
async function installSkills() {
  const b = $("#btnSkillInstall");
  b.setAttribute("aria-busy", "true");
  try {
    const d = await API_POST("/api/agent/install", {});
    toast(`Skill 已安装 / 修复：${(d.actions || []).length} 项`, "ok");
    await loadSkills();
  } catch (e) {
    toast("安装失败：" + e.message, "err");
  } finally {
    b.removeAttribute("aria-busy");
  }
}

async function loadMcp() {
  const box = $("#mcpStatus");
  try {
    const d = await API("/api/mcp/status");
    S.mcp = d;
    const t = d.targets || [];
    box.innerHTML = `<div class="mcprow"><span class="mcpname"><b>MCP 服务</b>
        <code>${escapeHtml((d.server && d.server.command) || "")} ${escapeHtml(((d.server && d.server.args) || []).join(" "))}</code></span>
        <span class="chip ${d.readonly_default ? "amber" : "ok"}">${d.readonly_default ? "默认只读" : "可写"}</span></div>` +
      t.map((x) => `<div class="mcprow"><span class="mcpname"><b>${escapeHtml(MCP_LABEL[x.target] || x.target)}</b>
        <code title="${escapeHtml(x.path || "")}">${escapeHtml(x.path || "—")}</code></span>
        <span class="chip ${x.app_present === false ? "" : (x.configured ? "ok" : (x.ok ? "amber" : ""))}">${x.app_present === false ? "未安装应用" : (x.configured ? "已接入" : (x.ok ? "待接入" : "未安装"))}</span></div>`).join("");
  } catch (e) {
    box.innerHTML = `<div class="mcprow"><span class="mcpname">状态读取失败：${escapeHtml(e.message)}</span></div>`;
  }
  try {
    const d = S.mcp || {};
    const map = {};
    (d.targets || []).forEach((x) => { map[x.target] = x; });
    $$("#mcpActions [data-target]").forEach((b) => {
      const x = map[b.dataset.target];
      if (!x) return;
      const absent = x.app_present === false;
      b.disabled = absent;
      b.title = absent ? "本机未检测到该应用，安装后再接入" : "";
      const base = { claude: "Claude Code", dsh: "DSH", cursor: "Cursor" }[b.dataset.target];
      if (base) b.textContent = absent ? `${base}（未安装）` : `一键接入 ${base}`;
    });
  } catch (e) {}
}
async function mcpDryRun(target) {
  const pv = $("#mcpPreview");
  const body = $("#mcpPreviewBody");
  pv.hidden = false;
  $("#mcpPreviewTitle").textContent = `预览：${MCP_LABEL[target] || target} 将写入的内容`;
  body.innerHTML = '<div class="empty-note">生成中…</div>';
  try {
    const d = await API_POST("/api/mcp/setup", {
      targets: target === "all" ? "all" : [target],
      dry_run: true, write: false,
    });
    S.mcpDry = { target, items: d.items || [] };
    const items = d.items || [];
    body.innerHTML = items.length ? items.map((it) => `<div class="mcp-item">
        <div class="mi-h"><b>${escapeHtml(MCP_LABEL[it.target] || it.target)}</b>
          <span class="chip ${it.ok ? "ok" : "danger"}">${it.ok ? "可写" : "跳过"}</span>
          <span class="chip">${escapeHtml(it.action || "")}</span>
          <code>${escapeHtml(it.path || "")}</code></div>
        <pre>${escapeHtml(it.content || "")}</pre></div>`).join("")
      : '<div class="empty-note">没有可写入的目标</div>';
    pv.scrollIntoView({ block: "nearest" });
    toast(items.length ? "已生成预览，确认后写入" : "没有可写入的目标", items.length ? "ok" : "err");
  } catch (e) {
    body.innerHTML = `<div class="inline-err">预览失败：${escapeHtml(e.message)}</div>`;
  }
}
async function mcpConfirm() {
  if (!S.mcpDry) return;
  const btn = $("#mcpConfirm");
  btn.setAttribute("aria-busy", "true");
  try {
    const d = await API_POST("/api/mcp/setup", {
      targets: S.mcpDry.target === "all" ? "all" : [S.mcpDry.target],
      dry_run: false, write: true,
    });
    const ok = (d.results || []).filter((r) => r.ok).length;
    const bad = (d.results || []).filter((r) => !r.ok).length;
    toast(bad ? `写入 ${ok} 项，${bad} 项跳过` : `已写入 ${ok} 项配置`, bad ? "err" : "ok");
    $("#mcpPreview").hidden = true;
    S.mcpDry = null;
    loadMcp();
  } catch (e) {
    toast("写入失败：" + e.message, "err");
  } finally {
    btn.removeAttribute("aria-busy");
  }
}

async function loadRuntime() {
  const box = $("#runtimeKV");
  const st = S.stats || {};
  let env = {};
  try { env = await API("/api/env"); } catch (e) { env = {}; }
  const rows = [
    ["数据根目录", st.root || "—"],
    ["向量模型", st.model || "未加载"],
    ["索引状态", st.index_stale ? "已过期（需重建）" : "最新"],
    ["WebView2", env.webview2 || env.webview2_version || "—"],
    ["主题", (() => { const k = document.documentElement.getAttribute("data-theme") || "l"; return `${(THEMES[k] || THEMES.l).name} ${k.toUpperCase()} · ${k === "l" ? "浅色" : "深色"}`; })()],
    ["版本", (st.app && st.app.app_version) || "—"],
  ];
  box.innerHTML = rows.map(([k, v]) => `<div class="kv"><div class="k">${escapeHtml(k)}</div>
    <div class="v">${escapeHtml(v)}</div></div>`).join("");
}

/* ───────────────────────── window chrome / boot ───────────────────────── */
let winBound = false;
function initWinControls() {
  const api = window.pywebview && window.pywebview.api;
  if (!api || winBound) return;
  winBound = true;
  document.body.classList.add("frameless");
  const on = (id, fn) => { const el = $(id); if (el && api[fn]) el.addEventListener("click", () => api[fn]()); };
  on("#win-min", "minimize");
  on("#win-max", "toggle_max");
  on("#win-close", "close");
}
function tickClock() {
  const el = $("#clock");
  const d = new Date();
  el.textContent = [d.getHours(), d.getMinutes(), d.getSeconds()]
    .map((n) => String(n).padStart(2, "0")).join(":");
}

function bindGlobal() {
  $$(".nav button").forEach((b) => b.addEventListener("click", () => show(b.dataset.v)));
  const q = $("#q");
  q.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { show("search"); doSearch(); }
    if (e.key === "Escape") { q.value = ""; resetSearch(); }
  });
  $("#errBar").hidden = true;

  $("#catSort").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-sort]");
    if (!b) return;
    S.catSort = b.dataset.sort;
    localStorage.setItem("mb.ui.catSort", S.catSort);
    $$("#catSort button").forEach((x) => x.classList.toggle("on", x === b));
    renderCats();
  });
  $$("#catSort button").forEach((b) => b.classList.toggle("on", b.dataset.sort === S.catSort));

  const rs = $("#resSort");
  rs.value = S.resSort;
  rs.addEventListener("change", () => {
    S.resSort = rs.value;
    localStorage.setItem("mb.ui.resSort", S.resSort);
    if (S.results.length) renderResults();
  });

  $("#gateSort").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-sort]");
    if (!b) return;
    S.gateSort = b.dataset.sort;
    localStorage.setItem("mb.ui.gateSort", S.gateSort);
    $$("#gateSort button").forEach((x) => x.classList.toggle("on", x === b));
    renderGateList(); renderGateMini();
  });
  $$("#gateSort button").forEach((b) => b.classList.toggle("on", b.dataset.sort === S.gateSort));

  const ds = $("#draftSort");
  ds.value = S.draftSort;
  ds.addEventListener("change", () => {
    S.draftSort = ds.value;
    localStorage.setItem("mb.ui.draftSort", S.draftSort);
    renderDrafts();
  });

  $("#demoBtn").addEventListener("click", demoPrecipitate);
  $("#iClose").addEventListener("click", closeCard);
  $("#mcpCancel").addEventListener("click", () => { $("#mcpPreview").hidden = true; S.mcpDry = null; });
  $("#mcpConfirm").addEventListener("click", mcpConfirm);
  $$("#mcpActions button").forEach((b) => b.addEventListener("click", () => mcpDryRun(b.dataset.target)));

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if ($("#inspector").classList.contains("on")) { closeCard(); return; }
    }
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      e.preventDefault(); $("#q").focus(); $("#q").select(); return;
    }
    const searching = $("#v-search").classList.contains("on");
    if (!searching || !S.results.length) return;
    const tag = (document.activeElement && document.activeElement.tagName) || "";
    if (tag === "SELECT" || tag === "INPUT") {
      if (e.key !== "ArrowDown") return;
    }
    if (e.key === "ArrowDown") {
      e.preventDefault();
      S.sel = (S.sel + 1) % S.results.length;
      markSel();
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      S.sel = (S.sel - 1 + S.results.length) % S.results.length;
      markSel();
    } else if (e.key === "Enter" && S.sel >= 0) {
      e.preventDefault();
      const r = (S.sorted || sortResults())[S.sel];
      if (r) openCard(r.id, r);
    }
  });

  window.addEventListener("resize", () => {
    if ($("#v-graph").classList.contains("on")) Graph.resize();
  });
  window.addEventListener("hashchange", () => show(location.hash.replace("#", "") || "overview"));

  // 桌面宿主里用系统浏览器打开外链；普通浏览器保留 <a> 默认行为
  document.addEventListener("click", (e) => {
    const a = e.target.closest && e.target.closest("[data-ext]");
    const api = window.pywebview && window.pywebview.api;
    if (!a || !api || !api.open_external) return;
    e.preventDefault();
    api.open_external(a.dataset.ext);
  });
}

function boot() {
  applyTheme(localStorage.getItem("mb.ui.theme2") || "l");
  $$("[data-gstyle]").forEach((b) => b.addEventListener("click", () => setGStyle(b.dataset.gstyle)));
  setGStyle(S.gstyle);
  bindGlobal();
  bindSettings();
  tickClock();
  setInterval(tickClock, 1000);
  initWinControls();
  window.addEventListener("pywebviewready", initWinControls);
  show("overview");
  if (location.hash) history.replaceState(null, "", location.pathname);
  requestAnimationFrame(() => { const c = $(".content"); if (c) c.scrollTop = 0; });
  loadOverview();
  loadGates();
  setInterval(() => { if (document.visibilityState === "visible") loadOverview(); }, 20000);
}

if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
else boot();
