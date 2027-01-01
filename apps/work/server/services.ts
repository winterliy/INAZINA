import { deniedFor, modules } from "./accessRules.ts";
import { one, rows, run, pool } from "./db.ts";
import { admin, audit, notify, type Route } from "./routes1.ts";
import { bad, forbidden, notFound, int, str, oneOf, type Member } from "./http.ts";
const kinds = ["wiki", "forms", "assets", "expense", "budget", "automation", "policy"] as const;
const amount = (v: unknown) => int(v, "amount");
export async function canUse(member: Member, feature: string) {
  return !(await deniedFor(member)).has(feature);
}
function changeLog(remove: boolean) {
  return admin(async ({ params, body, member }) => {
    const id = int(params[0], "id");
    const action = remove
      ? null
      : str(typeof body.action === "string" ? body.action.trim() : body.action, 60, "action");
    const target = remove
      ? null
      : str(typeof body.target === "string" ? body.target.trim() : body.target, 120, "target", true);
    const conn = await pool.getConnection();
    try {
      await conn.beginTransaction();
      const [result] = await conn.execute<import("mysql2").ResultSetHeader>(
        "INSERT INTO audit_log_changes(log_id,editor_id,operation,previous_entry) SELECT id,?,?,JSON_OBJECT('member_id',member_id,'at',at,'action',action,'target',target) FROM audit_log WHERE id=? FOR UPDATE",
        [member.id, remove ? "delete" : "update", id],
      );
      if (!result.affectedRows) throw notFound();
      if (remove) await conn.execute("DELETE FROM audit_log WHERE id=?", [id]);
      else await conn.execute("UPDATE audit_log SET action=?,target=? WHERE id=?", [action, target, id]);
      await conn.commit();
      return { ok: true };
    } catch (error) {
      await conn.rollback();
      throw error;
    } finally {
      conn.release();
    }
  });
}

export const services: Route[] = [
  ["POST", /^\/admin\/logs\/(\d+)$/, changeLog(false)],
  ["DELETE", /^\/admin\/logs\/(\d+)$/, changeLog(true)],
  [
    "GET",
    /^\/items\/(\w+)$/,
    async ({ member, params }) => {
      const kind = oneOf(params[0], kinds, "kind");
      if (["policy", "automation"].includes(kind) && member.role !== "admin") throw forbidden();
      if (!(await canUse(member, kind))) throw forbidden();
      const items = await rows(
        "SELECT i.*,m.display_name author FROM workspace_items i JOIN members m ON m.id=i.owner WHERE i.kind=? AND (? OR i.owner=? OR i.kind NOT IN ('expense','budget')) ORDER BY i.id DESC",
        [kind, Number(member.role === "admin"), member.id],
      );
      if (kind === "forms") {
        for (const i of items) {
          const all = i.owner === member.id || member.role === "admin";
          i.answers = await rows(
            "SELECT a.answer,m.display_name,a.member_id FROM form_answers a JOIN members m ON m.id=a.member_id WHERE a.form_id=? AND (? OR a.member_id=?)",
            [i.id, Number(all), member.id],
          );
          if (i.data.mode === "vote")
            i.tally = await rows("SELECT answer,COUNT(*) n FROM form_answers WHERE form_id=? GROUP BY answer", [
              i.id,
            ]);
        }
      }
      if (kind === "budget")
        for (const i of items)
          i.used = (
            await one(
              "SELECT COALESCE(SUM(CAST(data->>'$.amount' AS UNSIGNED)),0) total FROM workspace_items WHERE kind='expense' AND state='approved' AND data->>'$.department'=?",
              [String(i.data.department)],
            )
          ).total;
      return items;
    },
  ],
  [
    "POST",
    /^\/items\/(\w+)$/,
    async ({ member, params, body }) => {
      const kind = oneOf(params[0], kinds, "kind"),
        title = str(body.title?.trim(), 200, "title")!;
      if (
        !(await canUse(member, kind)) ||
        (["assets", "policy", "budget", "automation"].includes(kind) && member.role !== "admin")
      )
        throw forbidden();
      const data: any = { text: str(body.text, 50000, "text", true) ?? "" };
      if (kind === "forms") {
        data.mode = oneOf(body.mode, ["vote", "survey", "request"], "mode");
        data.options = data.text
          .split("\n")
          .map((v: string) => v.trim())
          .filter(Boolean);
        if (data.mode === "vote" && data.options.length < 2) throw bad("options_required");
      }
      if (kind === "budget" || kind === "expense") {
        data.department = int(body.department, "department");
        data.amount = amount(body.amount);
        if (!(await one("SELECT 1 FROM departments WHERE id=?", [data.department])))
          throw bad("department_invalid");
        if (
          kind === "budget" &&
          (await one("SELECT 1 FROM workspace_items WHERE kind='budget' AND data->>'$.department'=?", [
            String(data.department),
          ]))
        )
          throw bad("budget_exists");
        if (
          member.role !== "admin" &&
          !(await one("SELECT 1 FROM department_members WHERE department_id=? AND member_id=?", [
            data.department,
            member.id,
          ]))
        )
          throw forbidden();
        if (body.file) {
          data.file = int(body.file, "file");
          if (
            !(await one("SELECT 1 FROM drive_nodes WHERE id=? AND owner_id=? AND kind='file'", [
              data.file,
              member.id,
            ]))
          )
            throw forbidden();
        }
      }
      if (kind === "policy" && !modules.includes(title)) throw bad("feature_invalid");
      if (
        kind === "policy" &&
        body.grade &&
        !(await one("SELECT 1 FROM workspace_grades WHERE name=?", [body.grade]))
      )
        throw bad("grade_invalid");
      if (kind === "policy")
        Object.assign(data, { role: body.role, job: body.job, grade: body.grade, department: body.department });
      if (kind === "automation") {
        data.trigger = oneOf(body.trigger, ["mail", "task", "event", "approval", "join"], "trigger");
        data.action = oneOf(body.action, ["reminder", "task"], "action");
        data.contains = str(body.contains, 100, "contains", true) ?? "";
      }
      const r = await run("INSERT INTO workspace_items(kind,owner,title,data) VALUES(?,?,?,?)", [
        kind,
        member.id,
        title,
        JSON.stringify(data),
      ]);
      await audit(member.id, kind + ".create", String(r.insertId));
      return { id: r.insertId };
    },
  ],
  [
    "POST",
    /^\/items\/(\d+)\/action$/,
    async ({ member, params, body }) => {
      const id = int(params[0], "id"),
        item = await one("SELECT * FROM workspace_items WHERE id=?", [id]);
      if (!item) throw notFound();
      const manager = member.role === "admin",
        own = item.owner === member.id;
      if (!(await canUse(member, item.kind))) throw forbidden();
      if (item.kind === "forms" && body.action === "answer") {
        const answer = str(body.answer, 4000, "answer")!;
        if (item.state !== "open" || (item.data.mode === "vote" && !item.data.options.includes(answer)))
          throw bad("answer_invalid");
        await run("INSERT INTO form_answers VALUES(?,?,?) ON DUPLICATE KEY UPDATE answer=VALUES(answer)", [
          id,
          member.id,
          answer,
        ]);
      } else if (item.kind === "forms" && (manager || own)) {
        await run("UPDATE workspace_items SET state=IF(state='open','closed','open') WHERE id=?", [id]);
      } else if (item.kind === "wiki" && (manager || own)) {
        await run("UPDATE workspace_items SET data=? WHERE id=?", [
          JSON.stringify({ text: str(body.text, 50000, "text") }),
          id,
        ]);
      } else if (item.kind === "assets") {
        const borrow = body.action === "borrow";
        if (!borrow && !manager && item.data.borrower !== member.id) throw forbidden();
        const info = borrow
          ? { text: item.data.text, borrower: member.id, name: member.name, since: new Date().toISOString() }
          : { text: item.data.text };
        const r = await run(
          "UPDATE workspace_items SET state=?,data=? WHERE id=? AND state=? AND (? OR data->>'$.borrower'=?)",
          [
            borrow ? "lent" : "open",
            JSON.stringify(info),
            id,
            borrow ? "open" : "lent",
            Number(borrow || manager),
            String(member.id),
          ],
        );
        if (!r.affectedRows) throw bad("resource_busy");
      } else if (item.kind === "expense" && manager && !own) {
        const state = oneOf(body.action, ["approved", "rejected"], "action");
        if (
          !(await run("UPDATE workspace_items SET state=? WHERE id=? AND state='open'", [state, id])).affectedRows
        )
          throw bad("not_pending");
        await notify(
          [item.owner],
          "expense",
          id,
          item.title + (state === "approved" ? " 경비 승인" : " 경비 반려"),
        );
      } else throw forbidden();
      await audit(member.id, item.kind + "." + body.action, String(id));
      return { ok: true };
    },
  ],
  [
    "DELETE",
    /^\/items\/(\d+)$/,
    async ({ member, params }) => {
      const id = int(params[0], "id");
      if (
        !(
          await run(
            "DELETE FROM workspace_items WHERE id=? AND (owner=? OR ?) AND state NOT IN ('lent','approved')",
            [id, member.id, Number(member.role === "admin")],
          )
        ).affectedRows
      )
        throw forbidden();
      await audit(member.id, "item.delete", String(id));
      return { ok: true };
    },
  ],
  [
    "GET",
    /^\/admin\/logs$/,
    admin(async () => ({
      logs: await rows(
        "SELECT a.*,m.display_name FROM audit_log a LEFT JOIN members m ON m.id=a.member_id ORDER BY a.id DESC LIMIT 200",
      ),
      sessions: await rows(
        "SELECT m.display_name,s.created_at,s.last_seen,s.expires_at FROM sessions s JOIN members m ON m.id=s.member_id WHERE s.expires_at>NOW() ORDER BY s.last_seen DESC LIMIT 100",
      ),
    })),
  ],
  [
    "GET",
    /^\/profiles$/,
    async ({ member }) =>
      rows(
        "SELECT m.id,m.display_name,m.phone,m.job_title,m.status,m.role,p.grade,p.employee_no,p.avatar,IF(m.id=?,p.seal,NULL) seal FROM members m LEFT JOIN workspace_profiles p ON p.member_id=m.id WHERE m.status<>'retired'",
        [member.id],
      ),
  ],
  [
    "POST",
    /^\/profiles\/(\d+)$/,
    async ({ member, params, body }) => {
      const id = int(params[0], "id");
      if (member.id !== id && member.role !== "admin") throw forbidden();
      await run("INSERT IGNORE INTO workspace_profiles(member_id) VALUES(?)", [id]);
      if (member.role === "admin") {
        if (body.grade && !(await one("SELECT 1 FROM workspace_grades WHERE name=?", [body.grade])))
          throw bad("grade_invalid");
        await run("UPDATE workspace_profiles SET grade=?,employee_no=? WHERE member_id=?", [
          str(body.grade, 60, "grade", true),
          str(body.employee_no, 40, "employee_no", true),
          id,
        ]);
        await run("UPDATE members SET status=?,job_title=? WHERE id=? AND status<>'retired'", [
          oneOf(body.status, ["active", "leave"], "status"),
          str(body.job_title, 80, "job", true),
          id,
        ]);
      }
      if (member.id === id) {
        const image = str(body.avatar, 250000, "avatar", true);
        if (image && !/^data:image\/(png|jpeg|webp);base64,[A-Za-z0-9+/=]+$/.test(image))
          throw bad("avatar_invalid");
        await run("UPDATE workspace_profiles SET avatar=?,seal=? WHERE member_id=?", [
          image,
          str(body.seal, 80, "seal", true),
          id,
        ]);
      }
      await audit(member.id, "profile.update", String(id));
      return { ok: true };
    },
  ],
  [
    "GET",
    /^\/line$/,
    async ({ member }) => {
      const deps = await rows("SELECT * FROM departments"),
        heads = await rows("SELECT * FROM department_members WHERE is_head=1 OR member_id=?", [member.id]);
      const line = new Set<number>();
      for (const d of heads.filter((d) => d.member_id === member.id)) {
        let id = d.department_id;
        const seen = new Set<number>();
        while (id && !seen.has(id)) {
          seen.add(id);
          for (const h of heads)
            if (h.department_id === id && h.is_head && h.member_id !== member.id) line.add(h.member_id);
          id = deps.find((x) => x.id === id)?.parent_id;
        }
      }
      return [...line];
    },
  ],
  [
    "GET",
    /^\/agenda$/,
    async ({ member }) => ({
      tasks: await rows(
        "SELECT t.*,p.name project FROM tasks t JOIN projects p ON p.id=t.project_id WHERE t.assignee_id=? AND t.status<>'done' ORDER BY t.due_date IS NULL,t.due_date LIMIT 200",
        [member.id],
      ),
      leave: await rows(
        "SELECT * FROM leave_requests WHERE member_id=? AND status='approved' ORDER BY starts_on DESC",
        [member.id],
      ),
    }),
  ],
];

export async function personalTask(actor: number, title: string, text: string) {
  const c = await pool.getConnection();
  try {
    await c.beginTransaction();
    await c.query("SELECT id FROM members WHERE id=? FOR UPDATE", [actor]);
    let [[p]]: any = await c.query(
      "SELECT id FROM projects WHERE owner_id=? AND name='내 개인 업무' AND NOT EXISTS(SELECT 1 FROM project_members WHERE project_id=projects.id AND member_id<>?) LIMIT 1",
      [actor, actor],
    );
    if (!p) {
      const [r]: any = await c.query("INSERT INTO projects(owner_id,name) VALUES(?,'내 개인 업무')", [actor]);
      p = { id: r.insertId };
      await c.query("INSERT INTO project_members VALUES(?,?)", [p.id, actor]);
    }
    await c.query(
      "INSERT INTO tasks(project_id,title,description,assignee_id,due_date) VALUES(?,?,?,?,CURDATE())",
      [p.id, title.slice(0, 200), text, actor],
    );
    await c.commit();
  } catch (e) {
    await c.rollback();
    throw e;
  } finally {
    c.release();
  }
}
export async function automate(targets: number[], trigger: string, text: string) {
  const rules = await rows("SELECT * FROM workspace_items WHERE kind='automation' AND data->>'$.trigger'=?", [
    trigger,
  ]);
  for (const r of rules)
    if (text.includes(r.data.contains))
      for (const id of targets) {
        if (r.data.action === "task") await personalTask(id, r.title, r.data.text);
        else
          await run("INSERT INTO notifications(member_id,kind,text) VALUES(?,'rule',?)", [
            id,
            (r.title + " " + r.data.text).slice(0, 300),
          ]);
      }
}
