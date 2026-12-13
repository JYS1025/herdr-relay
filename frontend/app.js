"use strict";

const STATUS_LABEL = {
  working: "작업 중",
  blocked: "확인 필요",
  done: "완료",
  idle: "대기",
};

/* Terminal key labels the backend stores in English; the phone speaks Korean. */
const SYSTEM_KO = {
  "Approve (Enter)": "승인 (Enter) 전송됨",
  "Cancel (Esc)": "취소 (Esc) 전송됨",
  "Stop (Ctrl+C)": "중지 (Ctrl+C) 전송됨",
};

const CONN_LABEL = { online: "온라인", connecting: "연결 중", offline: "끊김", idle: "대기" };

const els = {
  app: document.querySelector(".app"),
  back: document.getElementById("backBtn"),
  title: document.getElementById("title"),
  subtitle: document.getElementById("subtitle"),
  listTitle: document.getElementById("listTitle"),
  listSubtitle: document.getElementById("listSubtitle"),
  conn: document.getElementById("conn"),
  connText: document.getElementById("connText"),
  theme: document.getElementById("themeBtn"),
  refresh: document.getElementById("refreshBtn"),
  filters: document.getElementById("filters"),
  chipBlocked: document.getElementById("chipBlocked"),
  listView: document.getElementById("listView"),
  chatView: document.getElementById("chatView"),
  agentList: document.getElementById("agentList"),
  empty: document.getElementById("empty"),
  messages: document.getElementById("messages"),
  newBadge: document.getElementById("newBadge"),
  approveHint: document.getElementById("approveHint"),
  approveCmd: document.getElementById("approveCmd"),
  quickBar: document.getElementById("quickBar"),
  composer: document.getElementById("composer"),
  composerWrap: document.querySelector(".composer-wrap"),
  input: document.getElementById("promptInput"),
  send: document.getElementById("sendBtn"),
  toast: document.getElementById("toast"),
};

const params = new URLSearchParams(location.search);
const storedToken = localStorage.getItem("relayToken") || "";
if (params.get("token")) {
  localStorage.setItem("relayToken", params.get("token"));
  params.delete("token");
  const query = params.toString();
  history.replaceState(null, "", location.pathname + (query ? "?" + query : "") + location.hash);
}

const state = {
  token: localStorage.getItem("relayToken") || storedToken,
  agents: [],
  current: null, // agent object
  roomId: null,
  messages: [],
  seenIds: new Set(),
  listWs: null,
  roomWs: null,
  listRetry: 0,
  roomRetry: 0,
  pingTimer: null,
  sending: false,
  autoScroll: true,
  unread: false,
  toastTimer: null,
  filter: "all",
  lastBubble: null,
  lastDay: null,
};

/* ------------------------------------------------------------------ utils */
function withToken(url) {
  if (!state.token) return url;
  return url + (url.includes("?") ? "&" : "?") + "token=" + encodeURIComponent(state.token);
}

function wsUrl(path) {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  return withToken(`${proto}//${location.host}${path}`);
}

async function api(path, options = {}) {
  const headers = Object.assign({ "Content-Type": "application/json" }, options.headers || {});
  if (state.token) headers["X-Relay-Token"] = state.token;
  const res = await fetch(path, { ...options, headers });
  let body = null;
  try {
    body = await res.json();
  } catch (_) {
    /* ignore */
  }
  if (!res.ok) {
    const detail = body && (body.detail || body.message || body.error);
    const err = new Error(detail || `HTTP ${res.status}`);
    err.status = res.status;
    err.code = body && body.error;
    throw err;
  }
  return body;
}

function setConn(status) {
  els.conn.className = "conn " + status;
  const label = CONN_LABEL[status] || status;
  // Always labelled: connection is never a bare colored dot.
  els.connText.textContent = label;
  els.conn.setAttribute("aria-label", "연결 상태: " + label);
  els.conn.title = label;
}

function toast(text, ms = 3200) {
  els.toast.textContent = text;
  els.toast.classList.remove("hidden");
  clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => els.toast.classList.add("hidden"), ms);
}

function fmtTime(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  return d.toLocaleTimeString("ko-KR", { hour: "2-digit", minute: "2-digit", hour12: false });
}

function fmtDay(ts) {
  const d = new Date(ts * 1000);
  const now = new Date();
  const midnight = (value) => new Date(value.getFullYear(), value.getMonth(), value.getDate()).getTime();
  const days = Math.round((midnight(now) - midnight(d)) / 86400000);
  if (days === 0) return "오늘";
  if (days === 1) return "어제";
  const weekday = ["일", "월", "화", "수", "목", "금", "토"][d.getDay()];
  return `${d.getMonth() + 1}월 ${d.getDate()}일 (${weekday})`;
}

/* Conversation-list timestamp: minute-granular inside the hour, date beyond it. */
function relTime(ts) {
  if (!ts) return "";
  const now = Date.now();
  const then = ts * 1000;
  const diff = Math.max(0, now - then);
  if (diff < 60000) return "방금";
  if (diff < 3600000) return Math.floor(diff / 60000) + "분";
  const d = new Date(then);
  const n = new Date(now);
  if (d.toDateString() === n.toDateString()) return fmtTime(ts);
  const midnight = (value) => new Date(value.getFullYear(), value.getMonth(), value.getDate()).getTime();
  const days = Math.round((midnight(n) - midnight(d)) / 86400000);
  if (days === 1) return "어제";
  if (days < 7) return days + "일 전";
  return `${d.getMonth() + 1}/${d.getDate()}`;
}

function initial(name) {
  return (name || "?").trim().charAt(0).toUpperCase();
}

function displayContent(msg) {
  if (msg.role === "system") return SYSTEM_KO[msg.content] || msg.content;
  return msg.content;
}

function lastLine(text) {
  if (!text) return "";
  const lines = String(text).split("\n").map((line) => line.trim()).filter(Boolean);
  const line = lines.length ? lines[lines.length - 1] : "";
  return line.length > 72 ? line.slice(0, 71) + "…" : line;
}

/* ------------------------------------------------------------------ theme */
function applyTheme(theme) {
  document.documentElement.setAttribute("data-theme", theme);
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", theme === "light" ? "#F2F2F7" : "#000000");
  if (els.theme) {
    els.theme.setAttribute("aria-label", theme === "light" ? "다크 테마로 전환" : "라이트 테마로 전환");
  }
}

els.theme.addEventListener("click", () => {
  const next = document.documentElement.getAttribute("data-theme") === "light" ? "dark" : "light";
  try {
    localStorage.setItem("relayTheme", next);
  } catch (_) {
    /* private mode: the choice just does not persist */
  }
  applyTheme(next);
});

/* ------------------------------------------------------------------- list */
const FILTERS = {
  all: () => true,
  blocked: (agent) => agent.status === "blocked",
  working: (agent) => agent.status === "working",
};

function previewOf(agent) {
  const raw = String(agent.preview_text || "").replace(/\s+$/, "");
  if (!raw.trim()) {
    return { text: agent.title || agent.cwd || agent.pane_id, time: agent.updated_at, empty: true };
  }
  const role = agent.preview_role;
  if (role === "user") {
    // your own prompt: it is a message, so show how it starts
    return { text: "나: " + raw.split("\n")[0], time: agent.preview_at, empty: false };
  }
  if (role === "system") {
    return { text: SYSTEM_KO[raw] || raw, time: agent.preview_at, empty: false };
  }
  // terminal output: the last line is what the agent currently sits on
  return { text: lastLine(raw) || raw.split("\n")[0], time: agent.preview_at, empty: false };
}

function renderAgents() {
  const agents = state.agents || [];
  const blocked = agents.filter((agent) => agent.status === "blocked");
  const visible = agents.filter(FILTERS[state.filter] || FILTERS.all);

  els.agentList.textContent = "";
  els.chipBlocked.textContent = String(blocked.length);
  els.chipBlocked.classList.toggle("hidden", blocked.length === 0);

  if (!visible.length) {
    showEmpty(
      agents.length
        ? state.filter === "blocked"
          ? "확인을 기다리는 에이전트가 없습니다."
          : "작업 중인 에이전트가 없습니다."
        : "표시할 에이전트가 없습니다.",
      agents.length ? "필터를 바꿔보세요." : "연구실 서버의 herdr 상태를 확인하세요."
    );
    if (!state.roomId) updateListHeader();
    return;
  }
  els.empty.classList.add("hidden");

  if (state.filter === "blocked") {
    els.agentList.appendChild(buildGroup("확인 필요", blocked));
  } else if (state.filter === "working") {
    els.agentList.appendChild(buildGroup("작업 중", visible));
  } else if (blocked.length) {
    els.agentList.appendChild(buildGroup("확인 필요", blocked));
    els.agentList.appendChild(
      buildGroup("다른 에이전트", visible.filter((agent) => agent.status !== "blocked"))
    );
  } else {
    els.agentList.appendChild(buildGroup("전체 에이전트", visible));
  }
  if (!state.roomId) updateListHeader();
}

function buildGroup(label, agents) {
  const group = document.createElement("section");
  group.className = "group";

  const head = document.createElement("h2");
  head.className = "group-head";
  head.textContent = label;
  const count = document.createElement("span");
  count.className = "group-count";
  count.textContent = String(agents.length);
  head.appendChild(count);

  const body = document.createElement("div");
  body.className = "group-body";
  for (const agent of agents) body.appendChild(buildRow(agent));

  group.append(head, body);
  return group;
}

const STATUS_ICON = {
  blocked: [
    ["circle", { cx: 12, cy: 12, r: 9 }],
    ["path", { d: "M12 7.4v5.4" }],
    ["path", { d: "M12 16.1v.01" }],
  ],
  working: [
    ["path", { d: "M20 12a8 8 0 1 1-2.34-5.66" }],
    ["path", { d: "M20 4.4V9h-4.6" }],
  ],
  done: [
    ["circle", { cx: 12, cy: 12, r: 9 }],
    ["path", { d: "m8.3 12.2 2.5 2.5 4.9-5.1" }],
  ],
  idle: [
    ["circle", { cx: 12, cy: 12, r: 9 }],
    ["path", { d: "M12 7.6V12l3 1.8" }],
  ],
};

function statusTag(status) {
  const tag = document.createElement("span");
  tag.className = "status-tag status-" + status;
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  for (const [name, attrs] of STATUS_ICON[status] || STATUS_ICON.idle) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", name);
    for (const key of Object.keys(attrs)) node.setAttribute(key, String(attrs[key]));
    svg.appendChild(node);
  }
  const text = document.createElement("span");
  text.textContent = STATUS_LABEL[status] || STATUS_LABEL.idle;
  tag.append(svg, text);
  return tag;
}

function buildRow(agent) {
  const status = agent.status || "idle";
  const row = document.createElement("button");
  row.type = "button";
  row.className = `agent-row status-${status}`;
  row.dataset.id = agent.id;
  row.addEventListener("click", () => openRoom(agent.id));

  const label = agent.display_name || agent.name || agent.pane_id;

  const avatar = document.createElement("span");
  avatar.className = "avatar";
  avatar.textContent = initial(label);

  const main = document.createElement("span");
  main.className = "row-main";

  const top = document.createElement("span");
  top.className = "row-top";
  const name = document.createElement("span");
  name.className = "agent-name";
  name.textContent = label;
  top.appendChild(name);
  if (agent.kind) {
    const kind = document.createElement("span");
    kind.className = "kind";
    kind.textContent = agent.kind;
    top.appendChild(kind);
  }
  const preview = previewOf(agent);
  const time = document.createElement("span");
  time.className = "row-time";
  time.textContent = relTime(preview.time);
  top.appendChild(time);

  const line = document.createElement("span");
  line.className = "row-preview";
  const sub = document.createElement("span");
  sub.className = "agent-sub" + (preview.empty ? " is-empty" : "");
  sub.textContent = preview.text;
  line.append(statusTag(status), sub);

  main.append(top, line);

  const chevron = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  chevron.setAttribute("class", "chevron");
  chevron.setAttribute("viewBox", "0 0 24 24");
  chevron.setAttribute("aria-hidden", "true");
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", "M9.5 5 16.5 12l-7 7");
  chevron.appendChild(path);

  row.append(avatar, main, chevron);
  return row;
}

function showEmpty(main, sub) {
  els.empty.textContent = "";
  els.empty.appendChild(document.createTextNode(main));
  const span = document.createElement("span");
  span.textContent = sub;
  els.empty.append(document.createElement("br"), span);
  els.empty.classList.remove("hidden");
}

function updateListHeader() {
  const total = state.agents.length;
  const blocked = state.agents.filter((agent) => agent.status === "blocked").length;
  let text = "연구실 서버 · herdr";
  if (total) {
    const working = state.agents.filter((agent) => agent.status === "working").length;
    const detail = blocked ? `확인 필요 ${blocked}` : working ? `작업 중 ${working}` : "확인 필요 없음";
    text = `${total}개 에이전트 · ${detail}`;
  }
  els.subtitle.textContent = text;
  if (els.listSubtitle) els.listSubtitle.textContent = text;
  syncListTitle();
}

/* The list's Large Title is the page title; the compact bar title only appears
   once it scrolls away. In chat the bar title always shows the agent name. */
function syncListTitle() {
  if (!els.listTitle) return;
  els.listTitle.textContent = els.title.textContent || "에이전트";
}

function syncListScroll() {
  if (!els.app) return;
  els.app.classList.toggle("list-scrolled", els.listView.scrollTop > 16);
}

async function loadAgents(showSpinner = false) {
  if (showSpinner) els.refresh.classList.add("is-busy");
  try {
    const data = await api("/api/agents?refresh=" + (showSpinner ? "true" : "false"));
    state.agents = data.agents || [];
    renderAgents();
  } catch (err) {
    if (!state.agents.length) {
      showEmpty("에이전트 목록을 불러오지 못했습니다.", err.message);
    }
    toast("목록 오류: " + err.message);
  } finally {
    els.refresh.classList.remove("is-busy");
  }
}

/* --------------------------------------------------------------- websocket */
function connectList() {
  if (state.listWs) return;
  setConn("connecting");
  let ws;
  try {
    ws = new WebSocket(wsUrl("/ws/agents"));
  } catch (err) {
    setConn("offline");
    return;
  }
  state.listWs = ws;
  ws.onopen = () => {
    state.listRetry = 0;
    if (!state.roomWs) setConn("online");
    clearInterval(state.pingTimer);
    state.pingTimer = setInterval(() => {
      if (ws.readyState === WebSocket.OPEN) ws.send("ping");
    }, 25000);
  };
  ws.onmessage = (event) => {
    let data;
    try {
      data = JSON.parse(event.data);
    } catch (_) {
      return;
    }
    if (data.type === "agents") {
      state.agents = data.agents || [];
      renderAgents();
      if (state.current) syncCurrentFromList();
    }
  };
  ws.onclose = () => {
    state.listWs = null;
    clearInterval(state.pingTimer);
    if (!state.roomWs) setConn("offline");
    state.listRetry = Math.min(state.listRetry + 1, 6);
    setTimeout(connectList, Math.min(1000 * 2 ** state.listRetry, 20000));
  };
  ws.onerror = () => ws.close();
}

function syncCurrentFromList() {
  const fresh = state.agents.find((a) => a.id === state.roomId);
  if (fresh) {
    state.current = fresh;
    updateChatHeader();
  }
}

function connectRoom(agentId) {
  if (state.roomWs) {
    state.roomWs.onclose = null;
    state.roomWs.close();
    state.roomWs = null;
  }
  let ws;
  try {
    ws = new WebSocket(wsUrl(`/ws/agents/${encodeURIComponent(agentId)}`));
  } catch (err) {
    setConn("offline");
    toast("채팅 연결 실패: " + err.message);
    return;
  }
  state.roomWs = ws;
  setConn("connecting");
  ws.onopen = () => {
    state.roomRetry = 0;
    setConn("online");
  };
  ws.onmessage = (event) => {
    let data;
    try {
      data = JSON.parse(event.data);
    } catch (_) {
      return;
    }
    handleRoomFrame(data);
  };
  ws.onclose = () => {
    state.roomWs = null;
    setConn("offline");
    if (!state.roomId) return;
    state.roomRetry = Math.min(state.roomRetry + 1, 6);
    setTimeout(() => {
      if (state.roomId) connectRoom(state.roomId);
    }, Math.min(800 * 2 ** state.roomRetry, 15000));
  };
  ws.onerror = () => ws.close();
}

function resetConversation() {
  state.messages = [];
  state.seenIds = new Set();
  state.lastBubble = null;
  state.lastDay = null;
  state.unread = false;
  els.messages.textContent = "";
}

function handleRoomFrame(data) {
  if (data.type === "history") {
    if (data.agent) state.current = data.agent;
    resetConversation();
    for (const msg of data.messages || []) appendMessage(msg, false);
    scrollToBottom(true);
    updateChatHeader();
    updateScrollBtn();
    return;
  }
  if (data.type === "message") {
    for (const msg of data.messages || []) appendMessage(msg, true);
    if (data.agent) {
      state.current = data.agent;
      syncCurrentFromList();
      updateChatHeader();
    }
    return;
  }
  if (data.type === "agent") {
    state.current = data.agent;
    updateChatHeader();
    return;
  }
  if (data.type === "error") {
    toast((data.error && (data.error.message || data.error.code)) || "채팅 오류");
  }
}

/* ---------------------------------------------------------------- messages */
function mergeOutput(previous, next) {
  return (previous + "\n" + next)
    .replace(/[ \t]+$/gm, "")
    .replace(/\n{3,}/g, "\n\n")
    .replace(/^\n+/, "");
}

function markDay(ts) {
  if (!ts) return false;
  const key = new Date(ts * 1000).toDateString();
  if (state.lastDay === key) return false;
  state.lastDay = key;
  const sep = document.createElement("div");
  sep.className = "day-sep";
  sep.textContent = fmtDay(ts);
  els.messages.appendChild(sep);
  return true;
}

function appendMessage(msg, live) {
  if (state.seenIds.has(msg.id)) return;
  state.seenIds.add(msg.id);
  state.messages.push(msg);

  const nearBottom = isNearBottom();
  if (markDay(msg.created_at)) state.lastBubble = null;

  // Consecutive terminal deltas are one block of output, not eight bubbles.
  if (msg.role === "agent" && state.lastBubble && state.lastBubble.role === "agent") {
    const prev = state.lastBubble;
    prev.bubble.textContent = mergeOutput(prev.bubble.textContent, msg.content);
    if (prev.meta) prev.meta.textContent = fmtTime(msg.created_at);
  } else {
    const wrap = document.createElement("div");
    wrap.className = "msg " + msg.role + (msg.kind === "approval" ? " approval" : "");
    const bubble = document.createElement("div");
    bubble.className = "bubble";
    bubble.textContent = displayContent(msg);
    wrap.appendChild(bubble);

    let meta = null;
    if (msg.role !== "system") {
      meta = document.createElement("div");
      meta.className = "meta";
      meta.textContent = fmtTime(msg.created_at);
      wrap.appendChild(meta);
    }
    els.messages.appendChild(wrap);
    state.lastBubble = { role: msg.role, bubble, meta };
  }

  if (!live) return;
  if (msg.role === "user" || nearBottom) {
    scrollToBottom(true);
  } else {
    state.unread = true;
    updateScrollBtn();
  }
}

function isNearBottom() {
  const el = els.messages;
  return el.scrollHeight - el.scrollTop - el.clientHeight < 80;
}

function updateScrollBtn() {
  const near = isNearBottom();
  state.autoScroll = near;
  if (near) state.unread = false;
  els.newBadge.classList.toggle("hidden", near);
  els.newBadge.classList.toggle("has-new", !near && state.unread);
  els.newBadge.setAttribute("aria-label", state.unread ? "새 메시지로 이동" : "맨 아래로 이동");
}

function scrollToBottom(force) {
  if (!force && !state.autoScroll) return;
  requestAnimationFrame(() => {
    els.messages.scrollTop = els.messages.scrollHeight;
    state.unread = false;
    updateScrollBtn();
  });
}

function syncComposerHeight() {
  if (!els.composerWrap) return;
  document.documentElement.style.setProperty("--composer-h", els.composerWrap.offsetHeight + "px");
}

/* ------------------------------------------------------------------- room */
async function openRoom(agentId) {
  const agent = state.agents.find((a) => a.id === agentId) || { id: agentId, display_name: agentId };
  state.current = agent;
  state.roomId = agentId;
  resetConversation();
  els.listView.classList.add("hidden");
  els.chatView.classList.remove("hidden");
  els.back.classList.remove("hidden");
  if (els.app) els.app.classList.remove("list-mode", "list-scrolled");
  updateChatHeader();
  setConn("connecting");

  try {
    const data = await api(`/api/agents/${encodeURIComponent(agentId)}/messages?limit=200`);
    if (data.agent) state.current = data.agent;
    resetConversation();
    for (const msg of data.messages || []) appendMessage(msg, false);
    scrollToBottom(true);
    updateChatHeader();
  } catch (err) {
    toast("기록을 불러오지 못했습니다: " + err.message);
  }
  connectRoom(agentId);
  setTimeout(() => els.input.focus({ preventScroll: true }), 120);
}

function closeRoom() {
  state.roomId = null;
  state.current = null;
  resetConversation();
  if (state.roomWs) {
    state.roomWs.onclose = null;
    state.roomWs.close();
    state.roomWs = null;
  }
  els.chatView.classList.add("hidden");
  els.listView.classList.remove("hidden");
  els.back.classList.add("hidden");
  els.title.textContent = "에이전트";
  els.subtitle.textContent = "연구실 서버 · herdr";
  if (els.listSubtitle) els.listSubtitle.textContent = "연구실 서버 · herdr";
  if (els.app) els.app.classList.add("list-mode");
  syncListTitle();
  syncListScroll();
  setApproveState(false);
  els.input.value = "";
  resizeInput();
  setConn(state.listWs ? "online" : "offline");
  loadAgents();
  connectList();
}

function setApproveState(blocked) {
  const approve = els.quickBar.querySelector(".approve");
  approve.classList.toggle("armed", blocked);
  els.approveHint.classList.toggle("hidden", !blocked);
  if (blocked) {
    const lastAgent = [...state.messages].reverse().find((msg) => msg.role === "agent");
    els.approveCmd.textContent = lastLine(lastAgent && lastAgent.content) || "터미널 확인 요청에 응답하세요";
  }
  syncComposerHeight();
}

function updateChatHeader() {
  const agent = state.current;
  if (!agent) return;
  els.title.textContent = agent.display_name || agent.name || agent.pane_id;
  const label = STATUS_LABEL[agent.status] || agent.status || "대기";
  els.subtitle.textContent = "";
  const word = document.createElement("span");
  word.className = "status-word status-" + (agent.status || "idle");
  word.textContent = label;
  els.subtitle.appendChild(word);
  if (agent.kind) els.subtitle.append(" · " + agent.kind);
  if (agent.title) els.subtitle.append(" · " + agent.title);
  setApproveState(agent.status === "blocked");
}

/* ----------------------------------------------------------------- actions */
async function sendPrompt() {
  const text = els.input.value;
  if (!text.trim() || !state.roomId || state.sending) return;
  state.sending = true;
  els.send.disabled = true;
  try {
    const data = await api(`/api/agents/${encodeURIComponent(state.roomId)}/prompt`, {
      method: "POST",
      body: JSON.stringify({ text }),
    });
    if (data && data.message) appendMessage(data.message, true);
    if (data && data.agent) {
      state.current = data.agent;
      updateChatHeader();
    }
    els.input.value = "";
    resizeInput();
    syncComposerHeight();
  } catch (err) {
    if (err.status === 409 || err.code === "agent_blocked") {
      toast("답을 기다리는 중입니다. 승인 또는 취소를 먼저 눌러주세요.");
      setApproveState(true);
    } else {
      toast("전송 실패: " + err.message);
    }
  } finally {
    state.sending = false;
    els.send.disabled = false;
  }
}

async function sendKey(key) {
  if (!state.roomId) return;
  const buttons = els.quickBar.querySelectorAll("button");
  buttons.forEach((b) => (b.disabled = true));
  const pressed = els.quickBar.querySelector(`button[data-key="${key}"]`);
  if (pressed) pressed.classList.add("is-busy");
  try {
    const data = await api(`/api/agents/${encodeURIComponent(state.roomId)}/keys`, {
      method: "POST",
      body: JSON.stringify({ key }),
    });
    if (data && data.message) appendMessage(data.message, true);
    if (data && data.agent) {
      state.current = data.agent;
      updateChatHeader();
    }
  } catch (err) {
    toast("키 전송 실패: " + err.message);
  } finally {
    buttons.forEach((b) => (b.disabled = false));
    if (pressed) pressed.classList.remove("is-busy");
  }
}

function resizeInput() {
  const el = els.input;
  el.style.height = "auto";
  el.style.height = Math.min(el.scrollHeight, 120) + "px";
  syncComposerHeight();
}

/* ------------------------------------------------------------------ events */
els.composer.addEventListener("submit", (event) => {
  event.preventDefault();
  sendPrompt();
});

els.input.addEventListener("input", resizeInput);
els.input.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    sendPrompt();
  }
});

els.quickBar.addEventListener("click", (event) => {
  const btn = event.target.closest("button[data-key]");
  if (btn) sendKey(btn.dataset.key);
});

els.filters.addEventListener("click", (event) => {
  const chip = event.target.closest(".chip[data-filter]");
  if (!chip) return;
  state.filter = chip.dataset.filter;
  for (const el of els.filters.querySelectorAll(".chip")) {
    const on = el === chip;
    el.classList.toggle("is-on", on);
    el.setAttribute("aria-selected", on ? "true" : "false");
  }
  renderAgents();
});

els.back.addEventListener("click", closeRoom);
els.refresh.addEventListener("click", async () => {
  if (state.roomId) {
    const id = state.roomId;
    await openRoom(id);
  } else {
    await loadAgents(true);
  }
});

els.messages.addEventListener("scroll", () => {
  if (isNearBottom()) state.unread = false;
  updateScrollBtn();
});
els.listView.addEventListener("scroll", syncListScroll, { passive: true });
els.newBadge.addEventListener("click", () => scrollToBottom(true));

window.addEventListener("resize", syncComposerHeight);

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") return;
  if (state.roomId && !state.roomWs) connectRoom(state.roomId);
  if (!state.roomId && !state.listWs) connectList();
  if (!state.roomId) loadAgents();
});

window.addEventListener("online", () => {
  if (state.roomId) connectRoom(state.roomId);
  else connectList();
});

/* ---------------------------------------------------------------- startup */
(async function start() {
  applyTheme(document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark");
  syncComposerHeight();
  if ("serviceWorker" in navigator) {
    try {
      await navigator.serviceWorker.register("/sw.js");
    } catch (_) {
      /* offline shell is a bonus, not a requirement */
    }
  }
  await loadAgents();
  connectList();
  setInterval(() => {
    if (!state.roomId && !state.listWs) connectList();
  }, 15000);
})();
