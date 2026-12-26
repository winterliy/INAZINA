import test from "node:test";
import assert from "node:assert/strict";
import { createSessions, mayReturnToAdmin, sessionSeconds } from "./session.js";

const valueOf = (header: string) => decodeURIComponent(header.slice(header.indexOf("=") + 1, header.indexOf(";")));

test("an app session is a browser-session cookie that ends twelve hours after sign-in", () => {
  let time = 1_000;
  const sessions = createSessions("secret", true, () => time);
  const header = sessions.header("adm", 3);
  assert.match(header, /^inazina_session=/);
  assert.match(header, /HttpOnly; SameSite=Lax; Path=\/; Secure$/);
  assert.doesNotMatch(header, /Max-Age|Expires/, "closing the browser drops it");
  time += sessionSeconds - 1;
  assert.deepEqual(sessions.read(valueOf(header)), { kind: "session", userId: "adm", authVersion: 3, exp: 1_000 + sessionSeconds });
  time += 1;
  assert.equal(sessions.read(valueOf(header)), undefined, "no sliding renewal: using it does not extend it");
});

test("a reissue keeps the expiry of the sign-in (login-as, return, password change)", () => {
  let time = 1_000;
  const sessions = createSessions("secret", false, () => time);
  const first = sessions.read(valueOf(sessions.header("adm", 3)))!;
  time += 40_000;
  const delegated = sessions.read(valueOf(sessions.header("nation", 3, "adm", first.exp)))!;
  const back = sessions.read(valueOf(sessions.header("adm", 3, undefined, delegated.exp)))!;
  assert.equal(delegated.exp, first.exp);
  assert.equal(back.exp, first.exp);
});

test("a tampered or foreign cookie reads as nothing", () => {
  const sessions = createSessions("secret", false);
  const value = valueOf(sessions.header("u", 1));
  const [body, signature] = value.split(".");
  const forged = Buffer.from(JSON.stringify({ kind: "session", userId: "adm", authVersion: 1, exp: 9e9 })).toString("base64url");
  for (const bad of [undefined, "", body, `${forged}.${signature}`, valueOf(createSessions("other", false).header("u", 1))]) assert.equal(sessions.read(bad), undefined, String(bad));
});

test("a revoked delegated session cannot be exchanged for the administrator's own session", () => {
  const session = { kind: "session" as const, userId: "nation", by: "adm", authVersion: 3, exp: 9e9 };
  assert.equal(mayReturnToAdmin(session, { role: "admin", authVersion: 3 }), true);
  assert.equal(mayReturnToAdmin(session, { role: "admin", authVersion: 4 }), false, "password changed or logged out since");
  assert.equal(mayReturnToAdmin(session, { role: "user", authVersion: 3 }), false, "no longer an administrator");
  assert.equal(mayReturnToAdmin(session, undefined), false);
  assert.equal(mayReturnToAdmin({ ...session, by: undefined }, { role: "admin", authVersion: 3 }), false);
});
