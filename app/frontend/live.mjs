import { applyFrame, validPosition } from "./recovery.mjs";

const pollInterval = 5000;
const idlePollInterval = 15000;

export class LiveWorkspace {
  constructor(session, limit, poll, update, expire) {
    this.session = session;
    this.limit = limit;
    this.poll = poll;
    this.update = update;
    this.expire = expire;
    this.attempt = 0;
    this.subscriptions = new Map();
    this.pollAfter = new Map();
    this.connect();
    this.schedulePoll();
  }

  stop() {
    this.stopped = true;
    clearTimeout(this.pollTimer);
    clearTimeout(this.retry);
    this.disconnect();
  }

  disconnect() {
    clearTimeout(this.handshake);
    const socket = this.socket;
    this.socket = null;
    this.authenticated = false;
    for (const entry of this.subscriptions.values()) clearTimeout(entry.timeout);
    this.subscriptions.clear();
    socket?.close();
  }

  offline() {
    clearTimeout(this.retry);
    this.disconnect();
    this.update();
  }

  prioritize(state) {
    this.active = state;
    this.subscribe();
    // The protocol holds existing slots until disconnect. Promote through REST in the meantime.
    if (state && !this.subscriptions.has(state.id)) {
      const timing = this.pollAfter.get(state.id);
      if (timing) timing.next = timing.earliest;
      this.schedulePoll(0);
    }
    this.update();
  }

  orderedStates() {
    const states = [...this.session.conversations.values()];
    return this.active ? [this.active, ...states.filter((state) => state !== this.active)] : states;
  }

  subscribe() {
    if (!this.authenticated || !this.session.discovered) return;
    for (const state of this.orderedStates()) {
      if (this.subscriptions.size === this.limit) break;
      if (this.subscriptions.has(state.id)) continue;
      const entry = { caughtUp: false };
      this.subscriptions.set(state.id, entry);
      this.armReplayTimeout(entry);
      this.socket.send(JSON.stringify({
        type: "subscribe", conversation_id: state.id, after: state.checkpoint,
      }));
    }
  }

  armReplayTimeout(entry) {
    clearTimeout(entry.timeout);
    entry.timeout = setTimeout(() => this.reconnect(), 30000);
  }

  status(state) {
    if (!navigator.onLine) return "Offline";
    const entry = this.subscriptions.get(state.id);
    if (entry) return entry.caughtUp ? "Connected" : "Syncing messages";
    if (this.authenticated) return "Polling for messages";
    return this.attempt > 2 ? "Temporarily unavailable" : this.attempt ? "Reconnecting" : "Connecting";
  }

  schedulePoll(delay = pollInterval) {
    if (this.stopped || this.polling) return;
    clearTimeout(this.pollTimer);
    this.pollTimer = setTimeout(() => this.pollOverflow(), delay);
  }

  async pollOverflow() {
    if (this.stopped || this.polling) return;
    this.polling = true;
    try {
      if (!navigator.onLine || !this.session.discovered || (!this.authenticated && this.attempt < 2)) return;
      const now = Date.now();
      const due = this.orderedStates().filter((state) =>
        !this.subscriptions.has(state.id) && (this.pollAfter.get(state.id)?.next ?? 0) <= now);
      due.sort((a, b) => Number(b === this.active) - Number(a === this.active)
        || (this.pollAfter.get(a.id)?.next ?? 0) - (this.pollAfter.get(b.id)?.next ?? 0));
      await Promise.all(due.slice(0, 4).map(async (state) => {
        const timing = { earliest: now + pollInterval, next: now + idlePollInterval };
        this.pollAfter.set(state.id, timing);
        const after = state.checkpoint;
        try {
          const page = await this.poll(state, after);
          if (this.stopped || this.subscriptions.has(state.id) || state.checkpoint !== after) return;
          if (!validPosition(page.position) || BigInt(page.position) < BigInt(after)) {
            throw new Error("Invalid delivery head");
          }
          for (const frame of page.items) {
            if (frame.type !== "message" || !validPosition(frame.position)
                || BigInt(frame.position) > BigInt(page.position)) throw new Error("Invalid delivery item");
            applyFrame(state, frame, this.session.id);
          }
          if (state.checkpoint !== page.position) timing.next = timing.earliest;
          if (state.checkpoint !== after) this.update(state);
        } catch {
          // Retry with the last contiguous position successfully applied.
          if (!this.stopped && state.checkpoint !== after) this.update(state);
        }
      }));
    } finally {
      this.polling = false;
      this.schedulePoll();
    }
  }

  reconnect() {
    this.disconnect();
    clearTimeout(this.retry);
    if (this.stopped) return;
    if (Date.now() >= this.session.expires) {
      this.expire();
      return;
    }
    const ceiling = Math.min(30000, 750 * 2 ** Math.min(this.attempt++, 6));
    this.update();
    if (navigator.onLine) this.retry = setTimeout(() => this.connect(), ceiling * (0.5 + Math.random() / 2));
  }

  connect() {
    clearTimeout(this.retry);
    if (this.stopped || this.socket || !navigator.onLine) return;
    if (Date.now() >= this.session.expires) {
      this.expire();
      return;
    }
    this.update();
    const url = new URL("/api/ws", location.origin);
    url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
    const socket = new WebSocket(url);
    this.socket = socket;
    this.handshake = setTimeout(() => this.reconnect(), 15000);
    socket.onopen = () => {
      if (this.socket === socket) socket.send(JSON.stringify({ type: "auth", token: this.session.token }));
    };
    socket.onclose = () => {
      if (this.socket === socket) this.reconnect();
    };
    socket.onmessage = ({ data }) => {
      if (this.socket !== socket) return;
      try {
        const frame = JSON.parse(data);
        if (!this.authenticated && frame.type === "auth_ok") {
          this.authenticated = true;
          clearTimeout(this.handshake);
          this.subscribe();
          if (!this.subscriptions.size) this.attempt = 0;
          this.schedulePoll(0);
          this.update();
          return;
        }
        const id = frame.type === "message" ? frame.message?.conversation_id : frame.conversation_id;
        const entry = this.subscriptions.get(id);
        const state = this.session.conversations.get(id);
        if (!entry || !state) throw new Error("Unknown subscription");
        if (frame.type === "message") {
          applyFrame(state, frame, this.session.id);
          if (!entry.caughtUp) this.armReplayTimeout(entry);
        } else if (frame.type === "caught_up" && !entry.caughtUp) {
          applyFrame(state, frame, this.session.id);
          entry.caughtUp = true;
          clearTimeout(entry.timeout);
          if ([...this.subscriptions.values()].every((item) => item.caughtUp)) this.attempt = 0;
        } else {
          throw new Error("Unexpected delivery frame");
        }
        this.update(state);
      } catch {
        this.reconnect();
      }
    };
  }
}
