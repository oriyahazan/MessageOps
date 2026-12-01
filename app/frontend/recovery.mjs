const maxPosition = 9223372036854775807n;

export function validPosition(value) {
  return typeof value === "string" && /^(0|[1-9][0-9]{0,18})$/.test(value)
    && BigInt(value) <= maxPosition;
}

export const order = (a, b) => {
  // FastAPI emits UTC timestamps. Pad the fractional part before comparing.
  const key = (message) => {
    const [seconds, fraction = ""] = message.created_at.replace(/(?:Z|\+00:00)$/, "").split(".");
    return seconds + fraction.padEnd(6, "0");
  };
  const first = key(a);
  const second = key(b);
  return first < second ? -1 : first > second ? 1 : a.id.localeCompare(b.id);
};

export function rememberConversation(owner, conversation) {
  if (!owner.conversations.has(conversation.id)) {
    owner.conversations.set(conversation.id, {
      id: conversation.id,
      peer: conversation.user_one_id === owner.id ? conversation.user_two_id : conversation.user_one_id,
      created: conversation.created_at, checkpoint: "0", historyHead: "0",
      messages: new Map(), unread: new Set(), pendingRead: new Map(),
      outbox: new Map(), draft: "", cursor: undefined,
    });
  }
  return owner.conversations.get(conversation.id);
}

export function discoverConversations(owner, rows) {
  let added = false;
  for (const row of rows) {
    if (!owner.conversations.has(row.id)) added = true;
    const state = rememberConversation(owner, row);
    // The initial snapshot classifies history even if a socket drops mid-replay.
    if (!owner.discovered) state.historyHead = row.position;
  }
  owner.discovered = true;
  return added;
}

export function applyMessage(state, message, selfId) {
  if (!state.messages.has(message.id)) {
    const latest = message.created_at && (!state.latest || order(message, state.latest) > 0);
    state.messages.set(message.id, message);
    // REST history can render before the corresponding sequenced delivery arrives.
    if (message.sender_id !== selfId) state.pendingRead?.set(message.id, false);
    if (latest) state.latest = message;
  }
  if (message.sender_id === selfId) state.outbox.delete(message.client_message_id);
}

export function applyFrame(state, frame, selfId) {
  if (!validPosition(frame.position)) throw new Error("Invalid position");
  if (frame.type === "caught_up") {
    if (frame.position !== state.checkpoint) throw new Error("Incomplete replay");
    return;
  }
  if (frame.type !== "message") throw new Error("Unexpected delivery frame");
  const position = BigInt(frame.position);
  const checkpoint = BigInt(state.checkpoint);
  if (position <= checkpoint) return;
  if (position !== checkpoint + 1n) throw new Error("Missing message");
  const message = frame.message;
  if (!message?.id || (state.id !== undefined && message.conversation_id !== state.id)) {
    throw new Error("Invalid delivery message");
  }
  applyMessage(state, message, selfId);
  if (state.unread && message.sender_id !== selfId && position > BigInt(state.historyHead)
      && state.pendingRead.get(message.id) === false) state.unread.add(message.id);
  state.pendingRead?.delete(message.id);
  state.checkpoint = frame.position;
}

export function markRead(state, { active, visible, atLatest }) {
  if (!active || !visible || !atLatest) return false;
  for (const id of state.pendingRead.keys()) state.pendingRead.set(id, true);
  const changed = state.unread.size > 0;
  state.unread.clear();
  return changed;
}
