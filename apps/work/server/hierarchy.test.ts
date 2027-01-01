import test from "node:test";
import assert from "node:assert/strict";
import { subtree, departmentLayout, cardWidth, cardHeight } from "../hierarchy.ts";

test("moving a department excludes itself and descendants but permits siblings and ancestors", () => {
  const rows = [null, 1, 2, 3, 1, null].map((parent_id, i) => ({ id: i + 1, parent_id }));
  assert.deepEqual(subtree(rows.reverse(), 2), new Set([2, 3, 4]));
  assert.deepEqual(subtree(rows, 5), new Set([5]));
});

test("organization cards stay inside the canvas and separate asymmetric branches", () => {
  for (const parents of [[null], [null, 1, 1, 2, 2, 3, null, 7, 99]]) {
    const { points, width, height } = departmentLayout(
      parents.map((parent_id, i) => ({ id: i + 1, name: String(i), parent_id })),
    );
    assert.equal(points.size, parents.length);
    for (const a of points.values()) {
      assert.ok(a.x >= 0 && a.y >= 0 && a.x + cardWidth <= width && a.y + cardHeight <= height);
      for (const b of points.values())
        if (a !== b) assert.ok(Math.abs(a.x - b.x) >= cardWidth || Math.abs(a.y - b.y) >= cardHeight);
    }
    if (points.size > 1) assert.equal(points.get(1)!.x, (points.get(2)!.x + points.get(3)!.x) / 2);
  }
});
