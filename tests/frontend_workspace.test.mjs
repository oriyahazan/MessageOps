import assert from "node:assert/strict";
import test from "node:test";
import { LiveWorkspace } from "../app/frontend/live.mjs";
import { applyFrame, applyMessage, discoverConversations, markRead } from "../app/frontend/recovery.mjs";

const owner = (id = "self") => ({
  id, token: "test-token", expires: Date.now() + 60000, conversations: new Map(),
});
const row = (id, position = "0") => ({
  id, position, user_one_id: "self", user_two_id: "peer", created_at: "2026-01-01T00:00:00Z",
});
const message = (id, position, sender = "peer") => ({
  type: "message", position: String(position), message: {
    id: `${id}-${position}`, conversation_id: id, sender_id: sender,
    content: `Message ${position}`, created_at: `2026-01-01T00:00:0${position}Z`,
  },
});
const caughtUp = (id, position) => ({ type: "caught_up", conversation_id: id, position: String(position) });

function setup(t, rows, { limit = 16, poll = () => assert.fail("Unexpected poll"), account = owner() } = {}) {
  const sockets = [];
  class Socket {
    constructor(url) {
      this.url = url.href;
      this.sent = [];
      sockets.push(this);
    }
    send(payload) { this.sent.push(JSON.parse(payload)); }
    close() { this.closed = true; }
    receive(frame) { this.onmessage({ data: JSON.stringify(frame) }); }
  }
  t.mock.method(Math, "random", () => 0.5);
  const globals = { WebSocket: Socket, location: { origin: "https://example.test", protocol: "https:" }, navigator: { onLine: true } };
  for (const [name, value] of Object.entries(globals)) {
    const previous = Object.getOwnPropertyDescriptor(globalThis, name);
    Object.defineProperty(globalThis, name, { configurable: true, value });
    t.after(() => previous ? Object.defineProperty(globalThis, name, previous) : delete globalThis[name]);
  }
  discoverConversations(account, rows);
  const updates = [];
  const live = new LiveWorkspace(account, limit, poll, (state) => updates.push(state?.id),
    () => assert.fail("Unexpected expiry"));
  t.after(() => live.stop());
  return { live, account, sockets, updates, state: (id) => account.conversations.get(id) };
}

function authenticate(socket) {
  assert.equal(socket.url, "wss://example.test/api/ws");
  socket.onopen();
  assert.deepEqual(socket.sent[0], { type: "auth", token: "test-token" });
  socket.receive({ type: "auth_ok" });
  return socket.sent.slice(1).map(({ conversation_id, after }) => [conversation_id, after]);
}

test("one authenticated socket subscribes to background and newly discovered conversations", (t) => {
  const { live, account, sockets, state, updates } = setup(t, [row("a"), row("b")]);
  const [socket] = sockets;
  assert.deepEqual(authenticate(socket), [["a", "0"], ["b", "0"]]);
  live.prioritize(state("a"));
  socket.receive(caughtUp("a", 0));
  socket.receive(caughtUp("b", 0));
  socket.receive(message("b", 1));
  assert.equal(updates.at(-1), "b");
  assert.equal(state("b").unread.size, 1);
  assert.equal(state("b").latest.content, "Message 1");
  assert.equal(state("b").latest.created_at, "2026-01-01T00:00:01Z");

  discoverConversations(account, [row("a"), row("b", "1"), row("c", "1")]);
  live.subscribe();
  live.prioritize(state("c"));
  assert.equal(sockets.length, 1);
  assert.deepEqual(socket.sent.slice(1).map((frame) => frame.conversation_id), ["a", "b", "c"]);
  socket.receive(message("c", 1));
  socket.receive(caughtUp("c", 1));
  assert.equal(state("c").unread.size, 1);
  assert.equal(state("b").unread.size, 1);
});

test("initial replay is historical even across reconnect, and missed messages count once", (t) => {
  const { live, sockets, state } = setup(t, [row("a", "2"), row("b", "1")]);
  const [first] = sockets;
  authenticate(first);
  first.receive(message("a", 1));
  first.receive(message("b", 1));
  first.receive(caughtUp("b", 1));
  first.onclose();
  live.prioritize(state("b"));
  live.connect();
  const second = sockets[1];
  assert.deepEqual(authenticate(second), [["b", "1"], ["a", "1"]]);
  first.receive(message("a", 2));
  assert.equal(state("a").checkpoint, "1");
  second.receive(message("a", 2));
  assert.equal(state("a").unread.size, 0);
  second.receive(message("a", 3));
  second.receive(message("b", 2));
  second.receive(caughtUp("b", 2));
  second.receive(caughtUp("a", 3));
  second.receive(message("a", 3));
  second.receive(message("a", 4, "self"));
  assert.equal(state("a").unread.size, 1);
  assert.equal(state("b").unread.size, 1);
  assert.deepEqual([state("a").checkpoint, state("b").checkpoint], ["4", "2"]);
  assert.equal(live.status(state("a")), "Connected");
});

test("read state requires an active visible chat at the latest messages", () => {
  const account = owner();
  discoverConversations(account, [row("a")]);
  const state = account.conversations.get("a");
  const pending = message("a", 1);
  applyMessage(state, pending.message, account.id);
  applyMessage(state, pending.message, account.id);
  assert.equal(state.unread.size, 0);
  assert.equal(markRead(state, { active: true, visible: false, atLatest: true }), false);
  applyFrame(state, pending, account.id);
  assert.equal(state.messages.size, 1);
  assert.equal(markRead(state, { active: false, visible: true, atLatest: true }), false);
  assert.equal(markRead(state, { active: true, visible: false, atLatest: true }), false);
  assert.equal(markRead(state, { active: true, visible: true, atLatest: false }), false);
  assert.equal(state.unread.size, 1);
  assert.equal(markRead(state, { active: true, visible: true, atLatest: true }), true);
  applyFrame(state, pending, account.id);
  assert.equal(state.unread.size, 0);

  const alreadyRead = message("a", 2);
  applyMessage(state, alreadyRead.message, account.id);
  markRead(state, { active: true, visible: true, atLatest: true });
  applyFrame(state, alreadyRead, account.id);
  assert.equal(state.unread.size, 0);
  assert.equal(state.checkpoint, "2");
});

test("limit is respected, the active overflow chat polls first, then gets the first slot on reconnect", async (t) => {
  const requests = [];
  const { live, sockets, state } = setup(t, [row("a"), row("b"), row("c")], {
    limit: 1,
    poll: async (state, after) => {
      requests.push([state.id, after]);
      return { position: "1", items: [message(state.id, 1)] };
    },
  });
  assert.deepEqual(authenticate(sockets[0]), [["a", "0"]]);
  live.prioritize(state("c"));
  assert.equal(sockets[0].sent.length, 2);
  assert.equal(live.status(state("c")), "Polling for messages");
  await live.pollOverflow();
  await live.pollOverflow();
  assert.deepEqual(requests, [["c", "0"], ["b", "0"]]);
  assert.equal(state("c").unread.size, 1);
  sockets[0].onclose();
  live.connect();
  assert.deepEqual(authenticate(sockets[1]), [["c", "1"]]);
  sockets[1].receive(caughtUp("c", 1));
  assert.equal(state("c").unread.size, 1);
});

test("logout stops socket, retry, and in-flight polling from updating a new session", async (t) => {
  let finish;
  const { live, sockets, updates, state } = setup(t, [row("a"), row("b")], {
    limit: 1, poll: () => new Promise((resolve) => { finish = resolve; }),
  });
  const [socket] = sockets;
  authenticate(socket);
  socket.receive(message("a", 1));
  const polling = live.pollOverflow();
  live.stop();
  const nextAccount = owner("other");
  discoverConversations(nextAccount, [row("a"), row("b")]);
  const updateCount = updates.length;
  assert.equal(socket.closed, true);
  socket.receive(message("a", 2));
  socket.onclose();
  finish({ position: "1", items: [message("b", 1)] });
  await polling;
  live.connect();
  assert.equal(sockets.length, 1);
  assert.equal(updates.length, updateCount);
  assert.equal(state("a").checkpoint, "1");
  assert.equal(state("b").checkpoint, "0");
  for (const conversation of nextAccount.conversations.values()) {
    assert.equal(conversation.unread.size, 0);
    assert.equal(conversation.checkpoint, "0");
  }
});

test("an in-flight poll cannot overtake WebSocket replay during promotion", async (t) => {
  let finish;
  const { live, sockets, state } = setup(t, [row("a"), row("b", "1")], {
    limit: 1, poll: () => new Promise((resolve) => { finish = resolve; }),
  });
  authenticate(sockets[0]);
  const polling = live.pollOverflow();
  sockets[0].onclose();
  live.prioritize(state("b"));
  live.connect();
  assert.deepEqual(authenticate(sockets[1]), [["b", "0"]]);
  finish({ position: "2", items: [message("b", 1), message("b", 2)] });
  await polling;
  assert.equal(state("b").checkpoint, "0");
  sockets[1].receive(message("b", 1));
  sockets[1].receive(message("b", 2));
  sockets[1].receive(caughtUp("b", 2));
  assert.deepEqual([...state("b").unread], ["b-2"]);
  assert.equal(state("b").messages.size, 2);
});
