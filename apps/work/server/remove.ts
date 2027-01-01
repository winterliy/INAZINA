import { archive } from "./bin.ts";
import type { ResultSetHeader } from "mysql2";
import { pool } from "./db.ts";
import { notFound } from "./http.ts";

// The caller includes the ownership check in the mutation itself.
export async function remove(sql: string, args: number[], kind: string, id: number, actor: number) {
  const conn = await pool.getConnection();
  try {
    await conn.beginTransaction();
    await archive(conn, kind, id, actor);
    if (kind === "department") {
      await conn.query(
        "DELETE c FROM chat_members c JOIN department_spaces s ON s.channel_id=c.channel_id WHERE s.department_id=?",
        [id],
      );
    }
    if (kind === "leave") {
      // Keep the document, but prevent a later decision on a deleted request.
      await conn.query(
        "UPDATE approvals a JOIN leave_requests l ON l.approval_id=a.id SET a.status='withdrawn', a.closed_at=NOW() WHERE l.id=? AND l.status='pending' AND a.status IN ('draft','pending')",
        [id],
      );
    }
    if (kind === "approval") {
      await conn.query("UPDATE leave_requests SET status='cancelled' WHERE approval_id=? AND status='pending'", [
        id,
      ]);
    }
    if (kind === "project") {
      // Resolve task notifications before the project deletion cascades to tasks.
      await conn.query(
        "DELETE n FROM notifications n JOIN tasks t ON t.id=n.ref_id JOIN projects p ON p.id=t.project_id WHERE n.kind='task' AND p.id=? AND p.owner_id=?",
        [id, actor],
      );
    }
    const [result] = await conn.query<ResultSetHeader>(sql, args);
    if (!result.affectedRows) throw notFound();
    if (kind === "inbox" || kind === "trash") {
      await conn.query("DELETE FROM notifications WHERE kind='mail' AND ref_id=? AND member_id=?", [id, actor]);
    } else if (kind !== "sent" && kind !== "notification") {
      await conn.query("DELETE FROM notifications WHERE kind=? AND ref_id=?", [kind, id]);
    }
    await conn.query("INSERT INTO audit_log (member_id,action,target) VALUES (?,?,?)", [
      actor,
      kind + ".delete",
      String(id),
    ]);
    await conn.commit();
    return { ok: true };
  } catch (error) {
    await conn.rollback();
    throw error;
  } finally {
    conn.release();
  }
}
