import { test } from "node:test";
import assert from "node:assert/strict";
import { filterResult, moduleFor } from "./accessRules.ts";
import { gradeRoutes } from "./grades.ts";
import type { Ctx } from "./http.ts";

test("restricted content stays out of home, search, calendar and bin", () => {
  const denied = new Set(["projects", "boards", "docs", "mail", "chat", "attendance"]);
  assert.equal(moduleFor("tasks"), "projects");
  const home = filterResult(
    "/home",
    {
      unreadMail: 2,
      myTasks: [1],
      notices: [1],
      notifications: [{ kind: "mention" }, { kind: "event" }, { kind: "doc" }],
    },
    denied,
  );
  assert.deepEqual(home, { unreadMail: 0, myTasks: [], notices: [], notifications: [{ kind: "event" }] });
  const search = filterResult("/search", { tasks: [1], posts: [2], mails: [3], chat: [4], members: [5] }, denied);
  assert.deepEqual(search, { tasks: [], posts: [], mails: [], chat: [], members: [5] });
  assert.deepEqual(filterResult("/agenda", { tasks: [1], leave: [1] }, denied), { tasks: [], leave: [] });
  assert.deepEqual(filterResult("/bin", [{ kind: "notice" }, { kind: "task" }, { kind: "event" }], denied), [
    { kind: "event" },
  ]);
});
test("only administrators can mutate grades", async () => {
  for (const [method, , handler] of gradeRoutes) {
    if (method === "GET") continue;
    for (const role of ["member", "guest"])
      await assert.rejects(handler({ member: { role } } as Ctx), { status: 403 });
  }
});
test("grade validation occurs before writing", async () => {
  const create = gradeRoutes.find(([m]) => m === "POST")![2];
  for (const body of [
    { name: " ", order: 0 },
    { name: "A", order: -1 },
    { name: "A", order: 0.5 },
  ]) {
    await assert.rejects(create({ member: { role: "admin" }, body } as Ctx), { status: 400 });
  }
});
