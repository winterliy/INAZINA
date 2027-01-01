import { useState } from "react";
import { get, post } from "./api.ts";
import { Attempt, Field, DeleteButton, Empty, Err, useLoad } from "./ui.tsx";
export type Grade = { id: number; name: string; sort_order: number; holders: number };
export const useGrades = () => useLoad<Grade[]>(() => get("/grades"));
export function Grades({ refresh }: { refresh: () => void }) {
  const list = useGrades();
  const [id, select] = useState(0),
    [name, set] = useState(""),
    [order, sort] = useState("");
  function clear() {
    select(0);
    set("");
    sort("");
  }
  function reload() {
    list.reload();
    refresh();
    clear();
  }
  return (
    <section id="grades" className="card wide">
      <h3>직급 설정</h3>
      <p className="muted">순서가 작은 직급부터 표시됩니다. 구성원 이름을 눌러 직급을 지정하세요.</p>
      <div className="row move">
        <Field label="직급명">
          <input value={name} placeholder="예: 사원" maxLength={60} onChange={(e) => set(e.target.value)} />
        </Field>
        <Field label="표시 순서">
          <input
            type="number"
            min="0"
            max="9999"
            placeholder="0"
            value={order}
            onChange={(e) => sort(e.target.value)}
          />
        </Field>
        <Attempt
          disabled={!name.trim()}
          action={async () => {
            await post("/grades", { id, name, order: Number(order) });
            reload();
          }}
        >
          {id ? "변경 저장" : "직급 추가"}
        </Attempt>
        {!!id && (
          <button className="ghost" onClick={clear}>
            취소
          </button>
        )}
      </div>
      <Err text={list.error} />
      {list.data?.length === 0 && <Empty text="등록된 직급이 없습니다." />}
      {list.data?.map((g) => (
        <div className="row msg" key={g.id}>
          <span className="badge">{g.sort_order}</span>
          <b>{g.name}</b>
          <span className="muted">{g.holders}명</span>
          <button
            className="ghost"
            onClick={() => {
              select(g.id);
              set(g.name);
              sort(String(g.sort_order));
            }}
          >
            수정
          </button>
          {!g.holders && (
            <DeleteButton path={"/grades/" + g.id} question={g.name + " 직급을 삭제할까요?"} onDeleted={reload} />
          )}
        </div>
      ))}
    </section>
  );
}
