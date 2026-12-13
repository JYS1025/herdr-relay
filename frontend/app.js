"use strict";

const STATUS_LABEL = {
  working: "작업 중",
  blocked: "확인 필요",
  done: "완료",
  idle: "대기",
};

const els = {
  back: document.getElementById("backBtn"),
  title: document.getElementById("title"),
  subtitle: document.getElementById("subtitle"),
  conn: document.getElementById("conn"),
  refresh: document.getElementById("refreshBtn"),
  listView: document.getElementById("listView"),
  chatView: document.getElementById("chatView"),
  agentList: document.getElementById("agentList"),
  empty: document.getElementById("empty"),
  messages: document.getElementById("messages"),
  newBadge: document.getElementById("newBadge"),
  quickBar: document.getElementById("quickBar"),
  composer: document.getElementById("composer"),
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
  toastTimer: null,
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
  els.conn.title = status === "online" ? "연결됨" : status === "connecting" ? "연결 중" : "끊김";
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

function initial(name) {
  return (name || "?").trim().charAt(0).toUpperCase();
}

/* ------------------------------------------------------------------- list */
function renderAgents() {
  els.agentList.textContent = "";
  const agents = state.agents || [];
  els.empty.classList.toggle("hidden", agents.length > 0);
  for (const agent of agents) {
    const status = agent.status || "idle";
    const li = document.createElement("li");
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `agent-row status-${status}`;
    btn.dataset.id = agent.id;
    btn.addEventListener("click", () => openRoom(agent.id));

    const avatar = document.createElement("span");
    avatar.className = "avatar";
    avatar.textContent = initial(agent.display_name || agent.name || agent.pane_id);

    const main = document.createElement("span");
    main.className = "agent-main";
    const name = document.createElement("span");
    name.className = "agent-name";
    name.textContent = agent.display_name || agent.name || agent.pane_id;
    if (agent.kind) {
      const kind = document.createElement("span");
      kind.className = "kind";
      kind.textContent = agent.kind;
      name.appendChild(kind);
    }
    const sub = document.createElement("span");
    sub.className = "agent-sub";
    const label = agent.display_name || agent.name || agent.pane_id;
    sub.textContent = agent.title && agent.title !== label ? agent.title : agent.cwd || agent.pane_id;
    main.append(name, sub);

    const badge = document.createElement("span");
    badge.className = "badge " + status;
    badge.textContent = STATUS_LABEL[status] || status;

    btn.append(avatar, main, badge);
    li.appendChild(btn);
    els.agentList.appendChild(li);
  }
  if (!state.roomId) updateListHeader();
}

function updateListHeader() {
  const total = state.agents.length;
  const blocked = state.agents.filter((agent) => agent.status === "blocked").length;
  if (!total) {
    els.subtitle.textContent = "연구실 서버 · herdr";
    return;
  }
  const working = state.agents.filter((agent) => agent.status === "working").length;
  const detail = blocked ? `확인 필요 ${blocked}` : working ? `작업 중 ${working}` : "확인 필요 없음";
  els.subtitle.textContent = `${total}개 에이전트 · ${detail}`;
}

async function loadAgents(showSpinner = false) {
  try {
    const data = await api("/api/agents?refresh=" + (showSpinner ? "true" : "false"));
    state.agents = data.agents || [];
    renderAgents();
  } catch (err) {
    if (!state.agents.length) {
      els.empty.classList.remove("hidden");
      els.empty.innerHTML = "에이전트 목록을 불러오지 못했습니다.<br><span></span>";
      els.empty.querySelector("span").textContent = err.message;
    }
    toast("목록 오류: " + err.message);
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

function handleRoomFrame(data) {
  if (data.type === "history") {
    if (data.agent) state.current = data.agent;
    state.messages = [];
    state.seenIds = new Set();
    els.messages.textContent = "";
    for (const msg of data.messages || []) appendMessage(msg, false);
    scrollToBottom(true);
    updateChatHeader();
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
    toast(data.error && (data.error.message || data.error.code) || "채팅 오류");
  }
}

/* ---------------------------------------------------------------- messages */
function appendMessage(msg, live) {
  if (state.seenIds.has(msg.id)) return;
  state.seenIds.add(msg.id);
  state.messages.push(msg);

  const wrap = document.createElement("div");
  wrap.className = "msg " + msg.role + (msg.kind === "approval" ? " approval" : "");
  const bubble = document.createElement("div");
  bubble.className = "bubble";
  bubble.textContent = msg.content;
  wrap.appendChild(bubble);
  if (msg.role !== "system") {
    const meta = document.createElement("div");
    meta.className = "meta";
    meta.textContent = fmtTime(msg.created_at);
    wrap.appendChild(meta);
  }
  const nearBottom = els.messages.scrollHeight - els.messages.scrollTop - els.messages.clientHeight < 120;
  els.messages.appendChild(wrap);
  if (live && (nearBottom || msg.role === "user")) {
    scrollToBottom(true);
    els.newBadge.classList.add("hidden");
  } else if (live && msg.role === "agent") {
    els.newBadge.classList.remove("hidden");
  }
}

function scrollToBottom(force) {
  if (!force && !state.autoScroll) return;
  requestAnimationFrame(() => {
    els.messages.scrollTop = els.messages.scrollHeight;
    els.newBadge.classList.add("hidden");
  });
}

/* ------------------------------------------------------------------- room */
async function openRoom(agentId) {
  const agent = state.agents.find((a) => a.id === agentId) || { id: agentId, display_name: agentId };
  state.current = agent;
  state.roomId = agentId;
  state.messages = [];
  state.seenIds = new Set();
  els.messages.textContent = "";
  els.listView.classList.add("hidden");
  els.chatView.classList.remove("hidden");
  els.back.classList.remove("hidden");
  els.empty.classList.add("hidden");
  updateChatHeader();
  setConn("connecting");

  try {
    const data = await api(`/api/agents/${encodeURIComponent(agentId)}/messages?limit=200`);
    if (data.agent) state.current = data.agent;
    els.messages.textContent = "";
    state.messages = [];
    state.seenIds = new Set();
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
  state.messages = [];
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
  els.quickBar.querySelector(".approve").classList.remove("armed");
  els.input.value = "";
  resizeInput();
  setConn(state.listWs ? "online" : "offline");
  loadAgents();
  connectList();
}

function updateChatHeader() {
  const agent = state.current;
  if (!agent) return;
  els.title.textContent = agent.display_name || agent.name || agent.pane_id;
  const label = STATUS_LABEL[agent.status] || agent.status;
  const pieces = [label];
  if (agent.kind) pieces.push(agent.kind);
  if (agent.title) pieces.push(agent.title);
  els.subtitle.textContent = pieces.join(" · ");
  const approve = els.quickBar.querySelector(".approve");
  approve.classList.toggle("armed", agent.status === "blocked");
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
  } catch (err) {
    if (err.status === 409 || err.code === "agent_blocked") {
      toast("답을 기다리는 중입니다. 승인 또는 취소를 먼저 눌러주세요.");
      els.quickBar.querySelector(".approve").classList.add("armed");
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
  }
}

function resizeInput() {
  const el = els.input;
  el.style.height = "auto";
  el.style.height = Math.min(el.scrollHeight, 132) + "px";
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
  state.autoScroll = els.messages.scrollHeight - els.messages.scrollTop - els.messages.clientHeight < 120;
  if (state.autoScroll) els.newBadge.classList.add("hidden");
});
els.newBadge.addEventListener("click", () => scrollToBottom(true));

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
