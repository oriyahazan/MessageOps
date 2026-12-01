import assert from "node:assert/strict";
import test from "node:test";
import { applyFrame, applyMessage, validPosition } from "../app/frontend/recovery.mjs";

const saved = { id: "server-id", sender_id: "self", client_message_id: "client-id" };
const stateAt = (checkpoint) => ({ checkpoint, messages: new Map(), outbox: new Map() });

test("REST confirmation and replay deduplicate without skipping a checkpoint", () => {
  const state = stateAt("0");
  state.outbox.set("client-id", { status: "Pending" });
  applyMessage(state, saved, "self");
  assert.equal(state.checkpoint, "0");
  assert.equal(state.outbox.size, 0);
  const frame = { type: "message", message: saved, position: "1" };
  applyFrame(state, frame, "self");
  applyFrame(state, frame, "self");
  applyFrame(state, { type: "caught_up", position: "1" }, "self");
  assert.equal(state.checkpoint, "1");
  assert.equal(state.messages.size, 1);
});

test("gaps and mismatched replay heads preserve the last applied position", () => {
  const state = stateAt("9007199254740992");
  assert.throws(() => applyFrame(state, { type: "message", message: saved, position: "9007199254740994" }, "self"));
  assert.throws(() => applyFrame(state, { type: "caught_up", position: "9007199254740993" }, "self"));
  assert.equal(state.messages.size, 0);
  assert.equal(state.checkpoint, "9007199254740992");
  applyFrame(state, { type: "message", message: saved, position: "9007199254740993" }, "self");
  assert.equal(state.checkpoint, "9007199254740993");
});

test("positions must be canonical signed-BIGINT-range decimal strings", () => {
  for (const invalid of [1, "01", "+1", "1\n", "-1", "9223372036854775808"]) {
    assert.equal(validPosition(invalid), false);
  }
  assert.equal(validPosition("0"), true);
  assert.equal(validPosition("9223372036854775807"), true);
});

test("a colleague's matching client ID cannot settle the current user's outbox", () => {
  const state = stateAt("0");
  state.outbox.set("client-id", { status: "Failed" });
  applyMessage(state, { ...saved, sender_id: "colleague" }, "self");
  assert.equal(state.outbox.get("client-id").status, "Failed");
});

