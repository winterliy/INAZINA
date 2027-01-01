import { deniedFor } from "./accessRules.ts";
import * as webpush from "web-push";
import { createHash } from "node:crypto";
import { rows, run, one, pool } from "./db.ts";
import { int, bad, forbidden, str, dateTime } from "./http.ts";
import { routes1, type Route } from "./routes1.ts";
import * as Y from "yjs";

async function keys() {
  const row = await one("SELECT keys_json FROM workspace_keys WHERE id=1");
  if (row) return row.keys_json;
  await run("INSERT IGNORE INTO workspace_keys VALUES(1,?)", [JSON.stringify(webpush.generateVAPIDKeys())]);
  return (await one("SELECT keys_json FROM workspace_keys WHERE id=1")).keys_json;
}
export async function push(targets: number[]) {
  if (!targets.length) return;
  const subs = await rows("SELECT * FROM workspace_push WHERE member_id IN (?)", [targets]);
  if (!subs.length) return;
  const vapidDetails = { ...(await keys()), subject: "https://workspace.inazina.localhost" };
  for (const s of subs)
    try {
      await webpush.sendNotification(
        s.subscription,
        JSON.stringify({ title: "INAZINA Workspace", body: "새 알림이 있습니다." }),
        { vapidDetails, TTL: 600, timeout: 6000 },
      );
    } catch (e: any) {
      if ([404, 410].includes(e.statusCode))
        await run("DELETE FROM workspace_push WHERE endpoint_hash=?", [s.endpoint_hash]);
    }
}
export async function ownedFile(file: unknown, member: number) {
  if (!file) return null;
  const id = int(file, "file");
  if (
    !(await one("SELECT 1 FROM drive_nodes WHERE id=? AND owner_id=? AND kind='file' AND trashed_at IS NULL", [
      id,
      member,
    ]))
  )
    throw forbidden();
  return id;
}
export async function schedule(actor: number, kind: string, body: any) {
  const due = dateTime(body.sendAt, "sendAt");
  const r = await run("INSERT INTO workspace_jobs(actor,kind,body,due) VALUES(?,?,?,?)", [
    actor,
    kind,
    JSON.stringify({ ...body, sendAt: undefined }),
    due,
  ]);
  return { scheduled: r.insertId };
}
let busy = false;
export async function deliver() {
  if (busy) return;
  busy = true;
  try {
    for (const job of await rows(
      "SELECT * FROM workspace_jobs WHERE state='pending' AND due<=NOW() ORDER BY due LIMIT 20",
    )) {
      if (
        !(await run("UPDATE workspace_jobs SET state='sending' WHERE id=? AND state='pending'", [job.id]))
          .affectedRows
      )
        continue;
      try {
        const member = await one("SELECT id,role,display_name name FROM members WHERE id=? AND status='active'", [
          job.actor,
        ]);
        if (!member || (await deniedFor(member)).has(job.kind)) throw forbidden();
        const path =
          job.kind === "mail" ? "/mail" : "/chat/channels/" + int(job.body.channel, "channel") + "/messages";
        const route = routes1.find(([m, re]) => m === "POST" && re.test(path))!;
        await route[2]({
          member,
          body: job.body,
          params: path.match(route[1])!.slice(1),
          ip: "localhost",
          query: new URLSearchParams(),
        });
        await run("DELETE FROM workspace_jobs WHERE id=?", [job.id]);
      } catch {
        await run("UPDATE workspace_jobs SET state='failed' WHERE id=?", [job.id]);
      }
    }
  } finally {
    busy = false;
  }
}
export const live: Route[] = [
  [
    "GET",
    /^\/jobs$/,
    ({ member }) =>
      rows("SELECT id,kind,due,state,body->>'$.subject' subject FROM workspace_jobs WHERE actor=?", [member.id]),
  ],
  [
    "DELETE",
    /^\/jobs\/(\d+)$/,
    async ({ member, params }) => {
      const r = await run("DELETE FROM workspace_jobs WHERE id=? AND actor=? AND state<>'sending'", [
        int(params[0], "id"),
        member.id,
      ]);
      if (!r.affectedRows) throw bad("not_pending");
      return { ok: true };
    },
  ],
  ["GET", /^\/push$/, async () => ({ key: (await keys()).publicKey })],
  [
    "POST",
    /^\/push$/,
    async ({ member, body }) => {
      const url = new URL(body.endpoint);
      if (
        url.protocol !== "https:" ||
        url.port ||
        !["fcm.googleapis.com", "updates.push.services.mozilla.com", "web.push.apple.com"].includes(
          url.hostname,
        ) ||
        url.username ||
        url.password
      )
        throw bad("push_provider");
      const hash = createHash("sha256").update(url.href).digest("hex");
      if (body.off)
        await run("DELETE FROM workspace_push WHERE endpoint_hash=? AND member_id=?", [hash, member.id]);
      else
        await run("REPLACE INTO workspace_push VALUES(?,?,?)", [
          hash,
          member.id,
          JSON.stringify({ endpoint: url.href, keys: body.keys }),
        ]);
      return { ok: true };
    },
  ],
  [
    "POST",
    /^\/chat\/messages\/(\d+)\/react$/,
    async ({ member, params, body }) => {
      const id = int(params[0], "id");
      if (
        !(await one(
          "SELECT 1 FROM chat_members c JOIN chat_messages m ON m.channel_id=c.channel_id WHERE c.member_id=? AND m.id=? AND m.deleted_at IS NULL",
          [member.id, id],
        ))
      )
        throw forbidden();
      if (body.emoji)
        await run("REPLACE INTO chat_reactions VALUES(?,?,?)", [id, member.id, str(body.emoji, 8, "emoji")]);
      else await run("DELETE FROM chat_reactions WHERE message_id=? AND member_id=?", [id, member.id]);
      return { ok: true };
    },
  ],
  [
    "POST",
    /^\/docs\/(\d+)\/sync$/,
    async ({ member, body, params }) => {
      const id = int(params[0], "id"),
        c = await pool.getConnection();
      try {
        await c.beginTransaction();
        const [[d]]: any = await c.query(
          "SELECT owner_id,(SELECT permission FROM doc_members WHERE member_id=? AND doc_id=docs.id) permission FROM docs WHERE id=? FOR UPDATE",
          [member.id, id],
        );
        if (!d || (d.owner_id !== member.id && (!d.permission || (body.update && d.permission !== "edit"))))
          throw forbidden();
        const [[old]]: any = await c.query("SELECT * FROM doc_sync WHERE doc_id=?", [id]);
        let revision = old?.revision ?? 0,
          payload = old?.payload ?? "";
        if (body.update && (!body.init || !old)) {
          const update = Buffer.from(str(body.update, 3000000, "update")!, "base64");
          Y.decodeUpdate(update);
          const merged = Y.mergeUpdates(payload ? [Buffer.from(payload, "base64"), update] : [update]);
          if (merged.length > 2000000) throw bad("too_large");
          payload = Buffer.from(merged).toString("base64");
          await c.query("REPLACE INTO doc_sync VALUES(?,?,?)", [id, ++revision, payload]);
        }
        await c.commit();
        return { revision, payload: body.revision === revision ? null : payload };
      } catch (e) {
        await c.rollback();
        throw e;
      } finally {
        c.release();
      }
    },
  ],
  [
    "PATCH",
    /^\/docs\/(\d+)\/location$/,
    async ({ member, params, body }) => {
      const id = int(params[0], "id"),
        parent = body.parent ? int(body.parent, "parent") : null;
      const c = await pool.getConnection();
      try {
        await c.beginTransaction();
        const [docs]: any = await c.query("SELECT id,parent_doc FROM docs WHERE owner_id=? FOR UPDATE", [
          member.id,
        ]);
        const index = new Map<number, number>(docs.map((d: any) => [d.id, d.parent_doc]));
        const seen = new Set([id]);
        for (let p = parent; p; p = index.get(p) ?? null) {
          if (!index.has(p) || seen.has(p)) throw bad("department_cycle");
          seen.add(p);
        }
        await c.query("UPDATE docs SET folder=?,parent_doc=? WHERE id=? AND owner_id=?", [
          str(body.folder, 200, "folder", true),
          parent,
          id,
          member.id,
        ]);
        await c.commit();
        return { ok: true };
      } catch (e) {
        await c.rollback();
        throw e;
      } finally {
        c.release();
      }
    },
  ],
];
