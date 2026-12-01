import { LiveWorkspace } from "./live.mjs";
import { applyMessage, discoverConversations, markRead, order, rememberConversation } from "./recovery.mjs";

const $ = (id) => document.getElementById(id);
const clock = new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" });
const day = new Intl.DateTimeFormat(undefined, { dateStyle: "long" });
const shortDay = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric" });
let session;
let selected;
let live;
let view = "list";
let registering = false;
let peopleRequest = 0;
let peopleOffset = 0;
let peopleQuery = "";
let expiryTimer;
let refreshTimer;
let unreadMarker;
let renderJob = 0;

function element(tag, className, value) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (value !== undefined) node.textContent = value;
  return node;
}

function avatar(name) {
  const initials = name.split("_").filter(Boolean).map((part) => part[0]).slice(0, 2).join("");
  const color = [...name].reduce((sum, char) => sum + char.codePointAt(0), 0) % 5;
  const node = element("span", `avatar tone-${color}`, (initials || name[0]).toUpperCase());
  node.setAttribute("aria-hidden", "true");
  return node;
}

async function api(path, { owner, body } = {}) {
  const headers = {};
  if (owner) headers.Authorization = `Bearer ${owner.token}`;
  if (body) headers["Content-Type"] = "application/json";
  const deadline = AbortSignal.timeout(15000);
  const signal = owner ? AbortSignal.any([owner.abort.signal, deadline]) : deadline;
  let response;
  try {
    response = await fetch(path, {
      method: body ? "POST" : "GET", headers, signal,
      body: body ? JSON.stringify(body) : undefined, cache: "no-store",
    });
  } catch {
    throw new Error("Service unavailable. Please try again.");
  }
  if (owner && owner !== session) throw new Error("Session ended.");
  if (response.status === 401 && owner) signOut("Your session expired. Sign in again.");
  if (!response.ok) {
    const error = new Error(response.status >= 500 ? "Service unavailable. Please try again." : "Request could not be completed.");
    error.status = response.status;
    throw error;
  }
  let result;
  try {
    result = await response.json();
  } catch {
    throw new Error("Service unavailable. Please try again.");
  }
  if (owner && owner !== session) throw new Error("Session ended.");
  return result;
}

function authMode(register, notice = "") {
  registering = register;
  $("auth-title").textContent = register ? "Create an account" : "Sign in";
  $("auth-description").textContent = register ? "Get started with MessageOps." : "Open your messaging workspace.";
  $("auth-submit").textContent = register ? "Create account" : "Sign in";
  $("auth-prompt").textContent = register ? "Already have an account?" : "New to MessageOps?";
  $("toggle-auth").textContent = register ? "Sign in" : "Create an account";
  $("password").autocomplete = register ? "new-password" : "current-password";
  $("password").minLength = register ? 12 : 1;
  $("password").value = "";
  $("password-help").hidden = !register;
  $("auth-notice").textContent = notice;
}

function stopLive() {
  live?.stop();
  live = undefined;
  cancelAnimationFrame(renderJob);
  renderJob = 0;
}

function signOut(notice = "Signed out.") {
  stopLive();
  clearTimeout(refreshTimer);
  session?.abort.abort();
  session = selected = unreadMarker = undefined;
  clearTimeout(expiryTimer);
  for (const id of ["conversation-list", "people-results", "messages", "participant-avatar", "self-avatar"]) {
    $(id).replaceChildren();
  }
  for (const id of ["participant", "connection", "people-status", "history-status", "message-announcement"]) {
    $(id).textContent = "";
  }
  $("credentials").reset();
  $("draft").value = $("query").value = "";
  $("self-avatar").removeAttribute("title");
  $("self-avatar").removeAttribute("aria-label");
  $("workspace").hidden = true;
  $("auth").hidden = false;
  authMode(false, notice);
  $("username").focus();
}

function expire(owner) {
  if (session !== owner) return;
  const remaining = owner.expires - Date.now();
  if (remaining <= 0) signOut("Your session expired. Sign in again.");
  else expiryTimer = setTimeout(() => expire(owner), Math.min(remaining, 2147483647));
}

$("toggle-auth").onclick = () => {
  authMode(!registering);
  $("username").focus();
};
$("credentials").onsubmit = async (event) => {
  event.preventDefault();
  const body = { username: $("username").value, password: $("password").value };
  $("auth-submit").disabled = $("toggle-auth").disabled = true;
  $("auth-notice").textContent = registering ? "Creating your account…" : "Signing in…";
  try {
    if (registering) {
      await api("/api/auth/register", { body });
      authMode(false, "Account created. Sign in to continue.");
      $("password").focus();
      return;
    }
    const { access_token: token } = await api("/api/auth/login", { body });
    // Claims drive UI identity and expiry only. The server verifies the token.
    const { sub: id, exp } = JSON.parse(atob(token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/")));
    const self = { id, username: body.username };
    session = {
      token, id, expires: exp * 1000, abort: new AbortController(),
      people: new Map([[id, self]]), conversations: new Map(),
    };
    $("credentials").reset();
    $("self-avatar").replaceChildren(avatar(self.username));
    $("self-avatar").title = self.username;
    $("self-avatar").setAttribute("aria-label", `Signed in as ${self.username}`);
    $("auth").hidden = true;
    $("workspace").hidden = false;
    show("list");
    expire(session);
    if (session) {
      const owner = session;
      const limit = Number(document.querySelector('meta[name="messageops-ws-max-subscriptions"]').content);
      live = new LiveWorkspace(owner, limit,
        (state, after) => api(`/api/conversations/${state.id}/delivery?after=${after}`, { owner }),
        scheduleRender, () => signOut("Your session expired. Sign in again."));
      refreshConversations(true);
      $("nav-messages").focus();
    }
  } catch (error) {
    $("auth-notice").textContent = error.status === 401 ? "Check your username and password."
      : error.status === 409 ? "That username is unavailable."
      : error.status === 422 ? "Check the username and password requirements." : error.message;
  } finally {
    $("password").value = "";
    $("auth-submit").disabled = $("toggle-auth").disabled = false;
  }
};

function show(next) {
  view = next;
  if (next !== "chat") {
    selected = unreadMarker = undefined;
    live?.prioritize();
  }
  $("workspace").dataset.view = next;
  $("nav-messages").setAttribute("aria-pressed", String(next !== "directory"));
  $("nav-people").setAttribute("aria-pressed", String(next === "directory"));
  $("welcome").hidden = next !== "list";
  $("directory").hidden = next !== "directory";
  $("chat").hidden = next !== "chat";
}

function retryButton(label, action) {
  const button = element("button", "secondary", label);
  button.onclick = action;
  return button;
}

async function refreshConversations(initial = false) {
  const owner = session;
  if (owner.refreshing) return;
  clearTimeout(refreshTimer);
  owner.refreshing = true;
  const list = $("conversation-list");
  if (initial && !owner.conversations.size) list.textContent = "Loading conversations…";
  try {
    const rows = await api("/api/conversations/sync", { owner });
    const added = discoverConversations(owner, rows);
    live.subscribe();
    if (initial || added) renderList();
    const unresolved = new Set([...owner.conversations.values()]
      .map((state) => state.peer).filter((id) => !owner.people.has(id)));
    const resolvedNames = unresolved.size > 0;
    for (let offset = 0; unresolved.size && offset <= 10000; offset += 100) {
      const people = await api(`/api/users?limit=100&offset=${offset}`, { owner });
      people.forEach((person) => {
        owner.people.set(person.id, person);
        unresolved.delete(person.id);
      });
      if (people.length < 100) break;
    }
    if (initial || added || resolvedNames) {
      renderList();
      if (view === "chat") renderParticipant();
    }
  } catch (error) {
    if (session === owner && !owner.discovered) {
      list.replaceChildren(element("p", "list-notice", error.message),
        retryButton("Refresh conversations", () => refreshConversations(true)));
    }
  } finally {
    owner.refreshing = false;
    if (session === owner) {
      refreshTimer = setTimeout(refreshWhenOnline, 15000);
    }
  }
}

function refreshWhenOnline() {
  if (session && navigator.onLine) refreshConversations(!session.discovered);
}

function renderList() {
  const list = $("conversation-list");
  const states = [...session.conversations.values()];
  states.sort((a, b) => order(
    b.latest ?? { created_at: b.created, id: b.id },
    a.latest ?? { created_at: a.created, id: a.id },
  ));
  const focused = document.activeElement?.dataset.conversation;
  list.replaceChildren();
  if (!states.length) list.append(element("p", "list-notice", "Your conversations will appear here."));
  for (const state of states) {
    const last = state.latest;
    const name = session.people.get(state.peer)?.username ?? "Colleague";
    const button = element("button", "conversation-row");
    button.dataset.conversation = state.id;
    if (view === "chat" && selected === state) button.setAttribute("aria-current", "true");
    const details = element("span", "row-copy");
    details.append(element("strong", "", name), element("span", "preview", last?.content ?? "Direct conversation"));
    button.append(avatar(name), details);
    const meta = element("span", "row-meta");
    if (last) {
      const when = new Date(last.created_at);
      const formatter = when.toDateString() === new Date().toDateString() ? clock : shortDay;
      const time = element("time", "row-time", formatter.format(when));
      time.dateTime = last.created_at;
      meta.append(time);
    }
    if (state.unread.size) {
      button.classList.add("unread");
      const count = state.unread.size;
      const badge = element("span", "unread-badge", count > 99 ? "99+" : count);
      badge.setAttribute("aria-hidden", "true");
      meta.append(badge, element("span", "sr-only",
        `${count} unread ${count === 1 ? "message" : "messages"}`));
    }
    button.append(meta);
    button.onclick = () => openChat(state);
    list.append(button);
    if (focused === state.id) button.focus({ preventScroll: true });
  }
}

async function searchPeople(reset = true) {
  const owner = session;
  const request = ++peopleRequest;
  if (reset) {
    peopleQuery = $("query").value;
    peopleOffset = 0;
    $("people-results").replaceChildren();
  }
  $("people-status").textContent = "Loading colleagues…";
  $("more-people").hidden = true;
  try {
    const query = new URLSearchParams({ limit: 20, offset: peopleOffset });
    if (peopleQuery) query.set("username", peopleQuery);
    const rows = await api(`/api/users?${query}`, { owner });
    if (request !== peopleRequest) return;
    for (const person of rows.filter(({ id }) => id !== owner.id)) {
      owner.people.set(person.id, person);
      const row = element("button", "person-row");
      row.append(avatar(person.username), element("strong", "", person.username), element("span", "person-action", "Message"));
      row.onclick = async () => {
        const openingRequest = peopleRequest;
        row.disabled = true;
        $("people-status").textContent = "Opening conversation…";
        try {
          const conversation = await api("/api/conversations", { owner, body: { user_id: person.id } });
          const state = rememberConversation(owner, conversation);
          live.subscribe();
          if (view === "directory" && openingRequest === peopleRequest) openChat(state);
          else renderList();
        } catch (error) {
          if (session === owner && openingRequest === peopleRequest) $("people-status").textContent = error.message;
        } finally {
          row.disabled = false;
        }
      };
      $("people-results").append(row);
    }
    peopleOffset += rows.length;
    $("more-people").hidden = rows.length < 20 || peopleOffset > 10000;
    $("people-status").textContent = $("people-results").children.length ? "" : "No colleagues found.";
  } catch (error) {
    if (session !== owner || request !== peopleRequest) return;
    $("people-status").textContent = error.message;
    if (!reset) $("more-people").hidden = false;
  }
}

function directory() {
  if (view === "directory") {
    $("query").focus();
    return;
  }
  show("directory");
  renderList();
  $("query").focus();
  searchPeople();
}

function listView() {
  show("list");
  renderList();
  $("nav-messages").focus();
}

function renderParticipant() {
  const name = session.people.get(selected.peer)?.username ?? "Colleague";
  $("participant").textContent = name;
  $("participant-avatar").replaceChildren(avatar(name));
}

function openChat(state) {
  if (view === "chat" && selected === state) {
    $("draft").focus();
    return;
  }
  selected = state;
  unreadMarker = undefined;
  show("chat");
  renderParticipant();
  $("draft").value = state.draft;
  $("message-announcement").textContent = "";
  $("composer-help").textContent = "Enter to send · Shift+Enter for a new line";
  $("history").scrollTop = 0;
  $("latest").hidden = true;
  live.prioritize(state);
  updateConnection();
  renderHistory(state.unread.size ? "unread" : "bottom");
  renderList();
  if (state.cursor === undefined && !state.loading) loadHistory(state);
  $("draft").focus({ preventScroll: true });
}

function scheduleRender(changed) {
  if (changed) changed.dirty = true;
  if (renderJob) return;
  const owner = session;
  renderJob = requestAnimationFrame(() => {
    renderJob = 0;
    if (session !== owner) return;
    if (view === "chat") {
      updateConnection();
      if (selected.dirty) renderHistory();
    }
    renderList();
  });
}

function updateConnection() {
  if (view !== "chat") return;
  const status = live.status(selected);
  $("connection").textContent = status;
  $("connection").dataset.connected = String(status === "Connected");
  const syncing = status === "Syncing messages";
  if (selected.syncing !== syncing) selected.dirty = true;
  selected.syncing = syncing;
}

function readLatest() {
  if (!selected) return false;
  return markRead(selected, {
    active: view === "chat" && !selected.dirty,
    visible: document.visibilityState === "visible",
    atLatest: nearLatest(2),
  });
}

function nearLatest(distance = 48) {
  const history = $("history");
  return history.scrollHeight - history.scrollTop - history.clientHeight < distance;
}

function renderHistory(mode) {
  const state = selected;
  const history = $("history");
  const atBottom = nearLatest(2);
  const top = history.scrollTop;
  const height = history.scrollHeight;
  const focused = document.activeElement?.dataset.retry;
  const sorted = [...state.messages.values()]
    .filter((message) => !state.boundary || order(message, state.boundary) >= 0
      || state.unread.has(message.id) || message.id === unreadMarker)
    .sort(order);
  const firstUnread = sorted.findIndex((message) => state.unread.has(message.id) || message.id === unreadMarker);
  const start = Math.max(0, sorted.length - 20);
  const messages = state.cursor === undefined
    ? sorted.slice(firstUnread < 0 ? start : Math.min(start, firstUnread)) : sorted;
  $("older").hidden = !state.cursor && !(state.cursor === undefined && state.error);
  $("older").disabled = !!state.loading;
  $("older").textContent = state.cursor === undefined ? "Retry history" : "Load older messages";
  $("history-status").textContent = state.loading ? "Loading messages…" : state.error
    || (!messages.length && !state.outbox.size && !state.syncing && state.cursor !== undefined ? "No messages yet. Start the conversation below." : "");
  const output = document.createDocumentFragment();
  let previousDay;
  let separator;
  if (state.unread.size && !state.unread.has(unreadMarker)) {
    unreadMarker = messages.find((message) => state.unread.has(message.id))?.id;
  }
  function append(message, status) {
    const when = new Date(message.created_at);
    const date = day.format(when);
    if (date !== previousDay) {
      output.append(element("div", "date-separator", date));
      previousDay = date;
    }
    if (message.id === unreadMarker) {
      separator = element("div", "date-separator new-messages", "New messages");
      output.append(separator);
    }
    const own = message.sender_id === session.id;
    const line = element("div", own ? "message own" : "message");
    const bubble = element("p", "bubble", message.content);
    const meta = element("div", "message-meta");
    const time = element("time", "", clock.format(when));
    time.dateTime = message.created_at;
    meta.append(time);
    if (own) meta.append(element("span", status === "Failed" ? "failed" : "", status));
    if (status === "Failed") {
      const button = retryButton("Retry", () => submit(state, message));
      button.dataset.retry = message.client_message_id;
      meta.append(button);
    }
    line.append(bubble, meta);
    output.append(line);
  }
  messages.forEach((message) => append(message, "Sent"));
  state.outbox.forEach((message) => append(message, message.status));
  $("messages").replaceChildren(output);
  if (focused) {
    const retry = [...$("messages").querySelectorAll("[data-retry]")].find((button) => button.dataset.retry === focused);
    (retry ?? $("draft")).focus({ preventScroll: true });
  }
  if (mode === "prepend") history.scrollTop = top + history.scrollHeight - height;
  else if (mode === "unread" && separator) {
    history.scrollTop += separator.getBoundingClientRect().top - history.getBoundingClientRect().top;
  } else if (mode === "bottom" || (atBottom && document.visibilityState === "visible")) {
    history.scrollTop = history.scrollHeight;
  } else history.scrollTop = top;
  state.dirty = false;
  if (readLatest()) renderList();
  $("latest").hidden = nearLatest();
}

async function loadHistory(state) {
  if (state.loading || state.cursor === null) return;
  const owner = session;
  const before = state.cursor;
  state.loading = true;
  state.error = "";
  renderHistory();
  try {
    const suffix = before ? `?before=${encodeURIComponent(before)}` : "";
    const page = await api(`/api/conversations/${state.id}/messages${suffix}`, { owner });
    page.items.forEach((message) => applyMessage(state, message, owner.id));
    state.cursor = page.next_cursor;
    state.boundary = page.next_cursor ? page.items.at(-1) : undefined;
  } catch (error) {
    state.error = error.message;
  } finally {
    state.loading = false;
    if (session === owner) {
      if (view === "chat" && selected === state) renderHistory(before ? "prepend" : undefined);
      renderList();
    }
  }
}

function messageId() {
  if (crypto.randomUUID) return crypto.randomUUID();
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
  return hex.replace(/^(........)(....)(....)(....)(............)$/, "$1-$2-$3-$4-$5");
}

async function submit(state, message) {
  const owner = session;
  if (message.status === "Pending") return;
  message.status = "Pending";
  renderHistory(message.newSubmission ? "bottom" : undefined);
  message.newSubmission = false;
  try {
    const saved = await api(`/api/conversations/${state.id}/messages`, {
      owner, body: { client_message_id: message.client_message_id, content: message.content },
    });
    applyMessage(state, saved, owner.id);
    if (selected === state && view === "chat") $("message-announcement").textContent = "Message sent.";
  } catch {
    if (state.outbox.has(message.client_message_id)) {
      message.status = "Failed";
      if (session === owner && selected === state && view === "chat") {
        $("message-announcement").textContent = "Message could not be confirmed. Retry is available.";
      }
    }
  } finally {
    if (session === owner) {
      if (selected === state && view === "chat") renderHistory();
      renderList();
    }
  }
}

$("logout").onclick = () => signOut();
$("nav-messages").onclick = $("back").onclick = listView;
for (const id of ["nav-people", "new-chat", "find", "welcome-people"]) $(id).onclick = directory;
$("people-search").onsubmit = (event) => {
  event.preventDefault();
  searchPeople();
};
$("more-people").onclick = () => searchPeople(false);
$("older").onclick = () => loadHistory(selected);
$("history").onscroll = () => {
  $("latest").hidden = nearLatest();
  if (readLatest()) renderList();
};
$("latest").onclick = () => {
  $("history").scrollTop = $("history").scrollHeight;
  $("history").focus({ preventScroll: true });
};
$("draft").oninput = () => { selected.draft = $("draft").value; };
$("draft").onkeydown = (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    $("composer").requestSubmit();
  }
};
$("composer").onsubmit = (event) => {
  event.preventDefault();
  const content = $("draft").value;
  if (!content.trim() || content.includes("\0")) {
    $("message-announcement").textContent = "Enter a message with valid text.";
    $("composer-help").textContent = "Enter a message with valid text.";
    return;
  }
  $("composer-help").textContent = "Enter to send · Shift+Enter for a new line";
  const id = messageId();
  const message = {
    client_message_id: id, sender_id: session.id, content,
    created_at: new Date().toISOString(), newSubmission: true,
  };
  selected.outbox.set(id, message);
  $("draft").value = selected.draft = "";
  $("draft").focus();
  submit(selected, message);
};
document.addEventListener("visibilitychange", () => {
  if (readLatest()) renderList();
});
window.addEventListener("offline", () => live?.offline());
window.addEventListener("online", () => {
  live?.connect();
  refreshWhenOnline();
});
window.addEventListener("pageshow", () => {
  clearTimeout(expiryTimer);
  if (session) expire(session);
});
