import { rows } from "./db.ts";
import type { Member } from "./http.ts";
export const modules = [
  "projects",
  "calendar",
  "drive",
  "docs",
  "mail",
  "chat",
  "boards",
  "approvals",
  "attendance",
  "contacts",
  "wiki",
  "forms",
  "assets",
  "expense",
];
const aliases: Record<string, string> = {
  tasks: "projects",
  posts: "boards",
  leave: "attendance",
  mails: "mail",
  task: "projects",
  event: "calendar",
  doc: "docs",
  approval: "approvals",
  chat_message: "chat",
  mention: "chat",
  notice: "boards",
};
export const moduleFor = (key: string) => aliases[key] ?? key;
export async function deniedFor(member: Member) {
  if (member.role === "admin") return new Set<string>();
  const rules = await rows(
    `SELECT i.title,i.data,m.job_title,p.grade,EXISTS(SELECT 1 FROM department_members dm WHERE dm.member_id=m.id AND dm.department_id=i.data->>'$.department') in_department
 FROM workspace_items i JOIN members m ON m.id=? LEFT JOIN workspace_profiles p ON p.member_id=m.id WHERE i.kind='policy'`,
    [member.id],
  );
  const denied = new Set<string>(rules.map((x) => x.title));
  for (const { title, data: r, job_title, grade, in_department } of rules) {
    if (
      (!r.role || r.role === member.role) &&
      (!r.grade || r.grade === grade) &&
      (!r.job || r.job === job_title) &&
      (!r.department || in_department)
    )
      denied.delete(title);
  }
  return denied;
}
export function filterResult(path: string, result: any, denied: Set<string>) {
  if (path === "/me") result.denied = [...denied];
  if (path === "/home") {
    if (denied.has("projects")) result.myTasks = [];
    if (denied.has("calendar")) result.events = [];
    if (denied.has("boards")) result.notices = [];
    if (denied.has("mail")) result.unreadMail = 0;
    if (denied.has("approvals")) result.pendingApprovals = 0;
    result.notifications = result.notifications.filter((n: any) => !denied.has(moduleFor(n.kind)));
  }
  if (path === "/search" || path === "/agenda")
    for (const k of Object.keys(result)) if (denied.has(moduleFor(k))) result[k] = [];
  if (path === "/bin") return result.filter((x: any) => !denied.has(moduleFor(x.kind)));
  return result;
}
