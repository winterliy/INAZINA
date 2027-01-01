import { admin, type Route } from "./routes1.ts";
import { rows, pool } from "./db.ts";
import { bad, int, notFound, str } from "./http.ts";
export const gradeRoutes: Route[] = [
  [
    "GET",
    /^\/grades$/,
    () =>
      rows(
        "SELECT g.id,g.name,g.sort_order,COUNT(p.member_id) holders FROM workspace_grades g LEFT JOIN workspace_profiles p ON p.grade=g.name GROUP BY g.id ORDER BY g.sort_order,g.id",
      ),
  ],
  [
    "POST",
    /^\/grades$/,
    admin(async ({ body, member }) => {
      const name = str(body.name?.trim(), 60, "grade")!,
        order = Number(body.order);
      if (!Number.isInteger(order) || order < 0 || order > 9999) throw bad("sort_order");
      const conn = await pool.getConnection();
      try {
        await conn.beginTransaction();
        if (body.id) {
          const id = int(body.id, "grade");
          const [[old]]: any = await conn.query("SELECT name FROM workspace_grades WHERE id=? FOR UPDATE", [id]);
          if (!old) throw notFound();
          await conn.query("UPDATE workspace_grades SET name=?,sort_order=? WHERE id=?", [name, order, id]);
          await conn.query("UPDATE workspace_profiles SET grade=? WHERE grade=?", [name, old.name]);
          await conn.query(
            "UPDATE workspace_items SET data=JSON_SET(data,'$.grade',?) WHERE kind='policy' AND data->>'$.grade'=?",
            [name, old.name],
          );
        } else await conn.query("INSERT INTO workspace_grades(name,sort_order) VALUES(?,?)", [name, order]);
        await conn.query("INSERT INTO audit_log(member_id,action,target) VALUES(?,'grade.save',?)", [
          member.id,
          name,
        ]);
        await conn.commit();
        return { ok: true };
      } catch (e: any) {
        await conn.rollback();
        if (e.code === "ER_DUP_ENTRY") throw bad("grade_duplicate");
        throw e;
      } finally {
        conn.release();
      }
    }),
  ],
  [
    "DELETE",
    /^\/grades\/(\d+)$/,
    admin(async ({ params, member }) => {
      const id = int(params[0], "id"),
        conn = await pool.getConnection();
      try {
        await conn.beginTransaction();
        const [[g]]: any = await conn.query("SELECT name FROM workspace_grades WHERE id=? FOR UPDATE", [id]);
        if (!g) throw notFound();
        const [linked]: any = await conn.query(
          "SELECT 1 FROM workspace_profiles WHERE grade=? UNION SELECT 1 FROM workspace_items WHERE kind='policy' AND data->>'$.grade'=?",
          [g.name, g.name],
        );
        if (linked.length) throw bad("grade_used");
        await conn.query("DELETE FROM workspace_grades WHERE id=?", [id]);
        await conn.query("INSERT INTO audit_log(member_id,action,target) VALUES(?,'grade.delete',?)", [
          member.id,
          g.name,
        ]);
        await conn.commit();
        return { ok: true };
      } catch (e) {
        await conn.rollback();
        throw e;
      } finally {
        conn.release();
      }
    }),
  ],
];
