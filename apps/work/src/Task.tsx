import { useEffect, useState } from "react";
import { api, post, get } from "./api.ts";
import { Drawer, Upload, Download, Pick } from "./Tools.tsx";
import { Attempt, Field, useLoad } from "./ui.tsx";
export function Convert({ title, text }: { title: string; text: string }) {
  const [open, show] = useState(false);
  const [pid, select] = useState("");
  const [name, set] = useState(title.slice(0, 200));
  const list = useLoad<any[]>(() => (open ? get("/projects") : Promise.resolve([])), [open]);
  return (
    <>
      <button className="ghost" onClick={() => show(true)}>
        업무로 전환
      </button>
      {open && (
        <Drawer close={() => show(false)}>
          <h3>업무로 전환</h3>
          <Pick
            label="공유할 프로젝트"
            value={pid}
            set={select}
            items={[["", "선택"], ...(list.data ?? []).map((p) => [p.id, p.name])]}
          />
          <Field label="업무 제목">
            <input value={name} onChange={(e) => set(e.target.value)} />
          </Field>
          <p className="muted">아래 내용이 프로젝트 참여자에게 공개됩니다.</p>
          <p className="prose">{text.slice(0, 8000)}</p>
          <Attempt
            disabled={!pid}
            action={async () => {
              const r = await post("/projects/" + pid + "/tasks", {
                title: name,
                description: text.slice(0, 8000),
              });
              show(false);
              location.hash = "projects/" + pid + "/" + r.id;
            }}
          >
            만들기
          </Attempt>
        </Drawer>
      )}
    </>
  );
}
export function Task({
  task: t,
  project: p,
  close,
  reload,
}: {
  task: any;
  project: any;
  close: () => void;
  reload: () => void;
}) {
  const [d, set] = useState<any>(t.details ?? {}),
    [comment, type] = useState(""),
    [item, add] = useState("");
  const [f, update] = useState({
    title: t.title,
    description: t.description ?? "",
    assigneeId: t.assignee_id ?? "",
    dueDate: t.due_date ?? "",
    status: t.status,
  });
  const checks = d.checks ?? [];
  const options = [["", "없음"], ...p.tasks.filter((x: any) => x.id !== t.id).map((x: any) => [x.id, x.title])];
  const pick = (label: string, key: string, items: any[][]) => (
    <Pick label={label} items={items} value={d[key]} set={(v) => set({ ...d, [key]: v })} />
  );
  return (
    <Drawer close={close}>
      <h2>업무 상세</h2>
      <Field label="제목">
        <input value={f.title} onChange={(e) => update({ ...f, title: e.target.value })} />
      </Field>
      <Field label="설명">
        <textarea value={f.description} onChange={(e) => update({ ...f, description: e.target.value })} />
      </Field>
      <div className="dates">
        <Pick
          label="담당자"
          value={f.assigneeId}
          set={(v) => update({ ...f, assigneeId: v })}
          items={[["", "미지정"], ...p.members.map((m: any) => [m.id, m.display_name])]}
        />
        {pick("우선순위", "priority", [
          ["", "보통"],
          ["높음", "높음"],
          ["긴급", "긴급"],
          ["낮음", "낮음"],
        ])}
        <Field label="시작">
          <input type="date" value={d.start ?? ""} onChange={(e) => set({ ...d, start: e.target.value })} />
        </Field>
        <Field label="기한">
          <input type="date" value={f.dueDate} onChange={(e) => update({ ...f, dueDate: e.target.value })} />
        </Field>
        {pick("상위 업무", "parent", options)}
        {pick("선행 업무", "before", options)}
        {pick("완료 후 반복", "repeat", [
          ["", "없음"],
          ["1", "매일"],
          ["7", "매주"],
          ["14", "격주"],
          ["30", "30일마다"],
        ])}
      </div>
      <h3>체크리스트</h3>
      {checks.map((x: any, i: number) => (
        <div key={i} className="row">
          <label>
            <input
              type="checkbox"
              checked={x.done}
              onChange={() =>
                set({ ...d, checks: checks.map((v: any, j: number) => (j === i ? { ...v, done: !x.done } : v)) })
              }
            />
            {x.text}
          </label>
          <button
            className="ghost"
            onClick={() => set({ ...d, checks: checks.filter((_: any, j: number) => i !== j) })}
          >
            제외
          </button>
        </div>
      ))}
      <div className="row">
        <input placeholder="새 항목" value={item} onChange={(e) => add(e.target.value)} />
        <button
          disabled={!item.trim()}
          onClick={() => {
            set({ ...d, checks: [...checks, { text: item, done: false }] });
            add("");
          }}
        >
          추가
        </button>
      </div>
      <Upload set={(file) => set({ ...d, file })} />
      <Download file={d.file} />
      <Attempt
        action={async () => {
          await api("PATCH", "/tasks/" + t.id, { ...f, details: d });
          reload();
          close();
        }}
      >
        업무 저장
      </Attempt>
      <h3>하위 업무</h3>
      {p.tasks
        .filter((x: any) => Number(x.details?.parent) === t.id)
        .map((x: any) => (
          <p key={x.id}>{x.title}</p>
        ))}
      <h3>댓글</h3>
      {p.comments
        ?.filter((x: any) => x.task_id === t.id)
        .map((x: any) => (
          <p key={x.id}>
            <b>{x.author}</b> {x.body}
          </p>
        ))}
      <div className="row">
        <input value={comment} onChange={(e) => type(e.target.value)} />
        <Attempt
          action={async () => {
            await post("/tasks/" + t.id + "/comments", { body: comment });
            type("");
            reload();
          }}
        >
          등록
        </Attempt>
      </div>
    </Drawer>
  );
}
export function Timeline({ tasks, select }: { tasks: any[]; select: (id: number) => void }) {
  const dated = tasks.filter((t) => t.due_date);
  const day = (x: string) => Date.parse(x) / 86400000;
  const from = Math.min(...dated.map((t) => Math.min(day(t.details?.start || t.due_date), day(t.due_date)))),
    to = Math.max(...dated.map((t) => day(t.due_date)));
  const pct = (n: number) => (100 * n) / (to - from + 1) + "%";
  return (
    <details className="card">
      <summary>간트 차트 · 기한이 있는 업무 {dated.length}건</summary>
      {dated.map((t) => {
        const end = day(t.due_date),
          start = Math.min(end, day(t.details?.start || t.due_date));
        return (
          <button className="result" key={t.id} onClick={() => select(t.id)}>
            {t.title}{" "}
            <small>
              {t.details?.start} → {t.due_date}
            </small>
            <span className="bar" style={{ marginLeft: pct(start - from), width: pct(end - start + 1) }} />
          </button>
        );
      })}
    </details>
  );
}
export function Agenda({ month }: { month?: string }) {
  const { data, reload } = useLoad<any>(() => get("/agenda"));
  useEffect(() => {
    window.addEventListener("workspace-update", reload);
    return () => window.removeEventListener("workspace-update", reload);
  }, [reload]);
  const today = new Date().toLocaleDateString("sv-SE");
  const due =
    data?.tasks.filter((t: any) =>
      month
        ? t.due_date?.startsWith(month)
        : t.due_date && Date.parse(t.due_date) <= Date.parse(today) + 3 * 86400000,
    ) ?? [];
  const leave =
    data?.leave.filter((l: any) =>
      month ? l.starts_on.slice(0, 7) <= month && l.ends_on.slice(0, 7) >= month : l.ends_on >= today,
    ) ?? [];
  return (
    <div className="card">
      <h3>{month ? "내 일정 · 업무와 휴가" : "오늘과 다가오는 마감"}</h3>
      {!due.length && !leave.length && <small>예정된 {month ? "업무나 휴가" : "3일 이내 마감"}가 없습니다.</small>}
      {due.map((t: any) => (
        <a className="result" key={t.id} href={"#projects/" + t.project_id + "/" + t.id}>
          <b>
            {t.due_date < today ? "지연 " : t.due_date === today ? "오늘 " : ""}
            {t.due_date}
          </b>{" "}
          · {t.title}
        </a>
      ))}
      {leave.map((l: any) => (
        <p key={l.id}>
          휴가 · {l.starts_on} ~ {l.ends_on}
        </p>
      ))}
    </div>
  );
}
