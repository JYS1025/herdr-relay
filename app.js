"use strict";

/* herdr-relay frontend.
   Two screens, nothing else: the agent list (inset grouped rows) and the
   conversation (iMessage canvas). Appearance is the system's; there is no
   in-app theme switch. */

const STATUS_LABEL = {
  working: "작업 중",
  blocked: "확인 필요",
  done: "완료",
  idle: "대기",
};

/* Terminal keys arrive from the backend in English; the phone speaks Korean. */
const SYSTEM_KO = {
  "Approve (Enter)": "승인 (Enter) 전송됨",
  "Cancel (Esc)": "취소 (Esc) 전송됨",
  "Stop (Ctrl+C)": "중지 (Ctrl+C) 전송됨",
};

const CONN_TEXT = {
  connecting: "연결 중…",
  offline: "연결 끊김 · 다시 연결 중",
  idle: "연결 끊김",
};

const FILTER_ORDER = ["all", "blocked", "working"];
const FILTERS = {
  all: () => true,
  blocked: (agent) => agent.status === "blocked",
  working: (agent) => agent.status === "working",
};

const el = {
  app: document.getElementById("app"),
  listView: document.getElementById("listView"),
  listScroll: document.getElementById("listScroll"),
  listSub: document.getElementById("listSub"),
  listNav: document.getElementById("listNav"),
  refresh: document.getElementById("refreshBtn"),
  bell: document.getElementById("bellBtn"),
  ptr: document.getElementById("ptr"),
  ptrRing: document.querySelector("#ptr .ptr-ring"),
  segmented: document.getElementById("segmented"),
  segThumb: document.getElementById("segThumb"),
  agentList: document.getElementById("agentList"),
  empty: document.getElementById("empty"),

  chatView: document.getElementById("chatView"),
  back: document.getElementById("backBtn"),
  chatRefresh: document.getElementById("chatRefresh"),
  chatName: document.getElementById("chatName"),
  chatSub: document.getElementById("chatSub"),
  messages: document.getElementById("messages"),
  newBadge: document.getElementById("newBadge"),
  dock: document.getElementById("dock"),
  actionStrip: document.getElementById("actionStrip"),
  composer: document.getElementById("composer"),
  input: document.getElementById("promptInput"),
  mic: document.getElementById("micBtn"),
  send: document.getElementById("sendBtn"),

  banner: document.getElementById("connBanner"),
  connText: document.getElementById("connText"),
  toast: document.getElementById("toast"),
};

/* --------------------------------------------------------------- session */

const params = new URLSearchParams(location.search);
let storedToken = "";
try {
  storedToken = localStorage.getItem("relayToken") || "";
} catch (_) {
  /* private mode */
}
if (params.get("token")) {
  storedToken = params.get("token");
  try {
    localStorage.setItem("relayToken", storedToken);
  } catch (_) {
    /* private mode */
  }
  params.delete("token");
  const query = params.toString();
  history.replaceState(null, "", location.pathname + (query ? "?" + query : "") + location.hash);
}

const state = {
  token: storedToken,
  agents: [],
  current: null,
  roomId: null,
  messages: [],
  seen: new Set(),
  filter: "all",

  listWs: null,
  roomWs: null,
  listRetry: 0,
  roomRetry: 0,
  pingTimer: null,

  conn: "idle",
  everOnline: false,
  loaded: false,

  sending: false,
  unread: false,
  lastBubble: null,
  lastTs: null,
  toastTimer: null,
  optimistic: null,
  historyKey: "",
};

/* Push, keyboard, swipe and pull-to-refresh state. Kept out of `state` because
   none of it is ever sent to the relay. */
const push = {
  supported: false,
  busy: false,
  granted: false,
};

const kb = {
  pending: false,
};

/* ----------------------------------------------------------------- utils */

function withToken(url) {
  if (!state.token) return url;
  return url + (url.includes("?") ? "&" : "?") + "token=" + encodeURIComponent(state.token);
}

function wsUrl(path) {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  return withToken(`${proto}//${location.host}${path}`);
}


/* ---------------------------------------------------------------- demo mock backend */
const MOCK_NOW = Date.now() / 1000;
const MOCK_AGENTS = [
  {
    id: "gpu-node-01:claude-1",
    name: "claude-1",
    display_name: "eval-runner",
    kind: "claude",
    server: "gpu-node-01",
    status: "blocked",
    last_message: "Write(scripts/eval_metrics.py): 파일 덮어쓰기 승인이 필요합니다.",
    updated_at: MOCK_NOW - 120,
    session_id: "s-101",
    summary: "eval_metrics.py 수정 대기 중"
  },
  {
    id: "gpu-node-01:codex-2",
    name: "codex-2",
    display_name: "mamba-vit",
    kind: "codex",
    server: "gpu-node-01",
    status: "working",
    last_message: "epoch 14/30 · val_acc 84.3% · checkpoint 저장 완료",
    updated_at: MOCK_NOW - 35,
    session_id: "s-102",
    summary: "ViT 학습 스크립트 실행 중"
  },
  {
    id: "gpu-node-02:claude-3",
    name: "claude-3",
    display_name: "paper-table",
    kind: "claude",
    server: "gpu-node-02",
    status: "done",
    last_message: "벤치마크 비교표와 학습 파라미터 요약 정리를 마쳤습니다.",
    updated_at: MOCK_NOW - 1800,
    session_id: "s-201",
    summary: "실험 결과 마크다운 표 정리 완료"
  },
  {
    id: "gpu-node-02:gemini-4",
    name: "gemini-4",
    display_name: "kvpn-audit",
    kind: "gemini",
    server: "gpu-node-02",
    status: "idle",
    last_message: "대기 중 — SSH 터널 상태 정상 (latency 14ms)",
    updated_at: MOCK_NOW - 5400,
    session_id: "s-202",
    summary: "네트워크 점검 대기"
  }
];

const MOCK_MESSAGES = {
  "gpu-node-01:claude-1": [
    { id: 1, role: "user", kind: "prompt", content: "ImageNet-1K 검증 스크립트에서 Top-5 accuracy 계산 버그 고쳐줘", created_at: MOCK_NOW - 420 },
    { id: 2, role: "agent", kind: "output", content: "`scripts/eval_metrics.py` 48번째 줄에서 `topk(5, dim=-1)` 정렬 후 배치 차원 합산이 누락된 부분을 찾았습니다.\n\n```python\n_, pred = output.topk(maxk, 1, True, True)\npred = pred.t()\ncorrect = pred.eq(target.view(1, -1).expand_as(pred))\n```\n\n이 부분을 수정해 덮어쓸까요?\nWrite(scripts/eval_metrics.py): 파일 덮어쓰기 승인이 필요합니다.", created_at: MOCK_NOW - 120 }
  ],
  "gpu-node-01:codex-2": [
    { id: 3, role: "user", kind: "prompt", content: "batch 128로 학습 재개하고 validation 로그 요약해줘", created_at: MOCK_NOW - 900 },
    { id: 4, role: "agent", kind: "output", content: "GPU 0~3 DDP로 재개했습니다. 현재 `epoch 14/30` 진행 중입니다.\n\n| Epoch | Train Loss | Val Acc | LR |\n| --- | ---: | ---: | ---: |\n| 12 | 0.412 | 82.9% | 3.2e-4 |\n| 13 | 0.388 | 83.6% | 2.8e-4 |\n| 14 | 0.361 | 84.3% | 2.4e-4 |", created_at: MOCK_NOW - 35 }
  ],
  "gpu-node-02:claude-3": [
    { id: 5, role: "user", kind: "prompt", content: "ablation 결과 표로 깔끔하게 정리해줘", created_at: MOCK_NOW - 2400 },
    { id: 6, role: "agent", kind: "output", content: "### Ablation 요약\n\n| 모델 | Params | Top-1 | Throughput |\n| --- | ---: | ---: | ---: |\n| Baseline ViT-B | 86M | 81.8% | 412 img/s |\n| + MambaLoop | 74M | 84.3% | 538 img/s |\n\n- 파라미터 **14% 감소**, 처리량 **30.6% 향상**", created_at: MOCK_NOW - 1800 }
  ],
  "gpu-node-02:gemini-4": [
    { id: 7, role: "agent", kind: "output", content: "대기 중 — SSH 터널 상태 정상 (latency 14ms)", created_at: MOCK_NOW - 5400 }
  ]
};

let mockNextId = 100;
let mockPushSubscribed = false;

async function api(path, options = {}) {
  await new Promise((r) => setTimeout(r, 140));
  if (path.startsWith("/api/agents?")) {
    return { agents: JSON.parse(JSON.stringify(MOCK_AGENTS)) };
  }
  const msgMatch = path.match(/^\/api\/agents\/([^/]+)\/messages/);
  if (msgMatch) {
    const id = decodeURIComponent(msgMatch[1]);
    const agent = MOCK_AGENTS.find((a) => a.id === id) || MOCK_AGENTS[0];
    return {
      agent: JSON.parse(JSON.stringify(agent)),
      messages: JSON.parse(JSON.stringify(MOCK_MESSAGES[id] || [])),
    };
  }
  const promptMatch = path.match(/^\/api\/agents\/([^/]+)\/prompt$/);
  if (promptMatch) {
    const id = decodeURIComponent(promptMatch[1]);
    const agent = MOCK_AGENTS.find((a) => a.id === id);
    if (agent && agent.status === "blocked") {
      const err = new Error("agent_blocked");
      err.status = 409;
      err.code = "agent_blocked";
      throw err;
    }
    const body = JSON.parse(options.body || "{}");
    const msg = {
      id: ++mockNextId,
      role: "user",
      kind: "prompt",
      content: body.text || "",
      created_at: Date.now() / 1000,
    };
    if (!MOCK_MESSAGES[id]) MOCK_MESSAGES[id] = [];
    MOCK_MESSAGES[id].push(msg);
    if (agent) {
      agent.status = "working";
      agent.last_message = body.text || "";
      agent.updated_at = Date.now() / 1000;
    }
    window.setTimeout(() => {
      const reply = {
        id: ++mockNextId,
        role: "agent",
        kind: "output",
        content: `요청하신 "${(body.text || "").slice(0, 40)}" 작업을 처리했습니다.\n\n\`\`\`bash\npytest -q # 155 passed in 1.8s\n\`\`\``,
        created_at: Date.now() / 1000,
      };
      MOCK_MESSAGES[id].push(reply);
      if (agent) {
        agent.status = "done";
        agent.last_message = "작업을 완료했습니다 (155 passed).";
        agent.updated_at = Date.now() / 1000;
      }
      if (state.roomId === id) {
        handleRoomFrame({ type: "message", message: reply });
        handleRoomFrame({ type: "agent", agent: JSON.parse(JSON.stringify(agent)) });
      } else {
        renderAgents();
      }
    }, 1100);
    return {
      message: JSON.parse(JSON.stringify(msg)),
      agent: JSON.parse(JSON.stringify(agent)),
    };
  }
  const keyMatch = path.match(/^\/api\/agents\/([^/]+)\/keys$/);
  if (keyMatch) {
    const id = decodeURIComponent(keyMatch[1]);
    const body = JSON.parse(options.body || "{}");
    const agent = MOCK_AGENTS.find((a) => a.id === id);
    const labelMap = { approve: "Approve (Enter)", cancel: "Cancel (Esc)", stop: "Stop (Ctrl+C)" };
    const sysMsg = {
      id: ++mockNextId,
      role: "system",
      kind: "key",
      content: labelMap[body.key] || body.key,
      created_at: Date.now() / 1000,
    };
    if (!MOCK_MESSAGES[id]) MOCK_MESSAGES[id] = [];
    MOCK_MESSAGES[id].push(sysMsg);
    if (agent) {
      agent.status = body.key === "approve" ? "working" : "idle";
      agent.updated_at = Date.now() / 1000;
    }
    if (body.key === "approve") {
      window.setTimeout(() => {
        const reply = {
          id: ++mockNextId,
          role: "agent",
          kind: "output",
          content: "파일 수정 및 테스트를 모두 통과했습니다.",
          created_at: Date.now() / 1000,
        };
        MOCK_MESSAGES[id].push(reply);
        if (agent) {
          agent.status = "done";
          agent.last_message = reply.content;
          agent.updated_at = Date.now() / 1000;
        }
        if (state.roomId === id) {
          handleRoomFrame({ type: "message", message: reply });
          handleRoomFrame({ type: "agent", agent: JSON.parse(JSON.stringify(agent)) });
        } else {
          renderAgents();
        }
      }, 900);
    }
    return {
      message: JSON.parse(JSON.stringify(sysMsg)),
      agent: JSON.parse(JSON.stringify(agent)),
    };
  }
  return {};
}

function pad(n) {
  return n < 10 ? "0" + n : String(n);
}

function clock(ts) {
  const d = new Date(ts * 1000);
  return pad(d.getHours()) + ":" + pad(d.getMinutes());
}

function midnight(value) {
  return new Date(value.getFullYear(), value.getMonth(), value.getDate()).getTime();
}

function dayDiff(from, to) {
  return Math.round((midnight(to) - midnight(from)) / 86400000);
}

function sameDay(a, b) {
  return new Date(a * 1000).toDateString() === new Date(b * 1000).toDateString();
}

/* Conversation-list timestamp: minutes inside the hour, then day, then date. */
function relTime(ts) {
  if (!ts) return "";
  const now = new Date();
  const then = new Date(ts * 1000);
  const diff = Math.max(0, now.getTime() - then.getTime());
  if (diff < 60000) return "방금";
  if (diff < 3600000) return Math.floor(diff / 60000) + "분";
  const days = dayDiff(then, now);
  if (days === 0) return clock(ts);
  if (days === 1) return "어제";
  if (days < 7) return days + "일 전";
  return `${then.getMonth() + 1}/${then.getDate()}`;
}

/* Centered conversation caption: "오늘 13:31". */
function captionTime(ts) {
  const d = new Date(ts * 1000);
  const days = dayDiff(d, new Date());
  if (days === 0) return "오늘 " + clock(ts);
  if (days === 1) return "어제 " + clock(ts);
  const weekday = ["일", "월", "화", "수", "목", "금", "토"][d.getDay()];
  return `${d.getMonth() + 1}월 ${d.getDate()}일 (${weekday}) ` + clock(ts);
}

function displayContent(msg) {
  if (msg.role === "system") return SYSTEM_KO[msg.content] || msg.content;
  return msg.content;
}

/* A conversation-list preview: the last line that reads as text, with the
   markdown an agent emits stripped down to plain words. */
function plainLine(line) {
  return String(line)
    .replace(/^#{1,6}\s+/, "")
    .replace(/^>\s?/, "")
    .replace(/^[-*+]\s+/, "")
    .replace(/^\d{1,3}[.)]\s+/, "")
    .replace(/\*\*([^*]+)\*\*/g, "$1")
    .replace(/`([^`]+)`/g, "$1")
    .replace(/\|/g, " ")
    .replace(/\s+/g, " ")
    .trim();
}

function isFence(line) {
  return /^\s*```/.test(line);
}

function lastLine(text) {
  const lines = String(text || "").split("\n");
  for (let index = lines.length - 1; index >= 0; index -= 1) {
    const raw = lines[index];
    if (!raw.trim() || isFence(raw) || isTableDivider(raw)) continue;
    const plain = plainLine(raw);
    if (!plain) continue;
    return plain.length > 80 ? plain.slice(0, 79) + "…" : plain;
  }
  return "";
}

function toast(text, ms = 3200) {
  el.toast.textContent = text;
  el.toast.classList.remove("hidden");
  clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => el.toast.classList.add("hidden"), ms);
}

/* -------------------------------------------------------- connection UI */

function setConn(status) {
  state.conn = status;
  if (status === "online") {
    state.everOnline = true;
    el.banner.classList.add("hidden");
    return;
  }
  // A clean connection shows no chrome at all; anything else gets one banner.
  if (status === "connecting" && !state.everOnline) {
    el.banner.classList.add("hidden");
    return;
  }
  el.connText.textContent = CONN_TEXT[status] || CONN_TEXT.offline;
  el.banner.classList.remove("hidden");
}

/* ------------------------------------------------------------- agent list */

function previewOf(agent) {
  const raw = String(agent.preview_text || "").replace(/\s+$/, "");
  if (!raw.trim()) {
    const name = agentName(agent);
    const fallback = [agent.title, agent.cwd, agent.pane_id].find(
      (value) => value && value !== name
    );
    return { text: fallback || "", time: agent.updated_at };
  }
  if (agent.preview_role === "user") {
    return { text: "나: " + raw.split("\n")[0], time: agent.preview_at };
  }
  if (agent.preview_role === "system") {
    return { text: SYSTEM_KO[raw] || raw, time: agent.preview_at };
  }
  return { text: lastLine(raw) || raw.split("\n")[0], time: agent.preview_at };
}

function statusLabel(status) {
  return status === "idle" ? "" : STATUS_LABEL[status] || "";
}

function agentName(agent) {
  return agent.display_name || agent.name || agent.pane_id || "에이전트";
}

function agentServer(agent) {
  return String(agent.server || "").trim();
}

function hasSeveralServers(agents) {
  return new Set(agents.map(agentServer).filter(Boolean)).size > 1;
}

/* Inset grouped sections in server order: insertion order of the incoming
   list, so a section keeps the status ordering the server sent. */
function groupByServer(agents) {
  const groups = new Map();
  for (const agent of agents) {
    const key = agentServer(agent);
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(agent);
  }
  return [...groups.entries()];
}

function buildRow(agent, options = {}) {
  const status = agent.status || "idle";
  const preview = previewOf(agent);

  const row = document.createElement("button");
  row.type = "button";
  row.className = "agent-row";
  row.dataset.id = agent.id;
  row.dataset.status = status;
  row.addEventListener("click", () => openRoom(agent.id));

  const dot = document.createElement("span");
  dot.className = "row-dot status-" + status;
  dot.setAttribute("aria-hidden", "true");

  const body = document.createElement("span");
  body.className = "row-body";

  const top = document.createElement("span");
  top.className = "row-top";
  const name = document.createElement("span");
  name.className = "row-name";
  name.textContent = agentName(agent);
  top.appendChild(name);
  if (agent.kind) {
    const kind = document.createElement("span");
    kind.className = "row-kind";
    kind.textContent = agent.kind;
    top.appendChild(kind);
  }
  /* Inside the "확인 필요" section the row is away from its server section,
     so it carries the machine it lives on instead. */
  if (options.tagServer && agentServer(agent)) {
    const server = document.createElement("span");
    server.className = "row-server";
    server.textContent = agentServer(agent);
    top.appendChild(server);
  }
  const time = document.createElement("span");
  time.className = "row-time";
  time.textContent = relTime(preview.time);
  top.appendChild(time);

  const sub = document.createElement("span");
  sub.className = "row-sub";
  const label = statusLabel(status);
  if (label) {
    const tag = document.createElement("span");
    tag.className = "row-status status-" + status;
    tag.textContent = label;
    sub.appendChild(tag);
  }
  const text = document.createElement("span");
  text.className = "row-preview";
  text.textContent = preview.text || agent.title || "";
  sub.appendChild(text);

  body.append(top, sub);

  const chev = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  chev.setAttribute("class", "row-chev");
  chev.setAttribute("viewBox", "0 0 8 13");
  chev.setAttribute("aria-hidden", "true");
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", "M1.5 1.5 6 6.5l-4.5 5");
  chev.appendChild(path);

  row.append(dot, body, chev);
  return row;
}

function buildGroup(label, agents, options = {}) {
  const group = document.createElement("section");
  group.className = "group";

  if (label) {
    const head = document.createElement("h2");
    head.className = "group-head";
    head.textContent = label;
    group.appendChild(head);
  }

  const body = document.createElement("div");
  body.className = "group-body";
  for (const agent of agents) body.appendChild(buildRow(agent, options));

  group.appendChild(body);
  return group;
}

function updateListSub() {
  const all = state.agents;
  if (!all.length) {
    el.listSub.textContent = "연구실 서버 · herdr";
    return;
  }
  const blocked = all.filter((agent) => agent.status === "blocked").length;
  const working = all.filter((agent) => agent.status === "working").length;
  const tail = blocked ? `확인 필요 ${blocked}` : working ? `작업 중 ${working}` : "확인 필요 없음";
  const servers = new Set(all.map(agentServer).filter(Boolean)).size;
  const lead =
    servers > 1 ? `${servers}개 서버 · ${all.length}개 에이전트` : `${all.length}개 에이전트`;
  el.listSub.textContent = `${lead} · ${tail}`;
}

function showEmpty(main, sub) {
  el.empty.textContent = "";
  el.empty.appendChild(document.createTextNode(main));
  if (sub) {
    el.empty.appendChild(document.createElement("br"));
    const span = document.createElement("span");
    span.textContent = sub;
    el.empty.appendChild(span);
  }
  el.empty.classList.remove("hidden");
}

function renderAgents() {
  const all = state.agents;
  const blocked = all.filter((agent) => agent.status === "blocked");
  const visible = all.filter(FILTERS[state.filter] || FILTERS.all);

  updateListSub();
  el.agentList.textContent = "";

  if (!visible.length) {
    el.agentList.textContent = "";
    if (!state.loaded && !all.length) {
      el.empty.classList.add("hidden");
      return;
    }
    if (!all.length) {
      showEmpty("에이전트가 없습니다.", "연구실 서버의 herdr 상태를 확인하세요.");
    } else if (state.filter === "blocked") {
      showEmpty("확인을 기다리는 에이전트가 없습니다.", "");
    } else if (state.filter === "working") {
      showEmpty("작업 중인 에이전트가 없습니다.", "");
    } else {
      showEmpty("표시할 에이전트가 없습니다.", "필터를 바꿔보세요.");
    }
    return;
  }
  el.empty.classList.add("hidden");

  const multi = hasSeveralServers(all);

  if (state.filter === "all") {
    const blocked = visible.filter((agent) => agent.status === "blocked");
    const rest = visible.filter((agent) => agent.status !== "blocked");
    /* Someone is waiting on the phone: those rooms come first, each labelled
       with the machine it is on. Everything else is grouped by server, the way
       an inset grouped table lists one section per source. */
    if (blocked.length) {
      el.agentList.appendChild(buildGroup("확인 필요", blocked, { tagServer: multi }));
    }
    for (const [server, agents] of groupByServer(rest)) {
      el.agentList.appendChild(
        buildGroup(server || (blocked.length ? "다른 에이전트" : "모든 에이전트"), agents)
      );
    }
    return;
  }

  for (const [server, agents] of groupByServer(visible)) {
    el.agentList.appendChild(buildGroup(server, agents));
  }
}

function setFilter(next) {
  if (!FILTERS[next]) return;
  state.filter = next;
  for (const button of el.segmented.querySelectorAll(".seg")) {
    const on = button.dataset.filter === next;
    button.classList.toggle("is-on", on);
    button.setAttribute("aria-selected", on ? "true" : "false");
  }
  el.segThumb.style.transform = `translateX(${FILTER_ORDER.indexOf(next) * 100}%)`;
  renderAgents();
}

/* ---------------------------------------------------------------- network */

async function loadAgents(spinner = false) {
  if (spinner) el.refresh.classList.add("is-busy");
  try {
    const data = await api("/api/agents?refresh=" + (spinner ? "true" : "false"));
    state.agents = data.agents || [];
    state.loaded = true;
    renderAgents();
  } catch (err) {
    state.loaded = true;
    if (!state.agents.length) showEmpty("에이전트 목록을 불러오지 못했습니다.", err.message);
    toast("목록 오류: " + err.message);
  } finally {
    el.refresh.classList.remove("is-busy");
  }
}

function connectList() {
  setConn("online");
}

function connectRoom(agentId) {
  setConn("online");
}

function syncCurrentFromList() {
  const fresh = state.agents.find((agent) => agent.id === state.roomId);
  if (!fresh) return;
  state.current = fresh;
  updateChatHeader();
}

function handleRoomFrame(data) {
  if (data.type === "history") {
    if (data.agent) state.current = data.agent;
    renderHistory(data.messages);
    updateChatHeader();
    scrollToBottom();
    return;
  }
  if (data.type === "message") {
    for (const msg of data.messages || []) appendMessage(msg, true);
    if (data.agent) {
      state.current = data.agent;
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

/* ------------------------------------------- markdown in agent bubbles

   A herdr room shows a terminal, and what a coding agent prints is markdown:
   headings, tables, fenced blocks, diffs.  Agent bubbles therefore get this
   small renderer — no dependency, and it only ever creates text nodes, so the
   output of an agent can never become markup on the phone (no innerHTML, no
   HTML parsing anywhere).  User bubbles stay plain text. */

const INLINE_TOKEN = /(\*\*[^*\n]+\*\*|`[^`\n]+`)/g;

function splitRow(line) {
  let text = String(line).trim();
  if (!text.includes("|")) return null;
  if (text.startsWith("|")) text = text.slice(1);
  if (text.endsWith("|")) text = text.slice(0, -1);
  return text.split("|").map((cell) => cell.trim());
}

function isTableDivider(line) {
  const cells = splitRow(line);
  return Boolean(cells && cells.length) && cells.every((cell) => /^:?-{2,}:?$/.test(cell));
}

/* Bold and inline code; everything else stays the literal characters. */
function appendInline(parent, text) {
  const source = text == null ? "" : String(text);
  let cursor = 0;
  INLINE_TOKEN.lastIndex = 0;
  let match = INLINE_TOKEN.exec(source);
  while (match) {
    if (match.index > cursor) {
      parent.appendChild(document.createTextNode(source.slice(cursor, match.index)));
    }
    const token = match[0];
    if (token.startsWith("**")) {
      const strong = document.createElement("strong");
      strong.textContent = token.slice(2, -2);
      parent.appendChild(strong);
    } else {
      const code = document.createElement("code");
      code.className = "md-code";
      code.textContent = token.slice(1, -1);
      parent.appendChild(code);
    }
    cursor = match.index + token.length;
    match = INLINE_TOKEN.exec(source);
  }
  if (cursor < source.length) {
    parent.appendChild(document.createTextNode(source.slice(cursor)));
  }
}

function codeCard(body, language) {
  const card = document.createElement("div");
  card.className = "code";

  const bar = document.createElement("div");
  bar.className = "code-bar";
  const label = document.createElement("span");
  label.className = "code-lang";
  label.textContent = language || "terminal";
  const copy = document.createElement("button");
  copy.type = "button";
  copy.className = "code-copy";
  copy.textContent = "복사";
  copy.setAttribute("aria-label", "코드 복사");
  copy.dataset.copy = body;
  bar.append(label, copy);

  const pre = document.createElement("pre");
  pre.className = "code-pre";
  const code = document.createElement("code");
  code.textContent = body;
  pre.appendChild(code);

  /* Mark the card when a line runs past the edge, so the fade (and the
     horizontal scroll it hints at) appears only when it is true. */
  const markOverflow = () => {
    const beyond = pre.scrollLeft + pre.clientWidth < pre.scrollWidth - 2;
    card.classList.toggle("is-scroll", beyond);
  };
  pre.addEventListener("scroll", markOverflow, { passive: true });
  requestAnimationFrame(() => {
    card.classList.toggle("is-scroll", pre.scrollWidth > pre.clientWidth + 1);
  });

  card.append(bar, pre);
  return card;
}

function tableCard(header, aligns, rows) {
  const wrap = document.createElement("div");
  wrap.className = "tbl-wrap";
  const table = document.createElement("table");
  table.className = "md-table";

  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  header.forEach((cell, index) => {
    const th = document.createElement("th");
    th.scope = "col";
    if (aligns[index]) th.style.textAlign = aligns[index];
    appendInline(th, cell);
    headRow.appendChild(th);
  });
  thead.appendChild(headRow);
  table.appendChild(thead);

  const tbody = document.createElement("tbody");
  for (const row of rows) {
    const tr = document.createElement("tr");
    for (let index = 0; index < header.length; index += 1) {
      const td = document.createElement("td");
      if (aligns[index]) td.style.textAlign = aligns[index];
      appendInline(td, row[index] === undefined ? "" : row[index]);
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  }
  table.appendChild(tbody);

  wrap.appendChild(table);
  return wrap;
}

function renderRich(raw) {
  const root = document.createElement("div");
  root.className = "md";
  const lines = String(raw == null ? "" : raw).replace(/\r\n?/g, "\n").split("\n");
  let paragraphs = [];
  /* A markdown block opens only where a blank line (or the top of the message)
     does.  A pane prints `- old line` in a diff, `> ` as a continuation prompt
     and `# comment` as a shell comment; none of those may become a bullet, a
     quote or a heading just because they sit at column 0. */
  let freshBlock = true;

  const flush = () => {
    if (!paragraphs.length) return;
    const block = document.createElement("p");
    block.className = "md-p";
    appendInline(block, paragraphs.join("\n"));
    root.appendChild(block);
    paragraphs = [];
  };

  let index = 0;
  while (index < lines.length) {
    const line = lines[index];

    const fence = line.match(/^\s*```\s*([^\s`]*)/);
    if (fence) {
      flush();
      const body = [];
      index += 1;
      while (index < lines.length && !isFence(lines[index])) {
        body.push(lines[index]);
        index += 1;
      }
      if (index < lines.length) index += 1; // closing fence
      root.appendChild(codeCard(body.join("\n"), fence[1].toLowerCase()));
      freshBlock = true;
      continue;
    }

    if (!line.trim()) {
      flush();
      freshBlock = true;
      index += 1;
      continue;
    }

    /* A table is only a table when a divider row follows the header. */
    if (
      line.includes("|") &&
      index + 1 < lines.length &&
      isTableDivider(lines[index + 1])
    ) {
      flush();
      const header = splitRow(line) || [];
      const aligns = (splitRow(lines[index + 1]) || []).map((cell) => {
        const left = cell.startsWith(":");
        const right = cell.endsWith(":");
        if (left && right) return "center";
        if (right) return "right";
        return "";
      });
      const rows = [];
      index += 2;
      while (
        index < lines.length &&
        lines[index].trim() &&
        lines[index].includes("|") &&
        !isFence(lines[index])
      ) {
        const cells = splitRow(lines[index]);
        if (!cells) break;
        rows.push(cells);
        index += 1;
      }
      root.appendChild(tableCard(header, aligns, rows));
      freshBlock = true;
      continue;
    }

    const heading = line.match(/^(#{1,6})\s+(.*)$/);
    if (heading && freshBlock) {
      flush();
      const level = Math.min(heading[1].length, 3);
      const node = document.createElement("h" + level);
      node.className = "md-h md-h" + level;
      appendInline(node, heading[2].trim());
      root.appendChild(node);
      freshBlock = true;
      index += 1;
      continue;
    }

    if (freshBlock && /^>\s?/.test(line)) {
      flush();
      const quote = [];
      while (index < lines.length && /^>\s?/.test(lines[index])) {
        quote.push(lines[index].replace(/^>\s?/, ""));
        index += 1;
      }
      const node = document.createElement("blockquote");
      node.className = "md-quote";
      quote.forEach((entry, position) => {
        if (position) node.appendChild(document.createElement("br"));
        appendInline(node, entry);
      });
      root.appendChild(node);
      freshBlock = true;
      continue;
    }

    /* Lists start at the left margin: an indented terminal line such as a diff
       marker or the sub-items of an agent's plan keeps its spacing instead. */
    const ordered = freshBlock ? line.match(/^(\d{1,3})[.)]\s+(.*)$/) : null;
    const bullet = freshBlock ? line.match(/^[-*+]\s+(.*)$/) : null;
    if (ordered || bullet) {
      flush();
      const pattern = ordered ? /^(\d{1,3})[.)]\s+(.*)$/ : /^[-*+]\s+(.*)$/;
      const node = document.createElement(ordered ? "ol" : "ul");
      node.className = "md-list";
      if (ordered) {
        const start = Number(ordered[1]);
        if (start !== 1) node.start = start;
      }
      while (index < lines.length) {
        const item = lines[index].match(pattern);
        if (!item) break;
        const li = document.createElement("li");
        appendInline(li, (ordered ? item[2] : item[1]).trim());
        node.appendChild(li);
        index += 1;
      }
      root.appendChild(node);
      freshBlock = true;
      continue;
    }

    paragraphs.push(line);
    freshBlock = false;
    index += 1;
  }

  flush();
  return root;
}

/* Paint one bubble: agent output through the renderer, everything else as
   literal text.  Returns true when the bubble holds a table or code card. */
function paintBubble(node, role, text) {
  node.textContent = "";
  if (role !== "agent") {
    node.textContent = text; // iMessage plain text, never parsed
    return false;
  }
  const rich = renderRich(text);
  node.appendChild(rich);
  return Boolean(rich.querySelector(".md-table, .code"));
}

async function copyText(text) {
  if (navigator.clipboard && window.isSecureContext) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const field = document.createElement("textarea");
  field.value = text;
  field.setAttribute("readonly", "");
  field.style.position = "fixed";
  field.style.opacity = "0";
  document.body.appendChild(field);
  field.select();
  field.setSelectionRange(0, text.length);
  const ok = document.execCommand("copy");
  field.remove();
  if (!ok) throw new Error("copy failed");
}

/* --------------------------------------------------------------- messages */

function mergeOutput(previous, next) {
  /* Newlines are not collapsed here: the renderer keeps fenced code exact and
     ignores runs of blank lines between blocks. */
  return (previous + "\n" + next).replace(/[ \t]+$/gm, "").replace(/^\n+/, "");
}

function resetConversation() {
  state.messages = [];
  state.seen = new Set();
  state.lastBubble = null;
  state.lastTs = null;
  state.unread = false;
  el.messages.textContent = "";
  el.newBadge.classList.add("hidden");
}

/* Draw a full history once. The WebSocket sends the same snapshot right after
   the REST call that already painted it; redrawing an identical conversation
   would blank the chat for a frame in the middle of the push animation. */
function renderHistory(messages) {
  const list = messages || [];
  const key = list.map((message) => message.id).join(",");
  if (key === state.historyKey) return;
  state.historyKey = key;
  resetConversation();
  for (const message of list) appendMessage(message, false);
  scrollToBottom();
}

function appendMessage(msg, live) {
  if (!msg || state.seen.has(msg.id)) return null;
  /* The relay echoes our own prompt back over the socket. When that echo
     arrives before the HTTP response, it replaces the provisional bubble
     instead of sitting next to it. */
  if (
    state.optimistic &&
    msg.id !== state.optimistic.id &&
    msg.role === state.optimistic.role &&
    msg.content === state.optimistic.text
  ) {
    dropOptimistic();
  }
  state.seen.add(msg.id);
  state.messages.push(msg);

  const near = isNearBottom();

  if (msg.role === "system") {
    const node = document.createElement("p");
    node.className = "sys";
    node.textContent = displayContent(msg);
    el.messages.appendChild(node);
    state.lastBubble = null;
    state.lastTs = msg.created_at;
    if (live) afterAppend(msg, near);
    return node;
  }

  const startsGroup =
    state.lastTs === null ||
    !sameDay(state.lastTs, msg.created_at) ||
    msg.created_at - state.lastTs > 300;
  if (startsGroup) {
    const caption = document.createElement("p");
    caption.className = "caption";
    caption.textContent = captionTime(msg.created_at);
    el.messages.appendChild(caption);
    state.lastBubble = null;
  }

  const last = state.lastBubble;
  if (msg.role === "agent" && last && last.role === "agent") {
    // Terminal deltas are one block of output, not eight bubbles.  Re-rendering
    // the merged text lets a table or fence that arrived in pieces close up.
    last.raw = mergeOutput(last.raw, msg.content);
    const wide = paintBubble(last.node, "agent", last.raw);
    last.wrap.classList.toggle("wide", wide);
  } else {
    const wrap = document.createElement("div");
    wrap.className = "msg " + msg.role + (last && last.role !== msg.role ? " sep" : "");
    const bubble = document.createElement("div");
    bubble.className = "bubble";
    const wide = paintBubble(bubble, msg.role, displayContent(msg));
    wrap.classList.toggle("wide", wide);
    wrap.appendChild(bubble);
    el.messages.appendChild(wrap);
    state.lastBubble = { role: msg.role, node: bubble, wrap, raw: msg.content };
  }

  state.lastTs = msg.created_at;
  if (live) afterAppend(msg, near);
  return wrap;
}

function afterAppend(msg, wasNearBottom) {
  if (msg.role === "user" || wasNearBottom) {
    scrollToBottom();
    state.unread = false;
  } else {
    state.unread = true;
  }
  updateBadge();
}

function isNearBottom() {
  const node = el.messages;
  return node.scrollHeight - node.scrollTop - node.clientHeight < 64;
}

function updateBadge() {
  const near = isNearBottom();
  if (near) state.unread = false;
  el.newBadge.classList.toggle("hidden", near);
  el.newBadge.classList.toggle("has-new", !near && state.unread);
  el.newBadge.setAttribute("aria-label", state.unread ? "새 메시지로 이동" : "맨 아래로 이동");
}

function scrollToBottom() {
  requestAnimationFrame(() => {
    el.messages.scrollTop = el.messages.scrollHeight;
    updateBadge();
  });
}

/* ------------------------------------------------------------- chat view */

function updateChatHeader() {
  const agent = state.current;
  if (!agent) return;
  const status = agent.status || "idle";

  el.chatName.textContent = agentName(agent);
  el.chatSub.textContent = "";
  // server · kind · status, so two rooms with the same name stay apart
  const lead = [agentServer(agent), agent.kind].filter(Boolean);
  if (lead.length) el.chatSub.append(lead.join(" · ") + " · ");
  const word = document.createElement("span");
  word.className = "st-" + status;
  word.textContent = STATUS_LABEL[status] || "대기";
  el.chatSub.appendChild(word);

  setApprove(status === "blocked");
}

function setApprove(blocked) {
  const wasHidden = el.actionStrip.classList.contains("hidden");
  el.actionStrip.classList.toggle("hidden", !blocked);
  if (wasHidden === !blocked) return;
  syncDock();
  if (isNearBottom()) scrollToBottom();
}

/* ------------------------------------------------------ screen transition

   The two screens swap inside `document.startViewTransition()` so the list
   pushes left and the chat arrives from the right, like a UINavigationController
   push; going back is the same animation reversed. Where the API is missing
   (older Safari/Chrome, or reduced motion) the swap is instant — the app never
   depends on the animation to work. */

function prefersReducedMotion() {
  return window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

function supportsViewTransition() {
  return typeof document.startViewTransition === "function" && !prefersReducedMotion();
}

function navigate(update, direction) {
  if (prefersReducedMotion() || document.documentElement.dataset.nav) {
    update();
    return;
  }
  if (!supportsViewTransition()) {
    /* Fallback CSS slide animation for WKWebView / browsers without View Transitions API */
    if (direction === "push") {
      update();
      el.listView.classList.remove("hidden");
      el.chatView.style.transition = "none";
      el.chatView.style.transform = "translate3d(100%, 0, 0)";
      el.listView.style.transition = "none";
      el.listView.style.transform = "translate3d(0, 0, 0)";
      el.listView.style.opacity = "1";
      void el.chatView.offsetWidth;
      el.app.classList.add("swipe-back");
      el.chatView.style.transition = "transform 0.3s cubic-bezier(0.2, 0.9, 0.3, 1)";
      el.chatView.style.transform = "translate3d(0, 0, 0)";
      el.listView.style.transition = "transform 0.3s cubic-bezier(0.2, 0.9, 0.3, 1), opacity 0.3s ease";
      el.listView.style.transform = "translate3d(-28%, 0, 0)";
      el.listView.style.opacity = "0.55";
      window.setTimeout(() => {
        el.app.classList.remove("swipe-back");
        el.chatView.style.transition = "";
        el.chatView.style.transform = "";
        el.listView.style.transition = "";
        el.listView.style.transform = "";
        el.listView.style.opacity = "";
        if (state.roomId) el.listView.classList.add("hidden");
      }, 310);
      return;
    }
    if (direction === "pop") {
      el.listView.classList.remove("hidden");
      el.listView.style.transition = "none";
      el.listView.style.transform = "translate3d(-28%, 0, 0)";
      el.listView.style.opacity = "0.55";
      el.chatView.style.transition = "none";
      el.chatView.style.transform = "translate3d(0, 0, 0)";
      void el.chatView.offsetWidth;
      el.app.classList.add("swipe-back");
      el.chatView.style.transition = "transform 0.3s cubic-bezier(0.2, 0.9, 0.3, 1)";
      el.chatView.style.transform = "translate3d(100%, 0, 0)";
      el.listView.style.transition = "transform 0.3s cubic-bezier(0.2, 0.9, 0.3, 1), opacity 0.3s ease";
      el.listView.style.transform = "translate3d(0, 0, 0)";
      el.listView.style.opacity = "1";
      window.setTimeout(() => {
        el.app.classList.remove("swipe-back");
        el.chatView.style.transition = "";
        el.chatView.style.transform = "";
        el.listView.style.transition = "";
        el.listView.style.transform = "";
        el.listView.style.opacity = "";
        update();
      }, 310);
      return;
    }
    update();
    return;
  }
  document.documentElement.dataset.nav = direction;
  try {
    const transition = document.startViewTransition(update);
    transition.finished
      .catch(() => {})
      .finally(() => {
        delete document.documentElement.dataset.nav;
      });
    // Belt and braces: a transition that never reports finished must not
    // disable the animations for the rest of the session.
    window.setTimeout(() => {
      if (document.documentElement.dataset.nav === direction) {
        delete document.documentElement.dataset.nav;
      }
    }, 600);
  } catch (_) {
    delete document.documentElement.dataset.nav;
    update();
  }
}

async function openRoom(agentId, options = {}) {
  if (state.roomId === agentId && options.animated !== false) return;
  const summary = state.agents.find((agent) => agent.id === agentId) || {
    id: agentId,
    display_name: agentId,
  };

  /* History first: the local SQLite answers in a few milliseconds, and having
     the bubbles rendered before the swap means the transition shows the real
     conversation instead of an empty canvas filling in behind it. */
  let data = null;
  try {
    data = await api(`/api/agents/${encodeURIComponent(agentId)}/messages?limit=200`);
  } catch (err) {
    toast("기록을 불러오지 못했습니다: " + err.message);
  }

  const apply = () => {
    state.current = (data && data.agent) || summary;
    state.roomId = agentId;
    state.optimistic = null;
    state.historyKey = "";
    resetConversation();
    if (dictation.listening) stopDictation();
    el.input.value = "";
    resizeInput();
    setApprove(false);
    updateChatHeader();
    swapViews("chat");
    renderHistory((data && data.messages) || []);
    syncDock();
    scrollToBottom();
  };

  if (options.animated === false) apply();
  else navigate(apply, "push");

  if (state.listWs) {
    state.listWs.onclose = null;
    state.listWs.close();
    state.listWs = null;
  }
  clearInterval(state.pingTimer);
  connectRoom(agentId);
}

function swapViews(which) {
  const chat = which === "chat";
  el.listView.classList.toggle("hidden", chat);
  el.chatView.classList.toggle("hidden", !chat);
  el.app.classList.toggle("chat-open", chat);
}

function closeRoom(options = {}) {
  if (!state.roomId) return;
  const apply = () => {
    state.roomId = null;
    state.current = null;
    state.optimistic = null;
    state.historyKey = "";
    if (dictation.listening) stopDictation();
    resetConversation();
    swapViews("list");
    el.chatName.textContent = "에이전트";
    el.chatSub.textContent = "";
    el.input.value = "";
    resizeInput();
    setApprove(false);
    setNavCollapsed(el.listScroll.scrollTop > 20);
  };

  if (state.roomWs) {
    state.roomWs.onclose = null;
    state.roomWs.close();
    state.roomWs = null;
  }
  if (options.animated === false) apply();
  else navigate(apply, "pop");

  loadAgents();
  connectList();
}

/* ---------------------------------------------------------------- actions */

/* Optimistic UI: the bubble (or the status line) changes on touch-up and is
   reconciled with the relay's answer. A failed send puts the text back in the
   composer and removes the bubble it never confirmed. */

function provisionalMessage(role, kind, content) {
  return {
    id: "pending-" + Date.now() + "-" + Math.random().toString(36).slice(2, 7),
    role,
    kind,
    content,
    created_at: Date.now() / 1000,
  };
}

function dropOptimistic() {
  const pending = state.optimistic;
  state.optimistic = null;
  if (!pending) return;
  if (pending.node && pending.node.isConnected) pending.node.remove();
  if (state.lastBubble && state.lastBubble.wrap === pending.node) state.lastBubble = null;
  state.messages = state.messages.filter((message) => message.id !== pending.id);
}

async function sendPrompt() {
  const text = el.input.value;
  if (dictation.listening) stopDictation();
  if (!text.trim() || !state.roomId || state.sending) return;
  const roomId = state.roomId;
  state.sending = true;
  el.send.disabled = true;

  const provisional = provisionalMessage("user", "prompt", text);
  const node = appendMessage(provisional, true);
  state.optimistic = { id: provisional.id, node, text, roomId, role: "user" };
  el.input.value = "";
  resizeInput();

  try {
    const data = await api(`/api/agents/${encodeURIComponent(roomId)}/prompt`, {
      method: "POST",
      body: JSON.stringify({ text }),
    });
    dropOptimistic();
    if (data && data.message) appendMessage(data.message, true);
    if (data && data.agent) {
      state.current = data.agent;
      updateChatHeader();
    }
  } catch (err) {
    dropOptimistic();
    if (!el.input.value.trim()) {
      el.input.value = text;
      resizeInput();
    }
    if (err.status === 409 || err.code === "agent_blocked") {
      toast("답을 기다리는 중입니다. 승인 또는 취소를 먼저 눌러 주세요.");
      setApprove(true);
    } else {
      toast("전송 실패: " + err.message);
    }
  } finally {
    state.sending = false;
    el.send.disabled = !el.input.value.trim();
  }
}

const KEY_LABEL = {
  approve: "Approve (Enter)",
  cancel: "Cancel (Esc)",
  stop: "Stop (Ctrl+C)",
};

async function sendKey(key) {
  if (!state.roomId) return;
  const roomId = state.roomId;
  const before = state.current;
  const buttons = el.actionStrip.querySelectorAll("button");
  buttons.forEach((button) => (button.disabled = true));

  /* The terminal answers in a second or two; until then the phone shows the
     decision it just made (the strip closes on approve) and the system line
     that the relay will store anyway. */
  const provisional = provisionalMessage("system", "approval", KEY_LABEL[key] || key);
  const node = appendMessage(provisional, true);
  state.optimistic = {
    id: provisional.id,
    node,
    text: provisional.content,
    roomId,
    role: "system",
  };
  if (state.current) {
    state.current = {
      ...state.current,
      status: key === "approve" ? "working" : "idle",
    };
    updateChatHeader();
  }

  try {
    const data = await api(`/api/agents/${encodeURIComponent(roomId)}/keys`, {
      method: "POST",
      body: JSON.stringify({ key }),
    });
    dropOptimistic();
    if (data && data.message) appendMessage(data.message, true);
    if (data && data.agent) {
      state.current = data.agent;
      updateChatHeader();
    }
  } catch (err) {
    dropOptimistic();
    state.current = before;
    updateChatHeader();
    toast("키 전송 실패: " + err.message);
  } finally {
    buttons.forEach((button) => (button.disabled = false));
  }
}

function resizeInput() {
  const node = el.input;
  node.style.height = "22px";
  const next = Math.min(node.scrollHeight, 120);
  node.style.height = Math.max(22, next) + "px";
  el.send.disabled = !node.value.trim() || state.sending;
  syncDock();
}

function syncDock() {
  const height = el.dock.offsetHeight;
  if (height) document.documentElement.style.setProperty("--dock-h", height + "px");
}

/* ------------------------------------------------------------- dictation */

/* Voice input for the composer. The app is used with the phone in hand
   outdoors, where speaking beats typing. SpeechRecognition is progressive
   enhancement: where the engine is missing (most in-app WebViews, Firefox),
   the tap says so and points at the keyboard's own dictation key. */

const STT_UNSUPPORTED =
  "이 환경에서는 음성 인식을 지원하지 않습니다. 키보드 받아쓰기를 이용해 주세요.";

const STT_ERROR = {
  "not-allowed": "마이크 접근이 허용되지 않았습니다. 설정에서 마이크를 허용해 주세요.",
  "service-not-allowed": "마이크 접근이 허용되지 않았습니다. 설정에서 마이크를 허용해 주세요.",
  "audio-capture": "마이크를 찾지 못했습니다. 다른 앱이 쓰고 있지 않은지 확인해 주세요.",
  "no-speech": "음성이 들리지 않았습니다. 한 번 더 눌러 말해 주세요.",
  network: "음성 인식 서버에 연결하지 못했습니다. 잠시 뒤 다시 시도해 주세요.",
};

const dictation = {
  rec: null,
  listening: false,
  prefix: "", // what was already typed when dictation started
  spoken: "", // finalized phrases from this session
};

function speechEngine() {
  return window.SpeechRecognition || window.webkitSpeechRecognition || null;
}

function setListening(on) {
  dictation.listening = on;
  el.mic.classList.toggle("is-listening", on);
  el.mic.setAttribute("aria-pressed", on ? "true" : "false");
}

/* Rebuild the field from the text that was there plus this session's speech,
   so interim results can keep being replaced while finals accumulate. */
function paintDictation(interim) {
  el.input.value = dictation.prefix + dictation.spoken + interim;
  resizeInput();
}

function endDictation() {
  dictation.rec = null;
  dictation.spoken = "";
  dictation.prefix = "";
  setListening(false);
}

function stopDictation() {
  setListening(false);
  const rec = dictation.rec;
  if (!rec) return;
  try {
    rec.stop();
  } catch (_) {
    endDictation();
  }
}

function startDictation() {
  const Engine = speechEngine();
  if (!Engine) {
    toast(STT_UNSUPPORTED);
    return;
  }

  let rec;
  try {
    rec = new Engine();
    rec.lang = "ko-KR";
    rec.interimResults = true;
    rec.continuous = false;
    rec.maxAlternatives = 1;
  } catch (_) {
    toast(STT_UNSUPPORTED);
    return;
  }

  /* A previous session that was stopped but never ended would otherwise keep
     writing into the field alongside this one. */
  if (dictation.rec) {
    const stale = dictation.rec;
    dictation.rec = null;
    try {
      stale.abort();
    } catch (_) {
      /* already gone */
    }
  }

  const typed = el.input.value;
  dictation.rec = rec;
  dictation.spoken = "";
  dictation.prefix = typed && !/\s$/.test(typed) ? typed + " " : typed;

  rec.onresult = (event) => {
    if (dictation.rec !== rec) return;
    let interim = "";
    for (let index = event.resultIndex; index < event.results.length; index += 1) {
      const result = event.results[index];
      const chunk = result[0] ? result[0].transcript : "";
      if (result.isFinal) dictation.spoken += chunk;
      else interim += chunk;
    }
    paintDictation(interim);
  };

  rec.onerror = (event) => {
    if (dictation.rec !== rec) return;
    const code = (event && event.error) || "";
    const message = STT_ERROR[code];
    if (message) toast(message);
  };

  rec.onend = () => {
    /* The last final result can land together with this event, so only the
       listening chrome is torn down here; the text stays in the field. */
    if (dictation.rec !== rec) return;
    endDictation();
  };

  try {
    rec.start();
  } catch (_) {
    endDictation();
    toast(STT_UNSUPPORTED);
    return;
  }
  setListening(true);
}

function toggleDictation() {
  if (dictation.listening) {
    stopDictation();
    return;
  }
  if (!state.roomId) return;
  startDictation();
}

function setNavCollapsed(collapsed) {
  el.listNav.classList.toggle("is-collapsed", collapsed);
}

/* ------------------------------------------------------------ notifications

   Web Push on iOS is a Home Screen feature: a Safari tab has no PushManager,
   so the bell explains the two steps (Safari → 홈 화면에 추가, over HTTPS)
   instead of failing silently. The bell is the only control: subscribed shows
   tinted, off shows grey, blocked shows dimmed. */

const PUSH_UNSUPPORTED =
  "아이폰에서는 Safari → 홈 화면에 추가 후 HTTPS로 열어야 알림을 켤 수 있어요.";
const PUSH_DENIED = "알림이 차단되어 있어요. 설정 > 알림 > HERDR에서 허용해 주세요.";
const PUSH_FAILED = "알림을 켜지 못했어요. 잠시 뒤 다시 시도해 주세요.";

function pushSupported() {
  return (
    "serviceWorker" in navigator &&
    "PushManager" in window &&
    "Notification" in window &&
    window.isSecureContext
  );
}

/* base64url → Uint8Array, the form applicationServerKey expects. */
function base64urlToBytes(value) {
  const padded = String(value || "").replace(/-/g, "+").replace(/_/g, "/");
  const raw = atob(padded + "=".repeat((4 - (padded.length % 4)) % 4));
  const bytes = new Uint8Array(raw.length);
  for (let index = 0; index < raw.length; index += 1) bytes[index] = raw.charCodeAt(index);
  return bytes;
}

/* Turning notifications off is a decision, not a missing subscription: it is
   remembered so the silent re-subscribe below does not undo it. */
function pushOptOut() {
  try {
    return localStorage.getItem("pushOff") === "1";
  } catch (_) {
    return false;
  }
}

function setPushOptOut(off) {
  try {
    if (off) localStorage.setItem("pushOff", "1");
    else localStorage.removeItem("pushOff");
  } catch (_) {
    /* private mode */
  }
}

function paintBell(subscribed) {
  const denied =
    push.supported && "Notification" in window && Notification.permission === "denied";
  el.bell.classList.toggle("is-on", Boolean(subscribed));
  el.bell.classList.toggle("is-denied", !subscribed && denied);
  el.bell.setAttribute("aria-pressed", subscribed ? "true" : "false");
  el.bell.setAttribute("aria-label", subscribed ? "알림 끄기" : "알림 켜기");
  el.bell.title = subscribed ? "알림 켜짐" : denied ? "알림이 차단됨" : "알림 꺼짐";
}

async function pushRegistration() {
  if (!("serviceWorker" in navigator)) return null;
  try {
    return await navigator.serviceWorker.ready;
  } catch (_) {
    return null;
  }
}

async function currentSubscription() {
  try {
    const reg = await pushRegistration();
    if (!reg || !reg.pushManager) return null;
    return await reg.pushManager.getSubscription();
  } catch (_) {
    return null;
  }
}

async function subscribePush(options = {}) {
  const quiet = Boolean(options.quiet);
  const reg = await pushRegistration();
  if (!reg || !reg.pushManager) throw new Error("push manager unavailable");
  if (Notification.permission !== "granted") {
    if (quiet) return false;
    const answered = await Notification.requestPermission();
    if (answered !== "granted") {
      paintBell(false);
      toast(answered === "denied" ? PUSH_DENIED : "알림 권한이 승인되지 않았어요.");
      return false;
    }
  }
  push.granted = true;

  const key = await api("/api/push/vapid-public-key");
  const subscription = await reg.pushManager.subscribe({
    userVisibleOnly: true,
    applicationServerKey: base64urlToBytes(key.public_key),
  });
  const payload = subscription.toJSON();
  await api("/api/push/subscribe", {
    method: "POST",
    body: JSON.stringify({
      endpoint: payload.endpoint,
      keys: { p256dh: payload.keys.p256dh, auth: payload.keys.auth },
    }),
  });
  paintBell(true);
  setPushOptOut(false);
  if (!quiet) toast("알림을 켰어요. 확인이 필요하거나 작업이 끝나면 알려드릴게요.", 4400);
  return true;
}

async function unsubscribePush() {
  const subscription = await currentSubscription();
  if (subscription) {
    const endpoint = subscription.endpoint;
    try {
      await subscription.unsubscribe();
    } catch (_) {
      /* the browser already dropped it */
    }
    try {
      await api("/api/push/unsubscribe", {
        method: "POST",
        body: JSON.stringify({ endpoint }),
      });
    } catch (_) {
      /* the relay prunes it on the next 410 */
    }
  }
  paintBell(false);
  setPushOptOut(true);
  toast("알림을 껐어요.");
}

async function togglePush() {
  if (push.busy) return;
  if (!pushSupported()) {
    toast(PUSH_UNSUPPORTED, 6400);
    return;
  }
  push.busy = true;
  el.bell.classList.add("is-busy");
  try {
    const existing = await currentSubscription();
    if (existing) await unsubscribePush();
    else await subscribePush();
  } catch (err) {
    toast(PUSH_FAILED + (err && err.message ? " (" + err.message + ")" : ""), 5200);
    paintBell(false);
  } finally {
    push.busy = false;
    el.bell.classList.remove("is-busy");
  }
}

async function refreshPushState() {
  push.supported = pushSupported();
  if (!push.supported) {
    paintBell(false);
    return;
  }
  push.granted = Notification.permission === "granted";
  const subscription = await currentSubscription();
  paintBell(Boolean(subscription));
  // iOS drops a subscription now and then; heal it on the next open silently.
  if (!subscription && push.granted && !pushOptOut()) {
    try {
      await subscribePush({ quiet: true });
    } catch (_) {
      /* the next tap reports it */
    }
  }
}

/* ------------------------------------------------ iOS keyboard inset

   The keyboard shrinks the visual viewport, not the layout viewport, so the
   dock would sit behind it. --kb-inset is the covered height; the CSS moves
   the dock up by it and gives the conversation that much extra bottom
   padding, which keeps the last bubble visible above the composer. */

function syncKeyboardInset() {
  const viewport = window.visualViewport;
  const root = document.documentElement;
  if (viewport) {
    root.style.setProperty("--vv-top", Math.round(viewport.offsetTop) + "px");
    root.style.setProperty("--vv-height", Math.round(viewport.height) + "px");
    const kbOpen = window.innerHeight - viewport.height > 80;
    if (kbOpen) root.style.setProperty("--kb-inset-bottom", "0px");
    else root.style.removeProperty("--kb-inset-bottom");
  } else {
    root.style.removeProperty("--vv-top");
    root.style.removeProperty("--vv-height");
    root.style.removeProperty("--kb-inset-bottom");
  }
  root.style.setProperty("--kb-inset", "0px");
  if (document.documentElement.scrollTop !== 0) document.documentElement.scrollTop = 0;
  if (document.body.scrollTop !== 0) document.body.scrollTop = 0;
  if (window.scrollY !== 0 || window.scrollX !== 0) window.scrollTo(0, 0);
}

function scheduleKeyboardSync() {
  if (kb.pending) return;
  kb.pending = true;
  requestAnimationFrame(() => {
    kb.pending = false;
    syncKeyboardInset();
  });
}

let kbBurstRaf = 0;
function syncKeyboardBurst() {
  if (kbBurstRaf) cancelAnimationFrame(kbBurstRaf);
  const start = performance.now();
  const tick = (now) => {
    syncKeyboardInset();
    if (now - start < 450) {
      kbBurstRaf = requestAnimationFrame(tick);
    } else {
      kbBurstRaf = 0;
      if (state.roomId && isNearBottom()) scrollToBottom();
    }
  };
  kbBurstRaf = requestAnimationFrame(tick);
}

/* ------------------------------------------- interactive swipe back

   A touch that starts inside the left 24 pt moves the chat with the finger and
   reveals the list underneath; past a third of the screen (or a quick flick)
   releasing finishes the pop, otherwise the chat springs back. */

const swipe = {
  active: false,
  locked: false,
  startX: 0,
  startY: 0,
  dx: 0,
  lastX: 0,
  lastT: 0,
  velocity: 0,
  roomId: null,
};

function swipeBegin(event) {
  if (!state.roomId || event.touches.length !== 1) return;
  if (dictation.listening || document.documentElement.dataset.nav) return;
  const touch = event.touches[0];
  if (touch.clientX > 24) return;
  swipe.active = true;
  swipe.locked = false;
  swipe.dx = 0;
  swipe.startX = touch.clientX;
  swipe.startY = touch.clientY;
  swipe.lastX = touch.clientX;
  swipe.lastT = event.timeStamp;
  swipe.velocity = 0;
  swipe.roomId = state.roomId;
}

function swipeMove(event) {
  if (!swipe.active) return;
  const touch = event.touches[0];
  const dx = touch.clientX - swipe.startX;
  const dy = touch.clientY - swipe.startY;

  if (!swipe.locked) {
    if (Math.abs(dy) > 12 && Math.abs(dy) > Math.abs(dx)) {
      swipeReset();
      return;
    }
    if (dx <= 4) return;
    swipe.locked = true;
    el.app.classList.add("swipe-back");
    el.listView.classList.remove("hidden");
    el.chatView.style.transition = "none";
  }
  event.preventDefault();
  swipe.dx = Math.max(0, dx);
  el.chatView.style.transform = `translate3d(${swipe.dx}px, 0, 0)`;

  const now = event.timeStamp;
  const elapsed = Math.max(1, now - swipe.lastT);
  swipe.velocity = (touch.clientX - swipe.lastX) / elapsed;
  swipe.lastX = touch.clientX;
  swipe.lastT = now;
}

function swipeReset() {
  swipe.active = false;
  swipe.locked = false;
  swipe.dx = 0;
}

function swipeSnapBack() {
  swipeReset();
  el.chatView.style.transition = "transform 0.24s cubic-bezier(0.2, 0.9, 0.3, 1)";
  el.chatView.style.transform = "";
  window.setTimeout(() => {
    el.app.classList.remove("swipe-back");
    el.chatView.style.transition = "";
    if (state.roomId) el.listView.classList.add("hidden");
  }, 240);
}

function swipeFinish() {
  const width = el.app.clientWidth || window.innerWidth;
  const from = swipe.dx;
  const roomId = swipe.roomId;
  swipeReset();
  el.chatView.style.transition = "transform 0.22s cubic-bezier(0.2, 0.9, 0.3, 1)";
  el.chatView.style.transform = `translate3d(${Math.max(width, from)}px, 0, 0)`;
  window.setTimeout(() => {
    el.chatView.style.transition = "";
    el.chatView.style.transform = "";
    el.app.classList.remove("swipe-back");
    // Only close the room the gesture started on, never one opened meanwhile.
    if (state.roomId && state.roomId === roomId) closeRoom({ animated: false });
  }, 220);
}

function swipeEnd() {
  if (!swipe.active) return;
  const travelled = swipe.dx;
  if (!swipe.locked) {
    /* A plain tap (the back button included): nothing was dragged. */
    swipeReset();
    return;
  }
  const quick = swipe.velocity > 0.45;
  const commit = travelled > 96 || (travelled > 40 && quick);
  if (!commit) {
    swipeSnapBack();
    return;
  }
  swipeFinish();
}

/* --------------------------------------------------- pull to refresh

   The list is a scroller of its own, so a pull at the top is ours to draw: the
   content follows the finger a little, a ring fills and turns tinted at the
   threshold, and releasing past it refreshes the agent list. */

const ptr = {
  active: false,
  loading: false,
  startY: 0,
  pull: 0,
  threshold: 64,
  max: 110,
};

function paintPull(pull, animate) {
  ptr.pull = pull;
  el.ptr.style.opacity = pull > 0 ? String(Math.min(1, pull / 36)) : "0";
  el.ptr.classList.toggle("is-ready", pull >= ptr.threshold);
  el.ptrRing.style.transform = `rotate(${Math.min(pull / ptr.threshold, 1) * 270}deg)`;
  el.listScroll.style.transition = animate
    ? "transform 0.28s cubic-bezier(0.32, 0.72, 0, 1)"
    : "none";
  el.listScroll.style.transform = pull ? `translate3d(0, ${pull}px, 0)` : "";
}

async function pullRefresh() {
  ptr.loading = true;
  el.ptr.classList.add("is-refreshing");
  paintPull(ptr.threshold + 6, true);
  try {
    await loadAgents(true);
  } finally {
    ptr.loading = false;
    el.ptr.classList.remove("is-refreshing");
    paintPull(0, true);
  }
}

function pullBegin(event) {
  if (ptr.loading || event.touches.length !== 1) return;
  if (el.listScroll.scrollTop > 0) return;
  ptr.active = true;
  ptr.startY = event.touches[0].clientY;
  ptr.pull = 0;
}

function pullMove(event) {
  if (!ptr.active || ptr.loading || !event.touches.length) return;
  const dy = event.touches[0].clientY - ptr.startY;
  if (dy <= 0) {
    if (ptr.pull) paintPull(0, false);
    return;
  }
  if (el.listScroll.scrollTop > 0) {
    ptr.active = false;
    paintPull(0, false);
    return;
  }
  event.preventDefault();
  paintPull(Math.min(ptr.max, dy * 0.55), false);
}

function pullEnd() {
  if (!ptr.active) return;
  ptr.active = false;
  if (ptr.pull <= 0) return; /* a plain tap: leave the list untouched */
  if (ptr.pull >= ptr.threshold && !ptr.loading) pullRefresh();
  else paintPull(0, true);
}

/* ----------------------------------------------------------------- events */

el.composer.addEventListener("submit", (event) => {
  event.preventDefault();
  sendPrompt();
});

el.mic.addEventListener("click", toggleDictation);

el.input.addEventListener("input", () => {
  /* Typing while dictating keeps what was already heard: the edited field
     becomes the new base, so the next result appends instead of overwriting. */
  if (dictation.listening) {
    dictation.prefix = el.input.value;
    dictation.spoken = "";
  }
  resizeInput();
});
el.input.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    sendPrompt();
  }
});

el.actionStrip.addEventListener("click", (event) => {
  const button = event.target.closest("button[data-key]");
  if (button) sendKey(button.dataset.key);
});

el.segmented.addEventListener("click", (event) => {
  const button = event.target.closest(".seg[data-filter]");
  if (button) setFilter(button.dataset.filter);
});

el.back.addEventListener("click", () => closeRoom());
el.refresh.addEventListener("click", async () => {
  if (state.roomId) return;
  await loadAgents(true);
});
el.chatRefresh.addEventListener("click", async () => {
  if (!state.roomId) return;
  el.chatRefresh.classList.add("is-busy");
  const id = state.roomId;
  try {
    await openRoom(id, { animated: false });
  } finally {
    setTimeout(() => el.chatRefresh.classList.remove("is-busy"), 400);
  }
});

el.bell.addEventListener("click", togglePush);

/* Edge-swipe back lives on the whole chat view so a drag that starts on the
   header or a bubble still counts; it only arms inside the left 24 pt. */
el.chatView.addEventListener("touchstart", swipeBegin, { passive: true });
el.chatView.addEventListener("touchmove", swipeMove, { passive: false });
el.chatView.addEventListener("touchend", swipeEnd);
el.chatView.addEventListener("touchcancel", () => {
  if (swipe.active) swipeSnapBack();
});

el.listScroll.addEventListener("touchstart", pullBegin, { passive: true });
el.listScroll.addEventListener("touchmove", pullMove, { passive: false });
el.listScroll.addEventListener("touchend", pullEnd);
el.listScroll.addEventListener("touchcancel", pullEnd);

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.addEventListener("message", (event) => {
    const data = event.data || {};
    if (data.type === "open-agent" && data.agentId) openRoom(data.agentId);
  });
}

if (window.visualViewport) {
  window.visualViewport.addEventListener("resize", scheduleKeyboardSync);
  window.visualViewport.addEventListener("scroll", scheduleKeyboardSync);
}
window.addEventListener("resize", scheduleKeyboardSync);
window.addEventListener(
  "scroll",
  () => {
    if (window.scrollY !== 0) window.scrollTo(0, 0);
  },
  { passive: true }
);
let inputTapY = 0;
el.input.addEventListener(
  "touchstart",
  (event) => {
    if (event.touches.length === 1) inputTapY = event.touches[0].clientY;
  },
  { passive: true }
);
el.input.addEventListener("touchend", (event) => {
  if (document.activeElement === el.input || !event.changedTouches.length) return;
  if (Math.abs(event.changedTouches[0].clientY - inputTapY) > 10) return;
  event.preventDefault();
  el.input.focus({ preventScroll: true });
  syncKeyboardBurst();
});
el.input.addEventListener("focus", syncKeyboardBurst);
el.input.addEventListener("blur", syncKeyboardBurst);

el.messages.addEventListener("scroll", updateBadge, { passive: true });
el.messages.addEventListener("click", async (event) => {
  const button = event.target.closest(".code-copy");
  if (!button) return;
  try {
    await copyText(button.dataset.copy || "");
    button.textContent = "복사됨";
    setTimeout(() => {
      button.textContent = "복사";
    }, 1400);
  } catch (_) {
    toast("복사하지 못했습니다.");
  }
});
el.listScroll.addEventListener(
  "scroll",
  () => {
    setNavCollapsed(el.listScroll.scrollTop > 20);
  },
  { passive: true }
);
el.newBadge.addEventListener("click", () => {
  state.unread = false;
  scrollToBottom();
});

window.addEventListener("resize", syncDock);
if ("ResizeObserver" in window) new ResizeObserver(syncDock).observe(el.dock);

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") return;
  if (state.roomId && !state.roomWs) connectRoom(state.roomId);
  if (!state.roomId && !state.listWs) connectList();
  if (!state.roomId) loadAgents();
  refreshPushState();
});

window.addEventListener("online", () => {
  if (state.roomId) connectRoom(state.roomId);
  else connectList();
});

/* ---------------------------------------------------------------- startup */

(async function start() {
  /* Enable immediate :active states on iOS WebKit */
  document.addEventListener("touchstart", () => {}, { passive: true });
  setFilter("all");
  syncDock();
  syncKeyboardInset();
  if (false && "serviceWorker" in navigator) {
    try {
      await navigator.serviceWorker.register("/sw.js");
    } catch (_) {
      /* the offline shell is optional */
    }
  }
  await loadAgents();
  connectList();

  /* A tap on a notification lands on /frontend/?agent=<id>: open that room,
     then drop the parameter so a manual reload starts on the list. */
  const wanted = params.get("agent");
  if (wanted) {
    params.delete("agent");
    const query = params.toString();
    history.replaceState(
      null,
      "",
      location.pathname + (query ? "?" + query : "") + location.hash
    );
    await openRoom(wanted, { animated: false });
  }

  refreshPushState();
})();
