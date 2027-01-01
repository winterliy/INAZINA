import { useEffect, useState, useRef, useMemo } from "react";
import { subtree, departmentLayout, cardWidth, cardHeight, type Department } from "../hierarchy.ts";
import { api } from "./api.ts";
import { Attempt, Field } from "./ui.tsx";
import "../../shared/OwnershipGraph.css";
import "./organization.css";

type Assignment = { department_id: number; member_id: number; is_head: number };
type Person = { id: number; display_name: string; grade?: string | null };
export function OrgChart({
  departments,
  assignments,
  people,
  profile,
}: {
  departments: Department[];
  assignments: Assignment[];
  people: Person[];
  profile: (id: number) => void;
}) {
  const { ordered, points, children, width, height } = useMemo(() => departmentLayout(departments), [departments]);
  const [selected, select] = useState<number>();
  const [query, search] = useState("");
  const [collapsed, collapse] = useState(false);
  const [manual, zoomTo] = useState<number | null>(null);
  const [viewport, measure] = useState({ width: 0, height: 0 });
  const [focus, request] = useState(0);
  const scroll = useRef<HTMLDivElement>(null);
  const index = new Map(people.map((m) => [m.id, m]));
  const teams = new Map<number, Assignment[]>();
  for (const a of assignments) {
    const group = teams.get(a.department_id) ?? [];
    group.push(a);
    teams.set(a.department_id, group);
  }
  const current = departments.find((d) => d.id === selected);
  const team = teams.get(selected ?? 0) ?? [];
  const fit = Math.min(1, viewport.width / width, viewport.height / height) || 1;
  const zoom = manual === 0 ? fit : (manual ?? Math.max(0.7, fit));
  useEffect(() => {
    const el = scroll.current!;
    const update = () => measure({ width: el.clientWidth, height: el.clientHeight });
    const observer = new ResizeObserver(update);
    observer.observe(el);
    update();
    return () => observer.disconnect();
  }, []);
  useEffect(() => {
    const el = scroll.current;
    if (!el) return;
    const pos = points.get(selected ?? 0);
    const x = pos ? pos.x + cardWidth / 2 : width / 2;
    const y = pos ? pos.y + cardHeight / 2 : 0;
    el.scrollTo({
      left: x * zoom - el.clientWidth / 2,
      top: y * zoom - el.clientHeight / 2,
      behavior: focus ? "smooth" : "instant",
    });
  }, [selected, focus, zoom, viewport, points, width]);
  function choose(id: number) {
    select(id);
    request((n) => n + 1);
    if (zoom < 0.75) zoomTo(0.9);
  }
  const matches = ordered.filter((d) =>
    (d.name + " " + (teams.get(d.id) ?? []).map((m) => index.get(m.member_id)?.display_name).join(" "))
      .toLowerCase()
      .includes(query.trim().toLowerCase()),
  );
  const button = (d: Department) => (
    <button
      type="button"
      className={"ownership-tree-company" + (current === d ? " active" : "")}
      onClick={() => choose(d.id)}
      title={d.name}
    >
      {d.name}
    </button>
  );
  function branch(d: Department) {
    const group = children.get(d.id);
    return (
      <li key={d.id}>
        {group ? (
          <details className="ownership-tree-folder" open>
            <summary>{button(d)}</summary>
            <ul>{group.map(branch)}</ul>
          </details>
        ) : (
          <div className="ownership-tree-leaf-row">{button(d)}</div>
        )}
      </li>
    );
  }
  return (
    <div className="dept-view">
      <div className="ownership-toolbar">
        <button
          className="ownership-sidebar-toggle"
          onClick={() => collapse(!collapsed)}
          aria-expanded={!collapsed}
        >
          {collapsed ? "목록 열기" : "목록 접기"}
        </button>
        <span className="muted">
          부서 {departments.length}개 · 구성원 {new Set(assignments.map((a) => a.member_id)).size}명
        </span>
        <div className="ownership-zoom-controls" role="group" aria-label="조직도 확대·축소">
          <button
            aria-label="조직도 축소"
            disabled={zoom <= 0.1}
            onClick={() => zoomTo(Math.max(0.1, zoom - 0.1))}
          >
            −
          </button>
          <output>{Math.round(zoom * 100)}%</output>
          <button
            aria-label="조직도 확대"
            disabled={zoom >= 1.6}
            onClick={() => zoomTo(Math.min(1.6, zoom + 0.1))}
          >
            +
          </button>
          <button
            className="ownership-zoom-reset"
            onClick={() => {
              zoomTo(0);
              select(undefined);
            }}
          >
            전체 보기
          </button>
        </div>
      </div>
      <div className={"ownership-workspace" + (collapsed ? " sidebar-collapsed" : "")}>
        {!collapsed && (
          <aside className="ownership-sidebar">
            <label className="ownership-search">
              부서·구성원 검색
              <input
                type="search"
                value={query}
                placeholder="이름 검색"
                onChange={(e) => search(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && matches.length) choose(matches[0].id);
                }}
              />
            </label>
            <ul className="ownership-tree">
              {query.trim()
                ? matches.map((d) => <li key={d.id}>{button(d)}</li>)
                : children.get(null)?.map(branch)}
            </ul>
            {!matches.length && <small>검색 결과가 없습니다.</small>}
          </aside>
        )}
        <div className="ownership-graph-panel">
          <div
            className="ownership-diagram-scroll"
            ref={scroll}
            role="region"
            aria-label="부서 조직도"
            tabIndex={0}
          >
            <div className="ownership-diagram-zoom-layer" style={{ width: width * zoom, height: height * zoom }}>
              <div
                className="ownership-diagram-canvas"
                style={{ width, height, transform: "scale(" + zoom + ")" }}
              >
                <svg className="ownership-diagram-edges" width={width} height={height} aria-hidden="true">
                  <defs>
                    <marker id="dept-arrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto">
                      <path d="M0,0 L8,4 L0,8 z" />
                    </marker>
                  </defs>
                  {ordered.map((d) => {
                    const parent = points.get(d.parent_id ?? 0);
                    if (!parent) return null;
                    const pos = points.get(d.id)!;
                    const x = parent.x + cardWidth / 2,
                      y = parent.y + cardHeight,
                      end = pos.x + cardWidth / 2,
                      mid = (pos.y + y) / 2;
                    return (
                      <g className="ownership-edge" key={d.id}>
                        <path
                          d={`M${x} ${y} C${x} ${mid},${end} ${mid},${end} ${pos.y}`}
                          markerEnd="url(#dept-arrow)"
                        />
                      </g>
                    );
                  })}
                </svg>
                {ordered.map((d) => {
                  const point = points.get(d.id)!;
                  const members = teams.get(d.id) ?? [];
                  const leads = members
                    .filter((m) => m.is_head)
                    .map((m) => index.get(m.member_id)?.display_name)
                    .filter(Boolean)
                    .join(", ");
                  return (
                    <button
                      key={d.id}
                      data-node-id={d.id}
                      title={d.name}
                      aria-pressed={current === d}
                      className={
                        "ownership-node company" +
                        (!point.depth ? " root" : "") +
                        (current === d ? " ownership-node-focused" : "")
                      }
                      style={{ left: point.x, top: point.y, width: cardWidth, height: cardHeight }}
                      onClick={() => choose(d.id)}
                    >
                      <span className="ownership-node-kind">
                        {point.depth ? "부서" : "최상위 부서"} · {point.depth + 1}단계
                      </span>
                      <strong>{d.name}</strong>
                      <small>부서장 {leads || "미지정"}</small>
                      <small>
                        구성원 {members.length}명 · 하위 부서 {children.get(d.id)?.length ?? 0}개
                      </small>
                    </button>
                  );
                })}
              </div>
            </div>
          </div>
        </div>
      </div>
      {current && (
        <div className="dept-people">
          <h3>
            {current.name}
            <button className="ghost" onClick={() => select(undefined)}>
              닫기
            </button>
          </h3>
          <div className="row">
            {team.length === 0 ? (
              <span className="muted">배정된 구성원이 없습니다.</span>
            ) : (
              team.map((a) => {
                const m = index.get(a.member_id);
                return (
                  m && (
                    <button key={m.id} className="ghost" onClick={() => profile(m.id)}>
                      {[m.display_name, m.grade, a.is_head ? "부서장" : ""].filter(Boolean).join(" · ")}
                    </button>
                  )
                );
              })
            )}
          </div>
        </div>
      )}
    </div>
  );
}

export function MoveDepartment({ departments, reload }: { departments: Department[]; reload: () => void }) {
  const [id, setId] = useState(0);
  const [parent, setParent] = useState("");
  const [notice, setNotice] = useState("");
  const selected = departments.find((d) => d.id === id);
  const blocked = subtree(departments, id);
  const options = (items: Department[]) =>
    items.map((d) => (
      <option key={d.id} value={d.id}>
        {d.name}
      </option>
    ));
  return (
    <>
      <h3>상위 부서 변경</h3>
      <div className="row move">
        <Field label="이동할 부서">
          <select
            value={id}
            onChange={(e) => {
              const next = Number(e.target.value);
              setId(next);
              setNotice("");
              setParent(String(departments.find((d) => d.id === next)?.parent_id ?? ""));
            }}
          >
            <option value={0}>부서 선택</option>
            {options(departments)}
          </select>
        </Field>
        <Field label="상위 부서">
          <select
            disabled={!selected}
            value={parent}
            onChange={(e) => {
              setParent(e.target.value);
              setNotice("");
            }}
          >
            <option value="">최상위</option>
            {options(departments.filter((d) => !blocked.has(d.id)))}
          </select>
        </Field>
        <Attempt
          disabled={!selected || parent === String(selected.parent_id ?? "")}
          action={async () => {
            await api("PATCH", "/departments/" + id, { parentId: parent ? Number(parent) : null });
            setNotice(selected?.name + " 부서를 이동했습니다.");
            setId(0);
            setParent("");
            reload();
          }}
        >
          이동
        </Attempt>
      </div>
      <p className="muted" role="status">
        {notice || "하위 부서도 함께 이동합니다."}
      </p>
    </>
  );
}
