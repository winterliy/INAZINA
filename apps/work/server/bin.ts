import { deniedFor, moduleFor } from "./accessRules.ts";
import type { PoolConnection } from "mysql2/promise";
import { pool, rows, run } from "./db.ts";
import { int, notFound, HttpError } from "./http.ts";
import type { Route } from "./routes1.ts";

const specs: Record<string, [string, string, string, ...[string, string][]]> = {
  project: [
    "projects",
    "owner_id",
    "name",
    ["project_members", "project_id=?"],
    ["tasks", "project_id=?"],
    ["task_comments", "task_id IN (SELECT id FROM tasks WHERE project_id=?)"],
  ],
  task: ["tasks", "assignee_id", "title", ["task_comments", "task_id=?"]],
  doc: [
    "docs",
    "owner_id",
    "title",
    ["doc_versions", "doc_id=?"],
    ["doc_members", "doc_id=?"],
    ["doc_comments", "doc_id=?"],
    ["doc_sync", "doc_id=?"],
  ],
  notice: ["board_posts", "author_id", "title", ["board_comments", "post_id=?"], ["board_reads", "post_id=?"]],
  event: ["calendar_events", "created_by", "title", ["calendar_attendees", "event_id=?"]],
};
export async function archive(c: PoolConnection, kind: string, id: number, actor: number) {
  if (!specs[kind]) return;
  const [table, owner, title, ...children] = specs[kind];
  const [parents]: any = await c.query("SELECT * FROM ?? WHERE id=? FOR UPDATE", [table, id]);
  if (!parents.length) throw notFound();
  const root = parents[0];
  const snapshot: Record<string, any[]> = { [table]: parents };
  for (const [name, condition] of children) {
    const [data]: any = await c.query("SELECT * FROM ?? WHERE " + condition + " FOR UPDATE", [name, id]);
    snapshot[name] = data;
  }
  await c.query("INSERT INTO work_bin(actor,kind,title,snapshot) VALUES(?,?,?,?)", [
    kind === "task" ? actor : root[owner],
    kind,
    root[title],
    JSON.stringify(snapshot),
  ]);
}
export const binRoutes: Route[] = [
  [
    "GET",
    /^\/bin$/,
    ({ member }) =>
      rows("SELECT id,kind,title,removed_at FROM work_bin WHERE actor=? ORDER BY id DESC", [member.id]),
  ],
  [
    "DELETE",
    /^\/bin\/(\d+)$/,
    async ({ member, params }) => {
      await run("DELETE FROM work_bin WHERE id=? AND actor=?", [int(params[0], "id"), member.id]);
      return { ok: true };
    },
  ],
  [
    "POST",
    /^\/bin\/(\d+)\/restore$/,
    async ({ member, params }) => {
      const id = int(params[0], "id"),
        c = await pool.getConnection();
      try {
        await c.beginTransaction();
        const [[entry]]: any = await c.query("SELECT * FROM work_bin WHERE id=? AND actor=? FOR UPDATE", [
          id,
          member.id,
        ]);
        if (!entry) throw notFound();
        if ((await deniedFor(member)).has(moduleFor(entry.kind))) throw notFound();
        const [table, , , ...children] = specs[entry.kind];
        if (entry.kind === "task") {
          const [[ok]]: any = await c.query("SELECT 1 FROM project_members WHERE project_id=? AND member_id=?", [
            entry.snapshot.tasks[0].project_id,
            member.id,
          ]);
          if (!ok) throw new HttpError(409, "restore_parent");
        }
        for (const name of [table, ...children.map((x) => x[0])]) {
          for (const row of entry.snapshot[name] ?? []) {
            if (name === "tasks" && row.details) row.details = JSON.stringify(row.details);
            await c.query("INSERT INTO ?? SET ?", [name, row]);
          }
        }
        await c.query("DELETE FROM work_bin WHERE id=?", [id]);
        await c.commit();
        return { ok: true };
      } catch (e: any) {
        await c.rollback();
        if (e.code === "ER_NO_REFERENCED_ROW_2") throw new HttpError(409, "restore_parent");
        throw e;
      } finally {
        c.release();
      }
    },
  ],
  [
    "POST",
    /^\/drive\/(\d+)\/restore$/,
    async ({ member, params }) => {
      await run("UPDATE drive_nodes SET trashed_at=NULL WHERE id=? AND owner_id=?", [
        int(params[0], "id"),
        member.id,
      ]);
      return { ok: true };
    },
  ],
  [
    "POST",
    /^\/mail\/(\d+)\/restore$/,
    async ({ member, params }) => {
      await run(
        "UPDATE mail_recipients SET folder='inbox' WHERE message_id=? AND member_id=? AND deleted_at IS NULL",
        [int(params[0], "id"), member.id],
      );
      return { ok: true };
    },
  ],
];
