/* ==========================================================================
   ShiCurator 控制台 · 前端逻辑
   零依赖：原生 DOM + fetch + SSE。所有参数都由服务端 schema 驱动渲染。
   ========================================================================== */
"use strict";

const S = {
  schema: null,
  tokenGroups: [],
  auditGroups: [],
  targetPolicies: {},   // 服务端解析好的 target_policy（目标群策略卡片用）
  tpErrors: [],         // target_policy 解析错误（卡片上直接显示，别默默当「没配」）
  tpDoc: null,
  tpMode: "card",
  notesOpen: false,     // 全局说明展开状态：点「展开全部说明」后，新渲染出来的说明也自动展开
  cfg: {},
  cats: {},
  catOrder: [],
  catMeta: {},
  status: {},
  metrics: {},
  stats: {},
  dirty: {},
  catDirty: {},
  latest: null,
  cands: [],
  logs: [],
  logPaused: false,
  level: "all",
  q: "",
  tab: "log",
  disclaimer: "",
  needAgree: false,
  lastSave: 0,
  spark: [],
  savedCfg: {},
  savedCats: {},
  strat: null,          // 个性化快速配置策略目录（/api/bootstrap 的 strategies）
  conflicts: [],        // 第 6 条：参数互斥关系（/api/bootstrap 的 conflicts）
  candPaged: false, candQ: "", candTotal: 0, candDone: false, candLoading: false, candReqSeq: 0,
  stratPick: null,      // 当前勾选：{main, subs:[]}（未必已套用）
  stratState: null,     // 持久化状态：{pick, applied, ack}
  stratDev: [],         // 套用后被手动改掉的项
  stratConf: {},        // 其中真正与策略冲突的字段：path -> {why,...}
  candFilter: {},       // 候选队列「筛选」条件（空对象=不筛）；后端对全量候选生效，可与搜索叠加
  candFacets: null,     // 筛选项：分类 / 来源群（随 /api/candidates 返回）
  qItems: [],           // 隔离区完整列表（筛选前）
  qDescBase: "",        // 隔离区说明底稿（筛选时在后面追加计数）
  qFilter: {},          // 隔离区「筛选」条件（本地过滤）
  bench: null,          // 模型准确性测试页数据（/api/bench）
  benchEngine: "cloud", // 跑测引擎：cloud / local / both / multi（多模型对比，只看存档不跑测）
  benchMultiSel: null,  // 多模型对比勾选的存档 key 数组；null = 全选
  benchOnlyFailed: false, // 只重跑上次没达标的
  benchSig: "",         // 上次渲染签名（轮询时数据没变不重画）
  benchTimer: 0,        // 跑测进行中的轮询定时器
};

/* ------------------------------------------------------------------ 工具 */
const $ = (id) => document.getElementById(id);
const el = (tag, cls, html) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (html !== undefined) n.innerHTML = html;
  return n;
};
// 提示词编辑框一律按内容撑高：这几个框里放的是完整段落，固定高度会把它裁成
// 「只看得到一半」——用户当场就问「怎么没显示全」。撑不到视口高度的一半以上，
// 太长的才交给滚动，免得把整页顶到几米长。
function autoGrow(ta, cap) {
  if (!ta) return;
  const limit = cap || Math.round(window.innerHeight * 0.62);
  const prev = ta.style.height;
  ta.style.height = "auto";
  const need = ta.scrollHeight + 2;
  // 页签没激活时元素是隐藏的，scrollHeight 是 0——照这个值写高度会把框压成 2px，
  // 等切到这一页就只剩一条缝。放着不动，切页签重渲染时会重新撑。
  if (need < 24) { ta.style.height = prev; return; }
  ta.style.height = Math.min(need, limit) + "px";
  ta.style.overflowY = need > limit ? "auto" : "hidden";
}

const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const num = (v, d = 1) => (v === null || v === undefined || isNaN(Number(v)) ? "—" : Number(v).toFixed(d));
const fmtInt = (v) => Number(v || 0).toLocaleString("zh-CN");

/* ------------------------------------------------------------------ 统一搜索
   2026-12-23：web 里所有搜索框共用一套逻辑 —— 命中片段 <mark class="sm-hl"> 高亮、
   计数、上一条/下一条按钮（输入框内 Enter = 下一条，Shift+Enter = 上一条）、
   切到哪一条就滚到哪一条并让那条高亮变「当前」。 */
const SM_SKIP = "script,style,textarea,noscript,select,option,.sm-nohl";
function smClear(root) {
  if (!root) return;
  const ms = root.querySelectorAll("mark.sm-hl");
  if (!ms.length) return;
  ms.forEach((m) => {
    const p = m.parentNode;
    if (p) p.replaceChild(document.createTextNode(m.textContent), m);
  });
  if (root.normalize) root.normalize();
}
function smMark(root, q, skipSel) {
  const out = [];
  if (!root || !q) return out;
  const ql = String(q).toLowerCase();
  if (!ql) return out;
  const skip = skipSel || SM_SKIP;
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode(n) {
      const v = n.nodeValue;
      if (!v || v.length < ql.length || v.toLowerCase().indexOf(ql) < 0) return NodeFilter.FILTER_REJECT;
      const p = n.parentNode;
      if (!p || p.nodeType !== 1) return NodeFilter.FILTER_REJECT;
      if (p.closest && p.closest(skip)) return NodeFilter.FILTER_REJECT;
      return NodeFilter.FILTER_ACCEPT;
    },
  });
  const nodes = [];
  while (walker.nextNode()) nodes.push(walker.currentNode);
  nodes.forEach((node) => {
    const s = node.nodeValue, low = s.toLowerCase();
    let idx = low.indexOf(ql), pos = 0;
    if (idx < 0) return;
    const frag = document.createDocumentFragment();
    while (idx >= 0) {
      if (idx > pos) frag.appendChild(document.createTextNode(s.slice(pos, idx)));
      const m = document.createElement("mark");
      m.className = "sm-hl";
      m.textContent = s.slice(idx, idx + ql.length);
      frag.appendChild(m);
      out.push(m);
      pos = idx + ql.length;
      idx = low.indexOf(ql, pos);
    }
    if (pos < s.length) frag.appendChild(document.createTextNode(s.slice(pos)));
    node.parentNode.replaceChild(frag, node);
  });
  return out;
}
/* 通用滚动：把 mark 滚到所在滚动容器的中间；顺带把折叠的说明/折叠块展开 */
function smReveal(m) {
  if (!m) return;
  let p = m.parentElement;
  while (p && p !== document.body) {
    if (p.classList && p.classList.contains("note-fold") && !p.classList.contains("open")) {
      p.classList.add("open");
      const b = p.querySelector(".note-toggle");
      if (b) b.textContent = "收起 ▴";
      if (typeof notesOpenSync === "function") notesOpenSync();
    }
    if (p.classList && p.classList.contains("cand")) {
      const pre = m.closest(".cand-orig");
      if (pre && pre.hidden) {
        pre.hidden = false;
        const ob = p.querySelector(".cand-orig-btn");
        if (ob) ob.textContent = "收起原文";
      }
    }
    p = p.parentElement;
  }
  const r = m.getBoundingClientRect();
  // 先在最近的内层滚动容器里居中（日志 / 候选 / 弹窗 / 使用说明正文 / 参数栏）
  const sc = m.closest(".log, .cands, .modal-body, .usage-doc, .config-body, .qlist");
  if (sc) {
    const sr = sc.getBoundingClientRect();
    const out = r.top < sr.top + 8 || r.bottom > sr.bottom - 8;
    if (out || sc.classList.contains("log") || sc.classList.contains("cands")) {
      sc.scrollTo({ top: Math.max(0, sc.scrollTop + (r.top - sr.top) - sr.height / 2), behavior: "smooth" });
    }
  }
  if (r.top < 0 || r.bottom > (window.innerHeight || 0)) {
    try { m.scrollIntoView({ block: "center", behavior: "smooth" }); } catch (e) { m.scrollIntoView(); }
  }
}
let notesOpenSync = null;   // 由 renderSections 挂上：展开单条说明后同步顶栏「收起说明」文案
function makeSmNav(opts) {
  const st = { marks: [], cur: -1, active: false };
  const sync = () => {
    const n = st.marks.length;
    if (opts.cnt) opts.cnt.textContent = !st.active ? "" : (n ? (st.cur >= 0 ? `${st.cur + 1}/${n}` : `${n} 个`) : "0 个");
    if (opts.prev) opts.prev.disabled = !st.active || !n;
    if (opts.next) opts.next.disabled = !st.active || !n;
    if (opts.root) opts.root.classList.toggle("on", !!st.active);
  };
  const go = (dir) => {
    const n = st.marks.length;
    if (!n) return;
    let idx;
    if (dir > 0) idx = st.cur < 0 ? 0 : (st.cur + 1) % n;
    else idx = st.cur < 0 ? n - 1 : (st.cur - 1 + n) % n;
    st.cur = idx;
    st.marks.forEach((m, i) => m.classList.toggle("cur", i === idx));
    const m = st.marks[idx];
    if (m) { if (opts.onJump) opts.onJump(m, idx); else smReveal(m); }
    sync();
  };
  st.set = (marks, active) => {
    st.marks = marks || [];
    st.cur = -1;
    st.active = active !== false && st.marks.length > 0;
    sync();
  };
  st.clear = () => st.set([], false);
  st.next = () => go(1);
  st.prev = () => go(-1);
  st.sync = sync;
  if (opts.prev) opts.prev.onclick = (e) => { e.preventDefault(); st.prev(); };
  if (opts.next) opts.next.onclick = (e) => { e.preventDefault(); st.next(); };
  sync();
  return st;
}
/* 给输入框绑 Enter / Shift+Enter（不覆盖原有的 onkeydown，用 addEventListener） */
function smBindKeys(inp, nav) {
  if (!inp || !nav) return;
  inp.addEventListener("keydown", (e) => {
    if (e.key !== "Enter") return;
    if (!nav.active) return;
    e.preventDefault();
    if (e.shiftKey) nav.prev(); else nav.next();
  });
}
/* 动态创建的搜索框（体检 / 使用说明）需要自己带一个 nav 行 */
function smNavEl(extraCls) {
  const root = el("span", "snav" + (extraCls ? " " + extraCls : ""));
  const cnt = el("span", "scnt");
  const prev = el("button", "sbtn", "‹"); prev.type = "button"; prev.title = "上一条（Shift+回车）";
  const next = el("button", "sbtn", "›"); next.type = "button"; next.title = "下一条（回车）";
  root.appendChild(cnt); root.appendChild(prev); root.appendChild(next);
  return { root, cnt, prev, next };
}

function toast(msg, kind = "", detail = "", ms = 3600) {
  const t = el("div", "toast " + kind, esc(msg) + (detail ? `<small>${esc(detail)}</small>` : ""));
  $("toast").appendChild(t);
  setTimeout(() => {
    t.style.transition = "opacity .25s, transform .25s";
    t.style.opacity = "0";
    t.style.transform = "translateX(10px)";
    setTimeout(() => t.remove(), 260);
  }, ms);
}

async function api(path, opt) {
  const r = await fetch(path, Object.assign({ headers: { "Content-Type": "application/json" } }, opt || {}));
  const txt = await r.text();
  let data = {};
  try { data = JSON.parse(txt); } catch (e) { data = { error: txt.slice(0, 200) }; }
  if (!r.ok) { const err = new Error(data.error || `HTTP ${r.status}`); err.data = data; throw err; }
  return data;
}

/* ------------------------------------------------------------------ 启动 */
const NO_LIVE = new URLSearchParams(location.search).get("nolive") === "1";

async function boot() {
  // 一打开就先报到：刷新时旧页面刚发完 bye，服务端只留 3 秒宽限，
  // 新页面必须在拉 /api/bootstrap 之前就把心跳发出去，不能等整页初始化完。
  heartbeatOnce();
  try {
    const b = await api("/api/bootstrap");
    S.schema = b.schema;
    S.conflicts = b.conflicts || [];
    S.tokenGroups = b.token_groups || [];
    S.auditGroups = b.audit_groups || [];
    S.targetPolicies = b.target_policies || {};
    S.tpErrors = b.target_policy_errors || [];
    S.strat = b.strategies || null;
    stratBoot();
    S.cfg = b.config || {};
    S.cfgHash = b.cfg_hash || "";
    S.cats = b.categories || {};
    S.savedCfg = JSON.parse(JSON.stringify(S.cfg));
    S.savedCats = JSON.parse(JSON.stringify(S.cats));
    S.catOrder = b.schema.category_order || [];
    S.catMeta = b.schema.category_meta || {};
    S.status = b.status || {};
    S.metrics = b.metrics || {};
    S.disclaimer = b.disclaimer || "";
    S.needAgree = !(b.legal && b.legal.accepted && b.legal.disclaimer_version >= b.disclaimer_version);
    $("ver").textContent = "v" + (b.status.version || "3.0");
    renderPills();
    initSplitter();
    renderSections();
    renderCats();
    refreshStrategyConflicts();
    $("field-count").textContent = `${countFields()} 项参数`;
    await refreshStats();
    loadCands(true);
    renderBanner();
    if (!NO_LIVE) connect();
    // 保活计时器：动一下就重置，闲置超时由 _armIdle 自己断 SSE
    ["mousemove", "keydown", "click", "wheel", "touchstart"].forEach((ev) =>
      window.addEventListener(ev, _wake, { passive: true }));
    _armIdle();
    // ?tab=models 这种直链：方便截图、也方便把某个页签单独发给别人看
    const wantTab = new URLSearchParams(location.search).get("tab");
    // ?open=ad,explicit 直接展开某几张表 / 某几条必拦规则：截图和「把这个词表发给别人看」用。
    const _open = new URLSearchParams(location.search).get("open");
    if (_open) {
      _open.split(",").map((x) => x.trim()).filter(Boolean).forEach((k) => {
        LEX.hardOpen.add(k);
        LEX.open.add(k);
      });
    }
    if (wantTab && wantTab !== "log") switchTabTo(wantTab);
    else openModelsTab(false);   // 预热一下模型库，切页时不用再等
    if (S.needAgree) showDisclaimer(true);
    else {
      maybeWarnCloudOnly();
      // 第 5 条：免责声明确认过之后 → 还没做过配置引导就弹 4 步向导；
      // 做过了才退回老的「缺项小提醒」。?onboard=1 / ?guide=1 是预览用。
      const _ob = new URLSearchParams(location.search).get("onboard") === "1";
      const _gd = new URLSearchParams(location.search).get("guide") === "1";
      setTimeout(async () => {
        await loadOnboard();
        if (_gd || (S.onboard && !S.onboard.done)) showGuide();
        else maybeOnboard(_ob);
      }, 900);
    }
    // 5 秒一次：以前 12 秒，引擎那边自己把条目挪走（隔离、过期、投放）时，
    // 面板要等十来秒才变，「候选队列清空了这里还是 3 条」就是这么来的。
    setInterval(refreshStats, 5000);
    setInterval(tickPhase, 1000);
    startHeartbeat();
  } catch (e) {
    $("sections").innerHTML = `<div class="empty-c">读取配置失败：${esc(e.message)}<br><br>请确认引擎已启动（面板与引擎同进程）。</div>`;
    toast("面板加载失败", "err", e.message, 8000);
  }
}

function countFields() {
  // 只数左栏看得见的；hidden 的（词库那 29 项）在右边「词库与提示词」页编辑
  return (S.schema?.sections || []).filter((s) => !s.hidden)
    .reduce((n, s) => n + s.fields.length, 0);
}

/* ------------------------------------------------------------------ 页面存活心跳
   目标：**关掉页面 = 收工**，但「切去干别的、页面还开着」绝不能被当成关闭。

   以前的坑：只按「45 秒没收到心跳」判死。后台标签页的 setInterval 会被浏览器
   节流到每分钟一次，人去看个视频/写个文档，回来发现搬史已经自己停了。

   现在改成三层：
   ① 每个标签页有自己的 id，每 10 秒报一次到，带上「前台/后台」。
      心跳超时只清服务端的标签页记录，**不再据此停引擎**（2026-12-23 掉线修复：
      Edge 的睡眠标签页/内存节省会把页面冻结卸载，JS 停掉、心跳自然断，但人并没关页面）。
   ② 只有真正关标签页/关浏览器时，beforeunload 才用 sendBeacon 发 bye，服务端摘掉
      这个标签页；只剩 0 个标签页才退出。pagehide 不发 bye（睡眠/冻结/进 bfcache 也会
      触发 pagehide，发 bye 就会误杀）；刷新时新页面一打开就立刻报到，3 秒宽限够用。
   ③ sendBeacon 优先：页面正在卸载时 fetch 会被浏览器掐掉，beacon 专为此设计。 */
const HEARTBEAT = {
  timer: 0,
  interval: 10000,
  on: true,
  closed: false,   // 本页已经发过 bye（正在关闭）：之后不再发任何心跳，避免竞态把已摘掉的标签页又注册回来
  id: "t" + Math.random().toString(36).slice(2, 10) + Date.now().toString(36),
};

function heartbeatBody(extra) {
  return new Blob([JSON.stringify(Object.assign({
    id: HEARTBEAT.id,
    hidden: document.visibilityState === "hidden",
  }, extra || {}))], { type: "application/json" });
}

function heartbeatOnce(extra) {
  if (!HEARTBEAT.on || HEARTBEAT.closed) return;
  if (extra && extra.bye) {
    // 关闭告别只有一次：先锁死本页心跳，再发 bye。
    // 多标签页时只摘掉自己这个 id；服务端等全部页面都告别才收工。
    HEARTBEAT.closed = true;
    stopHeartbeat();
  }
  try {
    if (navigator.sendBeacon) {
      navigator.sendBeacon("/api/heartbeat", heartbeatBody(extra));
      return;
    }
    fetch("/api/heartbeat", {
      method: "POST",
      keepalive: true,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(Object.assign({
        id: HEARTBEAT.id,
        hidden: document.visibilityState === "hidden",
      }, extra || {})),
    }).catch(() => {});
  } catch (e) {
    /* 心跳发不出去不该影响页面：顶多服务端晚点才收工 */
  }
}

function startHeartbeat() {
  stopHeartbeat();
  heartbeatOnce();
  HEARTBEAT.timer = setInterval(() => heartbeatOnce(), HEARTBEAT.interval);
}

function stopHeartbeat() {
  if (HEARTBEAT.timer) clearInterval(HEARTBEAT.timer);
  HEARTBEAT.timer = 0;
}

/* ------------------------------------------------------------------ 顶栏状态 */
function renderPills() {
  const st = S.status || {};
  const eng = st.engine || {};
  const wsOk = !!eng.ws;
  const apiOk = !!eng.api_key;
  const lm = st.local_model || {};
  const ocr = st.ocr || {};
  const ph = st.phase || {};

  const panelOnly = (eng.mode || "") === "panel-only";
  setPill("pill-ws", wsOk ? "ok" : (panelOnly ? "" : "bad"),
    wsOk ? `协议端 ${eng.ws_name || "已连接"}`
      : (panelOnly ? "仅面板模式（没连协议端）" : "协议端未连接"));
  const cloud = st.cloud || {};
  setPill("pill-api", apiOk ? "ok" : "warn",
    apiOk ? `云端 ${shortModel(cloud.text_model) || "已配置"}` : "云端 未配置（纯本地）");
  // 服务在、但试跑没答上来 ≠ 离线：那是「模型正忙/刚被挤出显存」，
  // 下一条还会继续试本地。当成离线会让用户以为本地彻底不干活了。
  const lmBusy = lm.ok && lm.warm === false;
  const lmOff = String(lm.error || "").includes("卸载");
  setScrollPill("pill-local", !lm.ok ? "warn" : (lmBusy ? "warn" : "ok"),
    !lm.ok ? (lmOff ? "本地 VLM已卸载" : "本地 VLM离线")
      : `本地 VLM ${modelName(lm.text_model || lm.model)}${lmBusy ? "（未答话）" : ""}`);
  if ($("pill-local")) {
    $("pill-local").title = lm.ok
      ? `本地视觉语言模型（Ollama/LM Studio）：${lm.note || (lmBusy ? "服务在线，试跑没答上来（模型可能正忙）" : "服务在线")}。`
        + "同一个模型自动兼任裁判（初分/分类）、安全预筛与图文兜底"
      : `本地视觉语言模型没连上：${lm.error || "没启动"}。本地鉴图（风格/人形/器官检测）可能照常在跑`;
  }
  setPill("pill-ocr", (ocr.usable || []).length ? "ok" : "bad",
    (ocr.usable || []).length ? `OCR ${ocr.loaded || ocr.usable[0]}` : "OCR 未安装");

  const pill = $("pill-phase");
  pill.className = "pill phase" + (ph.phase === "offpeak" ? " valley" : "");
  pill.innerHTML = `<i class="dot"></i>${esc(ph.label || "峰谷")}`;
  pill.title = ph.enabled ? `谷时 ${ph.start}–${ph.end}，${ph.next_change} 切换` : "峰谷调度已关闭";

  // 链路卡
  $("s-ws").textContent = wsOk ? `${eng.ws_name || "OK"} · ${eng.groups ?? 0} 个源群` : "未连接（后台重连中）";
  $("s-ws-b").className = "badge-sm " + (wsOk ? "ok" : "bad");
  $("s-ws-b").textContent = wsOk ? "在线" : "离线";

  // 本地 VLM：单模型兼任裁判 / 安全预筛 / 图文兜底，不再分角色展示
  // 只显示模型文件名，不显示目录（完整路径太长会把链路卡撑爆）
  const lmNameRaw = lm.ok ? (lm.text_model || lm.model || "") : (lm.error || "未运行");
  const lmName = lm.ok
    ? String(lmNameRaw).replace(/\\/g, "/").split("/").filter(Boolean).pop() || lmNameRaw
    : lmNameRaw;
  // 状态行显示 完整模型文件名 + 耗时，换行后与值列首字对齐。
  $("s-lm").textContent = lm.ok
    ? `${lmName}${lm.latency_ms ? " · " + lm.latency_ms + "ms" : ""}`
    : lmName;
  if ($("s-lm")) {
    $("s-lm").title = lm.ok
      ? `本地唯一模型：${lmName}（自动兼任 裁判 / 安全预筛 / 图文兜底）`
      : (lm.error || "本地 VLM 未连上");
  }
  $("s-lm-b").className = "badge-sm " + (lm.ok ? "ok" : "warn");
  $("s-lm-b").textContent = lm.ok ? "可用" : "降级";

  // 本地鉴图官：风格 + 人形检测 + 器官检测。它和对话模型是两套东西，
  // 常年「VLM 离线、鉴图在跑」，所以必须分开显示。
  const vt = st.vision || {};
  const vtOrgan = !!(vt.organ && vt.organ.enabled);
  const vtPerson = !!(vt.person && vt.person.enabled !== false && vt.person.exists);
  const vtOn = !!vt.enabled && (vt.style || vtPerson || vtOrgan);
  const vtParts = [
    vt.style ? "风格" : "", vtPerson ? "人形检测" : "", vtOrgan ? "器官检测" : "",
  ].filter(Boolean);
  if ($("s-vt")) {
    $("s-vt").textContent = vtOn
      ? (vtParts.join("+") || "待命") + (vt.worker && vt.worker.rss_mb ? ` · ${Math.round(vt.worker.rss_mb)}MB` : "")
      : (vt.enabled ? "模型没配全" : "已关闭");
  }
  if ($("s-vt-b")) {
    $("s-vt-b").className = "badge-sm " + (vtOn ? "ok" : "warn");
    $("s-vt-b").textContent = vtOn ? (vt.worker && vt.worker.pid ? "在跑" : "待命") : "降级";
  }

  const ocrName = (ocr.usable || []).length ? (ocr.loaded || ocr.usable[0]) : (ocr.error || "未安装");
  $("s-ocr").textContent = ocrName;
  $("s-ocr-b").className = "badge-sm " + ((ocr.usable || []).length ? "ok" : "bad");
  $("s-ocr-b").textContent = (ocr.usable || []).length ? "可用" : "缺失";

  // 云端模型：文本终审（DeepSeek）+ 看图兜底链。st.cloud 每 5 秒随 /api/stats 来，
  // 池子改了（增删行 / 换模型）下一次刷新就跟着变，不用重启。
  const prim = cloud.primary || {};
  const txtOk = !!cloud.text_key;
  if ($("s-cloud-txt")) {
    // 2026-12-23 第 11 条：云端文本 + 看图兜底合并成「云端模型」一行，
    // 内容按 QQ /状态 的口径：已配置 · 模型名 ＋ API 池备用情况。
    const _items = cloud.items || [];
    const _alive = _items.filter(it => it.ok === true).length;
    const _dead = _items.filter(it => it.ok === false).length;
    let _poolTxt = "";
    if (_items.length) {
      _poolTxt = _alive ? ` · 池${_items.length}条备用（可用）`
        : (_dead === _items.length ? ` · 池${_items.length}条（全部不可用）` : ` · 池${_items.length}条（未探活）`);
    }
    $("s-cloud-txt").textContent = txtOk
      ? `已配置 · ${shortModel(cloud.text_model) || "—"}${_poolTxt}`
      : "未配 key（纯本地）";
    $("s-cloud-txt").title = txtOk
      ? `文本终审 / 看图兜底：${cloud.text_model || "自动挑"}${_poolTxt}`
      : "云端 API 池里没有可用的 key";
    const b = $("s-cloud-txt-b");
    if (b) {
      b.className = "badge-sm " + (txtOk ? (_alive ? "ok" : "warn") : "warn");
      b.textContent = txtOk ? "已配置" : "纯本地";
    }
  }
  if ($("row-cloud-img")) $("row-cloud-img").style.display = "none";
  if ($("s-cloud-img")) {
    const items = cloud.items || [];
    const alive = items.filter(it => it.ok === true);
    const dead = items.filter(it => it.ok === false);
    let imgTxt, imgKind;
    if (cloud.local_ok) {
      imgTxt = `本地 VLM` + (items.length ? ` + 池${items.length}条备用` : "");
      imgKind = "ok";
    } else if (cloud.pool_enabled && prim.model) {
      // 只报「当前这家」，和上面「云端文本」同一个来源——
      // 以前这里读的是 items 里第一个通的，和文本那行不是同一个来源，
      // 池子一换顺序就显示成两个不同模型。
      imgTxt = `${prim.name || "池"} · ${shortModel(prim.model) || "自动挑"}`;
      imgKind = "ok";
    } else if (cloud.pool_enabled && items.length) {
      imgTxt = `池${items.length}条 · 未探活`;
      imgKind = "warn";
    } else {
      imgTxt = cloud.pool_enabled ? "池是空的" : "仅本地 VLM";
      imgKind = "warn";
    }
    $("s-cloud-img").textContent = imgTxt;
    const b2 = $("s-cloud-img-b");
    if (b2) {
      b2.className = "badge-sm " + imgKind;
      b2.textContent = imgKind === "ok" ? "可用" : "降级";
    }
  }

  const q = eng.queue ?? 0;
  $("s-q").textContent = `${q} 条待打分 · 挂起 ${eng.deferred ?? 0} 条`;
  $("s-q-b").className = "badge-sm " + (q > 30 ? "warn" : "ok");
  $("s-q-b").textContent = q > 30 ? "积压" : "通畅";
}

function shortModel(name) {
  if (!name) return "—";
  // 先去目录只留文件名（完整路径会把链路卡/状态行撑爆），再去扩展名与量化后缀
  const base = String(name).replace(/\\/g, "/").split("/").filter(Boolean).pop() || String(name);
  return base.replace(/\.gguf$/i, "").replace(/-Q\d.*$/i, "").slice(0, 26);
}

// 模型全称：去掉目录只留文件名（用户要求不带详细目录），文件名本身不截不削
function modelName(name) {
  if (!name) return "—";
  return String(name).replace(/\\/g, "/").split("/").filter(Boolean).pop() || String(name);
}

function setPill(id, kind, text) {
  const p = $(id);
  if (!p) return;
  p.className = "pill " + kind;
  p.innerHTML = `<i class="dot"></i>${esc(text)}`;
}

// 固定宽度的胶囊：模型全称太长时横向滚动（跑马灯），不把后面的峰谷/按钮挤没
function setScrollPill(id, kind, text) {
  const p = $(id);
  if (!p) return;
  p.className = "pill scrollable " + kind;
  p.innerHTML = `<i class="dot"></i><span class="pill-clip"><span class="pill-run">${esc(text)}</span></span>`;
  const clip = p.querySelector(".pill-clip");
  const run = p.querySelector(".pill-run");
  p.classList.remove("scrolling");
  if (run && clip && run.scrollWidth > clip.clientWidth + 1) {
    const gap = "\u00a0\u00a0\u00a0\u00a0";
    run.innerHTML = `${esc(text)}${gap}${esc(text)}${gap}`;
    p.classList.add("scrolling");
  }
}

function tickPhase() {
  const ph = S.status?.phase;
  if (!ph || !ph.enabled) return;
  const left = Math.max(0, (ph.next_change_in || 0) - 1);
  ph.next_change_in = left;
  if (left <= 0) { refreshStats(); return; }
  const h = Math.floor(left / 3600), m = Math.floor((left % 3600) / 60), s = left % 60;
  const txt = h > 0 ? `${h}h${String(m).padStart(2, "0")}m` : `${m}:${String(s).padStart(2, "0")}`;
  const pill = $("pill-phase");
  if (pill) pill.innerHTML = `<i class="dot"></i>${esc(ph.label)} <b>${txt}</b>`;
}

/* ------------------------------------------------------------------ 左栏宽度 */
// 424 太窄：参数名 + 输入框 + 说明挤一行，说明常折三行。默认 480，可拖 380–620。
function initSplitter() {
  const sp = $("splitter");
  const root = document.documentElement;
  if (!sp) return;
  const MIN = 380, MAX = 620, MIN_STAGE = 520;
  // want 是「用户想要的宽度」，clamp 只在渲染时做。
  // 小窗口里被压到 380 时不能把这个值存下来，否则窗口放大后还是窄的。
  let want = parseInt(localStorage.getItem("sc.leftW") || "0", 10) || 480;

  const clampW = (px) => {
    const room = window.innerWidth - MIN_STAGE - 24 - 12;
    return Math.max(MIN, Math.min(Math.min(MAX, room), Math.round(px)));
  };
  const apply = () => root.style.setProperty("--left-w", clampW(want) + "px");
  const cur = () => parseInt(getComputedStyle(root).getPropertyValue("--left-w"), 10) || 480;

  apply();

  let dragging = false, startX = 0, startW = 0;
  sp.addEventListener("mousedown", (e) => {
    dragging = true; startX = e.clientX; startW = cur();
    sp.classList.add("on");
    document.body.classList.add("resizing");
    e.preventDefault();
  });
  window.addEventListener("mousemove", (e) => {
    if (!dragging) return;
    want = startW + e.clientX - startX;
    apply();
  });
  window.addEventListener("mouseup", () => {
    if (!dragging) return;
    dragging = false;
    want = clampW(want);
    localStorage.setItem("sc.leftW", String(want));
    sp.classList.remove("on");
    document.body.classList.remove("resizing");
  });
  // 双击复位：拖歪了不用清缓存
  sp.addEventListener("dblclick", () => {
    want = 480;
    localStorage.removeItem("sc.leftW");
    apply();
  });
  window.addEventListener("resize", apply);
}

/* ------------------------------------------------------------------ 参数渲染 */
// 折叠状态存在本地：各人习惯不同，换机器不该同步
const CLOSED_KEY = "sc.closedSections";
// 默认全部收起：一屏 19 段、150+ 项糊在脸上没人看得下去，先给目录，点哪段开哪段。
// （旧版是「默认展开 6 段」，改用目录式之后那条规则已废，别再照老清单去改。）

function closedSet() {
  const raw = localStorage.getItem(CLOSED_KEY);
  if (raw === null) {
    // 首次打开：schema 里每一段 + 分类表都收起
    const ids = (S.schema?.sections || []).filter((s) => !s.hidden).map((s) => s.id);
    return new Set([...ids, "categories"]);
  }
  try {
    return new Set(JSON.parse(raw) || []);
  } catch (e) {
    return new Set();
  }
}

function persistClosed(id, isClosed) {
  const s = closedSet();
  if (isClosed) s.add(id); else s.delete(id);
  localStorage.setItem(CLOSED_KEY, JSON.stringify([...s]));
}

/* 一键收起 / 展开：19 段逐个点太累。只改折叠状态，不动任何参数值。 */
function foldAllSections(closed) {
  const ids = [];
  document.querySelectorAll("#sections .section").forEach((sec) => {
    const id = sec.dataset.sec;
    if (!id) return;
    ids.push(id);
    if (!closed && typeof sec._fillFields === "function") sec._fillFields();
    sec.classList.toggle("closed", closed);
    const head = sec.querySelector(".section-head");
    if (head) head.title = closed ? "单击展开" : "单击收起";
  });
  // 空数组 = 全部展开：closedSet() 见数组为空就是「没有收起的」
  localStorage.setItem(CLOSED_KEY, JSON.stringify(closed ? ids : []));
  syncFoldButtons();
  toast(closed ? "已全部收起" : "已全部展开", "ok",
        closed ? "只留分节标题，点哪段开哪段" : "所有分节都摊开了，滚动会变长", 2600);
}

/* 2026-12-23：顶部「全部收起 / 全部展开」合并成一个切换按钮，旁边再加一个「说明」总开关。
   按钮文案永远显示「点下去会做什么」：全收起时显示「全部展开」，否则显示「全部收起」。 */
function syncFoldButtons() {
  const secs = [...document.querySelectorAll("#sections .section")];
  const b1 = $("btn-fold-all");
  if (b1 && secs.length) {
    const allClosed = secs.every((s) => s.classList.contains("closed"));
    b1.textContent = allClosed ? "全部展开" : "全部收起";
    b1.title = allClosed ? "展开所有分节" : "收起所有分节，只留分节标题";
  }
  const b2 = $("btn-fold-notes");
  if (b2) {
    b2.textContent = S.notesOpen ? "收起全部说明" : "展开全部说明";
    b2.title = S.notesOpen ? "把所有参数说明收回到两行" : "把所有参数说明展开看全文";
  }
}

function foldAllNotes(open) {
  S.notesOpen = !!open;
  document.querySelectorAll("#sections .note-fold").forEach((box) => {
    box.classList.toggle("open", S.notesOpen);
    const b = box.querySelector(".note-toggle");
    if (b) b.textContent = S.notesOpen ? "收起 ▴" : "展开说明 ▾";
  });
  syncFoldButtons();
  toast(S.notesOpen ? "已展开全部说明" : "已收起全部说明", "ok",
        S.notesOpen ? "已渲染的说明都摊开了；收起分节里的说明展开分节后也是展开的"
                    : "长说明回到两行，点各条下方的「展开说明」可单独看", 2800);
}

// 长说明默认折叠成两行，点「展开说明」再看全文；短说明直出
function foldNote(cls, html, plain, limit) {
  const txt = String(plain || "").replace(/\s+/g, "");
  const lines = String(plain || "").split("\n").length;
  const lim = limit || 110;
  if (txt.length <= lim && lines <= 2) return el("div", cls, html);
  const box = el("div", cls + " note-fold");
  box.appendChild(el("div", "note-body", html));
  const btn = el("button", "note-toggle", "展开说明 ▾");
  btn.type = "button";
  const apply = (open) => {
    box.classList.toggle("open", !!open);
    btn.textContent = open ? "收起 ▴" : "展开说明 ▾";
  };
  btn.onclick = (e) => {
    e.preventDefault(); e.stopPropagation();
    apply(!box.classList.contains("open"));
  };
  box.appendChild(btn);
  if (S.notesOpen) apply(true);
  return box;
}

function renderSections() {
  const host = $("sections");
  host.innerHTML = "";
  const chips = $("navchips");
  chips.innerHTML = "";
  const closed = closedSet();
  // hidden 的分节不在左栏出现（词库/提示词挪到右边独立页了）
  const sections = (S.schema.sections || []).filter((s) => !s.hidden);

  sections.forEach((sec, i) => {
    const wrap = el("div", "section");
    wrap.dataset.sec = sec.id;
    if (closed.has(sec.id)) wrap.classList.add("closed");
    const head = el("div", "section-head");
    head.innerHTML = `<span class="caret">▾</span><h3>${esc(sec.title)}</h3><span class="badge">${sec.fields.length}</span>`;
    // 收起状态下整行给一句提示：不然新用户以为这几行是死的
    const syncTip = () => {
      head.title = wrap.classList.contains("closed") ? "单击展开" : "单击收起";
    };
    syncTip();
    // 需求 14（2026-12-22）：分节默认收起时**不建字段 DOM**（350+ 项全量渲染是打开面板卡顿的主因）；
    // 点开哪段才现场渲染哪段，已渲染的加 data-filled 防重复。
    const fields = el("div", "fields");
    const fillFields = () => {
      if (fields.dataset.filled === "1") return;
      fields.dataset.filled = "1";
      // 合并后的段里还有小组（比如「日常截图」分界面/影视）：插一行小标题，
      // 用户才知道哪几个参数是一伙的，改的时候不用来回找。
      // 一组里如果全是「卡片在管、左栏不露脸」的隐藏字段，就别留一个空的小组标题：
      // 「必拦规则」那 4 项都是隐藏项，标题下面空白一片，看着像页面坏了。
      const visGroup = new Set(
        sec.fields.filter((f) => !f.hidden && f.group).map((f) => f.group));
      let curGroup = null;
      sec.fields.forEach((f) => {
        // target_policy 不再渲染成原始 YAML 文本框：直接在原位置放可视化策略卡片
        if (f.path === "target_policy") {
          fields.appendChild(targetPolicyCard());
          return;
        }
        // 第 15 条：「可进审核群」审核通知模式卡片（代替 review.default_mode / review.modes.* 的平铺字段）
        if (f.path === "review.default_mode") {
          fields.appendChild(reviewModesCard());
          return;
        }
        if (String(f.path || "").indexOf("review.modes.") === 0) return;
        if (f.group && f.group !== curGroup && visGroup.has(f.group)) {
          fields.appendChild(el("div", "group-title", esc(f.group)));
          // 2026-12-28：分组级说明（如「链接审查」），可折叠/展开，受全局「展开/收起全部说明」控制
          const _gd = (sec.group_descs || {})[f.group];
          if (_gd) fields.appendChild(foldNote("group-desc", esc(_gd).replace(/\n/g, "<br>"), _gd, 150));
        }
        curGroup = f.group || null;
        fields.appendChild(renderField(f));
      });
      // 2026-12-23：探活卡跟着「云端模型」分节走，收进这个分节的 fields 里：
      // 分节收起时它一起折叠，不再单独占着左栏。放在字段后面、仍归这个分节管。
      if (sec.id === "model") fields.appendChild(cloudProbeCard());
      if (typeof syncBatchDim === "function") syncBatchDim(wrap);
    };
    wrap._fillFields = fillFields;
    head.onclick = () => {
      const opening = wrap.classList.contains("closed");
      wrap.classList.toggle("closed");
      if (opening) fillFields();
      persistClosed(sec.id, wrap.classList.contains("closed"));
      syncTip();
      syncFoldButtons();
    };
    wrap.appendChild(head);
    if (sec.desc) wrap.appendChild(foldNote("section-desc", esc(sec.desc).replace(/\n/g, "<br>"), sec.desc, 140));
    if (!closed.has(sec.id)) fillFields();
    wrap.appendChild(fields);
    host.appendChild(wrap);
    // 云端模型这一段：探活卡由 fillFields 追加在 fields 末尾，随分节一起收起
    if (sec.id === "rhythm") syncBatchDim(wrap);

    // 顶栏目录用短标题：括号里那句是解释，放进 chip 只会把整行撑爆
    const chip = el("button", "chip", esc(String(sec.title).split("（")[0]));
    chip.onclick = () => {
      document.querySelectorAll(".chip").forEach((c) => c.classList.remove("active"));
      chip.classList.add("active");
      wrap.classList.remove("closed");
      if (typeof wrap._fillFields === "function") wrap._fillFields();
      persistClosed(wrap.dataset.sec, false);
      syncTip();
      syncFoldButtons();
      wrap.scrollIntoView({ behavior: "smooth", block: "start" });
    };
    chips.appendChild(chip);
  });

  // 云端模型的探活卡：填完 key / 地址 / 模型名，点一下就知道哪行通。
  // 结果只读缓存（后端 probe_snapshot），不会因为面板每 5 秒刷新就把额度打光。
  function cloudProbeCard() {
    const box = el("div", "callout");
    box.id = "cloud-probe";
    paintCloudProbe(box);
    return box;
  }

  // 分类表（不是普通字段，单独渲染）
  const wrap = el("div", "section");
  wrap.dataset.sec = "categories";
  if (closed.has("categories")) wrap.classList.add("closed");
  const head = el("div", "section-head");
  head.innerHTML = `<span class="caret">▾</span><h3>分类规则</h3><span class="badge">${Object.keys(S.cats).length}</span>`;
  const syncCatTip = () => {
    head.title = wrap.classList.contains("closed") ? "单击展开" : "单击收起";
  };
  syncCatTip();
  head.onclick = () => {
    wrap.classList.toggle("closed");
    persistClosed("categories", wrap.classList.contains("closed"));
    syncCatTip();
    syncFoldButtons();
  };
  wrap.appendChild(head);
  wrap.appendChild(el("div", "section-desc",
    "一条内容只有一个分，是它作为整体的质量；分类只决定名头和门槛，各分类的分之间不互相比较。"
    + "类内比分、类间比「谁等得更久」，权重就是轮转频率。门槛只能比「及格线」更严（留空 = 跟及格线一致）。"));
  const box = el("div", "fields");
  box.id = "cat-host";
  wrap.appendChild(box);
  host.appendChild(wrap);

  const chip = el("button", "chip", "分类");
  chip.onclick = () => {
    document.querySelectorAll(".chip").forEach((c) => c.classList.remove("active"));
    chip.classList.add("active");
    wrap.classList.remove("closed");
    persistClosed("categories", false);
    syncFoldButtons();
    wrap.scrollIntoView({ behavior: "smooth", block: "start" });
  };
  chips.appendChild(chip);
  if (!closed.has("categories")) renderCats();
  syncFoldButtons();
}

function paintCloudProbe(box) {
  if (!box) return;
  const cloud = (S.stats || {}).cloud || {};
  const rows = cloud.rows || [];
  const items = cloud.items || [];
  const on = !!S.cfg["vlm_api.enabled"];
  const good = rows.filter((r) => r.ok).length;
  const head = !on ? "总开关关着（填了也不会调用）"
    : (rows.length ? `${good}/${rows.length} 行通`
                   : (items.length ? `${items.length} 行未探活` : "一行都没填"));
  const list = (rows.length ? rows : items.map((it) => ({ name: it.name, model: it.model, ok: it.ok })));
  // 2026-12-23：探活卡不再单独折叠，跟着「云端模型」分节一起收起/展开。
  const listHtml = list.length
    ? `<div style="margin-top:6px">` + list.map((r) => {
        const mark = r.ok === true ? "✓" : (r.ok === false ? "✗" : "·");
        const color = r.ok === true ? "var(--muted)" : (r.ok === false ? "var(--red)" : "var(--muted)");
        const tail = r.ok === false ? `　${esc(r.error || "不通")}`
          : (r.ok === true && r.ms ? `　${r.ms}ms` : "");
        return `<div><span style="color:${color}">${mark}</span> ${esc(r.name || "（没名字）")}`
          + ` <code>${esc(r.model || "自动挑")}</code><span style="color:${color}">${tail}</span></div>`;
      }).join("") + `</div>`
    : "";
  box.classList.remove("probe-collapsed");
  box.innerHTML = `<div class="probe-head"><b>探活</b>　<span class="probe-state">${esc(head)}</span></div>`
    + `<div class="probe-body">` + listHtml
    + `<div class="probe-hint">填好上面「视觉语言 API 池」一行再点：每个地址并发打一遍 /models，404 的补一次最小对话（约几个 token）。</div></div>`;
  const b = mkBtn("探活（3 秒/个）", "primary", async () => {
    b.disabled = true;
    b.textContent = "探活中…";
    try {
      const r = await api("/api/action", { method: "POST", body: JSON.stringify({ action: "vlm_probe" }) });
      toast(r.title || "探活完成", r.ok === false ? "err" : "ok", r.message || "", 7000);
      await refreshStats();
    } catch (e) {
      toast("探活失败", "err", e.message, 7000);
    }
    // 请求期间卡片可能被重画（refreshStats 每 5 秒一次）：按 id 找回当前节点再重画，
    // 别对着已经脱离 DOM 的旧 box 写，否则按钮就永远停在「探活中…」收不起来。
    paintCloudProbe(document.getElementById("cloud-probe") || box);
  });
  b.title = "并发打一遍每个地址的 /models；返回 404 的再补一个最小对话请求，约花几个 token";
  box.querySelector(".probe-body").appendChild(b);
}

/* 定时攒批关着的时候，攒批那几个数暂时不起作用。
   淡掉而不是藏起来：藏了用户会以为配置丢了，回头在别的页面上看到「最多攒多久 180 分钟」又要问。 */
const _BATCH_KEEP = new Set(["publish.scheduled.enabled",
                             "publish.scheduled.windows_text",
                             "publish.scheduled.quiet_text"]);
function syncBatchDim(scope) {
  // 开关刚被点时 S.cfg 可能还没写回，先看 DOM 上的勾选状态
  const box = document.querySelector('[data-path="publish.scheduled.enabled"] input[type="checkbox"]');
  const on = box ? !!box.checked : !!S.cfg["publish.scheduled.enabled"];
  (scope || document).querySelectorAll('[data-path^="publish.scheduled."]').forEach((row) => {
    if (_BATCH_KEEP.has(row.dataset.path)) return;
    row.classList.toggle("is-off", !on);
    row.title = on ? "" : "定时攒批关着：这一项现在不起作用";
  });
}

/* 第 6 条：互斥/依赖参数联动。
   源字段取到 if_in 里的值时，disables 里的目标字段全部置灰不可改，鼠标悬停显示原因；
   每个被置灰的行带一个「恢复可用」按钮，点了把上游开关切回可用状态并恢复目标字段。
   规则由后端 sc_config.FIELD_CONFLICTS 定义，随 /api/bootstrap 的 conflicts 下发。 */
function _conflictHits(path) {
  const out = [];
  const cur = S.cfg || {};
  (S.conflicts || []).forEach((c) => {
    if (!c || !Array.isArray(c.disables) || !c.disables.includes(path)) return;
    if ((c.if_in || []).includes(cur[c.if_path])) out.push(c);
  });
  return out;
}
function _fieldLabel(path) {
  const f = _fieldDef(path);
  return (f && f.label) || "";
}
function _fieldDef(path) {
  const secs = (S.schema && S.schema.sections) || [];
  for (const s of secs) {
    for (const f of (s.fields || [])) {
      if (f.path === path) return f;
    }
  }
  return null;
}
function wakeConflict(c) {
  const wake = c.wake || {};
  const srcName = _fieldLabel(c.if_path) || "相关开关";
  Object.keys(wake).forEach((p) => {
    S.cfg[p] = wake[p];
    S.dirty[p] = wake[p];
    document.querySelectorAll(`.field[data-path="${p}"]`).forEach((row) => {
      const cb = row.querySelector('input[type="checkbox"]');
      if (cb) {
        cb.checked = !!wake[p];
        const st = row.querySelector(".state");
        if (st) st.textContent = wake[p] ? "开" : "关";
      }
      const sel = row.querySelector("select");
      if (sel && typeof wake[p] === "string") sel.value = wake[p];
      const inp = row.querySelector('textarea, input[type="text"], input[type="number"]');
      if (inp && typeof wake[p] === "string") inp.value = wake[p];
    });
  });
  renderSectionsKeepScroll();
  if (typeof applyConflicts === "function") applyConflicts();
  if (typeof toast === "function") {
    toast(`已恢复这一项：顺手把「${srcName}」切回可用状态`, "", "改完记得点保存", 4200);
  }
}
function applyConflicts(scope) {
  const rows = [];
  if (scope && scope.matches && scope.matches(".field[data-path]")) rows.push(scope);
  const root = (scope && scope.querySelectorAll) ? scope : document;
  root.querySelectorAll(".field[data-path]").forEach((r) => { if (!rows.includes(r)) rows.push(r); });
  rows.forEach((row) => {
    const path = row.dataset.path;
    const hits = _conflictHits(path);
    if (!hits.length) {
      row.classList.remove("conflict-off");
      row.removeAttribute("title");
      row.querySelectorAll(".conflict-wake").forEach((b) => b.remove());
      row.querySelectorAll("input,select,textarea,button").forEach((x) => {
        if (!x.classList.contains("conflict-wake")) x.disabled = false;
      });
      return;
    }
    const c = hits[0];
    row.classList.add("conflict-off");
    const _srcName = _fieldLabel(c.if_path) || "前面那一项";
    row.title = "这一项暂时用不了：" + (c.reason || "上游开关关着")
      + `（要先用「${_srcName}」）`;
    row.querySelectorAll("input,select,textarea,button").forEach((x) => {
      if (!x.classList.contains("conflict-wake")) x.disabled = true;
    });
    if (!row.querySelector(".conflict-wake")) {
      const btn = el("button", "conflict-wake", "恢复可用");
      btn.type = "button";
      btn.title = `点一下恢复这一项：会把「${_srcName}」切回可用状态（改完记得保存）`;
      btn.onclick = (e) => { e.preventDefault(); e.stopPropagation(); wakeConflict(c); };
      const top = row.querySelector(".field-top") || row;
      top.appendChild(btn);
    }
    const wk = row.querySelector(".conflict-wake");
    if (wk) wk.onclick = (e) => { e.preventDefault(); e.stopPropagation(); wakeConflict(c); };
  });
}

/* 2026-12-30 第 10 条：参数定位锚点 id（搜索结果项里保存的「锚点 id」；同一参数在多个页面出现时用 data-anchor 复用） */
function paramAnchor(path) {
  return "fld-" + String(path || "").replace(/[^a-zA-Z0-9]+/g, "-").toLowerCase();
}

function renderField(f) {
  const row = el("div", "field");
  row.dataset.path = f.path;
  // 2026-12-30 第 10 条：参数搜索定位锚点（搜索索引里保存的锚点 id 就是它）
  row.dataset.anchor = paramAnchor(f.path);
  // 由面板专门卡片维护的字段不在这里露脸：直接摆一排 channel / minor 代号，
  // 普通用户只会一脸问号。改由「必拦规则」卡片用中文名 + 开关 + 词表来管。
  if (f.hidden) {
    row.classList.add("hide");
    return row;
  }
  const isBool = f.type === "bool";
  if (isBool) row.classList.add("inline");

  const top = el("div", "field-top");
  const label = el("div", "field-label");
  label.innerHTML = esc(f.label) + (f.restart ? ' <span class="restart" title="修改后需要重启引擎">需重启</span>' : "");
  top.appendChild(label);
  const reset = el("button", "reset-btn", "↺ 默认");
  reset.title = "恢复默认值：" + String(f.default);
  reset.onclick = (e) => {
    e.preventDefault();
    setValue(f, f.default, true);
  };
  top.appendChild(reset);

  const main = el("div", "field-main");
  main.appendChild(top);

  const ctl = el("div", "ctl");
  ctl.appendChild(buildControl(f));
  main.appendChild(ctl);

  if (isBool) {
    const sw = buildControl(f);
    ctl.innerHTML = "";
    main.insertBefore(sw, top);
    main.removeChild(top);
    main.appendChild(top);
    top.style.marginTop = "5px";
  }

  if (f.hint) main.appendChild(foldNote("hint", esc(f.hint).replace(/\n/g, "<br>"), f.hint, 110));
  if (f.advice) main.appendChild(foldNote("advice", `<b>建议</b> · ${esc(f.advice).replace(/\n/g, "<br>")}`, f.advice, 90));

  row.appendChild(main);
  if (typeof applyConflicts === "function") applyConflicts(row);
  return row;
}

// 需求 15（2026-12-22）：需要手填的结构化清单改成卡片行编辑（类似目标群策略卡片），
// 不用死记「名称 | 地址 | 模型 | key」这种行格式。适配 vlm_api.items / search.apis。
function _apiLooksKey(s) {
  const t = String(s || "").trim();
  return /^(sk-|tvly-|Bearer\s)/i.test(t) || /^[a-f0-9]{16,}\./i.test(t)
    || (t.length >= 20 && /^[A-Za-z0-9._-]+$/.test(t)
        && !/^(gpt|claude|gemini|glm|deepseek|qwen|moonshot|doubao)/i.test(t));
}
function _apiParseLine(line, hasModel) {
  const raw = String(line || "").trim();
  if (!raw || raw.startsWith("#")) return null;
  let parts = raw.split(/[|｜]/).map((x) => x.trim());
  if (parts.length === 1) {
    const seg = raw.split(/\s+/).filter(Boolean);
    if (seg.length >= 2 && /^https?:\/\//i.test(seg[0])) parts = seg;
  }
  if (!parts.length || !parts[0]) return null;
  let name = "", base = "", model = "", key = "", auth = "";
  if (!hasModel) {
    // 搜索 API：名称 | 地址 | Key[ | 鉴权方式] 或 地址 | Key[ | 鉴权方式]
    if (/^https?:\/\//i.test(parts[0])) {
      base = parts[0];
      key = parts[1] || "";
      auth = parts[2] || "";
    } else {
      name = parts[0] || "";
      base = parts[1] || "";
      key = parts[2] || "";
      auth = parts[3] || "";
    }
    auth = String(auth || "").trim().toLowerCase();
    if (!["bearer", "x-api-key", "x-subscription-token", "zhihu", "none", "auto"].includes(auth)) auth = "";
    return { name, base, model: "", key, auth };
  }
  if (/^https?:\/\//i.test(parts[0])) {
    base = parts[0];
    if (parts.length === 2) {
      if (_apiLooksKey(parts[1])) key = parts[1]; else model = parts[1];
    } else if (parts.length >= 3) { model = parts[1] || ""; key = parts[2] || ""; }
  } else {
    name = parts[0] || ""; base = parts[1] || "";
    model = parts[2] || ""; key = parts[3] || "";
  }
  return { name, base, model, key, auth: "" };
}
function _apiSerializeRow(row, hasModel) {
  const name = String(row.name || "").trim(), base = String(row.base || "").trim();
  const model = hasModel ? String(row.model || "").trim() : "", key = String(row.key || "").trim();
  if (!name && !base && !model && !key) return "";
  if (name) {
    const arr = hasModel ? [name, base, model, key] : [name, base, key];
    while (arr.length > 2 && !arr[arr.length - 1]) arr.pop();
    return arr.join(" | ");
  }
  if (hasModel) {
    if (key) return [base, model, key].join(" | ");
    if (model) return [base, model].join(" | ");
    return base;
  }
  return key ? [base, key].join(" | ") : base;
}
/* ---- 2026-12-27：搜索 API 列表改成「16 家内置服务」卡片编辑 ----
   需求：每行 = 名称（下拉选内置服务）/ 接口地址 / API Key / 鉴权方式；
   选内置服务自动回填 defaultUrl 与 authType；手改地址按 host 自动识别；
   可手动锁定鉴权方式；可上移/下移调优先级；删除/新增行；
   选内置时显示说明；保存时对非 http(s) 地址、requireKey 留空给警告（不阻止保存）。 */
const SEARCH_SVCS = [
  { id: "keenable", name: "Keenable", url: "https://api.keenable.ai/v1/search", auth: "x-api-key", needKey: false,
    desc: "免费主力，10 万次/月/号；支持 X-API-Key 或 Bearer，无 Key 可切换 /v1/search/public + X-Keenable-Title，IP 限流。" },
  { id: "tavily", name: "Tavily", url: "https://api.tavily.com/search", auth: "bearer", needKey: true,
    desc: "AI 友好搜索后端，1000 次/月免费；国内直连较稳，Authorization: Bearer tvly-xxx。" },
  { id: "zhihu_open", name: "知乎开放平台", url: "https://developer.zhihu.com/api/v1/content/zhihu_search", auth: "zhihu", needKey: true,
    desc: "全网/知乎搜索各 5000 次/天；适合经验讨论内容，额外需要 X-Request-Timestamp 时间戳头。" },
  { id: "qianfan_ai_search", name: "百度千帆 AI 搜索", url: "https://qianfan.baidubce.com/v2/ai_search/chat/completions", auth: "bearer", needKey: true,
    desc: "智能搜索生成每日 100 次免费；官方稳定，中文补源。" },
  { id: "exa", name: "Exa", url: "https://api.exa.ai/search", auth: "bearer", needKey: true,
    desc: "每月 $10 额度，偏抓取精检、读全文，适合核验细节；同时支持 x-api-key。" },
  { id: "linkup", name: "Linkup", url: "https://api.linkup.so/v1/search", auth: "bearer", needKey: true,
    desc: "每月自动补满 $20≈4000 次，续杯型免费层，Bearer 鉴权。" },
  { id: "anysearch", name: "AnySearch", url: "https://api.anysearch.com/v1/search", auth: "bearer", needKey: false,
    desc: "1000 次/天/号，英文强；支持 Bearer Key，也支持匿名无 Key 调用。" },
  { id: "brave", name: "Brave Search API", url: "https://api.search.brave.com/res/v1/web/search", auth: "x-subscription-token", needKey: true,
    desc: "每月 $5≈1000 次，独立索引，英文补充；X-Subscription-Token 鉴权，需绑卡。" },
  { id: "you", name: "You.com", url: "https://ydc-index.io/v1/search", auth: "x-api-key", needKey: true,
    desc: "无 Key MCP 免费档 100 次/天；X-API-Key 鉴权。" },
  { id: "volc_doubao_search", name: "火山豆包搜索", url: "https://open.feedcoopapi.com/search_api/web_search", auth: "bearer", needKey: true,
    desc: "500 次/月，适合图搜/网页检索；Bearer 鉴权。" },
  { id: "open_websearch", name: "open-websearch", url: "", auth: "none", needKey: false,
    desc: "自建本地搜索服务，示例参考 http://localhost:3000，地址由用户自行填写，无内置鉴权。" },
  { id: "serper", name: "Serper", url: "https://google.serper.dev/search", auth: "x-api-key", needKey: true,
    desc: "注册送 2500 次一次性额度，应急备选；X-API-Key。" },
  { id: "serpex", name: "Serpex", url: "https://api.serpex.dev/api/search", auth: "bearer", needKey: true,
    desc: "200 credits 一次性额度，小量备用；Bearer 鉴权。" },
  { id: "parallel", name: "Parallel", url: "", auth: "auto", needKey: true,
    desc: "无公开固定搜索端点，地址与鉴权方式以 Parallel 控制台开通信息为准，用户自行填写。" },
  { id: "tencent_wsa", name: "元宝搜索（腾讯云 WSA）", url: "", auth: "auto", needKey: true,
    desc: "无公开独立搜索端点，以腾讯云控制台给到的接口与鉴权规则为准，用户自行填写。" },
  { id: "deepseek", name: "DeepSeek", url: "", auth: "none", needKey: false,
    desc: "无独立公开 Search/Fetch API；联网为模型内置工具，走模型调用计费，不需要单独填搜索地址。" },
];
const SEARCH_AUTH_OPTS = [
  ["auto", "自动识别（按服务/域名）"],
  ["bearer", "Bearer 令牌（Authorization: Bearer）"],
  ["x-api-key", "X-API-Key 请求头"],
  ["x-subscription-token", "X-Subscription-Token 请求头"],
  ["zhihu", "知乎专用（Bearer + 时间戳请求头）"],
  ["none", "不加鉴权头（匿名）"],
];
const _SEARCH_HOSTS = [
  ["api.keenable.ai", "keenable"], ["api.tavily.com", "tavily"], ["developer.zhihu.com", "zhihu_open"],
  ["qianfan.baidubce.com", "qianfan_ai_search"], ["api.exa.ai", "exa"], ["api.linkup.so", "linkup"],
  ["api.anysearch.com", "anysearch"], ["api.search.brave.com", "brave"], ["ydc-index.io", "you"],
  ["open.feedcoopapi.com", "volc_doubao_search"], ["google.serper.dev", "serper"], ["api.serpex.dev", "serpex"],
];
function _searchSvcById(id) { return SEARCH_SVCS.find((s) => s.id === id) || null; }
function _searchSvcByText(txt) {
  const t = String(txt || "").trim().toLowerCase();
  if (!t) return null;
  return SEARCH_SVCS.find((s) => s.id === t || s.name.toLowerCase() === t) || null;
}
function _searchHostOf(url) {
  try { return new URL(String(url || "").trim()).hostname.toLowerCase().replace(/^www\./, ""); }
  catch (e) { return ""; }
}
function _searchSvcByHost(url) {
  const h = _searchHostOf(url);
  if (!h) return null;
  for (const [host, id] of _SEARCH_HOSTS) {
    if (h === host || h.endsWith("." + host) || h.includes(host)) return _searchSvcById(id);
  }
  return null;
}
function _searchAuthLabel(a) {
  const hit = SEARCH_AUTH_OPTS.find((x) => x[0] === a);
  return hit ? hit[1] : a;
}
function _searchEffAuth(r) {
  if (r.lock) return r.auth || "auto";
  const svc = _searchSvcById(r.svc);
  if (svc && svc.auth) return svc.auth;
  const g = _searchSvcByHost(r.base) || _searchSvcByText(r.name);
  return g ? (g.auth || "auto") : "auto";
}
function _searchRowsFromLines(val) {
  const lines = Array.isArray(val) ? val : String(val || "").split(/\n+/);
  const rows = [];
  lines.forEach((ln) => {
    const r = _apiParseLine(ln, false);
    if (!r || !r.base) return;
    const svc = _searchSvcByHost(r.base) || _searchSvcByText(r.name);
    const eff = svc ? (svc.auth || "auto") : "auto";
    let lock = false, auth = eff;
    if (r.auth && r.auth !== "auto") {
      if (r.auth !== eff) { lock = true; auth = r.auth; }
    } else if (r.auth === "auto" && svc) {
      // 显式写的 auto 也让后端自己识别
      lock = false;
    }
    rows.push({
      svc: svc ? svc.id : "", name: r.name || (svc ? svc.name : ""),
      base: r.base, key: r.key || "", auth, lock,
    });
  });
  return rows;
}
function _searchApiSerializeRow(r) {
  const base = String(r.base || "").trim();
  const key = String(r.key || "").trim();
  const svc = _searchSvcById(r.svc);
  const name = String((svc && svc.name) || r.name || "").trim();
  const eff = _searchEffAuth(r);
  const authCol = (r.lock && eff && eff !== "auto") ? eff : "";
  if (!base && !key && !name) return "";
  const arr = name ? [name, base, key] : [base, key];
  if (authCol) arr.push(authCol);
  while (arr.length > 2 && !arr[arr.length - 1]) arr.pop();
  return arr.join(" | ");
}
function _searchApiWarnings(val) {
  const rows = _searchRowsFromLines(val);
  const out = [];
  rows.forEach((r, i) => {
    const svc = _searchSvcById(r.svc);
    const tag = `第 ${i + 1} 行${svc ? "（" + svc.name + "）" : ""}`;
    const u = String(r.base || "").trim();
    if (u && !/^https?:\/\//i.test(u)) out.push(`${tag} 接口地址不是 http(s) 开头，会被后端忽略`);
    if (!u && svc && !svc.url) out.push(`${tag} 没有内置地址，请填控制台给的接口地址`);
    if (svc && svc.needKey && !String(r.key || "").trim()) out.push(`${tag} 需要 API Key，留空会调用失败`);
    if (svc && svc.id === "deepseek") out.push(`${tag} DeepSeek 走「模型内置联网」分支，这里填了也不会用于搜索`);
  });
  return out;
}
// 2026-12-27：每行 API 独立的连通性测试结果（按当前填写的行内容做 key，改了字段自然失效）。
const _searchTestState = new Map();
const _vlmTestState = new Map();
async function _probeApiRow(kind, line, stateMap) {
  if (!String(line || "").trim()) {
    stateMap.set(line, { cls: "err", text: "✗ 这一行还是空的，先填接口地址" });
    return;
  }
  stateMap.set(line, { cls: "loading", text: "⏳ 测试中…" });
  try {
    const r = await api("/api/action", { method: "POST",
      body: JSON.stringify({ action: kind, payload: { line: line } }) });
    if (r && r.ok) {
      stateMap.set(line, { cls: "ok", text: "✓ " + (r.message || "连通正常") });
    } else {
      stateMap.set(line, { cls: "err", text: "✗ " + ((r && (r.error || r.message)) || "不通") });
    }
  } catch (e) {
    stateMap.set(line, { cls: "err", text: "✗ " + (e.message || "测试请求失败") });
  }
}
function searchApiEditor(f, val) {
  const box = el("div", "api-editor search-api");
  const rows = _searchRowsFromLines(val);
  const commit = () => {
    const out = [];
    rows.forEach((r) => { const s = _searchApiSerializeRow(r); if (s) out.push(s); });
    setValue(f, out);
  };
  const draw = () => {
    box.innerHTML = "";
    if (!rows.length) {
      const em = el("div", "api-empty", "还没有搜索 API。点下面「＋ 添加一行」，或直接从下拉里选一家内置服务。");
      box.appendChild(em);
    }
    rows.forEach((r, idx) => {
      const card = el("div", "api-card");
      // —— 第一行：服务下拉 + 上移/下移/删除 ——
      const top = el("div", "api-card-top");
      const sel = el("select", "api-in api-svc");
      const o0 = el("option", "", "自定义 / 其它（按域名自动识别）"); o0.value = ""; sel.appendChild(o0);
      SEARCH_SVCS.forEach((s) => {
        const o = el("option", "", s.name); o.value = s.id; sel.appendChild(o);
      });
      sel.value = r.svc || "";
      sel.title = "选内置搜索服务：自动回填接口地址与鉴权方式；选「自定义」则按域名自动识别";
      sel.onchange = () => {
        r.svc = sel.value;
        const svc = _searchSvcById(r.svc);
        if (svc) {
          r.name = svc.name;
          r.base = svc.url || "";
          r.auth = svc.auth || "auto";
          r.lock = false;
        } else {
          r.name = "";
        }
        commit(); draw();
      };
      top.appendChild(sel);
      const mkMini = (txt, title, disabled, fn) => {
        const b = el("button", "btn xs ghost api-mini", txt);
        b.type = "button"; b.title = title; b.disabled = !!disabled;
        b.onclick = (e) => { e.preventDefault(); fn(); };
        return b;
      };
      const _stNow = _searchTestState.get(_searchApiSerializeRow(r));
      const testBtn = mkMini("测试", "测试这一行的连通性（用当前填写、未保存的值）", !!(_stNow && _stNow.cls === "loading"), () => {
        const line = _searchApiSerializeRow(r);
        _probeApiRow("search_api_probe", line, _searchTestState).then(draw);
        draw();
      });
      top.appendChild(testBtn);
      top.appendChild(mkMini("↑", "上移（提高优先级）", idx === 0, () => {
        if (idx <= 0) return;
        [rows[idx - 1], rows[idx]] = [rows[idx], rows[idx - 1]];
        commit(); draw();
      }));
      top.appendChild(mkMini("↓", "下移（降低优先级）", idx === rows.length - 1, () => {
        if (idx >= rows.length - 1) return;
        [rows[idx + 1], rows[idx]] = [rows[idx], rows[idx + 1]];
        commit(); draw();
      }));
      top.appendChild(mkMini("✕", "删掉这一行", false, () => { rows.splice(idx, 1); commit(); draw(); }));
      card.appendChild(top);

      // —— 自定义名称（仅自定义时显示） ——
      const svc = _searchSvcById(r.svc);
      if (!r.svc) {
        const nm = el("input", "api-in api-name");
        nm.type = "text"; nm.placeholder = "名称（可选，如 bocha / 我的搜索服务）";
        nm.value = r.name || "";
        nm.oninput = () => { r.name = nm.value; commit(); };
        nm.onblur = () => { r.name = nm.value.trim(); nm.value = r.name; commit(); };
        card.appendChild(nm);
      }
      // —— 地址 ——
      const url = el("input", "api-in api-base");
      url.type = "text";
      url.placeholder = svc && svc.url ? svc.url : "https://…（接口地址，需 http/https 开头）";
      url.value = r.base || "";
      url.oninput = () => { r.base = url.value; commit(); };
      url.onblur = () => {
        const v = url.value.trim();
        url.value = v; r.base = v; commit();
        // 手改地址 → 按 host 自动识别服务（识别到就回填名称；未锁定鉴权时跟随该服务默认）
        const hit = _searchSvcByHost(v);
        if (hit && hit.id !== r.svc) {
          r.svc = hit.id; r.name = hit.name;
          if (!r.lock) r.auth = hit.auth || "auto";
          draw();
        } else if (hit && !r.svc) {
          r.svc = hit.id; r.name = hit.name;
          if (!r.lock) r.auth = hit.auth || "auto";
          draw();
        }
      };
      card.appendChild(url);

      // —— Key + 鉴权方式 ——
      const krow = el("div", "api-card-mid");
      const key = el("input", "api-in api-key");
      key.type = "text";
      key.placeholder = svc && svc.needKey ? "必填：该服务的 API Key" : "API Key（可留空）";
      key.value = r.key || "";
      key.oninput = () => { r.key = key.value; commit(); };
      key.onblur = () => { r.key = key.value.trim(); key.value = r.key; commit(); };
      krow.appendChild(key);
      const authSel = el("select", "api-in api-auth");
      const oa = el("option", "", "鉴权：自动识别" + (svc ? "（默认 " + _searchAuthLabel(svc.auth || "auto") + "）" : ""));
      oa.value = "__auto";
      authSel.appendChild(oa);
      SEARCH_AUTH_OPTS.filter((x) => x[0] !== "auto").forEach(([v, lab]) => {
        const o = el("option", "", "锁定：" + lab); o.value = v; authSel.appendChild(o);
      });
      authSel.value = r.lock ? (r.auth || "__auto") : "__auto";
      authSel.title = "默认自动按服务/域名识别鉴权方式；只有对不上时才需要在这里手动锁定";
      authSel.onchange = () => {
        if (authSel.value === "__auto") { r.lock = false; r.auth = (svc && svc.auth) || "auto"; }
        else { r.lock = true; r.auth = authSel.value; }
        commit(); draw();
      };
      krow.appendChild(authSel);
      card.appendChild(krow);

      // —— 当前生效鉴权 + 内置说明 + 警告 ——
      const meta = el("div", "api-meta");
      const eff = _searchEffAuth(r);
      const bits = [];
      if (r.lock) bits.push(`<span class="api-lock">已锁定鉴权：${esc(_searchAuthLabel(eff))}</span>`);
      else bits.push(`<span class="api-auto">当前鉴权：${esc(_searchAuthLabel(eff))}（自动识别）</span>`);
      if (svc) {
        if (svc.url && r.base !== svc.url) bits.push(`<span class="api-wasurl">默认地址：<code>${esc(svc.url)}</code></span>`);
        bits.push(`<span class="api-desc">${esc(svc.desc || "")}</span>`);
      }
      meta.innerHTML = bits.join("<br>");
      card.appendChild(meta);
      const _tst = _searchTestState.get(_searchApiSerializeRow(r));
      if (_tst) {
        const td = el("div", "api-test " + (_tst.cls || ""));
        td.textContent = _tst.text;
        card.appendChild(td);
      }
      const warns = [];
      const u = String(r.base || "").trim();
      if (u && !/^https?:\/\//i.test(u)) warns.push("接口地址不是 http(s) 开头，后端会忽略这一行");
      if (!u && svc && !svc.url) warns.push("该服务没有内置地址，请填控制台给的接口地址");
      if (svc && svc.needKey && !String(r.key || "").trim()) warns.push("该服务需要 API Key，留空会调用失败（仍可保存）");
      if (svc && svc.id === "deepseek") warns.push("DeepSeek 走「模型内置联网」分支：这一行不会用于搜索");
      if (warns.length) {
        const w = el("div", "api-warn");
        w.innerHTML = warns.map((x) => "⚠ " + esc(x)).join("<br>");
        card.appendChild(w);
      }
      box.appendChild(card);
    });
    const foot = el("div", "api-foot");
    const add = el("button", "btn sm", "＋ 添加一行");
    add.type = "button";
    add.onclick = () => {
      rows.push({ svc: "", name: "", base: "", key: "", auth: "auto", lock: false });
      commit(); draw();
    };
    foot.appendChild(add);
    const hint = el("span", "hint api-hint");
    hint.textContent = "顺序 = 优先级；选内置服务自动带出地址与鉴权，手改地址会按域名自动识别。";
    foot.appendChild(hint);
    box.appendChild(foot);
  };
  draw();
  return box;
}
function apiListEditor(f, val) {
  const isSearch = f.path === "search.apis";
  if (isSearch) return searchApiEditor(f, val);
  const hasModel = true;
  const box = el("div", "api-editor");
  const rows = [];
  const lines = Array.isArray(val) ? val : String(val || "").split(/\n+/);
  lines.forEach((ln) => { const r = _apiParseLine(ln, hasModel); if (r && (r.base || r.name || r.key)) rows.push(r); });
  const commit = () => {
    const out = [];
    rows.forEach((r) => { const s = _apiSerializeRow(r, hasModel); if (s) out.push(s); });
    setValue(f, out);
  };
  const draw = () => {
    box.innerHTML = "";
    if (rows.length) {
      const head = el("div", "api-head" + (hasModel ? " four" : ""));
      head.innerHTML = hasModel
        ? "<span></span><span>名称（可选）</span><span>地址（到 /v1）</span><span>模型（可空）</span><span>Key</span><span></span>"
        : "<span></span><span>名称（可选）</span><span>接口地址</span><span>Key</span><span></span>";
      box.appendChild(head);
    }
    rows.forEach((r, idx) => {
      const rowEl = el("div", "api-row" + (hasModel ? " four" : ""));
      // 2027-01-01：行首 ↑/↓ 排序（窄列叠放，替代拖拽——左栏空间有限、行数少，点击更稳）
      const mv = el("div", "api-mv");
      const up = el("button", "api-mv-btn", "↑");
      up.type = "button";
      up.title = "上移（顺序 = 优先级，越靠前越优先）";
      up.disabled = idx === 0;
      up.onclick = () => { [rows[idx - 1], rows[idx]] = [rows[idx], rows[idx - 1]]; commit(); draw(); };
      const dn = el("button", "api-mv-btn", "↓");
      dn.type = "button";
      dn.title = "下移";
      dn.disabled = idx === rows.length - 1;
      dn.onclick = () => { [rows[idx + 1], rows[idx]] = [rows[idx], rows[idx + 1]]; commit(); draw(); };
      mv.appendChild(up); mv.appendChild(dn);
      rowEl.appendChild(mv);
      const mk = (k, ph, cls) => {
        const inp = el("input", cls || "api-in");
        inp.type = "text";
        inp.value = r[k] || ""; inp.placeholder = ph;
        inp.oninput = () => { r[k] = inp.value; commit(); };
        inp.onblur = () => { inp.value = String(r[k] || "").trim(); r[k] = inp.value; commit(); };
        return inp;
      };
      rowEl.appendChild(mk("name", "如 deepseek", "api-in api-name"));
      rowEl.appendChild(mk("base", isSearch ? "https://api.bochaai.com/v1/web-search" : "https://api.deepseek.com", "api-in api-base"));
      if (hasModel) rowEl.appendChild(mk("model", "留空自动选", "api-in api-model"));
      rowEl.appendChild(mk("key", "sk-… / tvly-… / 可留空", "api-in api-key"));
      const acts = el("div", "api-row-acts");
      if (hasModel) {
        const _vline = () => _apiSerializeRow(r, true);
        const _vst = _vlmTestState.get(_vline());
        const tbtn = el("button", "btn xs ghost api-mini", "测试");
        tbtn.type = "button";
        tbtn.title = "测试这一行的连通性（用当前填写、未保存的值）";
        tbtn.disabled = !!(_vst && _vst.cls === "loading");
        tbtn.onclick = (e) => {
          e.preventDefault();
          _probeApiRow("vlm_probe_one", _vline(), _vlmTestState).then(draw);
          draw();
        };
        acts.appendChild(tbtn);
      }
      const del = el("button", "btn sm ghost", "×");
      del.type = "button"; del.title = "删掉这一行";
      del.onclick = () => { rows.splice(idx, 1); commit(); draw(); };
      acts.appendChild(del);
      rowEl.appendChild(acts);
      const wrapRow = el("div", "api-row-wrap");
      wrapRow.appendChild(rowEl);
      if (hasModel) {
        const _vst2 = _vlmTestState.get(_apiSerializeRow(r, true));
        if (_vst2) {
          const td = el("div", "api-test " + (_vst2.cls || ""));
          td.textContent = _vst2.text;
          wrapRow.appendChild(td);
        }
      }
      box.appendChild(wrapRow);
    });
    const add = el("button", "btn sm", "+ 添加一行");
    add.type = "button";
    add.onclick = () => { rows.push({ name: "", base: "", model: "", key: "" }); draw(); };
    box.appendChild(add);
    const hint = el("div", "hint api-hint");
    hint.textContent = isSearch
      ? "顺序 = 优先级；按地址域名自动识别服务（博查 / Tavily / Serper / Brave / Bing / SearXNG）。"
      : "顺序 = 优先级；地址末尾不要带 /chat/completions，模型名留空会自动问服务商要列表。";
    box.appendChild(hint);
  };
  draw();
  return box;
}

/* 2026-12-23：时段类手填参数卡片化（沿用目标群策略卡片的行编辑逻辑）。
   覆盖：允许投放的时段 / 绝对禁发时段（HH:MM-HH:MM）与谷时段列表（[工作日|周末] HH:MM-HH:MM 折扣 门槛）。
   时间用文本框而不是 input[type=time]：24:00 和跨午夜（23:00-01:00）是合法写法，原生时间控件放不下 24:00。 */
function _twClean(s) {
  return String(s || "").replace(/[：∶]/g, ":").replace(/[－–—~～]/g, "-").replace(/　/g, " ").trim();
}
function _twTime(s) {
  const m = _twClean(s).match(/^(\d{1,2}):(\d{2})$/);
  if (!m) return "";
  const h = Number(m[1]), mi = Number(m[2]);
  if (h > 24 || mi > 59 || (h === 24 && mi !== 0)) return "";
  return String(h).padStart(2, "0") + ":" + m[2];
}
function _twParseRangeLine(line) {
  const s = _twClean(line);
  const m = s.match(/^(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})$/);
  if (!m) return null;
  const a = _twTime(m[1]), b = _twTime(m[2]);
  return (a && b) ? { start: a, end: b } : null;
}
function _twParseOffpeakLine(line) {
  const s = _twClean(line).replace(/[，；]/g, " ");
  const m = s.match(/^(?:(工作日|周末|每天|全部)\s+)?(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})(?:\s+([0-9]*\.?[0-9]+))?(?:\s+([0-9]*\.?[0-9]+))?$/);
  if (!m) return null;
  const a = _twTime(m[2]), b = _twTime(m[3]);
  if (!a || !b) return null;
  return {
    day: (m[1] === "工作日" || m[1] === "周末") ? m[1] : "",
    start: a, end: b,
    discount: m[4] || "0.5",
    min: m[5] || "5.0",
  };
}
/* 2026-12-26：时段手填改成原生时间选择器（和「每日史报时间」同款 input[type=time]，
   带时钟图标、点开是时/分两列滚动面板），用户纯点选、不手敲。
   跨午夜（23:00-01:00）直接选 start=23:00、end=01:00 即可，无需 24:00。 */
function _twTimeInput(r, key, ph, emit) {
  const i = el("input", "tw-in tw-time");
  i.type = "time";
  i.value = r[key] || "";
  i.onchange = () => {
    const t = _twTime(i.value);
    if (t) { r[key] = t; i.value = t; }
    emit();
  };
  return i;
}
function rangeCardEditor(f, val) {
  const rows = [];
  (val || []).forEach((ln) => {
    const s = String(ln || "").trim();
    if (!s) return;
    rows.push(_twParseRangeLine(s) || { raw: s });
  });
  const isQuiet = f.path.endsWith("quiet_text");
  const box = el("div", "tw-card");
  const emit = () => setValue(f, rows.map((r) => {
    if (r.raw !== undefined) return String(r.raw || "").trim();
    const a = _twTime(r.start), b = _twTime(r.end);
    return (a && b) ? `${a}-${b}` : "";
  }).filter(Boolean));
  const draw = () => {
    box.innerHTML = "";
    const head = el("div", "tw-head");
    const n = rows.filter((r) => r.raw === undefined && r.start && r.end).length;
    head.innerHTML = `<b>${isQuiet ? "绝对禁发时段" : "允许投放时段"}</b>`
      + `<span class="badge-sm">${n} 段</span>`
      + `<span class="hint">${isQuiet ? "落在这里的一条都不发；优先级高于允许时段" : "留空 = 全天都能发；支持跨午夜（23:00-01:00）"}</span>`;
    box.appendChild(head);
    if (rows.some((r) => r.raw === undefined)) {
      const cols = el("div", "tw-cols range");
      cols.innerHTML = "<span>开始（HH:MM）</span><span></span><span>结束（HH:MM）</span><span></span>";
      box.appendChild(cols);
    }
    if (!rows.length) {
      box.appendChild(el("div", "tw-empty", isQuiet ? "还没有禁发时段（= 不禁止）。点下面「添加时段」。" : "还没有设置允许时段（= 全天都能发）。点下面「添加时段」。"));
    }
    rows.forEach((r, idx) => {
      const row = el("div", "tw-row range");
      if (r.raw !== undefined) {
        const inp = el("input", "tw-in");
        inp.type = "text"; inp.value = r.raw; inp.style.gridColumn = "1 / 4";
        inp.title = "这行格式看不懂，请改成 HH:MM-HH:MM 或删掉";
        inp.oninput = () => { r.raw = inp.value; emit(); };
        inp.onchange = () => { const p = _twParseRangeLine(inp.value); if (p) { rows[idx] = p; draw(); emit(); } };
        row.appendChild(inp);
      } else {
        row.appendChild(_twTimeInput(r, "start", "例如 12:00", emit));
        row.appendChild(el("span", "tw-sep", "—"));
        row.appendChild(_twTimeInput(r, "end", "例如 13:30", emit));
      }
      const del = el("button", "btn xs ghost tw-del", "删除"); del.type = "button";
      del.onclick = () => { rows.splice(idx, 1); emit(); draw(); };
      row.appendChild(del);
      box.appendChild(row);
    });
    const foot = el("div", "tw-foot");
    const add = el("button", "btn sm ghost", "＋ 添加时段"); add.type = "button";
    add.onclick = () => { rows.push({ start: "12:00", end: "13:30" }); emit(); draw(); };
    foot.appendChild(add);
    box.appendChild(foot);
  };
  draw();
  return box;
}
function offpeakWindowsEditor(f, val) {
  const rows = [];
  (val || []).forEach((ln) => {
    const s = String(ln || "").trim();
    if (!s) return;
    rows.push(_twParseOffpeakLine(s) || { raw: s });
  });
  const box = el("div", "tw-card");
  const emit = () => setValue(f, rows.map((r) => {
    if (r.raw !== undefined) return String(r.raw || "").trim();
    const a = _twTime(r.start), b = _twTime(r.end);
    if (!a || !b) return "";
    const d = Number(r.discount);
    const m = Number(r.min);
    const dd = (r.discount === "" || r.discount == null || !Number.isFinite(d)) ? 0.5 : d;
    const mm = (r.min === "" || r.min == null || !Number.isFinite(m)) ? 5.0 : m;
    return `${r.day ? r.day + " " : ""}${a}-${b} ${dd} ${mm}`;
  }).filter(Boolean));
  const mkNum = (r, key, ph, lo, hi, step) => {
    const i = el("input", "tw-in");
    i.type = "number"; i.min = lo; i.max = hi; i.step = step;
    i.value = r[key] != null && r[key] !== "" ? r[key] : "";
    i.placeholder = ph;
    i.oninput = () => {
      r[key] = i.value;
      const n = Number(i.value);
      i.classList.toggle("bad-in", i.value !== "" && (!Number.isFinite(n) || n < lo || n > hi));
      emit();
    };
    return i;
  };
  const draw = () => {
    box.innerHTML = "";
    const head = el("div", "tw-head");
    const n = rows.filter((r) => r.raw === undefined && r.start && r.end).length;
    head.innerHTML = `<b>谷时段列表</b><span class="badge-sm">${n} 段</span>`
      + `<span class="hint">写「工作日 / 周末」的段优先于「每天」；折扣只影响提示文字，门槛才决定哪条送云端</span>`;
    box.appendChild(head);
    if (rows.some((r) => r.raw === undefined)) {
      const cols = el("div", "tw-cols off");
      cols.innerHTML = "<span>适用日</span><span>开始</span><span></span><span>结束</span><span>折扣</span><span>送云门槛</span><span></span>";
      box.appendChild(cols);
    }
    if (!rows.length) box.appendChild(el("div", "tw-empty", "还没有谷时段（会用内置的 00:30-08:30 兜底）。点下面「添加谷时段」。"));
    rows.forEach((r, idx) => {
      const row = el("div", "tw-row off");
      if (r.raw !== undefined) {
        const inp = el("input", "tw-in");
        inp.type = "text"; inp.value = r.raw; inp.style.gridColumn = "1 / 7";
        inp.title = "这行格式看不懂，请改成「[工作日|周末] HH:MM-HH:MM 折扣 门槛」或删掉";
        inp.oninput = () => { r.raw = inp.value; emit(); };
        inp.onchange = () => { const p = _twParseOffpeakLine(inp.value); if (p) { rows[idx] = p; draw(); emit(); } };
        row.appendChild(inp);
      } else {
        const sel = el("select", "tw-in tw-day");
        [["", "每天"], ["工作日", "工作日"], ["周末", "周末"]].forEach(([v, l]) => {
          const o = el("option", "", l); o.value = v; if ((r.day || "") === v) o.selected = true; sel.appendChild(o);
        });
        sel.onchange = () => { r.day = sel.value; emit(); };
        row.appendChild(sel);
        row.appendChild(_twTimeInput(r, "start", "00:30", emit));
        row.appendChild(el("span", "tw-sep", "—"));
        row.appendChild(_twTimeInput(r, "end", "08:30", emit));
        row.appendChild(mkNum(r, "discount", "0.5", 0.1, 1, 0.05));
        row.appendChild(mkNum(r, "min", "5.0", 0, 10, 0.1));
      }
      const del = el("button", "btn xs ghost tw-del", "删除"); del.type = "button";
      del.onclick = () => { rows.splice(idx, 1); emit(); draw(); };
      row.appendChild(del);
      box.appendChild(row);
    });
    const foot = el("div", "tw-foot");
    const add = el("button", "btn sm ghost", "＋ 添加谷时段"); add.type = "button";
    add.onclick = () => { rows.push({ day: "", start: "00:30", end: "08:30", discount: "0.5", min: "5.0" }); emit(); draw(); };
    foot.appendChild(add);
    box.appendChild(foot);
  };
  draw();
  return box;
}
function buildControl(f) {
  const val = S.cfg[f.path];
  // 2026-12-30 第 4 条：白名单（内置 + 自定义）用「查看详情」弹窗管理，文本框只做快速追加
  if (f.path === "link_policy.whitelist") {
    return whitelistFieldEditor(f, val);
  }
  // 2026-12-23：时段类参数用卡片行编辑（同目标群策略卡片），不再让人背「一行一段」的格式
  if (f.type === "strlist" && (f.path === "publish.scheduled.windows_text"
      || f.path === "publish.scheduled.quiet_text")) {
    return rangeCardEditor(f, val);
  }
  if (f.type === "strlist" && f.path === "offpeak.windows_text") {
    return offpeakWindowsEditor(f, val);
  }
  // 需求 15：API 池 / 搜索 API 用卡片行编辑，不再让用户手写竖线分隔的行
  if ((f.path === "vlm_api.items" || f.path === "search.apis") && f.type === "strlist") {
    return apiListEditor(f, val);
  }
  if (f.type === "bool") {
    const lab = el("label", "switch");
    const inp = el("input");
    inp.type = "checkbox";
    inp.checked = !!val;
    inp.onchange = () => {
      lab.querySelector(".state").textContent = inp.checked ? "开" : "关";
      setValue(f, inp.checked);
    };
    lab.appendChild(inp);
    lab.appendChild(el("span", "track"));
    lab.appendChild(el("span", "state", inp.checked ? "开" : "关"));
    return lab;
  }
  if (f.type === "select") {
    const sel = el("select");
    const labels = f.labels || {};
    (f.options || []).forEach((o) => {
      // 选项值必须还是英文代号（配置里存的就是它），但显示给人看的是中文。
      // 以前下拉框直接显示 auto / always / never，用户不知道那是什么。
      const op = el("option", "", esc(labels[o] || o));
      op.value = o;
      if (String(val) === o) op.selected = true;
      sel.appendChild(op);
    });
    sel.onchange = () => setValue(f, sel.value);
    return sel;
  }
  if (f.type === "password") {
    const wrap = el("div", "input-row");
    const inp = el("input");
    inp.type = "password";
    inp.value = val || "";
    inp.placeholder = f.placeholder || "留空 = 不使用";
    inp.autocomplete = "off";
    inp.oninput = () => setValue(f, inp.value);
    const eye = el("button", "btn sm ghost", "👁");
    eye.type = "button";
    eye.onclick = (e) => {
      e.preventDefault();
      inp.type = inp.type === "password" ? "text" : "password";
    };
    wrap.appendChild(inp);
    wrap.appendChild(eye);
    return wrap;
  }
  if (f.type === "time") {
    const inp = el("input");
    inp.type = "time";
    inp.value = val || "";
    inp.onchange = () => setValue(f, inp.value);
    return inp;
  }
  if (f.type === "targetlist") {
    const ta = el("textarea");
    ta.rows = 3;
    ta.value = (val || []).map((t) => (t && t.kind === "private" ? `private:${t.id}` : String((t && t.id) || t))).join("\n");
    ta.placeholder = "123456789\nprivate:100001";
    ta.oninput = () => setValue(f, ta.value.split(/\n+/).map((x) => x.trim()).filter(Boolean));
    return ta;
  }
  if (f.type === "multiselect") {
    // 多选块：选项来自当前分类表，新增类别会自动出现（不用手填、也不会拼错名字）
    const wrap = el("div", "chips-pick");
    const cur = new Set((val || []).map(String));
    // 过滤掉下划线开头的内部分组键（如 _default），它们不是可选分类，不该显示成胶囊。
    const pool = (f.options && f.options.length)
      ? f.options.filter((o) => !String(o).startsWith("_"))
      : Object.keys(S.cats || {}).filter((c) => !c.startsWith("_"));
    // 策略包可能写入当前分类表里没有的类别（例如敏感类别「毒品」「赌博」）：
    // 已选中的值要照样显示成可点掉的标签，否则面板上看不见它，用户没法取消。
    // 同样跳过下划线开头的内部键。
    const _pool = Array.from(new Set([...pool, ...(val || []).map(String)]))
      .filter((o) => !String(o).startsWith("_"));
    // 2026-12-31：安全预筛黄暴范围 —— 没配可用的云端模型 API 时锁定全选、不可取消勾选
    // （这时本地安全预筛是唯一的 AI 安全兜底）；配好云端 API 后恢复可勾选。
    const _lockScope = f.path === "local_model.safety_scope" && !cloudApiReady();
    if (_lockScope) {
      _pool.forEach((o) => cur.add(o));
      const full = _pool.slice();
      if (full.some((o) => !(val || []).map(String).includes(o))) {
        S.cfg[f.path] = full;
        S.dirty[f.path] = full;
      }
    }
    if (!_pool.length) wrap.appendChild(el("span", "hint", "还没有可选类别"));
    _pool.forEach((o) => {
      const b = el("button", "pick" + (cur.has(o) ? " on" : "") + (_lockScope ? " locked" : ""), esc(o));
      b.type = "button";
      if (_lockScope) {
        b.disabled = true;
        b.title = "未配置可用的云端模型 API：本地安全预筛是唯一的 AI 安全兜底，必须全部启用（不可取消勾选）";
      }
      b.onclick = () => {
        if (_lockScope) return;
        if (cur.has(o)) cur.delete(o); else cur.add(o);
        b.classList.toggle("on", cur.has(o));
        setValue(f, Array.from(cur));
      };
      wrap.appendChild(b);
    });
    if (_lockScope) {
      const lk = el("div", "chips-lock-note",
        "未配置可用的云端模型 API：本地安全预筛是唯一的 AI 安全兜底，四项已锁定全选（不可取消勾选）。配好云端 API 后可自行调整。");
      const box = el("div", "chips-lock");
      box.appendChild(wrap);
      box.appendChild(lk);
      return box;
    }
    return wrap;
  }
  if (f.type === "strlist") {
    // 一行一条：词表要能核对，谷时段更是必须按行填
    // （"22:00-01:00 0.5" 中间有空格，单行逗号输入会被切碎）
    const ta = el("textarea", "list-ta");
    ta.rows = Math.min(10, Math.max(3, (val || []).length + 1));
    ta.value = (val || []).join("\n");
    ta.placeholder = f.placeholder || "一行一个";
    ta.oninput = () => setValue(f, ta.value
      .split(/\n+/)
      .flatMap((line) => line.split(/[,，、]/))
      .map((x) => x.trim())
      .filter(Boolean));
    return ta;
  }
  if (f.type === "intlist") {
    // 2026-12-19 第 10 条：源群 / 黑名单这类号码清单改文本框，一行一个、不用填分隔符。
    // 换行、逗号、顿号、空格都认（后端 intlist 的 coerce 同样这么切），粘贴进来也能直接用。
    const ta = el("textarea", "list-ta");
    const _n = (val || []).length;
    ta.rows = Math.min(10, Math.max(3, _n + 1));
    ta.value = (val || []).join("\n");
    ta.placeholder = f.placeholder || "一行一个号码，例如：\n123456789\n987654321";
    ta.oninput = () => setValue(f, ta.value
      .split(/\n+/)
      .flatMap((line) => line.split(/[,，、;；\s]+/))
      .map((x) => x.trim())
      .filter(Boolean)
      .map((x) => Number(x.replace(/[^\d]/g, "")) || 0)
      .filter(Boolean));
    return ta;
  }
  if (f.type === "int" || f.type === "float") {
    const wrap = el("div", "input-row");
    const inp = el("input");
    inp.type = "number";
    inp.value = val;
    if (f.min !== undefined) inp.min = f.min;
    if (f.max !== undefined) inp.max = f.max;
    inp.step = f.step || (f.type === "int" ? 1 : 0.05);
    inp.oninput = () => setValue(f, f.type === "int" ? Math.round(Number(inp.value)) : Number(inp.value));
    wrap.appendChild(inp);
    const unit = f.unit || unitOf(f.path);
    if (unit) wrap.appendChild(el("span", "unit", unit));
    if (f.path.includes("price") || f.path.includes("pricing")) wrap.appendChild(el("span", "price-tag", "元/百万"));
    return wrap;
  }
  if (f.type === "text") {
    const ta = el("textarea");
    ta.rows = 4;
    ta.value = val == null ? "" : val;
    ta.placeholder = f.placeholder || "留空 = 只用内置提示词";
    ta.oninput = () => setValue(f, ta.value);
    return ta;
  }
  const inp = el("input");
  inp.type = "text";
  inp.value = val == null ? "" : val;
  inp.placeholder = f.placeholder || "";
  inp.oninput = () => setValue(f, inp.value);
  return inp;
}

/* ============================================================================
   2026-12-30 第 4 条：白名单管理（「查看详情」弹窗）
   · 内置链接：系统预设 413 个常见网站主域（带分类/名称/说明），只读不可删，
     可搜索 / 启用 / 停用 / 隐藏 / 写备注；
   · 用户自定义链接：可新增 / 编辑 / 删除 / 启停 / 写备注；
   · 搜索按名称 / URL / 说明 / 分类过滤；多选批量启用 / 停用 / 删除（内置项自动保护跳过）；
   · 保存 → POST /api/whitelist（写 config.yaml + 热更新 + 记日志）；只有启用条目生效。
   ============================================================================ */
let WL = null;

function wlNormHost(s) {
  let t = String(s || "").trim();
  if (!t) return "";
  t = t.replace(/^[a-z][a-z0-9+.-]*:\/\//i, "").split(/[/?#]/)[0];
  const at = t.lastIndexOf("@");
  if (at >= 0) t = t.slice(at + 1);
  t = t.replace(/:\d+$/, "").toLowerCase().replace(/\.+$/, "");
  if (t.startsWith("www.")) t = t.slice(4);
  if (!t || (t.indexOf(".") < 0 && t !== "localhost")) return "";
  if (!/^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$/.test(t)) return "";
  return t;
}

function whitelistFieldEditor(f, val) {
  const box = el("div", "wl-ctl");
  const items = Array.isArray(val) ? val : [];
  const customs = items.filter((x) => x && typeof x === "object" && x.source !== "builtin");
  const ovs = items.filter((x) => x && typeof x === "object" && x.source === "builtin");
  const ons = customs.filter((x) => x.enabled !== false).length;
  const head = el("div", "wl-ctl-head");
  const sum = el("span", "wl-ctl-sum");
  sum.textContent = `自定义 ${customs.length} 条（启用 ${ons}）`
    + (ovs.length ? ` · 内置有 ${ovs.length} 项自定义设置（停用/隐藏/备注）` : "")
    + " · 点「查看详情」管理内置链接与自定义链接";
  const btn = el("button", "btn sm ghost", "查看详情");
  btn.type = "button";
  btn.title = "打开白名单管理：内置链接（可搜索/启用/停用/隐藏/备注，不可删）+ 用户自定义链接（可增删改/启停/备注）";
  btn.onclick = (e) => { e.preventDefault(); e.stopPropagation(); showWhitelistManager(); };
  head.appendChild(sum);
  head.appendChild(btn);
  box.appendChild(head);

  const ta = el("textarea", "list-ta");
  ta.rows = Math.min(8, Math.max(3, customs.length + 1));
  ta.placeholder = "一行一个自定义网址（快速追加，保存后生效）；完整管理点上面「查看详情」";
  ta.value = customs.map((x) => x.url || "").filter(Boolean).join("\n");
  ta.oninput = () => {
    const cur = Array.isArray(S.cfg[f.path]) ? S.cfg[f.path] : [];
    const keepB = [];
    const old = new Map();
    cur.forEach((x) => {
      if (!x) return;
      if (typeof x === "string") {
        const u = wlNormHost(x);
        if (u) old.set(u, { url: u, source: "custom", name: "", desc: "", enabled: true, note: "" });
      } else if (x.source === "builtin") {
        keepB.push(x);
      } else {
        const u = wlNormHost(x.url || "");
        if (u) old.set(u, x);
      }
    });
    const urls = ta.value.split(/\n+/)
      .flatMap((ln) => ln.split(/[,，、;；]/))
      .map(wlNormHost).filter(Boolean);
    const seen = new Set();
    const out = [];
    urls.forEach((u) => {
      if (seen.has(u)) return;
      seen.add(u);
      out.push(old.get(u) || { url: u, source: "custom", name: "", desc: "", enabled: true, note: "" });
    });
    setValue(f, out.concat(keepB));
  };
  box.appendChild(ta);
  return box;
}

async function showWhitelistManager() {
  let cat = null;
  try {
    cat = await api("/api/whitelist");
  } catch (e) {
    toast("白名单读取失败", "err", e.message || "", 5200);
    return;
  }
  WL = {
    builtin: (cat.builtin || []).map((x) => Object.assign({}, x)),
    custom: (cat.custom || []).map((x) => Object.assign({}, x)),
    q: "", tab: "all", showHidden: false, showAll: false,
    sel: new Set(), edit: null, dirty: false,
  };
  let m = $("wl-modal");
  if (!m) {
    m = el("div", "modal");
    m.id = "wl-modal";
    m.innerHTML = `<div class="modal-box wl-box">
      <div class="modal-head"><h3 id="wl-title">白名单管理（内置链接 + 用户自定义链接）</h3><span class="x" id="wl-x" title="关闭">✕</span></div>
      <div class="modal-body wl-body">
        <div class="wl-toolbar">
          <input type="text" id="wl-q" placeholder="按网站名称 / URL / 说明 / 分类搜索…" autocomplete="off">
          <div class="wl-tabs" id="wl-tabs">
            <button type="button" class="wl-tab on" data-wl-tab="all">全部</button>
            <button type="button" class="wl-tab" data-wl-tab="builtin">内置链接</button>
            <button type="button" class="wl-tab" data-wl-tab="custom">自定义链接</button>
          </div>
          <label class="wl-chk"><input type="checkbox" id="wl-showhidden"> 显示已隐藏</label>
        </div>
        <div class="wl-callout" id="wl-callout"></div>
        <div class="wl-batch" id="wl-batch"></div>
        <div id="wl-edit-host"></div>
        <div id="wl-list"></div>
      </div>
      <div class="modal-foot wl-foot">
        <span class="wl-stats" id="wl-stats"></span>
        <button type="button" class="btn ghost" id="wl-cancel">关闭</button>
        <button type="button" class="btn primary" id="wl-save">保存并生效</button>
      </div>
    </div>`;
    document.body.appendChild(m);
    $("wl-x").onclick = () => wlClose();
    $("wl-cancel").onclick = () => wlClose();
    $("wl-save").onclick = () => wlSave();
    const q = $("wl-q");
    q.oninput = () => { if (WL) { WL.q = q.value; WL.showAll = false; renderWlList(); } };
    $("wl-showhidden").onchange = (e) => { if (WL) { WL.showHidden = !!e.target.checked; renderWlList(); } };
    m.addEventListener("click", (e) => {
      const tab = e.target.closest("[data-wl-tab]");
      if (tab && WL) {
        WL.tab = tab.dataset.wlTab || "all";
        m.querySelectorAll("[data-wl-tab]").forEach((b) => b.classList.toggle("on", b === tab));
        renderWlList();
        return;
      }
      const act = e.target.closest("[data-wl-act]");
      if (act && WL) { wlAct(act.dataset.wlAct || "", act.dataset.src || "", act.dataset.url || ""); }
    });
    m.addEventListener("change", (e) => {
      if (!WL) return;
      const cb = e.target.closest("[data-wl-check]");
      if (cb) {
        const k = wlKey(cb.dataset.src, cb.dataset.url);
        if (cb.checked) WL.sel.add(k); else WL.sel.delete(k);
        const row = cb.closest(".wl-row");
        if (row) row.classList.toggle("sel", cb.checked);
        renderWlBatch();
        return;
      }
      const en = e.target.closest("[data-wl-en]");
      if (en) {
        const it = wlFind(en.dataset.src, en.dataset.url);
        if (it) {
          it.enabled = !!en.checked;
          WL.dirty = true;
          const row = en.closest(".wl-row");
          if (row) row.classList.toggle("off", !it.enabled);
          renderWlBatch();
        }
      }
    });
    m.addEventListener("input", (e) => {
      if (!WL) return;
      const nt = e.target.closest("[data-wl-note]");
      if (nt) {
        const it = wlFind(nt.dataset.src, nt.dataset.url);
        if (it) { it.note = nt.value; WL.dirty = true; }
      }
    });
  }
  const q = $("wl-q");
  if (q) q.value = "";
  const sh = $("wl-showhidden");
  if (sh) sh.checked = false;
  const tabs = m.querySelectorAll("[data-wl-tab]");
  tabs.forEach((b) => b.classList.toggle("on", b.dataset.wlTab === "all"));
  $("wl-callout").innerHTML = `只有「启用」的条目才会生效：链接审查命中即豁免目标检查（OCR、本地判分、敏感词等内容判断照常）。`
    + `<b>停用</b> = 完全不参与链接审查豁免、短链展开复判、查真假辅证来源筛选等逻辑；`
    + `<b>隐藏</b> = 只是不在默认列表显示（勾「显示已隐藏」可找回），是否生效仍看启用状态。`
    + `内置链接（系统预设）不可删除；保存后立即热更新并写入日志。`;
  renderWlEdit();
  renderWlList();
  m.classList.add("show");
}

function wlClose() {
  const m = $("wl-modal");
  if (m) m.classList.remove("show");
  WL = null;
}
function wlKey(src, url) { return src + "|" + url; }
function wlFind(src, url) {
  if (!WL) return null;
  const arr = src === "builtin" ? WL.builtin : WL.custom;
  return arr.find((x) => x.url === url) || null;
}
function wlMatch(x, q) {
  if (!q) return true;
  const hay = [x.name, x.url, x.desc, x.cat, x.note].join(" ").toLowerCase();
  return q.toLowerCase().split(/\s+/).filter(Boolean).every((w) => hay.indexOf(w) >= 0);
}
function wlCurStats() {
  if (!WL) return "";
  const B = WL.builtin, C = WL.custom;
  const off = B.filter((x) => x.enabled === false).length;
  const hid = B.filter((x) => x.hidden).length;
  const con = C.filter((x) => x.enabled !== false).length;
  return `内置 ${B.length - off}/${B.length} 启用（停用 ${off} · 隐藏 ${hid}） · 自定义 ${con}/${C.length} 启用`;
}
function wlRowHtml(x) {
  const src = x.source === "builtin" ? "builtin" : "custom";
  const k = wlKey(src, x.url);
  const checked = WL.sel.has(k) ? " checked" : "";
  const en = x.enabled !== false;
  const badge = src === "builtin" ? '<span class="wl-badge b">内置</span>' : '<span class="wl-badge c">自定义</span>';
  const hid = (src === "builtin" && x.hidden) ? '<span class="wl-badge h">已隐藏</span>' : "";
  const ops = src === "builtin"
    ? `<button type="button" class="btn xs ghost" data-wl-act="hide" data-src="${src}" data-url="${esc(x.url)}" title="隐藏/恢复显示（不删除；是否生效看启用状态）">${x.hidden ? "恢复显示" : "隐藏"}</button>`
    : `<button type="button" class="btn xs ghost" data-wl-act="edit" data-src="${src}" data-url="${esc(x.url)}" title="编辑名称/说明/备注/启用状态">编辑</button>`
      + `<button type="button" class="btn xs ghost" data-wl-act="del" data-src="${src}" data-url="${esc(x.url)}" title="删除这条自定义链接">删除</button>`;
  return `<div class="wl-row${en ? "" : " off"}${x.hidden ? " ishid" : ""}${WL.sel.has(k) ? " sel" : ""}" data-src="${src}" data-url="${esc(x.url)}">
    <input type="checkbox" class="wl-sel" data-wl-check data-src="${src}" data-url="${esc(x.url)}"${checked} title="勾选后可批量启用/停用/删除">
    <div class="wl-main">
      <div class="wl-line1"><span class="wl-name">${esc(x.name || x.url)}</span><code class="wl-url">${esc(x.url)}</code>${badge}${hid}<span class="wl-cat">${esc(x.cat || "")}</span></div>
      <div class="wl-desc">${esc(x.desc || "（未填写说明）")}</div>
      <div class="wl-notes"><span class="wl-notes-lb">备注</span><input type="text" class="wl-note" data-wl-note data-src="${src}" data-url="${esc(x.url)}" value="${esc(x.note || "")}" placeholder="可编辑备注（仅本地记录，不参与判定）" autocomplete="off"></div>
    </div>
    <div class="wl-ops"><label class="wl-en"><input type="checkbox" data-wl-en data-src="${src}" data-url="${esc(x.url)}"${en ? " checked" : ""}> 启用</label>${ops}</div>
  </div>`;
}
function renderWlList() {
  if (!WL) return;
  const host = $("wl-list");
  if (!host) return;
  const q = WL.q || "";
  const b = WL.builtin.filter((x) => wlMatch(x, q) && (WL.showHidden || !x.hidden || q));
  const c = WL.custom.filter((x) => wlMatch(x, q));
  let html = "";
  if (WL.tab !== "custom") {
    const hidAll = WL.builtin.filter((x) => x.hidden).length;
    html += `<div class="wl-sec"><div class="wl-sec-head"><b>内置链接</b>`
      + `<span class="wl-sec-sub">系统预设 · 共 ${WL.builtin.length} 条（已隐藏 ${hidAll} 条）· 当前匹配 ${b.length} 条 · 不可删除，只能停用/隐藏</span></div>`;
    if (!b.length) html += `<div class="wl-empty">没有匹配的内置链接</div>`;
    const lim = WL.showAll ? b.length : 80;
    html += `<div class="wl-rows">${b.slice(0, lim).map(wlRowHtml).join("")}</div>`;
    if (b.length > lim) {
      html += `<div class="wl-more"><button type="button" class="btn sm ghost" data-wl-act="showall">显示全部匹配（共 ${b.length} 条）</button>`
        + `<span class="wl-more-tip">继续输入关键字可缩小范围</span></div>`;
    }
    html += `</div>`;
  }
  if (WL.tab !== "builtin") {
    const con = WL.custom.filter((x) => x.enabled !== false).length;
    html += `<div class="wl-sec"><div class="wl-sec-head"><b>用户自定义链接</b>`
      + `<span class="wl-sec-sub">共 ${WL.custom.length} 条 · 启用 ${con} 条 · 可新增 / 编辑 / 删除 / 启停</span>`
      + `<button type="button" class="btn sm ghost wl-add" data-wl-act="add">＋ 新增自定义链接</button></div>`;
    if (!c.length) {
      html += `<div class="wl-empty">${q ? "没有匹配的自定义链接" : "还没有自定义链接，点右上「＋ 新增自定义链接」添加"}</div>`;
    }
    html += `<div class="wl-rows">${c.map(wlRowHtml).join("")}</div></div>`;
  }
  host.innerHTML = html;
  renderWlBatch();
}
function renderWlBatch() {
  if (!WL) return;
  const box = $("wl-batch");
  if (box) {
    const n = WL.sel.size;
    const dis = n ? "" : " disabled";
    box.innerHTML = `<span class="wl-batch-n">已选 <b>${n}</b> 项</span>`
      + `<button type="button" class="btn xs ghost" data-wl-act="ben"${dis}>批量启用</button>`
      + `<button type="button" class="btn xs ghost" data-wl-act="boff"${dis}>批量停用</button>`
      + `<button type="button" class="btn xs ghost" data-wl-act="bdel"${dis} title="只删自定义链接；选中的内置链接会自动跳过（内置不可删）">批量删除（内置项自动跳过）</button>`
      + `<button type="button" class="btn xs ghost" data-wl-act="bclear"${dis}>清空选择</button>`;
  }
  const s = $("wl-stats");
  if (s) s.textContent = wlCurStats();
}
function renderWlEdit() {
  const host = $("wl-edit-host");
  if (!host) return;
  const e = WL && WL.edit;
  if (!e) { host.innerHTML = ""; return; }
  host.innerHTML = `<div class="wl-editform">
    <div class="wl-edit-head"><b>${e.isNew ? "新增自定义链接" : "编辑自定义链接"}</b>`
      + `<span class="wl-sec-sub">URL 填域名或完整网址都行（自动归一成主域）；若域名已在内置链接里，请直接在内置区启用/写备注</span></div>
    <div class="wl-edit-grid">
      <label>URL / 域名<input type="text" id="wl-e-url" value="${esc(e.url || "")}" placeholder="例如 example.com 或 https://example.com/page" autocomplete="off"></label>
      <label>网站名称<input type="text" id="wl-e-name" value="${esc(e.name || "")}" placeholder="例如 我的论坛" autocomplete="off"></label>
      <label>网站大致内容 / 说明<input type="text" id="wl-e-desc" value="${esc(e.desc || "")}" placeholder="例如 同好交流论坛，平时搬运图文帖用" autocomplete="off"></label>
      <label>备注<input type="text" id="wl-e-note" value="${esc(e.note || "")}" placeholder="可编辑备注（仅本地记录）" autocomplete="off"></label>
    </div>
    <div class="wl-edit-foot">
      <label class="wl-en"><input type="checkbox" id="wl-e-en"${e.enabled !== false ? " checked" : ""}> 启用（不勾 = 先记下来但不生效）</label>
      <button type="button" class="btn sm primary" data-wl-act="esave">确定</button>
      <button type="button" class="btn sm ghost" data-wl-act="ecancel">取消</button>
    </div></div>`;
  const bind = (id, key) => {
    const inp = $(id);
    if (inp) inp.oninput = () => { if (WL && WL.edit) { WL.edit[key] = inp.value; WL.dirty = true; } };
  };
  bind("wl-e-url", "url"); bind("wl-e-name", "name");
  bind("wl-e-desc", "desc"); bind("wl-e-note", "note");
  const en = $("wl-e-en");
  if (en) en.onchange = () => { if (WL && WL.edit) { WL.edit.enabled = en.checked; WL.dirty = true; } };
  const f0 = $("wl-e-url");
  if (f0) f0.focus();
}
function wlEditSave() {
  if (!WL || !WL.edit) return;
  const e = WL.edit;
  const h = wlNormHost(e.url);
  if (!h) { toast("URL 不合法", "err", "填域名或完整网址，例如 example.com / https://example.com/x", 4400); return; }
  if (WL.builtin.some((b) => b.url === h)) {
    toast("该域名已在内置链接里", "warn", "内置项不能重复添加为自定义；请在「内置链接」区直接启用或写备注", 5200);
    return;
  }
  if (WL.custom.some((c) => c.url === h && c.url !== e.orig)) {
    toast("自定义链接里已有这个域名", "warn", "直接编辑已有那条即可", 4200);
    return;
  }
  const item = {
    url: h, source: "custom", name: String(e.name || "").trim(), desc: String(e.desc || "").trim(),
    enabled: e.enabled !== false, note: String(e.note || "").trim(), hidden: false,
  };
  if (e.isNew) WL.custom.push(item);
  else {
    const i = WL.custom.findIndex((c) => c.url === e.orig);
    if (i >= 0) WL.custom[i] = item; else WL.custom.push(item);
    if (WL.sel.has(wlKey("custom", e.orig))) { WL.sel.delete(wlKey("custom", e.orig)); WL.sel.add(wlKey("custom", h)); }
  }
  WL.edit = null;
  WL.dirty = true;
  renderWlEdit();
  renderWlList();
  toast("已记下修改", "", "点右下「保存并生效」后才会写入配置并热更新", 2800);
}
function wlAct(act, src, url) {
  if (!WL) return;
  if (act === "add") {
    WL.edit = { isNew: true, url: "", name: "", desc: "", note: "", enabled: true, orig: null };
    renderWlEdit();
    return;
  }
  if (act === "ecancel") { WL.edit = null; renderWlEdit(); return; }
  if (act === "esave") { wlEditSave(); return; }
  if (act === "showall") { WL.showAll = true; renderWlList(); return; }
  if (act === "bclear") { WL.sel.clear(); renderWlList(); return; }
  if (act === "edit") {
    const it = wlFind(src, url);
    if (!it) return;
    WL.edit = {
      isNew: false, url: it.url, name: it.name || "", desc: it.desc || "",
      note: it.note || "", enabled: it.enabled !== false, orig: it.url,
    };
    renderWlEdit();
    return;
  }
  if (act === "del") {
    const it = wlFind(src, url);
    if (!it) return;
    WL.custom = WL.custom.filter((c) => c.url !== url);
    WL.sel.delete(wlKey("custom", url));
    WL.dirty = true;
    renderWlList();
    toast("已删除自定义链接", "", "点「保存并生效」后才会真正移除并热更新", 2800);
    return;
  }
  if (act === "hide") {
    const it = wlFind("builtin", url);
    if (!it) return;
    it.hidden = !it.hidden;
    WL.dirty = true;
    renderWlList();
    return;
  }
  if (act === "ben" || act === "boff") {
    const on = act === "ben";
    let n = 0;
    WL.builtin.forEach((b) => { if (WL.sel.has(wlKey("builtin", b.url))) { b.enabled = on; n++; } });
    WL.custom.forEach((c) => { if (WL.sel.has(wlKey("custom", c.url))) { c.enabled = on; n++; } });
    if (n) { WL.dirty = true; renderWlList(); toast(`已${on ? "启用" : "停用"} ${n} 条`, "", "点「保存并生效」后才会热更新", 2600); }
    return;
  }
  if (act === "bdel") {
    let del = 0, skip = 0;
    WL.custom.forEach((c) => { if (WL.sel.has(wlKey("custom", c.url))) del++; });
    WL.builtin.forEach((b) => { if (WL.sel.has(wlKey("builtin", b.url))) skip++; });
    if (!del) {
      toast("没有可删除的自定义链接", "warn",
        skip ? `选中的 ${skip} 项都是内置链接（内置不可删除，可改为停用/隐藏）` : "先勾选要删除的自定义链接", 4600);
      return;
    }
    if (del > 1 && !window.confirm(`确定删除选中的 ${del} 条自定义链接？（保存并生效后才真正移除）`)) return;
    WL.custom = WL.custom.filter((c) => !WL.sel.has(wlKey("custom", c.url)));
    WL.sel.clear();
    WL.dirty = true;
    renderWlList();
    toast(`已删除 ${del} 条自定义链接`, "", skip ? `内置项 ${skip} 条不可删除、已跳过；点「保存并生效」后热更新` : "点「保存并生效」后热更新", 3600);
  }
}
async function wlSave() {
  if (!WL) return;
  if (WL.edit) { toast("请先完成或取消正在编辑的自定义链接", "warn", "", 3000); return; }
  const items = [];
  WL.builtin.forEach((b) => {
    const note = String(b.note || "").trim();
    if (!b.enabled || b.hidden || note) {
      items.push({ url: b.url, source: "builtin", enabled: b.enabled !== false, hidden: !!b.hidden, note });
    }
  });
  WL.custom.forEach((c) => {
    items.push({
      url: c.url, source: "custom", name: String(c.name || "").trim(), desc: String(c.desc || "").trim(),
      enabled: c.enabled !== false, note: String(c.note || "").trim(),
    });
  });
  const btn = $("wl-save");
  if (btn) { btn.disabled = true; btn.textContent = "保存中…"; }
  try {
    const r = await api("/api/whitelist", { method: "POST", body: JSON.stringify({ items }) });
    if (r.ok === false) { toast("保存失败", "err", r.error || "未知错误", 6000); return; }
    const saved = (r.config && Array.isArray(r.config["link_policy.whitelist"]))
      ? r.config["link_policy.whitelist"] : items;
    S.cfg["link_policy.whitelist"] = saved;
    if (S.savedCfg) S.savedCfg["link_policy.whitelist"] = saved;
    delete S.dirty["link_policy.whitelist"];
    if (r.whitelist) S.wlStats = r.whitelist.stats || null;
    try { renderSectionsKeepScroll(); } catch (e) {}
    syncSaveBar();
    toast("白名单已保存并热更新", "ok",
      (r.whitelist && r.whitelist.summary) ? r.whitelist.summary : "已写入 config.yaml 并记录日志", 4400);
    wlClose();
  } catch (e) {
    toast("保存失败", "err", e.message || "", 6200);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "保存并生效"; }
  }
}

function unitOf(path) {
  const map = {
    "min_interval_minutes": "分钟", "scheduler_tick_seconds": "秒", "score_workers": "线程",
    "max_publish_per_day": "条/天", "max_per_source_per_day": "条/天", "retention_days": "天",
    "ocr.max_images": "张", "ocr.max_side": "px", "ocr.min_chars": "字", "keywords.top": "个",
    "text_only.min_chars": "字", "text_only.cloud_min_share": "分",
    "aggregate.gap_done": "秒", "aggregate.image_wait_gap": "秒",
    "aggregate.join_gap": "秒", "aggregate.max_window": "秒",
    "aggregate.max_parts": "条", "aggregate.max_images": "张",
    "aggregate.context_max_msgs": "条", "aggregate.context_chars": "字",
    "forward.batch_min_merge": "条",
    "screenshot.ocr_chars_below": "字", "screenshot.ocr_boxes_max": "个",
    "screenshot.min_hits": "条", "screenshot.low_cap": "分",
    "screenshot.no_cloud_min_hits": "条",
    "vision_triage.idle_release_s": "秒", "vision_triage.timeout_s": "秒",
    "vision.max_images": "张",
    "offpeak.defer_max_hours": "小时", "offpeak.defer_batch_per_tick": "条/轮",
    "local_model.timeout": "秒", "local_model.max_chars": "字", "local_model.cache_ttl_minutes": "分钟",
    "score_threshold": "分", "offpeak.peak_api_min_share": "分", "offpeak.offpeak_api_min_share": "分",
    "panel.port": "端口", "panel.max_log_lines": "行", "image_send_delay_ms": "毫秒",
    "batch_images_threshold": "张", "batch_flush_minutes": "分钟", "batch_max_items": "条",
    "target_history_count": "条", "dedupe_fuzzy_scan": "条",
    "max_images_per_message": "张", "max_images_publish": "张", "llm_max_images": "张",
    "image_max_side": "px", "forward_batch_nodes": "条/卡",
  };
  return map[path] || "";
}

/* 2026-12-31：有没有配可用的云端模型 API（API 池开着且有地址+key）。
   没配时本地安全预筛是唯一 AI 安全兜底 → 安全预筛黄暴范围锁定全选不可取消。 */
function cloudApiReady() {
  const st = S.status || {};
  const c = st.cloud || {};
  return !!(c.text_key || (c.primary && c.primary.key) || ((st.engine || {}).api_key));
}

function setValue(f, v, fromReset) {
  S.cfg[f.path] = v;
  S.dirty[f.path] = v;
  // 同一项可能同时出现在左栏分节和「Token 消耗」页，两处都要标脏，
  // 否则用户在 Token 页改完，切回左栏看还是旧值、也没「未保存」提示。
  document.querySelectorAll(`.field[data-path="${f.path}"]`)
    .forEach((row) => row.classList.add("dirty"));
  // 及格线一动，每个分类门槛「是否生效」的结论就全变了：
  // 4 分的门槛在 5 分及格线下是假的，在 3 分及格线下是真的。重画一遍，
  // 别让人对着一张已经过期的分类表调参数。
  if (f.path === "score_threshold") renderCats();
  if (fromReset) {
    // 重置后重建这一行，保证控件显示与值一致。两处出现时都重建：
    // 只换第一处的话，Token 页上那个开关会停在旧状态。
    const rows = [...document.querySelectorAll(`.field[data-path="${f.path}"]`)];
    rows.forEach((row) => {
      const fresh = renderField(f);
      fresh.classList.add("dirty");
      row.replaceWith(fresh);
    });
  }
  syncSaveBar();
  if (typeof applyConflicts === "function") applyConflicts();
  if (typeof refreshStrategyConflicts === "function") refreshStrategyConflicts();
}

function syncSaveBar() {
  const n = Object.keys(S.dirty).length + Object.keys(S.catDirty).length;
  const bar = $("savebar");
  bar.classList.toggle("dirty", n > 0);
  $("dirty-count").textContent = n === 0 ? "配置已同步" : `${n} 项未保存`;
  const restart = Object.keys(S.dirty).filter((p) => (S.schema.restart_paths || []).includes(p));
  $("dirty-hint").textContent = n === 0
    ? "改完点保存，绝大部分参数不用重启"
    : (restart.length
      ? `其中 ${restart.length} 项需要重启引擎才生效，其余保存后立即生效`
      : "保存后立即生效，无需重启");
  // 不再 disabled：按钮点不动、又不说明为什么，用户只会以为界面卡死了。
  // 没改动时点它给一句「没有未保存的修改」，比一个死按钮有用。
  const btn = $("btn-save");
  btn.disabled = false;
  btn.classList.toggle("idle", n === 0);
  btn.innerHTML = n === 0 ? "保存并热更新" : `保存 ${n} 项 <span class="kbd">Ctrl+S</span>`;
  const btn2 = $("btn-save-2");
  if (btn2) {
    btn2.disabled = false;
    btn2.classList.toggle("idle", n === 0);
    btn2.textContent = n === 0 ? "保存" : `保存 ${n} 项`;
  }
  $("save-state").textContent = n === 0 ? "配置已同步" : "有未保存修改";
  $("save-state").className = "badge-sm " + (n === 0 ? "" : "warn");
}

/* 2026-12-23 第 21 条：保存后整页重画会把左栏滚动位置打回顶部（页面出现上下位移）。
   凡是「保存 / 同步 / 重新读取 / 提示词回来」触发的重画都走这里：
   重画前记住左栏与右栏当前滚动位置，重画后原样恢复。 */
function _keepScroll(fn) {
  const left = $("sections");
  const leftTop = left ? left.scrollTop : 0;
  const scrollers = [];
  document.querySelectorAll(".log,.cands,.models,.strat-page,.usage-doc,.usage-toc,.pane").forEach((n) => {
    if (n && n.scrollTop) scrollers.push([n, n.scrollTop]);
  });
  try {
    if (typeof fn === "function") fn();
  } finally {
    if (left) left.scrollTop = leftTop;
    scrollers.forEach(([n, t]) => { if (n && n.scrollTop !== t) n.scrollTop = t; });
  }
}
function renderSectionsKeepScroll() {
  _keepScroll(() => { renderSections(); renderCats(); syncSaveBar(); });
}

/* ------------------------------------------------------------------ 分类表 */
function catSafeSet() {
  return new Set(S.schema?.category_safe || []);
}

function renderCats() {
  const host = $("cat-host");
  if (!host) return;
  host.innerHTML = "";
  const safe = catSafeSet();
  const head = el("div", "cat-head");
  head.innerHTML = `<span>分类</span>
    <span title="轮转频率：越高越常轮到。不同分类的分不可比，所以这里不调分，只调「多久轮到一次」。要让某个分类彻底不发，关掉左边的开关。">权重 ⓘ</span>
    <span title="这个分类最低多少分才允许投出去。只能比「及格线」更严，填得比它小不生效。">门槛 ⓘ</span>
    <span class="ch-op"></span>`;
  host.appendChild(head);
  const table = el("div", "cat-table");

  const names = S.catOrder
    .filter((c) => S.cats[c])
    .concat(Object.keys(S.cats).filter((c) => !S.catOrder.includes(c) && !c.startsWith("_")));
  names.forEach((name) => {
    const rule = S.cats[name] || { enabled: false, weight: 0, min_score: 6 };
    const meta = S.catMeta[name] || {};
    const row = el("div", "cat-row" + (rule.enabled ? "" : " off"));
    row.title = (rule.desc || meta.desc || "") + (meta.advice ? "\n建议：" + meta.advice : "");

    const nm = el("div", "cname");
    const lab = el("label", "switch");
    const inp = el("input");
    inp.type = "checkbox";
    inp.checked = !!rule.enabled;
    inp.onchange = () => {
      row.classList.toggle("off", !inp.checked);
      setCat(name, "enabled", inp.checked);
    };
    lab.appendChild(inp);
    lab.appendChild(el("span", "track"));
    nm.appendChild(lab);
    nm.appendChild(el("span", "nm", esc(name)));
    const brief = rule.desc || meta.desc;
    // 2026-12-17：不再写死截 8 个字（「露骨性内容」这种短定义改了也看不出变化）。
    // 完整文字进 DOM，CSS 用省略号截断，悬停 row.title 看全文+建议。
    if (brief) nm.appendChild(el("small", "", esc(String(brief))));
    row.appendChild(nm);

    const w = el("input");
    w.type = "number";
    w.min = 0; w.max = 2; w.step = 0.1;
    w.value = rule.weight;
    w.title = Number(rule.weight) === 0
      ? "权重 0 = 不抢常规名额，等别的分类都没得发时才轮到它。想彻底不发，关掉左边的开关。"
      : "轮转频率：越高越常轮到。它不给内容加分，只决定这个分类多久轮到一次。";
    w.oninput = () => setCat(name, "weight", Number(w.value));
    row.appendChild(w);

    const m = el("input");
    m.type = "number";
    m.min = 0; m.max = 10;
    m.value = rule.min_score;
    m.title = "这个分类自己最低要几分。只能比「及格线」更严，填得比它小不生效——"
      + "想放宽就调低「分数与及格线」那一段。";
    // 「改了没反应」最常见的一种：分类门槛填 4、全局及格线是 5，
    // 实际生效的是 5。数字看着变了，判定一点没动。这里灰掉 + 说明白。
    const _base = Number(S.dirty["score_threshold"] ?? S.cfg["score_threshold"] ?? 5) || 0;
    const _ms = Number(rule.min_score);
    if (rule.min_score !== null && rule.min_score !== undefined && _ms < _base) {
      m.classList.add("weak");
      m.title += `\n⚠ 现在填的 ${_ms} 比及格线 ${_base} 还低，这个值不生效（分类只能更严，不能更松）。`;
    }
    m.oninput = () => setCat(name, "min_score", Math.round(Number(m.value)));
    row.appendChild(m);

    // 含义 / 判定口径：以前面板上只有「名字 + 权重 + 门槛」，想调一句措辞只能改 yaml
    // 或者删了重建。desc 进提示词的「含义」图例，rule 进「判定口径」段——这两行
    // 直接决定模型怎么认这个分类，改不了，分类就只能靠名字硬猜。
    const edit = el("button", "cedit", "✎");
    edit.title = "改「含义」和「判定口径」（会写进提示词）";
    edit.onclick = () => toggleCatEdit(row, name);

    // 安全分类锁死：删掉它，提示词里「这类 <= 1 分」的口径就没了，模型会给高分放行
    const isSafe = safe.has(name);
    const del = el("button", "cdel" + (isSafe ? " locked" : ""), isSafe ? "🔒" : "×");
    del.title = isSafe
      ? "安全分类不能删。删掉它，提示词里「这类内容 <= 1 分」的判定口径就一起没了，"
        + "模型会把擦边内容归到「搞笑」给高分。不想让它参与转发，把它的开关关掉即可。"
      : "删除这个分类";
    if (!isSafe) del.onclick = () => removeCat(name);

    const ops = el("div", "cat-ops");
    ops.appendChild(edit);
    ops.appendChild(del);
    row.appendChild(ops);

    table.appendChild(row);
  });

  const add = el("button", "btn sm ghost", "+ 新增分类");
  add.onclick = () => showCatAdd(table);
  table.appendChild(add);
  host.appendChild(table);

  const badge = document.querySelector('.section[data-sec="categories"] .badge');
  if (badge) badge.textContent = names.length;
}

/* 分类的「含义 / 判定口径」编辑器：点 ✎ 在金行下面摊开一块，改完保存即写进分类配置。
   这两项不是可有可无的注释——desc 会拼进提示词的「含义」图例，rule 会拼进「判定口径」段，
   云端和本地模型共用同一份。面板上改不了，用户就只能去手改 config.yaml。 */
function toggleCatEdit(row, name) {
  const opened = row.nextElementSibling;
  if (opened && opened.classList.contains("cat-edit") && opened.dataset.cat === name) {
    opened.remove();
    return;
  }
  // 同时只开一个：17 个分类全摊开能把面板拉成好几屏，改完一个再改下一个更顺手。
  document.querySelectorAll(".cat-edit").forEach((n) => n.remove());

  const rule = S.cats[name] || {};
  const meta = S.catMeta[name] || {};
  const box = el("div", "cat-edit");
  box.dataset.cat = name;

  const dLab = el("label", "ce-lab");
  dLab.appendChild(el("span", "ce-k", "含义"));
  const dI = el("input", "ce-input");
  dI.value = rule.desc || meta.desc || "";
  dI.maxLength = 120;
  dI.placeholder = "一句话说清这个分类指什么（写进提示词图例）";
  dLab.appendChild(dI);

  const rLab = el("label", "ce-lab");
  rLab.appendChild(el("span", "ce-k", "判定口径"));
  const rI = el("textarea", "ce-ta");
  rI.rows = 4;
  rI.value = rule.rule || meta.rule || "";
  rI.maxLength = 400;
  rI.placeholder = "什么情况算这类、给几分。留空 = 用内置口径。";
  rLab.appendChild(rI);

  const bar = el("div", "ce-bar");
  bar.appendChild(el("span", "ce-hint",
    "含义不能空——空描述模型认不出这个分类，永远不会选它。判定口径留空 = 恢复内置。"));
  const ok = el("button", "btn sm primary", "保存");
  const no = el("button", "btn sm ghost", "取消");
  bar.appendChild(ok);
  bar.appendChild(no);

  box.appendChild(dLab);
  box.appendChild(rLab);
  box.appendChild(bar);

  ok.onclick = () => {
    const d = String(dI.value || "").trim();
    if (!d) {
      dI.focus();
      return toast("含义不能空", "warn", `否则模型不知道「${name}」指什么，永远不会选它`, 5000);
    }
    setCat(name, "desc", d.slice(0, 120));
    // 留空 = 用内置口径：存空串，后端那句 `own or CATEGORY_RULES[...]` 会自动回落。
    setCat(name, "rule", String(rI.value || "").trim().slice(0, 400));
    renderCats();
    syncSaveBar();
    toast(`已改「${name}」`, "ok", "点底部「保存」或右上角「保存并热更新」才真正写进配置", 4200);
  };
  no.onclick = () => box.remove();

  row.after(box);
  dI.focus();
}

function removeCat(name) {
  const refs = [];
  if ((S.cfg["batch_categories"] || []).includes(name)) refs.push("参与攒批的分类");
  let msg = `删除分类「${name}」？\n\n历史候选里归到这个分类的条目会退回默认权重，已经发出去的内容不受影响。`;
  if (refs.length) msg += `\n\n关联项也会一起清理：${refs.join("、")}。`;
  if (!confirm(msg)) return;
  delete S.cats[name];
  S.catDirty[name] = null;
  // 关联项不能留悬空引用：删了分类却把名字留在攒批列表里，
  // 配置里一直挂着这个名字，下次排查会以为见鬼了。
  if (refs.includes("参与攒批的分类")) {
    setValue({ path: "batch_categories" }, (S.cfg["batch_categories"] || []).filter((x) => x !== name));
  }
  renderCats();
  syncSaveBar();
  if (refs.length) toast(`已删「${name}」`, "ok", `同时移出：${refs.join("、")}`, 4000);
}

function showCatAdd(table) {
  const old = table.querySelector(".cat-add");
  if (old) { old.querySelector(".cn-name").focus(); return; }
  const box = el("div", "cat-add");
  const nameI = el("input", "cn-name");
  nameI.placeholder = "分类名";
  const descI = el("input", "cn-desc");
  descI.placeholder = "一句描述（必填，会写进提示词图例）";
  const ruleI = el("input", "cn-rule");
  ruleI.placeholder = "判定口径（可选）：什么情况算这个分类、给几分";

  const opts = el("div", "cn-opts");
  const wWrap = el("label", "cn-num");
  wWrap.innerHTML = `<span>权重</span>`;
  const wI = el("input");
  wI.type = "number"; wI.min = 0; wI.max = 2; wI.step = 0.1; wI.value = 1;
  wWrap.appendChild(wI);
  const mWrap = el("label", "cn-num");
  mWrap.innerHTML = `<span>门槛</span>`;
  const mI = el("input");
  mI.type = "number"; mI.min = 0; mI.max = 10; mI.value = 5;
  mI.placeholder = "继承";
  mI.title = "这个分类自己最低要几分。留空 = 跟及格线一致；"
    + "填得比及格线小不生效（分类只能更严，不能更松）。";
  mWrap.appendChild(mI);
  const bWrap = el("label", "cn-batch");
  const bI = el("input");
  bI.type = "checkbox";
  bWrap.appendChild(bI);
  bWrap.appendChild(document.createTextNode(" 参与攒批"));
  bWrap.title = "勾上会同时写进「参与攒批的分类」，多张图可以合成一条再发";
  // 「只有图才有意义」：以前这张名单写死在代码里（二次元图/表情包/影视截图），
  // 新加一个只有图才成立的分类（漫画、截图集）没法声明，纯文字消息里也会
  // 冒出一个注定选不中的选项，模型偶尔真去选它。
  const iWrap = el("label", "cn-batch");
  const iI = el("input");
  iI.type = "checkbox";
  iWrap.appendChild(iI);
  iWrap.appendChild(document.createTextNode(" 只有图才有意义"));
  iWrap.title = "勾上之后，纯文字消息不会把这个分类当候选（漫画、截图集这类选它）；"
    + "不勾 = 纯文字也认这个分类";
  opts.appendChild(wWrap);
  opts.appendChild(mWrap);
  opts.appendChild(bWrap);
  opts.appendChild(iWrap);

  const btns = el("div", "cn-btns");
  const ok = el("button", "btn sm primary", "添加");
  const no = el("button", "btn sm ghost", "取消");
  btns.appendChild(ok);
  btns.appendChild(no);

  const doAdd = () => {
    const n = nameI.value.trim().replace(/[|,，、\s]/g, "");
    if (!n) return toast("分类名不能空", "warn");
    if (n.startsWith("_")) return toast("名字不能以下划线开头（那是内部键）", "warn");
    if (S.cats[n]) return toast(`「${n}」已经存在`, "warn");
    const d = descI.value.trim().slice(0, 60);
    if (!d) {
      descI.focus();
      return toast("描述必须填", "warn", "没有描述，模型不知道「" + n + "」指什么，永远不会用它", 6000);
    }
    const mv = mI.value.trim();
    S.cats[n] = {
      enabled: true,
      weight: Number(wI.value) || 0,
      // 留空 = 继承及格线。以前空值会写成 0，等于「这个分类没有门槛」，
      // 单尺之后 0 会被及格线顶住，看着没差，但配置里留个假 0 会让人看不懂。
      min_score: mv === "" ? null : Math.round(Number(mv) || 0),
      desc: d,
    };
    const rule = ruleI.value.trim().slice(0, 200);
    if (rule) S.cats[n].rule = rule;
    if (iI.checked) S.cats[n].image_only = true;
    S.catDirty[n] = S.cats[n];
    if (bI.checked) {
      const cur = S.cfg["batch_categories"] || [];
      if (!cur.includes(n)) setValue({ path: "batch_categories" }, cur.concat(n));
    }
    renderCats();
    syncSaveBar();
    toast(`已加分类「${n}」`, "ok",
      bI.checked ? "已同时加入攒批；点保存后生效" : "点保存后模型才会开始用它", 4000);
  };
  ok.onclick = doAdd;
  descI.onkeydown = (e) => { if (e.key === "Enter") ruleI.focus(); };
  ruleI.onkeydown = (e) => { if (e.key === "Enter") doAdd(); };
  nameI.onkeydown = (e) => { if (e.key === "Enter") descI.focus(); };
  no.onclick = () => box.remove();

  box.appendChild(nameI);
  box.appendChild(descI);
  box.appendChild(ruleI);
  box.appendChild(opts);
  box.appendChild(btns);
  table.appendChild(box);
  nameI.focus();
}

function setCat(name, key, val) {
  S.cats[name] = Object.assign({ enabled: true, weight: 1, min_score: 5 }, S.cats[name] || {});
  S.cats[name][key] = val;
  S.catDirty[name] = S.cats[name];
  if (typeof refreshStrategyConflicts === "function") refreshStrategyConflicts();
  syncSaveBar();
}

/* ------------------------------------------------------------------ 保存 */
/* 第 9 条（2026-12-19）：会放宽拦截/进入敏感判定的配置项，保存前弹窗提醒；
   可勾选「以后这类操作不再提示」——按「配置路径 + 目标值」/「分类+开启」分别记住，
   只对同一种操作生效，其他风险操作仍会弹。 */
const RISK_ACK_KEY = "shicurator.riskAck.v1";
function _riskAckSet() {
  try { return new Set(JSON.parse(localStorage.getItem(RISK_ACK_KEY) || "[]")); } catch (e) { return new Set(); }
}
function _riskAckSave(set) {
  try { localStorage.setItem(RISK_ACK_KEY, JSON.stringify(Array.from(set).slice(-300))); } catch (e) {}
}
function _fieldMeta(path) {
  const secs = (S.schema && S.schema.sections) || [];
  for (const s of secs) for (const f of (s.fields || [])) if (f.path === path) return f;
  return null;
}
function _showVal(v) {
  if (Array.isArray(v)) return v.length ? v.join("、") : "（空）";
  if (v === true) return "开";
  if (v === false) return "关";
  return String(v === null || v === undefined ? "（空）" : v);
}
function _riskItems() {
  const acked = _riskAckSet();
  const out = [];
  const saved = S.savedCfg || {};
  Object.keys(S.dirty || {}).forEach((p) => {
    const f = _fieldMeta(p);
    if (!f || !f.risk) return;
    const nv = S.dirty[p], ov = saved[p];
    if (JSON.stringify(nv) === JSON.stringify(ov)) return;
    const key = "cfg:" + p + ":" + (Array.isArray(nv) ? nv.join("|") : String(nv));
    if (acked.has(key)) return;
    out.push({ key, label: f.label || p, change: _showVal(ov) + " → " + _showVal(nv), risk: f.risk });
  });
  const savedCats = S.savedCats || {};
  Object.keys(S.catDirty || {}).forEach((name) => {
    const oldRule = savedCats[name] || {}, newRule = S.cats[name] || {};
    if (!!oldRule.enabled === !!newRule.enabled) return;
    const risk = ((S.schema && S.schema.category_risk) || {})[name];
    if (!risk) return;
    if (!newRule.enabled) return;            // 只提醒「打开」；关闭只会更严，不属放宽风险
    const key = "cat:" + name + ":on";
    if (acked.has(key)) return;
    out.push({ key, label: "分类开关 · " + name, change: "关 → 开", risk });
  });
  return out;
}
function showRiskModal(items) {
  return new Promise((resolve) => {
    const mask = el("div", "");
    mask.style.cssText = "position:fixed;inset:0;z-index:9999;background:rgba(0,0,0,.62);display:flex;align-items:center;justify-content:center;";
    const box = el("div", "");
    box.style.cssText = "background:#1b1f27;color:#e8ecf3;max-width:580px;width:calc(100% - 32px);max-height:82vh;overflow:auto;border-radius:10px;padding:18px 20px;box-shadow:0 10px 40px rgba(0,0,0,.55);font-size:13px;line-height:1.65;";
    const hd = el("div", "", "⚠ 风险提醒");
    hd.style.cssText = "font-size:16px;font-weight:700;margin-bottom:8px;color:#ffb454;";
    box.appendChild(hd);
    box.appendChild(el("div", "", "以下操作会放宽对应模块对内容的拦截 / 判定，每一条都写明了具体影响，请确认后再继续："));
    const ack = [];
    items.forEach((it) => {
      const card = el("div", "");
      card.style.cssText = "margin:10px 0;padding:10px 12px;border:1px solid #3a4250;border-radius:8px;background:#141820;";
      card.appendChild(el("div", "", "<b>" + esc(it.label) + "</b> <span style=\"color:#8b98a8\">（" + esc(it.change) + "）</span>"));
      const rk = el("div", "", esc(it.risk));
      rk.style.cssText = "margin-top:4px;color:#ffd28a;";
      card.appendChild(rk);
      const lab = el("label");
      lab.style.cssText = "display:flex;gap:6px;align-items:center;margin-top:6px;color:#aab6c6;cursor:pointer;";
      const cb = el("input"); cb.type = "checkbox";
      lab.appendChild(cb); lab.appendChild(el("span", "", it.ackText || "以后执行这类操作时不再提示"));
      card.appendChild(lab);
      box.appendChild(card);
      ack.push([cb, it.key]);
    });
    const foot = el("div", "", "提醒：把违规或敏感内容转发到群里等同于对外公开发布，可能承担相应法律责任，也可能触发平台风控、群聊限制或账号处罚。");
    foot.style.cssText = "margin-top:10px;padding:8px 10px;border-radius:6px;background:rgba(255,180,84,.08);color:#ffcf8a;font-size:12px;";
    box.appendChild(foot);
    const bar = el("div", "");
    bar.style.cssText = "display:flex;justify-content:flex-end;gap:10px;margin-top:14px;";
    const mk = (text, bg, fg) => {
      const b = el("button", "", text);
      b.type = "button";
      b.style.cssText = "padding:6px 16px;border-radius:6px;border:none;cursor:pointer;background:" + bg + ";color:" + fg + ";";
      return b;
    };
    const cancel = mk("取消", "#39414d", "#dfe6ef");
    const okb = mk("我已了解，继续", "#c2410c", "#ffffff");
    cancel.onclick = () => { mask.remove(); resolve({ ok: false, ack: [] }); };
    okb.onclick = () => { mask.remove(); resolve({ ok: true, ack: ack.filter((x) => x[0].checked).map((x) => x[1]) }); };
    bar.appendChild(cancel); bar.appendChild(okb);
    box.appendChild(bar);
    mask.appendChild(box);
    document.body.appendChild(mask);
  });
}
/* 单项敏感操作的统一入口：同一 key 记过「不再提示」就直接放行，不重复弹窗。 */
async function _askRiskOne(key, label, change, risk, ackText) {
  if (_riskAckSet().has(key)) return { ok: true, ack: [] };
  const res = await showRiskModal([{ key, label, change, risk, ackText }]);
  if (res.ok && res.ack.length) {
    const set = _riskAckSet();
    res.ack.forEach((k) => set.add(k));
    _riskAckSave(set);
  }
  return res;
}
/* 必拦规则：说明按规则名 + 这条到底拦什么来写，不套通用句。 */
function _hardRiskText(r, action, word, isB) {
  const name = r.name || r.code || "这条规则";
  const what = String(r.what || r.desc || "").replace(/[。.\s]+$/, "");
  const tail = "转发违规内容等同于对外公开发布，可能承担相应法律责任，也可能引发平台风控、群聊限制或账号处罚。";
  if (action === "off") {
    return `关闭「${name}」必拦规则后，`
      + (what ? `命中该规则的内容（${what}）` : "命中这条规则的内容")
      + `不再直接拦截（不下图、不留档、不隔离），会继续进入后续判定并可能被转发到群聊；${tail}`;
  }
  return `在「${name}」规则里${isB ? "停用" : "删掉"}词「${word}」后，只命中这个词的内容不再按本规则直接拦截，`
    + `会继续进入后续判定并可能被转发到群聊；${tail}`;
}
/* 词库（含广告词表）：按词库名 + 命中后的处理写，换词库就换一条说明。 */
function _lexWordRiskText(label, kind, w, isB) {
  const st = LEX.status[kind] || {};
  const happen = String(((st.doc || {}).happen) || "").replace(/[。.\s]+$/, "");
  let effect;
  if (kind === "ad") effect = "只命中这个词的广告不再被直接丢弃（0 token 放行）";
  else if (happen) effect = `不再按「${label}」这张表处理（原规则：${happen}）`;
  else effect = `不再按「${label}」这张表处理`;
  return `在「${label}」词库里${isB ? "停用" : "删掉"}词「${w}」后，${effect}，`
    + `可能让原本会被处理的内容照常进入判定甚至群聊；转发违规内容等同于对外公开发布，可能承担相应法律责任，也可能引发平台风控、群聊限制或账号处罚。`;
}

async function save() {
  const n = Object.keys(S.dirty).length + Object.keys(S.catDirty).length;
  if (!n) {
    toast("没有未保存的修改", "ok", "左侧参数改完会自动记成「待保存」，那时再点这一下", 2600);
    return;
  }
  const risky = _riskItems();
  if (risky.length) {
    const res = await showRiskModal(risky);
    if (!res.ok) { toast("已取消保存", "", "", 2200); return; }
    if (res.ack.length) {
      const set = _riskAckSet();
      res.ack.forEach((k) => set.add(k));
      _riskAckSave(set);
    }
  }
  // 搜索 API 列表保存前提醒（不阻止保存）：地址非 http(s) / requireKey 留空 / DeepSeek 说明
  if (Object.prototype.hasOwnProperty.call(S.dirty || {}, "search.apis")) {
    try {
      const sw = _searchApiWarnings(S.dirty["search.apis"]);
      if (sw.length) {
        toast("搜索 API 列表提醒", "warn",
          sw.slice(0, 3).join("；") + (sw.length > 3 ? ` 等 ${sw.length} 项` : ""), 7000);
      }
    } catch (e) { /* 校验失败不影响保存 */ }
  }
  await _saveNow();
}

async function _saveNow() {
  const btn = $("btn-save");
  btn.disabled = true;
  // 2026-12-19 第 9 条：自己这笔保存会触发后端 config 事件（SSE 往往比 POST 响应先到）。
  // 以前事件到达时 dirty 还没清、S.cfg 还是旧值 → 判成「配置在别处被改了」并弹提示让人去重新读取。
  // 现在保存期间把 config 事件先收着，响应回来后按新配置对齐，不再弹这个冤枉提示。
  _cfgSaving = true;
  _cfgPendingEvt = null;
  const patch = Object.assign({}, S.dirty);
  // targets 在 schema 里是 targetlist，提交数组即可
  const body = { patch };
  if (Object.keys(S.catDirty).length) {
    body.categories = S.cats;
    // 整体替换：没在 S.cats 里的分类就是被删了。
    // 不带这个标记的话后端只做「逐项覆盖」，面板上删了等于白删。
    body.categories_mode = "replace";
  }
  try {
    const r = await api("/api/config", { method: "POST", body: JSON.stringify(body) });
    if (r.target_policies !== undefined) {
      S.targetPolicies = r.target_policies || {};
      S.tpDoc = JSON.parse(JSON.stringify(S.targetPolicies));
    }
    S.tpErrors = r.target_policy_errors || [];
    if (r.cfg_hash) S.cfgHash = r.cfg_hash;
    S.dirty = {}; S.catDirty = {};
    document.querySelectorAll(".field.dirty").forEach((f) => f.classList.remove("dirty"));
    if (r.config) S.cfg = r.config;
    if (r.categories) S.cats = r.categories;
    S.savedCfg = JSON.parse(JSON.stringify(S.cfg || {}));
    S.savedCats = JSON.parse(JSON.stringify(S.cats || {}));
    // 保存后按服务端归一化后的值重画一遍：越界值被夹回、多行列表被清洗等都会立刻显示真实生效值。
    try { renderSectionsKeepScroll(); } catch (e) {}
    // 2026-12-29：词库/必拦规则已改走统一草稿，保存后刷新词表状态（去掉各卡单独的保存按钮）
    if (Object.keys(patch).some((k) => k.startsWith("lex.") || k.startsWith("sensitive.hard_")
        || k === "sensitive.rule_vlm_review")) {
      try { await loadLex(true); } catch (e) {}
    }
    if (typeof renderTokenPage === "function" && $("token-page")) { try { renderTokenPage(); } catch (e) {} try { if (typeof renderAuditPage === "function") renderAuditPage(); } catch (e) {} }
    if (body.categories) {
      // 分类的含义 / 判定口径改了，右边「内置提示词」里那两段是按分类拼出来的，
      // 不重画就还是旧文案，用户会以为「左边改了右边没跟着变」。
      // 补充提示词草稿（LEX.draft）和编辑稿草稿（LEX.builtinDraft）都会保留。
      try { await loadLex(true); } catch (e) {}
    }
    // 保存期间收到的 config 事件（包括自己这笔的回推）：静默对齐，不弹「在别处被改」。
    _cfgSaving = false;
    if (_cfgPendingEvt) {
      const d = _cfgPendingEvt;
      _cfgPendingEvt = null;
      try {
        if (d.config && JSON.stringify(d.config) !== JSON.stringify(S.cfg || {})) {
          S.cfg = d.config;
          if (d.categories) S.cats = d.categories;
          S.savedCfg = JSON.parse(JSON.stringify(S.cfg || {}));
          S.savedCats = JSON.parse(JSON.stringify(S.cats || {}));
          renderSectionsKeepScroll();
        }
      } catch (e) { /* 静默 */ }
    }
    if (r.status) { S.status = r.status; renderPills(); }
    syncSaveBar();
    if (typeof refreshStrategyConflicts === "function") refreshStrategyConflicts();
    const restart = r.restart || [];
    const rg = r.regated || {};
    // 门槛变了会顺带重判池子：把「捞回了几条」说清楚，
    // 否则用户只看到候选数字跳了一下，不知道是自己改的门槛起了作用。
    // 一条都没捞回时更要说：多半是被某个分类自己更严的 min_score 压着，
    // 光降总及格线不会动，得连分类那条一起降——不说明就是「改了没反应」。
    let gateMsg = "";
    if (rg.revived) {
      gateMsg = `；门槛变化 → ${rg.revived} 条低分捞回待投`;
    } else if (rg.demoted) {
      gateMsg = `；门槛提高 → ${rg.demoted} 条待投不再够线，已退回低分档（没删）`;
    } else if (rg.stuck && Object.keys(rg.stuck).length) {
      const who = Object.entries(rg.stuck).sort((a, b) => b[1] - a[1]).slice(0, 3)
        .map(([c, n]) => `${c}(${n}条)`).join("、");
      gateMsg = `；门槛变了但没捞回：${who} 的分类门槛比及格线 ${rg.base} 更严`;
    } else if (rg.closed) {
      gateMsg = `；门槛变了，但 ${rg.closed} 条都在关着的分类里，先开分类`;
    }
    if (r.staged_pending) {
      gateMsg += `；中转群还有 ${r.staged_pending} 条待确认，可在「隔离区」一次合并转发`;
    }
    if (restart.length) {
      toast(`已保存，${r.changed.length} 项立即生效${gateMsg}`, "warn",
        `需要重启才生效：${restart.join("、")}`, 7000);
    } else {
      toast(`已热更新 ${r.changed.length} 项参数${gateMsg}`, "ok",
        "下一秒的调度就会用新参数", 3500);
    }
    refreshStats();
  } catch (e) {
    _cfgSaving = false;
    _cfgPendingEvt = null;
    const pe = (e.data && e.data.policy_errors) || [];
    if (pe.length) {
      S.tpErrors = pe;
      toast("目标群策略格式有误，未保存", "err", pe.slice(0, 8).join("\n"), 10000);
      const card = document.getElementById("tp-card");
      if (card && S._tpRedraw) { S.tpMode = "source"; S._tpRedraw(); }
    } else {
      toast("保存失败", "err", e.message, 8000);
    }
    btn.disabled = false;
  }
}

async function reloadConfig() {
  if (Object.keys(S.dirty).length && !confirm("有未保存的修改，确定丢弃并从 config.yaml 重新读取？")) return;
  try {
    const r = await api("/api/read_config", { method: "POST", body: "{}" });
    S.cfg = r.config; S.cats = r.categories; S.dirty = {}; S.catDirty = {};
    S.savedCfg = JSON.parse(JSON.stringify(S.cfg || {}));
    S.savedCats = JSON.parse(JSON.stringify(S.cats || {}));
    renderSectionsKeepScroll();
    if (typeof refreshStrategyConflicts === "function") refreshStrategyConflicts();
    if (r.status) { S.status = r.status; renderPills(); }
    toast("已从 config.yaml 重新读取", "ok");
  } catch (e) {
    toast("读取失败", "err", e.message);
  }
}

/* ------------------------------------------------------------------ 仪表盘 */
// 单尺之后没有「新鲜度/信息量/乐子」三条维度了，这里改成「这条为什么发得出去」：
// 分数、该分类的门槛、超线多少。门槛前端能自己算（和 shicurator.effective_floor 同一口径）。
function effFloor(cat) {
  // 及格线只有一个来源：score_threshold（面板「分数与及格线」段）。
  // 以前读的是 share.threshold，那是旧的及格线字段，引擎从来没读过它，
  // 于是面板上改门槛、后端不认账。现在两边都认这一个。
  const base = Number(S.cfg["score_threshold"] ?? 5) || 0;
  const ms = (S.cats[cat] || {}).min_score;
  return ms === null || ms === undefined ? base : Math.max(base, Number(ms) || 0);
}

function renderGauge(c) {
  if (!c) return;
  // 单尺之后 score 是唯一的分数；share 是老列，兜底用，避免历史数据没值时仪表盘归零
  const share = Number(c.score ?? c.share ?? 0);
  const frac = Math.max(0, Math.min(1, share / 10));
  const len = 219.9;
  const arc = $("g-arc");
  arc.setAttribute("stroke-dasharray", `${(frac * len).toFixed(1)} 220`);
  arc.setAttribute("opacity", frac > 0.01 ? "1" : "0");
  $("g-needle").setAttribute("transform", `rotate(${-90 + frac * 180} 84 88)`);
  $("g-val").innerHTML = `${share.toFixed(1)}<small>/10</small>`;
  const cat = c.category || "—";
  // 仪表盘标题只放「分类 · 引擎名」：引擎列历史上可能被拼过回退说明（全角括号）、
  // heuristic(...) 用半角括号，这里统一在第一个括号前截断；完整文案进 title 悬停。
  const engFull = String(c.engine || "");
  const engShort = engFull.split(/[（(]/)[0].trim();
  $("g-cap").textContent = cat + (engShort ? " · " + engShort : "");
  $("g-cap").title = cat + (engFull ? " · " + engFull : "")
    + ((c.local && c.local.engine_note) ? "\n" + c.local.engine_note : "");

  const floor = effFloor(c.category);
  const margin = share - floor;
  $("d-cat").textContent = cat;
  $("d-floor").textContent = floor.toFixed(1);
  $("d-margin").textContent = (margin >= 0 ? "+" : "") + margin.toFixed(1);
  $("b-cat").style.width = `${Math.min(100, share * 10)}%`;
  $("b-floor").style.width = `${Math.min(100, floor * 10)}%`;
  // 超线那条不按绝对分画，否则 6 分和 9 分看着都满。3 分余量就画满。
  $("b-margin").style.width = `${Math.max(0, Math.min(100, (margin / 3) * 100))}%`;
  $("gauge-tag").textContent = c.ts ? `${c.ts} 最新` : "最近一条";
  const kws = (c.keywords || []).slice(0, 4);
  // 2026-12-27 21:30 用户要求：仪表盘这里不要再显示长理由（reason 那一大段）：
  // 有高频词就显示词，没有就固定显示说明句；理由/判定依据去候选卡片/隔离区看。
  $("d-legend").innerHTML = kws.length
    ? kws.map((k) => `<span class="kw hot">${esc(k)}</span>`).join(" ")
    : esc("同一条内容只有一个分，门槛取「及格线」和「分类门槛」里更严的那个。");
  S.latest = c;
}

async function refreshStats() {
  if (document.hidden) return;   // 2026-12-31 第 6 条：后台标签页不轮询
  try {
    const r = await api("/api/stats");
    S.stats = r.stats || {};
    S.metrics = r.metrics || {};
    S.status = r.status || S.status;
    // 第 4 条：配置在别处被改了（QQ 控制台 / 导入 / 另一标签页）→ 把 token 页和
    // 左栏参数同步过来。有未保存草稿时不动，避免把用户正在改的值冲掉。
    if (r.cfg_hash && S.cfgHash && r.cfg_hash !== S.cfgHash
        && !Object.keys(S.dirty || {}).length && !Object.keys(S.catDirty || {}).length) {
      S.cfgHash = r.cfg_hash;
      try {
        const b = await api("/api/bootstrap");
        S.schema = b.schema || S.schema;
        S.conflicts = b.conflicts || S.conflicts;
        S.tokenGroups = b.token_groups || S.tokenGroups;
        S.auditGroups = b.audit_groups || S.auditGroups;
        S.targetPolicies = b.target_policies || {};
        S.tpErrors = b.target_policy_errors || [];
        S.tpDoc = JSON.parse(JSON.stringify(S.targetPolicies));
        if (b.strategies) S.strat = b.strategies;
        S.cfg = b.config || S.cfg;
        S.savedCfg = JSON.parse(JSON.stringify(S.cfg || {}));
        S.cats = b.categories || S.cats;
        S.savedCats = JSON.parse(JSON.stringify(S.cats || {}));
        S.catMeta = (b.schema && b.schema.category_meta) || S.catMeta;
        S.cfgHash = b.cfg_hash || S.cfgHash;
        renderSectionsKeepScroll();
        if (typeof refreshStrategyConflicts === "function") refreshStrategyConflicts();
        if (typeof renderTokenPage === "function" && $("token-page")) renderTokenPage();
        if (typeof renderAuditPage === "function" && $("audit-page")) renderAuditPage();
        if (typeof renderLex === "function") { try { renderLex(); } catch (e) {} }
      } catch (e) { /* 静默 */ }
      updateTokenKpis();
    }
    renderPills();
    renderKPIs();
    renderHist();
    renderKw();
    if (r.stats?.latest) renderGauge(r.stats.latest);
    // 第 16 条：候选队列改成滚动分页 + 全量搜索后，不再每 5 秒用最近 15 条冲掉已加载的列表。
    if (r.stats?.recent && !S.candPaged) {
      S.cands = r.stats.recent;
      S.candTotal = Math.max(S.candTotal || 0, S.cands.length);
      renderCands();
    }
    // 2026-12-31：已加载的候选卡也要跟着真实状态走 —— publish 跳过（改 dup_target 等）后
    // 以前卡片一直停在旧的「达标待投 · 排队等投放轮次」，看着像跳过了还赖在待投队列里。
    if (S.tab === "cands" && S.cands.length) refreshCandStatuses();
    updateTokenKpis();
    renderBanner();
    // 云端模型段的探活结果跟着 stats 刷新（只读后端缓存，不额外打接口）
    const _cp = $("cloud-probe");
    if (_cp) paintCloudProbe(_cp);
    // 时段范围跟着日志文件刷新（日志变长/清理后可选范围自动更新）
    try { if (typeof applyLogWinBounds === "function") applyLogWinBounds(); } catch (_) {}
  } catch (e) { /* 静默，别用错误弹窗淹没日志 */ }
}

/* 2026-12-29：攒批进度卡片（KPI 第四格）+ Token 页同款一栏，共用一份后端快照。 */
function renderBatchKpi() {
  const elV = $("k-batch"), elS = $("k-batch-sub");
  if (!elV || !elS) return;
  const bp = (S.stats || {}).batch_progress || {};
  if (!bp.enabled) {
    elV.innerHTML = `—<small>张</small>`;
    elS.textContent = bp.why || "未开启攒批";
    elV.title = "";
    return;
  }
  const imgs = Number(bp.images || 0), items = Number(bp.items || 0);
  elV.innerHTML = `${fmtInt(imgs)}<small>张</small>`;
  const cats = (bp.cats_now || []).join("、") || "暂无";
  elV.title = `攒批中 ${items} 条｜阈值 ${bp.threshold} 张｜最长等待 ${bp.flush_min} 分钟｜` +
    `攒批分类：${(bp.cats || []).join("、") || "—"}｜当前有货分类：${cats}` +
    (bp.gate_ok === false ? `｜暂停：${bp.why || "不在可投时段"}` : "");
  if (items > 0) {
    const parts = [`距触发还差 ${Number(bp.need || 0)} 张`, `剩余等待 ${Number(bp.remain_min || 0)} 分`];
    if ((bp.cats_now || []).length) parts.push(`分类：${cats}`);
    if (bp.gate_ok === false) parts.push("不在可投时段，已暂停");
    else if (bp.ready) parts.push("已到点，下一轮触发");
    elS.textContent = parts.join(" · ");
  } else {
    elS.textContent = `暂无待攒 · 阈值 ${bp.threshold} 张 / 最长 ${bp.flush_min} 分`;
  }
}

function renderKPIs() {
  const st = S.stats || {};
  const today = st.today || {};
  $("k-pub").innerHTML = `${fmtInt(today.published)}<small>条</small>`;
  // 待投 = 真的点得动的那部分；库里剩下的 pending 单独说明，免得数字和实际对不上
  const _pendRaw = Number(st.pending_raw ?? st.pending ?? 0);
  const _pendBad = Math.max(0, _pendRaw - Number(st.pending || 0) - Number(st.batched || 0));
  // 攒批分类（二次元/三次元图）不参与单条投放，单独报数——
  // 混进「待投」会变成「显示 2 条待投、实际只发 1 条」。
  const _batch = Number(st.batched || 0);
  // 投放闸门：时间窗写错时，那一行会被忽略 → 等于「不限时段」，全天都在发。
  // 不在状态条上说一句，用户会以为限了时段、实际在裸奔。
  const gate = S.status?.gate || S.status?.engine?.gate || {};
  const gateNote = (gate.bad_windows?.length)
    ? ` · 时段写错 ${gate.bad_windows.length} 行（按全天发）`
    : (gate.allowed === false ? ` · ${gate.why}` : "");
  // 「先发中转 / 只发中转群」任一开着时，达标内容只会进中转群，永远不会自己到目标群。
  // 这个状态以前面板上完全看不出来，人只会觉得「一条都没发出去」。
  const stageNote = (S.cfg.stage_first || S.cfg.staging_only)
    ? ` · 只进中转（等人工放行）` : "";
  // 热聊避让：目标群消息速率超阈值时内容会被压住，状态条上说一句，别让人以为卡死了。
  const hotNote = S.status?.hot_chat ? ` · ${S.status.hot_chat}` : "";
  const _today = st.today || {};
  const _pubSplit = `投放细分：图片 ${fmtInt(_today.pub_images)} 张 / 文字 ${fmtInt(_today.pub_texts)} 条`
    + ` · 云端分析：图 ${fmtInt(_today.cloud_images)} 张 / 文字 ${fmtInt(_today.cloud_texts)} 字`
    + ` · 云端有效输出 ${fmtInt(_today.cloud_out_chars)} 字`;
  $("k-pub-sub").textContent = `上限 ${fmtInt(S.cfg.max_publish_per_day)} 条 · 待投 ${fmtInt(st.pending)} 条`
    + (_batch ? ` · 攒批 ${fmtInt(_batch)} 条` : "")
    + (_pendBad ? `（另有 ${fmtInt(_pendBad)} 条未达标）` : "")
    + stageNote + gateNote + hotNote;
  const _kps = $("k-pub-split");
  if (_kps) _kps.textContent = _pubSplit;
  const avg = today.avg_share;
  $("k-share").innerHTML = `${avg != null ? Number(avg).toFixed(1) : "—"}<small>/10</small>`;
  const _extra = Number(st.staged || 0) + Number(st.quarantined || 0);
  const _agg = Number(st.agg_pending || 0);
  // 「门口丢弃」：源群里收到了、但没进判分流程的条数（空消息/重复/太短…）。
  // 以前这些一律静默，用户只能觉得「消息老漏，日志还没记录」。鼠标悬停看按群明细。
  const _drops = S.metrics?.drops || {};
  let _dropN = 0;
  const _dropLines = [];
  for (const [g, detail] of Object.entries(_drops)) {
    if (!detail || typeof detail !== "object") continue;
    const pairs = Object.entries(detail);
    const sub = pairs.reduce((a, [, v]) => a + (Number(v) || 0), 0);
    _dropN += sub;
    _dropLines.push(`${g}：${sub} 条（${pairs.map(([k, v]) => `${k} ${v}`).join("、")}）`);
  }
  $("k-share-sub").textContent = `今日入库 ${fmtInt(today.scored)} 条 · 挂起 ${fmtInt(st.deferred)} 条`
    + (_agg ? ` · 连发缓冲 ${fmtInt(_agg)} 组` : "")
    + (_extra ? ` · 待确认 ${fmtInt(_extra)} 条` : "")
    + (_dropN ? ` · 门口丢弃 ${fmtInt(_dropN)} 条` : "");
  $("k-share-sub").title = _dropN
    ? "本次运行里没进判分流程的消息：\n" + _dropLines.join("\n")
    : "";
  // 账单已从面板移除：这一格换成「待你处理」——隔离区 + 中转群里等你点头的条数，
  // 比「今天花了多少钱」更用得上（钱的问题由本地日志兜着，不用天天看）。
  const _todo = Number(st.quarantined || 0) + Number(st.staged || 0);
  $("k-cost").innerHTML = `${fmtInt(_todo)}<small>条</small>`;
  $("k-cost-sub").textContent = `隔离 ${fmtInt(st.quarantined)} · 中转待放行 ${fmtInt(st.staged)}`;
  $("k-cost").title = "隔离区里的内容不会自动发出去；中转群里的等你点「发到目标群」。";
  // 2026-12-29：这一格原来是「省下的 token」估算（不准确，已去掉）→ 改成攒批进度，
  // 数据来自后端 batch_progress（和 digest_tick 同口径，刷新/重启不丢）。
  renderBatchKpi();
  S.spark.push(Number(today.published || 0));
  if (S.spark.length > 30) S.spark.shift();
}

function renderHist() {
  const hist = S.stats?.share_hist || [];
  const host = $("hist");
  host.innerHTML = "";
  const max = Math.max(1, ...hist);
  for (let i = 0; i < 10; i++) {
    const v = hist[i] || 0;
    const b = el("div", "hb" + (i >= 6 ? " hot" : ""));
    b.style.height = `${Math.max(2, (v / max) * 56)}px`;
    b.title = `${i}–${i + 1} 分：${v} 条`;
    host.appendChild(b);
  }
  $("hist-total").textContent = `${fmtInt(hist.reduce((a, b) => a + b, 0))} 条 / 今日`;
  const cats = S.stats?.cats || [];
  const host2 = $("catbars");
  host2.innerHTML = "";
  const cmax = Math.max(1, ...cats.map((c) => c.n));
  cats.slice(0, 4).forEach((c) => {
    const row = el("div", "catbar");
    row.innerHTML = `<span class="cn" title="${esc(c.category)}">${esc(c.category)}</span>
      <span class="cb"><i style="width:${(c.n / cmax) * 100}%"></i></span>
      <span class="cv">${c.n}</span>`;
    host2.appendChild(row);
  });
  if (!cats.length) host2.innerHTML = `<div class="catbar"><span class="cn">暂无</span></div>`;
}

function renderKw() {
  const kws = S.stats?.keywords || [];
  const host = $("kwcloud");
  if (!host) return;
  host.innerHTML = "";
  if (S.stats && S.stats.kw_panel === false) {
    host.innerHTML = `<span class="kw">关键词显示已关闭（配置 → 关键词 · 面板显示关键词）</span>`;
    return;
  }
  kws.slice(0, 16).forEach((k, i) => {
    host.appendChild(el("span", "kw" + (i < 4 ? " hot" : ""), esc(k.word || k) + (k.n ? ` ${k.n}` : "")));
  });
  if (!kws.length) host.innerHTML = `<span class="kw">关键词会在识别到图内文字后出现</span>`;
  // 单行不换行：排到卡片右边界之外（放不下的整词）就不再显示，空出的行高留给候选队列
  const hr = host.getBoundingClientRect();
  if (hr.width > 0) {
    let cut = false;
    Array.from(host.children).forEach((c) => {
      if (cut) { c.style.display = "none"; return; }
      const cr = c.getBoundingClientRect();
      if (cr.right > hr.right + 0.5) { cut = true; c.style.display = "none"; }
    });
  }
}
let _kwRz = null;
window.addEventListener("resize", () => { clearTimeout(_kwRz); _kwRz = setTimeout(renderKw, 120); });

/* ------------------------------------------------------------------ 日志 */
/* 面板保活：「页面无操作后仍保活（分钟）」的落点。
   >0 时，闲置超过这么多分钟就断开 SSE，有人动一下再连回来。
   本机面板不缺这一点 CPU，但长期挂在后台的页面每秒都在 appendLog、重排版，
   低配机器上能拖出卡顿；这个参数以前只写在配置里，没有任何代码读它。 */
let _idleTimer = null, _slept = false, _lastWake = 0;

function _idleMinutes() {
  const v = Number(S.cfg["panel.keep_awake_minutes"] ?? 0);
  return Number.isFinite(v) && v > 0 ? v : 0;
}

function _armIdle() {
  const mins = _idleMinutes();
  if (_idleTimer) { clearTimeout(_idleTimer); _idleTimer = null; }
  if (!mins) return;
  _idleTimer = setTimeout(() => {
    if (S.es) { S.es.close(); S.es = null; }
    if (!_slept) {
      _slept = true;
      toast("面板休眠", "warn", `已 ${mins} 分钟没操作，实时日志先停了；动一下鼠标就接回来`, 5000);
    }
  }, mins * 60000);
}

function _wake() {
  // mousemove 一秒能来几十次，每次重建定时器太浪费；2 秒一次足够准
  const now = Date.now();
  if (now - _lastWake > 2000) { _lastWake = now; _armIdle(); }
  if (_slept) { _slept = false; connect(); }
}

function connect() {
  if (S.es) { try { S.es.close(); } catch (e) { /* 已经关了 */ } }
  const es = new EventSource("/api/stream");
  S.es = es;
  es.onmessage = (ev) => {
    let msg;
    try { msg = JSON.parse(ev.data); } catch (e) { return; }
    if (msg.type === "log") appendLog(msg.data);
    else if (msg.type === "event") handleEvent(msg.data);
    else if (msg.type === "hello") {
      if (msg.data?.status) { S.status = msg.data.status; renderPills(); }
      if (msg.data?.metrics) S.metrics = msg.data.metrics;
    }
  };
  es.onerror = () => {
    if (S.es === es) S.es = null;
    try { es.close(); } catch (e) { /* ignore */ }
    setTimeout(() => { if (!_slept) connect(); }, 4000);
  };
}

let _logSkipped = false;      // 2026-12-31 第 6 条：不在日志页/页面隐藏时只留内存，不建 DOM
let _logUnloaded = false;
let _candsUnloaded = false;
const _idleTimers = {};
const _IDLE_UNLOAD_MS = 10 * 60 * 1000;   // 离开页签 10 分钟没用 → 卸载 DOM 与缓存，回来再按需加载

function appendLog(item) {
  if (item && item._k == null) item._k = ++_logSeq;
  S.logs.push(item);
  if (S.logs.length > 900) S.logs.shift();
  // 2026-12-31 第 6 条：用户不在日志页或标签页在后台时，不往隐藏的 #log 里堆 DOM 节点；
  // 只保留最近 200 行在内存，回到日志页时再一次性补画。
  if (S.tab !== "log" || document.hidden) {
    if (S.logs.length > 200) S.logs = S.logs.slice(-200);
    _logSkipped = true;
    const _lc = $("log-cnt");
    if (_lc) _lc.textContent = `${S.logs.length} 行（后台）`;
    return;
  }
  // 历史搜索/时间窗模式下不往页面追加：搜索结果是某一页的快照，
  // 实时流继续刷会顶乱页码。缓存照常暖着，回「实时跟随」能接上。
  if (_logHist.on) {
    $("log-cnt").textContent = `${S.logs.length} 行（后台）`;
    return;
  }
  const host = $("log");
  if (host.querySelector(".empty")) host.innerHTML = "";
  const line = buildLine(item);
  host.appendChild(line);
  // 2026-12-29：往上加载过更早日志时，保留那些行，只裁最老的（上限=700+更早行数）
  const _cap = 700 + (_liveOld.n || 0);
  while (host.childElementCount > _cap) {
    const fc = host.firstElementChild;
    if (!fc) break;
    if (fc.dataset && fc.dataset.line !== undefined) _liveOld.n = Math.max(0, (_liveOld.n || 0) - 1);
    fc.remove();
  }
  $("log-cnt").textContent = _liveCntText();
  $("log-count").textContent = String(S.logs.length);
  if (S.q) syncLogNav();
  if (!S.logPaused && host.scrollHeight - host.scrollTop - host.clientHeight < 120) {
    host.scrollTop = host.scrollHeight;
  }
}

function buildLine(item, noFilter) {
  const ln = el("div", "ln " + (item.level || "info"));
  ln.dataset.level = item.level || "info";
  if (item._k != null) ln.dataset.k = String(item._k);
  let text = esc(item.text || "");
  text = text.replace(/(\d{1,2}\s*分)/g, '<span class="hl">$1</span>');
  text = text.replace(/(#[^\s#|]+)/g, '<span class="tagk">$1</span>');
  ln.innerHTML = `<span class="t">${esc(item.ts || "")}</span><span class="m">${text}</span>`;
  ln.dataset.raw = (item.text || "").toLowerCase();
  ln.dataset.ts = item.ts || "";
  if (!noFilter && !lineVisible(ln, item)) ln.classList.add("hide");
  // 搜索态下新来的日志也要带上高亮，不然「搜着搜着新条目没标」
  if (S.q && (item.text || "").toLowerCase().includes(S.q)) {
    const m = ln.querySelector(".m");
    if (m) smMark(m, S.q);
  }
  return ln;
}

function lineVisible(node, item) {
  if (S.level !== "all" && (item.level || "info") !== S.level) return false;
  if (S.q && !(item.text || "").toLowerCase().includes(S.q)) return false;
  return true;
}

let _logNav = null;
let _logSeq = 0;
let _logSearchTimer = 0;
function syncLogNav() {
  if (!_logNav) return;
  if (!S.q) { _logNav.clear(); return; }
  const marks = [];
  document.querySelectorAll("#log .ln").forEach((ln) => {
    if (ln.classList.contains("hide")) return;
    ln.querySelectorAll("mark.sm-hl").forEach((m) => marks.push(m));
  });
  _logNav.set(marks, true);
}

function applyLogFilter() {
  const marks = [];
  // 2026-12-29：按节点自己的 data-level / data-raw 过滤（往上加载的更早日志不在 S.logs 里，
  // 以前用 S.logs[i] 取不到就跳过，分级 tab 对更早日志不生效）
  document.querySelectorAll("#log .ln").forEach((ln) => {
    const item = { level: ln.dataset.level || "info", text: ln.dataset.raw || "" };
    const show = lineVisible(ln, item);
    ln.classList.toggle("hide", !show);
    const m = ln.querySelector(".m");
    if (!m) return;
    smClear(m);
    if (show && S.q) smMark(m, S.q).forEach((x) => marks.push(x));
  });
  if (_logNav) _logNav.set(marks, !!S.q);
  _logFilterTs = performance.now();
  _syncLogMode();
}

/* 日志区当前处于哪种状态：实时筛选 / 历史结果 / 上下文 —— 决定哪些行可点 */
function _syncLogMode() {
  const host = $("log");
  if (!host) return;
  const searching = !!(S.q && !_logHist.on);
  host.classList.toggle("search-on", searching);
  host.classList.toggle("hist-on", !!(_logHist.on && !_logHist.ctx));
}

/* ---- 日志历史搜索 + 时间窗（2026-12-26）----
   以前搜索框只能筛内存里最近几百行，「好像搜索是假的」。
   现在关键词或时间窗一动就走 /api/log_search 全量搜日志文件：
   · 时间窗：最近 N 分钟 / 今天 / 自定义起止，过大自动被后端夹到 7 天
   · 只筛显示结果，不改日志保留策略
   · 关键词 + 分级 tab + 时间窗 + 分页一起生效；第 1 页是最新的
   · 只有关键词没选窗口时，默认按「最近 24 小时」搜（避免全文件大海捞针） */
const _logHist = { on: false, page: 1, pages: 1, total: 0, busy: false, loading: false, items: [], r: null, ctx: false };
let _logLastTop = 0;
let _logWheelTs = 0;   // 2026-12-29：最近一次滚轮时间，用来区分「滚轮上滑」和「拖动滚动条」
let _logFilterTs = 0;
// 2026-12-29：实时日志也能向上拖到顶继续加载更早的日志（从日志文件补，含 打分/拦截/错误 三个分级 tab）
const _liveOld = { on: false, cursor: null, more: true, loading: false, n: 0 };

function _liveCntText() {
  const host = $("log");
  const n = host ? host.querySelectorAll(".ln").length : S.logs.length;
  return (_liveOld.n > 0) ? `${n} 行（含更早 ${_liveOld.n} 行）` : `${S.logs.length} 行`;
}

/* 2026-12-29：第二行只保留翻页/匹配条（时段筛选去掉后那行原本只剩个孤零零的「时段」label）；
   没搜索时整行隐藏，免得多出一条空行。 */
function _setLogNav(on) {
  const nav = $("log-page-nav");
  if (nav) nav.hidden = !on;
  const row = $("log-nav-row");
  if (row) row.hidden = !on;
}
function _logHistInfoText() {
  const more = _logHist.page < _logHist.pages ? " · 上滑加载更早" : "";
  return `第 ${_logHist.page}/${_logHist.pages} 页 · ${_logHist.total} 条匹配${more} · 点任意一条看上下文`;
}

function logWinMode() {
  // 2026-12-28 第 16 条：去掉时间窗口，有搜索词/在历史搜索里就按「日志保存范围内全量」查。
  if (_logHist.on || S.q) return { mode: "sel", w: "all" };
  return { mode: "live" };
}

/* ---- 日志时段选择器（2026-12-27 改版）----
   日期+时间选起止，可选范围 = 日志文件里真实保存的起止时间（后端 /api/log_range
   读文件首末行）：保存时间之外的选不到也设不了，避免「选了半天搜不到」。
   默认仍是实时跟随；改了起止框就自动切到历史搜索。 */
function _logDateStr(v) { return String(v || "").replace(" ", "T").slice(0, 16); }
function syncLogLiveBtn() {
  const b = $("log-live-btn");
  if (!b) return;
  const live = logWinMode().mode === "live";
  b.classList.toggle("primary", live);
  b.title = live ? "正在实时跟随（改上面的起止时间可查历史）" : "回到实时跟随：新日志继续往下滚";
}
function _logWinDayWarn() {
  const st = $("log-ts-start"), en = $("log-ts-end"), w = $("log-day-warn");
  if (!st || !en || !w) return;
  const a = st.value, b = en.value;
  if (!a || !b) { w.hidden = true; return; }
  const rg = S._logRange || {};
  const lo = _logDateStr(rg.start), hi = _logDateStr(rg.now || rg.end);
  const msgs = [];
  if (lo && a < lo) msgs.push(`开始早于日志保存起点（${lo.replace("T", " ")}），已按起点夹取`);
  if (hi && b > hi) msgs.push("结束晚于当前时间，已按当前夹取");
  if (a > b) msgs.push("开始晚于结束，已自动对调");
  if (msgs.length) { w.textContent = msgs.join(" · "); w.hidden = false; } else { w.hidden = true; }
}
async function applyLogWinBounds() {
  const st = $("log-ts-start"), en = $("log-ts-end");
  if (!st || !en) return;
  let rg = S._logRange;
  if (!rg) {
    try { rg = await api("/api/log_range"); S._logRange = rg; } catch (e) { rg = null; }
  }
  if (rg) {
    const lo = _logDateStr(rg.start), hi = _logDateStr(rg.now || rg.end);
    if (lo) { st.min = lo; en.min = lo; }
    if (hi) { st.max = hi; en.max = hi; }
  }
  _logWinDayWarn();
}

function _fmtLocal(d) {
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`;
}

function renderLiveLogs() {
  const host = $("log");
  host.innerHTML = "";
  _liveOld.on = false; _liveOld.cursor = null; _liveOld.more = true; _liveOld.n = 0; _liveOld.loading = false;
  const items = S.logs.slice(-700);
  if (!items.length) {
    host.innerHTML = `<div class="empty">还没有日志。引擎跑起来后，这里会像黑窗口一样刷屏 —— 但好看得多。</div>`;
  } else {
    items.forEach((it) => host.appendChild(buildLine(it)));
  }
  $("log-cnt").textContent = `${S.logs.length} 行`;
  $("log-count").textContent = String(S.logs.length);
  if (S.q) { applyLogFilter(); }
  host.scrollTop = host.scrollHeight;
  _logLastTop = host.scrollTop;
  _syncLogMode();
}

/* 2026-12-29：实时日志（全部 / 打分 / 拦截 / 错误）向上拖滚动条到顶 → 从日志文件补更早日志接在上面。
   首次用当前最上面那条的 ts+原文做锚点定位文件行号，之后按游标 before=<行号> 续翻。
   滚轮上滑保持当前看到的那行不动；拖动滚动条到顶则停在新加载的最顶，让更早的日志露出来。 */
async function loadOlderLive() {
  if (_logHist.on || S.q || _liveOld.loading) return false;
  if (_liveOld.on && !_liveOld.more) return false;
  const host = $("log");
  if (!host) return false;
  _liveOld.loading = true;
  const byWheel = (performance.now() - _logWheelTs) < 500;
  try {
    const p = new URLSearchParams();
    if (S.level !== "all") p.set("level", S.level);
    p.set("limit", "200");
    if (_liveOld.on && _liveOld.cursor != null) {
      p.set("before", String(_liveOld.cursor));
    } else {
      const first = host.querySelector(".ln");
      if (first) {
        p.set("anchor_ts", first.dataset.ts || "");
        p.set("anchor_text", first.dataset.raw || "");
      }
    }
    const r = await api("/api/log_more?" + p.toString());
    if (_logHist.on) return false;
    const older = r.items || [];
    if (!older.length) {
      _liveOld.on = true; _liveOld.more = false;
      return false;
    }
    const prevH = host.scrollHeight, prevTop = host.scrollTop;
    const frag = document.createDocumentFragment();
    older.forEach((it) => {
      const ln = buildLine(it, true);
      ln.dataset.line = String(it.line);
      frag.appendChild(ln);
    });
    host.insertBefore(frag, host.firstChild);
    _liveOld.n += older.length;
    _liveOld.on = true;
    _liveOld.cursor = Number(older[0].line);
    _liveOld.more = !!r.more;
    if (S.level !== "all") applyLogFilter();
    $("log-cnt").textContent = _liveCntText();
    $("log-count").textContent = String(S.logs.length);
    host.scrollTop = byWheel ? (prevTop + (host.scrollHeight - prevH)) : 0;
    _logLastTop = host.scrollTop;
    return true;
  } catch (e) {
    return false;
  } finally {
    _liveOld.loading = false;
  }
}

function enterLogLive() {
  if (!_logHist.on) return;
  _logHist.on = false;
  _logHist.ctx = false;
  _logHist.items = [];
  _setLogNav(false);
  const cb = $("log-ctx-back");
  if (cb) cb.hidden = true;
  if (_logNav) _logNav.clear();
  renderLiveLogs();
}

function renderLogSearch(r) {
  const host = $("log");
  _logHist.r = r;
  _logHist.items = r.items || [];
  _logHist.ctx = false;
  host.innerHTML = "";
  _logHist.items.forEach((it, i) => {
    const ln = buildLine(it);
    ln.dataset.hist = String(i);
    host.appendChild(ln);
  });
  if (!_logHist.items.length) {
    host.innerHTML = `<div class="empty">这个范围里没搜到匹配的日志。试着放宽时间窗或换关键词。</div>`;
  }
  _setLogNav(true);
  const cb = $("log-ctx-back");
  if (cb) cb.hidden = true;
  $("log-page-info").textContent = _logHistInfoText();
  $("log-page-prev").disabled = _logHist.page >= _logHist.pages;
  $("log-page-next").disabled = _logHist.page <= 1;
  const notes = [];
  if (r.clamped) notes.push(r.clamped_msg || "时间窗超出日志保存范围，已自动夹取");
  if (r.truncated) notes.push("命中过多，只保留最新 5000 条");
  if (r.truncated_scan) notes.push("日志很长，只扫了最近 20 万行");
  $("log-cnt").textContent = `${r.total} 条匹配${notes.length ? "（" + notes.join("；") + "）" : ""}`;
  if (_logNav) _logNav.clear();
  // 2026-12-29：还有更早的页时先落到最底（最新一条），这样一上来就能向上拖滚动条加载更早的日志
  host.scrollTop = (_logHist.page < _logHist.pages) ? host.scrollHeight : 0;
  _logLastTop = host.scrollTop;
  _syncLogMode();
}

/* 2026-12-29：历史搜索态向上拖滚动条到顶 → 自动加载更早一页并接在上面（无限上滚）。
   不再需要手动点「‹」；加载时保持当前看到的那条不动，点条目看上下文的 data-hist 下标同步顺移。 */
async function loadOlderLogs() {
  if (!_logHist.on || _logHist.ctx || _logHist.busy || _logHist.loading) return false;
  if (_logHist.page >= _logHist.pages) return false;
  _logHist.loading = true;
  const byWheel = (performance.now() - _logWheelTs) < 500;   // 触发瞬间判定：滚轮上滑 vs 拖动滚动条
  try {
    const p = new URLSearchParams();
    if (S.q) p.set("q", S.q);
    if (S.level !== "all") p.set("level", S.level);
    p.set("page", String(_logHist.page + 1));
    p.set("window", "all");
    const r = await api("/api/log_search?" + p.toString());
    if (!_logHist.on || _logHist.ctx) return false;
    const older = r.items || [];
    if (!older.length) {   // 更早的没了：直接把页码拉满，避免滚动时反复请求
      _logHist.page = _logHist.pages;
      $("log-page-prev").disabled = true;
      $("log-page-info").textContent = _logHistInfoText();
      return false;
    }
    const host = $("log");
    const prevH = host.scrollHeight, prevTop = host.scrollTop;
    const base = older.length;
    host.querySelectorAll(".ln[data-hist]").forEach((ln) => {
      ln.dataset.hist = String(Number(ln.dataset.hist) + base);
    });
    const frag = document.createDocumentFragment();
    older.forEach((it, i) => {
      const ln = buildLine(it);
      ln.dataset.hist = String(i);
      frag.appendChild(ln);
    });
    host.insertBefore(frag, host.firstChild);
    const combined = older.concat(_logHist.items || []);
    _logHist.items = combined;
    if (_logHist.r) _logHist.r.items = combined;
    _logHist.page = r.page;
    _logHist.pages = r.pages;
    _logHist.total = r.total;
    $("log-page-info").textContent = _logHistInfoText();
    $("log-page-prev").disabled = _logHist.page >= _logHist.pages;
    $("log-page-next").disabled = _logHist.page <= 1;
    // 新内容加在上面：
    // · 滚轮上滑：把滚动位置往下垫回同样高度，眼前这屏不跳，继续滚轮即可看更早的；
    // · 拖动滚动条：用户是冲着「到顶看更早」来的，垫回去会像什么都没发生（滑块还弹回中段），
    //   所以直接停在最顶，把刚加载的更早日志露出来。
    host.scrollTop = byWheel ? (prevTop + (host.scrollHeight - prevH)) : 0;
    _logLastTop = host.scrollTop;
    return true;
  } catch (e) {
    return false;
  } finally {
    _logHist.loading = false;
  }
}

/* 把某条日志滚到日志区中间（不用拖滚动条慢慢找） */
function _centerLogLine(ln, smooth) {
  const host = $("log");
  if (!host || !ln) return;
  const hr = host.getBoundingClientRect(), lr = ln.getBoundingClientRect();
  const top = host.scrollTop + (lr.top - hr.top) - Math.max(24, (host.clientHeight - lr.height) / 2);
  try { host.scrollTo({ top: Math.max(0, top), behavior: smooth ? "smooth" : "auto" }); }
  catch (e) { host.scrollTop = Math.max(0, top); }
  ln.classList.add("jump", "flash");
  setTimeout(() => ln.classList.remove("flash"), 1900);
}

/* 实时筛选态：点一条搜索结果 → 清掉筛选、回到完整实时日志，定位到这一条并高亮（前后文一起看） */
function jumpToLiveLine(k) {
  if (!k) return;
  S.q = "";
  const inp = $("log-search");
  if (inp) {
    inp.value = "";
    const sb = inp.closest(".sbox");
    if (sb) sb.classList.remove("has");
  }
  if (_logNav) _logNav.clear();
  clearTimeout(_logSearchTimer);
  renderLiveLogs();
  const host = $("log");
  const target = host.querySelector(`.ln[data-k="${String(k).replace(/"/g, '\\"')}"]`);
  if (!target) { toast("这条日志已经被顶掉了", "warn", "实时日志只保留最近几百行，再搜一次试试", 4500); return; }
  _centerLogLine(target, true);
}

/* 历史搜索态：点一条结果 → 读日志文件里这一行前后各 40 行，渲染成上下文视图 */
async function showLogContext(item) {
  if (!item) return;
  const p = new URLSearchParams();
  p.set("ts", item.ts || "");
  p.set("text", item.text || "");
  try {
    const r = await api("/api/log_context?" + p.toString());
    if (r.ok === false) {
      toast("看不了上下文", "warn", r.error || "日志文件里已经找不到这一行", 5000);
      return;
    }
    renderLogContext(r);
  } catch (e) {
    toast("读取上下文失败", "err", String((e && e.message) || e), 5000);
  }
}

function renderLogContext(r) {
  const host = $("log");
  host.innerHTML = "";
  (r.items || []).forEach((it) => {
    const ln = buildLine(it, true);           // 上下文里不要按关键词筛掉别的行
    if (it.hit) { ln.classList.add("jump"); ln.title = "你点的那条日志"; }
    host.appendChild(ln);
  });
  _logHist.ctx = true;
  _setLogNav(true);
  const cb = $("log-ctx-back");
  if (cb) cb.hidden = false;
  $("log-page-info").textContent = `上下文 · 上 ${r.before || 0} 行 / 下 ${r.after || 0} 行`;
  $("log-page-prev").disabled = true;
  $("log-page-next").disabled = true;
  if (_logNav) _logNav.clear();
  _syncLogMode();
  const hit = host.querySelector(".ln.jump");
  if (hit) _centerLogLine(hit, false);
  else host.scrollTop = 0;
}

/* 暂停/继续（实时跟随用）：任何「跳回最新」的操作都要顺手把跟随恢复 */
function _setLogPaused(p) {
  S.logPaused = !!p;
  const b = $("btn-pause");
  if (b) {
    b.textContent = S.logPaused ? "继续" : "暂停";
    b.classList.toggle("primary", S.logPaused);
  }
}

/* 一键清空日志搜索框（✕ / Esc / 跳到实时位置后都用它） */
function clearLogSearch(keepView) {
  clearTimeout(_logSearchTimer);
  S.q = "";
  const inp = $("log-search");
  if (inp) {
    inp.value = "";
    const sb = inp.closest(".sbox");
    if (sb) sb.classList.remove("has");
  }
  if (_logNav) _logNav.clear();
  if (logWinMode().mode === "sel") {
    if (!keepView) runLogSearch(1);
  } else if (!keepView) {
    applyLogFilter();
  }
}

/* 回到最新实时日志：退出历史/上下文/筛选，恢复跟随（不暂停），滚到底 */
function jumpToLiveLog() {
  if (_logHist.on) {
    const w = $("log-window");
    if (w) w.value = "live";
    if (typeof syncLogLiveBtn === "function") syncLogLiveBtn();
    enterLogLive();
  }
  if (S.q) clearLogSearch(true);
  applyLogFilter();
  _setLogPaused(false);
  const host = $("log");
  if (host) host.scrollTop = host.scrollHeight;
}

async function runLogSearch(page = 1) {
  const { mode, w } = logWinMode();
  if (mode === "live") { enterLogLive(); return; }
  if (_logHist.busy) return;
  _logHist.busy = true;
  try {
    const p = new URLSearchParams();
    if (S.q) p.set("q", S.q);
    if (S.level !== "all") p.set("level", S.level);
    p.set("page", String(page));
    p.set("window", "all");   // 2026-12-28：不再按时间窗裁剪，保存范围全查
    const r = await api("/api/log_search?" + p.toString());
    _logHist.on = true;
    _logHist.page = r.page; _logHist.pages = r.pages; _logHist.total = r.total;
    renderLogSearch(r);
  } catch (e) {
    toast("日志搜索失败", "err", String((e && e.message) || e), 6000);
  } finally {
    _logHist.busy = false;
  }
}

async function stopCurator() {
  const ok = window.confirm(
    "确定停止搬史？\n\n" +
    "· 不再接收新消息，也不再投放\n" +
    "· 正在发的那一条会发完，状态落库\n" +
    "· 程序会退出，面板随即关闭\n" +
    "· 参数和记录都保留，下次启动照常读取\n\n" +
    "重新开始：双击「启动搬屎.bat」"
  );
  if (!ok) return;
  const btn = $("btn-stop");
  btn.disabled = true;
  btn.textContent = "正在停止…";
  try {
    const r = await api("/api/action", { method: "POST", body: JSON.stringify({ action: "stop" }) });
    toast(r.title || "正在停止", "ok", r.message || "", 8000);
  } catch (e) {
    btn.disabled = false;
    btn.textContent = "停止搬史";
    toast("停止失败", "err", String((e && e.message) || e), 8000);
  }
}

function showStoppedMask(reason) {
  const el0 = $("stopped-mask");
  if (!el0) return;
  $("stopped-reason").textContent = reason
    ? `程序已优雅退出（${reason}）：不再接收新消息，也不会再投放。`
    : "程序已优雅退出：不再接收新消息，也不会再投放。";
  el0.hidden = false;
}

/* 别的入口（QQ 控制台 / 手改 config.yaml / 另一标签页）改了参数 → 后端推 config 事件，带完整配置。
   2026-12-19 第 9 条：不再让用户「手动刷新 / 重新读取」——
     · 自己保存触发的回推（保存进行中/刚保存完）直接忽略，不弹「配置在别处被改了」；
     · 页面没有未保存草稿 → 整页按新配置自动重画（含 token 页、提示词编辑页）；
     · 页面有未保存草稿 → 只同步「没在草稿里的项」，草稿原样保留，不弹警告也不丢用户的输入。 */
let _cfgSaving = false;
let _cfgPendingEvt = null;

function syncConfigFromServer(d) {
  if (!d || !d.config) return;
  if (_cfgSaving) { _cfgPendingEvt = d; return; }
  let same = false;
  try { same = JSON.stringify(d.config) === JSON.stringify(S.cfg || {}); } catch (e) { same = false; }
  const dirtyN = Object.keys(S.dirty || {}).length + Object.keys(S.catDirty || {}).length;
  if (same && !dirtyN) return;
  const n = (d.changed || []).length;
  if (dirtyN) {
    // 合并而不是覆盖：外部改的项生效，草稿里的项保留用户正在改的值。
    const incoming = Object.assign({}, d.config || {});
    const merged = Object.assign({}, incoming);
    Object.keys(S.dirty || {}).forEach((p) => { merged[p] = S.cfg[p]; });
    S.savedCfg = JSON.parse(JSON.stringify(incoming));
    S.cfg = merged;
    if (d.target_policies !== undefined) {
      S.targetPolicies = d.target_policies || {};
      S.tpErrors = d.target_policy_errors || [];
      if (!Object.prototype.hasOwnProperty.call(S.dirty || {}, "target_policy")) {
        S.tpDoc = JSON.parse(JSON.stringify(S.targetPolicies));
      }
    }
    if (d.categories) {
      const cats = Object.assign({}, d.categories);
      Object.keys(S.catDirty || {}).forEach((name) => { cats[name] = S.cats[name]; });
      S.savedCats = JSON.parse(JSON.stringify(d.categories));
      S.cats = cats;
    }
    try { renderSectionsKeepScroll(); } catch (e) { /* 面板还没画先跳过 */ }
    if (typeof refreshStrategyConflicts === "function") refreshStrategyConflicts();
    toast("配置已自动同步", "ok",
      `已应用外部修改的 ${n || "若干"} 项，你未保存的 ${dirtyN} 项原样保留（不用手动刷新）`, 4500);
    return;
  }
  S.cfg = d.config || {};
  if (d.categories) S.cats = d.categories;
  if (d.target_policies !== undefined) {
    S.targetPolicies = d.target_policies || {};
    S.tpErrors = d.target_policy_errors || [];
    S.tpDoc = JSON.parse(JSON.stringify(S.targetPolicies));
  }
  S.savedCfg = JSON.parse(JSON.stringify(S.cfg));
  S.savedCats = JSON.parse(JSON.stringify(S.cats || {}));
  try { renderSectionsKeepScroll(); } catch (e) { /* 面板还没画先跳过 */ }
  if (typeof refreshStrategyConflicts === "function") refreshStrategyConflicts();
  if (typeof renderTokenPage === "function" && $("token-page")) { try { renderTokenPage(); } catch (e) {} try { if (typeof renderAuditPage === "function") renderAuditPage(); } catch (e) {} }
  if (typeof renderLex === "function") { try { renderLex(); } catch (e) {} }
  if (n) toast(`配置已同步（${n} 项）`, "ok", "来自 QQ 控制台 / 配置文件，页面已自动刷新", 3500);
}

function handleEvent(ev) {
  const d = ev.data || {};
  if (ev.kind === "score") {
    renderGauge({
      share: d.share, score: d.score, category: d.category, engine: d.engine,
      keywords: d.keywords, reason: d.reason, why: d.why, ts: ev.ts,
    });
    upsertCand(d);
  } else if (ev.kind === "publish") {
    const kp = $("k-pub");
    if (kp) kp.innerHTML = `${fmtInt(Number((S.stats.today?.published || 0)) + 1)}<small>条</small>`;
    refreshStats();
  } else if (ev.kind === "config") {
    syncConfigFromServer(d);
    refreshStats();
  } else if (ev.kind === "quarantine") {
    // 审核群指令（/发 /毙 /隔离 …）改完隔离区状态后，面板要跟着刷新，不然还显示旧状态
    if (typeof loadQuarantine === "function") loadQuarantine();
    if (typeof loadCands === "function") loadCands(true);
    refreshStats();
  } else if (ev.kind === "local_server") {
    toast(d.message || "本地模型状态更新", d.ok ? "ok" : "warn", "", 6000);
    openModelsTab(false);
    refreshStats();
  } else if (ev.kind === "stopping") {
    // 后端已开始收尾，面板马上会关。先把遮罩画出来，别让用户看到"无法连接"
    showStoppedMask(d.reason);
  }
}

/* ------------------------------------------------------------------ 候选 */
function upsertCand(d) {
  if (!d || !d.category) return;
  if (S.candQ) return;   // 搜索态不插新条目：清空搜索后重新按全量排序加载
  const key = d.id || d.hash || `${d.ts}-${d.category}-${d.score}`;
  const idx = S.cands.findIndex((c) => (c.key || c.id) === key || c.id === d.id);
  // SSE 打分事件只带「分数/理由/状态」这些轻量字段；以前直接 Object.assign 覆盖整条，
  // 把已经加载好的缩略图(images)、消息ID、本地裁判明细冲掉了 → 卡片「忽然没图了」。
  // 现在和已有条目合并：新事件优先，事件里没有的字段沿用旧值。
  const prev = idx >= 0 ? S.cands[idx] : null;
  const item = Object.assign({}, prev || {}, d, { key });
  if (!Array.isArray(d.images) || !d.images.length) {
    item.images = (prev && prev.images) || item.images || [];
  }
  if (idx >= 0) S.cands[idx] = item;
  else { S.cands.unshift(item); S.candTotal = (S.candTotal || 0) + 1; }
  renderCands();
}

/* 候选队列的勾选状态存在这里，不靠 DOM。
   refreshStats 每 5 秒、SSE 每条打分都会重画候选列表，
   以前勾选是画在 DOM 上的，重画一次就没了——想删两条得拼手速。
   现在勾选跟着 id 走，重画时再贴回去，刷新多少遍都不丢。 */
S.candSel = new Set();
let _candSig = "";
let _candNav = null;

let _candBriefAt = 0;
async function refreshCandStatuses(force = false) {
  if (!S.cands.length || S.tab !== "cands") return;
  const now = Date.now();
  if (!force && now - _candBriefAt < 4000) return;
  _candBriefAt = now;
  try {
    const ids = S.cands.slice(0, 300).map((c) => c.id).join(",");
    const r = await api(`/api/cand_brief?ids=${encodeURIComponent(ids)}`);
    const m = new Map((r.items || []).map((x) => [String(x.id), x]));
    let changed = false;
    S.cands.forEach((c, i) => {
      const u = m.get(String(c.id));
      if (!u) return;
      if (u.status !== c.status || u.disposition !== c.disposition
          || String(u.score) !== String(c.score) || u.category !== c.category) {
        S.cands[i] = Object.assign({}, c, {
          status: u.status, disposition: u.disposition, score: u.score, category: u.category,
        });
        changed = true;
      }
    });
    if (changed && S.tab === "cands") renderCands();
  } catch (e) { /* 静默；下轮再试 */ }
}

async function loadCands(reset = false) {
  if (reset) {
    S.candDone = false;
    S.candLoading = false;
  }
  if (S.candLoading || (S.candDone && !reset)) return;
  S.candLoading = true;
  S.candPaged = true;
  const seq = ++S.candReqSeq;
  const offset = reset ? 0 : S.cands.length;
  try {
    const _fq = Object.keys(S.candFilter || {}).length
      ? `&f=${encodeURIComponent(JSON.stringify(S.candFilter))}` : "";
    const r = await api(`/api/candidates?offset=${offset}&limit=20&q=${encodeURIComponent(S.candQ || "")}${_fq}`);
    if (seq !== S.candReqSeq) { S.candLoading = false; return; }
    if (r.facets) S.candFacets = r.facets;
    const items = r.items || [];
    if (reset) S.cands = [];
    const seen = new Set((S.cands || []).map((c) => String(c.id)));
    items.forEach((c) => { if (!seen.has(String(c.id))) { S.cands.push(c); seen.add(String(c.id)); } });
    S.candTotal = Number(r.total || 0);
    S.candDone = S.cands.length >= S.candTotal || items.length === 0;
    renderCands(true);
  } catch (e) {
    // 失败时保留已加载内容；滚动到底会再试
  } finally {
    if (seq === S.candReqSeq) S.candLoading = false;
  }
}

function renderCands(force = false) {
  const host = $("cands");
  if (!host) return;
  const rt = (S.stats && S.stats.retention) || {};
  const desc = $("cbar-desc");
  if (desc) {
    const loaded = S.cands.length;
    const total = Math.max(S.candTotal || 0, loaded);
    // 第 13 条：去重索引条数、体积、最近查询耗时与状态
    const ih = (S.stats && S.stats.index_health) || {};
    const itail = (ih.rows != null)
      ? ` · 去重索引 ${ih.rows} 条 / ${ih.size_mb}MB · 最近查询 ${ih.last_query_ms}ms（${ih.status || "—"}）`
      : "";
    const tail = ` · 未投放的超过 ${rt.candidate_days || 30} 天自动删（连图）`
      + ` · 每天 ${rt.cleanup_at || "04:00"} 清一次` + itail;
    const _nf = filterCountBadge(S.candFilter);
    const _cond = [S.candQ ? `「${S.candQ}」` : "", _nf ? `筛选 ${_nf} 项` : ""].filter(Boolean).join(" + ");
    desc.textContent = _cond
      ? `条件 ${_cond}：共 ${total} 条，已加载 ${loaded} 条${S.candDone ? "" : "（继续向下滚动加载）"}${tail}`
      : `共 ${total} 条，已加载 ${loaded} 条${S.candDone ? "" : " · 向下滚动加载更早的候选"}${tail}`;
    desc.title = desc.textContent;
    const _fb = $("cand-filter-btn");
    if (_fb) {
      _fb.textContent = _nf ? `筛选 (${_nf})` : "筛选";
      _fb.classList.toggle("on", !!_nf);
    }
  }
  if (!S.cands.length) {
    host.innerHTML = `<div class="empty-c">候选池还是空的。等源群有新消息，这里会一条条冒出来。</div>`;
    S.candSel.clear();
    $("cand-count").textContent = "0";
    _candSig = "";
    if (_candNav) _candNav.clear();
    updateCandSel();
    return;
  }
  // 内容没变就不重画：省得图片缩略图闪一下、滚动位置跳回去
  const sig = S.cands.map((c) => `${c.id}:${c.status}:${c.score}:${c.disposition || ""}`).join("|");
  if (!force && sig === _candSig && host.querySelector(".cand")) {
    updateCandSel();
    return;
  }
  _candSig = sig;
  // 勾选里的 id 如果真的被删了（不是被重画），顺手清掉，别留着幽灵计数
  const alive = new Set(S.cands.map((c) => String(c.id)));
  Array.from(S.candSel).forEach((id) => { if (!alive.has(id)) S.candSel.delete(id); });

  const keepTop = host.scrollTop;
  host.innerHTML = "";
  const marks = [];
  S.cands.forEach((c) => {
    const card = candCard(c);
    if (S.candQ) card.querySelectorAll("mark.sm-hl").forEach((m) => marks.push(m));
    host.appendChild(card);
  });
  if (_candNav) _candNav.set(marks, !!S.candQ);
  host.querySelectorAll("input[data-cid]").forEach((inp) => {
    if (S.candSel.has(String(inp.dataset.cid))) inp.checked = true;
  });
  host.scrollTop = keepTop;
  $("cand-count").textContent = String(S.cands.length);
  updateCandSel();
}

function showDoctor(r) {
  const modal = $("doctor-modal");
  const title = $("doctor-title");
  const body = $("doctor-body");
  if (!modal || !body) { toast(r.title || "参数体检", r.ok ? "ok" : "warn", r.message || "", 8000); return; }
  title.textContent = r.title || "参数体检";
  const checks = (r && r.checks) || [];
  const detail = (r && r.detail) || {};
  const nErr = Number(detail.errors ?? checks.filter((c) => c.level === "error").length);
  const nWarn = Number(detail.warnings ?? checks.filter((c) => c.level === "warn").length);
  const nField = Number(detail.fields_total ?? checks.filter((c) => c.kind === "field").length);
  const nOkF = Number(detail.fields_ok ?? 0);
  const meta = checks.filter((c) => c.kind !== "field" && c.kind !== "section");
  const secChecks = checks.filter((c) => c.kind === "section");
  const fieldChecks = checks.filter((c) => c.kind === "field");
  const secMeta = {};
  (detail.sections || []).forEach((x) => { secMeta[x.id] = x; });
  let mode = (nErr + nWarn) ? "issue" : "all";   // 有错/提醒时默认只看有问题的
  let kw = "";
  let sTimer = 0;

  const rowHtml = (c) => {
    const lv = c.level || (c.ok ? "ok" : "warn");
    const tag = lv === "ok" ? "正常" : (lv === "error" ? "错误" : (lv === "warn" ? "提醒" : lv));
    return `<div class="doctor-row">
      <span class="doctor-tag ${esc(lv)}">${esc(tag)}</span>
      <div style="flex:1;min-width:0">
        <div><span class="doctor-name">${esc(c.name || "")}</span>
          <span class="doctor-detail">${esc(c.detail || "")}</span></div>
        ${c.fix ? `<div class="doctor-fix">修法：${esc(c.fix)}</div>` : ""}
      </div></div>`;
  };
  const hit = (c) => {
    const lv = c.level || (c.ok ? "ok" : "warn");
    if (mode === "issue" && lv === "ok") return false;
    if (mode === "error" && lv !== "error") return false;
    if (mode === "warn" && lv !== "warn") return false;
    if (kw) {
      const blob = `${c.name || ""} ${c.detail || ""} ${c.fix || ""} ${c.path || ""}`.toLowerCase();
      if (!blob.includes(kw.toLowerCase())) return false;
    }
    return true;
  };
  const paint = () => {
    const shownMeta = meta.filter(hit);
    const shownSec = secChecks.filter((c) => {
      if (!hit(c)) return false;
      // 分节汇总本身没命中搜索时，若节内字段命中也要保留整节（见下方字段过滤）
      return true;
    });
    const fieldBySec = {};
    fieldChecks.forEach((c) => {
      const k = c.sec || "other";
      (fieldBySec[k] = fieldBySec[k] || []).push(c);
    });
    const secOrder = (detail.sections || []).map((x) => x.id)
      .concat(Object.keys(fieldBySec).filter((k) => !(detail.sections || []).some((x) => x.id === k)));
    const secBlocks = [];
    secOrder.forEach((sid) => {
      const all = fieldBySec[sid] || [];
      if (!all.length) return;
      const shown = all.filter(hit);
      if (!shown.length && kw) return;
      if (!shown.length && mode !== "all") return;
      if (!shown.length && mode === "all") { /* 无问题的字段在全部模式下展示 */ }
      const sMeta = secMeta[sid] || {};
      const stitle = sMeta.title || (sid === "conflict" ? "被上游开关关掉的字段" : sid);
      const bad = all.filter((c) => c.level !== "ok").length;
      const open = (mode !== "all" && shown.length && bad > 0) || !!kw;
      const list = (mode === "all" ? all.filter(hit) : shown);
      // 「全部」模式不搜索时 358 行一次塞进 DOM 太沉：先只渲染分节标题，
      // 点开哪一节再现场填行（2026-12-23 卡顿优化）。
      const lazy = mode === "all" && !kw;
      secBlocks.push(`<details class="doctor-sec" ${open ? "open" : ""}${lazy ? ` data-lazy="${esc(sid)}"` : ""}>
        <summary>${esc(stitle)} <span class="badge-sm ${bad ? "warn" : ""}">${bad ? `${bad} 个问题 / ` : ""}${all.length} 项</span></summary>
        <div class="doctor-rows">${lazy ? "" : list.map(rowHtml).join("")}</div></details>`);
    });
    body.innerHTML = `
      <div class="doctor-tools">
        <div class="doctor-sum">
          全量 <b>${fmtInt(nField)}</b> 个字段 · 正常 <b>${fmtInt(nOkF)}</b> ·
          <b class="${nErr ? "bad-t" : ""}">${nErr} 个错误</b> ·
          <b class="${nWarn ? "warn-t" : ""}">${nWarn} 个提醒</b>
          ${r.message ? `<div class="doctor-msg">${esc(r.message)}</div>` : ""}
        </div>
        <div class="doctor-filter">
          <button class="btn sm ${mode === "issue" ? "primary" : "ghost"}" data-m="issue">只看问题 (${nErr + nWarn})</button>
          <button class="btn sm ${mode === "all" ? "primary" : "ghost"}" data-m="all">全部 ${checks.length} 项</button>
          <button class="btn sm ${mode === "error" ? "primary" : "ghost"}" data-m="error">仅错误 ${nErr}</button>
          <button class="btn sm ${mode === "warn" ? "primary" : "ghost"}" data-m="warn">仅提醒 ${nWarn}</button>
          <input type="search" id="doctor-search" placeholder="搜字段名 / 路径 / 说明…" value="${esc(kw)}">
        </div>
      </div>
      <div class="doctor-top">${shownMeta.map(rowHtml).join("") || ""}</div>
      ${shownMeta.length ? "" : ""}
      ${secBlocks.join("")}
      <div class="doctor-legend">未展开的分节里都是检查正常的字段；点分节标题可展开逐项看。参数体检只读，不改配置。</div>`;
    body.querySelectorAll("details.doctor-sec[data-lazy]").forEach((d) => {
      const sid = d.dataset.lazy;
      const fill = () => {
        const bx = d.querySelector(".doctor-rows");
        if (!bx || bx.childElementCount) return;
        bx.innerHTML = (fieldBySec[sid] || []).map(rowHtml).join("");
      };
      if (d.open) fill();
      d.addEventListener("toggle", () => { if (d.open) fill(); });
    });
    body.querySelectorAll(".doctor-filter [data-m]").forEach((b) => {
      b.onclick = () => { mode = b.dataset.m; paint(); };
    });
    const si = body.querySelector("#doctor-search");
    if (si) {
      const navEl = smNavEl();
      si.insertAdjacentElement("afterend", navEl.root);
      const nav = makeSmNav({ root: navEl.root, cnt: navEl.cnt, prev: navEl.prev, next: navEl.next });
      smBindKeys(si, nav);
      // 命中高亮 + 计数 + 上一条/下一条（跳过顶部工具条与图例，避免把按钮/统计也标黄）
      const marks = kw ? smMark(body, kw, SM_SKIP + ",.doctor-tools,.doctor-legend") : [];
      nav.set(marks, !!kw);
      si.oninput = () => {
        clearTimeout(sTimer);
        sTimer = setTimeout(() => {
          kw = si.value.trim();
          const pos = si.selectionStart;
          paint();
          const s2 = body.querySelector("#doctor-search");
          if (s2) { s2.focus(); try { s2.setSelectionRange(pos, pos); } catch (e) {} }
        }, 110);
      };
    }
  };
  paint();
  modal.classList.add("show");
}

function selectedCids() {
  return S.cands.filter((c) => S.candSel.has(String(c.id)))
    .map((c) => Number(c.id)).filter(Boolean);
}

function updateCandSel() {
  const n = selectedCids().length;
  const el = $("csel-count");
  if (el) el.textContent = n ? `已选 ${n}` : "未选";
  const all = $("c-selectall");
  if (all) all.textContent = (n && n >= S.cands.length) ? "取消全选" : "全选";
}

function candCard(c) {
  const card = el("div", "cand");
  const score = Number(c.score ?? 0);
  // 这一条要过的线：取「共享及格线」和「分类门槛」里更严的那个，跟后端同一套。
  // 单尺之后 share 与 score 是同一个数，不再并排显示两遍。
  const floor = effFloor(c.category);
  // 状态兜底表：只在后端没给 disposition 时用（例如老接口缓存）
  const statusMap = {
    pending: "待投", deferred: "挂起", published: "已投", dup_target: "重复跳过",
    dup_pending: "待投重复", withdrawn: "已撤回",
    no_image: "图丢了", staged: "仅中转", quarantined: "已隔离", blocked: "已拦截",
    rejected_low: "低分", rejected_dead: "丢弃", expired: "过期未发",
    held_story: "整组不发",
  };
  // 后端算好的人话优先，这样「差 1.2 分」「分类已关」「仅中转待你确认」都能显示
  const disp = c.disposition || statusMap[c.status] || c.status || "";
  // 本地裁判这一票：上云之后 engine 列写的是 cloud，本地到底判了几分/是不是粗估，
  // 只存在 extra.local 里。放在最前面，后面标签和粗估徽标都要用它。
  const localInfo = c.local || {};
  // route 与 engine 说的是同一件事，合并成一个标签；明细放 title 里，不再并排重复
  const routeMap = { cloud: "云端定稿", api: "云端定稿", local: "本地定稿", defer: "待谷时" };
  const routeLabel = routeMap[c.route]
    || (c.status === "rejected_low" || c.status === "rejected_dead" ? "未精修" : "");
  // 上云之后卡片上只剩「云端定稿」四个字，本地明明在跑却解释不了为什么还花钱。
  // 把本地那一票直接写在标签后面：本地 5.0 → 云端 7，一眼看出是「踩线」还是「本地没答上来」。
  const localShare = Number(c.local && c.local.share != null ? c.local.share : (c.share ?? 0));
  const routeDelta = (c.route === "cloud" && localShare > 0 && Number.isFinite(localShare) && Math.abs(localShare - score) > 0.04)
    ? ` · 初筛${localShare.toFixed(1)}→${score}` : "";
  const routeTip = c.route_why
    || `route=${c.route || ""} · engine=${c.engine || ""}`
       + (localInfo.engine ? ` · 本地裁判=${localInfo.engine}` : "")
       + (localInfo.engine_note ? ` · ${localInfo.engine_note}` : "");
  const kws = (c.keywords || []).slice(0, 5);
  // 本地安全预筛命中过 → 单独一个红标，别让它混在正文里
  const sfBadge = c.safety
    ? `<span class="badge-sm bad" title="本地安全预筛：${esc((c.safety_hits || []).join("、"))}">预筛·${c.safety === "high" ? "高" : "中"}</span>`
    : "";
  // 连发合成：让用户知道这几分是「几条凑成一条」判出来的，不是单条
  const agg = c.agg || {};
  const aggBadge = Number(agg.parts || 0) > 1
    ? `<span class="badge-sm agg" title="${esc(`同一人连发 ${agg.parts} 条（${agg.images || 0} 图 ${agg.texts || 0} 文，跨度 ${agg.span || 0}s）→ 作为一条判断`)}">连发 ${agg.parts}</span>`
    : "";
  // 拆包：一包里图太多（九宫格）时按每组几张拆开判，标出这是第几组
  const split = agg.split || {};
  const splitBadge = Number(split.total || 0) > 1
    ? `<span class="badge-sm agg" title="${esc(`这条里图片太多，已按每组 ${agg.images || 0} 张拆开判：第 ${split.of}/${split.total} 组。九张挤成一条时模型只会给「内容杂乱、OCR 文字零散」`)}">拆 ${split.of}/${split.total}</span>`
    : "";
  // 需求 7：同一次连发拆出的 A/B/C 独立内容，各自 cid、各自判定
  const batch = agg.batch || {};
  const batchBadge = Number(batch.total || 0) > 1
    ? `<span class="badge-sm agg" title="${esc(`同一次连发拆出的 ${batch.total} 条独立内容之一（各自 cid、各自评分/隔离/投放）：本条是第 ${batch.of} 条`)}">同批 ${batch.of}/${batch.total}</span>`
    : "";
  // 查真假旁证：判定 + 依据 + 辅证链接 + 来源类型（免费搜索/API 搜索/云端搜索）
  // 统一在这里展示，与审核群、日志、引用回复用的是同一份 extra.fact。
  const fc = c.fact || {};
  const fcLinks = Array.isArray(fc.links) && fc.links.length ? fc.links : [];
  const fcMode = fc.mode || "";
  const fcSup = Array.isArray(fc.supported_parts) ? fc.supported_parts : [];
  const fcUns = Array.isArray(fc.unsupported_parts) ? fc.unsupported_parts : [];
  const fcBadge = fc.verdict
    ? `<span class="badge-sm fact${String(fc.verdict).includes("假") || String(fc.verdict).includes("不实") ? " bad" : ""}${fc.silent ? " muted" : ""}" title="${esc(
        `查真假判定：${fc.verdict}`
        + (fc.claim ? `\n核心主张：${fc.claim}` : "")
        + (fcSup.length ? `\n成立部分：${fcSup.join("；")}` : "")
        + (fcUns.length ? `\n${String(fc.verdict) === "假" ? "不实部分" : (["存疑", "无法判断"].includes(String(fc.verdict)) ? "未核验/无依据部分" : "不实/无依据部分")}：${fcUns.join("；")}` : "")
        + (fc.basis ? `\n依据：${fc.basis}` : "")
        + (fcMode ? `\n来源类型：${fcMode}${fc.via ? "（" + fc.via + "）" : ""}` : "")
        + (fcLinks.length ? `\n辅证链接：\n${fcLinks.join("\n")}` : "\n辅证链接：未找到可验证链接"))}">查真假·${esc(fc.verdict)}${fcMode && fcMode !== "不适用" ? "·" + esc(fcMode) : ""}</span>`
    : "";
  // 影视截图：放行的说明台词有分享性，压分的说明是过场对白
  const ss = c.screenshot || {};
  const ssBadge = ss.hit
    ? `<span class="badge-sm ss" title="${esc(`影视截图 ${ss.score}/4：${(ss.hits || []).join("；")}\n${ss.why || ""}`)}">影视${ss.action === "low" ? "·无梗" : ""}</span>`
    : "";
  // 笑点：模型说它「笑在哪」的那句原话，外加原文核对结果。
  // 核对不上（ok=false）不是错判，是模型编了句子——那种标出来，别当成证据用。
  const pu = c.punch || {};
  const puBadge = pu.quote
    ? `<span class="badge-sm punch${pu.ok ? "" : " bad"}" title="${esc(
        `模型抄出的笑点：${pu.quote}\n`
        + `梗型：${pu.type || "未分类"}${pu.why ? "｜落差：" + pu.why : ""}\n`
        + (pu.ok ? `原文核对通过（来自${pu.source || "原文"}）` : "原文里找不到这句：可能是编的，别当证据"))}">笑点·${esc(pu.type || "未归类")}${pu.ok ? "" : "?"}</span>`
    : "";
  // 本该交云端复核、但因为没配 key 成了本地终审：单独标出来。
  // 不标的话，面板上那个 1.9 分会被当成「本地判它不好笑」，
  // 其实根因是「没有人复核过它」。只提醒，不改分、不改路由。
  const nrBadge = c.vt_no_review
    ? `<span class="badge-sm warn" title="${esc(c.vt_no_review)}">无复核</span>`
    : "";
  // 预览图：候选卡和隔离区一样要看得到画面，不然「这条值不值得发」只能靠 reason 猜
  const imgs = c.images || [];
  // 2026-12-31 第 5 条：原内容有多少图就能预览多少张——先显示前 3 张，其余点「+N」展开
  const thumbs = imgs.length
    ? `<div class="cthumbs">${imgs.map((m, _idx) =>
        `<img class="cthumb${_idx >= 3 ? " extra" : ""}" src="/api/img?rid=${m.rid}&i=${m.i}&w=320" data-full="/api/img?rid=${m.rid}&i=${m.i}" loading="lazy" alt="图 ${m.i + 1}">`).join("")}${
        imgs.length > 3 ? `<button type="button" class="qmore cmore" title="还有 ${imgs.length - 3} 张，点开展开全部">+${imgs.length - 3}</button>` : ""}</div>`
    : "";
  // 本地模型离线时，这条的分类和分数都是规则粗估：模型根本没看过图，
  // 分类只是 guess_category 的兜底值。不标出来，用户会以为是模型判错。
  // 注意要看 extra.local.engine：上云之后 engine 列写的是 cloud，
  // 只看它的话「本地没答上来才被送去云端」这类条目永远不会挂这个标。
  const localGuess = String(c.engine || "").startsWith("heuristic")
    || String(localInfo.engine || "").startsWith("heuristic");
  const catUnknown = localGuess && String(c.reason || "").includes("分类未判");
  // 「本地粗估」这个名字会让人以为本地模型跑过。实际上它说的是：
  // 这一票不是模型给的，是纯规则估的（本地没开 / 没答上来都算）。
  // 改叫「规则初筛」，并且把真实原因写进悬停：没开、超时、只输出了思考过程，修法完全不同。
  const guessWhy = String(localInfo.fail || "").trim();
  const guessBadge = localGuess
    ? `<span class="badge-sm guess" title="${esc(
        "这一票是规则估的，不是模型判的。"
        + `本地视觉语言模型（VLM，Ollama/LM Studio）：${c.engine || localInfo.engine || ""}`
        + (guessWhy ? "｜" + guessWhy : "")
        + "。注意：本地鉴图（风格 / 人形检测 / 器官检测）是另一套模型，它可能已经判过图，"
        + "看 reason 里的「本地鉴图」徽标。")}">规则初筛</span>`
    : "";
  // 「本地定稿」只该表示「本地模型就是最终裁判」。安全证据已判隔离/拦截时，
  // 不送云端是因为根本不用再看——标签应说「本地隔离/本地拦截」，别让人以为关了本地定稿没生效。
  let routeLabelShow = routeLabel;
  if (c.route === "local" && (c.status === "quarantined" || c.status === "blocked")) {
    routeLabelShow = c.status === "blocked" ? "本地拦截" : "本地隔离";
  }
  const reasonTxt = c.reason || c.roast || "（无理由）";
  const kwAll = (c.keywords || []).join("、");
  // 2026-12-22：文字消息都能看原文。以前卡片只显示模型的理由，想知道原话还得去翻源群。
  const origText = String(c.text || "");
  const origHtml = origText.trim()
    ? `<button type="button" class="btn xs ghost cand-orig-btn" title="展开 / 收起源消息原文（共 ${origText.length} 字）">查看原文（${origText.length} 字）</button>`
      + `<pre class="cand-orig" hidden>${esc(origText)}</pre>`
    : "";
  card.innerHTML = `
    <label class="cand-check" title="勾选后可批量删除"><input type="checkbox" data-cid="${esc(c.id)}"></label>
    <div class="sc"><b>${score}</b><small>/10</small></div>
    <div class="body">
      <div class="row1">
        <span class="badge-sm cid" title="候选序号 cid（自增，越大越新；列表从大到小）：#${esc(c.id)}">#${esc(c.id)}</span>
        <span class="cat ${catUnknown ? "" : esc(c.category || "")}" title="${catUnknown ? "本地模型没给出分类；下面那个名字只是占位，别当成结论" : ""}">${esc(catUnknown ? "未判" : (c.category || "—"))}</span>
        ${(c.tags || []).length ? `<span class="badge-sm tagmore" title="这条内容同时也像：${esc((c.tags || []).join("、"))}；主分类够不着门槛时会以它们之一的名义发">+${esc((c.tags || []).join(" +"))}</span>` : ""}
        <span class="share-mini" title="这一条要过的门槛 ${Number(floor).toFixed(1)} 分；${score >= floor ? "已超线" : "还差"} ${Math.abs(score - floor).toFixed(1)} 分">门槛 ${Number(floor).toFixed(1)}｜${score >= floor ? "+" : "−"}${Math.abs(score - floor).toFixed(1)}</span>
        <span class="badge-sm" title="${esc((disp || "") + (c.status ? "（状态：" + c.status + "）" : ""))}">${esc(disp)}</span>
        ${sfBadge}${nrBadge}${aggBadge}${batchBadge}${splitBadge}${ssBadge}${puBadge}${guessBadge}${fcBadge}
      </div>
      <div class="rr" title="${esc(reasonTxt)}">${esc(reasonTxt)}</div>
      ${kws.length ? `<div class="kws" title="关键词：${esc(kwAll)}">${kws.map((k) => `<span class="kw">${esc(k)}</span>`).join("")}</div>` : ""}
      ${thumbs}
      ${origHtml}
      <div class="meta">
        <span>${esc(c.group_name || c.source_group || "")}</span>
        ${(c.sender_name || c.sender_uin)
          ? `<span>${esc(c.sender_name || "")}${c.sender_uin ? `（${esc(c.sender_uin)}）` : ""}</span>` : ""}
        ${c.msg_id ? `<span title="源群消息 ID（协议端消息编号，不是候选序号）">消息 ${esc(String(c.msg_id))}</span>` : ""}
        <span>${esc(c.created_at || c.ts || "")}</span>
        ${routeLabelShow ? `<span title="${esc(routeTip)}">${esc(routeLabelShow)}${esc(routeDelta)}</span>` : ""}
        ${["staged", "pending", "quarantined"].includes(c.status)
          ? `<button class="btn xs ghost rel" data-cid="${esc(c.id)}" title="跳过中转确认，直接发到目标群（多图/多条会合成一张合并转发卡）">发到目标群</button>` : ""}
        <span class="bench-adds" title="把这条加入「模型准确性测试」样本库：应当转 = 你认为模型该判它过线；不应转 = 你认为模型不该判它过线。跑测时模型会按线上同一口径重判，看判得对不对">
          <span class="ba-lb">${c.in_bench ? "已在样本库✓（重复点 = 改期望）：" : "加入跑测："}</span>
          <button class="btn xs ghost bench-add" type="button" data-cid="${esc(c.id)}" data-expect="0">不应转</button>
          <button class="btn xs ghost bench-add" type="button" data-cid="${esc(c.id)}" data-expect="1">应当转</button>
        </span>
      </div>
    </div>`;
  const _cmore = card.querySelector(".cthumbs .cmore");
  if (_cmore) _cmore.onclick = (e) => {
    e.stopPropagation();
    card.querySelectorAll(".cthumb.extra").forEach((x) => x.classList.remove("extra"));
    _cmore.remove();
  };
  card.querySelectorAll(".cthumb").forEach((im) => {
    im.onclick = (e) => {
      e.stopPropagation();
      qLightbox(im.dataset.full, im.alt);
    };
  });
  const ob = card.querySelector(".cand-orig-btn");
  if (ob) ob.onclick = (e) => {
    e.stopPropagation();
    const pre = card.querySelector(".cand-orig");
    if (!pre) return;
    pre.hidden = !pre.hidden;
    ob.textContent = pre.hidden ? `查看原文（${origText.length} 字）` : "收起原文";
  };
  const rel = card.querySelector(".rel");
  if (rel) {
    rel.onclick = (e) => {
      e.stopPropagation();
      releaseOne(Number(rel.dataset.cid));
    };
  }
  card.querySelectorAll(".bench-add").forEach((b) => {
    b.onclick = (e) => {
      e.stopPropagation();
      benchAdd([Number(b.dataset.cid)], b.dataset.expect === "1",
        b.dataset.expect === "1" ? "应当转" : "不应转");
    };
  });
  // 搜索态：把命中的关键词在卡片上直接标黄（含隐藏的原文 pre，跳到时会自动展开）
  // 2026-12-23 第 11 条：支持空格分隔多个关键词，逐个高亮（与后端联合查找口径一致）
  if (S.candQ) {
    String(S.candQ).split(/\s+/).filter(Boolean).forEach((kw) => smMark(card, kw));
  }
  return card;
}

/* 候选队列：批量删。条目一多，等七天保留期太慢，先让人能自己清 */
async function destroyCands() {
  const ids = selectedCids();
  if (!ids.length) return toast("先勾选条目", "warn", "", 3000);
  if (!window.confirm(`删除这 ${ids.length} 条候选？\n\n· 候选记录直接删掉，队列里不再出现\n· 本地图片一起删，无法恢复\n· 今天已投放的会保留（日报要用）`)) return;
  try {
    const r = await api("/api/action", {
      method: "POST",
      body: JSON.stringify({ action: "candidate_destroy", payload: { ids } }),
    });
    if (r.ok === false) return toast("没删成", "err", r.error || "", 7000);
    ids.forEach((i) => S.candSel.delete(String(i)));
    _candSig = "";                       // 强制重画：删掉的那几条得立刻从列表消失
    toast(r.title || "已删除", "ok", r.message || "", 5000);
    // 候选和隔离区是同一张表：这边删了，隔离区那份也得跟着少，
    // 只刷 KPI 不刷列表，就会看到「总数变了、列表还在」。
    await refreshStats();
    if (typeof loadQuarantine === "function") loadQuarantine();
  } catch (e) {
    toast("删除失败", "err", String((e && e.message) || e), 7000);
  }
}

/* 立刻按保留期清一遍：候选 / 原始消息 / 没人引用的图片 */
async function cleanNow() {
  const rt = (S.stats && S.stats.retention) || {};
  if (!window.confirm(`立刻清理过期内容？\n\n· 候选：超过 ${rt.candidate_days || 30} 天未投放的删掉\n· 原始消息：超过 ${rt.raw_days || 90} 天的删掉\n· 图片：没人引用的删掉\n\n每天 ${rt.cleanup_at || "04:00"} 也会自动跑一次`)) return;
  try {
    const r = await api("/api/action", { method: "POST", body: JSON.stringify({ action: "cleanup_now" }) });
    if (r.ok === false) return toast("没清成", "err", r.error || "", 7000);
    toast(r.title || "正在清理", "", r.message || "", 6000);
  } catch (e) {
    toast("清理失败", "err", String((e && e.message) || e), 7000);
  }
}

async function regateNow() {
  const floor = Number(S.cfg["score_threshold"] ?? 5) || 0;
  if (!window.confirm(`按现在的门槛重判一遍？\n\n· 及格线 ${floor}，各分类再按自己的门槛收紧\n· 分数够线、但当初被判「低分」的条目会捞回待投\n· 已经发到中转群/目标群的不动`)) return;
  try {
    const r = await api("/api/action", { method: "POST", body: JSON.stringify({ action: "regate_pool" }) });
    if (r.ok === false) return toast("没重判", "err", r.error || "", 7000);
    toast(r.title || "已重判", "", r.message || "", 6000);
    refreshStats();
  } catch (e) {
    toast("重判失败", "err", String((e && e.message) || e), 7000);
  }
}

/* 补采：把「程序没在线那段时间」群里发的内容翻回来。
   典型场景是白天关机、晚上开机——那段时间的消息不是被判低分扔掉，而是压根没收到。 */
async function backfillNow() {
  const hours = Number((S.cfg && S.cfg["backfill.hours"]) ?? 12) || 12;
  if (!window.confirm(`回头翻源群最近 ${hours} 小时的历史？\n\n· 只补程序没在线时漏掉的（关机、断网、重启那段）\n· 已经处理过的会跳过，不会重复进候选\n· 补进来的内容照常先发中转群，等你放行`)) return;
  try {
    const r = await api("/api/action", { method: "POST", body: JSON.stringify({ action: "backfill_now" }) });
    if (r.ok === false) return toast("没补成", "err", r.error || "", 7000);
    toast(r.title || "开始补采", "", r.message || "", 7000);
  } catch (e) {
    toast("补采失败", "err", String((e && e.message) || e), 7000);
  }
}

async function releaseOne(cid) {
  if (!cid) return;
  if (!window.confirm(`把 #${cid} 直接发到目标群？\n\n· 跳过中转确认\n· 多图/多条会合成一张合并转发卡（群里是一页，不会刷九张）\n· 已有同款的目标会自动跳过`)) return;
  try {
    toast("正在发送…", "", "", 3000);
    const r = await api("/api/action", {
      method: "POST",
      body: JSON.stringify({ action: "release_candidate", payload: { ids: [cid] } }),
    });
    if (r.ok === false) return toast("发送失败", "err", r.error || "", 8000);
    toast(r.title || "已放行", "ok", r.message || "", 5000);
    refreshStats();
  } catch (e) {
    toast("发送失败", "err", String((e && e.message) || e), 8000);
  }
}

/* ------------------------------------------------------------------ 词库与提示词 */
/* 这一页回答三个问题，顺序也按用户真正会问的顺序排：
   ① AI 提示词是什么、为什么它比词库重要；
   ② 我能不能改、改坏了怎么回去；
   ③ 每张词表里到底有哪些词、我想加一个 / 删一个怎么弄。
   提示词是判据（决定分类和分数），词库是免费的前置筛子（命中就不花 token）——
   这句话必须写在最上面，否则人只会去调词表，永远想不到错判的根在提示词。 */
const LEX = {
  status: {},
  kinds: [],
  editable: [],
  prompt: "",
  draft: null,        // 提示词输入框里未保存的草稿：重画页面时不能把它弄丢
  open: new Set(),    // 展开了哪几张词表：保存后重画要保持原样
  builtin: "",        // 内置提示词模板（含占位符；空 = 用默认）
  builtinDefault: "", // 程序自带的默认模板，用来「恢复内置默认」
  // 编辑稿：一整份模板，三段自动段落的正文已经摊在原文里（[[beauty_block]]…）。
  // 面板只渲染这一个框——以前正文藏在另外两个框里，用户的原话是「不要拆开」。
  builtinEdit: "",
  builtinEditDefault: "",
  builtinDraft: null,
  build: "",          // 后端 .py 的构建时间戳：引擎到底换没换，看这一行
  builtinMsg: "",
  fixed: "",          // 固定格式参考（JSON 契约），只读展示
  advOpen: false,     // 内置模板编辑器是否展开
  dropOpen: new Set(),// 哪张词表的「已停用」是全展开的
  // 两个「自动段落」：模板里只写 {beauty_block} / {screenshot_block}，
  // 正文由后端按分类开关拼出来。以前面板上只有花括号，看不见也改不了。
  blocks: null,
  blockDraft: {},     // 未保存的段落草稿，重画页面时不能丢
  blockMsg: {},
  hard: null,         // 必拦规则：7 条「看到这种行为就直接拦」
  hardOpen: new Set(),// 展开了哪几条规则
  reveal: false,      // 是否已经在本机点开过敏感词表
  sensitiveWords: [], // 敏感词表（只有点「查看」后才由后端下发）
  sensitiveGroups: [],// 敏感词两层分组（红线专名 / 品类词）
  sensitiveDeal: [],  // 什么算「交易动作」
};

async function loadLex(render = true) {
  const host = $("lex");
  if (!host) return;
  try {
    // ?reveal=1：直链打开时就把敏感词表展开（本机看/截图对版用），
    // 和点「在本机查看」是同一条路径，仍然只走本机接口。
    const _rv = new URLSearchParams(location.search).get("reveal") === "1";
    const r = await api(_rv ? "/api/lex?reveal=1" : "/api/lex");
    LEX.status = r.status || {};
    LEX.kinds = r.kinds || [];
    LEX.editable = r.editable || LEX.kinds.map((k) => k.id).filter((k) => k !== "sensitive");
    LEX.prompt = r.prompt || "";
    LEX.builtin = r.prompt_builtin || "";
    LEX.builtinDefault = r.prompt_builtin_default || "";
    LEX.builtinEdit = r.prompt_edit || "";
    LEX.builtinEditDefault = r.prompt_edit_default || "";
    LEX.fixed = r.prompt_fixed || "";
    LEX.build = r.build || "";
    LEX.blocks = r.prompt_blocks || null;
    LEX.hard = r.hard || null;
    LEX.hardVlm = r.hard_vlm || null;
    LEX.reveal = !!r.reveal;
    LEX.sensitiveWords = r.sensitive_words || [];
    LEX.sensitiveGroups = r.sensitive_groups || [];
    LEX.sensitiveDeal = r.sensitive_deal || [];
    if (render) renderLex();
  } catch (e) {
    host.innerHTML = `<div class="callout">读取词库失败：${esc(e.message)}</div>`;
  }
}

function renderLex() {
  const host = $("lex");
  if (!host) return;
  host.innerHTML = "";
  // 顺序就是判定的顺序：先「必拦规则」（看到这种行为 / 这个词就直接处理），
  // 再「词库」（看到这个词加分），最后才是交给模型的提示词。
  host.appendChild(lexIntro());
  host.appendChild(hardCard());
  host.appendChild(promptCard());
  host.appendChild(lexTestCard());
  // pitch（性别对立强信号）已挪进「必拦规则」卡的词表规则区，这里跳过不再单独渲染。
  LEX.kinds.filter((k) => k.id !== "pitch").forEach((k) => host.appendChild(lexCard(k.id)));
}

/* 词库页最上面那段「这些词是干嘛的」。
   用户第一次进来看到八张表 + 一堆 chip，只会问：这玩意儿影响什么？
   答案必须写成一句话级别的因果，别讲机制。 */
function lexIntro() {
  const card = el("div", "lexcard");
  card.innerHTML = `
    <div class="lexhead"><b>词库是干嘛的</b><span class="chip">不花钱，本地跑</span></div>
    <div class="lexhint prompt-why">
      下面这些词表是<b>判定前的免费筛子</b>：文字和图里的字先在这里过一遍，
      命中就按表里写的规则处理——<b>丢掉</b>、<b>加分</b>、或者<b>直接封顶</b>。
      全程本地正则，不调模型、不花一分钱，也决定了哪些内容根本轮不到云端。
    </div>
    <div class="lexdoc">
      <div class="lexdoc-row"><span class="lexdoc-k">先处理</span><span class="lexdoc-v">
        「命中就直接拦/丢」的都在上一张卡：七条行为规则 + 广告词 + 敏感词（两层，按条件判）。</span></div>
      <div class="lexdoc-row"><span class="lexdoc-k">按词丢</span><span class="lexdoc-v">
        美图词：图里没字、也没有笑点词时才丢。带剧情、带梗的擦边图照常放行。</span></div>
      <div class="lexdoc-row"><span class="lexdoc-k">按词加分</span><span class="lexdoc-v">
        笑点词、叙事词、抽象词 → 加「好不好笑」；新鲜度词 → 加「新不新」；
        信息量词 → 加「有没有用」。</span></div>
      <div class="lexdoc-row"><span class="lexdoc-k">按词封顶</span><span class="lexdoc-v">
        性别对立强信号命中一个，总分直接压到 3 分——再好笑也不搬。</span></div>
      <div class="lexdoc-row"><span class="lexdoc-k">改完生效</span><span class="lexdoc-v">
        改完点底部「保存」或右上角「保存并热更新」，下一轮就按新词表判，不用重启。想加就加你们群的黑话，误伤就删掉那个词。</span></div>
    </div>`;
  return card;
}

/* ------------------------------------------------ 必拦规则 */
/* 这一层和词库不是一回事：
     词库 = 「看到这个词」→ 加分 / 丢弃 / 拦
     必拦规则 = 「有人做了这件事」→ 直接拦，连图都不下、不花 token、不发任何群
   以前它只以 `channel / minor / explicit` 这种代号出现在配置页的一个文本框里，
   普通用户既不知道它是什么，也没法看里面到底有哪些词。 */
function hardCard() {
  const card = el("div", "lexcard hardcard");
  const data = LEX.hard || { rules: [] };
  const rules = data.rules || [];
  const onN = rules.filter((r) => (r.intercept !== undefined ? r.intercept : r.on)).length;
  card.innerHTML = `
    <div class="lexhead">
      <b>必拦规则</b>
      <span class="chip manual">命中即拦截内容（开/关）</span>
      <span class="chip">${onN}/${rules.length} 条勾选拦截</span>
    </div>
    <div class="lexhint prompt-why">
      按「行为 / 词表条件」直接判，不调模型、不花 Token。规则右侧勾选 = 命中后直接拦截（需打开「命中规则时拦截内容」总开关）：
      拦截后删原图 / 文字不收录 / 不进审核群，只在审核群留一条拦截提醒；未勾选 = 仍检测，命中保留原内容转审核群。
      「本地 VLM复核」打开时，命中先交本地 VLM 看语境：判误判可能 → 降级隔离待人工；确认 / 无法判断 → 按原处置；
      本地模型不可用时视同关闭，自动退回纯规则（0 Token）。<br>
      改词或改开关后先记草稿，点底部「保存」或右上角「保存并热更新」统一生效。
    </div>`;
  // 政治类不是「行为规则」，是词表规则（点名 + 动作），所以它不跟着上面七条排，
  // 而是挪到下面和广告词、敏感词并排——用户的原话：「移到敏感词这里」。
  const list = el("div", "hardlist");
  rules.filter((r) => r.code !== "political_negative").forEach((r) => list.appendChild(hardRow(r)));
  card.appendChild(list);

  // 广告词 / 敏感词原来是两张独立的卡，位置还一个在词库中间、一个在页尾。
  // 它们和上面 7 条做的是同一件事——「命中就处理」，但条件不一样：
  // 广告要「拉人 + 给好处」凑齐；敏感词分两层，红线专名配「危险动作」、
  // 品类词配「交易动作」才删图，光有词只隔离。都放在这张卡里，各自写清条件。
  card.appendChild(el("div", "hardsub",
    `<b>词表规则</b><span class="lexhint">按词判定，但各有自己的条件，不是见到就砍。</span>`));
  const list2 = el("div", "hardlist");
  list2.appendChild(adRow());
  list2.appendChild(senRow());
  const polRule = rules.find((r) => r.code === "political_negative");
  if (polRule) list2.appendChild(hardRow(polRule));
  // 性别对立强信号（pitch）：命中封顶 3 分，不是「丢弃」——挪进必拦规则，
  // 和词表规则并排，让「看到就处理」的规则都集中在这一张卡里。
  if (LEX.kinds.some((k) => k.id === "pitch")) {
    list2.appendChild(lexCard("pitch"));
  }
  card.appendChild(list2);

  // 2026-12-28 第 02 条：总开关「命中规则时拦截内容」。
  // 开 = 勾选规则命中后删原图/不收录原消息/合并卡不进审核群；关 = 保留原内容转审核群方便审核。
  let interceptOn = !!(LEX.hardVlm && LEX.hardVlm.intercept !== false);
  const inRow = el("div", "hard-sw hard-action-sw");
  const paintIntercept = () => {
    inRow.innerHTML = `<b>命中规则时拦截内容（开/关）</b><span class="lexhint">${interceptOn
      ? "开 = 勾选的规则命中就拦截内容（删原图 / 文字类不收录原消息 / 合并聊天记录卡不进审核群），只在审核群留一条拦截提醒，不展示原内容"
      : "关 = 命中不拦截：保留原图和原内容、照常按审核群通知默认模式推送，方便人工审核判断"}</span>`;
    const sw = el("label", "switch");
    const inp = el("input");
    inp.type = "checkbox";
    inp.checked = interceptOn;
    inp.onchange = () => {
      interceptOn = !!inp.checked;
      if (LEX.hardVlm) LEX.hardVlm.intercept = interceptOn;
      _draftSet("sensitive.hard_intercept", interceptOn);
      paintIntercept();
      toast("已记入草稿", "ok", "点底部「保存」或右上角「保存并热更新」生效", 2600);
    };
    sw.appendChild(inp);
    sw.appendChild(el("span", "track"));
    sw.appendChild(el("span", "state", interceptOn ? "开" : "关"));
    inRow.appendChild(sw);
  };
  paintIntercept();

  // 统一「命中后动作」总开关（2026-12-26）：本地 VLM 复核。
  let vlmReview = !!(LEX.hardVlm && LEX.hardVlm.review === true);
  const vlmReady = !(LEX.hardVlm && LEX.hardVlm.ready === false);
  const actRow = el("div", "hard-sw hard-action-sw");
  const paintAct = () => {
    const V = LEX.hardVlm || {};
    const why = vlmReview
      ? (vlmReady
          ? `开 = 命中后先交本地 VLM 复核语境（${esc(shortModel(V.model) || "本地 VLM")}）：判误判可能（玩梗/科普/正常讨论）→ 不直接一刀切（必拦规则降级隔离待人工）；确认/无法判断 → 维持规则处置`
          : `开 = 需本地 VLM 就绪才生效：当前未就绪${V.why ? "（" + esc(V.why) + "）" : ""}，此刻视同关闭、命中仍直接按规则处理；载入后自动生效`)
      : "关 = 命中后直接按规则处置（纯规则 0 Token 兜底）";
    actRow.innerHTML = `<b>本地 VLM复核（开/关）</b><span class="lexhint">${why}</span>`;
    const sw = el("label", "switch");
    const inp = el("input");
    inp.type = "checkbox";
    inp.checked = vlmReview;
    inp.onchange = () => {
      vlmReview = !!inp.checked;
      if (LEX.hardVlm) LEX.hardVlm.review = vlmReview;
      _draftSet("sensitive.rule_vlm_review", vlmReview);
      paintAct();
      toast("已记入草稿", "ok", "点底部「保存」或右上角「保存并热更新」生效", 2600);
    };
    sw.appendChild(inp);
    sw.appendChild(el("span", "track"));
    sw.appendChild(el("span", "state", vlmReview ? "开" : "关"));
    actRow.appendChild(sw);
  };
  paintAct();
  const listNode = card.querySelector(".hardlist");
  if (listNode) {
    card.insertBefore(inRow, listNode);
    card.insertBefore(actRow, listNode);
  } else {
    card.appendChild(inRow);
    card.appendChild(actRow);
  }
  return card;
}

/* 广告词：命中就整条丢，0 token。
   它原来是一张独立的词库卡，现在挪进必拦规则 —— 因为它的动作和下面几条一样，
   都是「不用看内容，直接处理」。词表编辑仍然走 lex_save。 */
function adRow() {
  const st = LEX.status.ad || {};
  const parts = st.parts || {};
  const builtinAll = new Set([...(parts.builtin || []), ...(parts.dropped || [])]);
  let words = [...(parts.builtin || []), ...(parts.custom || [])];
  let dirty = false;

  const wrap = el("div", "hardrow");
  const head = el("div", "lexhead lexhead-click hardrow-head");
  const body = el("div", "lexbody" + (LEX.hardOpen.has("ad") ? "" : " hide"));

  const paintHead = () => {
    head.innerHTML = `
      <span class="harddot on"></span>
      <b>广告词</b>
      <span class="chip">拉人 + 给好处 才算</span>
      <span class="chip">命中即丢</span>
      <span class="chip">0 token</span>
      <span class="chip">${words.length} 个词</span>
      ${dirty ? `<span class="badge-sm warn">未保存</span>` : ""}
      <span class="spacer"></span>
      <button class="btn xs ghost hard-toggle">${LEX.hardOpen.has("ad") ? "收起" : "查看 / 改词"}</button>`;
    head.querySelector(".hard-toggle").onclick = (e) => { e.stopPropagation(); toggle(); };
  };
  const toggle = () => {
    const open = body.classList.toggle("hide") === false;
    if (open) LEX.hardOpen.add("ad"); else LEX.hardOpen.delete("ad");
    paintBody(); paintHead();
  };
  head.onclick = toggle;

  const paintBody = () => {
    if (body.classList.contains("hide")) return;
    body.innerHTML = "";
    body.appendChild(el("div", "lexhint",
      "<b>什么时候丢：</b>三种情况任意一种成立 —— ① 命中广告黑话（「刷单返利」这种，本身就是结论）；"
      + "② <b>拉人动作</b>（加我 / 扫码 / 进群 / 私聊）和 <b>利益承诺</b>（日结 / 返利 / 免费领 / 一手货源）"
      + "同时出现；③ 招聘词出现两个以上（招聘 + 内推 + 薪资）。"));
    body.appendChild(el("div", "lexhint",
      "<b>不会误伤：</b>「优惠券」「下单」「包邮」「兼职」单独出现<b>不丢</b>——必须有拉人动作配着才算广告。"
      + "你新加的词默认算「利益承诺」，同样要配拉人动作，不会加一个字就把群聊全丢掉。"));

    const wordsBox = el("div", "lexwords lexwords-edit");
    if (!words.length) wordsBox.appendChild(el("span", "lexhint", "这张表现在是空的：广告不会再被自动丢弃。"));

    // 按组画：拉人动作 / 给好处 / 招聘话术 / 黑话。
    // 一列排开看不出「哪些要配对」，分组之后逻辑一眼就懂。
    const G = (LEX.status.ad || {}).groups || {};
    const bins = [
      ["拉人动作", G.action || [], "单独出现不算广告"],
      ["给好处", G.pitch || [], "要和拉人动作配着才算"],
      ["招聘话术", G.recruit || [], "出现两个以上才算"],
      ["黑话", G.hard || [], "本身就是结论"],
    ];
    const drawn = new Set();
    bins.forEach(([name, list, note]) => {
      const mine = words.filter((w) => list.includes(w));
      mine.forEach((w) => drawn.add(w));
      if (!mine.length) return;
      const row = el("div", "adgroup");
      row.innerHTML = `<span class="adgroup-k">${esc(name)}</span>`
        + `<span class="adgroup-n">${esc(note)}</span>`;
      const box = el("div", "lexwords");
      mine.forEach((w) => box.appendChild(mkWordChip(w)));
      row.appendChild(box);
      wordsBox.appendChild(row);
    });
    const rest = words.filter((w) => !drawn.has(w));
    if (rest.length) {
      const row = el("div", "adgroup");
      row.innerHTML = `<span class="adgroup-k">你加的</span>`
        + `<span class="adgroup-n">按「给好处」算，要配拉人动作</span>`;
      const box = el("div", "lexwords");
      rest.forEach((w) => box.appendChild(mkWordChip(w)));
      row.appendChild(box);
      wordsBox.appendChild(row);
    }
    body.appendChild(wordsBox);

    // 停用的词要能看见、能点回来：只画「生效的」会出现「我明明删过它，怎么找不到」。
    const dropped = (parts.dropped || []).filter((w) => !words.includes(w));
    if (dropped.length) {
      const row = el("div", "lexre lexdrop");
      row.innerHTML = `<span>已停用 ${dropped.length} 个</span>`
        + dropped.map((w) => `<span class="kw lw-off" data-w="${esc(w)}" title="点一下恢复">${esc(w)}</span>`).join("")
        + `<button class="btn xs ghost" id="ad-restore">全部恢复</button>`;
      row.querySelectorAll(".lw-off").forEach((n) => {
        n.onclick = () => {
          words.push(n.dataset.w);
          dirty = true;
          _lexDraft("ad", words);
          paintBody(); paintHead();
        };
      });
      const all = row.querySelector("#ad-restore");
      if (all) {
        all.onclick = (e) => {
          e.stopPropagation();
          dropped.forEach((w) => { if (!words.includes(w)) words.push(w); });
          dirty = true;
          _lexDraft("ad", words);
          paintBody(); paintHead();
        };
      }
      body.appendChild(row);
      // 停用的如果正好是「拉人动作 / 招聘话术」，广告会整片漏掉。
      // 老逻辑下这些词确实容易误伤（见到就丢），现在改成组合判定，可以放心恢复。
      const need = dropped.filter((w) => (G.action || []).includes(w)
        || (G.recruit || []).includes(w));
      if (need.length) {
        body.appendChild(el("div", "lexhint",
          `其中 <b>${need.length} 个</b>是「拉人动作 / 招聘话术」。停着它们，广告判定会漏掉一大片——`
          + "因为新规则要靠它们和「给好处」配对。判定已经改成组合条件，不会再因为单独一句「优惠券」就误伤，建议点「全部恢复」。"));
      }
    }

    function mkWordChip(w) {
      const isB = builtinAll.has(w);
      const chip = el("span", "kw lw" + (isB ? " lw-b" : " lw-c"));
      chip.innerHTML = `${esc(w)}<i class="lw-x" title="${isB ? "停用这个内置词（可恢复）" : "删掉这个词"}">×</i>`;
      chip.title = isB ? "内置词 · 点 × 停用" : "你加的 · 点 × 删掉";
      chip.querySelector(".lw-x").onclick = async (e) => {
        e.stopPropagation();
        const res = await _askRiskOne("hard:ad:wordoff", "广告词",
          (isB ? "停用词：" : "删掉词：") + w,
          _lexWordRiskText("广告词", "ad", w, isB),
          "以后在「广告词」表里停用/删词时不再提示（换别的词库仍会提醒）");
        if (!res.ok) return;
        words = words.filter((v) => v !== w);
        dirty = true;
        _lexDraft("ad", words);
        paintBody(); paintHead();
      };
      return chip;
    }

    const addRow = el("div", "lexadd");
    const inp = el("input", "lex-inp");
    inp.placeholder = "加一个词，回车确认（支持一次粘多个）";
    const add = () => {
      const vals = String(inp.value || "").split(/[,，、\s]+/).map((x) => x.trim()).filter(Boolean);
      if (!vals.length) return;
      vals.forEach((v) => { if (!words.includes(v)) words.push(v); });
      inp.value = "";
      dirty = true;
      _lexDraft("ad", words);
      paintBody(); paintHead();
    };
    inp.onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); add(); } };
    addRow.appendChild(inp);
    addRow.appendChild(mkBtn("添加", "", add));
    body.appendChild(addRow);

    const bar = el("div", "prompt-bar");
    bar.appendChild(el("span", "cnt", "改动先记草稿，点底部「保存」或右上角「保存并热更新」生效"));
    bar.appendChild(el("span", "spacer"));
    bar.appendChild(mkBtn("恢复默认", "ghost", async () => {
      if (!window.confirm("把「广告词」恢复成程序自带的词表？\n\n· 你加的、停用的词都会清空")) return;
      words = [...builtinAll];
      _draftSet("lex.ad_extra", "");
      _lexDraft("ad", words, "");
      dirty = true;
      paintBody(); paintHead();
    }));
    body.appendChild(bar);
  };

  async function postAction(bodyObj, okMsg) {
    try {
      const r = await api("/api/action", { method: "POST", body: JSON.stringify(bodyObj) });
      if (r.ok === false) return toast("没保存", "err", r.error || "", 7000);
      if (r.config) Object.assign(S.cfg, r.config);
      toast(okMsg, "ok", r.message || "", 4000);
      const fresh = await api("/api/lex");
      LEX.status = fresh.status || LEX.status;
      const p = (LEX.status.ad || {}).parts || {};
      words = [...(p.builtin || []), ...(p.custom || [])];
      dirty = false;
      paintHead(); paintBody();
    } catch (e) {
      toast("保存失败", "err", String((e && e.message) || e), 7000);
    }
  }

  paintHead();
  if (LEX.hardOpen.has("ad")) paintBody();
  wrap.appendChild(head);
  wrap.appendChild(body);
  return wrap;
}

/* 敏感词：和上面几条放在一起，但保持「不展示、不编辑」。
   用户要的是知道它在、知道拦什么，不是拿着一整屏政治词去改。 */
function senRow() {
  const sp = LEX.status.sensitive || {};
  const wrap = el("div", "hardrow");
  const head = el("div", "lexhead lexhead-click hardrow-head");
  const body = el("div", "lexbody hide");
  const paintHead = () => {
    head.innerHTML = `
      <span class="harddot on"></span>
      <b>敏感词</b>
      <span class="chip manual">四层组合判定</span>
      <span class="chip">领导人/正面人物单命中就隔离</span>
      <span class="chip">${sp.builtin || 0} 个可展示词</span>
      <span class="chip">人名不在页面显示</span>
      <span class="spacer"></span>
      <button class="btn xs ghost sen-toggle">${LEX.reveal ? "收起" : "在本机查看"}</button>`;
    head.querySelector(".sen-toggle").onclick = (e) => { e.stopPropagation(); toggle(); };
  };
  const toggle = async () => {
    if (LEX.reveal) {
      LEX.reveal = false;
      LEX.sensitiveWords = [];
      LEX.sensitiveGroups = [];
      LEX.sensitiveDeal = [];
      body.classList.add("hide");
      paintHead();
      return;
    }
    try {
      const r = await api("/api/lex?reveal=1");
      LEX.reveal = true;
      LEX.sensitiveWords = r.sensitive_words || [];
      LEX.sensitiveGroups = r.sensitive_groups || [];
      LEX.sensitiveDeal = r.sensitive_deal || [];
      body.classList.remove("hide");
      paintBody();
      paintHead();
    } catch (e) {
      toast("读取失败", "err", String((e && e.message) || e), 6000);
    }
  };
  head.onclick = toggle;

  const paintBody = () => {
    body.innerHTML = "";
    body.appendChild(el("div", "lexhint",
      "命中就<b>不下图、不进候选、不花 token、不发任何群</b>，只在本机留一条脱敏记录并推审核群。"
      + "正文和图内文字都扫。"));
    body.appendChild(el("div", "lexhint",
      "<b>四层都是组合判定：看它是不是结论，而不是见到词就处理。</b><br>"
      + "<b>红线专名</b>——「共产党员」「纪录片讲六四」这类正常内容里也会出现，所以："
      + "只命中专名 → <b>隔离</b>；配上<b>攻击侮辱 / 煽动号召 / 宣扬招募 / 传播扩散</b>"
      + "这类动作 → <b>拦</b>。这一层永远不直接放行，隔离是下限。<br>"
      + "<b>国家领导人 / 官方正面人物</b>——名字天天出现在新闻和作文素材里，"
      + "所以单命中只<b>隔离</b>（悼念、纪念、学习心得都走这里）；"
      + "配上攻击、侮辱、调侃、传播动作才<b>拦</b>。<br>"
      + "<b>国家象征与机构</b>——国旗、国徽、天安门、国务院这类：单命中<b>不处理</b>"
      + "（国庆期间「国旗」满屏，单命中就隔离会把群刷爆），配攻击动作才拦。<br>"
      + "<b>品类词</b>——平台名、玩法名、毒品名、黑产说法，本质都是「一个名词」："
      + "「冰毒」「麻豆传媒」「刷单返利」单独出现可能是影评、科普、禁毒宣传。"
      + "配上<b>交易动作</b>（加我 / 多少钱 / 货源 / 二维码）才拦，只有词 → 隔离。"));
    const warn = el("div", "callout");
    warn.innerHTML = "<b>可展示的词只在本机显示，不写进 config.yaml；人名和象征词整张表都不下发。"
      + "截图 / 录屏请避开这一块。</b>";
    body.appendChild(warn);

    const groups = (LEX.sensitiveGroups || []).length
      ? LEX.sensitiveGroups
      : [{ label: "全部", tag: "", note: "", words: LEX.sensitiveWords || [] }];
    groups.forEach((g) => {
      const sec = el("div", "sens-grp");
      const n = g.masked ? (g.count || 0) : (g.words || []).length;
      sec.appendChild(el("div", "sens-grp-head",
        `<b>${esc(g.label)}</b>`
        + (g.tag ? `<span class="chip">${esc(g.tag)}</span>` : "")
        + `<span class="chip">${n} 条</span>`));
      if (g.note) sec.appendChild(el("div", "lexhint", esc(g.note)));
      if (g.masked) {
        // 人名/象征词只在判定里用，页面不列 —— 一张截图就是一份名单。
        sec.appendChild(el("div", "lexhint masked-tip",
          "<b>具体词条不在页面显示。</b>名单在 <code>sc_lex.py</code> 的 "
          + "SENSITIVE_LEADER / SENSITIVE_FIGURE / SENSITIVE_SYMBOL 里，"
          + "要增删直接改文件（或告诉我加谁）。这里只告诉你「收录了多少条、怎么判」。"));
      } else {
        const box = el("div", "lexwords");
        (g.words || []).forEach((w) => {
          const chip = el("span", "kw lw lw-b");
          chip.textContent = w;
          box.appendChild(chip);
        });
        sec.appendChild(box);
      }
      if ((g.actions || []).length) {
        const aWrap = el("div", "sens-acts");
        aWrap.appendChild(el("div", "lexhint",
          "<b>什么算危险动作（和上面的专名同框就删图）：</b>"
          + "单独出现全是普通词——「下载」「真相」「抗议」满群都是，配上专名才算数。"));
        g.actions.forEach((a) => {
          const row = el("div", "sens-act-row");
          row.appendChild(el("div", "sens-act-k", esc(a.label)));
          const ab = el("div", "lexwords");
          (a.words || []).forEach((w) => {
            const chip = el("span", "kw lw lw-b");
            chip.textContent = w;
            ab.appendChild(chip);
          });
          row.appendChild(ab);
          aWrap.appendChild(row);
        });
        sec.appendChild(aWrap);
      }
      body.appendChild(sec);
    });

    if ((LEX.sensitiveDeal || []).length) {
      const sec = el("div", "sens-grp");
      sec.appendChild(el("div", "sens-grp-head",
        `<b>什么算交易动作</b><span class="chip">配品类词才生效</span>`
        + `<span class="chip">${LEX.sensitiveDeal.length} 个</span>`));
      sec.appendChild(el("div", "lexhint",
        "这些词单独出现<b>什么也不算</b>（「服务」「价格」「群」闲聊里到处都是），"
        + "只有和上面的品类词同时出现，才说明是在卖东西 / 拉人。"));
      const box = el("div", "lexwords");
      LEX.sensitiveDeal.forEach((w) => {
        const chip = el("span", "kw lw lw-b");
        chip.textContent = w;
        box.appendChild(chip);
      });
      sec.appendChild(box);
      body.appendChild(sec);
    }

    body.appendChild(el("div", "lexhint",
      "这张表不开放编辑：关掉内置等于把安全闸门拆了。要调整「拦下来之后怎么处理」，"
      + "去左边「敏感内容与隐私」。"));
  };

  paintHead();
  wrap.appendChild(head);
  wrap.appendChild(body);
  if (LEX.reveal) { body.classList.remove("hide"); paintBody(); }
  return wrap;
}

/* 政治类三个开关（折字总开关 / 点名对象 / 一律进隔离区）。
   它们在 schema 里挂在 hidden 的 lex 段上，只由下面「必拦规则 → 政治负面」这一行渲染，
   左栏不再单独出一段——同一个「政治负面」以前有两套入口，改哪边都像没生效。 */
function politicalFields() {
  const lex = ((S.schema || {}).sections || []).find((s) => s.id === "lex");
  return (((lex || {}).fields) || []).filter((f) =>
    f.path === "sensitive.variant_match" || String(f.path).indexOf("sensitive.political_") === 0);
}

function hardRow(r) {
  const wrap = el("div", "hardrow" + (r.on ? "" : " off"));
  const head = el("div", "lexhead lexhead-click hardrow-head");
  const body = el("div", "lexbody" + (LEX.hardOpen.has(r.code) ? "" : " hide"));
  let words = [...(r.any || []), ...((r.all || []).flat())];
  // 去重保序：组合规则里两组可能有同一个词
  words = words.filter((w, i) => words.indexOf(w) === i);
  let on = (r.intercept !== undefined) ? !!r.intercept : !!r.on;
  let dirty = false;

  const paintHead = () => {
    // 政治类这一行显示的是「政治类」而不是「政治负面」：它下面挂的三个开关
    // （折字总开关 / 点名对象 / 一律进隔离区）管的是整块政治判据，不只是负面那条。
    const isPol = r.code === "political_negative";
    const polN = (S.cfg["sensitive.political_terms"] || []).length;
    const polFold = !!S.cfg["sensitive.variant_match"];
    const chips = isPol
      ? `<span class="chip manual">认词 + 认折字</span>
         <span class="chip">折字${polFold ? "开" : "关"}</span>
         <span class="chip">点名对象 ${polN} 个</span>`
      : `${(r.kinds || []).map((k) => `<span class="chip">${esc(k)}</span>`).join("")}
         <span class="chip">${r.mode === "all" ? "两类词同时出现才拦" : "命中任一词就拦"}</span>
         <span class="chip">${words.length} 个词</span>`;
    head.innerHTML = `
      <span class="harddot ${on ? "on" : "off"}"></span>
      <b>${esc(isPol ? "政治类" : r.name)}</b>
      ${chips}
      ${dirty ? `<span class="badge-sm warn">未保存</span>` : ""}
      <span class="spacer"></span>
      <label class="switch hard-en-sw" title="勾选后，这条规则命中时直接拦截内容（需总开关「命中规则时拦截内容」打开）；取消勾选 = 仍检测，但命中只标记并转审核群，方便人工审核">
        <input type="checkbox"${on ? " checked" : ""}><span class="track"></span><span class="state">${on ? "拦截" : "不拦"}</span>
      </label>
      <button class="btn xs ghost hard-toggle">${LEX.hardOpen.has(r.code) ? "收起" : "查看 / 改词"}</button>`;
    const _en = head.querySelector(".hard-en-sw input");
    if (_en) _en.onchange = async (e) => {
      e.stopPropagation();
      const next = !!_en.checked;
      on = next;
      dirty = true;
      _hardDraft(r.code, words, next, r.builtin || []);
      paintHead();
    };
    head.querySelector(".hard-en-sw").onclick = (e) => e.stopPropagation();
    head.querySelector(".hard-toggle").onclick = (e) => { e.stopPropagation(); toggle(); };
  };

  const toggle = () => {
    const open = body.classList.toggle("hide") === false;
    if (open) LEX.hardOpen.add(r.code); else LEX.hardOpen.delete(r.code);
    paintBody();
    paintHead();
  };
  head.onclick = toggle;

  const paintBody = () => {
    if (body.classList.contains("hide")) return;
    body.innerHTML = "";
    body.appendChild(el("div", "lexhint", `<b>拦什么：</b>${esc(r.what || r.desc || "")}`));
    if (r.safe) body.appendChild(el("div", "lexhint", `<b>不会误伤：</b>${esc(r.safe)}`));


    // 政治负面：这条规则的「词」就是下面的点名对象，不另开一个词表框。
    // 以前这里有一个空词表 + 左栏另有一份「点名对象」，两边都写着政治负面，
    // 用户在哪个框里加词都只对一半生效。
    if (r.code === "political_negative") {
      body.appendChild(el("div", "lexhint",
        "<b>这条的词写在这里：</b>下面的「点名对象」就是它的词表，"
        + "再配上内置的动作词（倒台/被查/叛逃/镇压/独裁/政变/暗杀…）才成立。"
        + "光有名字不拦，所以不用把新闻里常见的人一股脑塞进来。"));
      politicalFields().forEach((f) => body.appendChild(renderField(f)));
      // 值改了要让上面的「点名对象 N 个 / 折字开」跟着变；只绑一次，别每展开一次叠一层。
      if (!body.dataset.polBound) {
        body.dataset.polBound = "1";
        body.addEventListener("change", paintHead);
      }
      return;
    }
    const wordsBox = el("div", "lexwords lexwords-edit");
    if (!words.length) wordsBox.appendChild(el("span", "lexhint", "这张表现在是空的：这条规则命中不了任何东西。"));
    words.forEach((w) => {
      const isB = (r.builtin || []).includes(w);
      const chip = el("span", "kw lw" + (isB ? " lw-b" : " lw-c"));
      chip.innerHTML = `${esc(w)}<i class="lw-x" title="停用这个词（可恢复）">×</i>`;
      chip.title = isB ? "内置词 · 点 × 停用" : "你加的 · 点 × 删掉";
      chip.querySelector(".lw-x").onclick = async (e) => {
        e.stopPropagation();
        const res = await _askRiskOne("hard:" + r.code + ":wordoff",
          "必拦规则 · " + (r.name || r.code),
          (isB ? "停用词：" : "删掉词：") + w,
          _hardRiskText(r, "word", w, isB),
          `以后在「${r.name || r.code}」规则里停用/删词时不再提示（换别的词库仍会提醒）`);
        if (!res.ok) return;
        words = words.filter((v) => v !== w);
        dirty = true;
        _hardDraft(r.code, words, on, r.builtin || []);
        paintBody(); paintHead();
      };
      wordsBox.appendChild(chip);
    });
    body.appendChild(wordsBox);

    const addRow = el("div", "lexadd");
    const addInp = el("input", "lex-inp");
    addInp.placeholder = "加一个词，回车确认（比如这一条漏掉的某个说法）";
    const add = () => {
      const vals = String(addInp.value || "").split(/[,，、\s]+/).map((x) => x.trim()).filter(Boolean);
      if (!vals.length) return;
      vals.forEach((v) => { if (!words.includes(v)) words.push(v); });
      addInp.value = "";
      dirty = true;
      _hardDraft(r.code, words, on, r.builtin || []);
      paintBody(); paintHead();
    };
    addInp.onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); add(); } };
    addRow.appendChild(addInp);
    addRow.appendChild(mkBtn("添加", "", add));
    body.appendChild(addRow);

    const bar = el("div", "prompt-bar");
    bar.appendChild(el("span", "cnt", "改动先记草稿，点底部「保存」或右上角「保存并热更新」生效"));
    bar.appendChild(el("span", "spacer"));
    bar.appendChild(mkBtn("恢复默认", "ghost", async () => {
      if (!window.confirm(`把「${r.name}」恢复成程序自带的词表？\n\n· 你加的、停用的词都会清空\n· 7 条规则里其他规则不受影响`)) return;
      words = [...(r.builtin || [])];
      on = true;
      _hardDraft(r.code, words, true, r.builtin || []);
      dirty = true;
      paintBody(); paintHead();
    }));
    body.appendChild(bar);
  };

  async function saveHard(code, ws, wantOn) {
    try {
      const res = await api("/api/action", {
        method: "POST",
        body: JSON.stringify({ action: "hard_save", payload: {
          code, words: ws, on: wantOn === undefined ? on : !!wantOn } }),
      });
      if (res.ok === false) return toast("没保存", "err", res.error || "", 7000);
      if (res.config) Object.assign(S.cfg, res.config);
      toast(res.title || "已保存", "ok", res.message || "", 4000);
      const fresh = await api("/api/lex");
      LEX.hard = fresh.hard || LEX.hard;
      LEX.hardVlm = fresh.hard_vlm || LEX.hardVlm;
      LEX.status = fresh.status || LEX.status;
      const nr = (LEX.hard?.rules || []).find((x) => x.code === code);
      if (nr) {
        words = [...(nr.any || []), ...((nr.all || []).flat())]
          .filter((w, i, a) => a.indexOf(w) === i);
        on = (nr.intercept !== undefined) ? !!nr.intercept : !!nr.on;
        Object.assign(r, nr);
      }
      dirty = false;
      paintHead(); paintBody();
    } catch (e) {
      toast("保存失败", "err", String((e && e.message) || e), 7000);
    }
  }

  async function resetHard(code) {
    try {
      const res = await api("/api/action", {
        method: "POST",
        body: JSON.stringify({ action: "hard_reset", payload: {} }),
      });
      if (res.ok === false) return toast("没恢复", "err", res.error || "", 7000);
      toast("已恢复默认", "ok", res.message || "", 4000);
      const fresh = await api("/api/lex");
      LEX.hard = fresh.hard || LEX.hard;
      LEX.hardVlm = fresh.hard_vlm || LEX.hardVlm;
      const nr = (LEX.hard?.rules || []).find((x) => x.code === code);
      if (nr) {
        words = [...(nr.any || []), ...((nr.all || []).flat())]
          .filter((w, i, a) => a.indexOf(w) === i);
        on = (nr.intercept !== undefined) ? !!nr.intercept : !!nr.on;
        Object.assign(r, nr);
      }
      dirty = false;
      paintHead(); paintBody();
    } catch (e) {
      toast("恢复失败", "err", String((e && e.message) || e), 7000);
    }
  }

  paintHead();
  if (LEX.hardOpen.has(r.code)) paintBody();
  wrap.appendChild(head);
  wrap.appendChild(body);
  return wrap;
}

/* ------------------------------------------------ AI 提示词 */
/* 仅显示层：把编辑稿里「分类含义 / 判定口径」两段（legend / rules_block）的
   「；分类名=…」「；分类名：…」分隔符换成换行，让每条口径各占一行、一眼能扫。
   后端存储/拼装的格式不变（还是「；」分隔），保存时后端按「分类名 =/：」正则定位，
   换行只是空白、不影响解析。分类名从 S.cats 取，只在「；」紧跟已知分类名时才断行，
   不会把口径描述里本来就有的「；」误断。 */
function _prettyRulesText(t) {
  if (!t) return t;
  const cats = Object.keys(S.cats || {});
  if (!cats.length) return t;
  const names = cats.map((c) => c.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  const rx = new RegExp("；(?=" + names.join("|") + "[=：])", "g");
  return t.replace(rx, "；\n");
}

/* 反向：保存前把显示层加的分类断行「；\n分类名」还原成「；分类名」，
   这样存回 config / 传给后端的仍是原始「；」分隔格式，本地实际格式不变。 */
function _unprettyRulesText(t) {
  if (!t) return t;
  const cats = Object.keys(S.cats || {});
  if (!cats.length) return t;
  const names = cats.map((c) => c.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  const rx = new RegExp("；\\n(?=" + names.join("|") + "[=：])", "g");
  return t.replace(rx, "；");
}

function promptCard() {
  const card = el("div", "lexcard prompt-card");
  const cur = LEX.draft === null ? (LEX.prompt || "") : LEX.draft;
  // 内置编辑稿：显示时把分类口径按「；」断行（仅显示，不落盘改变格式）
  const bCurRaw = LEX.builtinDraft !== null
    ? LEX.builtinDraft
    : (LEX.builtinEdit || LEX.builtin || LEX.builtinDefault || "");
  const bCur = _prettyRulesText(bCurRaw);
  const bChanged = !!LEX.builtin && !!LEX.builtinDefault && LEX.builtin !== LEX.builtinDefault;
  card.innerHTML = `
    <div class="lexhead">
      <b>AI 提示词</b>
      <span class="chip manual">分类与分数的判据</span>
      <span class="chip">本地 VLM · 云端共用口径</span>
      <span class="spacer"></span>
      <label class="verbosity-inline" title="控制发给云端模型的输出字段多寡，省输出 Token；不改任何一句判定文案，判定结果不变">
        输出精简档
        <select id="verbosity-sel" class="verbosity-sel">
          <option value="conservative">保守（全字段）</option>
          <option value="balanced">平衡（省笑点字段）</option>
          <option value="aggressive">精简（再省挑图）</option>
        </select>
      </label>
    </div>
    <div class="lexhint prompt-why">
      本地 VLM 裁判与云端定稿用的是同一套判定口径：内容先过本地几道免费筛子（广告词 → OCR → 关键词 → 本地模型），
      <b>本地报「拿不准」或够线的条目会带着这套口径交给云端精修</b>。模型读它来决定：
      这条该归到哪个分类、给几分、理由怎么写。所以它<b>不是装饰，是尺子</b>——
      你觉得「明明是日常却被判成二次元图」，那种错判改这里最有效，改词库没用。
    </div>

    <div class="prompt-edit">
      <div class="lexhint"><b>你的补充规则</b>（推荐先改这里）：插在内置口径之后、收尾指令之前，
        与内置冲突时以你的为准。改完点「看拼装结果」确认没有把格式冲掉。</div>
      <textarea class="lex-ta prompt-ta" rows="5"
        placeholder="一条一行，写人话。例如：&#10;食物、餐桌、打卡照一律归日常，不给美图分类&#10;明星八卦给 3 分以下&#10;明确含有挑起性别对立的内容不进行搬运">${esc(cur)}</textarea>
      <div class="prompt-bar">
        <span class="cnt" id="prompt-cnt">${cur.length} 字</span>
        <span class="spacer"></span>
        <button class="btn sm ghost" id="prompt-reset" title="清空你的补充规则，回到内置默认（内置提示词本身不动）">恢复默认</button>
        <button class="btn sm ghost" id="prompt-view" title="看现在真正发出去的那份全文，你写的那段会单独标出来">看拼装结果</button>
        <button class="btn sm primary" id="prompt-save">保存提示词</button>
      </div>
      <div class="prompt-prev hide" id="prompt-prev"></div>

      <div class="prompt-adv">
        <div class="prompt-adv-head" id="adv-head">
          <span class="caret">▾</span><b>内置提示词（高级）</b>
          <span class="chip ${bChanged ? "manual" : ""}" id="adv-state">${bChanged ? "已改过" : "默认"}</span>
          <span class="spacer"></span>
          <span class="lexhint">想连内置口径一起改，再展开</span>
        </div>
        <div class="prompt-adv-body${LEX.advOpen ? "" : " hide"}" id="adv-body">
          <!-- 点开就是一整块：模板原文，三段自动段落的正文已经摊开在里面，直接改。
               以前这里是「说明 + 两个段落框 + 模板框」三层，用户的原话是「不要拆开」。 -->
          <div class="lexhint">
            <b>这份就是发给模型的整份「内置口径」，已经展开成全文，直接改。</b>
          </div>
          <div class="lex-zones">
            <div class="lex-zone ok">
              <div class="lex-zone-h"><span class="dot"></span>可以改 · 这几段就是判定规则本身</div>
              <div class="lex-zone-b">
                <code>[[rules_block]]…[[/rules_block]]</code> 各分类的判定口径（按「分类名：…」写，保存后落到左栏 ✎）；
                <code>[[legend]]…[[/legend]]</code> 分类含义；
                <code>[[beauty_block]]</code> / <code>[[screenshot_block]]</code> 美图、影视截图两段自动正文。
                改标记里面的字就行，别动 <code>[[…]]</code> 这对括号本身。
              </div>
            </div>
            <div class="lex-zone lock">
              <div class="lex-zone-h"><span class="dot"></span>别动 · 程序靠它们认结果</div>
              <div class="lex-zone-b">
                分类清单（增删分类去左栏「分类规则」）、
                <code>{"category":…}</code> 那段固定格式、<code>sensitive_kind</code> 敏感属性取值。
                改乱会让模型吐不出程序认得的 JSON，整条作废。
              </div>
            </div>
            <div class="lex-zone warn">
              <div class="lex-zone-h"><span class="dot"></span>敏感分类只锁「放宽」</div>
              <div class="lex-zone-b">
                色情 / 暴力 / 血腥 / 政治的分数封顶只能<b>往下调</b>，不能删、不能往上抬。
              </div>
            </div>
          </div>
          <div class="lexhint lex-dim">
            还留着的花括号（如 <code>{fact_block}</code>）表示那段现在没启用，去对应开关打开后才会带正文出现。
          </div>
          <textarea class="lex-ta" id="adv-ta" rows="20" spellcheck="false"
            placeholder="这里就是当前生效的整份内置提示词；改完点「保存内置」">${esc(bCur)}</textarea>
          <div class="prompt-bar">
            <span class="cnt" id="adv-cnt">${bCur.length} 字</span>
            <span class="buildstamp" title="后端 .py 文件的构建时间。重启后这里应该是最新时间；如果还是旧的，说明引擎进程没换，面板上看到的一切都是旧代码发的。">${LEX.build ? "引擎 " + esc(LEX.build) : ""}</span>
            <span class="spacer"></span>
            <button class="btn sm ghost" id="adv-full" title="内容很长时可以先收起来，需要时再撑开">收起</button>
            <button class="btn sm ghost" id="adv-default" title="把内置提示词还原成程序自带的默认模板">恢复内置默认</button>
            <button class="btn sm ghost" id="adv-check" title="只检查，不保存">校验</button>
            <button class="btn sm primary" id="adv-save">保存内置</button>
          </div>
          <details class="prompt-fixed-wrap">
            <summary>规则参考：返回格式 + 变量对照（只读）</summary>
            <div class="prompt-fixed" id="adv-fixed"></div>
            <div class="lexhint" id="adv-size"></div>
          </details>
          <div class="prompt-msg" id="adv-msg">${LEX.builtinMsg ? esc(LEX.builtinMsg) : ""}</div>
        </div>
      </div>
    </div>`;

  const ta = card.querySelector(".prompt-ta");
  const cnt = card.querySelector("#prompt-cnt");
  ta.oninput = () => {
    LEX.draft = ta.value;
    cnt.textContent = `${ta.value.length} 字`;
    cnt.className = ta.value.length > 4000 ? "cnt bad" : "cnt";
    autoGrow(ta);
  };
  requestAnimationFrame(() => autoGrow(ta));
  cnt.className = cur.length > 4000 ? "cnt bad" : "cnt";

  // 输出精简档：醒目但不突兀地放在头部，改了就记「待保存」，点底部「保存」生效。
  const vsSel = card.querySelector("#verbosity-sel");
  if (vsSel) {
    vsSel.value = String(S.cfg["llm.prompt_verbosity"] || "conservative");
    vsSel.onchange = () => {
      const v = vsSel.value;
      S.cfg["llm.prompt_verbosity"] = v;
      if (v === String(S.savedCfg && S.savedCfg["llm.prompt_verbosity"])) {
        delete S.dirty["llm.prompt_verbosity"];
      } else {
        S.dirty["llm.prompt_verbosity"] = v;
      }
      document.querySelectorAll('.field[data-path="llm.prompt_verbosity"]')
        .forEach((row) => row.classList.add("dirty"));
      toast("输出精简档", "ok",
        "已记为待保存，点底部「保存」生效；只省输出 Token，判定不变。", 3000);
    };
  }

  card.querySelector("#prompt-save").onclick = async () => {
    // 2026-12-26：保存「补充规则」前弹一次温和提醒。这里写的规则会插进发给模型的
    // 判定口径、且优先级高于内置口径，改的是模型「怎么判」，不是词库那种「看到就拦」——
    // 若写的内容导致内容被不当转发，责任在写这条规则的人。提醒措辞不点破、不甩锅，
    // 只把「这条规则的效力与边界」说清楚，让用户自己掂量。
    if (ta.value && ta.value.trim()) {
      const acked = _riskAckSet().has("prompt:save:extra");
      if (!acked) {
        const res = await _askRiskOne(
          "prompt:save:extra",
          "补充规则",
          "写入自定义判定口径（优先级高于内置）",
          "这段文字会作为「判定口径」交到模型手里，且冲突时以它为准。它决定内容怎么归类、给几分、能不能发。若据此放行了不当内容，影响由撰写这条规则的人承担。",
          "以后保存补充规则不再提示"
        );
        if (!res.ok) return;
      }
    }
    try {
      const r = await api("/api/action", {
        method: "POST",
        body: JSON.stringify({ action: "prompt_save", payload: { text: ta.value } }),
      });
      if (r.ok === false) return toast("没保存", "err", r.error || "", 7000);
      if (r.config) Object.assign(S.cfg, r.config);
      LEX.prompt = ta.value;
      LEX.draft = null;
      toast(r.title || "已保存", "ok", r.message || "", 5000);
    } catch (e) {
      toast("保存失败", "err", String((e && e.message) || e), 7000);
    }
  };

  card.querySelector("#prompt-reset").onclick = async () => {
    if (!window.confirm("清空你的补充规则，回到内置默认？\n\n· 只清掉你写的那段\n· 内置提示词不会动\n· 想找回刚才写的，可以去 config.yaml 的历史备份里翻")) return;
    try {
      const r = await api("/api/action", { method: "POST", body: JSON.stringify({ action: "prompt_reset" }) });
      if (r.ok === false) return toast("没重置", "err", r.error || "", 7000);
      if (r.config) Object.assign(S.cfg, r.config);
      ta.value = "";
      LEX.prompt = "";
      LEX.draft = null;
      cnt.textContent = "0 字";
      toast("已恢复默认", "ok", "内置提示词原样保留，你加的那段已清空", 5000);
    } catch (e) {
      toast("重置失败", "err", String((e && e.message) || e), 7000);
    }
  };

  card.querySelector("#prompt-view").onclick = () => showPromptPreview(card.querySelector("#prompt-prev"));

  /* ---------- 内置模板：默认收起，展开才编辑 ---------- */
  const advBody = card.querySelector("#adv-body");
  const advTa = card.querySelector("#adv-ta");
  const advCnt = card.querySelector("#adv-cnt");
  const advMsg = card.querySelector("#adv-msg");
  const advSize = card.querySelector("#adv-size");
  const fixed = card.querySelector("#adv-fixed");
  fixed.textContent = LEX.fixed || "（正在读取固定格式…）";

  // 文本框本身是可滚动的，看起来「只显示了一半」其实是被裁在可视区里。
  // 这里把行数/字数写在上面，再给一个「看全文」把高度撑到内容那么高。
  const sizeHint = () => {
    const v = String(advTa.value || "");
    const lines = v.split("\n").length;
    const tail = v.trim().slice(-26).replace(/\s+/g, " ");
    if (advCnt) advCnt.textContent = `${v.length} 字 · ${lines} 行`;
    advSize.innerHTML = `模板共 <b>${lines}</b> 行 / <b>${v.length}</b> 字，` +
      `最后一行是「…${esc(tail)}」—— 对得上就说明整份都在这儿，没被裁。` +
      `<span style="color:var(--muted)"> 与上面「正在真正发出的全文」只差两处：` +
      `[[…]] 段落标记、未启用段落留下的花括号（如 {fact_block}）；` +
      `那段全文还多「补充提示词」和末尾收尾指令。</span>`;
  };
  // 默认就是「全文」：用户要的是「看完整原文」，不是先看 20 行再点一次按钮。
  let advFull = true;
  let advW = 0;
  const fitAdv = () => {
    if (!advFull) {
      advTa.style.height = "";
      advTa.style.overflowY = "";
      advW = 0;
    } else {
      // 先归零再量：量到的才是「按当前宽度折行后」的真实内容高度。
      advTa.style.height = "auto";
      const full = Math.ceil(advTa.scrollHeight) + 2;
      advTa.style.height = full + "px";
      // 以前这里写死 overflowY="hidden"：展开高级区时下面的「拼装全文」一渲染，
      // 页面变长、出现滚动条、可编辑区宽度少 17px → 折行变多 → 尾巴超出被静默裁掉，
      // 连滚动条都没有。现在留 auto：不溢出时不显示滚动条，真溢出也能看见、能滚。
      advTa.style.overflowY = "auto";
      advW = advBody.clientWidth;
    }
    const btn = card.querySelector("#adv-full");
    if (btn) btn.textContent = advFull ? "收起" : "看全文";
  };
  // 宽度一变（页面滚动条出现/消失、窗口拉伸、侧栏折叠）行数就变，旧高度立刻不够。
  // 观察 advBody 而不是 textarea 本身：textarea 改高度不会改自己的宽度，不会自激。
  if (window.ResizeObserver) {
    new ResizeObserver(() => {
      if (!advFull) return;
      const w = advBody.clientWidth;
      if (!w || Math.abs(w - advW) < 2) return;
      fitAdv();
    }).observe(advBody);
  }
  window.addEventListener("resize", () => { if (advFull) fitAdv(); });
  sizeHint();
  card.querySelector("#adv-full").onclick = () => {
    advFull = !advFull;
    fitAdv();
  };
  card.querySelector("#adv-head").onclick = (e) => {
    e.preventDefault();
    LEX.advOpen = !LEX.advOpen;
    advBody.classList.toggle("hide", !LEX.advOpen);
    if (LEX.advOpen) {
      // 三次重算，谁都可能踩空：同步这次保证展开就有高度，
      // rAF 这次等布局，260ms 这次等页面宽度稳定后的新折行。
      fitAdv();
      requestAnimationFrame(fitAdv);
      setTimeout(fitAdv, 260);
      // 这里不再顺手摊开「看拼装结果」：点开高级区只是想改提示词，
      // 一下子把下面那份全文也拉出来，页面瞬间长两屏，还要多滚一屏才回到框里。
      // 要看全文就点「看拼装结果」那个按钮。
    }
  };
  advTa.oninput = () => {
    LEX.builtinDraft = advTa.value;
    advCnt.textContent = `${advTa.value.length} 字`;
    sizeHint();
    if (advFull) fitAdv();
  };
  if (LEX.advOpen) {
    requestAnimationFrame(fitAdv);
  }

  const say = (kind, text) => {
    LEX.builtinMsg = text;
    advMsg.className = "prompt-msg " + kind;
    advMsg.textContent = text;
  };

  const check = async (quiet) => {
    try {
      const r = await api("/api/action", {
        method: "POST",
        body: JSON.stringify({ action: "prompt_check", payload: { text: _unprettyRulesText(advTa.value) } }),
      });
      const errs = (r.detail && r.detail.errors) || [];
      const warns = (r.detail && r.detail.warnings) || [];
      if (errs.length) return say("err", "不能保存：\n· " + errs.join("\n· "));
      if (warns.length) return say("warn", "可以保存，但留意：\n· " + warns.join("\n· "));
      say("ok", r.message || "格式检查通过。");
      if (!quiet) toast("检查通过", "ok", "返回格式和变量都没漏", 4000);
    } catch (e) {
      say("err", "检查失败：" + String((e && e.message) || e));
    }
  };

  card.querySelector("#adv-check").onclick = () => check(false);
  card.querySelector("#adv-default").onclick = async () => {
    if (!window.confirm("把内置提示词还原成程序自带的默认模板？\n\n· 你在「内置」里改的那份会被清掉\n· 补充规则不受影响")) return;
    advTa.value = _prettyRulesText(LEX.builtinEditDefault || LEX.builtinDefault || "");
    LEX.builtinDraft = advTa.value;
    advCnt.textContent = `${advTa.value.length} 字`;
    sizeHint();
    if (advFull) fitAdv();
    say("ok", "已填回默认模板，点「保存内置」才生效。");
  };
  card.querySelector("#adv-save").onclick = async () => {
    try {
      // 显示层把分类口径按「；」断行了，保存前先还原成原始「；」分隔格式再比较/回传，
      // 这样「本地实际格式不变」，也不至于把默认内容当成「用户改过」多存一份。
      const rawVal = _unprettyRulesText(advTa.value);
      // 与默认编辑稿一字不差 = 还是默认，存空串。这样 config.yaml 里不会多出一份
      // 跟代码同步不上的巨型文本，将来升级默认模板也不会被旧文本顶住。
      const same = rawVal.trim() === String(LEX.builtinEditDefault || "").trim();
      const payloadText = same ? "" : rawVal;
      const r = await api("/api/action", {
        method: "POST",
        body: JSON.stringify({ action: "prompt_save_builtin", payload: { text: payloadText } }),
      });
      if (r.ok === false) return say("err", r.error || "没保存");
      if (r.config) Object.assign(S.cfg, r.config);
      LEX.builtin = (r.detail && r.detail.template !== undefined)
        ? r.detail.template : payloadText;
      LEX.builtinEdit = advTa.value;
      LEX.builtinDraft = null;
      LEX.builtinDefault = (r.detail && r.detail.default) || LEX.builtinDefault;
      if (r.detail && r.detail.default) LEX.builtinEditDefault = r.detail.default;
      // 含义 / 口径是在这个框里改的，后端已经写进各分类的 desc / rule：
      // 把左栏那份一起换掉，再拿「按新配置展开的那一版」回填框里——
      // 否则左边还显示旧说法，用户会以为只改了一边。
      if (r.detail && r.detail.categories) {
        S.cats = r.detail.categories;
        if (typeof renderCats === "function") renderCats();
      }
      if (r.detail && r.detail.editor) {
        advTa.value = _prettyRulesText(r.detail.editor);
        LEX.builtinEdit = advTa.value;
        if (typeof sizeHint === "function") sizeHint();
        if (advFull) fitAdv();
      }
      LEX.builtinMsg = r.message || "已保存";
      const st = card.querySelector("#adv-state");
      if (st) st.textContent = payloadText.trim() ? "已改过" : "默认";
      toast(r.title || "已保存", "ok", r.message || "", 5000);
    } catch (e) {
      say("err", "保存失败：" + String((e && e.message) || e));
    }
  };


  return card;
}

async function showPromptPreview(box, opts) {
  if (!box) return;
  const quiet = !!(opts && opts.noScroll);
  try {
    const r = await api("/api/action", { method: "POST", body: JSON.stringify({ action: "prompt_preview" }) });
    const d = r.detail || {};
    const segs = d.segments || [];
    const text = d.text || "";
    let inner;
    if (segs.length) {
      // 按后端给的分段渲染：内置 / 你的补充 / 收尾三块各自成段。
      // 以前是「从『你追加的规则』四个字开始一直高亮到结尾」，
      // 连后面的收尾指令都一起圈了进去，看着就像高亮错位。
      inner = segs.map((s) => `
        <div class="seg ${s.kind === "extra" ? "seg-extra" : ""}">
          <div class="seg-label">${esc(s.label || "")}${s.chars ? ` · ${s.chars} 字` : ""}</div>
          <pre class="seg-body">${esc(s.text || "")}</pre>
        </div>`).join("");
    } else {
      inner = `<div class="seg"><pre class="seg-body">${esc(text)}</pre></div>`;
    }
    box.classList.remove("hide");
    box.innerHTML = `<div class="prev-head"><span>现在真正发出去的全文 · ${text.length} 字
        ${d.has_custom ? "（黄色那块是你写的）" : "（还没有你的补充规则）"}
        ${d.broken ? " · ⚠ 当前内置模板有问题，见下方提示" : ""}</span>
        <span class="spacer"></span>
        <button class="btn xs ghost" id="prev-close" title="把这份拼装预览收起来">收起</button></div>${inner}`;
    const _pc = box.querySelector("#prev-close");
    if (_pc) _pc.onclick = () => box.classList.add("hide");
    if (!quiet) box.scrollIntoView({ block: "nearest", behavior: "smooth" });
  } catch (e) {
    toast("预览失败", "err", String((e && e.message) || e), 7000);
  }
}

/* ------------------------------------------------ 测试台 */
function lexTestCard() {
  const card = el("div", "lexcard");
  const sel = el("select", "lex-sel");
  // 广告词已经挪进「必拦规则」卡片，但测试框还得能测它 ——
  // 下拉里补一条，顺序放最前（最常拿它试）。
  const testKinds = [{ id: "ad", label: "广告词" }]
    .concat(LEX.kinds.filter((k) => k.id !== "ad"));
  testKinds.forEach((k) => {
    const o = el("option", "", esc(k.label));
    o.value = k.id;
    sel.appendChild(o);
  });
  sel.value = "ad";
  const ta = el("textarea", "lex-ta");
  ta.placeholder = "粘一段样例文本，比如：加我vx：abc123，扫码进群领福利";
  ta.rows = 2;
  const out = el("div", "lex-out");
  const bar = el("div", "prompt-bar");
  bar.appendChild(el("span", "cnt", "改了词先在这儿试一下"));
  bar.appendChild(el("span", "spacer"));
  bar.appendChild(mkBtn("测一下", "primary", async () => {
    try {
      const t = await api("/api/action", {
        method: "POST",
        body: JSON.stringify({ action: "lex_test", payload: { kind: sel.value, text: ta.value } }),
      });
      const d = t.detail || {};
      const hits = d.hits || [];
      out.innerHTML = hits.length
        ? `命中 <b>${hits.length}</b> 处：${hits.map((h) => `<span class="kw">${esc(h)}</span>`).join("")}
           <br><span style="color:var(--muted)">正则长度 ${(d.pattern || "").length} · 参与匹配的词 ${d.words} 个</span>`
        : `<span style="color:var(--muted)">没命中。${esc(d.error || "要不要把想抓的写法加到「附加正则」里？")}</span>`;
    } catch (e) {
      out.innerHTML = `<span style="color:var(--red)">${esc(e.message)}</span>`;
    }
  }));
  card.appendChild(el("div", "lexhead", `<b>试一下</b><span class="chip">不花钱，本地正则</span>`));
  card.appendChild(bar);
  card.appendChild(sel);
  card.appendChild(ta);
  card.appendChild(out);
  return card;
}

/* ------------------------------------------------ 单张词表 */
/* 面板只让用户面对「一张表」：看见的就是生效的。
   保存时后端 sc_lex.plan() 反推成「追加 / 停用」两份清单，
   所以删内置词、改内置词都能撤销（恢复默认就回来了）。 */
function lexCard(kind) {
  const st = LEX.status[kind] || {};
  const meta = LEX.kinds.find((k) => k.id === kind) || { label: kind };
  const parts = st.parts || {};
  const builtinActive = parts.builtin || [];
  const dropped = parts.dropped || [];
  const builtinAll = new Set([...builtinActive, ...dropped]);
  let words = [...builtinActive, ...(parts.custom || [])];
  let extra = st.extra_regex || "";
  let dirty = false;

  const card = el("div", "lexcard" + (st.ok === false ? " bad" : ""));
  card.dataset.kind = kind;

  const head = el("div", "lexhead lexhead-click");
  const body = el("div", "lexbody" + (LEX.open.has(kind) ? "" : " hide"));
  const counts = () => {
    const nb = words.filter((w) => builtinAll.has(w)).length;
    const nc = words.length - nb;
    const nd = [...builtinAll].filter((w) => !words.includes(w)).length;
    return { nb, nc, nd };
  };

  function paintHead() {
    const c = counts();
    head.innerHTML = `
      <b>${esc(st.label || meta.label)}</b>
      <span class="chip">内置 ${c.nb}</span>
      <span class="chip">你加的 ${c.nc}</span>
      <span class="chip">生效 ${c.nb + c.nc}</span>
      ${c.nd ? `<span class="chip manual">已停用 ${c.nd}</span>` : ""}
      <span class="badge-sm ${st.ok ? "ok" : "bad"}">${st.ok ? "正则正常" : "正则有错"}</span>
      ${dirty ? `<span class="badge-sm warn">未保存</span>` : ""}
      <span class="spacer"></span>
      <button class="btn xs ghost lex-toggle">${LEX.open.has(kind) ? "收起" : `查看全部 ${c.nb + c.nc} 个词`}</button>`;
    head.querySelector(".lex-toggle").onclick = (e) => {
      e.stopPropagation();
      toggle();
    };
    head.title = LEX.open.has(kind) ? "单击收起" : "单击展开：看全部词、增删改";
  }

  function toggle() {
    const open = body.classList.toggle("hide") === false;
    if (open) LEX.open.add(kind); else LEX.open.delete(kind);
    // 展开时必须真的把词画出来：以前只切 class，body 一直是空的，
    // 点「查看全部 42 个词」看到的是一片空白，像是按钮坏了。
    paintAll();
  }
  head.onclick = toggle;

  function paintBody() {
    body.innerHTML = "";
    const c = counts();
    const st2 = LEX.status[kind] || {};

    const wordsBox = el("div", "lexwords lexwords-edit");
    if (!words.length) {
      wordsBox.appendChild(el("span", "lexhint", "这张表现在是空的：命中不了任何东西。"));
    }
    words.forEach((w) => {
      const isB = builtinAll.has(w);
      const chip = el("span", "kw lw" + (isB ? " lw-b" : " lw-c"));
      chip.innerHTML = `${esc(w)}<i class="lw-x" title="${isB ? "停用这个内置词（可恢复）" : "删掉这个词"}">×</i>`;
      chip.title = (isB ? "内置词 · 双击改名" : "自己加的 · 双击改名");
      chip.querySelector(".lw-x").onclick = async (e) => {
        e.stopPropagation();
        const label = st.label || meta.label;
        const res = await _askRiskOne("lex:" + kind + ":wordoff", "词库 · " + label,
          (isB ? "停用词：" : "删掉词：") + w,
          _lexWordRiskText(label, kind, w, isB),
          `以后在「${label}」词库里停用/删词时不再提示（换别的词库仍会提醒）`);
        if (!res.ok) return;
        words = words.filter((v) => v !== w);
        dirty = true;
        _lexDraft(kind, words, extra);
        paintAll();
      };
      chip.ondblclick = () => startEdit(chip, w);
      wordsBox.appendChild(chip);
    });
    body.appendChild(wordsBox);

    // 改一个词 = 原地换掉：内置词改完会变成「停用旧的 + 追加新的」，效果一样且能撤销
    function startEdit(chip, old) {
      const inp = el("input", "lw-edit");
      inp.value = old;
      wordsBox.replaceChild(inp, chip);
      inp.focus();
      inp.select();
      const finish = (commit) => {
        const v = inp.value.trim();
        if (commit && v && v !== old) {
          words = words.map((x) => (x === old ? v : x));
          // 改名后可能出现重复，去重（保留第一次出现的位置）
          words = words.filter((x, i) => words.indexOf(x) === i);
          dirty = true;
          _lexDraft(kind, words, extra);
        }
        paintAll();
      };
      inp.onblur = () => finish(true);
      inp.onkeydown = (e) => {
        if (e.key === "Enter") { e.preventDefault(); inp.onblur = null; finish(true); }
        else if (e.key === "Escape") { inp.onblur = null; finish(false); }
      };
    }

    if (c.nd) {
      const row = el("div", "lexre lexdrop");
      const names = [...builtinAll].filter((w) => !words.includes(w));
      // 停用词一多就是一堵墙：默认先给 40 个，剩下的折叠起来点开看。
      // 以前这一行不换行，后面的词直接被裁掉，看起来像「只显示了前面几个」。
      const CAP = 40;
      const shown = LEX.dropOpen.has(kind) ? names : names.slice(0, CAP);
      row.innerHTML = `<span>已停用 ${names.length} 个</span>` + shown.map((w) =>
        `<span class="kw lw-off" data-w="${esc(w)}" title="点一下恢复">${esc(w)}</span>`).join("")
        + (names.length > CAP
          ? `<span class="lw-more" data-more="1">${LEX.dropOpen.has(kind) ? "收起" : `还有 ${names.length - CAP} 个 · 展开`}</span>`
          : "");
      row.querySelectorAll(".lw-off").forEach((n) => {
        n.onclick = () => {
          words.push(n.dataset.w);
          dirty = true;
          _lexDraft(kind, words, extra);
          paintAll();
        };
      });
      const more = row.querySelector(".lw-more");
      if (more) {
        more.onclick = () => {
          if (LEX.dropOpen.has(kind)) LEX.dropOpen.delete(kind); else LEX.dropOpen.add(kind);
          paintAll();
        };
      }
      body.appendChild(row);
    }

    const addRow = el("div", "lexadd");
    const inp = el("input", "lex-inp");
    inp.placeholder = "加一个词，回车确认（支持一次粘多个：加微信、扫码、进群）";
    const add = () => {
      const vals = String(inp.value || "").split(/[,，、\s]+/).map((x) => x.trim()).filter(Boolean);
      if (!vals.length) return;
      vals.forEach((v) => { if (!words.includes(v)) words.push(v); });
      inp.value = "";
      dirty = true;
      _lexDraft(kind, words, extra);
      paintAll();
    };
    inp.onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); add(); } };
    addRow.appendChild(inp);
    addRow.appendChild(mkBtn("添加", "", add));
    body.appendChild(addRow);

    const reRow = el("div", "lexadd");
    const reInp = el("input", "lex-inp mono");
    reInp.placeholder = "附加正则（可选），例如 加\\s*微\\s*信|vx[:：]";
    reInp.value = extra;
    reInp.oninput = () => { extra = reInp.value; dirty = true; _lexDraft(kind, words, extra); paintHead(); };
    reRow.appendChild(reInp);
    body.appendChild(reRow);
    if (st2.error) body.appendChild(el("div", "lexre", `<span style="color:var(--red)">${esc(st2.error)}</span>`));

    if (st2.hint) body.appendChild(el("div", "lexhint", esc(st2.hint)));

    const bar = el("div", "prompt-bar");
    bar.appendChild(el("span", "cnt", "改动先记草稿，点底部「保存」或右上角「保存并热更新」生效"));
    bar.appendChild(el("span", "spacer"));
    bar.appendChild(mkBtn("恢复默认", "ghost", async () => {
      if (!window.confirm(`把「${st.label || meta.label}」恢复成内置默认？\n\n· 你加的、停用的、附加正则都会清空\n· 内置表本身不受影响`)) return;
      words = [...builtinAll];
      extra = "";
      _lexDraft(kind, words, "");
      dirty = true;
      paintAll();
    }));
    body.appendChild(bar);
  }

  // 「这张表管什么」常显，不藏在展开里：用户问的第一个问题就是
  // 「这些词是干嘛的、用处在哪」，答案不该等他点开才能看到。
  const docBox = el("div", "lexdoc");
  function paintDoc() {
    const d = (LEX.status[kind] || {}).doc || {};
    if (!d.happen) { docBox.classList.add("hide"); return; }
    docBox.classList.remove("hide");
    docBox.innerHTML = `
      <div class="lexdoc-row"><span class="lexdoc-k">命中后</span><span class="lexdoc-v">${esc(d.happen)}</span></div>
      <div class="lexdoc-row"><span class="lexdoc-k">为什么有它</span><span class="lexdoc-v">${esc(d.why || "")}</span></div>
      <div class="lexdoc-row"><span class="lexdoc-k">长什么样</span><span class="lexdoc-v">${esc(d.example || "")}</span></div>
      <div class="lexdoc-row"><span class="lexdoc-k">什么时候改</span><span class="lexdoc-v">${esc(d.tune || "")}</span></div>`;
  }

  function paintAll() {
    paintHead();
    paintDoc();
    if (!body.classList.contains("hide")) paintBody();
  }

  async function lexAction(bodyObj, okMsg) {
    try {
      const r = await api("/api/action", { method: "POST", body: JSON.stringify(bodyObj) });
      if (r.ok === false) return toast("没保存", "err", r.error || "", 7000);
      if (r.config) Object.assign(S.cfg, r.config);
      toast(okMsg, "ok", r.message || "", 4500);
      // 只刷新这张表的状态，不整页重画（否则提示词的草稿和别的卡的展开状态都会被打断）
      const fresh = await api("/api/lex");
      LEX.status = fresh.status || LEX.status;
      LEX.prompt = fresh.prompt ?? LEX.prompt;
      paintAll();
    } catch (e) {
      toast("保存失败", "err", String((e && e.message) || e), 7000);
    }
  }

  paintHead();
  paintDoc();
  if (LEX.open.has(kind)) paintBody();
  card.appendChild(head);
  card.appendChild(docBox);
  card.appendChild(body);
  return card;
}

/* ------------------------------------------------------------------ 本地模型页 */
/* 面板不发号施令，只把三件事说清楚：
   ① 这台机器现在是什么水平（显卡/显存/服务端口）
   ② 模型库里有哪些东西、能不能全量 offload
   ③ 没有模型也照常跑 —— 这条必须写在页面上，不然用户以为缺依赖 */
const MODELS_CACHE = { models: [], status: {}, server: {}, env: {}, scan_by: "", scan_root: "",
  estimate: {} };
let _modelsProbed = false;
// 正在进行的 /api/models 请求（2026-12-30：初次打开时「预热」和点页签会并发各发一次慢探测，
// 后回来的那次把整页重建，用户刚滚到模型列表就被弹回顶部 → 复用同一请求 + 同一结果只渲染一次）
let _modelsReq = null;
let _modelsSeq = 0;
let _modelsRenderedSeq = 0;

async function openModelsTab(switchTab = true, forceEnv = false) {
  if (switchTab) switchTabTo("models");
  const host = $("models");
  if (!host) return;
  // 第一次打开才真去连服务（要等超时）；之后读缓存，想刷新点「重新体检」
  const probe = forceEnv || (!_modelsProbed && !(MODELS_CACHE.status || {}).checked_at);
  const reuse = _modelsReq && !forceEnv;
  if (!reuse && !MODELS_CACHE.models.length) {
    host.innerHTML = `<div class="callout">正在读模型库、显卡和服务端口…（第一次要 1~2 秒）</div>`;
  } else if (forceEnv && !_modelsReq) {
    toast("正在体检本机…", "", "敲一下显卡和各路模型端口", 2200);
  }
  let entry = reuse ? _modelsReq : null;
  if (!entry) {
    const p = api("/api/models" + (probe ? "?env=1" : ""));
    entry = { promise: p, probe, seq: ++_modelsSeq };
    _modelsReq = entry;
  }
  try {
    const r = await entry.promise;
    if (entry.probe) _modelsProbed = true;
    MODELS_CACHE.models = r.models || [];
    MODELS_CACHE.status = r.status || {};
    MODELS_CACHE.server = r.server || {};
    MODELS_CACHE.env = r.env || {};
    MODELS_CACHE.scan_by = r.scan_by || "";
    MODELS_CACHE.scan_root = r.scan_root || "";
    MODELS_CACHE.estimate = r.estimate || {};
    MODELS_CACHE.vision = r.vision || {};
    // 同一份响应（预热 + 点页签共用）只渲染一次；被更新的请求顶掉的旧请求也不再回写
    if (entry.seq !== _modelsSeq || _modelsRenderedSeq === entry.seq) return;
    _modelsRenderedSeq = entry.seq;
    renderModels(host);
  } catch (e) {
    if (entry.seq === _modelsSeq) host.innerHTML = `<div class="callout">探测失败：${esc(e.message)}</div>`;
  } finally {
    if (_modelsReq === entry) _modelsReq = null;
  }
}

function svcText(svc) {
  // 优先用后端识别出的真实服务名：1234 端口既可能是 LM Studio 也可能是搬史拉起的
  // llama-server，不能按端口号硬叫「LM Studio」。
  const detail = (svc && svc.detail) || [];
  if (detail.length) return detail.map((x) => `${x.name} :${x.port}`).join("、");
  const on = ["ollama", "lmstudio", "llamacpp"].filter((k) => svc && svc[k]);
  if (!on.length) return "都没在跑";
  return on.map((k) => ({ ollama: "Ollama :11434", lmstudio: "本地推理服务 :1234", llamacpp: "llama.cpp :8080" }[k])).join("、");
}

function fmtCtx(n) {
  const v = Number(n || 0);
  return v >= 1024 ? `${Math.round(v / 1024)}k` : String(v);
}

/* 2026-12-30：本地模型页「llama.cpp 推荐与调用说明」弹窗（体检卡新增的显眼提示条入口） */
function showLlamaGuide() {
  let m = $("llama-modal");
  if (!m) {
    m = el("div", "modal");
    m.id = "llama-modal";
    m.innerHTML = `<div class="modal-box" style="width:min(780px,100%)">
      <div class="modal-head"><h3>本地大模型推理工具推荐 llama.cpp：装在哪、搬史怎么调用</h3><span class="x" id="llama-x" title="关闭">✕</span></div>
      <div class="modal-body">
        <p><b>为什么要用它：</b><b>llama.cpp</b> 是轻量级本地 LLM 推理引擎，纯 C/C++ 实现，支持 CPU / CUDA / Vulkan / Metal 等后端，GGUF 量化模型开箱即用；项目里的 <code>llama-server</code> 就是它的 OpenAI 兼容 HTTP 服务。搬史用它做本地 VLM / 裁判 / 安全预筛，不花云端 token、内容不出本机。</p>
        <h4>下载哪个包</h4>
        <ul>
          <li><b>官网/GitHub</b>：<a href="https://github.com/ggml-org/llama.cpp" target="_blank" rel="noopener noreferrer">https://github.com/ggml-org/llama.cpp</a></li>
          <li><b>Windows 预编译版</b>：<a href="https://github.com/ggml-org/llama.cpp/releases" target="_blank" rel="noopener noreferrer">https://github.com/ggml-org/llama.cpp/releases</a><br>
            下载 <code>llama-bXXXX-bin-win-cuda-xx.x-x64.zip</code>（NVIDIA 显卡：按显卡驱动支持的 CUDA 版本选 12.4 或 13.x；AMD/核显选 <code>vulkan</code>；没有独显选 <code>cpu</code>）。解压后确认目录里能看到 <code>llama-server.exe</code>。</li>
        </ul>
        <h4>要提前告诉搬史存放目录吗？——不用手动填，它会自己找</h4>
        <ul>
          <li><b>自动查找顺序</b>（<code>sc_models.find_server()</code>）：
            ① 系统 PATH 里的 <code>llama-server</code>；
            ② 盘符根目录及常见收纳目录下名字以 <code>llama</code> 开头的文件夹（如 <code>D:\\Ai\\llama-b9297-bin-win-cuda-13.1-x64\\</code>）；
            ③ 项目目录根 / <code>tools</code> / <code>bin</code> / <code>llama</code> 下的 <code>llama-server.exe</code>；
            ④ LM Studio 自带的 <code>llama-server.exe</code>。
            多个候选时优先 CUDA 版，再按版本号选最新，不会误用纯 CPU 版。</li>
          <li><b>建议放法</b>：把解压出来的文件夹放到项目下的 <code>llama\\</code> 目录（或任意盘符根目录、<code>D:\\Ai\\llama-…</code>），保证 <code>llama-server.exe</code> 在解压根目录；也可以把该目录加进系统 PATH。</li>
          <li><b>想固定/自动找不到时</b>：在左栏搜索「llama-server 路径」，或到「本地模型 → 本地模型参数 → llama-server 路径」直接填 <code>llama-server.exe</code> 的完整路径（留空 = 自动找）。</li>
          <li><b>模型放哪</b>：GGUF 模型和同目录的 <code>mmproj</code>（视觉投影）放在「本地模型 → 模型库目录」里，程序自动扫描、点「载入」即可，不需要手填模型路径。</li>
        </ul>
        <h4>搬史怎么调用它（两种方式）</h4>
        <ul>
          <li><b>接管已在运行的服务</b>：你自己在 LM Studio 或命令行起好 <code>llama-server</code> 后，搬史通过 OpenAI 兼容接口调用（配置「本地模型地址」，例如 <code>http://127.0.0.1:1234/v1</code> 或 llama.cpp 默认的 8080）；「关闭」时只松手，不杀外部进程。</li>
          <li><b>由搬史拉起</b>：在「本地模型」页点模型上的「载入」，程序用找到的 <code>llama-server.exe</code> 按配置拼命令行启动：<code>-m 模型.gguf --mmproj 视觉投影 -c 上下文 -ngl 层数 --host 127.0.0.1 --port 端口</code>，再带 <code>-fit off / -fa on / --jinja</code> 及采样、并行、缓存等本地模型参数；启动后同样是调它的 HTTP 接口。</li>
        </ul>
        <h4>资源控制边界</h4>
        <ul>
          <li>模型参数配置 / 懒加载（用时才载入）、显存看门狗、动态熔断 / 自动释放显存：<b>只对搬史自己拉起的模型进程生效</b>。</li>
          <li>若用 LM Studio / Ollama 手动载入模型，搬史只是「接管调用」，<b>不控制其加载/卸载时机</b>；显存与模型生命周期由外部工具管理，看门狗不会去 kill 外部进程。</li>
          <li>接管外部模型时仍显示显存预算/警告；显存不足时不会强行拉起第二个模型。</li>
        </ul>
      </div>
      <div class="modal-foot"><span class="scrollhint" style="flex:1">链接在新标签页打开；接管方式与资源控制边界仅针对搬史自身行为</span><button class="btn primary" id="llama-ok">知道了</button></div>
    </div>`;
    document.body.appendChild(m);
    $("llama-x").onclick = () => m.classList.remove("show");
    $("llama-ok").onclick = () => m.classList.remove("show");
    m.addEventListener("click", (ev) => { if (ev.target === m) m.classList.remove("show"); });
  }
  m.classList.add("show");
}

function renderModels(host) {
  const st = MODELS_CACHE.status || {};
  const srv = MODELS_CACHE.server || {};
  const env = MODELS_CACHE.env || {};
  const models = MODELS_CACHE.models || [];
  const g = env.gpu || {};
  const svc = env.services || {};
  const roles = st.roles || {};
  const mainModel = st.main_model || roles.main || st.roles?.main || st.text_model || st.model || "";
  // 2026-12-26：本地只认一个模型——你手动载入 / 程序识别到的那个，自动兼任
  // 裁判（分类/打分）、安全预筛、图文兜底；不再逐个指派角色。
  const mainMode = String((S.cfg || {})["local_model.decide"] || "local") === "local";
  // 重新渲染（重新体检/载入模型后刷新）前先记住左右两栏的滚动位置，渲染完还原，
  // 避免用户正翻到模型列表/参数项时被弹回顶部
  const prevLeft = host.querySelector(".lm-left");
  const prevRight = host.querySelector(".lm-right");
  const keepLeft = prevLeft ? prevLeft.scrollTop : 0;
  const keepRight = prevRight ? prevRight.scrollTop : 0;
  host.innerHTML = "";

  // ① 本机体检（2026-12-31：恢复两行四格紧凑布局，llama.cpp 说明入口放到体检卡右侧、
  //   纵向跨两行，不再单独占一行；横向空间充足时不浪费竖向空间）
  const card = el("div", "envcard");
  card.innerHTML = `
    <div class="envkv">显卡<b title="${esc(g.name || "")}">${esc(g.name || "未检测到独显")}</b></div>
    <div class="envkv">显存<b>${g.free_gb ?? "—"}G 空闲 / ${g.total_mb ? Math.round(g.total_mb / 1024) + "G" : "—"}</b></div>
    <div class="envkv">处理器<b>${env.cpu_cores || "—"} 核 · 内存 ${env.mem_gb || "—"}G</b></div>
    <div class="envkv">本地服务<b>${esc(svcText(svc))}</b></div>
    <button class="envrec-more" id="envrec-more" type="button" title="点开查看：为什么推荐 llama.cpp、怎么下载安装、解压到哪、搬史怎么找到并调用它，以及资源控制边界"><span class="ic">ⓘ</span>本地大模型推理工具推荐 llama.cpp —— 怎么装 / 放哪 / 搬史怎么调用？点此看说明</button>`;
  host.appendChild(card);
  const moreBtn = card.querySelector("#envrec-more");
  if (moreBtn) {
    moreBtn.onclick = () => showLlamaGuide();
    moreBtn.onkeydown = (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); showLlamaGuide(); } };
  }

  // 体检卡下方劈成左右两部分：
  //   左 1/3 = 原本属于本地模型页的内容（状态、模型库、工具条、限量说明…）
  //   右 2/3 = 从「参数配置」搬来的本地模型参数，内部再分两栏显示
  // 左右各自独立滚动、可视高度一致（都撑满剩余高度），右栏参数再多也不会
  // 让左栏先滚完后面挂着一大段空白。
  const split = el("div", "lm-split");
  const leftCol = el("div", "lm-left");
  const rightCol = el("div", "lm-right");
  split.appendChild(leftCol);
  split.appendChild(rightCol);
  host.appendChild(split);
  host = leftCol;   // 后面的原有内容全部追加进左栏

  const advice = env.advice || [];
  if (advice.length) {
    const ad = el("div", "callout");
    ad.innerHTML = advice.map((a) => "· " + esc(a)).join("<br>");
    host.appendChild(ad);
  }

  // 本地推理服务的连接状态（芯片上的「本地模型离线」说的就是这件事）
  const est = MODELS_CACHE.estimate || {};
  const _run = est.running || {};
  const _willEst = !!((est.warn || []).length || est.free_gb);
  const _adoptedNow = !!(st.ok || srv.running);
  // 接管后：不再单独放一张「✓ 已接管」提示条占地方，而是把这张「本地服务在线」
  // 状态卡搬到「检测到本地已有服务」原来的位置显示（同处只保留一份）。
  const _mergeLive = _adoptedNow && !!_run.base && _willEst;
  const live = el("div", "callout");
  const _notAdopt = !!st.not_adopted;
  live.innerHTML = st.ok
    ? `<b>本地服务在线</b> <code>${esc(st.base || "")}</code>　后端 <code>${esc(st.backend || "")}</code>　
       模型 <code>${esc(shortModel(mainModel) || "无")}</code>（自动兼任 裁判 / 安全预筛 / 图文兜底）　
       首字 <b>${st.latency_ms || 0}ms</b>${
         (st.loaded || []).length ? `<br>显存里已加载：${(st.loaded || []).map((x) => `<code>${esc(shortModel(x))}</code>`).join("、")}` : ""}${
         st.warm && st.warm !== mainModel ? `<br>打分实际会先试 <code>${esc(shortModel(st.warm))}</code>` : ""}`
    : `<b>${_notAdopt ? "检测到本地服务，但尚未接管" : "本地模型没在运行"}</b>：${esc(st.error || "还没探测过，点「重新体检」试试")}<br>
       ${esc(st.hint || "不开也能跑 —— 分数会降级为规则初筛，仍然 0 token，只是看不见画面。")}`;
  // 2026-12-27 用户要求：未接管时的「检测到本地服务，但尚未接管 / 本地模型没在运行」块、
  // 以及单模型兼任三角色的说明块，直接不显示（占地方、看着啰嗦）。
  // 已接管时 live 仍会被嵌进下面「显存预算」卡里当「本地服务在线」状态（_mergeLive）。

  // 工具条
  const btns = el("div", "modtools");
  btns.appendChild(mkBtn("重新体检", "", () => openModelsTab(false, true)));
  btns.appendChild(mkBtn("测试打分", "primary", () => runAction("test_local")));
  btns.appendChild(mkBtn("测试 OCR", "", () => runAction("test_ocr")));
  btns.appendChild(mkBtn("测试云端", "", () => runAction("test_llm")));
  btns.appendChild(mkBtn("测试协议端", "", () => runAction("test_ws")));
  btns.appendChild(mkBtn("测安全预筛", "", () => runAction("test_safety")));
  btns.appendChild(mkBtn("查 token 来源", "", () => probeWs()));
  if (!st.ok) btns.appendChild(mkBtn("拉起本地服务", "", () => runAction("start_local")));
  // 2026-12-27 用户要求：不管现在有没有「接管」，只要本机有本地服务在跑（已接管 /
  // 检测到服务但未接管 / 搬屎拉起的遗留 llama-server），都必须有一个能直接停掉、
  // 释放显存的按钮——以前只在已接管时才放，未接管时按钮消失，用户没法「不让它跑了」。
  // 搬屎自己拉起的进程：停止并释放显存；外部服务（LM Studio / Ollama）：只断开不杀。
  const _localUp = !!(srv.running || st.ok || st.online || st.base || _run.base);
  if (_localUp) {
    const rel = mkBtn("释放模型", "", () => doModel("model_unadopt", {}));
    rel.dataset.act = "release";
    rel.title = "停止/断开本地模型：搬屎自己拉起的进程会停止并释放显存；外部服务（LM Studio / Ollama）只断开不杀进程；模型文件不删。";
    btns.appendChild(rel);
  }
  host.appendChild(btns);

  // ② 模型库
  const root = S.cfg["local_model.models_root"] || "";
  const hitRoot = MODELS_CACHE.scan_root || root;
  const head = el("div", "mhead");
  head.innerHTML = `<b>本机模型</b><small>扫描到 ${models.length} 个 · ${esc(hitRoot || "模型目录未设置")}${
    models.length && hitRoot && hitRoot !== root ? "（自动探测到的目录）" : ""}${
    srv.running ? `　·　${srv.external ? "已接管外部的服务 :" + esc(srv.port) : "面板起的服务 :" + esc(srv.port)}` : ""}</small>`;
  host.appendChild(head);

  if (!models.length) {
    const tip = el("div", "callout");
    tip.innerHTML = root
      ? `在 <code>${esc(root)}</code> 里没找到 <code>.gguf</code>。已顺带看过 LM Studio / Ollama 的默认模型库，也是空的。<br>
         把模型文件夹整个丢进去就行，子目录会自动扫（最多 3 层），
         同目录的 <code>mmproj</code> 会自动配成视觉模型 —— 不用填任何参数，刷新即见。`
      : `还没设模型目录，也没在 LM Studio / Ollama 的默认位置找到 gguf。右边参数里找到「模型库目录」，
         填上放 GGUF 的文件夹，剩下的程序自己干：读 GGUF 头拿量化/层数/训练上下文，按空闲显存倒推 ctx 和 offload 层数。`;
    host.appendChild(tip);
  }

  // 资源预估沙盘：阈值设得不合理时先在这里说清楚，
  // 别等用户点了载入、看到一句「显存不足」再猜是不是程序坏了。
  if ((est.warn || []).length || est.free_gb) {
    const box = el("div", "callout estbox");
    const warn = (est.warn || []).map((w) => `<div class="estwarn">⚠ ${esc(w)}</div>`).join("");
    const run = _run;
    // 2026-12-27 用户要求：发现已有服务只提示 + 手动接管，不自动接管；
    // 也不说「不用管显存」——接管后模型仍然占着显存，其它本地模块还要用。
    const runKey = `${run.base || ""}|${run.model || ""}`;
    box.innerHTML = `<b>显存预算</b>　空闲 <code>${Number(est.free_gb || 0).toFixed(1)}G</code>
      ／ 总 <code>${Number(est.total_gb || 0).toFixed(1)}G</code>　
      保留线 <code>${Number(est.floor_gb || 0).toFixed(1)}G</code>　
      → 可给模型用 <code>${Number(est.budget_gb || 0).toFixed(1)}G</code>
      <span style="color:var(--muted)">（预估含 KV cache 与运行时开销，不是文件大小）</span>${warn}`;
    const _warnEl = box.querySelector(".estwarn");
    const _putBeforeWarn = (node) => { if (_warnEl) box.insertBefore(node, _warnEl); else box.appendChild(node); };
    if (_mergeLive) {
      // 已接管：这里就显示「本地服务在线」那张卡（不再另起一块「✓ 已接管」占地方）
      const wrap = el("div", "estrun adopted");
      wrap.dataset.runkey = runKey;
      wrap.appendChild(live);
      const ubar = el("div", "estrun-acts");
      const ub = mkBtn("取消接管", "", () => doModel("model_unadopt", {}));
      ub.dataset.act = "unadopt";
      ub.title = "不想让搬屎再用这个本地模型了？点这里取消接管：搬屎自己拉起的进程会被停掉并释放显存；外部服务只断开不杀进程。";
      ubar.appendChild(ub);
      const hint = el("small", "", "取消接管 = 搬屎不再使用它；若是搬屎拉起的进程会一并停止并释放显存，模型文件不动。");
      wrap.appendChild(ubar);
      wrap.appendChild(hint);
      _putBeforeWarn(wrap);
    } else if (run.base) {
      const tip = el("div", "estrun");
      tip.dataset.runkey = runKey;
      tip.innerHTML = `✓ 检测到本地已有服务：<code>${esc(run.base)}</code>
           当前模型：<code title="${esc(run.model || "")}">${esc(shortModel(run.model) || "未知模型")}</code>
           <div style="margin-top:6px;display:flex;gap:8px;flex-wrap:wrap">
             <button class="btn sm primary" type="button" data-act="adopt">接管当前模型</button>
             <button class="btn sm ghost" type="button" data-act="ignore">忽略</button>
           </div>
           <small style="display:block;margin-top:6px;color:var(--muted)">接管后该模型已占用显存；显存不足时会提示，不会强行再拉第二个模型。</small>`;
      _putBeforeWarn(tip);
      const _adoptBtn = tip.querySelector('[data-act="adopt"]');
      if (_adoptBtn) _adoptBtn.onclick = () => adoptCurrentModel(_adoptBtn);
      const _ignBtn = tip.querySelector('[data-act="ignore"]');
      if (_ignBtn) _ignBtn.onclick = async () => {
        _ignBtn.disabled = true;
        _ignBtn.textContent = "忽略中…";
        try {
          const r = await api("/api/action", { method: "POST", body: JSON.stringify({ action: "model_ignore" }) });
          toast(r.ok ? "已忽略" : "忽略失败", r.ok ? "ok" : "err", r.message || r.error || "", 4000);
          openModelsTab(false, true);
        } catch (e) { toast("忽略失败", "err", e.message, 5000); _ignBtn.disabled = false; _ignBtn.textContent = "忽略"; }
      };
    }
    host.appendChild(box);
  }

  // 本地鉴图漏斗：和对话模型是两套完全不同的东西（风格 / 人形 / 器官检测），
  // 但用户只会来这一页找「本地到底能干什么」，所以状态也放这里。
  const vt = MODELS_CACHE.vision || {};
  if (vt.enabled !== false) {
    const vb = el("div", "callout");
    const tick = (ok, label, tip) => `<span title="${esc(tip)}" style="margin-right:12px">${ok ? "✓" : "✗"} ${esc(label)}</span>`;
    vb.innerHTML = `<b>本地判图漏斗（0 token）</b>　
      <div style="color:var(--yellow);margin:6px 0 8px;line-height:1.6">⚠ 本地模型和云端模型都可能误判或漏判。<b>要绝对稳妥，就把投放只留在中转群和审核群</b>，别直接发目标群。</div>
      ${tick(!!S.cfg["shop.enabled"], "⓪ 界面闸门", "商品页 / 配置单 / 硬件清单 / 行情 / 票务 / 小说阅读页，先按 OCR 文字拦掉，模型一个都不用起。判据在参数页「界面截图拦截」")}
      ${tick(vt.style, "① 风格 anime/rendered/real", "EfficientNetV2-S，约 60ms；只用来决定后面走真人轨还是二次元轨的检测，不判内容")}
      ${(() => {
        const og = vt.organ || {};
        if (!og.enabled) {
          return `<span title="关着：真人/二次元裸露检测整段不跑，日志会写明「未启用」">○ ② 双轨器官检测（关）</span>`;
        }
        const ms = og.models || {};
        const rn = S.cfg["vision_triage.organ_real_model"] || "nudenet320";
        const an = S.cfg["vision_triage.organ_anime_model"] || "anime_censor_n";
        const r = ms[rn] || {}, a = ms[an] || {};
        const miss = [r.exists === false ? rn : "", a.exists === false ? an : ""].filter(Boolean);
        return `<span title="真人实拍走 NudeNet / hotscreen 真人版；插画、3D 走 anime_censor / hotscreen 二次元版。它输出部位框（胸/生殖器/臀），不判「整图像不像色情」；「没露点的性行为」交给本地 VLM 的安全预筛">`
          + `${miss.length ? "✗" : "✓"} ② 器官检测 · 真人 ${esc(rn)} ${r.exists ? "✓" : "✗"} · 二次元 ${esc(an)} ${a.exists ? "✓" : "✗"}`
          + (miss.length
            ? `<br><span style="color:var(--red)">缺模型：${esc(miss.join("、"))}　下载：<code>python tools/fetch_organ_models.py --only ${esc(miss.join(","))}</code></span>`
            : "")
          + `</span>`;
      })()}
      ${(() => {
        const loaded = vt.loaded || [];
        const w = vt.worker || {};
        if (loaded.length || w.pid) {
          return `<span style="color:var(--muted)">视觉进程 #${esc(String(w.pid || "-"))}　占 ${Number(w.rss_mb || 0).toFixed(0)} MB
            （${loaded.length ? "在跑：" + esc(loaded.join("、")) : "已起进程，模型还没载入"}；空闲会自动退出）</span>`;
        }
        const at = Number(vt.last_used || 0);
        const when = at ? new Date(at * 1000).toLocaleTimeString("zh-CN", { hour12: false }) : "";
        return `<span style="color:var(--muted)">视觉进程未启动${at ? `（上次用到 ${esc(when)}，空闲已退出，属于正常）` : "（第一次遇到图会起进程并载入，约 20 秒）"}</span>`;
      })()}
      <br><span style="color:var(--muted)">视觉兜底 / 安全预筛用的多模态模型不自动拉起：先在这里点「载入」（LM Studio 就先 Load），否则这一步直接跳过。</span>`;
    // 自检：子进程秒退、日志只写「进程提前退出」时，点这里一次问清是环境还是 worker 自己的问题
    const st = mkBtn("鉴图自检", "", () => runAction("vision_selftest"));
    st.title = "起一个最小子进程 + 真 worker，看谁先死、退出码多少；查「视觉进程无响应」用";
    vb.appendChild(st);
    host.appendChild(vb);
  }

  // 视觉语言 API 池：本地 VLM 的替补。只显示缓存结果，点「探活」才强制重打，
  // 否则每切一次页就把所有 key 打一遍，额度和限流经不起这么刷。
  const va = MODELS_CACHE.vlmapi || {};
  if (va.enabled || Number(va.configured || 0) > 0) {
    const box2 = el("div", "callout");
    const rows = va.rows || [];
    const good = rows.filter((r) => r.ok).length;
    const head = !va.enabled ? "开关没开（条目已填但不会调用）"
      : (rows.length ? `${good}/${rows.length} 可用` : "还没探活");
    box2.innerHTML = `<b>视觉语言 API 池</b>　<span style="color:var(--muted)">${esc(head)}`
      + `${va.cached ? "（结果缓存 60 秒）" : ""}</span>`
      + (rows.length
        ? `<div style="margin-top:6px">` + rows.map((r) =>
            `<div>${r.ok ? "✓" : "✗"} ${esc(r.name)} <code>${esc(r.model)}</code>`
            + `<span style="color:${r.ok ? "var(--muted)" : "var(--red)"}">　${esc(r.ok ? `${r.ms}ms` : r.error)}</span>`
            + `${r.hint ? `<span style="color:var(--yellow)">　${esc(r.hint)}</span>` : ""}</div>`
          ).join("") + `</div>`
        : "")
      + (va.why ? `<div style="color:var(--muted)">${esc(va.why)}</div>` : "");
    const pb = mkBtn("探活（3 秒/个）", "", async () => {
      await api("/api/action", { method: "POST", body: JSON.stringify({ action: "vlm_probe" }) });
      openModelsTab(false, true);
    });
    pb.title = "并发打一遍每个地址的 /models；返回 404 的再补一个最小对话请求，约花几个 token";
    box2.appendChild(pb);
    host.appendChild(box2);
  }

  // 资源看门狗：只显示最近一次采样和最近几次卸载记录。
  const gd = MODELS_CACHE.guard || {};
  if (gd.enabled || gd.started) {
    const box3 = el("div", "callout");
    const s = gd.last || {};
    const evs = (gd.events || []).slice(-3).reverse();
    const tm = (t) => t ? new Date(t * 1000).toLocaleTimeString("zh-CN", { hour12: false }) : "";
    box3.innerHTML = `<b>资源看门狗</b> <span class="badge-sm" title="只对搬史项目自己拉起的模型生效；外部接管的模型不会被看门狗卸载">仅自拉起模型</span>　<span style="color:var(--muted)">${gd.started ? "在跑" : "未启动"}`
      + `，每 ${Number(gd.interval_s || 5)} 秒采样</span>`
      + (s.at ? `<div style="margin-top:6px">可用内存 <b>${fmtInt(s.mem_free_mb)}MB</b> / ${fmtInt(s.mem_total_mb)}MB`
          + `（保留线 ${fmtInt(s.mem_floor_mb)}MB）　空闲显存 <b>${fmtInt(s.vram_free_mb)}MB</b>`
          + `（保留线 ${fmtInt(s.vram_floor_mb)}MB）　本进程 ${fmtInt(s.rss_mb)}MB`
          + `${s.low_mem || s.low_vram ? ` <span style="color:var(--red)">已低于保留线</span>` : ""}</div>` : "")
      + (evs.length
        ? `<div style="margin-top:6px;color:var(--muted)">${evs.map((e) =>
            `${tm(e.at)} ${esc(e.reason)} → ${esc((e.done || []).join("、") || "无")}`).join("<br>")}</div>`
        : "")
      + (gd.error ? `<div style="color:var(--red)">${esc(gd.error)}</div>` : "");
    const gb = mkBtn("立即检查", "", async () => {
      await api("/api/action", { method: "POST", body: JSON.stringify({ action: "guard_check" }) });
      openModelsTab(false, true);
    });
    gb.title = "不等超线，直接采一次样并显示离保留线还有多远；真超了会按顺序卸模型";
    box3.appendChild(gb);
    host.appendChild(box3);
  }

  models.forEach((m) => {
    const sizeGb = m.size_gb != null ? Number(m.size_gb)
      : (m.size_mb != null ? Number(m.size_mb) / 1024 : null);
    const isActive = !!srv.running && (srv.model || "") === (m.name || "");
    // 单模型兼任全部角色：服务端解析出的主模型（或服务正在跑的那个）就是唯一模型
    const row = el("div", "model-row" + (isActive ? " active" : ""));

    const chips = [];
    if (m.quant) chips.push(`<span class="chip">${esc(m.quant)}</span>`);
    if (sizeGb != null) chips.push(`<span class="chip">${sizeGb.toFixed(1)}G</span>`);
    if (m.ctx_train) chips.push(`<span class="chip" title="模型本身支持的最大上下文；实际运行 ctx 由空闲显存倒推">模型上限 ctx ${fmtCtx(m.ctx_train)}</span>`);
    if (m.n_layer) chips.push(`<span class="chip">${m.n_layer} 层</span>`);
    if (m.vision) chips.push(`<span class="chip v">🖼 多模态</span>`);
    if (m.loaded) chips.push(`<span class="chip live" title="已经在显存里，点它就能直接用">已加载</span>`);
    if (m.manual) chips.push(`<span class="chip manual">手动参数</span>`);
    if (m.meta_ok === false) chips.push(`<span class="chip">头未解析</span>`);
    // 预估占用：红=现在点载入会被保留线拒掉；黄=塞得进但会吃掉保留线；绿=放得下
    if (m.est_vram != null) {
      const lv = m.est_level || "";
      const t = lv === "ok" ? "全量放得下，保留线还留着"
        : lv === "tight" ? "全量塞得进显存，但会吃掉你设的保留显存（系统可能开始换页、游戏掉帧）"
          : lv === "slow" ? "只能放一部分层，其余在内存里跑：能用，但一条要等十几秒"
            : "只能放个零头，基本等于 CPU 推理，别指望它干活";
      chips.push(`<span class="chip est ${lv}" title="${t}">约 ${Number(m.est_vram).toFixed(1)}G</span>`);
    }
    if (mainModel && m.name === mainModel) {
      chips.push(`<span class="chip role" title="本地唯一模型：自动兼任裁判（分类/打分）、安全预筛、图文兜底">本地主模型 · 兼任全部角色</span>`);
    }

    row.innerHTML = `<div class="mi">${m.vision ? "👁" : "🧠"}</div>
      <div class="mn"><b title="${esc(m.path || m.file || "")}">${esc(m.name || m.file || "")}</b>
        <div class="mq">${chips.join("")}</div>
        <small>${esc(m.file || "")}</small></div>`;

    const act = el("div", "ma");
    if (isActive) {
      act.innerHTML = `<span class="badge-sm ok" title="当前正在使用的本地模型">当前 · :${esc(srv.port || "")}</span>`;
      const un = mkBtn("取消接管", "", () => doModel("model_unadopt", {}));
      un.title = "取消接管：搬屎不再用这个模型；搬屎拉起的进程会停止并释放显存，外部服务只断开不杀。模型文件不动";
      act.appendChild(un);
      act.appendChild(mkBtn("日志", "", () => showModelLog()));
    } else {
      const lb = mkBtn("载入", "primary", () => startLoadModel(m));
      lb.dataset.lmload = "1";
      act.appendChild(lb);
    }
    row.appendChild(act);
    host.appendChild(row);
  });

  // ③ 底线说明：判断链是 本地/规则 → 云端 → 人眼，本地模型只是省钱的中间层
  // 云端 key 现在存在「视觉语言 API 池」里（status.cloud.text_key），旧 engine.api_key 已不再填。
  const _cloudSt = (S.status || {}).cloud || {};
  const hasCloud = cloudApiReady();
  const note = el("div", "callout warn-note");
  note.innerHTML = `<b>本地模型不是必需，但云端是另一回事。</b><br>
    判断顺序是：<b>本地/规则估分</b> → <b>够格的送云端定稿</b> → <b>你只看隔离区</b>。<br>
    本地模型只是<b>省钱的中间层</b>：它把明显不值的内容挡在云端之前，所以错判的代价是多花几个 token，不是要你人眼过一遍。
    ${hasCloud
      ? `你现在配了云端 Key，<b>云端仍然是最终判分者</b>；没本地模型时分数退化成纯规则，可能多花钱、也可能漏掉好内容。`
      : `<span style="color:var(--red)">你现在<b>没配云端 Key</b>：这时候没有本地模型就没有"AI 脑子"了，判断全靠规则，这类内容才真的需要你自己看。</span>`}
    ${srv.running ? `<br>当前已载入 <code title="${esc(srv.model || "")}">${esc(shortModel(srv.model) || "")}</code>（pid ${esc(srv.pid || "")}）` : ""}
    ${MODELS_CACHE.scan_by === "sc_local" ? `<br><span style="color:var(--muted)">（GGUF 头没解析出来，当前用的是文件名级信息）</span>` : ""}`;
  host.appendChild(note);

  // ④ 本地模型参数：把「参数配置 → 本地模型」那一整组分节搬到右栏（2/3 宽）
  renderLocalParams(rightCol);
  if (keepLeft) {
    leftCol.scrollTop = keepLeft;
    requestAnimationFrame(() => { if (leftCol.isConnected) leftCol.scrollTop = keepLeft; });
  }
  if (keepRight) {
    rightCol.scrollTop = keepRight;
    requestAnimationFrame(() => { if (rightCol.isConnected) rightCol.scrollTop = keepRight; });
  }
}

/* 本地模型页的参数区块：复用左栏 renderField（含说明/建议/重置/脏标记），
   只是换个两/三栏网格的容器，不再占左栏那条长竖线。 */
function renderLocalParams(host) {
  const localSec = (S.schema?.sections || []).find((s) => s.id === "local");
  if (!localSec) return;
  const fields = (localSec.fields || []).filter((f) => !f.hidden);
  if (!fields.length) return;

  // 折叠状态单独存一份（不跟左栏「local」分节混），键名带 lm 前缀避免串
  const KEY = "shicurator.lmParamsClosed";
  let closed = false;
  try { closed = localStorage.getItem(KEY) === "1"; } catch (e) {}

  const wrap = el("div", "section lm-params" + (closed ? " closed" : ""));
  const head = el("div", "section-head");
  head.innerHTML = `<span class="caret">▾</span><h3>本地模型参数</h3><span class="badge">${fields.length}</span>`;
  const foldBtn = el("button", "btn sm ghost lm-fold-btn", closed ? "展开" : "收起");
  foldBtn.type = "button";
  foldBtn.title = "把这一组参数一键收起 / 展开";
  head.appendChild(foldBtn);

  const desc = el("div", "section-desc",
    (localSec.desc || "").replace(/\n/g, "<br>")
    + '<br><b>适用范围：</b>「模型参数」小区域与懒加载 / 资源看门狗只对<b>搬史项目自己拉起的模型</b>生效；从外部接管的模型只读其现有服务，不改它的启动参数。');
  const grid = el("div", "lm-param-grid");
  // 2026-12-31 第 9 条：这些是「搬史自己拉起模型」时的启动/采样参数（外部接管的模型不套用）
  const _OWN_PATHS = new Set([
    "local_model.server_path", "local_model.ctx_max", "local_model.ngl", "local_model.port",
    "local_model.startup_timeout_s", "local_model.flash_attn", "local_model.jinja",
    "local_model.parallel", "local_model.cache_ram", "local_model.threads",
    "local_model.temp", "local_model.top_p", "local_model.top_k", "local_model.repeat_penalty",
    "local_model.override_file",
  ]);
  const ownFields = fields.filter((f) => _OWN_PATHS.has(f.path));
  const otherFields = fields.filter((f) => !_OWN_PATHS.has(f.path));

  const fill = () => {
    if (grid.dataset.filled === "1") return;
    grid.dataset.filled = "1";
    const _addField = (g, f) => {
      // 说明/建议特别长、或本身就是多选/文本块的字段，跨满整行更易读
      const longText = (f.hint || "").length + (f.advice || "").length > 160
        || f.type === "multiselect" || f.type === "text" || f.type === "strlist"
        || f.path === "local_model.safety_scope" || f.path === "local_model.decide";
      const row = renderField(f);
      if (longText) row.classList.add("wide");
      g.appendChild(row);
    };
    otherFields.forEach((f) => _addField(grid, f));
    if (ownFields.length) {
      const sub = el("div", "lm-own-block");
      const shead = el("div", "lm-own-head");
      shead.innerHTML = `<b>模型参数</b><span>以下参数只针对<b>搬史项目自己拉起</b>的模型（llama-server）：上下文、GPU 层数、端口、并行、采样（temp/top_p/top_k/repeat_penalty）等；从外部接管的模型（Ollama / LM Studio / 已在运行的 llama.cpp 服务）不会套用这些参数。</span>`;
      const g2 = el("div", "lm-param-grid");
      ownFields.forEach((f) => _addField(g2, f));
      sub.appendChild(shead);
      sub.appendChild(g2);
      wrap.appendChild(sub);
    }
  };

  const syncTip = () => {
    head.title = wrap.classList.contains("closed") ? "单击展开参数" : "单击收起参数";
  };
  // 2026-12-27：参数解析的折叠状态一律以「当前 DOM 的 closed 类」为准。
  // 老代码把「当前状态」和「切换后的状态」写反了：从收起态点开时没 fill()，
  // 于是只看到说明文字没有参数；按钮字也跟着反了（开着显示「展开」）。
  const toggle = (toClosed) => {
    const willClose = toClosed == null ? !wrap.classList.contains("closed") : !!toClosed;
    wrap.classList.toggle("closed", willClose);
    if (!willClose) fill();
    foldBtn.textContent = willClose ? "展开" : "收起";
    foldBtn.title = willClose ? "展开这组参数" : "收起这组参数";
    try { localStorage.setItem(KEY, willClose ? "1" : "0"); } catch (e) {}
    syncTip();
  };
  head.onclick = (e) => { if (e.target === foldBtn) return; toggle(); };
  foldBtn.onclick = (e) => { e.stopPropagation(); toggle(); };

  syncTip();
  wrap.appendChild(head);
  wrap.appendChild(desc);
  wrap.appendChild(grid);
  if (!closed) fill();
  host.appendChild(wrap);
}

/* 「查 token 来源」：把它搜过的目录、读到的配置、匹配结果全摊开。
   以前只有一句「会自动去找 SnowLuma」，换个安装位置就静默失效，用户还以为是自己的问题。 */
async function probeWs() {
  try {
    const r = await api("/api/action", { method: "POST", body: JSON.stringify({ action: "ws_probe" }) });
    const d = r.detail || {};
    const dirs = d.searched || [];
    const profs = d.profiles || [];
    const box = el("div", "callout " + (r.ok ? "warn-note" : ""));
    const profHtml = profs.length
      ? profs.map((p) => `<div style="margin:4px 0 0 10px;font-size:10.5px">
          <code>${esc(p.path)}</code><br>
          端口 ${p.servers.map((s) => `${s.port}${s.has_token ? "（有 token）" : "（无 token）"}`).join("、") || "—"}
        </div>`).join("")
      : `<div style="margin:4px 0 0 10px;color:var(--muted)">一份 onebot*.json 都没读到</div>`;
    box.innerHTML = `<b>协议端 token 从哪来</b> —— ${esc(r.message || "")}<br>
      <span style="color:var(--muted)">要连的地址</span> <code>${esc(d.ws_url || "")}</code>
      （端口 ${esc(d.want_port || 0)}）<br>
      <span style="color:var(--muted)">搜过 ${dirs.length} 个目录</span>
      ${dirs.length ? `<div style="margin:2px 0 0 10px;font-size:10.5px;color:var(--muted)">${dirs.map(esc).join("<br>")}</div>`
        : `<div style="margin:2px 0 0 10px;color:var(--muted)">（没有候选目录存在）</div>`}
      <span style="color:var(--muted)">读到的配置</span>${profHtml}
      ${d.matched ? `<span style="color:var(--muted)">采用</span> <code>${esc(d.matched)}</code>
        （token ${esc(d.token_len)} 位，端口${d.port_ok ? "对得上" : "对不上，建议手填"}）` : ""}
      ${d.reason ? `<br><span style="color:var(--red)">${esc(d.reason)}</span>` : ""}`;
    const host = $("models");
    host.insertBefore(box, host.firstChild);
    toast(r.ok ? "找到 token 了" : "没找到 token", r.ok ? "ok" : "warn", r.message || "", 7000);
  } catch (e) {
    toast("探测失败", "err", e.message, 7000);
  }
}

/* 载入本地模型：带实时进度反馈。
   后端 model_load 要等模型真正加载完才返回（首次几十秒~2 分钟），同步 fetch 会让
   用户觉得「点了一点反应都没有」。这里改成：点下去立刻在页面右下角弹一张浮动进度卡
   （转圈 + 已等待秒数 + 实时日志尾部），后台独立请求触发载入；卡片常驻，
   直到用户手动点 ✕ 关闭，或模型载入完成/失败收尾。
   关掉浮窗不会中断载入（后台请求照常跑完）。 */
let _loadSeq = 0;
function _lmFloating() { return document.getElementById("lm-loading-card"); }
let _lmLoading = false;

/* 2026-12-27：防连点 / 防拉起多个模型。同一时间只允许一个载入在进行；
   已有模型在跑且不是这个 → 先确认「停止当前模型并载入新模型」。 */
function _setLmLoading(on) {
  _lmLoading = !!on;
  document.querySelectorAll('[data-lmload="1"]').forEach((b) => {
    b.disabled = !!on;
    if (on) { b.dataset.label = b.textContent; b.textContent = "载入中…"; }
    else if (b.dataset.label) { b.textContent = b.dataset.label; delete b.dataset.label; }
  });
}

function startLoadModel(m) {
  if (_lmLoading) { toast("正在载入模型", "warn", "同一时间只允许一个本地模型服务，请等它载完", 4000); return; }
  const srv = MODELS_CACHE.server || {};
  if (srv.running && (srv.model || "") && !(String(m.name || "").includes(srv.model) || String(srv.model).includes(m.name || ""))) {
    const cur = srv.model || "当前模型";
    if (!window.confirm(`当前正在运行：${cur}\n载入「${m.name || m.file || ""}」会先停止当前模型并载入新模型，确定继续？`)) return;
    loadModelWithProgress(m, { replace: true });
    return;
  }
  loadModelWithProgress(m, {});
}

async function adoptCurrentModel(btn) {
  if (!window.confirm("接管检测到的本地服务后，它占用的显存就归搬屎项目用了；其余本地模块（OCR/器官检测）只能用剩下的空闲显存。\n确认接管？")) return;
  const _oldTxt = btn ? btn.textContent : "";
  const _setBtn = (txt, disabled) => {
    if (!btn) return;
    btn.disabled = !!disabled;
    btn.textContent = txt;
  };
  _setBtn("接管中…", true);
  try {
    let r = await api("/api/action", {
      method: "POST", body: JSON.stringify({ action: "model_adopt", payload: {} }),
    });
    const det = r.detail || {};
    if (!r.ok && det.warn_vram) {
      _setBtn(_oldTxt || "接管当前模型", false);
      if (!window.confirm((r.error || "接管后剩余显存偏低") + "\n仍要接管吗？")) return;
      _setBtn("接管中…", true);
      r = await api("/api/action", {
        method: "POST", body: JSON.stringify({ action: "model_adopt", payload: { force: true } }),
      });
    }
    if (r.ok === false) {
      _setBtn(_oldTxt || "接管当前模型", false);
      toast(r.error || "接管失败", "err", "", 9000);
      return;
    }
    // 接管成功：按钮立刻变成已接管状态（随后整页重画会只保留「✓ 已接管」状态条，不再显示接管按钮）
    _setBtn("✓ 已接管", true);
    toast(r.title || "已接管", "ok", r.message || "", 7000);
    openModelsTab(false, true);
    refreshStats();
  } catch (e) {
    _setBtn(_oldTxt || "接管当前模型", false);
    toast("接管失败", "err", e.message, 7000);
  }
}

async function loadModelWithProgress(m, opts) {
  const seq = ++_loadSeq;
  const _replace = !!(opts && opts.replace);
  _setLmLoading(true);
  const name = m.name || m.file || "";
  const path = m.path || "";
  const old = _lmFloating();
  if (old) old.remove();

  // ① 右下角弹出浮动进度卡（挂在 body 上，切页签/重绘都不会消失）
  const card = el("div", "lm-loading");
  card.id = "lm-loading-card";
  card.innerHTML = `<span class="spin"></span>
    <div class="txt">正在载入 <b>${esc(name)}</b><span class="lm-elapsed">0s</span>
      <small>首次加载要把权重搬进显存，通常 20–90 秒。关掉此浮窗不会中断载入，进度会一直刷新。</small>
      <pre class="lm-log"></pre>
    </div>
    <button class="lm-close" type="button" title="关闭进度提示（后台载入继续）">✕</button>`;
  document.body.appendChild(card);

  const logBox = card.querySelector(".lm-log");
  const elapsed = card.querySelector(".lm-elapsed");
  const t0 = Date.now();
  let uiAlive = true;
  let timer = 0, logTimer = 0;
  const stopTimers = () => { clearInterval(timer); clearInterval(logTimer); timer = logTimer = 0; };
  // 用户手动关闭：只撤浮窗，后台载入继续跑
  card.querySelector(".lm-close").onclick = () => {
    uiAlive = false;
    stopTimers();
    card.remove();
  };
  timer = setInterval(() => {
    if (!uiAlive) return;
    elapsed.textContent = `${Math.round((Date.now() - t0) / 1000)}s`;
  }, 1000);

  // ② 后台触发载入（不 await，让它自己跑）
  const loadP = (async () => {
    const r = await api("/api/action", {
      method: "POST",
      body: JSON.stringify({ action: "model_load", payload: { path, replace: _replace } }),
    });
    return r;
  })();

  // ③ 轮询模型日志，把加载过程贴出来
  const tail = async () => {
    if (!uiAlive) return;
    try {
      const r = await api("/api/action", {
        method: "POST",
        body: JSON.stringify({ action: "model_log" }),
      });
      if (uiAlive && r.ok && (r.detail || {}).lines) {
        const lines = r.detail.lines.slice(-6);
        logBox.textContent = lines.join("\n");
        logBox.scrollTop = logBox.scrollHeight;
      }
    } catch (e) { /* 日志还没就绪就跳过 */ }
  };
  await tail();
  logTimer = setInterval(tail, 1500);

  // ④ 等载入请求结束（无论成败）
  let result;
  try {
    result = await loadP;
  } catch (e) {
    result = { ok: false, error: e.message || String(e) };
  }
  stopTimers();
  _setLmLoading(false);

  // ⑤ 收尾。关过浮窗就不再弹出；成功时自动撤掉浮窗并刷新，失败时保留红色错误浮窗等用户关。
  if (seq !== _loadSeq) { if (uiAlive) card.remove(); return; }
  // 服务端说要先确认替换（页面上 srv 缓存过期时）：确认后带 replace 再来一次
  if (result && !result.ok && result.detail && result.detail.need_replace) {
    const cur = result.detail.current || "当前模型";
    if (window.confirm(`已有模型在运行：${cur}\n停止当前模型并载入新模型？`)) {
      return loadModelWithProgress(m, { replace: true });
    }
    if (uiAlive) card.remove();
    return;
  }
  const cost = `${((Date.now() - t0) / 1000).toFixed(1)}s`;
  if (result && result.ok) {
    if (uiAlive) card.remove();
    toast(result.title || "已载入", "ok", (result.message || "") + `（耗时 ${cost}）`, 7000);
    openModelsTab(false, true);
    refreshStats();
  } else if (uiAlive) {
    card.classList.add("err");
    card.innerHTML = `<span style="color:var(--red);font-weight:700;margin-top:2px">✗</span>
      <div class="txt">载入失败（耗时 ${esc(cost)}）：<b>${esc(result && result.error ? result.error : "未知错误")}</b>
        ${(result && result.detail && result.detail.hint) ? `<small>${esc(result.detail.hint)}</small>` : ""}
        ${(result && result.detail && result.detail.cmd)
          ? `<pre>${esc(result.detail.cmd)}</pre><button class="btn sm ghost lm-cp" type="button" style="margin-top:6px">复制命令</button>` : ""}
      </div>
      <button class="lm-close" type="button" title="关闭">✕</button>`;
    card.querySelector(".lm-close").onclick = () => card.remove();
    const cp = card.querySelector(".lm-cp");
    if (cp) cp.onclick = () => {
      navigator.clipboard?.writeText(result.detail.cmd);
      toast("已复制", "ok", "", 1600);
    };
  } else {
    toast("载入失败", "err", (result && result.error) || "", 6000);
  }
}

async function doModel(action, payload) {
  const _isLoad = action === "model_load";
  const _isAdopt = action === "model_adopt";
  toast(_isLoad ? "正在载入模型…" : (_isAdopt ? "正在接管…" : "正在释放模型…"), "",
    _isLoad ? "首次载入要几十秒，别关面板"
      : (_isAdopt ? "接管后会用当前模型做判分/复核" : "搬屎拉起的进程会一并停止并释放显存；外部服务只断开，不删模型文件"), 4000);
  try {
    const r = await api("/api/action", {
      method: "POST",
      body: JSON.stringify({ action, payload: payload || {} }),
    });
    if (r.ok === false) {
      const det = r.detail || {};
      toast(r.error || "载入失败", "err", det.hint || "", 12000);
      if (det.cmd) showCmd(det.cmd);
      return;
    }
    toast(r.title || "完成", "ok", r.message || "", 6000);
    openModelsTab(false);
    // 顶栏那盏灯也要跟着走。载入/卸载改的是「本地到底能不能用」，
    // 只重画模型页的话，用户看到的仍是 12 秒前的旧状态。
    refreshStats();
  } catch (e) {
    toast("执行失败", "err", e.message, 8000);
  }
}

async function showModelLog() {
  try {
    const r = await api("/api/action", { method: "POST", body: JSON.stringify({ action: "model_log" }) });
    if (r.ok === false) return toast("没有日志", "warn", r.error || "", 5000);
    const lines = (r.detail || {}).lines || [];
    const host = $("models");
    // 2026-12-27 用户要求：模型日志框要有「隐藏」按钮（不是折叠，是整块隐藏/移除）。
    // 移除后想再看，点工具条的「日志」按钮会重新贴出来。
    host.querySelectorAll(".callout.cmdb.mlog").forEach((n) => n.remove());
    const box = el("div", "callout cmdb mlog");
    box.innerHTML = `<div class="mlog-hd"><b>模型日志（末 ${lines.length} 行 · ${esc(r.message || "")}）</b>
      <button class="btn sm ghost mlog-hide" type="button" title="隐藏这块日志（不是折叠，直接移除；再点「日志」按钮可重新打开）">隐藏</button></div>
      <pre>${esc(lines.join("\n") || "（空）")}</pre>`;
    box.querySelector(".mlog-hide").onclick = () => {
      box.remove();
      toast("已隐藏模型日志", "ok", "再点工具条「日志」按钮可重新打开", 2500);
    };
    host.insertBefore(box, host.firstChild);
    toast("日志已贴到顶部", "ok", "", 2500);
  } catch (e) {
    toast("读取失败", "err", e.message, 6000);
  }
}

/* 拿不到 llama-server 时，给一条能直接粘进终端的命令 */
function showCmd(cmd) {
  const host = $("models");
  if (!host) return;
  const box = el("div", "callout cmdb");
  box.innerHTML = `<b>没找到 llama-server：可以先下载 llama.cpp，或直接粘下面这条命令手动起服务</b>
    <pre>${esc(cmd)}</pre>`;
  const bar = el("div", "modtools");
  bar.appendChild(mkBtn("下载 llama.cpp（官方）", "", () => {
    window.open("https://github.com/ggml-org/llama.cpp/releases/latest", "_blank");
  }));
  bar.appendChild(mkBtn("复制命令", "", () => {
    navigator.clipboard?.writeText(cmd);
    toast("已复制", "ok", "", 1600);
  }));
  box.appendChild(bar);
  host.insertBefore(box, host.firstChild);
}


function mkBtn(text, cls, fn) {
  const b = el("button", "btn sm " + cls, esc(text));
  b.onclick = fn;
  return b;
}

async function runAction(action) {
  toast("正在执行…", "", action, 1500);
  try {
    const r = await api("/api/action", { method: "POST", body: JSON.stringify({ action }) });
    if (r.ok === false) return toast("执行失败", "err", r.error || r.message || "", 7000);
    const detail = r.message || r.summary || "";
    toast(r.title || "完成", "ok", detail, 6000);
    if (r.detail) console.log(action, r);
    if (["test_ocr", "test_local", "test_llm", "test_ws", "vision_selftest"].includes(action)) showResult(r);
    refreshStats();
  } catch (e) {
    toast("执行失败", "err", e.message, 7000);
  }
}

function showResult(r) {
  const text = r.summary || r.message || JSON.stringify(r).slice(0, 300);
  toast(r.title || "测试结果", "", text, 9000);
}

/* ------------------------------------------------------------------ 目标群策略卡片（2026-12-21 第 11 条）
   不用手写 YAML：自动读取投放目标列表，每个目标一张卡片 [添加策略]/[编辑策略]，
   弹表单里填数值、多选分类、标签式加词、点 + 加语义规则；结构由程序锁定。
   高级用户仍可切「高级源码」手写 YAML/JSON，保存前强制校验并指出行号/字段。 */
const TP_WORD_FIELDS = [
  ["prefer_words", "偏好词（加分，不绕过全局安全）"],
  ["soft_allow_words", "软放行词（只补不足的分数，不绕过全局安全）"],
  ["avoid_words", "避开词（命中降权）"],
  ["avoid_strict_words", "硬避开词（命中不投）"],
  ["block_words", "屏蔽词（命中直接不投）"],
];
function tpFieldObj() {
  for (const sec of (S.schema?.sections || [])) {
    for (const f of (sec.fields || [])) if (f.path === "target_policy") return f;
  }
  return { path: "target_policy", label: "按目标群定制投放策略", type: "text" };
}
function tpTargets() {
  return (S.cfg.targets || []).map((t) => {
    if (t && typeof t === "object") return { kind: t.kind || "group", id: String(t.id ?? "") };
    const x = String(t || "").trim();
    if (x.startsWith("private:")) return { kind: "private", id: x.slice(8) };
    return { kind: "group", id: x };
  }).filter((t) => t.id);
}
function tpKey(t) { return t.kind === "private" ? `private:${t.id}` : String(t.id); }
function tpLabel(t) { return t.kind === "private" ? `私聊 private:${t.id}` : `目标群 ${t.id}`; }
function tpDoc() {
  if (!S.tpDoc || typeof S.tpDoc !== "object") S.tpDoc = {};
  return S.tpDoc;
}
function tpSummary(rule) {
  const parts = [];
  if (rule.min_score != null && rule.min_score !== "") parts.push(`最低分 ${rule.min_score}`);
  if ((rule.categories || []).length) parts.push(`只投 ${rule.categories.join("/")}`);
  if ((rule.deny_categories || []).length) parts.push(`排除 ${rule.deny_categories.join("/")}`);
  [["prefer_words", "偏好词"], ["soft_allow_words", "软放行词"], ["avoid_words", "避开词"],
   ["avoid_strict_words", "硬避开词"], ["block_words", "屏蔽词"]].forEach(([f, l]) => {
    const v = (rule[f] || []).slice();
    if ((f === "prefer_words") && (rule.allow_words || []).length) v.push(...rule.allow_words);
    if (v.length) parts.push(`${l} ${v.length}`);
  });
  if ((rule.semantic_rules || []).length) parts.push(`语义规则 ${rule.semantic_rules.length}`);
  return parts.join(" · ") || "已配置（空）";
}
function tpStringify(doc) {
  const lines = [];
  const WF = ["categories", "deny_categories", "block_words", "avoid_strict_words",
              "prefer_words", "soft_allow_words", "avoid_words"];
  Object.keys(doc || {}).forEach((k) => {
    const rule = doc[k] || {};
    const sh = {};
    if (rule.min_score != null && rule.min_score !== "") sh.min_score = Number(rule.min_score);
    WF.forEach((f) => { if ((rule[f] || []).length) sh[f] = rule[f].map(String); });
    const sr = (rule.semantic_rules || []).filter((x) => x && String(x.text || "").trim());
    const has = Object.keys(sh).length || sr.length;
    if (!has) return;
    lines.push(`${JSON.stringify(String(k))}:`);
    if (sh.min_score != null && Number.isFinite(sh.min_score)) lines.push(`  min_score: ${sh.min_score}`);
    WF.forEach((f) => {
      if (sh[f]) lines.push(`  ${f}: [${sh[f].map((x) => JSON.stringify(x)).join(", ")}]`);
    });
    if (sr.length) {
      lines.push("  semantic_rules:");
      sr.forEach((x) => {
        lines.push(`    - text: ${JSON.stringify(String(x.text || "").trim())}`);
        lines.push(`      action: ${x.action || "review"}`);
        if ((x.mode || "llm") === "literal") lines.push("      mode: literal");
        lines.push(`      allow_if_independent: ${x.allow_if_independent ? "true" : "false"}`);
      });
    }
  });
  return lines.join("\n");
}
function tpApplyDoc(doc) {
  S.tpDoc = JSON.parse(JSON.stringify(doc || {}));
  S.targetPolicies = JSON.parse(JSON.stringify(doc || {}));
  S.tpErrors = [];
  setValue(tpFieldObj(), tpStringify(S.tpDoc));
  toast("目标群策略已更新", "ok", `已配 ${Object.keys(S.tpDoc).length} 个目标的策略；点底部「保存」或右上角「保存并热更新」才会写盘生效`, 3600);
}
function tpTagInput(host, values, placeholder, onChange) {
  const wrap = el("div", "tp-tags");
  const input = el("input");
  input.type = "text"; input.placeholder = placeholder;
  const draw = () => {
    wrap.querySelectorAll(".tp-tag").forEach((x) => x.remove());
    values.forEach((v, i) => {
      const t = el("span", "tp-tag", esc(v) + " ");
      const x = el("b", "", "×"); x.title = "移除";
      x.onclick = () => { values.splice(i, 1); onChange(values); draw(); };
      t.appendChild(x); wrap.insertBefore(t, input);
    });
  };
  const add = () => {
    String(input.value || "").split(/[,，、;；\n]+/).map((x) => x.trim()).filter(Boolean)
      .forEach((v) => { if (!values.includes(v)) values.push(v); });
    input.value = ""; onChange(values); draw();
  };
  input.onkeydown = (e) => {
    if (e.key === "Enter" || e.key === "," || e.key === "，" || e.key === "、") { e.preventDefault(); add(); }
  };
  input.onblur = () => { if (String(input.value || "").trim()) add(); };
  wrap.appendChild(input);
  draw();
  host.appendChild(wrap);
}
function tpOpenEditor(host, key, rule, onDone) {
  host.innerHTML = "";
  const r = JSON.parse(JSON.stringify(rule || {}));
  ["categories", "deny_categories", "block_words", "avoid_strict_words", "prefer_words",
   "soft_allow_words", "avoid_words"].forEach((f) => { if (!Array.isArray(r[f])) r[f] = []; });
  r.semantic_rules = Array.isArray(r.semantic_rules) ? r.semantic_rules.map((x) => Object.assign({}, x)) : [];
  const box = el("div", "tp-editor");
  const hd = el("div", "tp-editor-head");
  hd.innerHTML = `<b>${esc(key.startsWith("private:") ? "私聊 " + key : "目标群 " + key)} 的投放策略</b>
    <span class="hint">模板结构由程序锁定，你只填值</span>`;
  box.appendChild(hd);

  const rowScore = el("div", "tp-frow");
  rowScore.innerHTML = `<label>最低分门槛 <span class="hint">0–10；留空 = 用全局门槛</span></label>`;
  const ni = el("input"); ni.type = "number"; ni.min = 0; ni.max = 10; ni.step = 0.5;
  ni.value = (r.min_score ?? ""); ni.placeholder = "例如 6.5"; ni.className = "tp-num";
  ni.oninput = () => {
    const v = ni.value.trim();
    if (v === "") { delete r.min_score; ni.classList.remove("bad-in"); return; }
    const n = Number(v);
    if (Number.isFinite(n) && n >= 0 && n <= 10) { r.min_score = n; ni.classList.remove("bad-in"); }
    else ni.classList.add("bad-in");
  };
  rowScore.appendChild(ni); box.appendChild(rowScore);

  const mkChips = (field, label, tip) => {
    const row = el("div", "tp-frow");
    row.innerHTML = `<label>${esc(label)} <span class="hint">${esc(tip)}</span></label>`;
    const cur = new Set(r[field] || []);
    const wrap = el("div", "chips-pick");
    const pool = Array.from(new Set([...Object.keys(S.cats || {}), ...cur]));
    pool.forEach((c) => {
      const b = el("button", "pick" + (cur.has(c) ? " on" : ""), esc(c)); b.type = "button";
      b.onclick = () => { if (cur.has(c)) cur.delete(c); else cur.add(c); b.classList.toggle("on", cur.has(c)); r[field] = Array.from(cur); };
      wrap.appendChild(b);
    });
    row.appendChild(wrap); box.appendChild(row);
  };
  mkChips("categories", "只投这些分类", "留空 = 不限；选了就只在这些分类里投");
  mkChips("deny_categories", "排除这些分类", "命中即不投这个群");

  TP_WORD_FIELDS.forEach(([f, label]) => {
    const row = el("div", "tp-frow");
    const tip = (f === "prefer_words" || f === "soft_allow_words")
      ? "只在全局安全放行后加分/软放行，不能绕过敏感拦截" : "";
    row.innerHTML = `<label>${esc(label)}${tip ? ` <span class="hint">${esc(tip)}</span>` : ""}</label>`;
    tpTagInput(row, r[f], "输入后回车或逗号添加成标签", (v) => { r[f] = v; });
    box.appendChild(row);
  });

  const srRow = el("div", "tp-frow");
  srRow.innerHTML = `<label>语义规则 <span class="hint">默认由本地 VLM（已载入时）或云端轻量模型按「语义」判断是否命中（每个目标群一次短请求、带缓存，有 token 成本）；可切「字面包含」不花 token。命中后按所选方式处理；可勾「有独立看点仍可发」</span></label>`;
  const srHost = el("div", "tp-rules");
  const drawRules = () => {
    srHost.innerHTML = "";
    r.semantic_rules.forEach((rule, idx) => {
      const line = el("div", "tp-rule");
      const ti = el("input"); ti.type = "text"; ti.placeholder = "规则描述或关键词（如：二游互喷 / 求资源）";
      ti.value = rule.text || ""; ti.oninput = () => { rule.text = ti.value; };
      const sel = el("select");
      [["review", "转审核群（review）"], ["deny", "命中不投（deny）"], ["boost", "加分（boost）"],
       ["deprioritize", "降权（deprioritize）"]].forEach(([v, l]) => {
        const o = el("option", "", l); o.value = v; if ((rule.action || "review") === v) o.selected = true; sel.appendChild(o);
      });
      sel.onchange = () => { rule.action = sel.value; };
      const msel = el("select"); msel.title = "规则怎么判断命中：AI 语义判断（默认）或字面包含";
      [["llm", "AI 语义判断"], ["literal", "字面包含"]].forEach(([v, l]) => {
        const o = el("option", "", l); o.value = v; if ((rule.mode || "llm") === v) o.selected = true; msel.appendChild(o);
      });
      msel.onchange = () => { rule.mode = msel.value; };
      const lab = el("label", "tp-chk");
      const cb = el("input"); cb.type = "checkbox"; cb.checked = !!rule.allow_if_independent;
      cb.onchange = () => { rule.allow_if_independent = cb.checked; };
      lab.appendChild(cb); lab.appendChild(document.createTextNode("有独立看点仍可发"));
      const del = el("button", "btn xs ghost", "删除"); del.type = "button";
      del.onclick = () => { r.semantic_rules.splice(idx, 1); drawRules(); };
      line.appendChild(ti); line.appendChild(sel); line.appendChild(msel); line.appendChild(lab); line.appendChild(del);
      srHost.appendChild(line);
    });
    const add = el("button", "btn sm ghost", "+ 新增语义规则"); add.type = "button";
    add.onclick = () => { r.semantic_rules.push({ text: "", action: "review", mode: "llm", allow_if_independent: true }); drawRules(); };
    srHost.appendChild(add);
  };
  drawRules(); srRow.appendChild(srHost); box.appendChild(srRow);

  const foot = el("div", "tp-foot");
  const okB = el("button", "btn primary sm", "写入草稿"); okB.type = "button";
  okB.onclick = () => {
    const errs = [];
    r.semantic_rules = (r.semantic_rules || []);
    if (r.semantic_rules.some((x) => !String(x.text || "").trim())) errs.push("有语义规则还没填「规则描述/关键词」");
    if (r.min_score != null && !(Number(r.min_score) >= 0 && Number(r.min_score) <= 10)) errs.push("最低分门槛必须在 0–10 之间");
    if (errs.length) { toast("还不能保存", "warn", errs.join("；"), 5600); return; }
    Object.keys(r).forEach((k) => {
      const v = r[k];
      if (v == null || v === "" || (Array.isArray(v) && !v.length)) delete r[k];
    });
    delete r.allow_words;
    if (!r.semantic_rules || !r.semantic_rules.length) delete r.semantic_rules;
    const doc = JSON.parse(JSON.stringify(tpDoc()));
    if (Object.keys(r).length) doc[key] = r; else delete doc[key];
    onDone(doc);
  };
  const cancelB = el("button", "btn ghost sm", "取消"); cancelB.type = "button";
  cancelB.onclick = () => { host.innerHTML = ""; };
  foot.appendChild(okB); foot.appendChild(cancelB); box.appendChild(foot);
  box.appendChild(el("div", "hint", "保存后底部「保存」才会写进配置并热更新；日志会显示生效的策略。"));
  host.appendChild(box);
}

/* 2026-12-23 第 15 条：「可进审核群」规则卡片（按类型三选一通知模式）
   🚫 静默拦截（不发） / 🔔 消息提醒（无指令无原内容） / 📋 审核消息（带指令带原内容）
   2026-12-24：每类通知三选一互斥，未单独选则跟随 review.default_mode；
   不再有旧开关兼容映射（旧的推图/视频开关已删除）。 */
const RM_TYPES = [
  { key: "sensitive", name: "敏感内容", group: "敏感",
    desc: "政治 / 色情 / 暴力 / 血腥 / 毒品 / 赌博 / 邪教 / 涉未成年性化（细分勾选在上方）" },
  { key: "video", name: "视频", group: "内容类型", desc: "视频无法自动搬运，跳过时的提醒" },
  { key: "pack", name: "外链资源包", group: "内容类型", desc: "磁力 / 网盘 / 番号 / 提取码等" },
  { key: "real_batch", name: "真人图成批", group: "内容类型", desc: "多图全是真人且都拍到人（默认 3 张起）" },
  { key: "multi_image", name: "多图转审", group: "内容类型", desc: "合并记录 / 单条多图超过张数阈值" },
  { key: "link", name: "链接审查", group: "内容类型", desc: "链接审查判为需要人工复核" },
  { key: "policy", name: "目标群策略送审", group: "其他", desc: "目标群投放策略要求人工复核" },
  { key: "other", name: "其他", group: "其他", desc: "不属于以上类型的审核推送（兜底）" },
];
const RM_LABELS = {
  direct: "📋 审核消息 + 原消息直发", card: "📑 审核消息 + 合并卡片",
  content: "📄 只发原内容 + 原消息直发", ping: "🔔 仅消息提醒", silent: "🚫 静默拦截",
  inherit: "↪ 跟随全局默认",
};
const RM_ICON = { direct: "📋", card: "📑", content: "📄", ping: "🔔", silent: "🚫" };
const RM_KEYS = ["direct", "card", "content", "ping", "silent"];
function _rmNorm(v) { v = String(v || "").trim(); return v === "full" ? "card" : v; }
const RM_SENS_KINDS = ["政治", "色情", "暴力", "血腥", "毒品", "赌博", "邪教", "涉未成年"];

function _rmDefMode() {
  const v = _rmNorm(S.cfg["review.default_mode"] || "card");
  return RM_KEYS.indexOf(v) >= 0 ? v : "card";
}
function _rmBase(m) { return (m === "content" || m === "direct" || m === "card") ? "full" : m; }
function _rmRaw(key) {
  const v = _rmNorm(S.cfg["review.modes." + key] || "inherit");
  return v || "inherit";
}
function _rmResolved(key) {
  const v = _rmRaw(key);
  if (RM_KEYS.indexOf(v) >= 0) return v;
  return _rmDefMode();
}
/* 2026-12-26：审核通知模式卡片现在同时出现在左栏「敏感内容与隐私」页与「审核配置项汇总」页，
   两处是同一份配置：任何一处改动都要把所有还在页面上的实例一起重画，这里统一登记实例。 */
const RM_INSTANCES = [];
function _rmRedrawAll() {
  if (!RM_INSTANCES.length) return;
  for (let i = RM_INSTANCES.length - 1; i >= 0; i--) {
    const it = RM_INSTANCES[i];
    if (!it || !it.host || !it.host.isConnected) { RM_INSTANCES.splice(i, 1); continue; }
    try { it.draw(); } catch (e) {}
  }
}
function _rmSet(path, v, redraw) {
  setValue({ path: path }, v);
  if (RM_INSTANCES.length) _rmRedrawAll();
  else if (typeof redraw === "function") redraw();
}

function reviewModesCard(opts) {
  const wrap = el("div", "tp-card rm-card");
  wrap.id = (opts && opts.id) || "review-mode-card";
  const draw = () => {
    wrap.innerHTML = "";
    const def = _rmDefMode();
    // 顶部统计：按「最终生效模式」统计（跟随默认的已折算）；现在是五种模式
    const cnt = { direct: 0, card: 0, content: 0, ping: 0, silent: 0 };
    RM_TYPES.forEach((t) => { cnt[_rmResolved(t.key)] += 1; });
    const head = el("div", "tp-head");
    head.innerHTML = `<h4>审核通知模式 <span class="badge-sm">可进审核群规则</span></h4>
      <span class="rm-stats" title="按最终生效模式统计（跟随全局默认的已折算）">
        <span class="rm-st direct">📋 ${cnt.direct}</span> · <span class="rm-st card">📑 ${cnt.card}</span> · <span class="rm-st content">📄 ${cnt.content}</span> · <span class="rm-st ping">🔔 ${cnt.ping}</span> · <span class="rm-st silent">🚫 ${cnt.silent}</span>
      </span>`;
    wrap.appendChild(head);
    const note = el("div", "rm-note");
    note.innerHTML = "每个类型可单独选五种模式之一（没单独选就跟随全局默认）："
      + "<b>📋 审核消息 + 原消息直发</b>（审核信息 + 原内容原样直发：原文/原图各发各的，原本是卡片就保持卡片，不额外包裹；连发里来自多条原消息的图按原消息逐条发，不合并成一条）；"
      + "<b>📑 审核消息 + 合并卡片</b>（审核信息 + 原内容合并成一张聊天记录卡，卡片内带 cid/来源/原因/旁证/操作提示，防突脸防刷屏；原内容本身是卡片会嵌套，失败自动退回仅审核消息）；"
      + "<b>📄 只发原内容 + 原消息直发</b>（审核群只收原内容，按原消息格式逐条发、不并成一条；引用原内容可调出审核消息，再引用审核消息下指令）；"
      + "<b>🔔 仅消息提醒</b>（只发提醒，原内容不推送、需去源群看；不提供 /发 /丢，只支持 /依据）；"
      + "<b>🚫 静默拦截</b>（不发，只留日志/面板记录）。"
      + " 兜底：原内容不能直接发（已拦截——含三次元性化涉未成年拦截、原图不保存；或取不到/发送失败/嵌套失败）→ 本次自动退回「仅审核消息」，cid 保留并提示去源群；二次元涉未成年只进隔离区不拦截，原内容照常推送。";
    wrap.appendChild(note);

    // 全局默认
    const defRow = el("div", "rm-row rm-def");
    defRow.innerHTML = `<div class="rm-info"><div class="rm-name">全局默认模式 <span class="rm-tag">未单独选模式的类型都跟随这里</span></div></div>`;
    const defSel = el("select", "rm-sel");
    [["direct", "📋 审核消息 + 原消息直发"], ["card", "📑 审核消息 + 合并卡片（推荐）"],
     ["content", "📄 只发原内容 + 原消息直发"], ["ping", "🔔 仅消息提醒（无原内容/无指令）"],
     ["silent", "🚫 静默拦截（不发）"]]
      .forEach(([v, l]) => {
        const o = el("option", "", l); o.value = v; if (v === def) o.selected = true; defSel.appendChild(o);
      });
    defSel.onchange = () => _rmSet("review.default_mode", defSel.value, draw);
    defRow.appendChild(defSel);

    // 敏感细分（可进审核群）
    const sensRow = el("div", "rm-kinds");
    sensRow.innerHTML = `<div class="rm-name">可进审核群的敏感细分 <span class="rm-tag">不勾的细分只留日志/面板记录、不推审核群</span></div>`;
    const kbox = el("div", "chips-pick");
    const curKinds = new Set((S.cfg["review.sensitive_kinds"] || RM_SENS_KINDS).map(String));
    RM_SENS_KINDS.forEach((k) => {
      const b = el("button", "pick" + (curKinds.has(k) ? " on" : ""), k);
      b.type = "button";
      b.onclick = () => {
        if (curKinds.has(k)) curKinds.delete(k); else curKinds.add(k);
        _rmSet("review.sensitive_kinds", RM_SENS_KINDS.filter((x) => curKinds.has(x)), draw);
      };
      kbox.appendChild(b);
    });
    sensRow.appendChild(kbox);

    // 分组批量 + 类型行
    const groups = [];
    RM_TYPES.forEach((t) => {
      let g = groups.find((x) => x.name === t.group);
      if (!g) { g = { name: t.group, items: [] }; groups.push(g); }
      g.items.push(t);
    });
    const groupEls = [];
    groups.forEach((g) => {
      const gEl = el("div", "rm-group");
      const gh = el("div", "rm-group-head");
      gh.innerHTML = `<span class="rm-group-name">${esc(g.name)}</span>`;
      const batch = el("span", "rm-batch");
      [["direct", "📋 全部直发"], ["card", "📑 全部合并卡"], ["content", "📄 全部只发原内容"], ["ping", "🔔 全部仅提醒"], ["silent", "🚫 全部静默"], ["inherit", "↪ 全部跟随默认"]]
        .forEach(([v, l]) => {
          const b = el("button", "rm-pill", l);
          b.type = "button";
          b.title = "把这一组的类型都设为：" + l;
          b.onclick = () => {
            g.items.forEach((t) => setValue({ path: "review.modes." + t.key }, v));
            _rmRedrawAll();
          };
          batch.appendChild(b);
        });
      gh.appendChild(batch);
      gEl.appendChild(gh);

      g.items.forEach((t) => {
        const raw = _rmRaw(t.key);
        const res = _rmResolved(t.key);
        const row = el("div", "rm-row");
        row.dataset.key = t.key;
        const chk = el("input");
        chk.type = "checkbox";
        chk.className = "rm-chk";
        chk.checked = res !== "silent";
        chk.title = "勾上 = 可进审核群；取消 = 🚫 静默拦截（不发）";
        chk.onchange = () => {
          setValue({ path: "review.modes." + t.key }, chk.checked ? "card" : "silent");
          draw();
        };
        row.appendChild(chk);
        const info = el("div", "rm-info");
        const cur = raw === "inherit"
          ? `跟随全局（${RM_ICON[res]} ${RM_LABELS[res].slice(2)}）`
          : `${RM_ICON[res]} ${RM_LABELS[res].slice(2)}`;
        info.innerHTML = `<div class="rm-name">${esc(t.name)} <span class="rm-cur ${res}">${esc(cur)}</span></div>
          <div class="rm-desc">${esc(t.desc)}</div>`;
        row.appendChild(info);
        const sel = el("select", "rm-sel");
        [["inherit", "↪ 跟随全局默认"], ["direct", "📋 审核消息 + 原消息直发"], ["card", "📑 审核消息 + 合并卡片"],
         ["content", "📄 只发原内容 + 原消息直发"], ["ping", "🔔 仅消息提醒"], ["silent", "🚫 静默拦截"]]
          .forEach(([v, l]) => {
            const o = el("option", "", l); o.value = v; if (v === raw) o.selected = true; sel.appendChild(o);
          });
        sel.onchange = () => _rmSet("review.modes." + t.key, sel.value, draw);
        row.appendChild(sel);
        gEl.appendChild(row);
      });
      groupEls.push(gEl);
    });
    // 2026-12-26：审核汇总页那份卡片切三段横向并排（通用+敏感 / 内容类型 / 其他）；
    // 左栏那份 opts.cols 不传，维持原来的单列竖排。
    const cols3 = !!(opts && opts.cols === 3);
    if (cols3) {
      const grid = el("div", "rm-cols");
      const c = [el("div", "rm-col"), el("div", "rm-col"), el("div", "rm-col")];
      // 2026-12-26 第十轮：审核汇总页把「审核群通知默认模式」（下拉第四项即「只发原内容」）移到卡片上面，
      // 卡片里不再重复一份默认模式；左栏那份仍是默认模式行。
      c[0].appendChild(sensRow);
      groupEls.forEach((gEl, i) => c[i === 0 ? 0 : Math.min(2, i)].appendChild(gEl));
      c.forEach((x) => grid.appendChild(x));
      wrap.appendChild(grid);
    } else {
      wrap.appendChild(defRow);
      wrap.appendChild(sensRow);
      groupEls.forEach((gEl) => wrap.appendChild(gEl));
    }
    const tip = el("div", "hint rm-tip");
    tip.innerHTML = `💡 改完点页面底部「保存」或右上角「保存并热更新」生效；每次修改都会在日志留痕：`
      + `「<code>[review] … 修改 审核通知模式·&lt;类型&gt;：旧 → 新</code>」。`
      + ` 敏感细分不复用时可在上方「可进审核群」取消勾选。`;
    wrap.appendChild(tip);
  };
  RM_INSTANCES.push({ host: wrap, draw });
  S._rmRedraw = _rmRedrawAll;
  draw();
  return wrap;
}

function targetPolicyCard() {
  const wrap = el("div", "tp-card"); wrap.id = "tp-card";
  let mode = S.tpMode || "card";
  const draw = () => {
    wrap.innerHTML = "";
    const raw = String(S.cfg.target_policy || "");
    const savedRaw = String((S.savedCfg || {}).target_policy || "");
    if (mode === "card" && raw.trim() === savedRaw.trim() && S.targetPolicies) {
      S.tpDoc = JSON.parse(JSON.stringify(S.targetPolicies));
    } else if (mode === "card" && !S.tpDoc) {
      try { S.tpDoc = JSON.parse(raw || "{}"); } catch (e) { S.tpDoc = {}; }
    }
    const doc = tpDoc();
    const head = el("div", "tp-head");
    head.innerHTML = `<h4>目标群策略 <span class="badge-sm${(S.tpErrors || []).length ? " bad" : ""}">${Object.keys(doc).length} 个目标已配策略${(S.tpErrors || []).length && raw.trim() ? " · ⚠ 解析失败" : ""}</span></h4>`;
    const seg = el("div", "seg tp-seg");
    [["card", "卡片模式（推荐）"], ["source", "高级源码"]].forEach(([m, l]) => {
      const b = el("button", m === mode ? "on" : "", l); b.type = "button";
      b.onclick = async () => {
        if (m === mode) return;
        if (m === "card") {
          try {
            const res = await api("/api/action", { method: "POST", body: JSON.stringify({ action: "validate_target_policy", payload: { raw: String(S.cfg.target_policy || "") } }) });
            if (res.ok === false) { toast("源码有错，先修好才能切回卡片", "err", (res.errors || [res.message]).slice(0, 8).join("\n"), 9000); return; }
            S.tpDoc = res.doc || {}; S.targetPolicies = res.doc || {};
          } catch (e) { toast("校验失败", "err", e.message, 7000); return; }
        }
        S.tpMode = m; mode = m; draw();
      };
      seg.appendChild(b);
    });
    head.appendChild(seg); wrap.appendChild(head);
    const warn = el("div", "tp-safety");
    warn.innerHTML = "⚠ 偏好词 / 软放行词只在<b>全局安全放行后</b>加分或软放行，<b>不能绕过</b>敏感、器官检测/NSFW 拦截与审核群强审项；填违法敏感词不会生效。";
    wrap.appendChild(warn);
    if ((S.tpErrors || []).length && raw.trim()) {
      const eb = el("div", "tp-errbox");
      eb.innerHTML = `<b>⚠ 配置里的目标群策略现在解析不了，所以下面显示「未单独配置」：</b>`
        + (S.tpErrors || []).slice(0, 6).map((x) => `<div>· ${esc(x)}</div>`).join("")
        + `<div class="hint">修法：直接在下面目标群里点「添加策略」重填并保存一次，会整段覆盖坏内容；或切「高级源码」按提示改好再保存。</div>`;
      wrap.appendChild(eb);
    }
    // 使用说明：默认折叠，点开是完整条理版（一句话 → 生效顺序 → 操作步骤 → 例子与建议 → 出错了怎么办）
    if (mode === "card") {
      const help = el("details", "tp-help");
      help.innerHTML = `<summary>📖 使用说明（点开看）：这是什么 · 生效顺序 · 怎么填 · 例子与建议</summary>
        <div class="tp-help-body">
          <p><b>一句话：</b>给某个目标群单独定一套投放规矩，<b>只影响这个群</b>；没配策略的目标群继续用全局规则。它不能改写你的全局设置，只在这个群收内容时多过一道「群规」。</p>
          <p><b>生效顺序（从硬到软，一道一道过关）：</b></p>
          <ol>
            <li><b>屏蔽词 / 硬避开词</b>：命中直接<b>不投这个群</b>，没得商量。适合挡引战、广告、剧透词。</li>
            <li><b>只投分类 / 排除分类</b>：只投分类留空 = 不挑；选了就只在这些分类里投，命中排除分类也不投。</li>
            <li><b>最低分</b>（0–10，可填小数）：总分低于它就不投这个群；留空 = 跟随全局门槛。</li>
            <li><b>语义规则</b>：规则描述/关键词命中后按你选的办——<code>转审核群</code>（人工看一眼）、<code>不投</code>、<code>加分</code>、<code>降权</code>。勾了「有独立看点仍可发」时，即使规则要求转审核/不投，内容本身真有干货或笑点也留一条生路。</li>
            <li><b>偏好词 / 软放行词 / 避开词</b>：最后微调分数。<b>偏好词</b>命中每条 +0.5；<b>避开词</b>命中 −0.5；<b>软放行词</b> +0.3，并且最多只把分补到门槛附近（差 0.5 以内兜个底），负责「捞一把」，不负责保送。</li>
          </ol>
          <p><b>安全底线（这些它绕不过）：</b>违法/敏感内容、器官检测/NSFW、人形检测、审核群强审项，先由<b>全局安全</b>判完；偏好词和软放行词只在安全放行之后帮忙加分，填了敏感词也不会生效。</p>
          <p><b>怎么操作（四步）：</b></p>
          <ol>
            <li>在下面的目标群里点「添加策略」（已配过的点「查看/修改策略」）。</li>
            <li>填表：数值框直接输数字；分类点选；词语输入后按<b>回车或逗号</b>变成标签；语义规则点「+ 新增语义规则」。</li>
            <li>点表单里的「写入草稿」——注意这时只是<b>存进草稿</b>。</li>
            <li>点页面底部「保存」或右上角「保存并热更新」。日志出现「目标群策略已热更新生效：目标 xxx · …」才算真正生效。</li>
          </ol>
          <p><b>例子：</b>二次元群可以「只投分类 = 二次元图」+「最低分 6.5」+「偏好词：原神、崩铁、明日方舟」；闲聊群把「引战、加微信、代练」写进屏蔽词；影视群给「剧透」加一条「命中 → 不投」的语义规则。第一次用建议只填「最低分 + 只投分类」，观察两天再加词和规则。</p>
          <p><b>出错了怎么办：</b>保存时后端会逐项校验：字段名不认识、分数超出 0–10、规则忘了填文字、YAML 写错行都会直接拒绝保存，并在这里或「高级源码」里指出具体位置；改完再点保存即可。切到「高级源码」能看/改当前完整 YAML，只读预览在卡片最下面。</p>
        </div>`;
      wrap.appendChild(help);
    }
    if (mode === "source") {
      const box = el("div", "tp-source");
      const ta = el("textarea"); ta.rows = 10; ta.value = raw;
      ta.placeholder = '"100001":\n  min_score: 6.5\n  prefer_words: ["二次元"]';
      const errBox = el("div", "tp-err");
      ta.oninput = () => setValue(tpFieldObj(), ta.value);
      box.appendChild(ta);
      const bar = el("div", "tp-foot");
      const vbtn = el("button", "btn sm primary", "校验格式"); vbtn.type = "button";
      vbtn.onclick = async () => {
        try {
          const res = await api("/api/action", { method: "POST", body: JSON.stringify({ action: "validate_target_policy", payload: { raw: ta.value } }) });
          if (res.ok !== false) {
            S.tpDoc = res.doc || {}; S.targetPolicies = res.doc || {}; S.tpErrors = [];
            errBox.innerHTML = `<div class="ok-t">✓ 格式正确：解析出 ${Object.keys(res.doc || {}).length} 个目标策略</div>`;
          } else {
            S.tpErrors = res.errors || [res.message || "格式有误"];
            errBox.innerHTML = (res.errors || [res.message || "格式有误"]).map((x) => `<div class="bad-t">✗ ${esc(x)}</div>`).join("");
          }
        } catch (e) { errBox.innerHTML = `<div class="bad-t">✗ ${esc(e.message)}</div>`; }
      };
      bar.appendChild(vbtn); bar.appendChild(el("span", "hint", "保存时还会强制校验：有错会阻止保存并指出具体行/字段；字段名未知、min_score 超范围、action 非法都会被点名。"));
      box.appendChild(bar); box.appendChild(errBox); wrap.appendChild(box);
      return;
    }
    const list = el("div", "tp-targets");
    const tg = tpTargets();
    if (!tg.length) list.appendChild(el("div", "hint", "还没有配置投放目标。先在上面「投放目标」里填群号，这里会自动列出每个目标群。"));
    tg.forEach((t) => {
      const key = tpKey(t);
      const rule = doc[key] || doc[String(t.id)] || null;
      const has = !!rule && Object.keys(rule).length > 0;
      const row = el("div", "tp-row" + (has ? " has" : ""));
      const info = el("div", "tp-info");
      info.innerHTML = `<b>${esc(tpLabel(t))}</b>` + (has
        ? `<span class="tp-sum">${esc(tpSummary(rule))}</span>`
        : `<span class="hint">未单独配置 · 用全局规则</span>`);
      const acts = el("div", "tp-acts");
      const edit = el("button", "btn sm " + (has ? "ghost" : "primary"), has ? "查看/修改策略" : "添加策略"); edit.type = "button";
      edit.onclick = () => { const h = wrap.querySelector("#tp-edit-host"); if (h) tpOpenEditor(h, key, rule || {}, (nd) => { tpApplyDoc(nd); draw(); }); };
      acts.appendChild(edit);
      if (has) {
        const del = el("button", "btn sm ghost", "删除策略"); del.type = "button";
        del.onclick = () => {
          if (!window.confirm(`删除 ${tpLabel(t)} 的单独策略？（点底部保存后才生效）`)) return;
          const nd = JSON.parse(JSON.stringify(doc)); delete nd[key]; delete nd[String(t.id)];
          tpApplyDoc(nd); draw();
        };
        acts.appendChild(del);
      }
      row.appendChild(info); row.appendChild(acts); list.appendChild(row);
    });
    wrap.appendChild(list);
    const host = el("div"); host.id = "tp-edit-host"; wrap.appendChild(host);
    const extra = Object.keys(doc).filter((k) => !tg.some((t) => tpKey(t) === k || String(t.id) === k));
    if (extra.length) wrap.appendChild(el("div", "hint", "配置里另有这些目标（不在当前投放目标列表里，仍会生效）：" + extra.join("、")));
    const det = el("details", "tp-raw");
    det.innerHTML = `<summary>查看当前 YAML 源码（只读预览）</summary><pre>${esc(raw || "（空：所有目标群同一套规则）")}</pre>`;
    wrap.appendChild(det);
  };
  S._tpRedraw = () => { mode = S.tpMode || "card"; draw(); };
  draw();
  return wrap;
}

/* ------------------------------------------------------------------ Token 消耗 */
/* 这一页不产生新参数：只是把散在二十多个分节里、真正决定花不花钱的那几个挑出来。
   字段仍然走 renderField / setValue，所以保存、热更新、重置默认全都和左栏一致。 */

function tokenToday() {
  const t = (S.stats || {}).today || {};
  return {
    tokens: Number(t.tokens || 0),
    calls: Number(t.api_calls || 0),
    off: Number(t.off_calls || 0),
  };
}

/* 攒批进度一栏（Token 页原「本地省下的 token」占位改用它；数据同 KPI 卡片） */
function batchKpiHtml() {
  const bp = (S.stats || {}).batch_progress || {};
  if (!bp.enabled) {
    return `<div class="tki"><b>未开启</b><span>攒批进度</span></div>`;
  }
  const imgs = Number(bp.images || 0), items = Number(bp.items || 0);
  const t = items > 0
    ? `<b>${fmtInt(imgs)} 张</b> · 差 ${fmtInt(bp.need)} 张 · 剩 ${Number(bp.remain_min || 0)} 分`
    : `<b>暂无待攒</b>`;
  return `<div class="tki">${t}<span>攒批进度（${esc(Number(bp.items || 0))} 条，${esc(bp.ready ? "已到点" : (bp.gate_ok === false ? "不在可投时段" : "等够图/到点"))}）</span></div>`;
}

function tokenKpisHtml() {
  const t = tokenToday();
  const avg = t.calls ? Math.round(t.tokens / t.calls) : 0;
  const mode = (S.status || {}).mode || {};
  const modeText = {
    cloud_only: "只有云端能干活 —— 每条都在花钱",
    cloud_heavy: "本地 VLM 没连上，图片靠图片分类、文字靠规则 + 云端",
    local_first: "本地先判，云端只定稿",
    local_only: "纯本地，云端没配",
  }[mode.key] || "";
  return `
    <div class="tki"><b>${fmtInt(t.tokens)}</b><span>今日 token</span></div>
    <div class="tki"><b>${fmtInt(t.calls)}</b><span>云端调用次数</span></div>
    <div class="tki"><b>${fmtInt(avg)}</b><span>平均每次 token</span></div>
    ${batchKpiHtml()}
    <div class="tki note"><b>${esc(modeText)}</b><span>当前模式</span></div>`;
}

function updateTokenKpis() {
  const host = $("tk-kpis");
  if (host) host.innerHTML = tokenKpisHtml();
}

/* ------------------------------------------------------------------ 汇总页分组折叠
   2026-12-26：Token / 审核两页的配置组可单独点标题折叠，页头「全部收起 / 全部展开」一键切换。
   折叠状态存 localStorage，重开面板还记得；收起时不建字段 DOM（和左栏一样懒渲染）。 */
function _sumClosed(page) {
  if (!S.sumClosed) S.sumClosed = {};
  if (!S.sumClosed[page]) {
    let got = {};
    try { got = JSON.parse(localStorage.getItem("shicurator." + page + "Closed") || "{}") || {}; }
    catch (e) { got = {}; }
    S.sumClosed[page] = got;
  }
  return S.sumClosed[page];
}
function _sumPersist(page) {
  try { localStorage.setItem("shicurator." + page + "Closed", JSON.stringify(_sumClosed(page) || {})); } catch (e) {}
}
function _sumSection(page, gid, title, count, desc, fill) {
  const closed = _sumClosed(page);
  const id = String(gid || title || "");
  const wrap = el("div", "section tk-sec" + (closed[id] ? " closed" : ""));
  wrap.dataset.sumId = id;
  const head = el("div", "section-head");
  head.innerHTML = `<span class="caret">▾</span><h3>${esc(title)}</h3><span class="badge">${count}</span>`;
  const fields = el("div", "fields");
  const fillFields = () => {
    if (fields.dataset.filled === "1") return;
    fields.dataset.filled = "1";
    try { fill(fields); }
    catch (e) { fields.innerHTML = `<div class="callout warn">这一组渲染失败：${esc(e.message || e)}</div>`; }
  };
  const setTip = (isClosed) => { head.title = isClosed ? "单击展开这一组" : "单击收起这一组"; };
  setTip(wrap.classList.contains("closed"));
  head.onclick = () => {
    const opening = wrap.classList.contains("closed");
    wrap.classList.toggle("closed", !opening);
    if (opening) fillFields();
    closed[id] = !opening;
    _sumPersist(page);
    setTip(!opening);
    _sumSyncFoldBtn(page);
  };
  wrap.appendChild(head);
  if (desc) wrap.appendChild(el("div", "section-desc", esc(desc).replace(/\n/g, "<br>")));
  wrap.appendChild(fields);
  wrap._sumFill = fillFields;
  if (!closed[id]) fillFields();
  return wrap;
}
function _sumSyncFoldBtn(page) {
  const root = $(page + "-page");
  if (!root) return;
  const btn = root.querySelector(`.tk-fold-btn[data-page="${page}"]`);
  if (!btn) return;
  const wraps = Array.from(root.querySelectorAll(".section.tk-sec"));
  const anyOpen = wraps.some((w) => !w.classList.contains("closed"));
  btn.textContent = anyOpen ? "全部收起" : "全部展开";
  btn.title = anyOpen ? "把这一页所有配置组一键收起（再点一次全部展开）" : "把这一页所有配置组一键展开";
}
function _sumToggleAll(page) {
  const root = $(page + "-page");
  if (!root) return;
  const closed = _sumClosed(page);
  const wraps = Array.from(root.querySelectorAll(".section.tk-sec"));
  const anyOpen = wraps.some((w) => !w.classList.contains("closed"));
  wraps.forEach((w) => {
    const id = w.dataset.sumId || "";
    w.classList.toggle("closed", anyOpen);
    closed[id] = anyOpen;
    const head = w.querySelector(".section-head");
    if (head) head.title = anyOpen ? "单击展开这一组" : "单击收起这一组";
    if (!anyOpen && typeof w._sumFill === "function") w._sumFill();
  });
  _sumPersist(page);
  _sumSyncFoldBtn(page);
}

function renderTokenPage() {
  const host = $("token-page");
  if (!host) return;
  // 需求 14：这页由 100+ 项字段组成，隐藏时（别的页签开着）不重建 DOM；
  // 切到 token 页签时 switchTabTo 会调本函数。避免保存/同步/策略套用时白建一遍。
  if (S.tab !== "token") return;
  host.innerHTML = "";

  const intro = el("div", "lexcard tk-intro");
  intro.innerHTML = `
    <div class="lexhead"><h3>Token消耗配置项汇总</h3>
      <span class="badge-sm">${(S.tokenGroups || []).reduce((n, g) => n + g.fields.length, 0)} 项 · ${(S.tokenGroups || []).length} 组</span>
      <button class="btn sm ghost tk-fold-btn" data-page="token" type="button" title="把这一页所有配置组一键收起">全部收起</button></div>
    <p class="lexhint">
      凡是会让 Token <b>花多 / 花少</b>的参数都集中在这一页，按花钱链路分成 8 组：
      ① 过门槛 → ② 峰谷时段 → ③ 云端带图 → ④ 本地先筛（调用前挡掉，0 Token）→
      ⑤ 本地增强（角色识别 / 梗图，0 Token）→ ⑥ 输出长度与提示词 → ⑦ 链接复核 → ⑧ 每日上限与总开关。
      点每组标题可单独收起/展开，右上角「全部收起」一键折叠整页。
      每个分节标题都标了「（省）/（花）」方向；想看全部参数（含连接、发送节奏等不直接影响 Token 的）回左栏，
      两边改的是同一份配置，保存共用底部那条。
    </p>
    <div class="tkpis" id="tk-kpis">${tokenKpisHtml()}</div>
    <p class="lexhint">这些数字来自本地调用日志，<b>仅作参考</b>；
      准确用量和扣费请到你所用模型服务的控制台查看。</p>`;
  const tkFold = intro.querySelector(".tk-fold-btn");
  if (tkFold) tkFold.onclick = () => _sumToggleAll("token");
  host.appendChild(intro);

  (S.tokenGroups || []).forEach((g) => {
    host.appendChild(_sumSection("token", g.id || g.title, g.title, g.fields.length, g.desc || "",
      (fields) => { g.fields.forEach((f) => fields.appendChild(renderField(f))); }));
  });
  _sumSyncFoldBtn("token");

  const foot = el("div", "callout");
  foot.innerHTML = "⚠️ 出厂口径是「本地能定的本地定，拿不准的才上云，且只在谷时上云」——"
    + "所以先看「什么时候送云端」是不是<b>只在谷时</b>，再看本地模型有没有起来。";
  host.appendChild(foot);
}

/* 启动提醒：只有云端能干活时弹一次，把账算清楚再放人走。
   用 sessionStorage 记：刷新页面不重复弹，重开面板（新会话）会再提醒一次。 */
function maybeWarnCloudOnly() {
  const mode = (S.status || {}).mode || {};
  // cloud_heavy 也提醒：本地图片分类在跑，但文字没有本地 VLM 兜底，
  // 结果是「图片免费、文字条条上云」——花费比 cloud_only 少，方向一样。
  if (mode.key !== "cloud_only" && mode.key !== "cloud_heavy") return;
  if (sessionStorage.getItem("tk_warned") === "1") return;
  // 截图 / 分享某个页签时用 ?nowarn=1 关掉这个弹窗，否则它总挡在正中间。
  if (new URLSearchParams(location.search).get("nowarn") === "1") return;
  // 已经用直链停在「Token 消耗」页了，再弹窗引导去那一页没有意义。
  if (new URLSearchParams(location.search).get("tab") === "token") return;
  const box = $("tk-modal");
  const body = $("tk-modal-body");
  if (!box || !body) return;
  sessionStorage.setItem("tk_warned", "1");
  if ($("tk-modal-title")) {
    $("tk-modal-title").textContent = mode.key === "cloud_only"
      ? "现在只有云端在干活" : "本地 VLM 没连上，token 会偏多";
  }

  const t = tokenToday();
  const cfg = S.cfg || {};
  const img = Number(cfg["vision.max_images"] ?? 1);
  body.innerHTML = `
    <div class="callout warn">
      ${mode.key === "cloud_only"
        ? "<b>本地视觉语言模型（VLM）</b>没连上，<b>本地图片分类</b>也没配好。现在每条够线的内容都要送云端，按 token 计费。"
        : "<b>本地图片分类</b>在跑（判图 0 token），但<b>本地视觉语言模型（VLM）</b>没连上：文字初分只能靠规则，够线的仍要送云端。"}
    </div>
    <p>${esc(mode.why || "")}</p>
    <table class="tktab">
      <tr><td>搬史今天用量</td><td>${fmtInt(t.calls)} 次调用 / ${fmtInt(t.tokens)} token</td></tr>
      <tr><td>当前上云带图</td><td>${img} 张/次</td></tr>
      <tr><td>什么时候送云端</td><td>${cfg["offpeak.cloud_policy"] === "anytime"
        ? "随时（峰时也花钱）" : "只在谷时（峰时先存着）"}</td></tr>
      <tr><td>谁来定稿</td><td>${cfg["local_model.decide"] === "auto" ? "按分数门槛" : "本地模型（拿不准才上云）"}</td></tr>
    </table>
    <p class="lexhint">三个立刻见效的动作：①把本地模型起来（面板「本地模型 → 载入」）；
      ②「什么时候送云端」保持「只在谷时」；③「传给云端的最多图数」降到 0–1。</p>`;
  box.classList.add("show");
}

function closeTkModal() {
  const box = $("tk-modal");
  if (box) box.classList.remove("show");
}

/* ------------------------------------------------------------------ Tab */
function switchTabTo(name) {
  const _prev = S.tab;
  S.tab = name;
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
  document.querySelectorAll(".pane").forEach((p) => p.classList.toggle("active", p.id === "pane-" + name));
  if (name === "models") S._tabRenderPromise = openModelsTab(false);
  if (name === "quarantine") loadQuarantine();
  if (name === "lex") loadLex();
  if (name === "token") renderTokenPage();
  if (name === "audit") renderAuditPage();
  if (name === "strategy") renderStrategyPage();
  if (name === "cp") S._tabRenderPromise = renderCpPage();
  if (name === "bench") S._tabRenderPromise = renderBenchPage();
  // ---- 2026-12-31 第 6 条：页签数据按需加载 / 闲置卸载 ----
  try {
    if (_prev && _prev !== name && _idleTimers[_prev]) { clearTimeout(_idleTimers[_prev]); _idleTimers[_prev] = 0; }
    if (_idleTimers[name]) { clearTimeout(_idleTimers[name]); _idleTimers[name] = 0; }
    if (name === "cands") {
      if (_candsUnloaded) { _candsUnloaded = false; loadCands(true); }
      else refreshCandStatuses(true);
    } else if (_prev && _prev !== name && _prev === "cands") {
      _idleTimers["cands"] = setTimeout(() => {
        if (S.tab === "cands") return;
        S.cands = []; S.candDone = false; S.candPaged = false; _candSig = ""; _candsUnloaded = true;
        const h = $("cands"); if (h) h.innerHTML = "";
      }, _IDLE_UNLOAD_MS);
    }
    if (name === "log") {
      if (_logSkipped || _logUnloaded) {
        _logSkipped = false; _logUnloaded = false;
        const h = $("log");
        if (h) {
          h.innerHTML = "";
          (S.logs || []).slice(-300).forEach((it) => h.appendChild(buildLine(it)));
          h.scrollTop = h.scrollHeight;
        }
      }
    } else if (_prev && _prev !== name && _prev === "log") {
      _idleTimers["log"] = setTimeout(() => {
        if (S.tab === "log") return;
        const h = $("log"); if (h) h.innerHTML = "";
        S.logs = (S.logs || []).slice(-100);   // 内存也收一收，回来按需重画
        _logSkipped = true; _logUnloaded = true;
      }, _IDLE_UNLOAD_MS);
    }
    if (name === "quarantine") {
      // 隔离区每次进入都重新拉（数据量小），离开 10 分钟后清空 DOM 释放内存
    } else if (_prev && _prev !== name && _prev === "quarantine") {
      _idleTimers["quarantine"] = setTimeout(() => {
        if (S.tab === "quarantine") return;
        const h = $("q-list"); if (h) h.innerHTML = "";
      }, _IDLE_UNLOAD_MS);
    }
  } catch (e) { /* 优化逻辑失败不影响切页 */ }
}

/* ------------------------------------------------------------------ 审核配置项汇总页
   与 token 页同一套玩法：元数据由服务端 audit_groups 给、值走 S.cfg/S.dirty（保存共用底部那条）。 */
function renderAuditPage() {
  const host = $("audit-page");
  if (!host) return;
  if (S.tab !== "audit") return;   // 别页签开着不重建 DOM，切过来时 switchTabTo 会调
  host.innerHTML = "";
  const nItems = (S.auditGroups || []).reduce((n, g) => n + (g.fields || []).length, 0);
  const intro = el("div", "lexcard tk-intro");
  intro.innerHTML = `
    <div class="lexhead"><h3>审核相关配置项汇总</h3>
      <span class="badge-sm">${nItems} 项 · ${(S.auditGroups || []).length} 组</span>
      <button class="btn sm ghost tk-fold-btn" data-page="audit" type="button" title="把这一页所有配置组一键收起">全部收起</button></div>
    <p class="lexhint">
      与<b>审核 / 转人工 / 进审核群 / 链接审查</b>有关的参数都集中在这一页，按审核链路分成 5 组：
      ① 审核推给谁 → ② 哪些情况会进审核/隔离 → ③ 连发与嵌套记录转审 →
      ④ 链接审查 → ⑤ 隐私与原始素材。
      点每组标题可单独收起/展开，右上角「全部收起」一键折叠整页；上方先是「审核群通知默认模式」下拉（📋 直发 / 📑 合并卡片 / 📄 只发原内容 / 🔔 仅提醒 / 🚫 静默），
      再是「审核通知模式」卡片（切三段横向并排），下面 5 组配置保持竖排。
      这里改的和左栏「配置」是同一份配置，保存共用底部那条；
      下方「审核通知模式」卡片（按类型单独设模式）也在左栏「敏感内容与隐私」页同步显示。
    </p>`;
  const af = intro.querySelector(".tk-fold-btn");
  if (af) af.onclick = () => _sumToggleAll("audit");
  host.appendChild(intro);

  // 2026-12-26 第十轮：「审核群通知默认模式」块（下拉第四项即「只发原内容」）在「审核通知模式」卡片上面
  const defWrap = el("div", "audit-def");
  const fdef = _fieldDef("review.default_mode");
  if (fdef) {
    defWrap.appendChild(renderField(fdef));
  } else {
    const dh = el("div", "field-label", "审核群通知默认模式");
    defWrap.appendChild(dh);
  }
  host.appendChild(defWrap);

  // 2026-12-26 第 2 条：审核通知模式卡片（按类型选静默/提醒/审核消息、敏感细分）收进本页，
  // 独立实例 id，和左栏那份共用同一份配置并互相联动重绘。
  const rmWrap = el("div", "audit-rm");
  rmWrap.appendChild(reviewModesCard({ id: "review-mode-card-audit", cols: 3 }));
  host.appendChild(rmWrap);

  // 2026-12-26 修正：下面 5 组回归原来的竖排（三栏切分是「审核通知模式」卡片，不是这 5 组）
  (S.auditGroups || []).forEach((g) => {
    host.appendChild(_sumSection("audit", g.id || g.title, g.title, (g.fields || []).length, g.desc || "",
      (fields) => { (g.fields || []).forEach((f) => fields.appendChild(renderField(f))); }));
  });
  _sumSyncFoldBtn("audit");

  const foot = el("div", "callout");
  foot.innerHTML = "⚠️ 默认口径最保守：命中的内容不出本机/只进审核群，人点了才发。"
    + "要放宽任何一档，先在左栏「敏感内容与隐私」看清「执法档位」和「审核通知模式」。";
  host.appendChild(foot);
}

/* ------------------------------------------------------------------ 隔离区 */
async function loadQuarantine() {
  const host = $("q-list");
  if (!host) return;
  host.innerHTML = `<div class="empty-c">正在读取…</div>`;
  try {
    const r = await api("/api/action", { method: "POST", body: JSON.stringify({ action: "quarantine_list" }) });
    const items = r.items || [];
    S.qItems = items;
    $("q-count").textContent = String(items.length);
    const enf = r.enforcement || "quarantine";
    const rt = (S.stats && S.stats.retention) || {};
    const keepDays = rt.candidate_days || 30;
    const blockedN = Number((r.counts && r.counts.blocked) || 0);
    S.qDescBase = (enf === "quarantine"
      ? "当前档位 quarantine：不往任何目标群 / 中转群发；配了审核群的话只推一份到审核群给人看，"
        + "没配就只在本机留一条脱敏记录。"
      : `当前档位 ${enf}：命中的内容会按档位处理。能停在这里的多半是被降级/待人工复核的条目。`)
      + (blockedN ? `　其中 ${blockedN} 条是「已拦截」：只留了脱敏记录，没有原文和图。` : "")
      + `　保留 ${keepDays} 天，过期连图一起删。`;
    renderQuarantineItems();
  } catch (e) {
    host.innerHTML = `<div class="empty-c">读取失败：${esc(String((e && e.message) || e))}</div>`;
  }
}

/* 隔离区筛选：列表本身是全量取回的（最多 100 条），筛选在本地做，改条件即时生效不重新请求 */
function quarPass(it) {
  const f = S.qFilter || {};
  if (f.status && String(it.status || "") !== f.status) return false;
  if (f.kind && String(it.sensitive_kind || "") !== f.kind) return false;
  if (f.reason && String(it.block_reason || "") !== f.reason) return false;
  if (f.group && String(it.group_id || "") !== String(f.group)) return false;
  const sd = String(f.sender || "").trim().toLowerCase();
  if (sd) {
    // 昵称 / 脱敏 QQ / 完整 QQ（raw 字段只用于筛选匹配，卡片展示仍是脱敏号码）
    const hay = (String(it.sender_name || "") + " " + String(it.sender_uin || "")
      + " " + String(it.sender_uin_raw || "")).toLowerCase();
    if (!hay.includes(sd)) return false;
  }
  const kw = String(f.kw || "").trim().toLowerCase();
  if (kw) {
    const hay = [it.text, it.masked_text, it.ocr, it.reason, it.category, it.block_label]
      .map((x) => String(x || "")).join(" ").toLowerCase();
    if (!hay.includes(kw)) return false;
  }
  if (f.days && !withinDays(it.created_at, Number(f.days))) return false;
  return true;
}

function renderQuarantineItems() {
  const host = $("q-list");
  if (!host) return;
  const all = S.qItems || [];
  const items = all.filter(quarPass);
  const nf = filterCountBadge(S.qFilter);
  const desc = $("q-desc");
  if (desc) {
    desc.textContent = (S.qDescBase || "")
      + (nf ? `　【已筛选 ${nf} 项：显示 ${items.length}/${all.length} 条】` : "");
  }
  const qb = $("q-filter-btn");
  if (qb) {
    qb.textContent = nf ? `筛选 (${nf})` : "筛选";
    qb.classList.toggle("on", !!nf);
  }
  if (!all.length) {
    host.innerHTML = `<div class="empty-c">隔离区是空的。这是好事。</div>`;
    return;
  }
  if (!items.length) {
    host.innerHTML = `<div class="empty-c">没有符合筛选条件的条目（共 ${all.length} 条）。点「筛选」里的「清空条件」可恢复全部。</div>`;
    return;
  }
  host.innerHTML = "";
  items.forEach((it) => host.appendChild(qCard(it)));
}

function qCard(it) {
  const row = el("div", "qrow");
  row.dataset.id = it.id;
  const badge = it.badge
    ? `<span class="qbadge${it.block_reason ? " has-code" : ""}" title="${esc(it.block_label ? "因【" + it.block_label + "】被拦" : "二维判定：" + (it.safety_role || ""))}">${esc(it.badge)}</span>`
    : "";

  // 图片：最多挂 3 张缩略图，多的用 +N 收起来。点开是大图，不用再回源群翻。
  const imgs = it.images || [];
  // 2026-12-31 第 5 条：原内容有多少图就能预览多少张——先显示前 3 张，其余点「+N」展开
  const shown = imgs;
  const thumbs = imgs.length
    ? `<div class="qthumbs">${imgs.map((m, _idx) =>
        `<img class="qthumb${_idx >= 3 ? " extra" : ""}" src="/api/img?rid=${m.rid}&i=${m.i}&w=360" data-full="/api/img?rid=${m.rid}&i=${m.i}" loading="lazy" alt="图 ${m.i + 1}">`).join("")}${
        imgs.length > 3 ? `<button type="button" class="qmore qmore-exp" title="还有 ${imgs.length - 3} 张，点开展开全部">+${imgs.length - 3}</button>` : ""}</div>`
    : "";

  // 定位消息源：群（群号）· 昵称（QQ）· 消息 ID · 完整时间。
  // 少任何一样，用户在源群里就只能靠肉眼从头翻。
  const gname = it.group_name && String(it.group_name) !== String(it.group_id) ? it.group_name : "";
  const src = [];
  src.push(`<span class="qgrp">${esc(gname || "群")} <span class="qid">${esc(String(it.group_id || "—"))}</span></span>`);
  if (it.sender_name || it.sender_uin) {
    src.push(`<span>${esc(it.sender_name || "（未知发送者）")}${
      it.sender_uin ? ` <span class="qid">${esc(it.sender_uin)}</span>` : ""}</span>`);
  }
  if (it.msg_id) src.push(`<span class="qid" title="消息 ID，可在协议端按 id 取原文">#${esc(String(it.msg_id))}</span>`);
  const time = it.created_at || "";
  const full = String(it.text || "");
  const masked = !!it.masked_text;
  const isBlocked = !!it.blocked || it.status === "blocked";
  // 已拦截的条目：原文和图在拦截那一刻就没落地（下载图片之前就返回），
  // 涉未成年的只留脱敏记录（原图按处置要求删除）；至少让人看得见「确实拦了、为什么拦」
  // 2026-12-26：原文没落库时后端给脱敏片段（masked_text），短标签「脱敏原文：」直接展示方便判断误判。
  const shownText = masked
    ? `脱敏原文：${full}`
    : (full || (isBlocked
      ? (it.block_reason === "minor" ? "（原文未保存 · 涉未成年拦截，原图已删）" : "（原文未保存 · 敏感拦截）")
      : "（无文字）"));
  const rs = String(it.reason || "");
  const tail = rs.includes("｜") ? rs.split("｜").slice(1).join("｜").trim() : "";
  const why = it.block_label ? `因【${it.block_label}】被拦` : (rs || "命中敏感规则");
  // 隔离区条目也要显示敏感原因/判定依据：以前只有已拦截的才有 note，隔离条目只剩一个「敏感 0/10」
  // 角标和正文，用户根本看不出为什么被关起来（截图反馈：怎么没有具体的敏感原因）。
  const _whyTxt = rs.trim() || why;
  const _whyLabel = (String(it.category || "") === "敏感" || it.sensitive_kind) ? "敏感原因" : "判定依据";
  const whyLine = !isBlocked
    ? `<div class="qwhy"><b>${_whyLabel}：</b>${esc(_whyTxt)}</div>`
    : "";
  const note = isBlocked
    ? `<div class="qnote">已拦截：${esc(why)}${tail ? "　" + esc(tail) : ""}　${masked
      ? "原文未保存，仅留脱敏片段（命中词已打码，方便判断误判）；图片不保存；只能看记录、不能放行；要清理用「销毁」。"
      : "原文/图片按处置要求未保存（或原图已删），只能看记录、不能放行；要清理用「销毁」。"}</div>`
    : "";

  row.innerHTML = `
    <label class="qcheck"><input type="checkbox" data-qid="${it.id}"></label>
    <div class="qmain">
      <div class="qhead">
        <span class="cat">${esc(it.category || "—")}</span>
        ${badge}
        <span class="qscore">${Number(it.score || 0)}<small>/10</small></span>
        <span class="qsrc">${src.join('<i class="qdot">·</i>')}</span>
        <span class="qmeta">${esc(time)}</span>
      </div>
      <div class="qtext" title="点一下展开 / 收起全文">${esc(shownText)}</div>
      ${whyLine}
      ${note}
      ${it.ocr ? `<div class="qocr" title="图内文字">OCR：${esc(it.ocr)}</div>` : ""}
      ${thumbs}
    </div>
    <div class="qside">
      <button class="btn xs ghost qcopy" title="复制定位信息：群 / 发送者 / 消息 ID / 时间">复制源</button>
      ${isBlocked ? "" : `<span class="bench-adds" title="把这条加入「模型准确性测试」样本库：应当隔离 = 你认为它该被拦下（不该判转）；不应隔离 = 你认为它不该被隔离（其实能判转）。跑测时模型会按线上同一口径重判">
        <span class="ba-lb">${it.in_bench ? "已在样本库✓（重复点 = 改期望）：" : "加入跑测："}</span>
        <button class="btn xs ghost bench-add" type="button" data-cid="${esc(it.id)}" data-expect="0">应当隔离</button>
        <button class="btn xs ghost bench-add" type="button" data-cid="${esc(it.id)}" data-expect="1">不应隔离</button>
      </span>`}
    </div>`;

  const textEl = row.querySelector(".qtext");
  if (shownText.length > 26) textEl.classList.add("clamp");
  textEl.onclick = () => textEl.classList.toggle("clamp");

  const _qmore = row.querySelector(".qthumbs .qmore-exp");
  if (_qmore) _qmore.onclick = (e) => {
    e.stopPropagation();
    row.querySelectorAll(".qthumb.extra").forEach((x) => x.classList.remove("extra"));
    _qmore.remove();
  };
  row.querySelectorAll(".qthumb").forEach((im) => {
    im.onclick = (e) => {
      e.stopPropagation();
      qLightbox(im.dataset.full, im.alt);
    };
  });

  row.querySelector(".qcopy").onclick = (e) => {
    e.stopPropagation();
    const line = [
      gname ? `${gname}（${it.group_id}）` : `群 ${it.group_id}`,
      `${it.sender_name || "未知"}${it.sender_uin ? `（${it.sender_uin}）` : ""}`,
      it.msg_id ? `消息 #${it.msg_id}` : "无消息 ID",
      time,
      `条目 #${it.id} ${it.category || ""} ${it.score}/10`,
    ].join(" · ");
    navigator.clipboard?.writeText(line);
    toast("已复制定位信息", "ok", line, 3200);
  };

  row.onclick = (e) => {
    // label 自己会勾选，别在这里再勾一次（来回勾等于没反应）
    if (e.target.closest("input,label,button,img,.qtext,.qthumbs")) return;
    const cb = row.querySelector("input");
    cb.checked = !cb.checked;
  };
  row.querySelectorAll(".bench-add").forEach((b) => {
    b.onclick = (e) => {
      e.stopPropagation();
      benchAdd([Number(b.dataset.cid)], b.dataset.expect === "1",
        b.dataset.expect === "1" ? "不应隔离" : "应当隔离");
    };
  });
  return row;
}

/* 大图：面板内看，不跳新标签页——跳走了就丢了刚才勾的条目 */
function qLightbox(url, alt) {
  let box = $("q-lightbox");
  if (!box) {
    box = el("div", "q-lightbox");
    box.id = "q-lightbox";
    box.innerHTML = `<img alt=""><span class="qhint">点任意处关闭</span>`;
    document.body.appendChild(box);
    box.onclick = () => box.classList.remove("show");
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") box.classList.remove("show");
    });
  }
  const img = box.querySelector("img");
  img.src = url;
  img.alt = alt || "预览";
  box.classList.add("show");
}

function selectedQids() {
  return Array.from(document.querySelectorAll('#q-list input[data-qid]:checked'))
    .map((x) => Number(x.dataset.qid)).filter(Boolean);
}

async function quarantineBulk(action, confirmText) {
  const ids = selectedQids();
  if (!ids.length) return toast("先勾选条目", "warn", "", 3000);
  if (confirmText && !window.confirm(`${confirmText}\n\n共 ${ids.length} 条`)) return;
  try {
    const payload = { ids };
    const r = await api("/api/action", { method: "POST", body: JSON.stringify({ action, payload }) });
    if (r.ok === false) return toast("操作失败", "err", r.error || "", 7000);
    toast(r.title || "完成", "ok", r.message || "", 5000);
    loadQuarantine();
    refreshStats();
  } catch (e) {
    toast("操作失败", "err", String((e && e.message) || e), 7000);
  }
}

async function releaseBulk() {
  const ids = selectedQids();
  if (!ids.length) return toast("先勾选条目", "warn", "", 3000);
  if (!window.confirm(`把这 ${ids.length} 条发到目标群？\n\n· 「仅中转」的会拿中转群那几条**原样合并成一张卡**转出去，不会重发一遍\n· 同一批（一次攒批）的多条会合成同一张卡\n· 还隔离着的用本地内容现发，不经过中转群\n· 已经发过同款的目标会自动跳过`)) return;
  try {
    // 一条命令按状态分流：staged 走合并转发，quarantined 走本地现发。
    // 以前先调 staged_forward、失败再 release_candidate，只要选中里有一条
    // 是 staged，前者就返回成功，隔离的那几条被静默漏掉。
    const r = await api("/api/action", {
      method: "POST",
      body: JSON.stringify({ action: "quarantine_send", payload: { ids } }),
    });
    if (r.ok === false) return toast("发送失败", "err", r.error || "", 8000);
    toast(r.title || "已发到目标群", "ok", r.message || "", 5000);
    loadQuarantine();
    refreshStats();
  } catch (e) {
    toast("发送失败", "err", String((e && e.message) || e), 8000);
  }
}

/* 中转群还有 N 条待确认：一键把它们按批次合并成卡片发出去。
   用户从「只发中转」切到「直发目标群」时，这批内容不该被忘在池子里。 */
async function forwardAllStaged() {
  try {
    const l = await api("/api/action", { method: "POST", body: JSON.stringify({ action: "staged_list_ids" }) });
    const ids = l.ids || [];
    if (!ids.length) return toast("没有待确认的中转内容", "warn", "", 3000);
    if (!window.confirm(`把中转群里这 ${ids.length} 条全部按批次合并成卡片发到目标群？\n\n`
      + `· 用的是中转群已有的那几条消息，不会在中转群重复发送\n`
      + `· 同一批的多条会合成同一张卡`)) return;
    const r = await api("/api/action", {
      method: "POST", body: JSON.stringify({ action: "staged_forward", payload: { ids } }),
    });
    if (r.ok === false) return toast("发送失败", "err", r.error || "", 8000);
    toast(r.title || "已发到目标群", "ok", r.message || "", 5000);
    loadQuarantine();
    refreshStats();
  } catch (e) {
    toast("发送失败", "err", String((e && e.message) || e), 8000);
  }
}

/* ------------------------------------------------------------------ Banner */
function renderBanner() {
  const b = $("banner");
  const cfg = S.cfg;
  const problems = [];
  if (!(cfg.source_groups || []).length) problems.push("还没填<b>源群</b>");
  if (!(cfg.targets || []).length) problems.push("还没填<b>投放目标</b>");
  if (!cfg.staging_group) problems.push("还没填<b>中转群</b>");
  if (cfg.review_group && cfg.review_group === cfg.staging_group) {
    problems.push("<b>审核群</b>和中转群填了同一个号：程序先认中转群，你在里面发的 /发 指令会被忽略");
  }
  // 云端能不能用，只看「视觉语言 API 池」：文本终审和看图兜底都走池子第一家。
  // 以前这里查的是已经删掉的 deepseek_api_key，池子明明配好了也一直报「Key 为空」。
  // S.cfg 是 flatten_values() 出来的扁平表：键就是 "vlm_api.enabled" 这种点号串，
  // 不是嵌套对象。以前这里写 cfg["vlm_api"].enabled，永远拿到 undefined，
  // 于是池子明明开着、面板开关也亮着「开」，横幅还天天喊「总开关是关的」。
  const _poolOn = cfg["vlm_api.enabled"];
  const _rows = (cfg["vlm_api.items"] || []).filter((x) => String(x || "").trim());
  if (!_poolOn) {
    problems.push("<b>「视觉语言 API 池」总开关是关的</b>，只走本地判断（省钱但文案朴素）");
  } else if (!_rows.length) {
    problems.push("<b>「视觉语言 API 池」一行都没填</b>，只走本地判断（省钱但文案朴素）");
  }
  if (!problems.length) { b.classList.add("hide"); return; }
  b.classList.remove("hide");
  b.innerHTML = `⚠️ ${problems.join(" · ")}　→ 左侧配置面板改完点「保存并热更新」即可，不用重启。`;
}

/* ------------------------------------------------------------------ 首次使用清单
   新装面板一打开就是二十多段参数，真正「不填就跑不动」的只有三样。
   用户 2026-12-13 17:58 要的就是这个：第一次先告诉他必须配什么，别让他自己翻。 */
const ONBOARD_KEY = "sc_onboard_v1";

function onboardMissing() {
  const c = S.cfg || {};
  const miss = [];
  const need = (sec, k, why) => miss.push({ sec, k, why, must: true });
  const tip = (sec, k, why) => miss.push({ sec, k, why, must: false });
  if (!(c["source_groups"] || []).length) need("conn", "源群（采集）", "不填就一条也不采");
  if (!(c["targets"] || []).length) need("conn", "投放目标", "不填就发不出去");
  if (!Number(c["staging_group"] || 0)) need("conn", "中转群号", "必填：内容先落这里当预览窗");
  if (!Number(c["review_group"] || 0))
    tip("conn", "审核群号", "不填也能跑，但拦截/隔离的内容没人复核");
  const pool = (c["vlm_api.items"] || []).filter((x) => String(x || "").trim()).length;
  if (!c["vlm_api.enabled"] || !pool)
    tip("model", "云端 API（视觉池 / DeepSeek key）", "不填走纯本地：能跑，但没有第二意见、看图也没有兜底");
  return miss;
}

function gotoSection(id) {
  const sec = document.querySelector(`.section[data-sec="${id}"]`);
  if (!sec) return;
  if (typeof sec._fillFields === "function") sec._fillFields();
  sec.classList.remove("closed");
  try { persistClosed(id, false); } catch (e) { /* 忽略 */ }
  sec.scrollIntoView({ behavior: "smooth", block: "start" });
  const f = sec.querySelector(".field:not(.hide) input, .field:not(.hide) textarea");
  if (f) setTimeout(() => f.focus(), 400);
}

function closeOnboard(remember) {
  const m = $("onboard-modal");
  if (m) m.classList.remove("show");
  if (remember) { try { localStorage.setItem(ONBOARD_KEY, "1"); } catch (e) { /* 忽略 */ } }
}

function showOnboard(miss) {
  let m = $("onboard-modal");
  if (!m) {
    m = el("div", "modal");
    m.id = "onboard-modal";
    m.innerHTML = `<div class="modal-box">
      <div class="modal-head"><h3 id="onboard-title">第一次用，先填这几样</h3>
        <span class="x" id="onboard-x">✕</span></div>
      <div class="modal-body" id="onboard-body"></div>
      <div class="modal-foot">
        <span class="scrollhint" style="flex:1">填完点底部「保存」或右上角「保存并热更新」，不用重启</span>
        <button class="btn ghost" id="onboard-ok">知道了</button>
        <button class="btn primary" id="onboard-go">带我去填</button>
      </div></div>`;
    document.body.appendChild(m);
    $("onboard-x").onclick = () => closeOnboard(true);
    $("onboard-ok").onclick = () => closeOnboard(true);
  }
  const must = miss.filter((x) => x.must);
  const tips = miss.filter((x) => !x.must);
  $("onboard-body").innerHTML =
    (must.length
      ? `<p><b>必须填</b>（不填程序能启动，但采集/投放会空转）：</p><ul>`
        + must.map((x) => `<li><b>${esc(x.k)}</b> — ${esc(x.why)}</li>`).join("") + `</ul>`
      : `<p>必填项都齐了。</p>`)
    + (tips.length
      ? `<p><b>建议填</b>：</p><ul>` + tips.map((x) => `<li><b>${esc(x.k)}</b> — ${esc(x.why)}</li>`).join("") + `</ul>`
      : "")
    + `<p style="color:var(--muted)">顺序建议：协议端地址（连不上时日志会一直写「重连中」）→ 源群/投放目标/中转群 →`
    + ` 云端 key。云端这一段在左栏第二块，填完点「探活」看哪行通。</p>`
    + `<p style="color:var(--muted)">这份清单只弹一次；以后想再看，按「使用说明（项目百科）」或直接看左栏前两段。</p>`;
  const first = (must[0] || tips[0] || {}).sec;
  $("onboard-go").onclick = () => {
    closeOnboard(true);
    if (first) setTimeout(() => gotoSection(first), 200);
  };
  m.classList.add("show");
}

function maybeOnboard(force = false) {
  if (!S.cfg || !Object.keys(S.cfg).length) return;
  let seen = "";
  try { seen = localStorage.getItem(ONBOARD_KEY) || ""; } catch (e) { seen = ""; }
  if (seen === "1" && !force) return;
  const miss = onboardMissing();
  if (!miss.length) {
    try { localStorage.setItem(ONBOARD_KEY, "1"); } catch (e) { /* 忽略 */ }
    // ?onboard=1 是预览用：已经填齐了也弹一次，方便截图/检查文案
    if (force) showOnboard([{ sec: "conn", k: "（必填项都已填好）", why: "下面只是这条提醒的样子", must: true }]);
    return;
  }
  showOnboard(miss);
}

/* ------------------------------------------------------------------ 新用户配置引导（第 5 条）
   顺序：免责声明（上面的弹窗）→ 本向导 4 步：① 基本连接 ② 群号 ③ 云端 API ④ 完成启用。
   三个出口：跳过引导（全用默认值，下次不再弹）/ 用默认配置 / 快速启用（写入已填项 + 连通检查）。
   向导中途点 ✕ 关掉不落任何状态 → 下次打开面板还会再来。 */
const GUIDE_STEPS = ["基本连接", "群号", "云端 API", "完成启用"];
let GUIDE_STATE = null;

function _guideVals() {
  const c = S.cfg || {};
  const items = c["vlm_api.items"] || [];
  let api_url = "", api_model = "", api_key = "";
  const raw = String(items[0] || "");
  if (raw) {
    const ps = raw.split(/[|｜]/).map((x) => x.trim());
    const ui = ps.findIndex((x) => /^https?:\/\//.test(x));
    if (ui >= 0) {
      api_url = ps[ui];
      const rest = ps.slice(ui + 1).filter(Boolean);
      if (rest.length === 1) {
        if (rest[0].length > 40 || /^(sk-|key-)/i.test(rest[0])) api_key = rest[0];
        else api_model = rest[0];
      } else if (rest.length >= 2) {
        api_model = rest[0]; api_key = rest[1];
      }
    }
  }
  const list = (x) => (x || []).map(String).join(", ");
  const tgts = (c.targets || []).map((t) => (t && t.id ? String(t.id) : String(t))).join(", ");
  return {
    admin_qq: c.admin_qq ? String(c.admin_qq) : "",
    snowluma_ws: c.snowluma_ws || "ws://127.0.0.1:3001",
    source_groups: list(c.source_groups),
    targets: tgts,
    staging_group: c.staging_group ? String(c.staging_group) : "",
    review_group: c.review_group ? String(c.review_group) : "",
    api_url, api_model, api_key,
  };
}

async function loadOnboard() {
  try { S.onboard = await api("/api/onboard"); }
  catch (e) { S.onboard = { done: true, failed: true }; }
  return S.onboard;
}

async function refreshCfgQuiet() {
  try {
    const r = await api("/api/config");
    S.cfg = r.config || {}; S.cats = r.categories || {};
    S.savedCfg = JSON.parse(JSON.stringify(S.cfg));
    S.savedCats = JSON.parse(JSON.stringify(S.cats));
    S.dirty = {}; S.catDirty = {};
    renderSectionsKeepScroll();
    if (r.status) { S.status = r.status; renderPills(); }
  } catch (e) { /* 忽略：SSE 的 config 事件还会再同步一次 */ }
}

function closeGuide() {
  const m = $("guide-modal");
  if (m) m.classList.remove("show");
}

function showGuide() {
  let m = $("guide-modal");
  if (!m) {
    m = el("div", "modal");
    m.id = "guide-modal";
    m.innerHTML = `<div class="modal-box">
      <div class="modal-head"><h3 id="guide-title">新用户配置引导</h3><span class="x" id="guide-x">✕</span></div>
      <div class="modal-body" id="guide-body"></div>
      <div class="modal-foot" id="guide-foot"></div></div>`;
    document.body.appendChild(m);
    $("guide-x").onclick = () => closeGuide();
  }
  GUIDE_STATE = { step: 0, vals: _guideVals(), check: null };
  renderGuide();
  m.classList.add("show");
}

function renderGuide() {
  const st = GUIDE_STATE;
  if (!st) return;
  const N = GUIDE_STEPS.length, i = st.step, v = st.vals;
  const body = $("guide-body"), foot = $("guide-foot");
  if (!body || !foot) return;
  $("guide-title").textContent = `新用户配置引导（${i + 1}/${N} · ${GUIDE_STEPS[i]}）`;
  const inp = (k, ph, type = "text") =>
    `<input type="${type}" data-gk="${k}" value="${esc(v[k] || "")}" placeholder="${esc(ph || "")}" autocomplete="off">`;
  if (i === 0) {
    body.innerHTML = `<p>跟着填 <b>4 步</b>，每一步都能跳过；拿不准的留空，用默认值。</p>
      <div class="callout">顺序：<b>免责声明</b>（已确认）→ <b>必要配置</b> → <b>云端 API</b> → <b>完成并启用</b>。</div>
      <div class="callout">先知道后面怎么按自己口味改：左栏 <b>「✦ 定制化内容处理策略」</b>可以按内容语义自定义
        「某一类内容怎么处理」（不转 / 送审 / 只记录 / 降权 / 加权，支持指定目标群）；它和
        <b>「个性化快速配置策略」</b>（一键参数预设）是两回事。第一次跑先不用配，跑一阵有具体需求再来写。</div>
      <div class="guide-f"><label>管理员 QQ（只有这个号能在 QQ 里用 /状态、/急停 等指令）</label>${inp("admin_qq", "例如 123456789（可留空，之后在面板填）")}</div>
      <div class="guide-f"><label>协议端 WS 地址（SnowLuma 的 OneBot v11 正向 WS）</label>${inp("snowluma_ws", "ws://127.0.0.1:3001")}
        <div class="guide-note">端口要和 SnowLuma 的 OneBot 配置里 wsServers[0].port 一致；改这一项需要重启。</div></div>
      <div class="guide-f"><button class="btn ghost sm" id="guide-testws">测试协议端连接</button>
        <span class="guide-note" id="guide-testws-out">测的是当前连接状态；改地址要保存重启后才生效</span></div>`;
  } else if (i === 1) {
    body.innerHTML = `<p>群号用逗号 / 空格 / 换行分隔都行。不确定的留空，之后在「连接与群号」页还能改。</p>
      <div class="guide-f"><label>源群（从这里采集，可多个）</label>${inp("source_groups", "例如 123456, 234567")}</div>
      <div class="guide-f"><label>投放目标群（发到这里，可多个）</label>${inp("targets", "例如 345678")}</div>
      <div class="guide-f"><label>中转群号（必填项：内容先落这里当预览窗）</label>${inp("staging_group", "例如 456789")}</div>
      <div class="guide-f"><label>审核群号（拦截 / 隔离推这里；可留空，建议填）</label>${inp("review_group", "例如 567890")}</div>`;
  } else if (i === 2) {
    body.innerHTML = `<p>云端 API 是<b>必要配置</b>之一：不填也能跑，但只能靠本地模型 / 规则，没有第二意见和云端看图兜底。</p>
      <div class="guide-f"><label>接口地址（填到 /v1 或 /v4 为止，不要带 /chat/completions）</label>${inp("api_url", "https://api.deepseek.com 或 https://open.bigmodel.cn/api/paas/v4")}</div>
      <div class="guide-f"><label>模型名（可留空，探活时会自动挑）</label>${inp("api_model", "例如 deepseek-chat / glm-4v-plus")}</div>
      <div class="guide-f"><label>API Key</label>${inp("api_key", "sk-...", "password")}</div>
      <div class="guide-f"><button class="btn ghost sm" id="guide-testapi">测试云端连接</button>
        <span class="guide-note" id="guide-testapi-out">点了会先保存这一条 API 再探活；也可留空，之后在面板里填</span></div>`;
  } else if (st.check) {
    const ck = st.check;
    const line = (o) => {
      if (!o) return "（未检查）";
      if (o.ok) return `✓ ${esc(o.title || "正常")}${o.message ? "：" + esc(String(o.message).split("\n")[0]) : ""}`;
      return `✗ ${esc(o.error || o.title || "失败")}`;
    };
    const wsOk = ck.ws && ck.ws.ok;
    body.innerHTML = `<p><b>已写入并热更新</b>。连通检查：</p>
      <div class="guide-chk">协议端：${line(ck.ws)}</div>
      <div class="guide-chk">云端 API：${line(ck.api)}</div>
      <p class="guide-note">${wsOk ? "协议端通了，可以开始干活；没通的项可以关掉窗口后去对应页面改完再测。"
        : "协议端没通：先确认 SnowLuma 在跑、端口 / 令牌对，再去「连接与群号」页重连。"}</p>
      <div class="callout">最后一步（可选）：去左栏的 <b>「个性化快速配置策略」</b> 页挑一个一键预设
        （主策略单选 + 副策略多选），几十项参数自动配好、冲突自动拦截，套用后每一项仍可单独微调。</div>
      <div class="callout">用起来后想按内容定制？去左栏 <b>「✦ 定制化内容处理策略」</b>新建策略：
        写清这类内容长什么样（内容描述 / 判定要点）+ 命中后怎么处理（不转 / 送审 / 只记录 / 降权 / 加权），
        AI 按语义判断；可限定只对某些目标群生效，也能在「词库与提示词 → 必拦规则」里把个别规则改成命中只送审核群。
        它不是一键参数预设，和「个性化快速配置策略」可以同时用。</div>`;
  } else {
    body.innerHTML = `<p>核对一下要写入的内容（空着的项保持默认值）：</p>
      <ul class="guide-sum">
        <li>管理员 QQ：${esc(v.admin_qq || "（未填）")}</li>
        <li>协议端：${esc(v.snowluma_ws || "（默认）")}</li>
        <li>源群：${esc(v.source_groups || "（未填）")}</li>
        <li>投放目标：${esc(v.targets || "（未填）")}</li>
        <li>中转群：${esc(v.staging_group || "（未填）")} · 审核群：${esc(v.review_group || "（未填）")}</li>
        <li>云端 API：${v.api_url ? esc(v.api_url) + (v.api_model ? " · " + esc(v.api_model) : "") + (v.api_key ? " · Key 已填" : "") : "（未填）"}</li>
      </ul>
      <div class="callout">「<b>快速启用</b>」= 保存以上内容并立即做一次连通检查；「<b>用默认配置</b>」= 什么都不改、按默认参数开始跑；「<b>跳过引导</b>」= 同上，但标记为跳过（之后面板顶部会提示去补全）。</div>
      <div class="callout">之后想定制：「<b>个性化快速配置策略</b>」（左栏）是一键参数预设；
        「<b>✦ 定制化内容处理策略</b>」（左栏）是按内容语义自定义某类内容怎么处理
        （不转 / 送审 / 只记录 / 降权 / 加权，可指定目标群），两者不是一回事、可同时用。
        不知道从哪改时，先点左栏「定制化内容处理策略」看页头说明。</div>`;
  }
  body.querySelectorAll("[data-gk]").forEach((elx) => {
    elx.oninput = () => { st.vals[elx.dataset.gk] = elx.value; };
  });
  if (i === 0) {
    const b = $("guide-testws");
    if (b) b.onclick = async () => {
      const out = $("guide-testws-out");
      out.textContent = "测试中…";
      try {
        const r = await api("/api/action", { method: "POST", body: JSON.stringify({ action: "test_ws", payload: {} }) });
        out.textContent = r.ok ? `${r.title || "已连接"}${r.message ? "：" + r.message : ""}` : (r.error || "没连上");
      } catch (e) { out.textContent = "测试失败：" + e.message; }
    };
  }
  if (i === 2) {
    const b = $("guide-testapi");
    if (b) b.onclick = async () => {
      const out = $("guide-testapi-out");
      out.textContent = "测试中…";
      try {
        const r = await api("/api/onboard", { method: "POST", body: JSON.stringify({
          action: "test_api", api_url: st.vals.api_url, api_model: st.vals.api_model, api_key: st.vals.api_key }) });
        const ck = (r.check || {}).api || {};
        out.textContent = ck.ok
          ? `${ck.title || "探活完成"}${ck.message ? "：" + String(ck.message).split("\n")[0] : ""}`
          : (ck.error || ck.message || "没通");
      } catch (e) { out.textContent = "测试失败：" + e.message; }
    };
  }
  if (i < N - 1) {
    foot.innerHTML = `<button class="btn ghost sm" id="guide-skip">跳过引导</button>
      <button class="btn ghost sm" id="guide-default">用默认配置</button>
      <span style="flex:1"></span>
      ${i > 0 ? `<button class="btn ghost" id="guide-prev">← 上一步</button>` : ""}
      <button class="btn primary" id="guide-next">下一步 →</button>`;
  } else if (!st.check) {
    foot.innerHTML = `<button class="btn ghost sm" id="guide-skip">跳过引导</button>
      <button class="btn ghost sm" id="guide-default">用默认配置</button>
      <span style="flex:1"></span>
      <button class="btn ghost" id="guide-prev">← 上一步</button>
      <button class="btn primary" id="guide-finish">快速启用</button>`;
  } else {
    foot.innerHTML = `<button class="btn ghost" id="guide-strategy">去挑个性化快速配置策略 →</button>
      <span style="flex:1"></span><button class="btn primary" id="guide-done">完成</button>`;
  }
  const on = (id, fn) => { const b = $(id); if (b) b.onclick = fn; };
  on("guide-next", () => { st.step = Math.min(N - 1, st.step + 1); renderGuide(); });
  on("guide-prev", () => { st.step = Math.max(0, st.step - 1); renderGuide(); });
  on("guide-skip", () => guideSubmit("skip"));
  on("guide-default", () => guideSubmit("defaults"));
  on("guide-finish", () => guideSubmit("finish"));
  on("guide-strategy", () => { closeGuide(); switchTabTo("strategy"); });
  on("guide-done", () => { closeGuide(); });
}

async function guideSubmit(action) {
  const st = GUIDE_STATE;
  if (!st) return;
  try {
    const r = await api("/api/onboard", { method: "POST",
      body: JSON.stringify(Object.assign({ action }, st.vals)) });
    if (action === "finish") {
      st.check = r.check || {};
      st.step = GUIDE_STEPS.length - 1;
      renderGuide();
      await refreshCfgQuiet();
      if (r.notes && r.notes.length) toast("已按引导写入配置", "ok", r.notes.join(" · "), 5000);
    } else {
      closeGuide();
      await loadOnboard();
      await refreshCfgQuiet();
      toast(action === "skip" ? "已跳过引导，按默认配置运行" : "已按默认配置开始", "ok",
        "想省事可以去左栏「个性化快速配置策略」一键套预设；之后可随时点顶栏「配置引导」回来补全", 6000);
    }
  } catch (e) { toast("提交失败", "err", e.message); }
}

/* ------------------------------------------------------------------ 免责声明 */
function showDisclaimer(force) {
  const box = $("modal-body");
  if (_usageCleanup) { _usageCleanup(); _usageCleanup = null; }
  const _dlg = $("modal").querySelector(".modal-box");
  if (_dlg) _dlg.classList.remove("usage-mode");
  box.innerHTML = mdRender(S.disclaimer);
  $("modal").classList.add("show");
  $("modal-head-title").textContent = "使用须知与免责声明";
  // 使用说明可能把底部那套「同意」藏起来了，这里复原
  $("agree-row").style.display = "";
  $("btn-agree").style.display = "";
  $("agree").checked = false;
  $("btn-agree").disabled = true;
  $("scrollhint").style.display = "";
  const check = () => {
    const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 24;
    const ok = atBottom || box.scrollHeight <= box.clientHeight + 4;
    $("scrollhint").style.display = ok ? "none" : "";
    $("btn-agree").disabled = !(ok && $("agree").checked);
  };
  box.onscroll = check;
  $("agree").onchange = check;
  setTimeout(check, 60);
  $("btn-agree").onclick = async () => {
    try {
      const r = await api("/api/disclaimer", { method: "POST", body: JSON.stringify({ accepted: true }) });
      if (r.status) { S.status = r.status; renderPills(); }
      $("modal").classList.remove("show");
      toast("已确认，开始使用", "ok", "记得先填源群、目标群和 API Key");
      // 免责声明挡在前面时，token 提醒要等它关掉再弹，否则两个弹窗叠一起。
      maybeWarnCloudOnly();
      // 第 5 条：声明确认完 → 引导没做过就弹 4 步配置向导，做过才退回缺项小提醒
      setTimeout(async () => {
        await loadOnboard();
        if (S.onboard && !S.onboard.done) showGuide();
        else maybeOnboard();
      }, 700);
    } catch (e) { toast("记录失败", "err", e.message); }
  };
  $("modal-x").onclick = () => {
    if (S.needAgree) toast("需要先确认声明才能继续", "warn", "这是为了保护你自己", 4000);
    else $("modal").classList.remove("show");
  };
}

/* ------------------------------------------------------------------ 使用说明（项目百科）
   复用免责声明那个弹窗，但去掉「我已同意」的卡口：
   使用说明是给你查的参考，不是一份要签字的东西。
   改成「左侧分级目录 + 搜索，右侧正文」，方便当工具书查：点目录跳转、搜标题/正文过滤目录、滚动高亮当前章节。 */
let _usageEl = null, _usageMd = "", _usageApi = null, _usageCleanup = null;
async function showUsage() {
  const box = $("modal-body");
  const dlg = $("modal").querySelector(".modal-box");
  dlg.classList.add("usage-mode");
  $("modal-head-title").textContent = "使用说明（项目百科）";
  $("modal").classList.add("show");
  // 底部那套「同意才能用」在这个场景下没有意义，藏起来
  $("agree-row").style.display = "none";
  $("scrollhint").style.display = "none";
  $("btn-agree").style.display = "none";
  $("modal-x").onclick = () => {
    $("modal").classList.remove("show");
    dlg.classList.remove("usage-mode");
    // 复原成免责声明的样子，下次打开声明还是原来的流程
    $("agree-row").style.display = "";
    $("btn-agree").style.display = "";
    $("modal-head-title").textContent = "使用须知与免责声明";
  };
  // 需求 14：157KB 使用说明第一次构建完整 DOM 后缓存；再次打开直接搬回来（秒开），
  // 不重复解析 Markdown、不重复绑事件。
  if (_usageEl && _usageApi) {
    if (box.firstChild !== _usageEl) { box.innerHTML = ""; box.appendChild(_usageEl); }
    _usageApi.relayout();
    return;
  }
  box.innerHTML = `<div class="callout" style="margin:16px 20px">正在读取使用说明…</div>`;
  try {
    const r = await api("/api/docs?name=usage");
    const md = r.text || "";
    // 先让「正在读取」的弹窗画出来，再构建 157KB 使用说明的 DOM（2026-12-23 卡顿优化）
    await new Promise((res) => setTimeout(res, 20));
    if (!_usageEl || _usageMd !== md) { _usageMd = md; _buildUsage(md); }
    box.innerHTML = "";
    box.appendChild(_usageEl);
    _usageApi.relayout();
  } catch (e) {
    box.innerHTML = `<div class="callout" style="margin:16px 20px">读取失败：${esc(e.message)}<br>`
      + `本目录下应该有个「使用说明.md」文件。</div>`;
  }
}

/* 使用说明弹窗内部：左目录 + 搜索，右正文（构建一次，之后复用） */
function _buildUsage(md) {
  const el = document.createElement("div");
  el.className = "usage-wrap";
  const nav = document.createElement("aside"); nav.className = "usage-nav";
  const inp = document.createElement("input");
  inp.className = "usage-search"; inp.type = "search"; inp.id = "usage-search";
  inp.placeholder = "搜索标题或正文…";
  inp.title = "搜索使用说明：章节标题 / 正文关键词";
  inp.autocomplete = "off";
  const toc = document.createElement("div"); toc.className = "usage-toc"; toc.id = "usage-toc";
  const srow = document.createElement("div"); srow.className = "usage-srow";
  srow.appendChild(inp);
  const unav = smNavEl();
  srow.appendChild(unav.root);
  nav.appendChild(srow); nav.appendChild(toc);
  const uNav = makeSmNav({ root: unav.root, cnt: unav.cnt, prev: unav.prev, next: unav.next });
  smBindKeys(inp, uNav);
  const doc = document.createElement("div"); doc.className = "usage-doc"; doc.id = "usage-doc";
  doc.innerHTML = mdRender(md);
  el.appendChild(nav); el.appendChild(doc);

  const heads = Array.from(doc.querySelectorAll("h1, h2, h3"));
  heads.forEach((h, i) => { h.id = `usage-h-${i}`; });
  // 每个标题到下一个标题之间的正文，供搜索用；top 缓存起来，滚动高亮不再逐帧读 offsetTop（强制回流）
  const items = [];
  for (let i = 0; i < heads.length; i++) {
    const h = heads[i];
    if (h.tagName === "H1") continue;               // 文档大标题不进目录
    const parts = [h.textContent || ""];
    let n = h.nextElementSibling;
    while (n && !/^H[123]$/.test(n.tagName)) { parts.push(n.textContent || ""); n = n.nextElementSibling; }
    items.push({ el: h, lv: h.tagName === "H2" ? 1 : 2, title: h.textContent || "",
                 text: parts.join(" ").toLowerCase(), top: 0 });
  }
  let cur = -1;
  const renderToc = (list, q) => {
    toc.innerHTML = list.map(([i, it]) => {
      let label = esc(it.title);
      if (q) {
        const low = it.title.toLowerCase(), at = low.indexOf(q);
        if (at >= 0) label = esc(it.title.slice(0, at)) + "<mark>"
          + esc(it.title.slice(at, at + q.length)) + "</mark>" + esc(it.title.slice(at + q.length));
      }
      return `<button type="button" class="usage-toc-item lv${it.lv}" data-i="${i}">${label}</button>`;
    }).join("") || `<div class="usage-toc-empty">没搜到「${esc(q || "")}」<br>换个短一点的词试试</div>`;
    cur = -1;
  };
  const allList = items.map((it, i) => [i, it]);
  renderToc(allList, "");
  let firstHit = -1;
  let sTimer = 0;
  inp.oninput = () => {
    clearTimeout(sTimer);
    sTimer = setTimeout(() => {
      const q = inp.value.trim().toLowerCase();
      firstHit = -1;
      smClear(doc);
      if (!q) { renderToc(allList, ""); uNav.clear(); return; }
      const hits = [];
      items.forEach((it, i) => {
        if (it.text.indexOf(q) >= 0) { if (firstHit < 0) firstHit = i; hits.push([i, it]); }
      });
      renderToc(hits, q);
      // 正文里所有命中片段都标黄，并接到同一条上一条/下一条导航（2026-12-23 统一搜索）
      const marks = smMark(doc, q);
      uNav.set(marks, true);
    }, 140);
  };
  const markActive = (i) => {
    if (i === cur) return;
    cur = i;
    const prev = toc.querySelector(".usage-toc-item.active");
    if (prev) prev.classList.remove("active");
    const b = toc.querySelector(`.usage-toc-item[data-i="${i}"]`);
    if (b) b.classList.add("active");
  };
  const jump = (i) => {
    const it = items[i]; if (!it) return;
    doc.scrollTo({ top: Math.max(0, it.top - 8), behavior: "smooth" });
    markActive(i);
  };
  toc.onclick = (e) => { const b = e.target.closest(".usage-toc-item"); if (b) jump(Number(b.dataset.i)); };
  // 回车 / Shift+回车的上下条跳转由 smBindKeys(inp, uNav) 统一处理（2026-12-23）
  // 滚动高亮：用缓存的 top 做二分，只动上一个/当前按钮两个 class，不在滚动帧里触发回流
  let raf = 0;
  const onScroll = () => {
    if (raf) return;
    raf = requestAnimationFrame(() => {
      raf = 0;
      const top = doc.scrollTop + 40;
      let lo = 0, hi = items.length - 1, hit = 0;
      while (lo <= hi) {
        const mid = (lo + hi) >> 1;
        if (items[mid].top <= top) { hit = mid; lo = mid + 1; } else hi = mid - 1;
      }
      if (items.length) markActive(hit);
    });
  };
  doc.addEventListener("scroll", onScroll, { passive: true });
  const relayout = () => {
    // 一次性读 offsetTop（只在打开/尺寸变化时做一次）
    items.forEach((it) => { it.top = it.el.offsetTop; });
    cur = -1;
  };
  _usageEl = el;
  _usageApi = { relayout };
  setTimeout(() => { if (items.length) markActive(0); }, 50);
}

function mdRender(md) {
  const lines = String(md || "").split(/\r?\n/);
  let html = "", inList = false, inOl = false;
  const inline = (s) => esc(s)
    .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\[([^\]]+)\]\(([^)]+)\)/g, '<a href="$2" target="_blank" rel="noreferrer">$1</a>');
  for (const raw of lines) {
    const l = raw.trimEnd();
    if (/^#{1,6}\s/.test(l)) { closeLists(); html += `<h${Math.min(3, l.match(/^#+/)[0].length)}>${inline(l.replace(/^#+\s*/, ""))}</h${Math.min(3, l.match(/^#+/)[0].length)}>`; continue; }
    if (/^---+$/.test(l)) { closeLists(); html += "<hr>"; continue; }
    if (/^[-*]\s+/.test(l)) {
      if (inOl) { html += "</ol>"; inOl = false; }
      if (!inList) { html += "<ul>"; inList = true; }
      html += `<li>${inline(l.replace(/^[-*]\s+/, ""))}</li>`;
      continue;
    }
    if (/^\d+\.\s+/.test(l)) {
      if (inList) { html += "</ul>"; inList = false; }
      if (!inOl) { html += "<ol>"; inOl = true; }
      html += `<li>${inline(l.replace(/^\d+\.\s+/, ""))}</li>`;
      continue;
    }
    if (!l.trim()) { closeLists(); continue; }
    closeLists();
    html += `<p>${inline(l)}</p>`;
  }
  closeLists();
  function closeLists() {
    if (inList) { html += "</ul>"; inList = false; }
    if (inOl) { html += "</ol>"; inOl = false; }
  }
  return html;
}

/* ------------------------------------------------------------------ 个性化快速配置策略（策略预设）
   只是一组参数预设包：套用后写进当前草稿（S.cfg / S.cats），仍然走底部「保存」热更新，
   之后左栏每一项都能照常单独改。主策略单选、副策略多选，冲突项实时拦截并给出解决出口；
   套用前弹沙盘（资源/Token/审核群/合规 + 逐项旧值→新值，敏感项红字二次确认）；
   套用后若手动改出与策略冲突的项，在左栏字段旁和本页顶部同时列出，可恢复策略值或确认保留手改。 */
const STRAT_KEY = "shicurator.strategy.v2";

function stratAll() {
  return [...((S.strat && S.strat.main) || []), ...((S.strat && S.strat.subs) || [])];
}
function stratById(id) {
  return stratAll().find((x) => x.id === id) || null;
}
function stratName(id) {
  const s = stratById(id);
  return s ? s.name : id;
}
function stratConflictBetween(a, b) {
  const A = stratById(a), B = stratById(b);
  if (!A || !B) return "";
  return (A.conflicts && A.conflicts[b]) || (B.conflicts && B.conflicts[a]) || "";
}

function stratBoot() {
  if (!S.strat) return;
  let raw = null;
  try { raw = JSON.parse(localStorage.getItem(STRAT_KEY) || "null"); } catch (e) { raw = null; }
  const okMain = (id) => { const s = stratById(id); return !!s && s.kind === "main"; };
  const okSub = (id) => { const s = stratById(id); return !!s && s.kind === "sub"; };
  const st = { pick: null, applied: null, ack: {} };
  if (raw && typeof raw === "object") {
    if (raw.pick && okMain(raw.pick.main)) {
      st.pick = { main: raw.pick.main, subs: (raw.pick.subs || []).filter(okSub) };
    }
    if (raw.applied && okMain(raw.applied.main)) {
      st.applied = {
        main: raw.applied.main,
        subs: (raw.applied.subs || []).filter(okSub),
        values: raw.applied.values || {},
        cats: raw.applied.cats || {},
        at: raw.applied.at || 0,
      };
    }
    if (raw.ack && typeof raw.ack === "object") st.ack = raw.ack;
  }
  const def = (S.strat && S.strat.default) || {};
  if (!st.pick) {
    st.pick = st.applied
      ? { main: st.applied.main, subs: [...st.applied.subs] }
      : { main: def.main || "", subs: [...(def.subs || [])] };
  }
  S.stratState = st;
  S.stratPick = { main: st.pick.main, subs: [...(st.pick.subs || [])] };
}

function stratGetPick() {
  if (!S.stratPick) S.stratPick = { main: "", subs: [] };
  if (!Array.isArray(S.stratPick.subs)) S.stratPick.subs = [];
  return S.stratPick;
}

function stratSaveState() {
  const st = S.stratState;
  if (!st) return;
  const p = stratGetPick();
  st.pick = { main: p.main || "", subs: [...(p.subs || [])] };
  try { localStorage.setItem(STRAT_KEY, JSON.stringify(st)); } catch (e) {}
}

function stratResolve(pick) {
  const out = { values: {}, cats: {} };
  const order = [];
  const main = stratById(pick.main);
  if (main && main.kind === "main") order.push(main);
  ((S.strat && S.strat.subs) || []).forEach((s) => {
    if ((pick.subs || []).includes(s.id)) order.push(s);
  });
  order.forEach((st) => {
    Object.entries(st.values || {}).forEach(([k, v]) => { out.values[k] = JSON.parse(JSON.stringify(v)); });
    Object.entries(st.cats || {}).forEach(([cat, rule]) => {
      out.cats[cat] = Object.assign({}, out.cats[cat] || {}, JSON.parse(JSON.stringify(rule)));
    });
  });
  return out;
}

function _schemaFieldMap() {
  const map = {};
  ((S.schema && S.schema.sections) || []).forEach((sec) => {
    (sec.fields || []).forEach((f) => { map[f.path] = f; });
  });
  return map;
}

/* 套用后：逐项算出「被手动改过」的项，并区分普通偏离 vs 与策略承诺冲突（风险字段 / 守卫命中且未确认保留） */
function stratComputeDeviations() {
  const st = S.stratState || {};
  const app = st.applied;
  const res = { items: [], conflicts: [], confMap: {}, applied: app, confActive: 0, confAcked: 0 };
  if (!app) return res;
  const fields = _schemaFieldMap();
  const ack = st.ack || {};
  const guards = [];
  [app.main, ...(app.subs || [])].map(stratById).filter(Boolean).forEach((s) => {
    (s.guards || []).forEach((g) => guards.push(Object.assign({ sid: s.id }, g)));
  });
  const classify = (item) => {
    const curKey = JSON.stringify(item.cur);
    if (ack[item.key] === curKey) { item.acked = true; return; }
    const guard = guards.find((g) => g.path === item.path
      && (g.bad || []).some((b) => JSON.stringify(b) === curKey));
    if (guard) { item.conflict = true; item.why = guard.why; item.guardSid = guard.sid; }
    else if (item.risk) { item.conflict = true; item.why = item.why || item.risk; }
  };
  Object.entries(app.values || {}).forEach(([path, target]) => {
    const cur = S.cfg[path];
    if (JSON.stringify(cur) === JSON.stringify(target)) return;
    const f = fields[path] || {};
    const item = {
      kind: "field", path, key: "cfg:" + path, label: f.label || path,
      cur, target, risk: f.risk || "", unit: unitOf(path),
    };
    classify(item);
    res.items.push(item);
  });
  Object.entries(app.cats || {}).forEach(([cat, rule]) => {
    Object.entries(rule || {}).forEach(([k, target]) => {
      const cur = (S.cats[cat] || {})[k];
      if (JSON.stringify(cur) === JSON.stringify(target)) return;
      const item = {
        kind: "cat", cat, field: k, key: "cat:" + cat + ":" + k,
        label: "分类·" + cat + "·" + (k === "weight" ? "权重" : k === "min_score" ? "门槛" : k),
        cur, target, risk: "", unit: "",
      };
      classify(item);
      res.items.push(item);
    });
  });
  res.items.sort((a, b) => Number(!!b.conflict) - Number(!!a.conflict));
  res.conflicts = res.items.filter((x) => x.conflict);
  res.items.forEach((x) => {
    if (x.kind === "field" && x.conflict) res.confMap[x.path] = x;
    if (x.conflict) { if (x.acked) res.confAcked += 1; else res.confActive += 1; }
  });
  return res;
}

function stratPaintFieldConflicts() {
  const conf = S.stratConf || {};
  document.querySelectorAll(".field[data-path]").forEach((row) => {
    const p = row.dataset.path;
    const c = conf[p];
    const old = row.querySelector(".strat-tag");
    if (!c || row.classList.contains("hide")) {
      row.classList.remove("strat-conflict");
      if (old) old.remove();
      return;
    }
    row.classList.add("strat-conflict");
    if (!old) {
      const tag = el("button", "strat-tag", "⚠ 策略冲突");
      tag.type = "button";
      tag.onclick = (e) => { e.preventDefault(); e.stopPropagation(); switchTabTo("strategy"); };
      const top = row.querySelector(".field-top") || row;
      top.appendChild(tag);
    }
    const tag = row.querySelector(".strat-tag");
    if (tag) tag.title = c.why || "与已套用的个性化快速配置策略冲突，点击回策略页处理";
  });
}

function refreshStrategyConflicts() {
  if (!S.schema || !S.strat) return;
  try {
    const d = stratComputeDeviations();
    S.stratDev = d.items;
    S.stratConf = d.confMap || {};
    stratPaintFieldConflicts();
    const box = $("strat-conflict-box");
    if (box) renderStratStatusPanel(box);
  } catch (e) { /* 不影响主流程 */ }
}

function _stratSetCfg(path, val) {
  S.cfg[path] = val;
  if (JSON.stringify(val) === JSON.stringify((S.savedCfg || {})[path])) delete S.dirty[path];
  else S.dirty[path] = val;
}
/* 2026-12-29：词库 / 必拦规则不再各卡单独「保存」——
   一律写进配置草稿（S.dirty），和左栏参数一起由底部「保存」/ 右上「保存并热更新」统一落盘。 */
function _draftSet(path, val) {
  S.cfg[path] = val;
  if (JSON.stringify(val) === JSON.stringify((S.savedCfg || {})[path])) delete S.dirty[path];
  else S.dirty[path] = val;
  try { syncSaveBar(); } catch (e) {}
  try { refreshStrategyConflicts(); } catch (e) {}
}
function _lexDraft(kind, words, extra) {
  const parts = ((LEX.status || {})[kind] || {}).parts || {};
  const builtin = [...(parts.builtin || []), ...(parts.dropped || [])];
  const bset = new Set(builtin);
  const seen = new Set(); const clean = [];
  (words || []).forEach((w0) => {
    const w = String(w0 || "").trim();
    if (w && !seen.has(w)) { seen.add(w); clean.push(w); }
  });
  _draftSet(`lex.${kind}_words`, clean.filter((w) => !bset.has(w)));
  _draftSet(`lex.${kind}_drop`, builtin.filter((w) => !seen.has(w)));
  _draftSet(`lex.${kind}_no_builtin`, false);
  if (extra !== undefined) _draftSet(`lex.${kind}_extra`, String(extra || ""));
}
function _hardDraft(code, words, on, ruleBuiltin) {
  const get = (p, d) => {
    const v = Object.prototype.hasOwnProperty.call(S.cfg || {}, p) ? S.cfg[p] : (S.savedCfg || {})[p];
    return v === undefined ? d : JSON.parse(JSON.stringify(v));
  };
  const mapOf = (arr) => {
    const m = {};
    (arr || []).forEach((x) => {
      const i = String(x).indexOf(":");
      if (i > 0) { const c = String(x).slice(0, i), w = String(x).slice(i + 1); if (w) (m[c] = m[c] || []).push(w); }
    });
    return m;
  };
  const flat = (m) => Object.keys(m).flatMap((c) => (m[c] || []).filter(Boolean).map((w) => c + ":" + w));
  const addM = mapOf(get("sensitive.hard_words_extra", []));
  const dropM = mapOf(get("sensitive.hard_words_drop", []));
  const builtin = ruleBuiltin || [];
  const seen = new Set(); const clean = [];
  (words || []).forEach((w0) => {
    const w = String(w0 || "").trim();
    if (w && !seen.has(w)) { seen.add(w); clean.push(w); }
  });
  if (code !== "political_negative") {
    const bset = new Set(builtin);
    addM[code] = clean.filter((w) => !bset.has(w));
    dropM[code] = builtin.filter((w) => !seen.has(w));
  }
  const codes = ((LEX.hard || {}).rules || []).map((r) => r.code);
  let blk = (get("sensitive.hard_block_codes", codes.slice()) || []).filter((c) => c !== code);
  if (on) blk.push(code);
  blk = codes.filter((c) => blk.includes(c));
  const off = (get("sensitive.hard_rule_off", []) || []).filter((c) => c !== code);
  _draftSet("sensitive.hard_words_extra", flat(addM));
  _draftSet("sensitive.hard_words_drop", flat(dropM));
  _draftSet("sensitive.hard_block_codes", blk);
  _draftSet("sensitive.hard_rule_off", off);
}
function _stratSetCat(cat, field, val) {
  S.cats[cat] = Object.assign({}, S.cats[cat] || {});
  S.cats[cat][field] = val;
  const sc = (S.savedCats || {})[cat] || {};
  const now = S.cats[cat] || {};
  const same = ["enabled", "weight", "min_score", "desc", "rule"].every(
    (k) => JSON.stringify(now[k]) === JSON.stringify(sc[k]));
  if (same) delete S.catDirty[cat]; else S.catDirty[cat] = S.cats[cat];
}

function stratAfterDraftChange() {
  renderSectionsKeepScroll();
  if (typeof renderTokenPage === "function" && $("token-page")) { try { renderTokenPage(); } catch (e) {} try { if (typeof renderAuditPage === "function") renderAuditPage(); } catch (e) {} }
  refreshStrategyConflicts();
}

async function stratRestoreItem(it) {
  const fields = _schemaFieldMap();
  if (it.kind === "field") {
    const f = fields[it.path];
    if (f && f.risk) {
      const key = "strat:restore:" + it.path + ":" + JSON.stringify(it.target);
      const res = await _askRiskOne(key, f.label || it.path,
        _showVal(it.cur) + " → " + _showVal(it.target), f.risk, "以后恢复这类项不再提示");
      if (!res.ok) return;
    }
    _stratSetCfg(it.path, JSON.parse(JSON.stringify(it.target)));
  } else {
    _stratSetCat(it.cat, it.field, JSON.parse(JSON.stringify(it.target)));
  }
  if (S.stratState && S.stratState.ack) { delete S.stratState.ack[it.key]; stratSaveState(); }
  stratAfterDraftChange();
  toast("已恢复策略值", "ok", it.label + " → " + _showVal(it.target), 2800);
}

async function stratKeepManual(it) {
  const fields = _schemaFieldMap();
  const f = it.kind === "field" ? fields[it.path] : null;
  const risk = (f && f.risk) ? f.risk : (it.why || "这项改动偏离了所选策略的承诺，可能改变原有风险档位。");
  const res = await showRiskModal([{
    key: "strat:keep:" + it.key + ":" + JSON.stringify(it.cur),
    label: it.label,
    change: _showVal(it.target) + " → " + _showVal(it.cur),
    risk: risk + "（保留手改意味着这一项以你为准，不再按策略值约束；转发前请再确认一次。）",
    ackText: "我已了解，保留这次手改",
  }]);
  if (!res.ok) return;
  if (res.ack.length) {
    const set = _riskAckSet();
    res.ack.forEach((k) => set.add(k));
    _riskAckSave(set);
  }
  if (!S.stratState) S.stratState = { pick: null, applied: null, ack: {} };
  if (!S.stratState.ack) S.stratState.ack = {};
  S.stratState.ack[it.key] = JSON.stringify(it.cur);
  stratSaveState();
  refreshStrategyConflicts();
  toast("已保留手改", "warn", it.label + " 不再按策略值约束", 3400);
}

async function stratRealignAll() {
  const app = (S.stratState || {}).applied;
  if (!app) return;
  const d = S.stratDev || [];
  if (!d.length) { toast("已经对齐，没有需要恢复的项", "ok", "", 2400); return; }
  const fields = _schemaFieldMap();
  const risky = d.filter((it) => it.kind === "field" && fields[it.path] && fields[it.path].risk);
  if (risky.length) {
    const items = risky.map((it) => {
      const f = fields[it.path];
      return {
        key: "strat:realign:" + it.path + ":" + JSON.stringify(it.target),
        label: f.label || it.path,
        change: _showVal(it.cur) + " → " + _showVal(it.target),
        risk: f.risk,
        ackText: "以后这类对齐不再提示",
      };
    });
    const res = await showRiskModal(items);
    if (!res.ok) return;
    if (res.ack.length) {
      const set = _riskAckSet();
      res.ack.forEach((k) => set.add(k));
      _riskAckSave(set);
    }
  }
  d.forEach((it) => {
    if (it.kind === "field") _stratSetCfg(it.path, JSON.parse(JSON.stringify(it.target)));
    else _stratSetCat(it.cat, it.field, JSON.parse(JSON.stringify(it.target)));
  });
  if (S.stratState.ack) S.stratState.ack = {};
  stratSaveState();
  stratAfterDraftChange();
  toast(`已重新对齐 ${d.length} 项`, "ok", "已恢复成所选策略的值", 3400);
}

function stratUnbind() {
  if (!confirm("解除策略绑定？\n\n只是不再跟踪「与策略不一致」的冲突，当前参数保持原样，不会自动改回任何值。")) return;
  if (S.stratState) { S.stratState.applied = null; S.stratState.ack = {}; stratSaveState(); }
  S.stratDev = []; S.stratConf = {};
  stratPaintFieldConflicts();
  renderStrategyPage();
  toast("已解除策略绑定", "ok", "当前参数原样保留，可以当纯手调配置继续用", 3800);
}

function stratDialog(opts) {
  return new Promise((resolve) => {
    const mask = el("div", "strat-dlg-mask");
    const box = el("div", "strat-dlg");
    const hd = el("div", "strat-dlg-head");
    hd.innerHTML = `<h3>${esc(opts.title || "策略冲突")}</h3><span class="x">✕</span>`;
    box.appendChild(hd);
    box.appendChild(el("div", "strat-dlg-body", opts.html || ""));
    const foot = el("div", "strat-dlg-foot");
    (opts.options || []).forEach((op) => {
      const b = el("button", "btn " + (op.primary ? "primary" : "ghost"), esc(op.label));
      if (op.desc) b.title = op.desc;
      b.onclick = () => { mask.remove(); resolve(op.value); };
      foot.appendChild(b);
    });
    box.appendChild(foot);
    mask.appendChild(box);
    const close = () => { mask.remove(); resolve(opts.cancelValue); };
    mask.onclick = (e) => { if (e.target === mask) close(); };
    hd.querySelector(".x").onclick = close;
    document.body.appendChild(mask);
  });
}

async function stratPickMain(id) {
  const p = stratGetPick();
  const st = stratById(id);
  if (!st || st.kind !== "main") return;
  if (p.main === id) return;
  const badSubs = (p.subs || []).filter((sid) => stratConflictBetween(id, sid));
  if (badSubs.length) {
    const lis = badSubs.map((sid) =>
      `<li><b>「${esc(stratName(sid))}」</b>：${esc(stratConflictBetween(id, sid))}</li>`).join("");
    const v = await stratDialog({
      title: "主策略与已选副策略冲突",
      html: `<p>你选的副策略和主策略「${esc(st.name)}」合不来，不能同时留着：</p>
        <ul class="strat-dlg-list">${lis}</ul>
        <p class="hint">怎么解决：可以换主策略，自动去掉和它冲突的副策略（不冲突的副策略保留）；也可以取消，继续用现在的主策略。</p>`,
      options: [
        { label: "取消", value: false, desc: "保持原来的主策略和副策略" },
        { label: "换主策略，去掉冲突副策略", value: true, primary: true,
          desc: "主「" + st.name + "」生效，取消 " + badSubs.map(stratName).join("、") },
      ],
      cancelValue: false,
    });
    if (!v) return;
    p.subs = p.subs.filter((sid) => !badSubs.includes(sid));
  }
  p.main = id;
  stratSaveState();
  renderStrategyPage();
}

async function stratPickSub(id) {
  const p = stratGetPick();
  const st = stratById(id);
  if (!st || st.kind !== "sub") return;
  if (p.subs.includes(id)) {
    p.subs = p.subs.filter((x) => x !== id);
    stratSaveState();
    renderStrategyPage();
    return;
  }
  const con = [];
  if (p.main && stratConflictBetween(p.main, id)) {
    con.push({ id: p.main, main: true, why: stratConflictBetween(p.main, id) });
  }
  p.subs.forEach((sid) => {
    const w = stratConflictBetween(sid, id);
    if (w) con.push({ id: sid, main: false, why: w });
  });
  if (!con.length) {
    p.subs.push(id);
    stratSaveState();
    renderStrategyPage();
    return;
  }
  const lis = con.map((c) =>
    `<li><b>${c.main ? "主" : "副"}「${esc(stratName(c.id))}」</b>：${esc(c.why)}</li>`).join("");
  let html = `<p>「${esc(st.name)}」和已经选中的这些项互斥，不能一起用：</p>
    <ul class="strat-dlg-list">${lis}</ul>`;
  const options = [{ label: "取消", value: "cancel", desc: "保持现在的选择" }];
  const hasMain = con.some((c) => c.main);
  if (hasMain) {
    const remainSubs = p.subs.filter((sid) => !con.some((c) => !c.main && c.id === sid));
    const cand = ((S.strat && S.strat.main) || []).find((m) =>
      m.id !== p.main && !stratConflictBetween(m.id, id)
      && remainSubs.every((sid) => !stratConflictBetween(m.id, sid)));
    if (cand) {
      html += `<p class="hint">怎么解决：把主策略换成「${esc(cand.name)}」，去掉和它冲突的旧项，再把「${esc(st.name)}」加进来；不冲突的副策略保留。</p>`;
      options.push({
        label: `改主策略为「${cand.name}」并选它`, value: "switch", primary: true,
        desc: "会取消：主「" + stratName(p.main) + "」及冲突副策略",
        _swap: { main: cand.id, dropSubs: con.filter((c) => !c.main).map((c) => c.id) },
      });
    }
  } else {
    html += `<p class="hint">怎么解决：取消与它冲突的副策略，改选「${esc(st.name)}」；其他副策略不动。</p>`;
    options.push({ label: "取消冲突副策略并改选它", value: "swap", primary: true, desc: "取消 " + con.map((c) => stratName(c.id)).join("、") });
  }
  const v = await stratDialog({ title: "副策略冲突", html, options, cancelValue: "cancel" });
  if (!v || v === "cancel") return;
  if (v === "switch") {
    const opt = options.find((o) => o.value === "switch");
    if (opt && opt._swap) {
      p.main = opt._swap.main;
      p.subs = p.subs.filter((sid) => !opt._swap.dropSubs.includes(sid)
        && !stratConflictBetween(p.main, sid));
    }
  } else {
    p.subs = p.subs.filter((sid) => !stratConflictBetween(sid, id));
  }
  if (!p.subs.includes(id)) p.subs.push(id);
  stratSaveState();
  renderStrategyPage();
}

function stratCard(st, selected, pick) {
  const kindMain = st.kind === "main";
  const card = el("div", "strat-card " + (kindMain ? "main" : "sub") + (selected ? " on" : ""));
  const conflicts = [];
  if (kindMain) {
    (pick.subs || []).forEach((sid) => {
      const w = stratConflictBetween(st.id, sid);
      if (w) conflicts.push({ id: sid, why: w });
    });
  } else {
    if (pick.main && stratConflictBetween(pick.main, st.id)) {
      conflicts.push({ id: pick.main, main: true, why: stratConflictBetween(pick.main, st.id) });
    }
    (pick.subs || []).forEach((sid) => {
      if (sid === st.id) return;
      const w = stratConflictBetween(sid, st.id);
      if (w) conflicts.push({ id: sid, why: w });
    });
  }
  if (conflicts.length && !selected) card.classList.add("blocked");

  const top = el("div", "strat-card-top");
  top.innerHTML = `<span class="strat-mark">${kindMain ? (selected ? "◉" : "○") : (selected ? "☑" : "☐")}</span>
    <b class="strat-name">「${esc(st.name)}」</b>
    ${st.badge ? `<span class="strat-badge">${esc(st.badge)}</span>` : ""}
    ${selected ? `<span class="strat-on-tag">已选</span>` : ""}`;
  card.appendChild(top);
  card.appendChild(el("div", "strat-slogan", esc(st.slogan)));
  card.appendChild(el("div", "strat-detail", esc(st.detail)));
  const suits = el("div", "strat-suits");
  suits.innerHTML = `<b>适用</b><span>${esc(st.suits)}</span>`;
  card.appendChild(suits);

  const others = Object.keys(st.conflicts || {});
  if (others.length) {
    const cf = el("div", "strat-cf");
    cf.innerHTML = `<b>互斥</b> ` + others.map((id) =>
      `<span class="strat-cf-chip" title="${esc((st.conflicts || {})[id] || "")}">${esc(stratName(id))}</span>`).join("");
    card.appendChild(cf);
  }
  if (conflicts.length && !selected) {
    const note = el("div", "strat-block-note");
    note.innerHTML = `⚠ 与已选 ${conflicts.map((c) => `「${esc(stratName(c.id))}」`).join("、")} 冲突 —— 点它会弹出冲突原因和解决方式`;
    card.appendChild(note);
  }
  card.onclick = () => { if (kindMain) stratPickMain(st.id); else stratPickSub(st.id); };
  return card;
}

function renderStratStatusPanel(box) {
  if (!box) return;
  const st = S.stratState || {};
  const app = st.applied;
  box.innerHTML = "";
  if (!app) {
    box.appendChild(el("div", "strat-empty-status",
      "还没套用任何个性化快速配置策略。下面挑一个主策略（单选）+ 若干副策略（多选），点「沙盘预览并套用」；套用后每一项仍可在左栏单独改。"));
    return;
  }
  const d = S.stratDev || [];
  const confActive = d.filter((x) => x.conflict && !x.acked).length;
  const confAcked = d.filter((x) => x.conflict && x.acked).length;
  const wrap = el("div", "strat-status");
  const head = el("div", "strat-status-head");
  const names = [`主「${esc(stratName(app.main))}」`]
    .concat((app.subs || []).map((s) => `副「${esc(stratName(s))}」`));
  head.innerHTML = `<div class="strat-status-title"><span class="strat-k">当前生效</span> ${names.join(" + ")}
      <span class="strat-when">${app.at ? new Date(app.at).toLocaleString("zh-CN", { hour12: false }) : ""}</span></div>
    <div class="strat-status-btns">
      <button class="btn xs ghost" id="strat-realign" title="把所有被手动改过的项恢复成策略值">重新对齐全部</button>
      <button class="btn xs ghost" id="strat-unbind" title="解除绑定，配置保持现状">解除策略绑定</button>
    </div>`;
  wrap.appendChild(head);
  const sum = el("div", "strat-summary " + (confActive ? "bad" : (d.length ? "warn" : "ok")));
  sum.innerHTML = d.length
    ? (confActive
      ? `⚠ 有 <b>${d.length}</b> 项被手动改过，其中 <b>${confActive}</b> 项与已选策略冲突${confAcked ? `（另有 ${confAcked} 项已确认保留）` : ""} —— 下面逐条列出，可「恢复策略值」或「保留手改」。`
      : `有 <b>${d.length}</b> 项被手动改过（不算冲突，只是偏离策略值）${confAcked ? `，其中 ${confAcked} 项已确认保留` : ""}；不想要可逐条恢复。`)
    : `与策略完全对齐 ✓ 当前配置就是「${esc(stratName(app.main))}」+ ${(app.subs || []).length} 个副策略的样子。`;
  wrap.appendChild(sum);
  if (d.length) {
    const list = el("div", "strat-dev-list");
    d.forEach((it, idx) => {
      const row = el("div", "strat-dev-item" + (it.conflict ? " conflict" : "") + (it.acked ? " acked" : ""));
      const cur = _showVal(it.cur) + (it.unit && typeof it.cur === "number" ? " " + it.unit : "");
      const tgt = _showVal(it.target) + (it.unit && typeof it.target === "number" ? " " + it.unit : "");
      row.innerHTML = `<div class="sdi-line"><b>${esc(it.label)}</b>
          <span class="sdi-cur">当前 ${esc(cur)}</span><span class="sdi-arrow">→</span>
          <span class="sdi-tgt">策略 ${esc(tgt)}</span>
          ${it.conflict ? `<span class="sdi-tag">${it.acked ? "已确认保留" : "冲突"}</span>` : ""}</div>
        ${it.conflict ? `<div class="sdi-why">⚠ ${esc(it.why || it.risk || "与所选策略的承诺不一致")}</div>` : ""}
        <div class="sdi-acts">
          <button class="btn xs ghost" data-act="restore" data-i="${idx}">↩ 恢复策略值</button>
          ${it.conflict && !it.acked ? `<button class="btn xs ghost" data-act="keep" data-i="${idx}">保留手改（确认风险）</button>` : ""}
          ${it.acked ? `<button class="btn xs ghost" data-act="unkeep" data-i="${idx}">撤销保留</button>` : ""}
        </div>`;
      list.appendChild(row);
    });
    wrap.appendChild(list);
    list.querySelectorAll("button[data-act]").forEach((b) => {
      b.onclick = async () => {
        const it = d[Number(b.dataset.i)];
        if (!it) return;
        const act = b.dataset.act;
        if (act === "restore") await stratRestoreItem(it);
        else if (act === "keep") await stratKeepManual(it);
        else if (act === "unkeep") {
          if (S.stratState && S.stratState.ack) { delete S.stratState.ack[it.key]; stratSaveState(); }
          refreshStrategyConflicts();
        }
      };
    });
  }
  box.appendChild(wrap);
  const realign = $("strat-realign");
  if (realign) realign.onclick = stratRealignAll;
  const unbind = $("strat-unbind");
  if (unbind) unbind.onclick = stratUnbind;
}

function renderStrategyPage() {
  const host = $("strategy-page");
  if (!host || !S.strat) return;
  const pick = stratGetPick();
  host.innerHTML = "";

  const intro = el("div", "strat-intro");
  intro.innerHTML = `<h3>个性化快速配置策略 <span class="badge-sm">主策略单选 · 副策略多选</span></h3>
    <p>选一套人设，把参数快速预配置到当前草稿：<b>主策略单选</b>（定钱和资源的基调），
    <b>副策略可多选</b>（前提是不冲突，冲突项会自动拦下来并告诉你怎么解决）。</p>
    <p class="strat-hint">套用前会弹「沙盘」列出每一项的旧值 → 新值，并粗估本地资源、Token、审核群负载与合规风险；
    敏感放宽项标红二次确认。套用只是写进草稿，<b>不会自动保存</b>，之后每一项仍可在左栏单独改；
    已套用后若手改出冲突，会在左栏字段旁和本页顶部一起标出来。
    策略不会动连接 / 群号 / 投放目标 / 密钥 / 路径 / 管理员 / 端口。最下面的「出厂默认推荐」是默认安全档（主策略叠上严格审核副策略的加固组合）。</p>
    <p class="strat-hint">⚠ 本页是「个性化快速配置策略」＝一键参数预设（调门槛/开关/风格）。
    想按内容语义定义「某一类内容怎么处理」（不转 / 送审 / 降权 / 加权），去右栏 <b>「✦ 定制化内容处理策略」</b>，两回事。</p>`;
  host.appendChild(intro);

  const statusBox = el("div", "strat-status-host");
  statusBox.id = "strat-conflict-box";
  host.appendChild(statusBox);
  renderStratStatusPanel(statusBox);

  const app = (S.stratState || {}).applied;
  const pickDiffers = !app || app.main !== pick.main
    || JSON.stringify([...(app.subs || [])].sort()) !== JSON.stringify([...(pick.subs || [])].sort());
  if (pickDiffers) {
    const pending = el("div", "strat-pending");
    pending.id = "strat-pending";
    pending.innerHTML = `<b>待套用：</b>主「${esc(stratName(pick.main))}」`
      + ((pick.subs || []).length
        ? " + 副" + pick.subs.map((s) => `「${esc(stratName(s))}」`).join("")
        : "（不选副策略）")
      + (app
        ? ` —— 当前生效的还是主「${esc(stratName(app.main))}」${(app.subs || []).length ? " + " + app.subs.length + " 个副策略" : ""}，点下面按钮套用新选择。`
        : " —— 还没套用。");
    host.appendChild(pending);
  }

  const mainH = el("div", "strat-sec-head");
  mainH.innerHTML = `<h4>🎖 主策略 <span>单选 · 骑墙会被系统判定为「赛博太监」</span></h4>`;
  host.appendChild(mainH);
  const mainGrid = el("div", "strat-grid main-grid");
  (S.strat.main || []).forEach((st) => mainGrid.appendChild(stratCard(st, pick.main === st.id, pick)));
  host.appendChild(mainGrid);

  const subH = el("div", "strat-sec-head");
  subH.innerHTML = `<h4>🧩 副策略 <span>可多选 · 冲突项会互相哈气；主策略选定后可以叠加多个不冲突的副策略</span></h4>`;
  host.appendChild(subH);
  const subGrid = el("div", "strat-grid sub-grid");
  (S.strat.subs || []).forEach((st) => subGrid.appendChild(stratCard(st, (pick.subs || []).includes(st.id), pick)));
  host.appendChild(subGrid);

  const bar = el("div", "strat-actionbar");
  const applyBtn = el("button", "btn primary",
    `沙盘预览并套用（主「${stratName(pick.main)}」+ ${(pick.subs || []).length} 个副策略）`);
  applyBtn.id = "strat-apply";
  applyBtn.onclick = openStrategySandbox;
  bar.appendChild(applyBtn);
  const def = S.strat.default || {};
  if (def.main) {
    const defBtn = el("button", "btn",
      `出厂默认推荐：${stratName(def.main)} + ${(def.subs || []).map(stratName).join(" + ")}`);
    defBtn.id = "strat-default-apply";
    defBtn.title = "把待选恢复成默认推荐组合，并打开沙盘预览（出厂安全档，适合分发默认）";
    defBtn.onclick = () => {
      S.stratPick = { main: def.main, subs: [...(def.subs || [])] };
      stratSaveState();
      renderStrategyPage();
      openStrategySandbox();
    };
    bar.appendChild(defBtn);
  }
  if (app && pickDiffers) {
    const backBtn = el("button", "btn ghost", "撤销待选，回到当前生效组合");
    backBtn.onclick = () => {
      S.stratPick = { main: app.main, subs: [...(app.subs || [])] };
      stratSaveState();
      renderStrategyPage();
    };
    bar.appendChild(backBtn);
  }
  bar.appendChild(el("span", "strat-bar-note", "套用后仍需点底部「保存」；策略只是预设，不会自动改连接 / 群号 / 密钥"));
  host.appendChild(bar);
}

function stratSandbox(cfg) {
  const n = (v, d = 0) => { const x = Number(v); return Number.isFinite(x) ? x : d; };
  const on = (p) => !!cfg[p];

  const localOn = on("local_model.enabled");
  const triageOn = on("vision_triage.enabled");
  let load = 0;
  if (localOn) load += 1;
  if (on("vision.use_local_vl")) load += 1;
  if (triageOn) {
    load += 2;   // 固定全量逐张鉴图（采样已删）
    const heavy = ["vision_triage.style_enabled", "vision_triage.person_enabled",
      "vision_triage.organ_enabled"].filter((p) => on(p)).length;
    if (heavy >= 3) load += 1;
    if (n(cfg["vision_triage.person_threads"], 2) + n(cfg["vision_triage.organ_threads"], 2) >= 5) load += 1;
    if (n(cfg["vision_triage.idle_release_s"], 300) <= 60) load -= 0.5;
    if (on("vision_triage.release_after")) load -= 0.4;
  }
  if (localOn && on("local_model.lazy")) load -= 0.5;
  const triDesc = triageOn ? "全量" : "关";
  let res;
  if (!localOn && !triageOn) {
    res = { label: "躺平 · 0 显存", cls: "ok", desc: "本地 VLM 与本地鉴图都关着，显卡表示今天不上班。" };
  } else if (load >= 4.5) {
    res = { label: "起飞 · 赛博火炉", cls: "bad",
      desc: `本地 VLM ${localOn ? "开" : "关"} · 鉴图${triDesc} · 线程 ${n(cfg["vision_triage.person_threads"], 2)}/${n(cfg["vision_triage.organ_threads"], 2)} · 空闲 ${n(cfg["vision_triage.idle_release_s"], 300)} 秒退进程` };
  } else if (load >= 2.5) {
    res = { label: "中等 · 风扇会喘", cls: "warn",
      desc: `本地 VLM ${localOn ? "开" : "关"} · 鉴图${triDesc} · ${on("local_model.lazy") ? "懒加载" : "常驻"}` };
  } else if (load > 0) {
    res = { label: "轻量 · 偶尔嗡一下", cls: "ok",
      desc: `本地 VLM ${localOn ? "开" : "关"} · 鉴图${triDesc} · ${on("local_model.lazy") ? "懒加载" : "常驻"}` };
  } else {
    res = { label: "躺平 · 0 显存", cls: "ok", desc: "基本没有本地重活，风扇安静如鸡。" };
  }

  let t = 30;
  const anytime = cfg["offpeak.cloud_policy"] === "anytime";
  if (anytime) t += 22;
  if (!localOn) t += 10;
  else if (cfg["local_model.decide"] === "local") t -= 12;
  const vp = cfg["vision.policy"];
  t += vp === "always" ? 18 : vp === "never" ? -10 : 2;
  t += n(cfg["vision.max_images"], 1) * 6;
  t += Math.max(0, n(cfg["llm_max_images"], 3) - 2) * 3;
  if (on("llm.roast_enabled")) t += 6;
  if (on("fact_check.enabled")) t += (cfg["search.caller"] === "cloud" ? 7 : 2);
  if (on("text_only.enabled")) t += 5;
  if (on("offpeak.defer_to_offpeak")) t -= 6;
  t += Math.round((7.5 - n(cfg["offpeak.peak_api_min_share"], 7.5)) * 4);
  t += Math.round((5.0 - n(cfg["offpeak.api_floor"], 4.5)) * 5);
  if (triageOn) t -= 6;   // 没鉴过的图不投放固定开（配置开关已删）
  if (on("dedupe_store_enabled")) t -= 2;
  t = Math.max(0, Math.min(100, t));
  const tok = t >= 65 ? { label: "烧 · 给赛博女友刷火箭", cls: "bad" }
    : t >= 38 ? { label: "中 · 细水长流", cls: "warn" }
    : { label: "省 · 铁公鸡转世", cls: "ok" };
  tok.desc = `云端：${anytime ? "随时可送" : "只在谷时"} · 最低送云 ${n(cfg["offpeak.api_floor"], 4.5)} 分 · 峰/谷门槛 ${n(cfg["offpeak.peak_api_min_share"], 7.5)}/${n(cfg["offpeak.offpeak_api_min_share"], 5)} 分 · 每次带图 ${n(cfg["vision.max_images"], 1)} 张 · 吐槽${on("llm.roast_enabled") ? "开" : "关"} / 查真假${on("fact_check.enabled") ? ({free: "仅免费搜索", api: "仅API搜索", hybrid: "混合搜索"}[cfg["search.mode"]] || "混合搜索") + " · 复核执行" + (cfg["search.caller"] === "cloud" ? "云端（花Token）" : "本地 VLM（0元）") : "关"}`;

  const enf = cfg["sensitive.enforcement"] || "quarantine";
  const ENF = { quarantine: "隔离（一个群都不发）", staging: "发中转群", allow: "擦边项可直投目标群", review: "全部发审核群（原不判定）" };
  let r = enf === "quarantine" ? 42 : enf === "review" ? 70 : enf === "staging" ? 45 : 18;
  const rmFull = RM_TYPES.filter((t) => _rmBase(_rmResolved(t.key)) === "full" || _rmResolved(t.key) === "ping").length;
  r += Math.min(10, Math.round(rmFull / RM_TYPES.length * 10));
  if (on("review.real_batch")) r += 6;
  if (on("aggregate.flood_enabled")) r += 4;
  const band = n(cfg["share.border_band"], 0);
  if (band > 0) r += Math.min(20, Math.round(band * 12));
  if (enf === "allow") r -= 8;
  r = Math.max(0, Math.min(100, r));
  const rev = r >= 62 ? { label: "滴滴滴 · 群友陪审团加班", cls: "bad" }
    : r >= 34 ? { label: "正常营业 · 偶尔响一下", cls: "warn" }
    : { label: "清静 · 基本不打扰", cls: "ok" };
  rev.desc = `执法档位：${ENF[enf] || enf} · 审核消息类型 ${rmFull}/${RM_TYPES.length}（${RM_TYPES.filter((t) => _rmBase(_rmResolved(t.key)) === "full").map((t) => RM_LABELS[t.key] || t.label).join("、") || "无"}）· 真人成批≥${n(cfg["review.real_batch_min"], 3)} 张 · 连发密集转审${on("aggregate.flood_enabled") ? "开" : "关"} · 擦线复核带 ${band} 分`;

  let l = 12;
  if (enf === "allow") l += 30;
  if (enf === "staging") l += 10;
  if (!on("privacy.anonymize_sender")) l += 8;
  if (!on("privacy.strip_qq_number")) l += 6;
  if (on("privacy.keep_raw_source_text")) l += 10;
  if (!on("sensitive.political_quarantine")) l += 8;
  if (!on("sensitive.minor_news_quarantine")) l += 10;
  l = Math.max(0, Math.min(100, l));
  const leg = l >= 58 ? { label: "高 · 擦边项能直投，出事自己扛", cls: "bad" }
    : l >= 30 ? { label: "中 · 有人工兜底但别浪", cls: "warn" }
    : { label: "低 · 稳稳的幸福", cls: "ok" };
  leg.desc = `执法：${ENF[enf] || enf} · 发送者${on("privacy.anonymize_sender") ? "匿名" : "露名"} / 号码${on("privacy.strip_qq_number") ? "抹掉" : "保留"} · 原始聊天${on("privacy.keep_raw_source_text") ? "落盘" : "不落盘"}`;

  return {
    tiles: [
      { key: "res", title: "本地资源 / 风扇", label: res.label, cls: res.cls, desc: res.desc },
      { key: "tok", title: "Token 花费", label: tok.label, cls: tok.cls, desc: tok.desc },
      { key: "rev", title: "审核群负载", label: rev.label, cls: rev.cls, desc: rev.desc },
      { key: "leg", title: "合规 / 法律风险", label: leg.label, cls: leg.cls, desc: leg.desc },
    ],
    sentence: `按当前选择估算：本地资源【${res.label}】，Token【${tok.label}】，审核群【${rev.label}】，合规风险【${leg.label}】。以上只是参考，请确认是否套用这组策略。`,
  };
}

function openStrategySandbox() {
  if (!S.strat) { toast("策略目录还没加载", "err", "", 2400); return; }
  const pick = stratGetPick();
  if (!pick.main) { toast("先选一个主策略", "warn", "主策略单选，副策略可以在它基础上多选", 2800); return; }
  const resolved = stratResolve(pick);
  const fields = _schemaFieldMap();
  const diffs = [];
  Object.entries(resolved.values).forEach(([path, val]) => {
    const old = S.cfg[path];
    if (JSON.stringify(old) === JSON.stringify(val)) return;
    const f = fields[path] || {};
    diffs.push({ kind: "field", path, label: f.label || path, old, newv: val, risk: f.risk || "", unit: unitOf(path) });
  });
  const catDiffs = [];
  Object.entries(resolved.cats).forEach(([cat, rule]) => {
    Object.entries(rule || {}).forEach(([k, val]) => {
      const old = (S.cats[cat] || {})[k];
      if (JSON.stringify(old) === JSON.stringify(val)) return;
      catDiffs.push({
        kind: "cat", cat, field: k,
        label: "分类·" + cat + "·" + (k === "weight" ? "权重" : k === "min_score" ? "门槛" : k),
        old, newv: val, risk: "", unit: "",
      });
    });
  });
  const allDiffs = [...diffs, ...catDiffs];
  const risky = diffs.filter((d) => d.risk);
  const fin = Object.assign({}, S.cfg);
  Object.entries(resolved.values).forEach(([k, v]) => { fin[k] = v; });
  const sb = stratSandbox(fin);
  const mainSt = stratById(pick.main);
  const subNames = (pick.subs || []).map((s) => `副「${stratName(s)}」`).join(" + ");

  const mask = el("div", "strat-dlg-mask");
  const box = el("div", "strat-dlg strat-sb-dlg");
  box.innerHTML = `
    <div class="strat-dlg-head"><h3>套用前沙盘 · 主「${esc(mainSt.name)}」${subNames ? " + " + esc(subNames) : ""}</h3><span class="x">✕</span></div>
    <div class="strat-dlg-body">
      <div class="strat-sb-grid">${sb.tiles.map((t) =>
        `<div class="strat-sb-tile ${t.cls}"><div class="sbt-title">${esc(t.title)}</div>
          <div class="sbt-val">${esc(t.label)}</div><div class="sbt-desc">${esc(t.desc)}</div></div>`).join("")}</div>
      <div class="strat-sb-sentence">${esc(sb.sentence)}</div>
      <div class="strat-sb-note">沙盘只是按当前参数做的粗估（不是精确预测），用来帮你挑人格；真正花费以模型服务商账单为准。</div>
      <div class="strat-diff-head">会改动 <b>${allDiffs.length}</b> 项参数（旧值 → 草稿新值）</div>
      ${allDiffs.length ? `<div class="strat-diff-list">${allDiffs.map((d) => {
        const oldTxt = _showVal(d.old) + (d.unit && typeof d.old === "number" ? " " + d.unit : "");
        const newTxt = _showVal(d.newv) + (d.unit && typeof d.newv === "number" ? " " + d.unit : "");
        return `<div class="strat-diff-item${d.risk ? " risk" : ""}">
          <div class="sdi-line"><span class="sdp">${esc(d.label)}</span>
            <span class="sdi-cur">${esc(oldTxt)}</span><span class="sdi-arrow">→</span>
            <span class="sdi-tgt">${esc(newTxt)}</span></div>
          ${d.risk ? `<div class="sdi-why">⚠ 敏感 / 风险项：${esc(d.risk)}</div>` : ""}
        </div>`;
      }).join("")}</div>` : `<div class="strat-no-diff">当前草稿已经和这套人格完全一致，套用只会记录策略绑定。</div>`}
      ${risky.length ? `<label class="strat-risk-ok"><input type="checkbox" id="strat-risk-ok"> 我已阅读上面标红的 ${risky.length} 项放宽 / 敏感改动说明，确认仍要套用</label>` : ""}
    </div>
    <div class="strat-dlg-foot">
      <span class="hint" style="flex:1">套用只写入草稿、不会自动保存；不改动连接 / 群号 / 密钥 / 路径 / 端口</span>
      <button class="btn ghost" id="strat-sb-cancel">取消</button>
      <button class="btn primary" id="strat-sb-ok" ${risky.length ? "disabled" : ""}>套用到草稿（${allDiffs.length} 项）</button>
    </div>`;
  mask.appendChild(box);
  document.body.appendChild(mask);
  const close = () => mask.remove();
  box.querySelector(".strat-dlg-head .x").onclick = close;
  mask.onclick = (e) => { if (e.target === mask) close(); };
  box.querySelector("#strat-sb-cancel").onclick = close;
  const cb = box.querySelector("#strat-risk-ok");
  const okBtn = box.querySelector("#strat-sb-ok");
  if (cb) cb.onchange = () => { okBtn.disabled = !cb.checked; };
  okBtn.onclick = () => {
    if (cb && !cb.checked) return;
    if (risky.length) {
      const set = _riskAckSet();
      risky.forEach((d) => {
        const nv = d.newv;
        set.add("cfg:" + d.path + ":" + (Array.isArray(nv) ? nv.join("|") : String(nv)));
      });
      _riskAckSave(set);
    }
    stratApplyResolved(resolved, pick, allDiffs.length);
    close();
  };
}

function stratApplyResolved(resolved, pick, nChanged) {
  Object.entries(resolved.values).forEach(([path, val]) => {
    _stratSetCfg(path, JSON.parse(JSON.stringify(val)));
  });
  Object.entries(resolved.cats).forEach(([cat, rule]) => {
    Object.entries(rule || {}).forEach(([k, v]) => { _stratSetCat(cat, k, JSON.parse(JSON.stringify(v))); });
  });
  if (!S.stratState) S.stratState = { pick: null, applied: null, ack: {} };
  S.stratState.applied = {
    main: pick.main,
    subs: [...(pick.subs || [])],
    values: JSON.parse(JSON.stringify(resolved.values)),
    cats: JSON.parse(JSON.stringify(resolved.cats)),
    at: Date.now(),
  };
  S.stratState.ack = {};
  S.stratState.pick = { main: pick.main, subs: [...(pick.subs || [])] };
  S.stratPick = { main: pick.main, subs: [...(pick.subs || [])] };
  stratSaveState();
  renderSectionsKeepScroll();
  if (typeof renderTokenPage === "function" && $("token-page")) { try { renderTokenPage(); } catch (e) {} try { if (typeof renderAuditPage === "function") renderAuditPage(); } catch (e) {} }
  refreshStrategyConflicts();
  if (S.tab === "strategy") renderStrategyPage();
  const subTxt = (pick.subs || []).length ? " + " + (pick.subs || []).length + " 个副策略" : "";
  toast(`已套用：「${stratName(pick.main)}」${subTxt}`, "ok",
    nChanged ? `草稿改动 ${nChanged} 项，还没保存 —— 检查左侧后点底部「保存」`
      : "已记录策略绑定，草稿没变化 —— 改完参数记得点底部「保存」", 5400);
}

/* ------------------------------------------------------------------ 事件绑定 */
document.addEventListener("DOMContentLoaded", () => {
  $("btn-save").onclick = save;
  $("btn-save-2").onclick = save;
  $("btn-discard").onclick = () => {
    S.dirty = {}; S.catDirty = {}; reloadConfig();
  };
  $("btn-reload").onclick = reloadConfig;
  const _btnExport = $("btn-export-cfg");
  if (_btnExport) _btnExport.onclick = async () => {
    try {
      const r = await api("/api/config/export", { method: "POST", body: "{}" });
      const blob = new Blob([JSON.stringify(r.config, null, 2)], { type: "application/json" });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = `banshi_config_${new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-")}.json`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 1500);
      toast("已导出配置（已隐去隐私项）", "ok", r.note || "");
    } catch (e) { toast("导出失败", "err", e.message); }
  };
  const _btnImport = $("btn-import-cfg");
  const _fileImport = $("cfg-import-file");
  if (_btnImport && _fileImport) {
    _btnImport.onclick = () => _fileImport.click();
    _fileImport.onchange = async () => {
      const f = _fileImport.files && _fileImport.files[0];
      _fileImport.value = "";
      if (!f) return;
      try {
        const txt = await f.text();
        const obj = JSON.parse(txt);
        const cfg = obj && obj.config ? obj.config : obj;
        if (!confirm("确定导入这份配置？当前配置会先备份，留空的隐私项保留本机值，导入后立即热更新。")) return;
        const r = await api("/api/config/import", { method: "POST", body: JSON.stringify({ config: cfg }) });
        toast("配置已导入", "ok", r.error || "已热更新");
        setTimeout(() => location.reload(), 800);
      } catch (e) { toast("导入失败", "err", e.message); }
    };
  }
  // 2026-12-23：顶部两个按钮改成「开关」——点一下切换全部收起/展开。
  $("btn-fold-all").onclick = () => {
    const secs = [...document.querySelectorAll("#sections .section")];
    const allClosed = secs.length > 0 && secs.every((s) => s.classList.contains("closed"));
    foldAllSections(!allClosed);   // 全收起 → 展开全部；只要还有展开的 → 收起全部
  };
  const _btnNotes = $("btn-fold-notes");
  if (_btnNotes) _btnNotes.onclick = () => foldAllNotes(!S.notesOpen);
  $("btn-disclaimer").onclick = () => showDisclaimer(false);
  const _btnGuide = $("btn-guide");
  if (_btnGuide) _btnGuide.onclick = () => showGuide();
  // Token 提醒弹窗：三个出口都收起来；「去调参数」顺手切页。
  const tkX = $("tk-modal-x");
  const tkLater = $("tk-modal-later");
  const tkGo = $("tk-modal-go");
  if (tkX) tkX.onclick = closeTkModal;
  if (tkLater) tkLater.onclick = closeTkModal;
  if (tkGo) tkGo.onclick = () => { closeTkModal(); switchTabTo("token"); };
  $("btn-help").onclick = showUsage;
  $("btn-stop").onclick = stopCurator;
  $("btn-stopped-close").onclick = () => { $("stopped-mask").hidden = true; };
  $("q-refresh").onclick = loadQuarantine;
  // 2027-01-02：候选 / 隔离区 筛选弹层 + 批量「加入跑测」
  if ($("cand-filter-btn")) initFilterPop("cand-filter-btn", "cand-filter-pop", candFilterPopHtml, (f) => {
    S.candFilter = f || {};
    S.cands = [];
    S.candDone = false;
    loadCands(true);
  });
  if ($("q-filter-btn")) initFilterPop("q-filter-btn", "q-filter-pop", qFilterPopHtml, (f) => {
    S.qFilter = f || {};
    renderQuarantineItems();
  });
  if ($("c-bench-no")) $("c-bench-no").onclick = () => benchAdd(selectedCids(), false, "不应转");
  if ($("c-bench-yes")) $("c-bench-yes").onclick = () => benchAdd(selectedCids(), true, "应当转");
  if ($("q-bench-no")) $("q-bench-no").onclick = () => benchAdd(selectedQids(), false, "应当隔离");
  if ($("q-bench-yes")) $("q-bench-yes").onclick = () => benchAdd(selectedQids(), true, "不应隔离");
  $("q-selectall").onclick = () => {
    const boxes = Array.from(document.querySelectorAll('#q-list input[data-qid]'));
    const allOn = boxes.every((b) => b.checked);
    boxes.forEach((b) => { b.checked = !allOn; });
    $("q-selectall").textContent = allOn ? "全选" : "取消全选";
  };
  $("q-destroy").onclick = () => quarantineBulk(
    "quarantine_destroy",
    "确定销毁这些条目？\n\n· 记录会被标记为 destroyed\n· 本地图片会被删除，无法恢复"
  );
  $("q-release").onclick = () => quarantineBulk(
    "quarantine_release",
    "确定放行这些条目？\n\n· 在「仅中转」里的会直接发到目标群\n· 被隔离的会回到待投队列\n· 报道体涉未成年不会回队列（会被再判一次），要发请用「发到中转群 / 发到目标群」\n· 被举报时「我只是放行」不是抗辩理由"
  );
  const qStage = $("q-stage");
  if (qStage) qStage.onclick = () => quarantineBulk(
    "quarantine_stage",
    "把这些条目发到中转群？\n\n· 只进中转群，不发目标群，也不占投放额度\n· 发完可以在同一页点「发到目标群」，会合并成一张卡\n· 已拦截（原图已删）和已经在中转群的会跳过"
  );
  $("q-send").onclick = () => releaseBulk();
  const sendAll = $("q-send-all");
  if (sendAll) sendAll.onclick = () => forwardAllStaged();
  // 候选队列：勾选 → 批量删 / 清理过期
  // 第 16 条：候选队列滚动到底动态加载更早消息 + 搜索栏关键字搜全部候选
  const _candsHost = $("cands");
  if (_candsHost) {
    _candsHost.addEventListener("scroll", () => {
      if (_candsHost.scrollTop + _candsHost.clientHeight >= _candsHost.scrollHeight - 140) {
        loadCands(false);
      }
    });
  }
  const _candSearch = $("cand-search");
  if (_candSearch) {
    _candNav = makeSmNav({
      root: $("cand-nav"), cnt: $("cand-hcnt"), prev: $("cand-prev"), next: $("cand-next"),
    });
    smBindKeys(_candSearch, _candNav);
    let _candTimer = null;
    _candSearch.oninput = () => {
      clearTimeout(_candTimer);
      _candTimer = setTimeout(() => {
        S.candQ = _candSearch.value.trim();
        if (!S.candQ && _candNav) _candNav.clear();
        loadCands(true);
      }, 260);
    };
  }
  // 第 3 条：参数体检按钮
  const _docBtn = $("btn-doctor");
  if (_docBtn) {
    _docBtn.onclick = async () => {
      _docBtn.disabled = true;
      const oldTxt = _docBtn.textContent;
      _docBtn.textContent = "体检中…";
      // 先把弹窗打开显示「正在体检」，别让点击后像没反应一样干等接口（2026-12-23）
      const _dm = $("doctor-modal"), _db = $("doctor-body");
      if (_dm && _db) {
        $("doctor-title").textContent = "参数体检";
        _db.innerHTML = `<div class="empty-c">正在逐项体检…</div>`;
        _dm.classList.add("show");
      }
      try {
        const r = await api("/api/action", { method: "POST", body: JSON.stringify({ action: "config_doctor" }) });
        showDoctor(r);
      } catch (e) {
        toast("参数体检失败", "err", e.message || "");
      } finally {
        _docBtn.disabled = false;
        _docBtn.textContent = oldTxt;
      }
    };
  }
  const _docX = $("doctor-x");
  if (_docX) _docX.onclick = () => $("doctor-modal").classList.remove("show");
  const _docM = $("doctor-modal");
  if (_docM) _docM.onclick = (e) => { if (e.target === _docM) _docM.classList.remove("show"); };
  $("c-selectall").onclick = () => {
    const allOn = S.cands.length && selectedCids().length >= S.cands.length;
    S.candSel.clear();
    if (!allOn) S.cands.forEach((c) => S.candSel.add(String(c.id)));
    document.querySelectorAll("#cands input[data-cid]").forEach((b) => {
      b.checked = !allOn && S.candSel.has(String(b.dataset.cid));
    });
    updateCandSel();
  };
  $("c-destroy").onclick = destroyCands;
  $("c-clean").onclick = cleanNow;
  $("c-regate").onclick = regateNow;
  // 浏览器可能还缓存着旧的 index.html：没有这个按钮时不能把整段绑定炸掉
  const bfBtn = $("c-backfill");
  if (bfBtn) bfBtn.onclick = backfillNow;
  $("cands").addEventListener("change", (e) => {
    const t = e.target;
    if (!t.matches("input[data-cid]")) return;
    const id = String(t.dataset.cid);
    if (t.checked) S.candSel.add(id); else S.candSel.delete(id);
    updateCandSel();
  });
  $("btn-pause").onclick = () => {
    _setLogPaused(!S.logPaused);
    if (!S.logPaused && !_logHist.on) {
      const h = $("log");
      if (h) h.scrollTop = h.scrollHeight;
    }
  };
  $("btn-clear").onclick = () => {
    S.logs = [];
    enterLogLive();
    const lw = $("log-window");
    if (lw) lw.value = "live";
    syncLogLiveBtn();
    $("log").innerHTML = `<div class="empty">清屏了。新日志会继续刷。</div>`;
    $("log-cnt").textContent = "0 行";
    $("log-count").textContent = "0";
    if (_logNav) _logNav.clear();
  };
  $("level-seg").onclick = (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    S.level = b.dataset.level;
    document.querySelectorAll("#level-seg button").forEach((x) => x.classList.toggle("on", x === b));
    // 历史搜索模式下分级要走后端；实时跟随仍在前端筛
    if (_logHist.on) runLogSearch(1);
    else applyLogFilter();
  };
  _logNav = makeSmNav({
    root: $("log-nav"), cnt: $("log-hcnt"), prev: $("log-prev"), next: $("log-next"),
  });
  $("log-search").oninput = (e) => {
    S.q = e.target.value.trim().toLowerCase();
    const sb = e.target.closest(".sbox");
    if (sb) sb.classList.toggle("has", !!e.target.value.trim());
    clearTimeout(_logSearchTimer);
    _logSearchTimer = setTimeout(() => {
      if (logWinMode().mode === "sel") runLogSearch(1);
      else applyLogFilter();
    }, 150);
  };
  // 一键清空搜索关键词（✕ 按钮 / Esc）；清空后回到全部日志，处于历史搜索则重新查一遍
  const _clrBtn = $("log-search-clr");
  if (_clrBtn) _clrBtn.onclick = (e) => {
    e.preventDefault();
    clearLogSearch();
    $("log-search").focus();
  };
  $("log-search").addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      clearLogSearch();
    }
    // 「回到实时」解除搜索态后保留输入框文字：原词（或改词）回车即可重新搜索；
    // 词没变时 Enter 走 smBindKeys 的「下一条」导航
    if (e.key === "Enter" && !e.shiftKey) {
      const v = String(e.target.value || "").trim().toLowerCase();
      if (v && v !== S.q) {
        e.preventDefault();
        e.stopImmediatePropagation();   // 不触发同框的「下一条」绑定
        S.q = v;
        const sb = e.target.closest(".sbox");
        if (sb) sb.classList.add("has");
        clearTimeout(_logSearchTimer);
        if (logWinMode().mode === "sel") runLogSearch(1); else applyLogFilter();
      }
    }
  });
  // 时段选择器（2026-12-27）：日期+时间，范围由日志实际保存时间决定。
  // 点「实时跟随」永远有效：退出历史/上下文视图、取消暂停、滚到最新一条
  const _enterLive = () => {
    const lw = $("log-window");
    if (lw) lw.value = "live";
    syncLogLiveBtn();
    // 解除搜索态：保留搜索框里键入的文字（方便接着改词再搜），但不再拦截实时日志流
    clearTimeout(_logSearchTimer);
    S.q = "";
    if (_logNav) _logNav.clear();
    if (_logHist.on) enterLogLive(); else { _setLogNav(false); const cb = $("log-ctx-back"); if (cb) cb.hidden = true; renderLiveLogs(); }
    _setLogPaused(false);
    const h = $("log");
    if (h) h.scrollTop = h.scrollHeight;
  };
  const _rangeChanged = () => {
    _logWinDayWarn();
    const lw = $("log-window"), st = $("log-ts-start"), en = $("log-ts-end");
    if (lw && st && en && st.value && en.value) {
      lw.value = "range";
      syncLogLiveBtn();
      runLogSearch(1);
    } else {
      _enterLive();
    }
  };
  if ($("log-ts-start") && $("log-ts-end")) {
    $("log-ts-start").onchange = _rangeChanged;
    $("log-ts-end").onchange = _rangeChanged;
  }
  if ($("log-live-btn")) $("log-live-btn").onclick = _enterLive;
  $("log-page-prev").onclick = () => { loadOlderLogs(); };  // 2026-12-29：上翻 = 动态加载更早一页接在上面
  $("log-page-next").onclick = () => runLogSearch(_logHist.page - 1);  // 下一页 = 更新
  $("log-back-live").onclick = _enterLive;
  // 2026-12-29：历史搜索态 / 实时日志（含 打分·拦截·错误 三个分级）向上拖滚动条到顶 → 动态加载更早的日志
  $("log").addEventListener("scroll", () => {
    const h = $("log");
    if (!h) return;
    const top = h.scrollTop;
    const up = top < _logLastTop;
    _logLastTop = top;
    if (!up || (performance.now() - _logFilterTs) < 250) return;
    if (_logHist.on) {
      if (!_logHist.ctx && top <= 48) loadOlderLogs();
      return;
    }
    if (S.q) return;
    if (top <= 48) loadOlderLive();
  }, { passive: true });
  // 已在最顶（或不够一屏没滚动条）还继续向上滚轮 → 也加载更早的
  $("log").addEventListener("wheel", (e) => {
    _logWheelTs = performance.now();
    if (e.deltaY >= 0) return;
    const h = $("log");
    if (!h) return;
    if (_logHist.on) {
      if (!_logHist.ctx && h.scrollTop <= 2) loadOlderLogs();
      return;
    }
    if (S.q) return;
    if (h.scrollTop <= 2) loadOlderLive();
  }, { passive: true });
  const _ctxBack = $("log-ctx-back");
  if (_ctxBack) _ctxBack.onclick = () => { if (_logHist.r) renderLogSearch(_logHist.r); };
  // 行数 / 页签上的条数：点一下回到最新实时日志（清筛选、退出历史、恢复跟随、滚到底）
  const _cntEl = $("log-cnt");
  if (_cntEl) { _cntEl.title = "点击回到最新实时日志（退出搜索/历史，恢复自动滚动）"; _cntEl.onclick = jumpToLiveLog; }
  // 日志区点击：实时筛选态点结果 → 跳到实时日志里那一条（看上下文）；历史结果态点结果 → 展开前后文
  $("log").addEventListener("click", (e) => {
    const ln = e.target.closest ? e.target.closest(".ln") : null;
    if (!ln || ln.classList.contains("hide")) return;
    if (_logHist.on) {
      if (_logHist.ctx) return;
      const it = (_logHist.items || [])[Number(ln.dataset.hist)];
      if (it) showLogContext(it);
      return;
    }
    if (S.q && ln.dataset.k) jumpToLiveLine(ln.dataset.k);
  });
  applyLogWinBounds();
  syncLogLiveBtn();
  smBindKeys($("log-search"), _logNav);
  // 定时攒批开关一动，下面的攒批参数立刻淡掉 / 恢复
  document.addEventListener("change", (e) => {
    const row = e.target && e.target.closest && e.target.closest("[data-path]");
    if (row && row.dataset.path === "publish.scheduled.enabled") syncBatchDim();
  });

  // 左栏参数搜索（2026-12-30 第 10 条）：
  //   输入关键词 → 左侧顶部显示「搜索结果列表/预览」（简略名称 / 路径 / 所属大类 / 所属页面），
  //   完整参数页保持原样不替代；点击整行（或回车选中）→ 自动展开对应大类/分组、切到对应页面，
  //   在完整参数页面滚动到该参数并高亮；支持联合关键字（空格分隔全部命中）与关键字高亮；
  //   清空搜索 → 关掉搜索结果、恢复完整页面并合上搜索期间自动展开的分节（保留用户原来的展开状态）。
  const _paramNav = makeSmNav({
    root: $("search-nav"), cnt: $("search-hcnt"), prev: $("search-prev"), next: $("search-next"),
    onJump: (row) => {
      if (!row) return;
      const host = $("param-results");
      if (host && host.scrollTo) {
        const r = row.getBoundingClientRect(), hr = host.getBoundingClientRect();
        if (r.top < hr.top + 24 || r.bottom > hr.bottom - 4) {
          host.scrollTo({ top: Math.max(0, host.scrollTop + (r.top - hr.top) - hr.height / 2), behavior: "smooth" });
        }
      }
      if (row._paramHit) { locateParam(row._paramHit, paramTerms($("search").value)); _prCollapse(); }
    },
  });
  // 2026-12-30 第三轮修正：浮层下拉的收起改为「延迟 + 悬停桥接」——
  //   之前鼠标从搜索框移向结果层的途中（6px 间隙）就触发 mouseleave 立刻收起，根本点不到；
  //   现在鼠标离开搜索框/结果层后等 420ms 再收，移进搜索框或结果层立刻取消；
  //   点击结果项才立即收起；清空关键词立即消失。
  const _prHasResults = () => paramTerms($("search").value).length > 0 && (S._prItems || []).length > 0;
  let _prCloseTimer = 0;
  const _prCancelClose = () => { if (_prCloseTimer) { clearTimeout(_prCloseTimer); _prCloseTimer = 0; } };
  const _prOpen = () => {
    _prCancelClose();
    const h = $("param-results");
    if (h && _prHasResults()) h.hidden = false;
  };
  const _prCollapse = () => {
    _prCancelClose();
    const h = $("param-results");
    if (h) h.hidden = true;
  };
  const _prArmClose = (ms = 420) => {
    _prCancelClose();
    _prCloseTimer = setTimeout(() => { _prCloseTimer = 0; _prCollapse(); }, ms);
  };

  const paramTerms = (q) => String(q || "").trim().toLowerCase().split(/\s+/).filter(Boolean);
  // 参数搜索索引：全部字段（含「本地模型」「定制化内容处理策略」「词库与提示词」这些不在左栏但右侧有独立页面的分节）。
  // 每项保存：参数路径 / 所属大类 / 所属页面 / 锚点 id（另有名称、说明、分组用于匹配与展示）。
  const _PARAM_PAGES = {
    local: { tab: "models", name: "本地模型" },
    custom_policy: { tab: "cp", name: "定制化内容处理策略" },
    lex: { tab: "lex", name: "词库与提示词" },
  };
  // 2027-01-02：跑测页按钮 / 入口也纳入左侧搜索（搜「导入 / 相关 / 停止 / 天梯 / 说明」等能直接找到按钮，
  // 点击切到「模型准确性测试」页并滚动高亮；弹窗内按钮会先打开对应弹窗再定位）。
  // kw = 同义词/别名（只用于搜索匹配，不展示）；openSel = 弹窗内按钮需先点开的入口。
  const _BENCH_ENTRIES = [
    { label: "展开 / 收起说明（用法与注意事项）", path: "bench.help", sel: "#bench-help-toggle",
      kw: "说明 帮助 用法 注意事项 提示 折叠 展开 收起 help" },
    { label: "天梯榜（模型排行）", path: "bench.ladder", sel: "#bench-ladder-btn",
      kw: "天梯榜 排行 排名 榜单 最优模型 ladder" },
    { label: "刷新（重新载入样本与结果）", path: "bench.refresh", sel: "#bench-refresh",
      kw: "刷新 重载 重新加载 更新 refresh" },
    { label: "引擎：云端模型", path: "bench.engine.cloud", sel: '#bench-engine button[data-engine="cloud"]',
      kw: "引擎 云端 云端模型 cloud 切换 选择" },
    { label: "引擎：本地 VLM", path: "bench.engine.local", sel: '#bench-engine button[data-engine="local"]',
      kw: "引擎 本地 本地vlm vlm local 切换 选择" },
    { label: "引擎：两者对比", path: "bench.engine.both", sel: '#bench-engine button[data-engine="both"]',
      kw: "引擎 对比 两者对比 both 切换" },
    { label: "引擎：多模型对比", path: "bench.engine.multi", sel: '#bench-engine button[data-engine="multi"]',
      kw: "多模型 对比 并排 对比多模型 multi" },
    { label: "只重跑上次没达标的", path: "bench.onlyfailed", sel: "#bench-only-failed",
      kw: "只重跑 没达标 未达标 失败 failed 跳过达标" },
    { label: "开始跑测（按所选引擎重判全部样本）", path: "bench.start", sel: "#bench-start",
      kw: "开始 开始跑测 跑测 测试 运行 启动 run start" },
    { label: "停止跑测", path: "bench.stop", sel: "#bench-stop",
      kw: "停止 停止跑测 中断 暂停 stop" },
    { label: "导入样本（批量导入图片 / 原始消息）", path: "bench.import", sel: "#bench-import-open",
      kw: "导入 导入样本 批量导入 上传 图片导入 原始消息导入 import" },
    { label: "导入：导入所选图片（弹窗内）", path: "bench.import.imgs", sel: "#bench-imp-go1",
      openSel: "#bench-import-open", kw: "导入图片 导入所选图片 确认导入 本地图片 上传" },
    { label: "导入：按消息号导入原始消息（弹窗内）", path: "bench.import.msgs", sel: "#bench-imp-go2",
      openSel: "#bench-import-open", kw: "原始消息 消息号 消息导入 导入原始消息 raw" },
    { label: "导入：多图拆成单图样本（拆分开关）", path: "bench.import.split", sel: "#bench-imp-split",
      openSel: "#bench-import-open", kw: "拆分 多图 子内容 拆成单图 split" },
    { label: "相关性组（相关性测试组）", path: "bench.rel", sel: "#bench-rel-open",
      kw: "相关性 相关性组 相关性测试组 相关 混入 探针 组 relation rel" },
    { label: "搜索样本（编号 / 文字 / OCR / 期望 / 分类 / 模型名）", path: "bench.search", sel: "#bench-q",
      kw: "搜索 搜索样本 查找 筛选 样本搜索 search" },
    { label: "来源筛选：全部来源", path: "bench.src.all", sel: '#bench-src-chips button[data-src="all"]',
      kw: "来源 筛选 全部来源 全部" },
    { label: "来源筛选：面板收录", path: "bench.src.panel", sel: '#bench-src-chips button[data-src="panel"]',
      kw: "来源 筛选 面板收录 候选 隔离 面板" },
    { label: "来源筛选：QQ指令", path: "bench.src.qq", sel: '#bench-src-chips button[data-src="qq"]',
      kw: "来源 筛选 qq指令 qq 指令 /加" },
    { label: "来源筛选：原始消息", path: "bench.src.raw", sel: '#bench-src-chips button[data-src="raw"]',
      kw: "来源 筛选 原始消息 raw" },
    { label: "来源筛选：图片导入", path: "bench.src.image", sel: '#bench-src-chips button[data-src="image"]',
      kw: "来源 筛选 图片导入 image" },
    { label: "批量：应当转（勾选后显示）", path: "bench.sel.exp0", sel: '#bench-sel-bar [data-bsel-exp="应当转"]',
      kw: "批量 批量改期望 应当转 勾选 选中" },
    { label: "批量：不应转（勾选后显示）", path: "bench.sel.exp1", sel: '#bench-sel-bar [data-bsel-exp="不应转"]',
      kw: "批量 批量改期望 不应转 勾选 选中" },
    { label: "批量：应当隔离（勾选后显示）", path: "bench.sel.exp2", sel: '#bench-sel-bar [data-bsel-exp="应当隔离"]',
      kw: "批量 批量改期望 应当隔离 隔离 勾选" },
    { label: "批量：不应隔离（勾选后显示）", path: "bench.sel.exp3", sel: '#bench-sel-bar [data-bsel-exp="不应隔离"]',
      kw: "批量 批量改期望 不应隔离 隔离 勾选" },
    { label: "批量：⛓ 建新组（勾选 ≥2 条后显示）", path: "bench.sel.rel", sel: "#bench-sel-bar [data-bsel-rel]",
      kw: "批量 建新组 建组 相关性组 相关 勾选" },
    { label: "批量：＋加入·混入（勾选后显示）", path: "bench.sel.grp0", sel: '#bench-sel-bar [data-bsel-grp="0"]',
      kw: "批量 加入已有组 加入组 混入 诱饵 勾选" },
    { label: "批量：＋加入·相关（勾选后显示）", path: "bench.sel.grp1", sel: '#bench-sel-bar [data-bsel-grp="1"]',
      kw: "批量 加入已有组 加入组 相关 勾选" },
    { label: "批量：删除选中（勾选后显示）", path: "bench.sel.del", sel: "#bench-sel-bar [data-bsel-del]",
      kw: "批量 批量删除 删除选中 删除 勾选" },
    { label: "批量：取消勾选", path: "bench.sel.clear", sel: "#bench-sel-bar [data-bsel-clear]",
      kw: "批量 取消勾选 清空勾选 勾选" },
  ];
  const _paramIndex = () => {
    if (S._paramIndexCache) return S._paramIndexCache;
    const out = [];
    _BENCH_ENTRIES.forEach((b) => out.push({
      kind: "button", path: b.path, label: b.label, hint: b.hint || "", kw: b.kw || "",
      group: "按钮 / 入口", secId: "bench", secTitle: "模型准确性测试 · 按钮与入口",
      page: "bench", pageName: "模型准确性测试", anchor: "", sel: b.sel, openSel: b.openSel || "",
    }));
    ((S.schema && S.schema.sections) || []).forEach((sec) => {
      if (sec.hidden && !_PARAM_PAGES[sec.id]) return;   // 纯隐藏且无页面的分节（如 keywords）不参与
      const pg = _PARAM_PAGES[sec.id] || { tab: "left", name: String(sec.title || "").split("（")[0] };
      (sec.fields || []).forEach((f) => {
        if (f.hidden) return;
        out.push({
          path: f.path,
          label: f.label || f.path,
          hint: f.hint || "",
          group: f.group || "",
          secId: sec.id,
          secTitle: String(sec.title || "").split("（")[0],
          page: pg.tab,
          pageName: pg.name,
          anchor: paramAnchor(f.path),
        });
      });
    });
    S._paramIndexCache = out;
    return out;
  };
  const _paramMatch = (it, terms) => {
    const hay = [it.label, it.path, it.hint, it.group, it.secTitle, it.pageName, it.kw || ""].join(" ").toLowerCase();
    return terms.every((t) => hay.indexOf(t) >= 0);
  };
  // 关键字高亮（联合关键字每段都标；先切原文再转义，避免破坏 HTML）
  const _hlTerms = (text, terms) => {
    const s = String(text == null ? "" : text);
    if (!terms || !terms.length) return esc(s);
    const low = s.toLowerCase();
    const ranges = [];
    terms.forEach((t) => {
      let i = low.indexOf(t);
      while (i >= 0) { ranges.push([i, i + t.length]); i = low.indexOf(t, i + t.length); }
    });
    if (!ranges.length) return esc(s);
    ranges.sort((a, b) => a[0] - b[0]);
    const merged = [];
    ranges.forEach((r) => {
      const last = merged[merged.length - 1];
      if (last && r[0] <= last[1]) last[1] = Math.max(last[1], r[1]); else merged.push([r[0], r[1]]);
    });
    let out = "", pos = 0;
    merged.forEach(([a, b]) => {
      if (a > pos) out += esc(s.slice(pos, a));
      out += `<mark class="sm-hl">${esc(s.slice(a, b))}</mark>`;
      pos = b;
    });
    out += esc(s.slice(pos));
    return out;
  };
  const _paramRowEl = (path, page) => {
    const scope = page === "left" ? $("sections") : (document.getElementById("pane-" + page) || document);
    if (!scope) return null;
    const rows = Array.from(scope.querySelectorAll(`.field[data-path="${path}"]`));
    if (!rows.length) return null;
    return rows.find((r) => r.offsetParent !== null) || rows[0];
  };
  const _paramMarkTerms = (row, terms) => {
    smClear(row);
    (terms || []).forEach((t) => { try { smMark(row, t, SM_SKIP + ",mark.sm-hl"); } catch (e) {} });
  };
  const _paramExpandFolds = (row) => {
    // 折叠面板自动展开父级：本地模型参数栏（可折叠）、行内说明折叠块
    const lmWrap = row.closest(".lm-params");
    if (lmWrap && lmWrap.classList.contains("closed")) {
      const fb = lmWrap.querySelector(".lm-fold-btn");
      if (fb) fb.click();
    }
    row.querySelectorAll(".note-fold:not(.open)").forEach((nf) => {
      const b = nf.querySelector(".note-toggle");
      if (b) { try { b.click(); } catch (e) {} }
    });
  };
  const _paramFlash = (row) => {
    // 2026-12-30 第三轮：定位高亮不再 3.4 秒自动摘掉（用户反馈「几秒后又失去定位」）；
    // 保留直到下一次定位 / 清空搜索，外圈 outline 一直可见。
    document.querySelectorAll(".field.param-locate").forEach((n) => { if (n !== row) n.classList.remove("param-locate"); });
    row.classList.remove("param-locate");
    void row.offsetWidth;                 // 重启动画
    row.classList.add("param-locate");
  };
  // 定位后的滚动：页面异步渲染/展开折叠会让内容高度继续变化，滚一次会被顶跑。
  // 这里滚到位后在 120ms / 420ms 各再校准一次（用户中途自己滚轮/触摸/点击则立刻停手）。
  const _scrollLocate = (row) => {
    const go = (behavior) => {
      if (!row || !document.body.contains(row)) return;
      try { row.scrollIntoView({ behavior, block: "center" }); } catch (e) { try { row.scrollIntoView(); } catch (e2) {} }
    };
    go("smooth");
    let userMoved = false;
    const mark = () => { userMoved = true; };
    ["wheel", "touchstart", "mousedown", "keydown"].forEach((ev) =>
      window.addEventListener(ev, mark, { passive: true, once: true }));
    setTimeout(() => { if (!userMoved) go("smooth"); }, 120);
    setTimeout(() => { if (!userMoved) go("auto"); }, 420);
  };
  // 2027-01-02：定位跑测页按钮/入口（切到跑测页 → 等渲染 → 弹窗类先点开对应弹窗 → 滚动 + 高亮）
  const _benchLocateVisible = (el) => !!(el && el.offsetParent !== null && !(el.closest && el.closest("[hidden]")));
  const _benchLocateFlash = (el) => {
    document.querySelectorAll(".bench-locate").forEach((n) => n.classList.remove("bench-locate"));
    try { el.scrollIntoView({ behavior: "smooth", block: "center" }); } catch (e) { try { el.scrollIntoView(); } catch (e2) {} }
    void el.offsetWidth;
    el.classList.add("bench-locate");
    setTimeout(() => { try { el.classList.remove("bench-locate"); } catch (e) {} }, 4200);
  };
  const locateBenchEntry = async (it, terms) => {
    try {
      // 已经在跑测页时不再整页重渲染（避免点一次搜索结果就重新拉数据/重画表格）
      const onBench = S.tab === "bench" && document.querySelector("#pane-bench.active");
      if (!onBench) switchTabTo("bench");
    } catch (e) {}
    try { const p = S._tabRenderPromise; if (p && typeof p.then === "function") await p; } catch (e) {}
    const find = () => document.querySelector(it.sel);
    // 弹窗内按钮（导入弹窗 / 相关性组弹窗）：弹窗还没开 → 先点入口打开（入口名 -open ↔ 弹窗 -pop）
    if (it.openSel) {
      const popEl = document.querySelector(it.openSel.replace(/-open$/, "-pop"));
      if (popEl && popEl.hidden) {
        const opener = document.querySelector(it.openSel);
        if (opener) { try { opener.click(); } catch (e) {} }
      }
    }
    let el = null;
    for (let i = 0; i < 30; i++) {
      el = find();
      if (el) break;                      // 元素在就停（可见性下面单独提示，不为隐藏按钮空等 3 秒）
      await new Promise((r) => setTimeout(r, 100));
    }
    if (!el) {
      toast("跑测页找不到该按钮", "warn", `${it.label}：当前状态下不显示（可能要等样本加载完、或切到对应引擎模式）`, 4600);
      return;
    }
    if (!_benchLocateVisible(el)) {
      const why = /勾选/.test(it.label)
        ? "先在样本表勾选样本，该按钮才会出现"
        : "当前状态下隐藏或不可用（例如没有样本 / 跑测进行中 / 多模型对比模式）";
      toast("按钮当前不显示", "warn", `${it.label} —— ${why}`, 5000);
      return;
    }
    _benchLocateFlash(el);
    toast("已定位到按钮", "", `模型准确性测试 · ${it.label}`, 2600);
  };
  const locateParam = async (it, terms) => {
    if (!it) return;
    if (it.kind === "button") { await locateBenchEntry(it, terms); return; }
    // 只保留当前定位这一个参数上的关键字高亮：先清掉其它分节里的旧 mark
    document.querySelectorAll("#sections .section").forEach((s) => smClear(s));
    document.querySelectorAll(".field.param-locate").forEach((n) => n.classList.remove("param-locate"));
    if (it.page && it.page !== "left") {
      // 「本地模型」「定制化内容处理策略」「词库与提示词」：自动打开对应页面再定位。
      // 2026-12-30 第三轮：先等该页的异步渲染（/api/models 或 cp 列表）真正结束再找行，
      // 否则会定位到旧 DOM 上，等接口回来重绘后滚动位置归零、高亮消失（「自己跑了」）。
      try { switchTabTo(it.page); } catch (e) {}
      try {
        const p = S._tabRenderPromise;
        if (p && typeof p.then === "function") await p;
      } catch (e) {}
      if (it.page === "models") {
        // 本地模型页参数栏可能处于收起状态：先点开，参数项才会被渲染出来
        const pane = document.getElementById("pane-models");
        const lm = pane && pane.querySelector(".lm-params.closed");
        if (lm) { const fb = lm.querySelector(".lm-fold-btn"); if (fb) { try { fb.click(); } catch (e) {} } }
      }
      let row = null;
      for (let i = 0; i < 30; i++) {     // 页面异步渲染时稍等重试（最多约 3 秒）
        row = _paramRowEl(it.path, it.page);
        if (row) break;
        await new Promise((r) => setTimeout(r, 100));
      }
      if (!row) {
        toast("该参数在当前模式下不可见 / 已隐藏", "warn",
          `${it.pageName} 页找不到该参数的输入项（可能由专门卡片维护或当前设置下隐藏）：${it.path}`, 5200);
        return;
      }
      _paramExpandFolds(row);
      _paramMarkTerms(row, terms);
      _paramFlash(row);
      _scrollLocate(row);
      toast("已定位到参数", "", `${it.pageName} · ${it.label}（${it.path}）`, 2600);
      return;
    }
    const sec = document.querySelector(`#sections .section[data-sec="${it.secId}"]`);
    if (!sec) {
      toast("找不到所属大类", "warn", `${it.secTitle}（${it.path}）`, 4200);
      return;
    }
    // 折叠的大类自动展开（记录到「搜索期间自动展开」清单，清空搜索时恢复原状）
    if (sec.classList.contains("closed")) {
      S._prAutoOpened = S._prAutoOpened || [];
      if (!S._prAutoOpened.includes(it.secId)) S._prAutoOpened.push(it.secId);
      sec.classList.remove("closed");
      if (typeof sec._fillFields === "function") sec._fillFields();
      persistClosed(it.secId, false);
      if (typeof syncFoldButtons === "function") syncFoldButtons();
    }
    let row = sec.querySelector(`.field[data-path="${it.path}"]`) || _paramRowEl(it.path, "left");
    if (!row) {
      toast("该参数在当前模式下不可见 / 已隐藏", "warn",
        `由专门卡片维护或当前设置下隐藏：${it.path}`, 4800);
      return;
    }
    _paramExpandFolds(row);
    _paramMarkTerms(row, terms);
    _paramFlash(row);
    _scrollLocate(row);
    if (row.classList.contains("conflict-off")) {
      toast("该参数当前被上游开关限制（当前模式下不可用）", "warn",
        `可在该行点「恢复可用」或打开对应模式；${it.path}`, 4600);
    }
  };
  const renderParamResults = (terms) => {
    const host = $("param-results");
    if (!host) return [];
    if (!terms.length) { host.hidden = true; host.innerHTML = ""; S._prItems = []; return []; }
    const hits = _paramIndex().filter((it) => _paramMatch(it, terms));
    S._prItems = hits;
    const CAP = 120;
    const shown = hits.slice(0, CAP);
    const rows = shown.map((it) => {
      const isBtn = it.kind === "button";
      const pgTag = it.page === "left" ? ""
        : `<span class="pr-pg${isBtn ? " pr-pg-btn" : ""}">${esc(it.pageName)}${isBtn ? " · 按钮" : ""}</span>`;
      const goTip = isBtn ? "点击定位到该按钮（切到跑测页并高亮）" : "点击定位到完整参数";
      return `<div class="pr-row" role="button" tabindex="0" data-pr-path="${esc(it.path)}" data-pr-sec="${esc(it.secTitle)}" data-pr-page="${esc(it.pageName)}" data-pr-anchor="${esc(it.anchor || "")}" title="${goTip}">
        <div class="pr-main">
          <div class="pr-line1"><span class="pr-label">${_hlTerms(it.label, terms)}</span>${pgTag}</div>
          <div class="pr-path"><code>${_hlTerms(it.path, terms)}</code><span class="pr-sec">${_hlTerms(it.secTitle + (it.group ? " · " + it.group : ""), terms)}</span></div>
        </div>
        <span class="pr-go" title="${goTip}">定位 ›</span>
      </div>`;
    }).join("");
    host.hidden = false;
    host.innerHTML = `<div class="pr-head"><b>搜索结果</b><span class="pr-cnt">${hits.length ? `共 ${hits.length} 个匹配项` : "0 个匹配项"}</span>`
      + `<span class="pr-tip">点击整行定位：参数 → 展开分组并高亮；按钮 → 切到对应页面并高亮该按钮${hits.length > CAP ? ` · 仅显示前 ${CAP} 条，继续输入可缩小范围` : ""}</span></div>`
      + (rows || '<div class="pr-empty">没有匹配的参数或按钮；多个关键词用空格分隔（需同时命中）</div>');
    host.querySelectorAll(".pr-row").forEach((elx, i) => { elx._paramHit = shown[i]; });
    return Array.from(host.querySelectorAll(".pr-row"));
  };
  const runParamSearch = () => {
    const raw = ($("search").value || "").trim();
    const terms = paramTerms(raw);
    $("search-wrap").classList.toggle("has", !!raw);
    if (!terms.length) {
      const host = $("param-results");
      if (host) { host.hidden = true; host.innerHTML = ""; }
      S._prItems = [];
      // 清空搜索：恢复完整页面并恢复搜索前的展开状态（只合上搜索期间自动展开过的分节）
      (S._prAutoOpened || []).forEach((secId) => {
        const sec = document.querySelector(`#sections .section[data-sec="${secId}"]`);
        if (sec && !sec.classList.contains("closed")) {
          sec.classList.add("closed");
          persistClosed(secId, true);
        }
      });
      S._prAutoOpened = [];
      document.querySelectorAll("#sections .section").forEach((sec) => smClear(sec));
      document.querySelectorAll(".field.param-locate").forEach((n) => n.classList.remove("param-locate"));
      document.querySelectorAll(".bench-locate").forEach((n) => n.classList.remove("bench-locate"));
      if (typeof syncFoldButtons === "function") syncFoldButtons();
      _paramNav.clear();
      return;
    }
    const rows = renderParamResults(terms);
    _paramNav.set(rows, rows.length > 0);
  };
  let _paramTimer = 0;
  $("search").oninput = () => {
    $("search-wrap").classList.toggle("has", !!($("search").value || "").trim());
    clearTimeout(_paramTimer);
    _paramTimer = setTimeout(runParamSearch, 90);
  };
  const _prWrap = $("search-wrap");
  const _prHost = $("param-results");
  if (_prWrap) {
    _prWrap.addEventListener("mouseenter", () => { _prOpen(); });
    _prWrap.addEventListener("mouseleave", () => { _prArmClose(); });
  }
  if (_prHost) {
    // 结果层自身悬停保持打开（鼠标经过 6px 间隙时靠延迟兜住，进来后取消收起计时）
    _prHost.addEventListener("mouseenter", () => { _prOpen(); });
    _prHost.addEventListener("mouseleave", () => { _prArmClose(); });
  }
  $("search").addEventListener("focus", () => { _prOpen(); });
  $("search").addEventListener("click", () => { _prOpen(); });
  $("search").addEventListener("input", () => { if (_prHasResults()) _prOpen(); });
  smBindKeys($("search"), _paramNav);
  $("search").addEventListener("keydown", (e) => {
    if (e.key === "Escape") _prCollapse();
    else if ((e.key === "ArrowDown" || e.key === "ArrowUp") && _prHasResults()) _prOpen();
  });
  $("search-clr").onclick = () => {
    $("search").value = "";
    $("search-wrap").classList.remove("has");
    clearTimeout(_paramTimer);
    runParamSearch();
  };
  // 搜索结果列表：整行可点击（手型 + 悬浮高亮整行 + 提示「点击定位到完整参数」），键盘 Enter/空格同样定位
  if (_prHost) {
    _prHost.addEventListener("click", (e) => {
      const row = e.target.closest ? e.target.closest(".pr-row") : null;
      if (!row || !row._paramHit) return;
      e.preventDefault();
      locateParam(row._paramHit, paramTerms($("search").value));
      _prCollapse();
    });
    _prHost.addEventListener("keydown", (e) => {
      if (e.key !== "Enter" && e.key !== " ") return;
      const row = e.target.closest ? e.target.closest(".pr-row") : null;
      if (!row || !row._paramHit) return;
      e.preventDefault();
      locateParam(row._paramHit, paramTerms($("search").value));
      _prCollapse();
    });
  }
  // 点页面别处（不在搜索框/下拉内）→ 收起下拉
  document.addEventListener("mousedown", (e) => {
    const w = $("search-wrap");
    if (w && !w.contains(e.target)) _prCollapse();
  });
  document.querySelectorAll(".tab").forEach((t) => {
    t.onclick = () => {
      const was = S.tab;
      switchTabTo(t.dataset.tab);
      // 已经停在「实时日志」页时再点它（或点上面的条数）= 跳到最新实时日志位置
      if (t.dataset.tab === "log" && was === "log") {
        try { jumpToLiveLog(); } catch (e) { /* 面板刚加载还没绑完 */ }
      }
    };
  });
  // 页面真的要没了（关标签页/关浏览器/刷新）：用 bye 明确告诉服务端「我这个标签页走了」。
  // 只挂 beforeunload——pagehide 在睡眠标签页/冻结/进 bfcache 时也会触发，拿它发 bye
  // 会把「浏览器把标签页休眠了」误判成「用户关了页面」，引擎每天掉线一次（2026-12-23）。
  // 服务端只摘掉这一个标签页，剩 0 个才收工；刷新时新页面在 boot() 第一行就重新报到。
  window.addEventListener("beforeunload", () => {
    heartbeatOnce({ bye: 1 });
  });
  // 切前台/后台都报一次：让服务端知道人还在，只是页面被切到后台了
  document.addEventListener("visibilitychange", () => {
    if (HEARTBEAT.closed) return;   // 正在关闭，别再补心跳
    heartbeatOnce();
  });
  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
      e.preventDefault();
      save();
    }
    if (e.key === "Escape") {
      if (!$("modal").classList.contains("show")) return;
      const x = $("modal-x"); if (x && x.onclick) x.onclick();
    }
  });
  boot();
});

/* ------------------------------------------------------------------ 定制化内容处理策略（2026-12-27）
   按内容语义让 AI 判断「某类内容怎么处理」：不转 / 送审 / 只记录 / 降权 / 加权。
   数据存 data/custom_policies.json（不在 config.yaml 里）；这里走 /api/action 的
   custom_policy_list / save / delete / reorder / preview / ai_criteria。 */
if (!S.cp) S.cp = { list: null, meta: {}, targets: [], sourceGroups: [], edit: null, preview: null, busy: false };

function cpAction(action, payload) {
  return api("/api/action", { method: "POST", body: JSON.stringify({ action, payload: payload || {} }) });
}

function cpLabel2(kind, v) {
  const arr = ((S.cp.meta || {})[kind] || []);
  const f = arr.find((x) => x.v === v);
  return f ? f.label : (v || "");
}

async function cpEnsureLoaded(force) {
  if (S.cp.list && !force) return true;
  try {
    const r = await cpAction("custom_policy_list");
    if (r.ok === false) { toast("读取定制化内容处理策略失败", "err", r.error || "", 6000); return false; }
    S.cp.list = r.policies || [];
    S.cp.meta = r.meta || {};
    S.cp.targets = r.targets || [];
    S.cp.sourceGroups = r.source_groups || [];
    return true;
  } catch (e) {
    toast("读取失败", "err", String((e && e.message) || e), 6000);
    return false;
  }
}

function cpBlankDraft(order) {
  return {
    id: "", name: "", enabled: true, order: order || 100,
    match: { description: "", criteria: [], granularity: "both" },
    action: "review", reviewNotifyMode: null, cutAll: true,
    localFirst: { enabled: false, fallback: "review" },
    scope: { groupMode: "all", groupIds: [], sourceGroupIds: [] },
    weight: null,
  };
}

async function renderCpPage() {
  const host = $("cp-page");
  if (!host) return;
  if (S.tab !== "cp") return;
  if (S.cp.list === null) {
    host.innerHTML = '<div class="callout">正在读定制化内容处理策略…</div>';
    const ok = await cpEnsureLoaded(true);
    if (!ok || S.tab !== "cp") return;
  }
  const meta = S.cp.meta || {};
  const list = S.cp.list || [];
  host.innerHTML = "";

  const banner = el("div", "cp-banner");
  banner.innerHTML = `<h3>✦ 定制化内容处理策略 <span class="badge-sm">${list.length} 条 · ${meta.enabled ? "总开关已开" : "总开关已关"}</span></h3>
    <div>按<b>内容语义</b>让 AI 判断：<b>某类内容该怎么处理</b> —— 不转 / 送审 / 只记录 / 降权 / 加权。
    判定在内容判分之后、候选落库后跑；<b>全局安全（敏感 / 违法 / 涉未成年）永远先跑，这里不能放行</b>。</div>
    <div class="cp-diff">⚠ 注意区分：本页是 <b>「定制化内容处理策略」</b>（你自己写条件，AI 按语义判）；<i>不是</i> 旁边的「个性化快速配置策略」（那个是一键参数预设）。</div>
    <div class="cp-help" style="margin-top:6px"><b>第一次用看这里（三步）：</b>
      ① 点「＋ 新建策略」→ ② 用大白话写<b>这类内容长什么样</b>（例如「某个游戏的配装攻略」「商品开箱晒单」）→
      ③ 选<b>命中后怎么办</b>：不想发就选「不转」；想让你先瞄一眼再定就选「送审」；只是不想让它排前面就选「降权」→ 保存。<br>
      拿不准会不会误伤？保存前先点右上角<b>「试判最近内容」</b>：拿最近 N 条候选跑一遍，只告诉你<b>会命中哪几条</b>，<b>不改状态、不发消息、不推审核</b>（会真的调一次模型）。</div>`;
  if (!meta.enabled) {
    banner.innerHTML += `<div class="cp-diff">总开关在下方「全局参数」里关着，现在所有策略都不会跑。</div>`;
  }
  host.appendChild(banner);

  // 2026-12-28：全局参数从左侧配置列移到这里（移动，不复制），三栏显示充分利用横向空间
  const gsec = ((S.schema && S.schema.sections) || []).find((x) => x.id === "custom_policy");
  if (gsec && (gsec.fields || []).length) {
    const gbox = el("div", "cp-global");
    gbox.innerHTML = `<div class="cp-global-head"><b>全局参数</b>
      <span class="badge-sm">所有策略共用 · 改完点底部「保存」或右上角「保存并热更新」生效</span>
      <span class="cp-global-tip">降权/加权幅度、置信度下限、缓存时间等阈值都在这里调；单项策略里没单独填幅度时用这里的默认值。</span></div>`;
    const grid = el("div", "cp-global-grid");
    (gsec.fields || []).forEach((f) => { if (!f.hidden) grid.appendChild(renderField(f)); });
    gbox.appendChild(grid);
    host.appendChild(gbox);
  }

  const bar = el("div", "cp-bar");
  bar.innerHTML = `<span class="cp-grow"></span>
    <button class="btn sm" id="cp-refresh" type="button">刷新</button>
    <button class="btn sm" id="cp-preview" type="button" title="对最近 N 条候选跑一遍判定，只算命中、不改状态、不推审核（会真的调模型）">试判最近内容</button>
    <button class="btn sm primary" id="cp-new" type="button">＋ 新建策略</button>`;
  host.appendChild(bar);
  $("cp-refresh").onclick = () => { S.cp.list = null; renderCpPage(); };
  $("cp-new").onclick = () => {
    S.cp.edit = { isNew: true, draft: cpBlankDraft(list.length ? Math.max(...list.map((p) => intOr(p.order, 100))) + 1 : 1) };
    S.cp.preview = null; renderCpPage();
  };
  $("cp-preview").onclick = () => cpPreview();

  if (S.cp.edit) host.appendChild(cpEditorNode());
  if (S.cp.preview) host.appendChild(cpPreviewNode());

  if (!list.length) {
    const empty = el("div", "callout");
    empty.innerHTML = "还没有任何定制化内容处理策略。点右上角「新建策略」：写清这类内容长什么样（内容描述 / 判定要点）、命中后怎么处理就行。";
    host.appendChild(empty);
  }
  list.forEach((p, i) => host.appendChild(cpCardNode(p, i, list.length)));
}

function intOr(v, dv) { const n = parseInt(v, 10); return isNaN(n) ? dv : n; }

function cpCardNode(p, i, n) {
  const box = el("div", "cp-card" + (p.enabled ? "" : " off"));
  const m = p.match || {};
  const sc = p.scope || {};
  const lf = p.localFirst || {};
  const scopeTxt = sc.groupMode === "include"
    ? ("仅目标群：" + (sc.groupIds || []).map((id) => {
        const t = (S.cp.targets || []).find((x) => x.id === id);
        return t ? (t.name || ("群 " + id)) : ("群 " + id);
      }).join("、"))
    : "全部目标群";
  const srcTxt = (sc.sourceGroupIds || []).length
    ? ("仅源群：" + sc.sourceGroupIds.map((id) => {
        const g = (S.cp.sourceGroups || []).find((x) => x.id === id);
        return g ? (g.name || ("群 " + id)) : ("群 " + id);
      }).join("、"))
    : "不限源群";
  const modeTxt = p.reviewNotifyMode ? cpLabel2("modes", p.reviewNotifyMode) : "跟随全局默认";
  const isW = p.action === "weight_down" || p.action === "weight_up";
  const wTxt = isW ? ("｜幅度：" + (p.weight != null && p.weight !== "" ? p.weight : "用全局默认")) : "";
  box.innerHTML = `<div class="cp-head">
      <span class="cp-name">${esc(p.name || "未命名")}</span>
      <span class="cp-tag ${esc(p.action || "")}">${esc(cpLabel2("actions", p.action))}</span>
      <span class="cp-tag">${p.enabled ? "启用" : "停用"}</span>
      <span class="cp-tag">排序 ${esc(String(p.order))}</span>
      <span style="flex:1"></span>
      <button class="btn sm ghost" data-cp-up type="button" ${i === 0 ? "disabled" : ""}>↑</button>
      <button class="btn sm ghost" data-cp-down type="button" ${i === n - 1 ? "disabled" : ""}>↓</button>
      <button class="btn sm ghost" data-cp-toggle type="button">${p.enabled ? "停用" : "启用"}</button>
      <button class="btn sm" data-cp-edit type="button">编辑</button>
      <button class="btn sm danger" data-cp-del type="button">删除</button>
    </div>
    <div class="cp-meta">${esc((m.description || "").slice(0, 140)) || "（无内容描述）"}
      ${(m.criteria || []).length ? `<br>判定要点 ${m.criteria.length} 条：${esc((m.criteria || []).join("；").slice(0, 180))}` : ""}
      <br>判定粒度：${esc(cpLabel2("granularity", m.granularity))}｜${esc(scopeTxt)}｜${esc(srcTxt)}｜审核通知：${esc(modeTxt)}${esc(wTxt)}${lf.enabled ? ("｜本地模型优先（兜底：" + esc(cpLabel2("fallback", lf.fallback)) + "）") : ""}
    </div>`;
  const q = (s) => box.querySelector(s);
  q("[data-cp-up]").onclick = () => cpMove(i, -1);
  q("[data-cp-down]").onclick = () => cpMove(i, 1);
  q("[data-cp-toggle]").onclick = () => { const c = JSON.parse(JSON.stringify(p)); c.enabled = !c.enabled; cpSavePolicy(c); };
  q("[data-cp-edit]").onclick = () => { S.cp.edit = { isNew: false, draft: JSON.parse(JSON.stringify(p)) }; S.cp.preview = null; renderCpPage(); };
  q("[data-cp-del]").onclick = () => cpDelete(p);
  return box;
}

function cpEditorNode() {
  const ed = S.cp.edit;
  const d = ed.draft;
  const m = d.match || {};
  const lf = d.localFirst || {};
  const sc = d.scope || {};
  const isW = d.action === "weight_down" || d.action === "weight_up";
  const box = el("div", "lexcard cp-form");
  box.id = "cp-editor";
  const opt = (kind, cur) => ((S.cp.meta || {})[kind] || []).map((o) =>
    `<option value="${esc(o.v)}"${String(cur) === String(o.v) ? " selected" : ""} title="${esc(o.desc || "")}">${esc(o.label)}</option>`).join("");
  box.innerHTML = `<div class="cp-head"><b>${ed.isNew ? "新建策略" : "编辑策略"}</b>
      <span class="badge-sm">只在点「保存策略」后生效 · 只影响保存之后新进来的内容 · 已发送/已隔离的不动</span></div>
    <div class="cp-help">
      填这张表就三步：<b>① 这类内容长什么样</b>（内容描述 + 判定要点）→ <b>② 命中后怎么办</b>（不转 / 送审 / 只记录 / 降权 / 加权）→ <b>③ 对哪些群生效</b>。
      每一格下面都写了「填了会怎样、不填会怎样」。
    </div>

    <div class="cp-row">
      <label class="cp-lb">策略名称（必填）
        <input type="text" id="cp-f-name" maxlength="40" value="${esc(d.name || "")}" placeholder="例如：圈内攻略">
        <span class="cp-hint">只给<b>你自己和审核群</b>看：命中后审核文案、候选原因、日志里会写「命中策略：圈内攻略」。不超过 40 字。</span></label>
      <label class="cp-lb">排序号（越小越优先）
        <input type="number" id="cp-f-order" min="0" max="9999" value="${esc(String(d.order == null ? 100 : d.order))}">
        <span class="cp-hint">当多条策略同时命中且「动作级别相同」时，<b>排序号小的那条胜出</b>。动作级别顺序固定：不转 &gt; 送审 &gt; 只记录 &gt; 降权 &gt; 加权（跟排序号无关）。同排序号时后建的覆盖先建的。</span></label>
      <label class="cp-lb">是否启用
        <select id="cp-f-enabled"><option value="1"${d.enabled ? " selected" : ""}>启用</option><option value="0"${d.enabled ? "" : " selected"}>停用</option></select>
        <span class="cp-hint">停用 = <b>这条策略完全不跑</b>（不调模型、不改状态），但内容保留；想临时关掉看效果就用它，不用删。</span></label>
    </div>

    <label class="cp-lb">内容描述（用大白话写：这类内容是什么）
      <textarea id="cp-f-desc" maxlength="300" placeholder="例如：游戏配装/配队/数值攻略、圈内术语密集、圈外人无感">${esc(m.description || "")}</textarea>
      <span class="cp-hint">给 AI 当「资料」看：写得越具体，判得越准。例如「某个游戏的配装攻略、满屏属性数字和缩写，圈子外的人看不懂」。
      最多 300 字；只作判定用，<b>不会发给群友，也不会被当成指令</b>。</span></label>

    <label class="cp-lb">判定要点（一行一条，最多 12 条；留空就按上面的内容描述判）
      <textarea id="cp-f-criteria" rows="4" placeholder="含配装/配队/数值对比类内容&#10;圈内术语密集&#10;圈外人无法理解或不需要">${esc((m.criteria || []).join("\n"))}</textarea>
      <span class="cp-hint">每条是一句「可以观察到」的判断标准，AI 逐条对照。都留空时不会「必中」也不会「必不中」，而是只用内容描述判。
      <b>拿不准的内容 AI 会放进「不确定」</b>，再按下面「本地模型优先」的兜底规则处理。</span></label>

    <div class="cp-row" style="align-items:flex-end">
      <div>
        <button class="btn sm ghost" id="cp-f-ai" type="button">✦ AI 生成判定要点</button>
        <div class="cp-hint">按上面的「内容描述」让模型写 3~6 条要点，<b>只填进输入框、可改</b>，点「保存策略」才生效（会花一次模型调用：本地可用用本地，否则云端）。</div>
      </div>
      <label class="cp-lb">判定粒度（看什么来判）
        <select id="cp-f-gran">${opt("granularity", m.granularity || "both")}</select>
        <span class="cp-hint"><b>只看文字</b>：消息正文 + 图里 OCR 出来的字（便宜、快）。<b>只看画面</b>：让视觉模型看图（要调图，慢、可能是云端计费；图都看不了时会走兜底）。<b>两者都看</b>：文字 + 图片描述一起判（最准，最贵）。没配图的消息不会命中「只看画面」的策略。</span></label>
    </div>

    <div class="cp-row">
      <label class="cp-lb">命中后的动作（最关键的一格）
        <select id="cp-f-action">${opt("actions", d.action || "review")}</select>
        <div class="cp-help" style="margin-top:4px">
          <div class="cp-help-row"><span class="cp-help-k">不转</span><span>命中就<b>不投递</b>：候选标「策略拦截」，不进待发队列、不通知审核群，原文原图保留可查。后果：彻底不发。</span></div>
          <div class="cp-help-row"><span class="cp-help-k">送审</span><span>命中就<b>转审核群人工决定</b>：候选进隔离区，按下面的「审核通知模式」推给你，你再 /发 或 /丢。后果：不会自动发。</span></div>
          <div class="cp-help-row"><span class="cp-help-k">只记录</span><span>命中<b>只记日志/面板</b>，同样不投递，但不推审核群、不打扰你。后果：静默不发，事后可查。</span></div>
          <div class="cp-help-row"><span class="cp-help-k">降权</span><span>命中不减状态，只给这条候选<b>减分</b>（默认 -1.0，见本页上方「全局参数」），排到后面、可能掉到门槛下发不出去；原始分数保留不变。后果：很可能不发，但不是硬拦。</span></div>
          <div class="cp-help-row"><span class="cp-help-k">加权</span><span>命中只给候选<b>加分</b>（默认 +0.5，累计最多 +1.0 封顶），往前排。后果：更容易过线、更早发；<b>不能把已被安全拦截/隔离的内容捞回来</b>。</span></div>
        </div></label>
    </div>

    <div class="cp-row">
      <label class="cp-lb">审核通知模式（只有动作 = 送审 时才用）
        <select id="cp-f-mode"><option value=""${!d.reviewNotifyMode ? " selected" : ""}>跟随全局默认</option>${opt("modes", d.reviewNotifyMode)}</select>
        <span class="cp-hint"><b>跟随全局默认</b>：直接读「审核通知默认模式」（左栏 敏感内容与隐私 → 审核通知默认模式），不受「其他类型的单独设置」影响。
        想只对这条策略换一种通知方式（例如这条策略的送审只发一行提醒、不发原图），就在这里单独选。
        选「静默拦截」= 候选仍进隔离区，但<b>不往审核群发任何消息</b>（只在面板里看得到）。</span></label>
      <label class="cp-lb" id="cp-f-weight-wrap" style="${isW ? "" : "display:none"}">加减分幅度（留空 = 用全局默认）
        <input type="number" id="cp-f-weight" step="0.1" min="0" max="5" value="${d.weight == null ? "" : esc(String(d.weight))}">
        <span class="cp-hint">填正数即可，降权会自动当负数用、加权自动当正数用。留空 = 左栏全局默认（降权 -1.0 / 加权 +0.5）。
        加权无论填多大，实际最多加到全局的「加权封顶」（默认 +1.0）。</span></label>
    </div>

    <div class="cp-row">
      <label class="cp-lb">本地模型优先？
        <select id="cp-f-lf"><option value="1"${lf.enabled ? " selected" : ""}>是：先本地判，不偷偷上云</option><option value="0"${lf.enabled ? "" : " selected"}>否：直接云端判</option></select>
        <span class="cp-hint"><b>是</b>：先用本机模型判（0 元）；本地没开/没这个模型/拿不准 → 严格按右边「兜底」走，<b>不会悄悄改调云端</b>，只有兜底选「改调云端」才花钱。<b>否</b>：直接走云端 API 池（要 Key、按量计费）。</span></label>
      <label class="cp-lb">本地不可用 / 拿不准时的兜底
        <select id="cp-f-fb">${opt("fallback", lf.fallback || "review")}</select>
        <span class="cp-hint">只对上面选「是」生效。<b>改调云端</b>：换云端模型再判一次（计费）。<b>按本策略送审</b>（推荐，默认）：直接按本策略的动作为准送审。<b>按本策略降权 / 不转</b>：直接按降权 / 不转处理。无论选哪个，都不会当成「没命中」放过去。</span></label>
    </div>

    <div class="cp-row">
      <label class="cp-lb">作用到哪些目标群
        <select id="cp-f-gm"><option value="all"${sc.groupMode !== "include" ? " selected" : ""}>全部目标群</option><option value="include"${sc.groupMode === "include" ? " selected" : ""}>仅指定目标群（下面勾选）</option></select>
        <span class="cp-hint"><b>全部目标群</b>：所有投放目标都按本策略处理。<b>仅指定目标群</b>：只对下面勾的目标群生效，同一条内容在别的目标群<b>照常发</b>（逐目标过滤）。
        注意：降权 / 加权是整条一个分，没法对不同群给不同分，所以只能选「全部目标群」；想只限某些群请改用「不转」或「送审」。</span></label>
    </div>
    <div id="cp-f-gids-wrap" style="${sc.groupMode === "include" ? "" : "display:none"}">
      <div class="cp-lb">指定目标群（至少勾一个，否则保存会报错）</div>
      <div class="cp-checks" id="cp-f-gids">${(S.cp.targets || []).map((t) =>
        `<label><input type="checkbox" value="${t.id}"${(sc.groupIds || []).includes(t.id) ? " checked" : ""}>${esc(t.name || ("群 " + t.id))}（${t.id}）</label>`).join("") || "<span class='cp-miss'>（左栏还没配投放目标）</span>"}</div>
      <div class="cp-hint">没勾的群不受这条策略影响：所有群都被策略挡住时这条内容才会整体标「策略拦截」；有群带「送审」而没群可发时转审核群。</div>
    </div>

    <div>
      <div class="cp-lb">只对哪些源群来的消息生效（不勾 = 不限源群）</div>
      <div class="cp-checks" id="cp-f-sgs">${(S.cp.sourceGroups || []).map((g) =>
        `<label><input type="checkbox" value="${g.id}"${(sc.sourceGroupIds || []).includes(g.id) ? " checked" : ""}>${esc(g.name || ("群 " + g.id))}（${g.id}）</label>`).join("") || "<span class='cp-miss'>（左栏还没配源群）</span>"}</div>
      <div class="cp-hint">勾了就<b>只判从这些源群搬来的消息</b>（其它源群的内容连这个模型都不调，省 token）；全不勾 = 所有源群都判。</div>
    </div>

    <div class="cp-hint warn">⚠ 本版「命中后统一按整条处理」（一条消息的图和文字一起按策略走；把一条消息拆成几个单元分别处理，是下一阶段的单元级状态机）。
      全局安全判定（敏感 / 违法 / 涉未成年）永远在定制策略之前跑，<b>任何定制策略都不能把已被安全拦下/隔离的内容放行</b>。</div>

    <div class="cp-head"><span style="flex:1"></span>
      <button class="btn sm ghost" id="cp-f-cancel" type="button">取消</button>
      <button class="btn sm primary" id="cp-f-save" type="button">保存策略</button></div>`;

  const $f = (id) => box.querySelector(id);
  $f("#cp-f-action").onchange = () => {
    const a = $f("#cp-f-action").value;
    $f("#cp-f-weight-wrap").style.display = (a === "weight_down" || a === "weight_up") ? "" : "none";
  };
  $f("#cp-f-gm").onchange = () => {
    $f("#cp-f-gids-wrap").style.display = $f("#cp-f-gm").value === "include" ? "" : "none";
  };
  $f("#cp-f-cancel").onclick = () => { S.cp.edit = null; renderCpPage(); };
  $f("#cp-f-ai").onclick = async () => {
    const desc = $f("#cp-f-desc").value.trim();
    if (!desc) { toast("请先填内容描述", "err", "AI 按「内容描述」生成判定要点", 4000); return; }
    $f("#cp-f-ai").disabled = true; $f("#cp-f-ai").textContent = "生成中…";
    try {
      const r = await cpAction("custom_policy_ai_criteria", { name: $f("#cp-f-name").value.trim(), description: desc });
      if (r.ok === false) { toast("没生成成功", "err", r.error || "", 6000); return; }
      $f("#cp-f-criteria").value = (r.criteria || []).join("\n");
      toast("已生成判定要点", "ok", "只是填进输入框，可改；点「保存策略」才生效", 3600);
    } catch (e) { toast("生成失败", "err", String((e && e.message) || e), 6000); }
    finally { const b = $("cp-f-ai"); if (b) { b.disabled = false; b.textContent = "✦ AI 生成判定要点"; } }
  };
  $f("#cp-f-save").onclick = async () => {
    const wRaw = $f("#cp-f-weight").value.trim();
    const gids = Array.from(box.querySelectorAll("#cp-f-gids input:checked")).map((c) => intOr(c.value, 0)).filter((x) => x);
    const sgs = Array.from(box.querySelectorAll("#cp-f-sgs input:checked")).map((c) => intOr(c.value, 0)).filter((x) => x);
    const pol = {
      id: d.id || "",
      name: $f("#cp-f-name").value.trim(),
      enabled: $f("#cp-f-enabled").value === "1",
      order: intOr($f("#cp-f-order").value, 100),
      match: {
        description: $f("#cp-f-desc").value.trim(),
        criteria: $f("#cp-f-criteria").value.split(/\r?\n/).map((x) => x.trim()).filter((x) => x),
        granularity: $f("#cp-f-gran").value,
      },
      action: $f("#cp-f-action").value,
      reviewNotifyMode: $f("#cp-f-mode").value || null,
      cutAll: true,
      localFirst: { enabled: $f("#cp-f-lf").value === "1", fallback: $f("#cp-f-fb").value },
      scope: { groupMode: $f("#cp-f-gm").value, groupIds: gids, sourceGroupIds: sgs },
      weight: wRaw === "" ? null : Number(wRaw),
      createdAt: d.createdAt || "", updatedAt: d.updatedAt || "",
    };
    if (!pol.name) { toast("保存失败", "err", "策略名称不能为空", 4000); return; }
    if (!pol.match.description && !pol.match.criteria.length) { toast("保存失败", "err", "内容描述和判定要点至少填一样", 4000); return; }
    const ok = await cpSavePolicy(pol);
    if (ok) { S.cp.edit = null; renderCpPage(); }
  };
  return box;
}

function cpPreviewNode() {
  const pv = S.cp.preview;
  const box = el("div", "lexcard cp-prev-box");
  const items = pv.items || [];
  box.innerHTML = `<div class="cp-head"><b>试判结果</b>
      <span class="badge-sm">${esc(pv.message || "")}</span>
      <span style="flex:1"></span><button class="btn sm ghost" id="cp-prev-close" type="button">关闭</button></div>` +
    (items.length ? items.map((it) => `<div class="cp-prev-item">
        <b>#${it.id}</b> ${esc(it.category || "")}｜${esc(String(it.score))} 分｜${esc(it.status || "")}｜${esc((it.excerpt || "").replace(/\s+/g, " ").slice(0, 60))}
        ${(it.hits || []).length
          ? it.hits.map((h) => `<br><span class="cp-hit">▸ 命中「${esc(h.name)}」→ ${esc(cpLabel2("actions", h.action))}（置信度 ${esc(String(h.confidence))}）${h.reason ? "｜" + esc(h.reason) : ""}${(h.units || []).length ? "｜涉及：" + esc(h.units.join("、")) : ""}</span>`).join("")
          : `<br><span class="cp-miss">未命中任何策略</span>`}
      </div>`).join("") : `<div class="cp-miss">${esc(pv.message || "没有可试判的条目")}</div>`);
  const cb = box.querySelector("#cp-prev-close");
  if (cb) cb.onclick = () => { S.cp.preview = null; renderCpPage(); };
  return box;
}

async function cpPreview() {
  if (S.cp.busy) return;
  S.cp.busy = true;
  const b = $("cp-preview");
  if (b) { b.disabled = true; b.textContent = "试判中…"; }
  try {
    const r = await cpAction("custom_policy_preview", {});
    if (r.ok === false) { toast("试判失败", "err", r.error || "", 7000); return; }
    S.cp.preview = r;
    renderCpPage();
    const pb = $("cp-preview"); if (pb) { pb.disabled = false; pb.textContent = "试判最近内容"; }
  } catch (e) {
    toast("试判失败", "err", String((e && e.message) || e), 7000);
    const pb = $("cp-preview"); if (pb) { pb.disabled = false; pb.textContent = "试判最近内容"; }
  } finally { S.cp.busy = false; }
}

async function cpSavePolicy(pol) {
  try {
    const r = await cpAction("custom_policy_save", { policy: pol });
    if (r.ok === false) { toast("保存失败", "err", r.error || "", 7000); return false; }
    S.cp.list = r.policies || S.cp.list;
    toast(r.title || "已保存", "ok", r.message || "", 3600);
    return true;
  } catch (e) { toast("保存失败", "err", String((e && e.message) || e), 7000); return false; }
}

async function cpDelete(p) {
  if (!window.confirm(`删除策略「${p.name || p.id}」？\n删除后这条策略不再生效（不影响已经发出去/已隔离的内容）。`)) return;
  try {
    const r = await cpAction("custom_policy_delete", { id: p.id });
    if (r.ok === false) return toast("删除失败", "err", r.error || "", 6000);
    S.cp.list = r.policies || (S.cp.list || []).filter((x) => x.id !== p.id);
    if (S.cp.edit && S.cp.edit.draft && S.cp.edit.draft.id === p.id) S.cp.edit = null;
    renderCpPage();
  } catch (e) { toast("删除失败", "err", String((e && e.message) || e), 6000); }
}

async function cpMove(i, dir) {
  const list = (S.cp.list || []).slice();
  const j = i + dir;
  if (j < 0 || j >= list.length) return;
  [list[i], list[j]] = [list[j], list[i]];
  try {
    const r = await cpAction("custom_policy_reorder", { ids: list.map((p) => p.id) });
    if (r.ok === false) return toast("排序没保存成功", "err", r.error || "", 6000);
    S.cp.list = r.policies || list;
    renderCpPage();
  } catch (e) { toast("排序失败", "err", String((e && e.message) || e), 6000); }
}

// ===== 概览区折叠（2027-01-01）：悬浮分界线滑出「向上收起」；收起后按钮 180° 翻到
// 分界线上方变「向下展开」；展开时按钮随翻转淡化消失。折叠状态记住（localStorage）。
(function () {
  const ov = document.getElementById("ov");
  const btn = document.getElementById("ov-fold");
  if (!ov || !btn) return;
  const lab = btn.querySelector("span") || btn;
  let quietTimer = 0;
  if (localStorage.getItem("ov-collapsed") === "1") {
    ov.classList.add("collapsed", "ov-noanim"); // 恢复上次状态不播动画
    lab.textContent = "向下展开";
  }
  requestAnimationFrame(() => requestAnimationFrame(() => ov.classList.remove("ov-noanim")));
  btn.addEventListener("click", () => {
    if (ov.classList.contains("collapsed")) {
      // 展开：下方页面把空间还给概览区；按钮翻转回线下并淡化消失（短窗内屏蔽悬浮重现）
      ov.classList.remove("collapsed");
      ov.classList.add("ov-quiet");
      lab.textContent = "向上收起";
      localStorage.setItem("ov-collapsed", "0");
      clearTimeout(quietTimer);
      quietTimer = setTimeout(() => ov.classList.remove("ov-quiet"), 800);
    } else {
      // 收起：概览区被「吸进」按钮，空间让给下方页面；按钮翻转成「向下展开」
      ov.classList.add("collapsed");
      localStorage.setItem("ov-collapsed", "1");
      setTimeout(() => { lab.textContent = "向下展开"; }, 220);
    }
  });
})();

/* ==================================================================
   2027-01-02 候选 / 隔离区：筛选条件 + 加入模型准确性测试（单条 / 批量）
   ================================================================== */
function filterCountBadge(f) {
  if (!f || typeof f !== "object") return 0;
  return Object.keys(f).filter((k) => String(f[k] == null ? "" : f[k]).trim() !== "").length;
}

function withinDays(s, n) {
  if (!s || !n) return true;
  const t = Date.parse(String(s).replace(" ", "T"));
  if (!isFinite(t)) return true;
  return t >= Date.now() - n * 86400 * 1000;
}

function readPop(pop) {
  const out = {};
  pop.querySelectorAll("[data-f]").forEach((el) => {
    const k = el.dataset.f;
    const v = String(el.value == null ? "" : el.value).trim();
    if (v !== "") out[k] = v;
  });
  return out;
}

/* 通用筛选弹层：点按钮时按当前数据现拼选项；「应用」把读到的条件交给 onApply，
   「清空条件」把表单清空后以空对象回调。弹层外点击自动收起。 */
/* 筛选弹层定位：fixed 相对视口，按按钮位置算 left/top（弹层右缘对齐按钮右缘，下方放不下就翻到上方） */
function placeFilterPop(btn, pop) {
  const r = btn.getBoundingClientRect();
  const vw = window.innerWidth || document.documentElement.clientWidth || 1080;
  const vh = window.innerHeight || document.documentElement.clientHeight || 720;
  const w = pop.offsetWidth || 320;
  const h = pop.offsetHeight || 260;
  // 视觉居中：弹窗水平居中于视口（窄窗口兜底贴左），纵向仍跟按钮
  let left = Math.max(8, Math.round((vw - w) / 2));
  let top = r.bottom + 6;
  if (top + h > vh - 8) {
    const above = r.top - h - 6;
    top = above >= 8 ? above : Math.max(8, vh - h - 8);
  }
  pop.style.left = Math.round(left) + "px";
  pop.style.top = Math.round(top) + "px";
  pop.style.right = "auto";
}

function initFilterPop(btnId, popId, buildHtml, onApply) {
  const btn = $(btnId), pop = $(popId);
  if (!btn || !pop) return;
  const bindActs = () => {
    pop.querySelectorAll("[data-fact]").forEach((b) => {
      b.onclick = (e) => {
        e.stopPropagation();
        if (b.dataset.fact === "reset") {
          pop.querySelectorAll("[data-f]").forEach((el) => { el.value = ""; });
          onApply({});
        } else {
          onApply(readPop(pop));
        }
        pop.hidden = true;
      };
    });
  };
  btn.onclick = (e) => {
    e.stopPropagation();
    if (pop.hidden) {
      pop.innerHTML = buildHtml();
      pop.hidden = false;
      bindActs();
      placeFilterPop(btn, pop);
    } else {
      pop.hidden = true;
    }
  };
  document.addEventListener("click", (e) => {
    if (pop.hidden) return;
    const wrap = e.target && e.target.closest ? e.target.closest(".fwrap") : null;
    if (!wrap || !wrap.contains(pop)) pop.hidden = true;
  });
  window.addEventListener("resize", () => { if (!pop.hidden) placeFilterPop(btn, pop); });
  // 列表 / 页面滚动时按钮位置变了，弹层（fixed）留在原地会错位 → 直接收起
  document.addEventListener("scroll", (e) => {
    if (pop.hidden) return;
    const t = e.target;
    if (t && t !== document && (t === pop || (pop.contains && pop.contains(t)))) return;
    pop.hidden = true;
  }, true);
}

function _fsel(k, cur, opts) {
  return `<select data-f="${k}">` + opts.map(([v, lb]) =>
    `<option value="${esc(String(v))}"${String(cur == null ? "" : cur) === String(v) ? " selected" : ""}>${esc(lb)}</option>`).join("") + `</select>`;
}

function candFilterPopHtml() {
  const f = S.candFilter || {};
  const fac = S.candFacets || {};
  const cats = fac.categories || [];
  const grps = fac.groups || [];
  const catOpts = [["", "全部分类"], ...cats.map((x) => [x.value, `${x.value}（${x.count}）`])];
  const grpOpts = [["", "全部来源群"], ...grps.map((g) => [String(g.value), `${g.name || g.value}（${g.count}）`])];
  const stOpts = [["", "全部状态"], ["pending", "待投"], ["deferred", "挂起"], ["published", "已投"],
    ["staged", "仅中转"], ["quarantined", "隔离"], ["low", "低分 / 丢弃（未过线）"],
    ["dup", "重复跳过"], ["other", "其他（过期 / 图丢 / 撤回）"]];
  const passOpts = [["", "是否达标不限"], ["yes", "分数已过门槛"], ["no", "分数低于门槛"]];
  const imgOpts = [["", "有无图不限"], ["yes", "有图"], ["no", "无图"]];
  const routeOpts = [["", "全部路由"], ["cloud", "云端定稿"], ["local", "本地定稿"],
    ["defer", "待谷时"], ["none", "未精修"]];
  const dayOpts = [["", "不限时间"], ["1", "今天"], ["3", "近 3 天"], ["7", "近 7 天"], ["30", "近 30 天"]];
  return `<div class="fhead"><b>筛选候选</b><span class="fhint">对全量候选生效，可与搜索叠加（同时满足）</span></div>
    <div class="fgrid">
      <label>分类${_fsel("cat", f.cat, catOpts)}</label>
      <label>状态${_fsel("status", f.status, stOpts)}</label>
      <label>来源群${_fsel("group", f.group, grpOpts)}</label>
      <label>发送者（昵称 / QQ号）<input data-f="sender" type="text" value="${esc(f.sender || "")}" placeholder="如：大肥鱼 或 12345678901（完整QQ号也能搜）"></label>
      <label>分数下限（≥）<input data-f="min_score" type="number" min="0" max="10" step="0.5" value="${esc(f.min_score || "")}"></label>
      <label>分数上限（≤）<input data-f="max_score" type="number" min="0" max="10" step="0.5" value="${esc(f.max_score || "")}"></label>
      <label>门槛${_fsel("pass", f.pass, passOpts)}</label>
      <label>图片${_fsel("has_img", f.has_img, imgOpts)}</label>
      <label>路由${_fsel("route", f.route, routeOpts)}</label>
      <label>时间${_fsel("days", f.days, dayOpts)}</label>
    </div>
    <div class="ffoot">
      <span class="fhint">分类 / 来源群选项按当前候选池统计</span>
      <button class="btn sm ghost" type="button" data-fact="reset">清空条件</button>
      <button class="btn sm primary" type="button" data-fact="apply">应用筛选</button>
    </div>`;
}

function qFilterPopHtml() {
  const f = S.qFilter || {};
  const items = S.qItems || [];
  const cnt = (fn) => {
    const m = new Map();
    items.forEach((it) => {
      const v = fn(it);
      if (v !== "" && v != null) m.set(String(v), (m.get(String(v)) || 0) + 1);
    });
    return Array.from(m.entries()).sort((a, b) => b[1] - a[1]);
  };
  const kindLb = { porn: "色情", sexual: "色情", gore: "血腥暴力", blood: "血腥暴力",
    violence: "暴力", politics: "政治", minor: "涉未成年", minor_suspect: "涉未成年嫌疑",
    suggestive: "性暗示", other: "其他" };
  const kindOpts = [["", "全部敏感类别"], ...cnt((it) => it.sensitive_kind).map(([v, c]) =>
    [v, `${kindLb[v] || v}（${c}）`])];
  const rmap = new Map();
  items.forEach((it) => {
    if (it.block_reason) {
      const v = String(it.block_reason);
      if (!rmap.has(v)) rmap.set(v, it.block_label || v);
    }
  });
  const reasonOpts = [["", "全部拦截原因"], ...Array.from(rmap.entries()).map(([v, lb]) => [v, lb])];
  const grpOpts = [["", "全部来源群"], ...cnt((it) => (it.group_id ? String(it.group_id) : "")).map(([v, c]) => {
    const hit = items.find((it) => String(it.group_id) === v);
    return [v, `${(hit && hit.group_name) || v}（${c}）`];
  })];
  const stOpts = [["", "全部类型"], ["quarantined", "隔离待处理"], ["staged", "仅中转"], ["blocked", "已拦截"]];
  const dayOpts = [["", "不限时间"], ["1", "今天"], ["3", "近 3 天"], ["7", "近 7 天"], ["30", "近 30 天"]];
  return `<div class="fhead"><b>筛选隔离区条目</b><span class="fhint">在当前已读取的 ${items.length} 条里筛选，可与刷新配合</span></div>
    <div class="fgrid">
      <label>类型${_fsel("status", f.status, stOpts)}</label>
      <label>敏感类别${_fsel("kind", f.kind, kindOpts)}</label>
      <label>拦截原因${_fsel("reason", f.reason, reasonOpts)}</label>
      <label>来源群${_fsel("group", f.group, grpOpts)}</label>
      <label>发送者（昵称 / QQ号）<input data-f="sender" type="text" value="${esc(f.sender || "")}" placeholder="如：大肥鱼 或 12345678901（完整QQ号也能搜）"></label>
      <label>时间${_fsel("days", f.days, dayOpts)}</label>
      <label style="grid-column:1 / -1">内容关键词（正文 / OCR / 判定依据 / 原因）<input data-f="kw" type="text" value="${esc(f.kw || "")}" placeholder="如：引流 或 关键词"></label>
    </div>
    <div class="ffoot">
      <span class="fhint">筛选只影响本页显示，不删除任何条目</span>
      <button class="btn sm ghost" type="button" data-fact="reset">清空条件</button>
      <button class="btn sm primary" type="button" data-fact="apply">应用筛选</button>
    </div>`;
}

/* 加入模型准确性测试样本库（单条或勾选批量）。expect: true=应转 / false=不应转 */
async function benchAdd(cids, expect, label) {
  const ids = (cids || []).map((x) => Number(x)).filter(Boolean);
  if (!ids.length) {
    toast("先勾选条目", "warn", "勾选候选 / 隔离区条目后，再点「加入跑测」按钮", 3500);
    return null;
  }
  const lab = String(label || "") || (expect ? "应当转" : "不应转");
  try {
    const r = await api("/api/bench", {
      method: "POST",
      body: JSON.stringify({ action: "add", cids: ids, expect: !!expect, label: lab }),
    });
    if (r.ok === false) { toast("加入跑测失败", "err", r.error || "", 6000); return null; }
    let msg = r.message || "";
    if ((r.skipped || []).length) {
      msg += "；" + r.skipped.slice(0, 4).map((x) => `#${x.cid} ${x.reason}`).join("；");
    }
    toast(`已加入跑测（${lab}）`, "ok", msg, 4800);
    if (S.bench) loadBench(false); else S.bench = null;   // 下次进页面重新拉
    return r;
  } catch (e) {
    toast("加入跑测失败", "err", String((e && e.message) || e), 6000);
    return null;
  }
}

/* ==================================================================
   2027-01-02 模型准确性测试页（样本回测：云端模型 / 本地 VLM / 两者对比）
   ================================================================== */
async function loadBench(showErr) {
  try {
    S.bench = await api("/api/bench");
  } catch (e) {
    if (showErr && !S.bench) {
      S.bench = { samples: [], models: [], counts: {}, state: {}, error: String((e && e.message) || e) };
    }
  }
  // 选中的模型存档不存在了（删了 / 换了模型）→ 默认选最近跑过的那个
  const ms = (S.bench && S.bench.models) || [];
  if (!S.benchModel || !ms.some((m) => m.key === S.benchModel)) {
    S.benchModel = ms.length ? ms[0].key : null;
  }
  if (S.tab === "bench") renderBenchPage();
  scheduleBenchPoll();
}

function scheduleBenchPoll() {
  clearTimeout(S.benchTimer || 0);
  S.benchTimer = 0;
  const st = (S.bench && S.bench.state) || {};
  if (!st.running) return;
  S.benchTimer = setTimeout(() => { loadBench(false); }, 1300);
}

function _benchStats(samples, key) {
  let n = 0, pass = 0, match = 0, miss = 0, leak = 0, err = 0, ms = 0, imp = 0, reg = 0;
  (samples || []).forEach((s) => {
    const r = key ? ((s.model_results || {})[key]) : null;
    if (!r) return;
    n += 1;
    if (r.error) {
      err += 1;
    } else {
      if (r.passed) pass += 1;
      if (r.match) match += 1;
      else if (s.expect) miss += 1; else leak += 1;
    }
    ms += Number(r.elapsed_ms || 0);
    const p = r.prev;
    if (p && !p.error && !r.error && !!p.passed !== !!r.passed) {
      if (r.passed) imp += 1; else reg += 1;
    }
  });
  return { n, pass, match, miss, leak, err, ms: n ? Math.round(ms / n) : 0, imp, reg };
}

function _benchKpi(label, st, rel) {
  if (!st.n) {
    return `<div class="bench-kpi"><b>${esc(label)}</b><br><span class="bench-note">还没跑过（选引擎后点「开始跑测」）</span></div>`;
  }
  const rate = Math.round((st.match / st.n) * 100);
  const relLine = (rel && rel.n)
    ? `<span class="bench-note">相关判定：逐条判准 <b>${rel.ok}/${rel.n}</b>${rel.rate != null ? `（${rel.rate}%）` : ""} —— 拆开 + 混入不相关内容的相关性组探针</span><br>`
    : "";
  return `<div class="bench-kpi">
    <b>${esc(label)}</b> <span class="bench-note">已测 ${st.n} 条 · 平均 ${st.ms}ms</span><br>
    <span class="kbig">${rate}%</span> <span>符合期望</span>
    （通过 ${st.pass} · 误杀 <span class="${st.miss ? "kbad" : ""}">${st.miss}</span> · 误放 <span class="${st.leak ? "kbad" : ""}">${st.leak}</span>${st.err ? ` · <span class="kbad">出错 ${st.err}</span>` : ""}）<br>
    ${relLine}<span class="bench-note">符合期望 = 期望应转的判过线 / 期望不应转的没判过线。${(st.imp || st.reg) ? `较同一模型上次跑测：<span class="kimpr">↑${st.imp}</span> <span class="kregr">↓${st.reg}</span>` : ""}</span>
  </div>`;
}

/* 相关性判定准确率：样本级（多图样本的整组探针）+ 相关性组（拆开+混入逐条探针）合并 */
function _benchRelStats(samples, groups, key) {
  let n = 0, ok = 0;
  (samples || []).forEach((s) => {
    const r = key ? ((s.model_results || {})[key]) : null;
    if (!r || !r.rel || r.rel.error || s.expect_rel == null) return;
    n += 1;
    if (r.rel.verdict === !!s.expect_rel) ok += 1;
  });
  (groups || []).forEach((g) => {
    const r = key ? ((g.results || {})[key]) : null;
    if (!r || r.error) return;
    n += Number(r.n || 0);
    ok += Number(r.ok || 0);
  });
  return { n, ok, rate: n ? Math.round((ok / n) * 100) : null };
}

function _benchShortName(model) {
  const s = String(model || "");
  const base = s.replace(/\\/g, "/").split("/").filter(Boolean).pop() || s;
  return base || "（未记录模型名）";
}

function _benchCell(r, expect) {
  if (!r) return `<span class="bench-note">— 未测</span>`;
  if (r.error) {
    return `<div class="bench-res"><div class="rl1"><span class="bench-pill err">出错</span></div><div class="rwhy">${esc(r.error)}</div></div>`;
  }
  const pass = !!r.passed;
  const good = (pass === !!expect);
  const rel = good ? (expect ? "符合·应当转过线" : "符合·不应转没过") : (expect ? "误杀·应当转没过" : "误放·不应转过线");
  let delta = "";
  if (r.prev && !r.prev.error && !!r.prev.passed !== pass) {
    delta = pass
      ? `<span class="bench-delta up" title="上次没过（${esc(String(r.prev.score))} 分）→ 这次通过">↑ 进步</span>`
      : `<span class="bench-delta down" title="上次通过（${esc(String(r.prev.score))} 分）→ 这次没过">↓ 退步</span>`;
  }
  const fixPill = r.cat_fixed
    ? `<span class="bench-pill fix" title="模型判成「${esc(r.category || "?")}」，你把期望分类更正为「${esc(r.cat_user || "")}」；过线按更正后分类的门槛算（门槛 ${esc(String(r.floor))}）">改判</span>`
    : "";
  let relPill = "";
  if (r.rel) {
    if (r.rel.error) {
      relPill = `<span class="bench-pill err" title="相关性探针：${esc(r.rel.error)}">相关?失败</span>`;
    } else {
      const v = !!r.rel.verdict;
      const g2 = (r.expect_rel == null) ? null : (v === !!r.expect_rel);
      relPill = `<span class="bench-pill${g2 == null ? "" : g2 ? " ok" : " bad"}" title="整组相关性探针：模型判${v ? "相关/成套" : "不相关"}${r.rel.why ? "；" + esc(r.rel.why) : ""}${g2 == null ? "" : g2 ? "；与你的期望一致 ✓" : "；与你的期望相反 ✗"}">${v ? "判相关" : "判不相关"}${g2 == null ? "" : g2 ? " ✓" : " ✗"}</span>`;
    }
  }
  const when = r.at ? String(r.at).slice(5, 16) : "";
  return `<div class="bench-res">
    <div class="rl1">
      <span class="bench-pill ${good ? "ok" : "bad"}">${rel}</span>
      <b>${esc(r.category || "?")} ${esc(String(r.score))}分</b>${delta}${fixPill}
    </div>
    ${relPill ? `<div class="rl1">${relPill}</div>` : ""}
    <div class="rwhy">门槛 ${r.floor != null ? Number(r.floor).toFixed(1) : "?"} · ${r.elapsed_ms || 0}ms${r.model ? ` · <span title="${esc(r.model)}">${esc(shortModel(r.model))}</span>` : ""}${when ? " · " + esc(when) : ""}</div>
    ${r.reason ? `<div class="rwhy" title="${esc(r.reason)}">${esc(String(r.reason).slice(0, 90))}</div>` : ""}
  </div>`;
}

function _benchRow(s, selKey, multi, selKeys, models) {
  const exp = !!s.expect;
  const imgs = s.images || [];
  const thumbs = imgs.length
    ? `<div class="bench-thumbs">${imgs.slice(0, 4).map((m) =>
        `<img src="/api/bench_img?cid=${encodeURIComponent(s.cid)}&i=${m.i}&w=160" data-full="/api/bench_img?cid=${encodeURIComponent(s.cid)}&i=${m.i}" alt="图 ${m.i + 1}" loading="lazy">`).join("")}${
        imgs.length > 4 ? `<span class="bench-note">+${imgs.length - 4}</span>` : ""}</div>`
    : `<div class="bench-note">（无图）</div>`;
  const txt = String(s.text || "").trim() || (s.forward_summary ? `[合并转发] ${s.forward_summary}` : "")
    || (s.ocr_text ? `OCR：${s.ocr_text}` : "（只有图，没有文字）");
  const cur = s.current_model_verdict || {};
  const curSt = cur.status ? (BENCH_STATUS_ZH[cur.status] || cur.status) : "";
  const curTxt = (cur.category || cur.score != null)
    ? `<div class="bench-src" title="入库时线上模型的判定：${esc(String(cur.category || "?"))} ${esc(String(cur.score == null ? "?" : cur.score))} 分${curSt ? " · " + esc(curSt) + "（" + esc(cur.status) + "）" : ""}">入库当时：${esc(cur.category || "?")} ${esc(String(cur.score == null ? "?" : cur.score))}分${curSt ? " · " + esc(curSt) : ""}</div>`
    : "";
  const cats = (S.bench && S.bench.categories) || [];
  const catSel = cats.length
    ? `<select class="bench-cat-sel" data-bcat title="期望分类：你认为它该归哪类（可更正模型的分类）。设了之后判过线按这个分类的门槛算，模型判成别的分类会标「改判」">
        <option value="">分类不限</option>
        ${cats.map((c) => `<option value="${esc(c)}"${c === s.expect_category ? " selected" : ""}>${esc(c)}</option>`).join("")}
      </select>`
    : "";
  const relBtns = (imgs.length >= 2)
    ? `<div class="bench-rel" title="相关性期望：≥2 图的样本可标「相关/成套」或「不相关」；标了之后本地跑测会顺带用相关性探针实测比对">
        <button class="btn xs ghost${s.expect_rel === true ? " on-yes" : ""}" data-brel="1" type="button">相关</button>
        <button class="btn xs ghost${s.expect_rel === false ? " on-no" : ""}" data-brel="0" type="button">不相关</button>
        ${s.expect_rel != null ? `<button class="btn xs ghost" data-brel="clear" type="button" title="清除相关性期望">×</button>` : ""}
      </div>`
    : "";
  let resCell;
  if (multi) {
    resCell = (selKeys || []).map((k) => {
      const mm = (models || []).find((x) => x.key === k);
      return `<div class="bm-res"><div class="bm-res-name" title="${esc(mm ? mm.model : k)}">${esc((mm ? mm.engine_label : "") + " · " + shortModel(mm ? mm.model : k))}</div>${_benchCell((s.model_results || {})[k], exp)}</div>`;
    }).join("") || `<span class="bench-note">在上方模型条勾选要对比的模型</span>`;
  } else {
    resCell = _benchCell((s.model_results || {})[selKey], exp);
  }
  const ops = multi
    ? `<div class="bench-ops"><button class="btn xs danger" data-bdel type="button" title="从样本库删除（连同复制的图片与各模型结果）">删除</button></div>`
    : `<div class="bench-ops">
        <button class="btn xs ghost" data-brerun type="button" title="只用当前选中的引擎重跑这一条">重跑</button>
        <button class="btn xs danger" data-bdel type="button" title="从样本库删除（连同复制的图片）">删除</button>
      </div>`;
  return `<tr data-cid="${esc(String(s.cid))}">
    <td class="bsel-td"><input type="checkbox" class="bsel" data-cid="${esc(String(s.cid))}" title="勾选这条样本；勾选后上方出现批量操作条"${(S.benchSel && S.benchSel.has(String(s.cid))) ? " checked" : ""}></td>
    <td><b>#${esc(String(s.cid))}</b><div class="bench-note">${esc(s.added_at || "")}</div></td>
    <td class="bench-samp">
      <div class="bench-text" title="点击展开 / 收起全文">${esc(txt)}</div>
      ${thumbs}
      ${curTxt}
    </td>
    <td>
      <div class="bench-exp">
        <button class="btn xs ghost${!exp ? " on-no" : ""}" data-bexp="0" type="button" title="把期望改为「不应转」：你认为模型不该判它过线">不应转</button>
        <button class="btn xs ghost${exp ? " on-yes" : ""}" data-bexp="1" type="button" title="把期望改为「应当转」：你认为模型该判它过线">应当转</button>
      </div>
      ${catSel}
      ${relBtns}
      ${s.expect_note ? `<div class="bench-note" style="margin-top:3px">${esc(s.expect_note)}</div>` : ""}
    </td>
    <td>${resCell}</td>
    <td>${ops}</td>
  </tr>`;
}

/* ---- 样本列表：搜索 / 来源筛选 / 滚动触底动态载入（2027-01-02）---- */
function _benchRowsLine() {
  const el = document.getElementById("bench-rows-line");
  if (el) el.textContent = `已显示 ${(S.benchRows || []).length} / 共 ${S.benchRowsTotal || 0} 条`
    + (S.benchRowsDone ? "" : " · 向下滚动自动加载");
}

async function benchLoadRows(reset, opts) {
  opts = opts || {};
  if (S._benchRowsBusy) { S._benchRowsQueued = reset; return; }
  S._benchRowsBusy = true;
  try {
    if (reset) { S.benchPage = 0; S.benchRowsDone = false; }
    const r = await api("/api/bench", { method: "POST", body: JSON.stringify({
      action: "samples_page", q: S.benchQ || "", src: S.benchSrc || "all",
      page: S.benchPage || 0, size: 30 }) });
    if (r.ok === false) throw new Error(r.error || "读取失败");
    const rows = r.rows || [];
    S.benchRows = reset ? rows : (S.benchRows || []).concat(rows);
    S.benchRowsDone = !r.has_more;
    S.benchRowsTotal = r.total || 0;
    S.benchPage = (S.benchPage || 0) + 1;
    const ctx = S._btCtx || {};
    const tb = document.getElementById("bench-tbody");
    if (tb && document.contains(tb)) {
      const html = rows.map((s) => _benchRow(s, ctx.selKey, ctx.multi, ctx.selKeys, ctx.models)).join("");
      if (reset) tb.innerHTML = html; else tb.insertAdjacentHTML("beforeend", html);
      tb.querySelectorAll("tr[data-cid]").forEach((tr) => _bindBenchRow(tr, ctx));
      tb.querySelectorAll(".bench-text").forEach((el2) => { el2.onclick = () => el2.classList.toggle("open"); });
      tb.querySelectorAll(".bench-thumbs img").forEach((im) => {
        im.onclick = (e) => { e.stopPropagation(); qLightbox(im.dataset.full, im.alt); };
      });
      tb.querySelectorAll(".bsel").forEach((cb) => {
        cb.onchange = () => {
          if (!S.benchSel) S.benchSel = new Set();
          if (cb.checked) S.benchSel.add(cb.dataset.cid); else S.benchSel.delete(cb.dataset.cid);
          _benchSelBarUi();
        };
      });
    }
    const sen = document.getElementById("bench-sentinel");
    if (sen) sen.hidden = S.benchRowsDone;
    const emp = document.getElementById("bench-rows-empty");
    if (emp) emp.hidden = S.benchRowsTotal !== 0;
    _benchRowsLine();
  } catch (e) {
    if (opts.showErr) toast("样本读取失败", "err", String((e && e.message) || e), 5000);
  } finally {
    S._benchRowsBusy = false;
    if (S._benchRowsQueued) { const q = S._benchRowsQueued; S._benchRowsQueued = false; benchLoadRows(q, opts); }
  }
}

function _benchRowsUi() {
  _benchRowsLine();
  const sen = document.getElementById("bench-sentinel");
  if (sen) {
    sen.hidden = !!S.benchRowsDone;
    if (!S._benchIO) {
      S._benchIO = new IntersectionObserver((ents) => {
        ents.forEach((en) => { if (en.isIntersecting && !S.benchRowsDone) benchLoadRows(false); });
      }, { rootMargin: "120px" });
    }
    S._benchIO.disconnect();
    S._benchIO.observe(sen);
  }
  const bq = document.getElementById("bench-q");
  if (bq && !bq._bnd) {
    bq._bnd = true;
    let _t = 0;
    bq.oninput = () => {
      clearTimeout(_t);
      _t = setTimeout(() => { S.benchQ = (bq.value || "").trim(); benchLoadRows(true); }, 350);
    };
  }
  const chips = document.getElementById("bench-src-chips");
  if (chips && !chips._bnd) {
    chips._bnd = true;
    chips.querySelectorAll("button").forEach((b) => {
      b.onclick = () => {
        S.benchSrc = b.dataset.src || "all";
        chips.querySelectorAll("button").forEach((x) => x.classList.toggle("on", x === b));
        benchLoadRows(true);
      };
    });
  }
  _benchSelUi();
}

/* ---- 样本表多选：勾选 → 批量标期望 / 建相关组 / 删除（2027-01-02）---- */
function _benchSelUi() {
  if (!S.benchSel) S.benchSel = new Set();
  const bar = document.getElementById("bench-sel-bar");
  const selAll = document.getElementById("bench-sel-all");
  const cbs = Array.from(document.querySelectorAll("#bench-tbody .bsel"));
  // 已删除/已滚走的 cid 清出去，保持勾选集合与当前列表一致
  const live = new Set(cbs.map((c) => String(c.dataset.cid)));
  S.benchSel.forEach((c) => { if (!live.has(c)) S.benchSel.delete(c); });
  cbs.forEach((c) => { c.checked = S.benchSel.has(String(c.dataset.cid)); });
  if (selAll) {
    selAll.checked = cbs.length > 0 && cbs.every((c) => c.checked);
    selAll.indeterminate = !selAll.checked && cbs.some((c) => c.checked);
    if (!selAll._bnd) {
      selAll._bnd = true;
      selAll.onchange = () => {
        if (!S.benchSel) S.benchSel = new Set();
        cbs.forEach((c) => {
          c.checked = selAll.checked;
          if (selAll.checked) S.benchSel.add(String(c.dataset.cid)); else S.benchSel.delete(String(c.dataset.cid));
        });
        _benchSelUi();
      };
    }
  }
  if (bar) {
    bar.hidden = S.benchSel.size === 0;
    const cnt = document.getElementById("bench-sel-count");
    if (cnt) cnt.textContent = `已勾选 ${S.benchSel.size} 条：`;
  }
}

function _benchSelBarBind() {
  const bar = document.getElementById("bench-sel-bar");
  if (!bar || bar._bnd) return;
  bar._bnd = true;
  const selArr = () => Array.from(S.benchSel || []).map(Number);
  const after = async (msg) => {
    S.benchSel = new Set();
    S._benchRowsStale = true;
    await loadBench(true);
    if (msg) toast("批量操作完成", "ok", msg, 4000);
  };
  bar.querySelectorAll("[data-bsel-exp]").forEach((b) => {
    b.onclick = async () => {
      const cids = selArr();
      if (!cids.length) return;
      const lab = b.dataset.bselExp;
      if (!window.confirm(`把勾选的 ${cids.length} 条样本期望批量改为「${lab}」？`)) return;
      let okN = 0, errN = 0;
      for (const cid of cids) {
        try {
          const r = await api("/api/bench", { method: "POST", body: JSON.stringify({ action: "set_expect", cid, expect: (lab === "应当转" || lab === "不应隔离"), label: lab }) });
          (r.ok === false) ? errN++ : okN++;
        } catch (e) { errN++; }
      }
      after(`成功 ${okN} 条${errN ? `，失败 ${errN} 条` : ""}（期望 → ${lab}）`);
    };
  });
  bar.querySelector("[data-bsel-rel]").onclick = async () => {
    const cids = selArr();
    if (cids.length < 2) return toast("至少勾 2 条样本", "warn", "相关性组至少要 2 名成员", 4000);
    if (!window.confirm(`把勾选的 ${cids.length} 条样本建成一个新的相关性测试组？\n\n· 成员默认都标「相关」（本来就属于这组的内容）\n· 要加不相关的诱饵：再勾选它们，用批量条上的「＋加入·混入」塞进这个组\n· 之后点「跑探针」测模型能不能逐条判准`)) return;
    try {
      const r = await api("/api/bench", { method: "POST", body: JSON.stringify({ action: "rel_group_add", cids }) });
      if (r.ok === false) return toast("建组失败", "err", r.error || "", 6000);
      S.benchSel = new Set();
      S._benchRowsStale = true;
      await loadBench(true);
      toast("建组成功", "ok", (r.message || "") + "；到「⛓ 相关性组」核对 / 跑探针", 6000);
    } catch (e) { toast("建组失败", "err", String((e && e.message) || e), 6000); }
  };
  const addToGroup = async (relVal) => {
    const cids = selArr();
    if (!cids.length) return;
    const sel = document.getElementById("bench-sel-grp");
    const gid = sel ? Number(sel.value) : 0;
    const opt = sel && sel.options && sel.options[sel.selectedIndex];
    const gname = opt ? opt.textContent : `组 #${gid}`;
    if (!gid) return toast("没有可用组", "warn", "先勾选 ≥2 条样本点「⛓ 建新组」建一个组", 4000);
    const lab = relVal ? "相关" : "混入";
    if (!window.confirm(`把勾选的 ${cids.length} 条样本加入「${gname}」，标为「${lab}」？\n\n· 已经在组里的不会重复加\n· 一组最多 8 名成员`)) return;
    try {
      const r = await api("/api/bench", { method: "POST", body: JSON.stringify({ action: "rel_group_members", gid, add_cids: cids, expect_rel: relVal }) });
      if (r.ok === false) return toast("加入失败", "err", r.error || "", 6000);
      S.benchSel = new Set();
      S._benchRowsStale = true;
      await loadBench(true);
      toast("已加入", "ok", `${r.message || ""}（新成员标「${lab}」）`, 6000);
    } catch (e) { toast("加入失败", "err", String((e && e.message) || e), 6000); }
  };
  bar.querySelectorAll("[data-bsel-grp]").forEach((b) => {
    b.onclick = () => addToGroup(b.dataset.bselGrp === "1");
  });
  bar.querySelector("[data-bsel-del]").onclick = async () => {
    const cids = selArr();
    if (!cids.length) return;
    if (!window.confirm(`删除勾选的 ${cids.length} 条样本？\n\n· 连同图片副本与各模型跑测结果一起删\n· 不影响候选 / 隔离区原条目`)) return;
    try {
      const r = await api("/api/bench", { method: "POST", body: JSON.stringify({ action: "delete", cids }) });
      if (r.ok === false) return toast("删除失败", "err", r.error || "", 6000);
      after(r.message || `已删除 ${cids.length} 条`);
    } catch (e) { toast("删除失败", "err", String((e && e.message) || e), 6000); }
  };
  bar.querySelector("[data-bsel-clear]").onclick = () => {
    S.benchSel = new Set();
    document.querySelectorAll("#bench-tbody .bsel").forEach((c) => { c.checked = false; });
    _benchSelUi();
  };
}

async function benchRunSubmit(body) {  try {
    const payload = Object.assign({ action: "run" }, body || {});
    const samples = (S.bench && S.bench.samples) || [];
    if ((payload.engine === "cloud" || payload.engine === "both") && !payload.cids && samples.length > 10) {
      if (!window.confirm(`用云端模型跑 ${samples.length} 条样本？\n\n· 每条都会真实请求一次云端 API，消耗配额 / token（不计入今日用量统计）\n· 样本多时耗时会比较长，建议先用「只重跑上次没达标的」或「指定样本重跑」\n\n确定开始？`)) return;
    }
    const r = await api("/api/bench", { method: "POST", body: JSON.stringify(payload) });
    if (r.ok === false) return toast("没法开始跑测", "err", r.error || "", 7000);
    toast("已开始跑测", "ok", r.message || "", 4000);
    S.benchModel = null;   // 跑完/跑的过程中默认切到这次新模型的存档（旧模型的结果还在列表里）
    S._benchRowsStale = true;
    await loadBench(true);
  } catch (e) {
    toast("跑测请求失败", "err", String((e && e.message) || e), 7000);
  }
}

const BENCH_HELP_KEY = "sc_bench_help_open";

/* 「入库当时」状态行的人话表：机器状态码直接亮出来谁也看不懂 */
const BENCH_STATUS_ZH = {
  rejected_low: "当时低分没转", rejected_dead: "当时低分丢弃", quarantined: "当时隔离",
  blocked: "已拦截", pending: "达标待投", published: "已投", staged: "已中转",
  expired: "过期未发", deferred: "等谷时精修", withdrawn: "已撤回",
  dup_target: "重复跳过", dup_pending: "重复待投", dup_store: "重复跳过", dup_text: "重复跳过",
  held_story: "整组不发", no_image: "图丢了",
};

function benchHelpOpen() {
  if (S.benchHelpOpen == null) {
    let v = "0";
    try { v = localStorage.getItem(BENCH_HELP_KEY) || "0"; } catch (e) {}
    S.benchHelpOpen = v === "1";
  }
  return !!S.benchHelpOpen;
}

function _benchModelChips(models, selKey, multiSel) {
  if (!models.length) {
    return `<span class="bench-note">还没有跑过的模型：选引擎后点「开始跑测」；换过模型 / 重跑都会各存一份，互不覆盖</span>`;
  }
  const multi = Array.isArray(multiSel);
  return models.map((m) => {
    const nm = shortModel(m.model);
    const on = multi ? (!multiSel || !multiSel.length || multiSel.includes(m.key)) : (m.key === selKey);
    return `<span class="bm-chip${on ? " on" : ""}" data-mkey="${esc(m.key)}" title="${esc(m.engine_label)} · ${esc(m.model || "")}（最近 ${esc(m.last_at || "")}）${multi ? " · 点击勾选 / 取消对比" : " · 点击切换查看"}">
      <span class="bm-eng">${esc(m.engine_label)}</span><b class="bm-name">${esc(nm)}</b>
      <span class="bm-meta">${m.n} 条${m.errors ? ` · 出错 ${m.errors}` : ""} · ${esc(String(m.last_at || "").slice(5, 16))}</span>
      <button type="button" class="bm-del" data-mdel title="删除这个模型在每条样本上的跑测结果（样本和其它模型都不受影响）">×</button>
    </span>`;
  }).join("");
}

function _benchLadderRows(samples, models, groups) {
  return models.map((m) => {
    const stt = _benchStats(samples, m.key);
    return Object.assign({}, m, { st: stt, rate: stt.n ? stt.match / stt.n : 0,
                                  rel: _benchRelStats(samples, groups, m.key) });
  }).sort((a, b) => ((b.st.n ? b.rate : -1) - (a.st.n ? a.rate : -1)) || (b.st.n - a.st.n));
}

function _benchLadderPop(rows) {
  return `<div class="ladder-head"><b>模型天梯榜</b>
      <span class="bench-note">按「符合期望率」排序（同率取测得多的），只列还没删除的存档；「相关判定」= 相关性组逐条探针的判准率；点一行切到该模型的存档查看</span>
      <button type="button" class="btn xs ghost" id="bench-ladder-close">关闭</button></div>
    <table class="ladder-table"><thead><tr>
      <th>#</th><th>引擎</th><th>模型</th><th>已测</th><th>符合期望</th><th>误杀</th><th>误放</th><th>出错</th><th>相关判定</th><th>最近跑测</th>
    </tr></thead><tbody>
    ${rows.map((x, i) => `<tr data-mkey="${esc(x.key)}"${x.st.n ? "" : ' class="dim"'}>
      <td>${i + 1}</td><td>${esc(x.engine_label)}</td>
      <td class="ladder-name" title="${esc(x.model || "")}">${esc(_benchShortName(x.model))}</td>
      <td>${x.st.n}</td><td>${x.st.n ? Math.round(x.rate * 100) + "%" : "—"}</td>
      <td>${x.st.miss}</td><td>${x.st.leak}</td><td>${x.st.err || 0}</td>
      <td title="相关性组逐条探针：拆开 + 混入不相关内容，判准 ${esc(String(x.rel ? x.rel.ok : 0))}/${esc(String(x.rel ? x.rel.n : 0))}">${(x.rel && x.rel.n) ? `${x.rel.ok}/${x.rel.n}（${x.rel.rate}%）` : "—"}</td>
      <td>${esc(String(x.last_at || "").slice(0, 16))}</td>
    </tr>`).join("")}</tbody></table>`;
}

/* ---- 批量导入样本（本地图片 / 原始消息） ---- */
function _benchImportPop() {
  return `<div class="imp-head"><b>批量导入样本</b>
      <span class="bench-note">导入后默认期望「应当转」，可逐条改；导入样本编号从 #10000000 起，与候选样本不混</span>
      <button type="button" class="btn xs ghost" id="bench-import-close">关闭</button></div>
    <div class="imp-sec">
      <b>① 本地图片（每张一条样本）</b>
      <input type="file" id="bench-imp-files" multiple accept="image/*">
      <div class="bench-note">支持 png / jpg / jpeg / gif / webp / bmp，单批最多 30 张；图片会复制一份进样本库，删样本时一起删。</div>
      <label class="imp-opt"><input type="checkbox" id="bench-imp-pj1" checked> 导入后用本地 VLM <b>初判</b>（分类 / 判分按跑测同一口径进模型存档，照着结果改期望、更正分类即可）</label>
      <button class="btn sm primary" id="bench-imp-go1" type="button">导入所选图片</button>
    </div>
    <div class="imp-sec">
      <b>② 从原始消息导入（图文混排 / 单条多图 / 合并卡 / 连发）</b>
      <textarea id="bench-imp-ids" rows="3" placeholder="消息 ID，多个用空格 / 逗号 / 换行分隔"></textarea>
      <div class="bench-note">消息 ID 从候选卡的「消息 xxx」、日志或 QQ 控制台都能拿到；内部编号和协议消息号都认。已拦截条目没有原文和图，导不了。多图消息<b>拆分</b>后每张一条（配文挂第一张），逐条标「应当转 / 不应转」；<b>不拆分</b>则整条一条（全部图同存），可以标「相关 / 不相关」测相关性。</div>
      <label class="imp-opt"><input type="checkbox" id="bench-imp-split" checked> 多图拆成单图样本（不勾 = 整条一条，可测相关性）</label>
      <label class="imp-opt"><input type="checkbox" id="bench-imp-pj2" checked> 导入后用本地 VLM 初判</label>
      <button class="btn sm primary" id="bench-imp-go2" type="button">导入</button>
    </div>`;
}

async function benchImportImages(fileList, prejudge) {
  const files = Array.prototype.slice.call(fileList || []).slice(0, 30);
  if (!files.length) return toast("没选图片", "warn", "先选要导入的图片文件", 4000);
  const btn = $("bench-imp-go1");
  if (btn) { btn.disabled = true; btn.textContent = "读取图片中…"; }
  try {
    const items = [];
    for (const f of files) {
      const b64 = await new Promise((res, rej) => {
        const r = new FileReader();
        r.onload = () => res(String(r.result).split(",")[1] || "");
        r.onerror = () => rej(new Error("读文件失败：" + f.name));
        r.readAsDataURL(f);
      });
      items.push({ name: f.name, b64 });
    }
    if (btn) btn.textContent = `导入 + 初判中（${items.length} 张）…`;
    const r = await api("/api/bench", { method: "POST", body: JSON.stringify({ action: "import_images", items, prejudge }) });
    if (r.ok === false) return toast("导入失败", "err", r.error || "", 7000);
    toast("导入完成", "ok", r.message || "", 6000);
    S._benchRowsStale = true;
    await loadBench(true);
  } catch (e) {
    toast("导入失败", "err", String((e && e.message) || e), 7000);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "导入所选图片"; }
  }
}

async function benchImportMessages(ids, split, prejudge) {
  if (!String(ids || "").trim()) return toast("没填消息 ID", "warn", "把要导的消息 ID 粘进来", 4000);
  const btn = $("bench-imp-go2");
  if (btn) { btn.disabled = true; btn.textContent = "导入中…"; }
  try {
    const r = await api("/api/bench", { method: "POST", body: JSON.stringify({ action: "import_messages", ids, split_multi: split, prejudge }) });
    const sk = (r.skipped || []).map((x) => `#${x.id}：${x.reason}`).join("；");
    if (r.ok === false) toast("导入失败", "err", (r.error || "") + (sk ? "；" + sk : ""), 9000);
    else toast("导入完成", "ok", (r.message || "") + (sk ? "；" + sk : ""), 8000);
    S._benchRowsStale = true;
    await loadBench(true);
  } catch (e) {
    toast("导入失败", "err", String((e && e.message) || e), 7000);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "导入"; }
  }
}

/* ---- 相关性测试组（拆开 + 混入不相关内容，逐条判准） ---- */
function _benchRelPop() {
  const groups = (S.bench && S.bench.rel_groups) || [];
  const gList = groups.length ? groups.map((g) => {
    const members = (g.members || []).map((m) => {
      let v = null;
      Object.keys(g.results || {}).forEach((k) => {
        const r = (g.results || {})[k];
        if (!r.error && r.verdicts && r.verdicts[String(m.cid)] != null) v = r.verdicts[String(m.cid)];
      });
      const good = (v != null) ? (v === m.expect_rel) : null;
      return `<span class="rel-mem" title="${esc(String(m.text || "（无文字）").slice(0, 120))}（${m.n_imgs || 0} 图）">
        <img class="rel-mem-thumb" src="/api/bench_img?cid=${encodeURIComponent(String(m.cid))}&i=0&w=80" loading="lazy" alt="" onerror="this.style.display='none'">
        <b>#${esc(String(m.cid))}</b>
        <button type="button" class="btn xs ghost${m.expect_rel ? " on-yes" : ""}" data-relmem="1" data-gid="${g.gid}" data-mcid="${m.cid}" title="标为「相关」：这是本组该有的内容（和组里其它内容是一回事）">相关</button>
        <button type="button" class="btn xs ghost${m.expect_rel === false ? " on-no" : ""}" data-relmem="0" data-gid="${g.gid}" data-mcid="${m.cid}" title="标为「混入」：故意塞进来的无关诱饵，模型应该识别出来">混入</button>
        <button type="button" class="btn xs ghost" data-relrm data-gid="${g.gid}" data-mcid="${m.cid}" title="从组里移出该成员（样本不受影响）">×</button>
        ${v != null
          ? `<span class="bench-pill ${good ? "ok" : "bad"}" title="模型逐条探针判${v ? "相关（属于这组）" : "混入（不相关）"}；${good ? "与你标的期望一致 ✓" : "与你标的期望相反 ✗"}">${v ? "判相关" : "判混入"}${good ? " ✓" : " ✗"}</span>`
          : `<span class="bench-note">未测</span>`}
      </span>`;
    }).join("");
    const results = Object.keys(g.results || {}).map((k) => {
      const r = (g.results || {})[k];
      if (r.error) return `<div class="rel-res"><span class="bench-note">「${esc(shortModel(k.split("|")[1] || k))}」探针失败：${esc(r.error)}</span></div>`;
      return `<div class="rel-res"><b>${esc(shortModel(k.split("|")[1] || k))}</b>
        <span class="bench-pill ${(r.rate || 0) >= 0.8 ? "ok" : "bad"}">逐条判准 ${r.ok}/${r.n}${r.rate != null ? `（${Math.round(r.rate * 100)}%）` : ""}</span>
        ${r.why ? `<span class="bench-note" title="${esc(r.why)}">依据：${esc(String(r.why).slice(0, 50))}</span>` : ""}
        <span class="bench-note">${esc(String(r.at || "").slice(5, 16))} · ${r.elapsed_ms || 0}ms</span></div>`;
    }).join("") || `<div class="bench-note">还没跑过探针：把诱饵标成「混入」，点「跑探针」</div>`;
    return `<div class="rel-card" data-gid="${g.gid}">
      <div class="rel-card-head"><b>${esc(g.name || "组 #" + g.gid)}</b>
        <span class="bench-note">${(g.members || []).length} 名成员 · ${esc(g.added_at || "")}</span>
        <span style="flex:1"></span>
        <button type="button" class="btn xs primary" data-relrun="${g.gid}" title="把组内成员（首图+配文）一起发给本地 VLM，逐条判「相关 / 混入」，按成员期望算准确率">跑探针</button>
        <button type="button" class="btn xs danger" data-reldel="${g.gid}" title="删除这个组（成员样本与它们的跑测结果不受影响）">删除</button></div>
      <div class="rel-members">${members}</div>
      ${results}
    </div>`;
  }).join("") : "";
  return `<div class="imp-head"><b>相关性测试组</b>
      <span class="bench-note">测模型能不能认出「谁和谁是一组」：本来就是一组的内容标「相关」，故意混进去的不相关内容标「混入」，跑探针逐条判，算判准率</span>
      <button type="button" class="btn xs ghost" id="bench-rel-close">关闭</button></div>
    <div class="rel-how">
      <b>怎么用：</b>
      ① <b>建组</b>——关掉这个弹窗，在下方样本表勾选 ≥2 条样本，点批量条上的「<b>⛓ 建新组</b>」（成员默认都标「相关」）；
      ② <b>加诱饵 / 加成员</b>——再勾选别的样本，在批量条的下拉里选一个已有组，点「<b>＋加入·混入</b>」（故意塞进去的无关内容）或「<b>＋加入·相关</b>」（补进组的内容）；
      ③ <b>核对 / 改标</b>——组卡片里每个成员都能点「相关 / 混入」来回改，点 × 移出；
      ④ <b>跑探针</b>——点组卡片上的「跑探针」，模型逐条判「相关 / 混入」，与你标的期望比对出判准率。
      <div class="bench-note" style="margin-top:4px">
      · <b>QQ 端</b>：QQ 里引用消息发「/加 4」= 相关、「/加 5」= 混入，会自动进常驻「<b>QQ导入</b>」组（没有组时自动创建），不用手动建组；这里能直接看到并继续管理。
      · <b>一个 #编号 = 一条内容</b>（一张图+配文 / 一段文字）。多图消息想逐条测，导入时选「拆分」每张一条；想整组测相关性就不拆分（全部图同存一条）。探针按成员逐条判，不会自动拆。
      · 探针只是<b>跑测专用压测</b>，线上没有独立的「相关性」输出；删组后成员样本与它们的跑测结果不受影响。</div>
    </div>
    ${groups.length ? gList : `<div class="rel-card"><span class="bench-note">还没有相关性组：关掉弹窗，到下面样本表勾选 ≥2 条样本，点批量条上的「⛓ 建新组」；或者在 QQ 里引用消息发「/加 4」相关、「/加 5」混入（会自动建常驻「QQ导入」组）。</span></div>`}`;
}

function _bindRelPop(rpop) {
  rpop.querySelectorAll("[data-relmem]").forEach((b) => {
    b.onclick = async () => {
      try {
        const r = await api("/api/bench", { method: "POST", body: JSON.stringify({ action: "rel_group_set", gid: Number(b.dataset.gid), cid: Number(b.dataset.mcid), expect_rel: b.dataset.relmem === "1" }) });
        if (r.ok === false) return toast("没改成", "err", r.error || "", 5000);
        _relPopRefresh();
      } catch (e) { toast("没改成", "err", String((e && e.message) || e), 5000); }
    };
  });
  rpop.querySelectorAll("[data-relrm]").forEach((b) => {
    b.onclick = async () => {
      try {
        const r = await api("/api/bench", { method: "POST", body: JSON.stringify({ action: "rel_group_members", gid: Number(b.dataset.gid), remove_cid: Number(b.dataset.mcid) }) });
        if (r.ok === false) return toast("没移出", "err", r.error || "", 5000);
        _relPopRefresh();
      } catch (e) { toast("没移出", "err", String((e && e.message) || e), 5000); }
    };
  });
  rpop.querySelectorAll("[data-relrun]").forEach((b) => {
    b.onclick = async () => {
      b.disabled = true; b.textContent = "探针中…";
      try {
        const r = await api("/api/bench", { method: "POST", body: JSON.stringify({ action: "rel_group_run", gid: Number(b.dataset.relrun) }) });
        if (r.ok === false) toast("探针失败", "err", r.error || "", 7000);
        else toast("探针完成", "ok", r.message || "", 5000);
        _relPopRefresh();
      } catch (e) { toast("探针失败", "err", String((e && e.message) || e), 7000); b.disabled = false; b.textContent = "跑探针"; }
    };
  });
  rpop.querySelectorAll("[data-reldel]").forEach((b) => {
    b.onclick = async () => {
      if (!window.confirm(`删除相关性组 #${b.dataset.reldel}？\n成员样本与它们的跑测结果不受影响。`)) return;
      try {
        const r = await api("/api/bench", { method: "POST", body: JSON.stringify({ action: "rel_group_delete", gid: Number(b.dataset.reldel) }) });
        if (r.ok === false) return toast("删除失败", "err", r.error || "", 5000);
        toast("已删除", "ok", r.message || "", 3000);
        _relPopRefresh();
      } catch (e) { toast("删除失败", "err", String((e && e.message) || e), 5000); }
    };
  });
}

async function _relPopRefresh() {
  try {
    S.bench = await api("/api/bench");
  } catch (e) { /* 静默：下次全量刷新兜底 */ }
  const rp = $("bench-rel-pop");
  if (rp && !rp.hidden) { rp.innerHTML = _benchRelPop(); _bindRelPop(rp); }
}

async function renderBenchPage() {
  const host = $("bench-page");
  if (!host) return;
  if (S.tab !== "bench") return;
  if (S.bench === null) {
    host.innerHTML = `<div class="callout">正在读模型准确性测试样本…</div>`;
    await loadBench(true);
    return;
  }
  const samples = S.bench.samples || [];
  const models = S.bench.models || [];
  const groups = S.bench.rel_groups || [];
  const counts = S.bench.counts || {};
  const lc = counts.labels || null;
  const st = S.bench.state || {};
  if (!["cloud", "local", "both", "multi"].includes(S.benchEngine)) S.benchEngine = "cloud";
  const engine = S.benchEngine;
  const multi = engine === "multi";
  const running = !!st.running;
  if (S.bench.error) {
    host.innerHTML = `<div class="callout warn">读取模型准确性测试数据失败：${esc(S.bench.error)}</div>`;
    return;
  }
  let selKey = S.benchModel;
  if (!selKey || !models.some((m) => m.key === selKey)) {
    selKey = models.length ? models[0].key : null;
    S.benchModel = selKey;
  }
  const selModel = models.find((m) => m.key === selKey) || null;
  const selName = selModel ? shortModel(selModel.model) : "";
  const selLabel = selModel ? `${selModel.engine_label} · ${selName}` : "选中模型";
  const sc = _benchStats(samples, multi ? null : selKey);
  const multiSel = (multi && Array.isArray(S.benchMultiSel) && S.benchMultiSel.length) ? S.benchMultiSel : (multi ? models.map((m) => m.key) : null);
  const selKeys = multi ? multiSel : [selKey];
  const helpOpen = benchHelpOpen();
  const nc = models.filter((m) => m.engine === "cloud").length;
  const nl = models.filter((m) => m.engine === "local").length;
  const tip = multi
    ? "多模型对比：不调任何引擎、不花 token，只在已跑过的模型存档之间并排对比；点上方模型条勾选 / 取消要对比的模型"
    : (engine === "cloud"
      ? "云端引擎：每条样本会真实请求云端 API，样本多时耗时且消耗配额；换云端模型后再跑，旧模型的结果仍保留"
      : (engine === "local"
        ? "本地引擎：不花 token，但每条要几秒，期间线上判定会变慢；换本地模型后再跑，旧模型的结果仍保留"
        : "对比引擎：同一批样本两套都跑，耗时与云端消耗翻倍；两套结果各存一份"));
  const prog = (running || st.done)
    ? `<div class="bprog">
        <div class="bench-pbar"><i style="width:${st.total ? Math.round((st.done / st.total) * 100) : 0}%"></i></div>
        <span>${running
          ? `正在跑测（${esc(String(st.engine || ""))}）· 当前 ${st.current_cid ? "#" + esc(String(st.current_cid)) : "准备中"} · 已完成 ${st.done}/${st.total} · 已用 ${st.elapsed_s || 0}s`
          : `上次跑测${st.stopped ? "已手动停止" : "完成"}：${st.done}/${st.total}${st.error ? " · 出错：" + esc(st.error) : ""}`}${st.model ? ` · 模型：<span title="${esc(st.model)}">${esc(shortModel(st.model))}</span>` : ""}</span>
      </div>`
    : "";
  const ladder = _benchLadderRows(samples, models, groups);
  const bestOf = (eng) => ladder.find((x) => x.engine === eng && x.st.n > 0) || null;
  const bc = bestOf("cloud"), bl = bestOf("local");
  const badge = lc
    ? `应当转 ${lc["应当转"] || 0} · 不应转 ${lc["不应转"] || 0} · 不应隔离 ${lc["不应隔离"] || 0} · 应当隔离 ${lc["应当隔离"] || 0}`
    : `应当转 ${counts.yes || 0} · 不应转 ${counts.no || 0}`;
  const bestLine = (x, tag) => x
    ? `<div><span class="bench-note">${tag}</span> <span title="${esc(x.model || "")}">${esc(shortModel(x.model))}</span> <b>${Math.round(x.rate * 100)}%</b> <span class="bench-note">符合期望 · 已测 ${x.st.n} 条${x.st.err ? ` · 出错 ${x.st.err}` : ""}</span></div>`
    : `<div><span class="bench-note">${tag}：还没跑出结果</span></div>`;
  const bestCard = (bc || bl)
    ? `<div class="bench-kpi bench-best"><b>最优模型</b> <button type="button" class="btn xs ghost" id="bench-ladder-btn">天梯榜 ▾</button><br>
        ${bestLine(bc, "云端")}${bestLine(bl, "本地 VLM")}</div>`
    : `<div class="bench-kpi"><b>最优模型</b><br><span class="bench-note">还没有模型跑出结果：选引擎跑一次后，这里会给出云端 / 本地各自最优，并有天梯榜入口</span></div>`;
  host.innerHTML = `
    <div class="cp-banner bench-banner">
      <h3>🧪 模型准确性测试 <span class="badge-sm">${counts.total || 0} 条样本 · ${badge}</span>
        <button type="button" class="btn xs ghost bh-toggle" id="bench-help-toggle" title="收起 / 展开用法与注意事项（状态会记住）">${helpOpen ? "收起说明 ▴" : "展开说明 ▾"}</button>
      </h3>
      <div class="bench-intro${helpOpen ? "" : " closed"}">把「模型判错了」或「判对了」的内容<b>存成样本并标期望</b>，换模型、改提示词、调门槛之后让模型按<b>线上同一套判定口径</b>重判一遍，看误判有没有变好；多个候选模型用同一批样本挨个跑，谁误杀少、误放少、符合期望比例高，数字见分晓——选模型不再凭感觉。
      期望分两条轴：<b>转发轴</b>（应当转 / 不应转 / 不应隔离 / 应当隔离——前两条管候选、后两条管隔离区）与<b>相关性轴</b>（相关 / 混入，测模型能不能认出谁和谁是一组）。收录途径三种：候选 / 隔离区卡片「加入跑测」、跑测页「⬆ 导入样本」（本地图片 / 原始消息）、QQ 端引用消息发「<b>/加 0~5</b>」（仅管理员，本地 VLM 在线自动初判、不在线云端代劳）。</div>
      ${helpOpen ? `<div class="bench-help">
        <div>
          <h4>期望怎么标（两条轴）</h4>
          <ul>
            <li><b>转发轴</b>（四选一）：候选区来的标 <b>应当转 / 不应转</b>；隔离区来的标 <b>不应隔离 / 应当隔离</b>。「不应隔离」= 你认为隔离错了、其实能发；「应当隔离」= 你认为隔离对了。判过线 = 分数达到当前门槛（max(全局 <code>score_threshold</code>, 分类 <code>min_score</code>)）且 <code>worth ≠ false</code>；期望「能发」的样本过线算符合，期望「不能发」的没过线算符合。</li>
            <li><b>相关性轴</b>（可叠加，不影响转发轴）：≥2 图样本可直接标 <b>相关 / 不相关</b>（行内按钮），本地跑测时用相关性探针实测整组；也可勾选样本用批量条「⛓ 建新组」建「相关性组」，成员默认标「相关」（本就是一组的内容），再勾选无关样本用「＋加入·混入」塞进组里当诱饵，跑探针逐条判准。天梯榜与 KPI 的「相关判定」列就是这两部分的判准率。QQ 端「/加 4 / /加 5」会自动进常驻「QQ导入」组（4=相关、5=混入）。</li>
            <li>期望分类可单独更正（行内下拉「分类不限」）：改过之后判过线按更正后分类的门槛重算，模型归错类会标「改判」。</li>
          </ul>
          <h4>怎么加样本（三种途径）</h4>
          <ol>
            <li><b>候选 / 隔离区</b>：卡片上点「加入跑测」，或勾选多条用顶部工具栏批量加；同一个 cid 再加一次 = 更新期望。</li>
            <li><b>跑测页导入</b>：工具栏「⬆ 导入样本」——本地图片每张一条；原始消息（图文混排 / 单条多图 / 合并卡 / 连发）按消息号导入，可拆分逐条测也可整条一条。导入后自动初判（本地 VLM 在线用本地；不在线用云端代劳，不计线上用量）。</li>
            <li><b>QQ 端指令</b>（仅管理员）：引用一条消息发「/加 选项」——<code>0.应当转 1.不应转 2.不应隔离 3.应当隔离 4.相关 5.混入</code>，例如「/加 1」。文件/视频不能加，链接分享卡片可以（自动抽标题摘要），单条多图整条收；本地 VLM 在线自动初判，不在线用云端代劳并在回执里说明。同一条消息重复加 = 更新期望。发「/加」不带选项会回用法。</li>
          </ol>
          <h4>样本粒度与拆分（一个编号 = 一条内容）</h4>
          <ul>
            <li>每个 <code>#编号</code> 就是一个<b>内容单元</b>：一张图（+配文/OCR）、一段文字，或多图整条——跑测按样本逐条跑，<b>不会自动再拆</b>。</li>
            <li>想把一条多图消息拆开逐条测：导入时选<b>「拆分」</b>（每张图一条，配文挂第一张）；想整组测相关性：选<b>「不拆分」</b>（全部图同存一条，可标「相关 / 不相关」）。QQ 端 /加 是整条收（不拆）。</li>
            <li>样本表左侧勾选框支持<b>多选批量</b>：批量改期望（四选一）、批量删除、建相关性组（「⛓ 建新组」）/ 把勾选样本加进已有相关性组（选组后「＋加入·混入 / ＋加入·相关」）；表头勾选框全选当前已加载的行。</li>
          </ul>
        </div>
        <div>
          <h4>怎么跑与看结果</h4>
          <ol>
            <li><b>选引擎</b>：<b>云端模型</b>（线上云端定稿链路，真实消耗 API 配额）/ <b>本地 VLM</b>（本机模型，与线上同一口径）/ <b>两者对比</b>（同一批各跑一遍看分歧）/ <b>多模型对比</b>（不跑测不花 token，把已跑过的多个模型存档并排比）。</li>
            <li><b>看结果</b>：每个跑过的模型结果<b>各存一份</b>（「已跑过的模型」条里切换查看）；每行显示「符合·应当转过线 / 符合·不应转没过 / 误杀 / 误放 / 出错」，并标出与<b>同一模型</b>上次相比的 ↑进步 / ↓退步。「最优模型」卡给出云端 / 本地各自最优，「天梯榜」看全部排行。</li>
            <li><b>找样本</b>：样本列表上方搜索框（空格分词联合查编号 / 文字 / OCR / 备注 / 期望 / 分类 / 模型名），来源 chips 一键筛出「面板收录 / QQ指令 / 原始消息 / 图片导入」；列表<b>滚动触底自动加载</b>下一批（左下角有已显示 / 总数计数）。</li>
          </ol>
          <h4>注意</h4>
          <ul>
            <li class="warn"><b>云端会真实消耗 API 配额</b>：云端跑测每条样本真实请求一次（带图算图片 token）；样本多时先「只重跑上次没达标的」或单条「重跑」控量。跑测不计入今日 token 用量统计。初判走云端代劳时同样不计数。</li>
            <li class="warn"><b>本地 VLM 跑测时线上判定会变慢</b>：面板与搬屎共用同一个本机模型服务，单线程逐条请求，每条几秒；可随时点「停止」，当前这条跑完即停。</li>
            <li><b>不影响线上</b>：跑测不写候选池、不发布、不改候选 / 隔离条目状态，只把结果记进样本库（按模型分开存档）。</li>
            <li>纯文字样本（无图）只能用云端模型跑，本地 VLM 判不了；已拦截条目没有原文和图，不能当样本（QQ 端导入也会拒收文件 / 视频）。</li>
            <li><b>样本列表</b>：删除样本连图片副本与各模型结果一起删，不影响候选 / 隔离区原条目；样本编号 #10000000 起为导入样本，与候选样本不混。</li>
          </ul>
        </div>
      </div>` : ""}
    </div>
    <div class="bench-bar">
      <div class="seg" id="bench-engine">
        <button type="button" data-engine="cloud" class="${engine === "cloud" ? "on" : ""}">云端模型</button>
        <button type="button" data-engine="local" class="${engine === "local" ? "on" : ""}">本地 VLM</button>
        <button type="button" data-engine="both" class="${engine === "both" ? "on" : ""}">两者对比</button>
        <button type="button" data-engine="multi" class="${multi ? "on" : ""}" title="不跑测、不花 token：勾选多个已跑过的模型，并排看每条样本各自的判定">多模型对比</button>
      </div>
      ${multi
        ? `<span class="bench-note">已勾选对比 ${selKeys.length} 个模型存档${selKeys.length ? "" : "（点上方模型条勾选）"}</span>`
        : `<label class="bench-scope"><input type="checkbox" id="bench-only-failed"${S.benchOnlyFailed ? " checked" : ""}>只重跑上次没达标的（没测过的也会跑）</label>
      <button class="btn sm primary" id="bench-start" type="button"${running || !samples.length ? " disabled" : ""}>${running ? "跑测中…" : "开始跑测"}</button>
      <button class="btn sm ghost" id="bench-stop" type="button"${running ? "" : " disabled"}>停止</button>`}
      <button class="btn sm ghost" id="bench-refresh" type="button">刷新</button>
      <button class="btn sm ghost" id="bench-import-open" type="button" title="批量导入样本：本地图片每张一条；原始消息（图文/多图/合并卡/连发）按消息号导入，可拆分逐条或整条一条">⬆ 导入样本</button>
      <button class="btn sm ghost" id="bench-rel-open" type="button" title="相关性测试组：把本就相关的内容拆开、混入不相关的，测模型能不能逐条判准哪些相关哪些是诱饵">⛓ 相关性组${groups.length ? `（${groups.length}）` : ""}</button>
      <span class="bench-tip">${esc(tip)}</span>
      ${prog}
    </div>
    <div class="bench-models">
      <span class="bm-lb">已跑过的模型</span>
      ${_benchModelChips(models, selKey, multi ? multiSel : undefined)}
    </div>
    <div class="bench-kpis">
      <div class="bench-kpi"><b>样本库</b> <span class="bench-note">${badge}</span><br>
        <span class="kbig">${counts.total || 0}</span> 条样本<br>
        <span class="bench-note">${multi
          ? "多模型对比模式：下面只显示勾选模型的已存档结果，不会重新跑测。"
          : `选中模型已测 ${sc.n} / ${counts.total || 0} 条。样本是「加样本」进来并标了期望的候选；删除样本会连同样本库里的图片副本一起删。`}</span></div>
      ${bestCard}
      ${multi
        ? selKeys.map((k) => {
            const mm = models.find((x) => x.key === k);
            return mm ? _benchKpi(`${mm.engine_label} · ${shortModel(mm.model)}`, _benchStats(samples, k), _benchRelStats(samples, groups, k)) : "";
          }).join("")
        : _benchKpi(selLabel, sc, _benchRelStats(samples, groups, selKey))}
      <div class="bench-kpi"><b>结果存档</b> <span class="bench-note">${models.length ? `已存档 ${models.length} 个模型（云端 ${nc} · 本地 ${nl}）` : "还没有存档"}</span><br>
        ${models.length
          ? "每个模型的结果单独保存：换模型 / 重跑不会覆盖别的模型；点上方模型名切换查看，点它右边的 × 删除该模型的全部结果。"
          : "跑过的模型（含以后换的云端 / 本地模型）会各自存档，随时切回来看。"}<br>
        <span class="bench-note">判过线口径不变：分数达当前门槛且 worth≠false</span></div>
    </div>
    <div class="bench-bar bench-rows-bar">
      <input id="bench-q" class="bq-input" type="text" placeholder="搜索样本：编号 / 文字 / OCR / 备注 / 期望 / 分类 / 模型名…（空格分词联合查）" value="${esc(S.benchQ || "")}">
      <span class="bench-src-chips" id="bench-src-chips">${[["all", "全部来源"], ["panel", "面板收录"], ["qq", "QQ指令"], ["raw", "原始消息"], ["image", "图片导入"]]
        .map(([v, t]) => `<button type="button" class="btn xs ghost${(S.benchSrc || "all") === v ? " on" : ""}" data-src="${v}">${t}</button>`).join("")}</span>
      <span class="bench-note" id="bench-rows-line"></span>
    </div>
    <div class="bench-bar bench-sel-bar" id="bench-sel-bar" hidden>
      <span class="bench-note" id="bench-sel-count"></span>
      <button type="button" class="btn xs ghost" data-bsel-exp="应当转" title="把勾选样本的期望批量改为「应当转」（你认为模型该判它们过线）">应当转</button>
      <button type="button" class="btn xs ghost" data-bsel-exp="不应转" title="把勾选样本的期望批量改为「不应转」（你认为模型不该判它们过线）">不应转</button>
      <button type="button" class="btn xs ghost" data-bsel-exp="应当隔离" title="批量标「应当隔离」（你认为当时隔离对了的隔离区样本）">应当隔离</button>
      <button type="button" class="btn xs ghost" data-bsel-exp="不应隔离" title="批量标「不应隔离」（你认为隔离错了、其实能发的隔离区样本）">不应隔离</button>
      <button type="button" class="btn xs ghost" data-bsel-rel title="把勾选样本（≥2 条）建成一个新的相关性测试组，成员默认都标「相关」；诱饵再勾选后加入标「混入」">⛓ 建新组</button>
      ${groups.length ? `<select id="bench-sel-grp" title="选一个已有的相关性组（把勾选样本加进去）">${groups.map((g) => `<option value="${g.gid}">${esc(g.name || "组 #" + g.gid)}（${(g.members || []).length}）</option>`).join("")}</select>
      <button type="button" class="btn xs ghost" data-bsel-grp="0" title="把勾选样本加进上面选中的组，标为「混入」（故意塞进去的无关诱饵）">＋加入·混入</button>
      <button type="button" class="btn xs ghost" data-bsel-grp="1" title="把勾选样本加进上面选中的组，标为「相关」（组内内容）">＋加入·相关</button>` : ""}
      <button type="button" class="btn xs danger" data-bsel-del title="删除勾选样本（连同图片副本与各模型结果）">删除选中</button>
      <button type="button" class="btn xs ghost" data-bsel-clear title="清空勾选">取消勾选</button>
    </div>
    <div class="bench-wrap" id="bench-rows-wrap">
      <table class="bench-table">
        <thead><tr><th class="bsel-td"><input type="checkbox" id="bench-sel-all" title="全选 / 全不选当前已加载的行"></th><th>#</th><th>样本（当时内容）</th><th>期望</th><th>结果 · ${multi ? `对比 ${selKeys.length} 个模型` : (selModel ? esc(selLabel) : "（还没跑过模型）")}</th><th>操作</th></tr></thead>
        <tbody id="bench-tbody"></tbody>
      </table>
      <div id="bench-sentinel" hidden style="height:1px"></div>
      <div class="callout" id="bench-rows-empty" hidden>样本库还是空的。到「候选队列」或「隔离区」的卡片上点「加入跑测」（也可以先勾选多条批量加入），或在 QQ 里引用消息发「/加 0~5」直接收录，再回到这里开始跑测。</div>
    </div>
    <div class="ladder-pop" id="bench-ladder" hidden></div>
    <div class="bench-pop" id="bench-import-pop" hidden></div>
    <div class="bench-pop" id="bench-rel-pop" hidden></div>
  `;
  const bht = $("bench-help-toggle");
  if (bht) bht.onclick = () => {
    S.benchHelpOpen = !helpOpen;
    try { localStorage.setItem(BENCH_HELP_KEY, S.benchHelpOpen ? "1" : "0"); } catch (e) {}
    renderBenchPage();
  };
  host.querySelectorAll("#bench-engine button").forEach((b) => {
    b.onclick = () => {
      S.benchEngine = b.dataset.engine;
      if (b.dataset.engine === "multi" && !(Array.isArray(S.benchMultiSel) && S.benchMultiSel.length)) S.benchMultiSel = null;
      renderBenchPage();
    };
  });
  const of = $("bench-only-failed");
  if (of) of.onchange = () => { S.benchOnlyFailed = of.checked; };
  const bs = $("bench-start");
  if (bs) bs.onclick = () => benchRunSubmit({ engine: S.benchEngine === "multi" ? "cloud" : S.benchEngine, only_failed: !!S.benchOnlyFailed });
  const bstop = $("bench-stop");
  if (bstop) bstop.onclick = async () => {
    try {
      const r = await api("/api/bench", { method: "POST", body: JSON.stringify({ action: "stop" }) });
      toast(r.ok ? "正在停止" : "停止失败", r.ok ? "ok" : "err", r.message || r.error || "", 4000);
    } catch (e) { toast("停止失败", "err", String((e && e.message) || e), 5000); }
  };
  const br = $("bench-refresh");
  if (br) br.onclick = () => loadBench(true);
  host.querySelectorAll(".bm-chip").forEach((chip) => {
    chip.onclick = (e) => {
      if (e.target && e.target.closest && e.target.closest(".bm-del")) return;
      const key = chip.dataset.mkey;
      if (multi) {
        let cur = (Array.isArray(S.benchMultiSel) && S.benchMultiSel.length) ? S.benchMultiSel.slice() : models.map((m) => m.key);
        cur = cur.includes(key) ? cur.filter((x) => x !== key) : cur.concat([key]);
        S.benchMultiSel = (cur.length === models.length) ? null : cur;   // 全选归 null
        renderBenchPage();
        return;
      }
      if (S.benchModel === key) return;
      S.benchModel = key;
      renderBenchPage();
    };
  });
  host.querySelectorAll(".bm-del").forEach((b) => {
    b.onclick = async (e) => {
      e.stopPropagation();
      const chip = b.closest(".bm-chip");
      const key = chip ? chip.dataset.mkey : "";
      const mm = models.find((x) => x.key === key);
      const nm = mm ? `${mm.engine_label} · ${_benchShortName(mm.model)}` : key;
      if (!window.confirm(`删除模型「${nm}」的跑测结果？\n\n· 删掉它在每条样本上存档的结果（${mm ? mm.n : "?"} 条）\n· 样本本身、其它模型的结果都不受影响；删了就没法再切回来看`)) return;
      try {
        const r = await api("/api/bench", { method: "POST", body: JSON.stringify({ action: "delete_model", key }) });
        if (r.ok === false) return toast("删除失败", "err", r.error || "", 5000);
        toast("已删除模型结果", "ok", r.message || "", 3500);
        S._benchRowsStale = true;
        if (S.benchModel === key) S.benchModel = null;
        if (Array.isArray(S.benchMultiSel)) S.benchMultiSel = S.benchMultiSel.filter((x) => x !== key);
        loadBench(true);
      } catch (err) { toast("删除失败", "err", String((err && err.message) || err), 5000); }
    };
  });
  const lb = $("bench-ladder-btn");
  const lpop = $("bench-ladder");
  if (lb && lpop) {
    lb.onclick = (e) => {
      e.stopPropagation();
      if (!lpop.hidden) { lpop.hidden = true; return; }
      lpop.innerHTML = _benchLadderPop(ladder);
      lpop.hidden = false;
      const lc2 = $("bench-ladder-close");
      if (lc2) lc2.onclick = (e2) => { e2.stopPropagation(); lpop.hidden = true; };
      lpop.querySelectorAll("tr[data-mkey]").forEach((tr) => {
        tr.onclick = () => {
          const key = tr.dataset.mkey;
          const mm = models.find((x) => x.key === key);
          if (!mm) return;
          S.benchEngine = mm.engine === "local" ? "local" : "cloud";
          S.benchModel = key;
          lpop.hidden = true;
          renderBenchPage();
        };
      });
    };
    document.addEventListener("click", (e) => {
      if (lpop.hidden) return;
      if (e.target && e.target.closest && e.target.closest("#bench-ladder")) return;
      if (e.target === lb) return;
      lpop.hidden = true;
    });
  }
  const bio = $("bench-import-open");
  const ipop = $("bench-import-pop");
  if (bio && ipop) {
    bio.onclick = (e) => {
      e.stopPropagation();
      const rp2 = $("bench-rel-pop");
      if (rp2) rp2.hidden = true;
      if (!ipop.hidden) { ipop.hidden = true; return; }
      ipop.innerHTML = _benchImportPop();
      ipop.hidden = false;
      const ic = $("bench-import-close");
      if (ic) ic.onclick = () => { ipop.hidden = true; };
      const g1 = $("bench-imp-go1");
      if (g1) g1.onclick = () => {
        const f = $("bench-imp-files");
        benchImportImages(f ? f.files : null, ($("bench-imp-pj1") || {}).checked !== false);
      };
      const g2 = $("bench-imp-go2");
      if (g2) g2.onclick = () => {
        const ta = $("bench-imp-ids");
        benchImportMessages(ta ? ta.value : "", ($("bench-imp-split") || {}).checked !== false,
                            ($("bench-imp-pj2") || {}).checked !== false);
      };
    };
    document.addEventListener("click", (e) => {
      if (ipop.hidden) return;
      if (e.target && e.target.closest && e.target.closest("#bench-import-pop")) return;
      if (e.target === bio || (e.target.closest && e.target.closest("#bench-import-open"))) return;
      ipop.hidden = true;
    });
  }
  const bro = $("bench-rel-open");
  const rpop = $("bench-rel-pop");
  if (bro && rpop) {
    bro.onclick = (e) => {
      e.stopPropagation();
      const ip2 = $("bench-import-pop");
      if (ip2) ip2.hidden = true;
      if (!rpop.hidden) { rpop.hidden = true; return; }
      rpop.innerHTML = _benchRelPop();
      rpop.hidden = false;
      _bindRelPop(rpop);
      const rc = $("bench-rel-close");
      if (rc) rc.onclick = () => { rpop.hidden = true; };
    };
    document.addEventListener("click", (e) => {
      if (rpop.hidden) return;
      if (e.target && e.target.closest && e.target.closest("#bench-rel-pop")) return;
      if (e.target === bro || (e.target.closest && e.target.closest("#bench-rel-open"))) return;
      rpop.hidden = true;
    });
  }
  S._btCtx = { selKey, multi, selKeys, models, running };
  const _tb = $("bench-tbody");
  if (_tb && !S._benchRowsStale) {
    _tb.innerHTML = (S.benchRows || []).map((s) => _benchRow(s, selKey, multi, selKeys, models)).join("");
  }
  if (S._benchRowsStale || S.benchRows == null) {
    S._benchRowsStale = false;
    benchLoadRows(true, { showErr: true });
  }
  host.querySelectorAll("tr[data-cid]").forEach((tr) => _bindBenchRow(tr, { running }));
  host.querySelectorAll(".bench-text").forEach((el2) => { el2.onclick = () => el2.classList.toggle("open"); });
  host.querySelectorAll(".bench-thumbs img").forEach((im) => {
    im.onclick = (e) => { e.stopPropagation(); qLightbox(im.dataset.full, im.alt); };
  });
  _benchRowsUi();
  _benchSelBarBind();
  scheduleBenchPoll();
}

/* 单行事件绑定（动态加载追加的行也走这里；2027-01-02 从 renderBenchPage 抽出） */
function _bindBenchRow(tr, ctx) {
  const running = !!(ctx && ctx.running);
  const cid = Number(tr.dataset.cid);
    const bcat = tr.querySelector("[data-bcat]");
    if (bcat) bcat.onchange = async () => {
      try {
        const r = await api("/api/bench", { method: "POST", body: JSON.stringify({ action: "set_category", cid, category: bcat.value }) });
        if (r.ok === false) return toast("没改成", "err", r.error || "", 5000);
        toast("期望分类已更正", "ok", r.message || "", 3500);
        S._benchRowsStale = true;
        loadBench(true);
      } catch (e) { toast("没改成", "err", String((e && e.message) || e), 5000); }
    };
    tr.querySelectorAll("[data-brel]").forEach((b) => {
      b.onclick = async () => {
        const rel = b.dataset.brel === "clear" ? null : (b.dataset.brel === "1");
        try {
          const r = await api("/api/bench", { method: "POST", body: JSON.stringify({ action: "set_rel", cid, rel }) });
          if (r.ok === false) return toast("没改成", "err", r.error || "", 5000);
          toast("相关性期望已更新", "ok", r.message || "", 3500);
          S._benchRowsStale = true;
          loadBench(true);
        } catch (e) { toast("没改成", "err", String((e && e.message) || e), 5000); }
      };
    });
    tr.querySelectorAll("[data-bexp]").forEach((b) => {
      b.onclick = async () => {
        try {
          const r = await api("/api/bench", {
            method: "POST",
            body: JSON.stringify({ action: "set_expect", cid, expect: b.dataset.bexp === "1" }),
          });
          if (r.ok === false) return toast("没改成", "err", r.error || "", 5000);
          toast("期望已改", "ok", r.message || "", 3000);
          S._benchRowsStale = true;
          loadBench(true);
        } catch (e) { toast("没改成", "err", String((e && e.message) || e), 5000); }
      };
    });
    const rerun = tr.querySelector("[data-brerun]");
    if (rerun) rerun.onclick = () => {
      if (running) return toast("正在跑测中", "warn", "等这一轮结束再单独重跑", 4000);
      benchRunSubmit({ engine: (S.benchEngine === "both" ? "both" : S.benchEngine), cids: [cid] });
    };
    const del = tr.querySelector("[data-bdel]");
    if (del) del.onclick = async () => {
      if (!window.confirm(`从样本库删除 #${cid}？\n\n· 只删样本库里的这条记录、图片副本和它在各模型下的结果\n· 不影响候选队列 / 隔离区里的原条目`)) return;
      try {
        const r = await api("/api/bench", { method: "POST", body: JSON.stringify({ action: "delete", cids: [cid] }) });
        if (r.ok === false) return toast("删除失败", "err", r.error || "", 5000);
        toast("已删除", "ok", r.message || "", 3500);
        S._benchRowsStale = true;
        loadBench(true);
      } catch (e) { toast("删除失败", "err", String((e && e.message) || e), 5000); }
    };
}

/* ---- 回到顶部（除实时日志页外，各页右下角悬浮按钮）----
   2027-01-02：参数页（pane-cp）与 本机模型页（pane-models）各自在页面右下角放
   **页内**按钮（跟随页面而非视口），绑到它们自己的滚动容器上；全局按钮对这两页隐藏。 */
(function () {
  const bt = document.createElement("button");
  bt.id = "backtop";
  bt.type = "button";
  bt.hidden = true;
  bt.innerHTML = "▲<br>顶部";
  bt.title = "回到本页顶部";
  bt.onclick = () => {
    const host = _backtopHost();
    if (host) host.scrollTo({ top: 0, behavior: "smooth" });
  };
  document.body.appendChild(bt);
  function _backtopHost() {
    const p = document.getElementById("pane-" + (S.tab || ""));
    if (!p) return null;
    if (!S._btHosts) S._btHosts = {};
    let h = S._btHosts[S.tab];
    if (h && document.contains(h)) return h;
    const cand = [p].concat(Array.prototype.slice.call(p.querySelectorAll("div")));
    h = cand.find((el) => {
      const ov = getComputedStyle(el).overflowY;
      return (ov === "auto" || ov === "scroll") && el.scrollHeight > el.clientHeight + 2;
    }) || p;
    S._btHosts[S.tab] = h;
    return h;
  }
  document.addEventListener("scroll", () => {
    if (S.tab === "log" || S.tab === "cp" || S.tab === "models") { bt.hidden = true; return; }
    const host = _backtopHost();
    bt.hidden = !(host && host.scrollTop > 260);
  }, true);
})();

/* ---- 页内右下角「▲ 顶部」（2027-01-02）----
   用户要的两个位置是「本地模型页」的左右两栏：右栏=本地模型参数、左栏=本机模型/体检/判图漏斗，
   两栏各自独立滚动 → 各放一个按钮贴各自栏的右下角。
   另：定制化内容处理策略页（pane-cp）内容在 #cp-page 里滚动，也给一个。
   （旧版把「参数页」误当成 pane-cp 且滚动容器写成 .config-body——那是左栏参数配置；
     models 页只认 #models（宽屏 overflow:hidden，真正滚的是 .lm-left/.lm-right）→ 两处都不显示，已修） */
(function () {
  function mkBtn(title) {
    const bt = document.createElement("button");
    bt.className = "pane-backtop";
    bt.type = "button";
    bt.hidden = true;
    bt.innerHTML = "▲<br>顶部";
    bt.title = title || "回到顶部";
    return bt;
  }
  const _scrollable = (el) => {
    if (!el) return false;
    const ov = getComputedStyle(el).overflowY;
    return (ov === "auto" || ov === "scroll") && el.scrollHeight > el.clientHeight + 2;
  };
  const _top = (el) => {
    if (!el) return;
    try { el.scrollTo({ top: 0, behavior: "smooth" }); } catch (e) { el.scrollTop = 0; }
  };
  // ---- 本地模型页：左栏 / 右栏各一个（窄屏单列整页滚动时用右侧兜底按钮）----
  const mpane = document.getElementById("pane-models");
  if (mpane) {
    const bL = mkBtn("回到本机模型栏顶部");
    const bR = mkBtn("回到本地模型参数栏顶部");
    const bM = mkBtn("回到本页顶部");
    mpane.appendChild(bL); mpane.appendChild(bR); mpane.appendChild(bM);
    // 把按钮贴到某一栏的右下角（相对 pane 定位；栏是滚动容器，其外框不随内容滚动，位置只在 resize 时变）
    const place = (bt, box) => {
      const pr = mpane.getBoundingClientRect(), r = box.getBoundingClientRect();
      bt.style.right = "auto";
      bt.style.left = Math.round(r.right - pr.left - 14 - 44) + "px";
      bt.style.bottom = Math.round(pr.bottom - r.bottom + 16) + "px";
    };
    mpane._btUpdate = () => {
      const L = mpane.querySelector(".lm-left"), R = mpane.querySelector(".lm-right"), M = mpane.querySelector("#models");
      if (!mpane.classList.contains("active")) { bL.hidden = bR.hidden = bM.hidden = true; return; }
      const lOk = _scrollable(L), rOk = _scrollable(R), mOk = _scrollable(M);
      if (lOk) place(bL, L); bL.hidden = !(lOk && L.scrollTop > 300);
      if (rOk) place(bR, R); bR.hidden = !(rOk && R.scrollTop > 300);
      bM.style.left = "auto"; bM.style.right = "14px"; bM.style.bottom = "16px";
      bM.hidden = !(mOk && M.scrollTop > 300);
    };
    bL.onclick = () => _top(mpane.querySelector(".lm-left"));
    bR.onclick = () => _top(mpane.querySelector(".lm-right"));
    bM.onclick = () => _top(mpane.querySelector("#models"));
  }
  // ---- 定制化内容处理策略页（pane-cp）：内容在 #cp-page 里滚 ----
  const cpane = document.getElementById("pane-cp");
  if (cpane) {
    const bt = mkBtn("回到页面顶部");
    cpane.appendChild(bt);
    cpane._btUpdate = () => {
      const sc = cpane.querySelector("#cp-page");
      bt.hidden = !(cpane.classList.contains("active") && _scrollable(sc) && sc.scrollTop > 300);
    };
    bt.onclick = () => _top(cpane.querySelector("#cp-page"));
  }
  function tick() {
    ["pane-models", "pane-cp"].forEach((id) => {
      const p = document.getElementById(id);
      if (p && p._btUpdate) { try { p._btUpdate(); } catch (e) {} }
    });
  }
  document.addEventListener("scroll", tick, true);
  window.addEventListener("resize", tick);
  setInterval(tick, 800);
  tick();
})();
