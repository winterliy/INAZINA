export type Branch = { id: number; parent_id: number | null };

// A move carries the entire subtree with it.
export function subtree(rows: Branch[], id: number) {
  const children = new Map<number, number[]>();
  for (const row of rows) {
    if (row.parent_id === null) continue;
    const group = children.get(row.parent_id) ?? [];
    group.push(row.id);
    children.set(row.parent_id, group);
  }
  const blocked = new Set([id]);
  for (const current of blocked) {
    for (const child of children.get(current) ?? []) blocked.add(child);
  }
  return blocked;
}

export type Department = Branch & { name: string };
export const cardWidth = 260,
  cardHeight = 144;
export function departmentLayout(rows: Department[]) {
  const children = new Map<number | null, Department[]>();
  const ids = new Set(rows.map((d) => d.id));
  for (const row of rows) {
    const parent = row.parent_id && ids.has(row.parent_id) ? row.parent_id : null;
    const group = children.get(parent) ?? [];
    group.push(row);
    children.set(parent, group);
  }
  const points = new Map<number, { x: number; y: number; depth: number }>();
  const ordered: Department[] = [];
  let leaves = 0,
    height = 0;
  // Give each leaf a column, then center each parent between its outermost children.
  function place(d: Department, depth: number): number {
    ordered.push(d);
    const group = children.get(d.id) ?? [];
    const columns = group.map((child) => place(child, depth + 1));
    const x = columns.length ? (columns[0] + columns[columns.length - 1]) / 2 : 20 + leaves++ * (cardWidth + 36);
    const y = 20 + depth * (cardHeight + 84);
    height = Math.max(height, y + cardHeight + 20);
    points.set(d.id, { x, y, depth });
    return x;
  }
  for (const root of children.get(null) ?? []) place(root, 0);
  return { ordered, points, children, width: Math.max(1, leaves) * (cardWidth + 36) + 4, height };
}
