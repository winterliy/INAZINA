// Workspace accounts and invite-only registration.
import { createHash, randomBytes } from "node:crypto";
import { unlinkSync } from "node:fs";
import { join } from "node:path";
import { checkLoginId, checkPassword, clientIp, createSession, currentTokenHash, dummyHash, endAllSessions, endSession, hashPassword, limit, loginCookie, clearCookie, verifyPassword } from "./auth.ts";
import { one, pool, rows, run } from "./db.ts";
import { bad, HttpError, int, str, type Handler, type Member } from "./http.ts";
import { audit } from "./routes1.ts";
import type { IncomingMessage } from "node:http";

const hash = (code: string) => createHash("sha256").update(code).digest("hex");
const filesDir = process.env.WORK_FILES_DIR ?? join(import.meta.dirname, "../../../database/work-files");
const newRef = () => `m-${randomBytes(8).toString("hex")}`;
const MAX_FAILS = 5;

type OpenCtx = { request: IncomingMessage; ip: string; body: any };
type Cookied = { __cookie: string };
export const openRoutes: [string, RegExp, (ctx: OpenCtx) => Promise<unknown>][] = [
  ["POST", /^\/auth\/login$/, async ({ request, ip, body }) => {
    limit(`login:${ip}`, 20, 10 * 60_000);
    const id = typeof body.id === "string" ? body.id.trim().toLowerCase() : "", password = typeof body.password === "string" ? body.password.slice(0, 200) : "";
    const fail = () => new HttpError(401, "invalid_credentials");
    const row = id ? await one<{ id: number; password_hash: string; status: string; locked: number; failed_logins: number }>("SELECT id,password_hash,status,(locked_until>NOW()) locked,failed_logins FROM members WHERE login_id=?", [id]) : undefined;
    if (!row) {
      await verifyPassword(password, dummyHash);
      throw fail();
    }
    if (row.locked) { await verifyPassword(password, dummyHash); throw new HttpError(429, "account_locked"); }
    if (!(await verifyPassword(password, row.password_hash)) || row.status === "retired") {
      await run("UPDATE members SET failed_logins=failed_logins+1, locked_until=IF(failed_logins+1>=?, DATE_ADD(NOW(), INTERVAL 15 MINUTE), locked_until) WHERE id=?", [MAX_FAILS, row.id]);
      throw fail();
    }
    await run("UPDATE members SET failed_logins=0, locked_until=NULL WHERE id=?", [row.id]);
    await audit(row.id,"login");
    return { ok: true, __cookie: loginCookie(request, await createSession(row.id)) };
  }],
  // join with an invite code: the account is created at once
  ["POST", /^\/auth\/signup$/, async ({ request, ip, body }) => {
    limit(`signup:${ip}`, 10, 60 * 60_000);
    const id = checkLoginId(body.id), password = checkPassword(body.password, id), name = str(body.name, 80, "name")!.trim();
    const code = str(body.code, 100, "code")!.trim();
    const passwordHash = await hashPassword(password);
    const conn = await pool.getConnection();
    let memberId = 0;
    try {
      await conn.beginTransaction();
      const [found]: any = await conn.query("SELECT id FROM invites WHERE code_hash=? AND used_at IS NULL AND expires_at>NOW() FOR UPDATE", [hash(code)]);
      if (!found[0]) { await conn.rollback(); await new Promise((r) => setTimeout(r, 800)); throw new HttpError(400, "invite_invalid"); }
      const [taken]: any = await conn.query("SELECT 1 FROM members WHERE login_id=?", [id]);
      if (taken.length) { await conn.rollback(); throw new HttpError(409, "id_taken"); }
      await conn.query("UPDATE invites SET used_by_ref=?, used_at=NOW() WHERE id=?", [id, found[0].id]);
      const [created]: any = await conn.query("INSERT INTO members (user_ref,display_name,login_id,password_hash) VALUES (?,?,?,?)", [newRef(), name, id, passwordHash]);
      memberId = created.insertId;
      await conn.commit();
    } catch (error) { await conn.rollback().catch(() => {}); throw error; } finally { conn.release(); }
    const {personalTask,automate}=await import("./services.ts");
    await personalTask(memberId,"워크스페이스 시작하기","프로필을 등록하고 위키의 필수 문서를 읽어 주세요.");
    await run("INSERT INTO notifications(member_id,kind,ref_id,text) SELECT ?, 'wiki',id,LEFT(CONCAT('필수 문서 · ',title),300) FROM workspace_items WHERE kind='wiki' AND title LIKE '[필수]%'",[memberId]);
    await automate([memberId],"join",name);
    return { ok: true, __cookie: loginCookie(request, await createSession(memberId)) };
  }],
];

// for signed-in members; these may also be used while a new password is required
export const sessionRoutes: [string, RegExp, (ctx: { request: IncomingMessage; member: Member; body: any }) => Promise<unknown>][] = [
  ["POST", /^\/auth\/logout$/, async ({ request }) => { await endSession(request); return { ok: true, __cookie: clearCookie(request) }; }],
  ["POST", /^\/auth\/password$/, async ({ request, member, body }) => {
    const row = await one<{ login_id: string; password_hash: string }>("SELECT login_id,password_hash FROM members WHERE id=?", [member.id]);
    if (!row || !(await verifyPassword(String(body.current ?? ""), row.password_hash))) throw new HttpError(403, "wrong_password");
    const next = checkPassword(body.next, row.login_id);
    if (next === body.current) throw bad("password_same");
    await run("UPDATE members SET password_hash=?, must_change_password=0 WHERE id=?", [await hashPassword(next), member.id]);
    await endAllSessions(member.id, currentTokenHash(request)); // other devices are signed out
    await audit(member.id, "password.change");
    return { ok: true };
  }],
];

// The drive's file contents are plain files outside MySQL: delete them first, then let the procedure clear the rows and anonymise the member.
export async function withdrawMember(memberId: number): Promise<void> {
  const member = await one<{ user_ref: string }>("SELECT user_ref FROM members WHERE id=? AND status<>'retired'", [memberId]);
  if (!member) throw new HttpError(409, "not_active");
  for (const { storage_key } of await rows<{ storage_key: string }>("SELECT storage_key FROM drive_nodes WHERE owner_id=? AND storage_key IS NOT NULL", [memberId])) {
    if (/^[0-9a-f]{32}$/.test(storage_key)) { try { unlinkSync(join(filesDir, storage_key)); } catch { /* already gone */ } }
  }
  await run("CALL work_withdraw(?)", [member.user_ref]);
}
const lastAdmin = async (memberId: number) => !(await one("SELECT 1 FROM members WHERE role='admin' AND status='active' AND id<>?", [memberId]));

export const selfRoutes: [string, RegExp, Handler][] = [
  ["POST", /^\/me\/withdraw$/, async ({ member, body }) => {
    const row = await one<{ password_hash: string }>("SELECT password_hash FROM members WHERE id=?", [member.id]);
    if (!(await verifyPassword(String(body.password ?? ""), row?.password_hash))) throw new HttpError(403, "wrong_password");
    if (member.role === "admin" && (await lastAdmin(member.id))) throw new HttpError(409, "last_admin");
    await withdrawMember(member.id);
    return { ok: true };
  }],
];

export const adminAccess: [string, RegExp, Handler][] = [
  ["GET", /^\/invites$/, async () => rows("SELECT i.id,i.note,i.created_at,i.expires_at,i.expires_at<=NOW() expired,i.used_at,i.used_by_ref,x.display_name created_by FROM invites i JOIN members x ON x.id=i.created_by WHERE i.created_at>DATE_SUB(NOW(), INTERVAL 30 DAY) ORDER BY i.id DESC LIMIT 50")],
  // the code is shown once and only its hash is stored; it works once and expires (1-14 days, default 7)
  ["POST", /^\/invites$/, async ({ member, body }) => {
    const days = Math.min(14, Math.max(1, Number(body.days ?? 7) | 0));
    const code = randomBytes(12).toString("base64url");
    const r = await run("INSERT INTO invites (code_hash,created_by,note,expires_at) VALUES (?,?,?,DATE_ADD(NOW(), INTERVAL ? DAY))", [hash(code), member.id, str(body.note, 120, "note", true), days]);
    await audit(member.id, "invite.create", String(r.insertId));
    return { id: r.insertId, code, days };
  }],
  ["DELETE", /^\/invites\/(\d+)$/, async ({ params, member }) => {
    const id = int(params[0], "id");
    const conn = await pool.getConnection();
    try {
      await conn.beginTransaction();
      const [result] = await conn.execute<import("mysql2").ResultSetHeader>("DELETE FROM invites WHERE id=?", [id]);
      if (!result.affectedRows) throw new HttpError(404, "not_found");
      // Preserve the same change history as a deletion from the audit console.
      const [logs] = await conn.execute<import("mysql2").RowDataPacket[]>(
        "SELECT id FROM audit_log WHERE action='invite.create' AND target=? FOR UPDATE", [String(id)],
      );
      for (const log of logs) {
        await conn.execute(
          "INSERT INTO audit_log_changes(log_id,editor_id,operation,previous_entry) SELECT id,?,'delete',JSON_OBJECT('member_id',member_id,'at',at,'action',action,'target',target) FROM audit_log WHERE id=?",
          [member.id, log.id],
        );
        await conn.execute("DELETE FROM audit_log WHERE id=?", [log.id]);
      }
      await conn.commit();
      return { ok: true };
    } catch (error) {
      await conn.rollback();
      throw error;
    } finally {
      conn.release();
    }
  }],
  // forgot password: a temporary one is shown once and must be changed at the next sign-in; all the person's sessions end
  ["POST", /^\/members\/(\d+)\/reset-password$/, async ({ member, params }) => {
    const id = int(params[0], "id");
    if (id === member.id) throw new HttpError(403, "forbidden"); // change your own from the profile
    const target = await one("SELECT 1 FROM members WHERE id=? AND status<>'retired' AND login_id IS NOT NULL", [id]);
    if (!target) throw new HttpError(404, "not_found");
    const temporary = randomBytes(9).toString("base64url");
    await run("UPDATE members SET password_hash=?, must_change_password=1, failed_logins=0, locked_until=NULL WHERE id=?", [await hashPassword(temporary), id]);
    await endAllSessions(id);
    await audit(member.id, "password.reset", String(id));
    return { temporaryPassword: temporary };
  }],
  ["POST", /^\/members\/(\d+)\/withdraw$/, async ({ member, params }) => {
    const id = int(params[0], "id");
    if (id === member.id) throw new HttpError(403, "forbidden"); // use "탈퇴" in your own profile
    await withdrawMember(id);
    await audit(member.id, "member.withdraw", String(id));
    return { ok: true };
  }],
];
