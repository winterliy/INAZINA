import { WikiBody, WikiEditor } from "./Wiki.tsx";
import { useGrades } from "./Grades.tsx";
import { useState, useEffect, useRef, type ReactNode } from "react";
import { downloadFile, get, post, errorText } from "./api.ts";
import { useLoad, Attempt, Err, Field, Empty, DeleteButton, when } from "./ui.tsx";
import type { Me } from "./pages1.tsx";
export const tools = [
  ["wiki", "위키"],
  ["forms", "설문·신청"],
  ["assets", "자산 대여"],
  ["expense", "경비"],
  ["automation", "자동화"],
  ["admin", "관리 콘솔"],
  ["bin", "휴지통"],
  ["settings", "설정"],
] as const;
export const toolName = (k: string) =>
  tools.find((t) => t[0] === k)?.[1] ??
  ({ budget: "부서 예산", policy: "접근 규칙" } as Record<string, string>)[k];
export function Drawer({ close, children }: { close: () => void; children: ReactNode }) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const d = ref.current!;
    d.showModal();
    return () => d.close();
  }, []);
  return (
    <dialog
      ref={ref}
      onCancel={close}
      onClick={(e) => {
        if (e.target === ref.current) close();
      }}
    >
      <section>
        <button className="ghost close" onClick={close}>
          닫기
        </button>
        {children}
      </section>
    </dialog>
  );
}
export function Pick({
  label,
  value,
  set,
  items,
}: {
  label: string;
  value: any;
  set: (v: string) => void;
  items: any[][];
}) {
  return (
    <Field label={label}>
      <select aria-label={label} value={value ?? ""} onChange={(e) => set(e.target.value)}>
        {items.map(([v, t]) => (
          <option key={v} value={v}>
            {t}
          </option>
        ))}
      </select>
    </Field>
  );
}
export function Upload({ set }: { set: (v: number) => void }) {
  const [status, setStatus] = useState("");
  const upload = async (file: File) => {
    set(0);
    setStatus("업로드 중…");
    try {
      if (file.size > 15 * 1024 * 1024) throw Error();
      const reader = new FileReader();
      const data = await new Promise<string>((resolve, reject) => {
        reader.onload = () => resolve(String(reader.result).split(",")[1]);
        reader.onerror = reject;
        reader.readAsDataURL(file);
      });
      const r = await post("/drive/files", { name: file.name, dataBase64: data });
      set(r.id);
      setStatus(file.name);
    } catch {
      setStatus("첨부 실패 · 파일 형식과 크기를 확인하세요.");
    }
  };
  return (
    <label
      className="drop"
      onDragOver={(e) => e.preventDefault()}
      onDrop={(e) => {
        e.preventDefault();
        if (e.dataTransfer.files[0]) void upload(e.dataTransfer.files[0]);
      }}
    >
      파일 첨부 · {status || "클릭하거나 여기에 놓기"}
      <input type="file" onChange={(e) => e.target.files?.[0] && upload(e.target.files[0])} />
    </label>
  );
}
export function Download({ file }: { file: number }) {
  const [failed, setFailed] = useState(false);
  if (!file) return null;
  return <button type="button" className="ghost" onClick={() => {
    setFailed(false);
    void downloadFile(file).catch(() => setFailed(true));
  }}>{failed ? "다운로드 실패 · 다시 시도" : "첨부파일 다운로드"}</button>;
}
function Entry({ item: i, admin, uid, reload }: { item: any; admin: boolean; uid: number; reload: () => void }) {
  const d = i.data,
    k = i.kind,
    own = i.owner === uid;
  const [text, setText] = useState(
    k === "wiki" ? d.text : (i.answers?.find((a: any) => a.member_id === uid)?.answer ?? ""),
  );
  const [editing, edit] = useState(false);
  const action = (a: string, label: string) => (
    <Attempt
      className="ghost"
      action={async () => {
        await post("/items/" + i.id + "/action", { action: a, text, answer: text });
        edit(false);
        reload();
      }}
    >
      {label}
    </Attempt>
  );
  return (
    <article className="card">
      <h3>{i.title}</h3>
      <div className="muted">
        {i.author} · {when(i.created)}
      </div>
      {k === "wiki" ? (
        editing ? (
          <WikiEditor value={text} change={setText} />
        ) : (
          <WikiBody source={d.text} />
        )
      ) : (
        d.text && d.mode !== "vote" && <p className="prose">{d.text}</p>
      )}
      {k === "wiki" &&
        (admin || own) &&
        (editing ? (
          <div className="row">
            {action("edit", "저장")}
            <button
              className="ghost"
              onClick={() => {
                setText(d.text);
                edit(false);
              }}
            >
              취소
            </button>
          </div>
        ) : (
          <button
            className="ghost"
            onClick={() => {
              setText(d.text);
              edit(true);
            }}
          >
            수정
          </button>
        ))}
      {k === "forms" && (
        <>
          {i.answers?.some((a: any) => a.member_id === uid) && <p className="muted">응답을 저장했습니다.</p>}
          {i.state === "open" ? (
            <>
              {d.mode === "vote" ? (
                <Pick
                  label="투표"
                  value={text}
                  set={setText}
                  items={[["", "선택"], ...d.options.map((x: string) => [x, x])]}
                />
              ) : (
                <textarea placeholder="응답 작성" value={text} onChange={(e) => setText(e.target.value)} />
              )}
              {action("answer", "응답 저장")}
            </>
          ) : (
            <p>마감됨</p>
          )}
          {i.tally?.map((v: any) => (
            <p key={v.answer}>
              {v.answer} · {v.n}표
            </p>
          ))}
          {(own || admin) && (
            <details>
              <summary>응답 관리 · {i.answers.length}건</summary>
              {i.answers.map((a: any) => (
                <p key={a.member_id}>
                  {a.display_name} · {a.answer}
                </p>
              ))}
              {action("toggle", i.state === "open" ? "마감" : "다시 열기")}
            </details>
          )}
        </>
      )}
      {k === "assets" &&
        (i.state === "open" ? (
          action("borrow", "대여")
        ) : (
          <p>
            {d.name} · {d.since.slice(0, 10)} 대여 중 {(admin || d.borrower === uid) && action("return", "반납")}
          </p>
        ))}
      {d.amount && (
        <p>
          {Number(d.amount).toLocaleString()}원 ·{" "}
          {k === "budget"
            ? "잔여 " + (d.amount - i.used).toLocaleString() + "원"
            : i.state === "approved"
              ? "승인"
              : i.state === "rejected"
                ? "반려"
                : "승인 대기"}{" "}
          <Download file={d.file} />
        </p>
      )}
      {k === "expense" && admin && !own && i.state === "open" && (
        <div className="row">
          {action("approved", "승인")}
          {action("rejected", "반려")}
        </div>
      )}
      {k === "automation" && (
        <p>
          {d.trigger} · {d.contains || "전체"} → {d.action === "task" ? "개인 업무" : "알림"}
        </p>
      )}
      {k === "policy" && (
        <p>
          {[d.role, d.job, d.grade, d.department && "부서 #" + d.department].filter(Boolean).join(" · ") || "전체"}
        </p>
      )}
      {(admin || own) && !["lent", "approved"].includes(i.state) && (
        <DeleteButton
          path={"/items/" + i.id}
          question={i.title + " 항목과 연결된 응답을 삭제할까요?"}
          onDeleted={reload}
        />
      )}
    </article>
  );
}
function Items({ kind: k, me }: { kind: string; me: Me }) {
  const admin = me.member.role === "admin";
  const list = useLoad<any[]>(() => get("/items/" + k), [k]);
  const grades = useGrades();
  const deps = useLoad<any>(() => get("/departments"));
  const [f, update] = useState<any>({ mode: "survey", trigger: "mail", action: "task" });
  const [find, search] = useState("");
  const [open, show] = useState(false);
  const set = (key: string) => (value: any) => update((old: any) => ({ ...old, [key]: value }));
  const field = (key: string, label: string, type = "text") => (
    <Field label={label}>
      <input type={type} value={f[key] ?? ""} onChange={(e) => set(key)(e.target.value)} />
    </Field>
  );
  const pick = (key: string, label: string, items: any[][]) => (
    <Pick label={label} value={f[key]} set={set(key)} items={items} />
  );
  const departments = deps.data?.departments ?? [];
  const rows = list.data?.filter((i) => (i.title + " " + i.data.text).toLowerCase().includes(find.toLowerCase()));
  return (
    <>
      <div className="row toolbar">
        <h2>{toolName(k)}</h2>
        {(admin || !["budget", "assets", "policy", "automation"].includes(k)) && (
          <button onClick={() => show(true)}>추가</button>
        )}
      </div>
      <Err text={list.error} />
      {open && (
        <Drawer close={() => show(false)}>
          <h3>{toolName(k)} 추가</h3>
          {k === "policy"
            ? pick("title", "적용 서비스", [
                ["", "선택"],
                ["projects", "프로젝트"],
                ["docs", "문서"],
                ["mail", "메일"],
                ["chat", "메신저"],
                ["calendar", "일정"],
                ["drive", "드라이브"],
                ["boards", "게시판"],
                ["approvals", "결재"],
                ["attendance", "근태"],
                ["contacts", "연락처"],
                ...tools.slice(0, 4).map((t) => [...t]),
              ])
            : field("title", k === "wiki" ? "제목 · 필수 문서는 [필수]로 시작" : "제목")}
          {k === "forms" &&
            pick("mode", "유형", [
              ["survey", "설문"],
              ["request", "신청서"],
              ["vote", "투표"],
            ])}
          {k === "automation" && (
            <>
              {pick("trigger", "발생 조건", [
                ["mail", "새 메일"],
                ["task", "업무 배정"],
                ["event", "일정 초대"],
                ["approval", "결재 알림"],
                ["join", "신규 가입"],
              ])}
              {field("contains", "포함 문구 (선택)")}
              {pick("action", "대상자에게 실행", [
                ["task", "개인 업무 생성"],
                ["reminder", "추가 알림"],
              ])}
            </>
          )}
          {["budget", "expense", "policy"].includes(k) &&
            pick("department", "부서", [
              ["", k === "policy" ? "전체" : "선택"],
              ...departments.map((v: any) => [v.id, v.name]),
            ])}
          {k === "wiki" ? (
            <WikiEditor value={f.text ?? ""} change={set("text")} />
          ) : k === "policy" ? (
            <>
              {pick("role", "역할", [
                ["", "전체"],
                ["member", "멤버"],
                ["guest", "게스트"],
              ])}
              {pick("grade", "직급", [["", "전체"], ...(grades.data ?? []).map((g) => [g.name, g.name])])}
              {field("job", "직책")}
              <p>
                조건을 모두 만족하는 사람에게 허용합니다. 같은 서비스에 여러 규칙이 있으면 하나만 충족해도 됩니다.
              </p>
            </>
          ) : (
            <Field label={k === "forms" && f.mode === "vote" ? "선택지 · 한 줄에 하나씩" : "내용"}>
              <textarea value={f.text ?? ""} onChange={(e) => set("text")(e.target.value)} />
            </Field>
          )}
          {["expense", "budget"].includes(k) && field("amount", "금액 (원)", "number")}
          {k === "expense" && <Upload set={set("file")} />}
          <Attempt
            action={async () => {
              await post("/items/" + k, f);
              show(false);
              update({ mode: "survey", trigger: "mail", action: "task" });
              list.reload();
            }}
          >
            저장
          </Attempt>
        </Drawer>
      )}
      <input type="search" placeholder="제목·내용 검색" value={find} onChange={(e) => search(e.target.value)} />
      {!rows?.length && !list.error && <Empty text="등록된 항목이 없습니다." />}
      <div className={k === "wiki" ? "grid items wiki-items" : "grid items"}>
        {rows?.map((i) => (
          <div key={i.id}>
            {i.data.department && (
              <small>{departments.find((d: any) => d.id === Number(i.data.department))?.name}</small>
            )}
            <Entry item={i} admin={admin} uid={me.member.id} reload={list.reload} />
          </div>
        ))}
      </div>
    </>
  );
}
type AuditRecord = { id: number; at: string; display_name: string | null; action: string; target: string | null };
function LogRow({ log, reload }: { log: AuditRecord; reload: () => void }) {
  const [draft, edit] = useState<AuditRecord | null>(null);
  const path = "/admin/logs/" + log.id;
  return (
    <div className="msg">
      <small>
        {when(log.at)} · {log.display_name ?? "알 수 없는 사용자"}
      </small>
      {draft ? (
        <>
          <Field label="행동">
            <input
              maxLength={60}
              value={draft.action}
              onChange={(e) => edit({ ...draft, action: e.target.value })}
            />
          </Field>
          <Field label="대상">
            <input
              maxLength={120}
              value={draft.target ?? ""}
              onChange={(e) => edit({ ...draft, target: e.target.value })}
            />
          </Field>
          <div className="row">
            <Attempt
              disabled={!draft.action.trim()}
              action={async () => {
                await post(path, { action: draft.action, target: draft.target });
                edit(null);
                reload();
              }}
            >
              저장
            </Attempt>
            <button className="ghost" onClick={() => edit(null)}>
              취소
            </button>
          </div>
        </>
      ) : (
        <div className="row">
          <span style={{ flex: "1 1 180px", overflowWrap: "anywhere" }}>
            {log.action} {log.target}
          </span>
          <button className="ghost" onClick={() => edit(log)}>
            수정
          </button>
          <DeleteButton
            path={path}
            question={`‘${log.action} ${log.target ?? ""}’ 감사 기록을 삭제하시겠습니까? 삭제 전 내용은 변경 이력에 보관됩니다.`}
            onDeleted={reload}
          />
        </div>
      )}
    </div>
  );
}
function Logs() {
  const { data, error, reload } = useLoad<any>(() => get("/admin/logs"));
  return (
    <>
      <Err text={error} />
      <h3>접속 세션</h3>
      {data?.sessions.map((s: any, i: number) => (
        <p key={i}>
          {s.display_name} · 최근 활동 {when(s.last_seen)}
        </p>
      ))}
      <h3>감사 기록</h3>
      <p className="muted">수정·삭제 전 내용과 처리한 관리자는 변경 이력에 보관됩니다.</p>
      {data?.logs.length === 0 && <Empty text="감사 기록이 없습니다." />}
      {data?.logs.map((log: AuditRecord) => (
        <LogRow key={log.id} log={log} reload={reload} />
      ))}
    </>
  );
}
function Bin() {
  const list = useLoad<any[]>(() => get("/bin"));
  return (
    <>
      <h2>휴지통</h2>
      <Err text={list.error} />
      <p className="muted">파일과 받은 메일은 각 서비스의 휴지통에서 복원할 수 있습니다.</p>
      {list.data?.length === 0 && <Empty />}
      {list.data?.map((x) => (
        <div key={x.id} className="card row">
          <strong>{x.title}</strong>
          <span className="muted">
            {({ task: "업무", project: "프로젝트", event: "일정", notice: "게시글", doc: "문서" } as any)[x.kind]}{" "}
            · {when(x.removed_at)}
          </span>
          <Attempt
            action={async () => {
              await post("/bin/" + x.id + "/restore");
              list.reload();
            }}
          >
            복원
          </Attempt>
          <DeleteButton
            label="영구 삭제"
            path={"/bin/" + x.id}
            question={x.title + " 항목을 영구 삭제할까요? 복구할 수 없습니다."}
            onDeleted={list.reload}
          />
        </div>
      ))}
    </>
  );
}
export function Tools({ page, me }: { page: string; me: Me }) {
  if (page === "bin") return <Bin />;
  if (page === "settings") return <Settings me={me} />;
  if (page === "admin")
    return me.member.role === "admin" ? (
      <>
        <h2>관리 콘솔</h2>
        <a href="#org">계정·역할·초대 관리</a>
        <Items kind="policy" me={me} />
        <Logs />
      </>
    ) : null;
  return (
    <>
      <Items kind={page} me={me} />
      {page === "expense" && me.member.role === "admin" && <Items kind="budget" me={me} />}
    </>
  );
}
export function Profile({ id, me, close }: { id: number; me: Me; close: () => void }) {
  const grades = useGrades();
  const list = useLoad<any[]>(() => get("/profiles"));
  const [changes, update] = useState<any>({});
  const info = list.data?.find((x) => x.id === id);
  const f = { ...info, ...changes };
  const input = (key: string, label: string) => (
    <Field label={label}>
      <input value={f[key] ?? ""} onChange={(e) => update({ ...changes, [key]: e.target.value })} />
    </Field>
  );
  const admin = me.member.role === "admin",
    mine = id === me.member.id;
  return (
    <Drawer close={close}>
      <h2>{f.display_name}</h2>
      <Err text={list.error} />
      {info && (
        <>
          {f.avatar && <img className="portrait" src={f.avatar} />}
          <p>
            {[f.grade, f.job_title, f.employee_no, f.phone, f.status === "leave" ? "휴직" : "재직"]
              .filter(Boolean)
              .join(" · ")}
          </p>
          {admin && (
            <>
              <Pick
                label="직급"
                value={f.grade}
                set={(grade) => update({ ...changes, grade })}
                items={[["", "미지정"], ...(grades.data ?? []).map((g) => [g.name, g.name])]}
              />
              {input("job_title", "직책")}
              {input("employee_no", "사번")}
              <Pick
                label="근무 상태"
                items={[
                  ["active", "재직"],
                  ["leave", "휴직"],
                ]}
                value={f.status}
                set={(status) => update({ ...changes, status })}
              />
            </>
          )}
          {mine && (
            <>
              {input("seal", "전자 서명 · 개인 도장 문구")}
              <Field label="프로필 사진">
                <input
                  type="file"
                  accept="image/png,image/jpeg,image/webp"
                  onChange={async (e) => {
                    const file = e.target.files?.[0];
                    if (!file) return;
                    const img = await createImageBitmap(file);
                    const canvas = document.createElement("canvas");
                    canvas.width = canvas.height = 180;
                    const w = Math.min(img.width, img.height);
                    canvas
                      .getContext("2d")!
                      .drawImage(img, (img.width - w) / 2, (img.height - w) / 2, w, w, 0, 0, 180, 180);
                    update({ ...changes, avatar: canvas.toDataURL("image/jpeg") });
                  }}
                />
              </Field>
            </>
          )}
          {(mine || admin) && (
            <Attempt
              action={async () => {
                await post("/profiles/" + id, f);
                close();
              }}
            >
              저장
            </Attempt>
          )}
        </>
      )}
    </Drawer>
  );
}
export function theme(value: string) {
  document.documentElement.dataset.theme = value;
}
function Settings({ me }: { me: Me }) {
  const [mode, change] = useState(localStorage.theme ?? "auto");
  const [status, set] = useState("");
  const [profile, show] = useState(false);
  const jobs = useLoad<any[]>(() => get("/jobs"));
  return (
    <>
      <h2>설정</h2>
      <div className="card">
        <Pick
          label="화면 테마"
          value={mode}
          items={[
            ["auto", "시스템"],
            ["light", "라이트"],
            ["dark", "다크"],
          ]}
          set={(v) => {
            theme(v);
            localStorage.theme = v;
            change(v);
          }}
        />
        <button className="ghost" onClick={() => show(true)}>
          사진·서명 설정
        </button>
        {profile && <Profile id={me.member.id} me={me} close={() => show(false)} />}
        <h3>브라우저 푸시</h3>
        <div className="row">
          {[true, false].map((enable) => (
            <Attempt
              key={String(enable)}
              action={async () => {
                if (!("PushManager" in window) || !("serviceWorker" in navigator)) {
                  set("지원하지 않는 브라우저입니다.");
                  return;
                }
                if (enable && (await Notification.requestPermission()) !== "granted") {
                  set("알림 권한을 허용해 주세요.");
                  return;
                }
                const reg = await navigator.serviceWorker.ready;
                const sub = await reg.pushManager.getSubscription();
                if (enable) {
                  const s =
                    sub ??
                    (await reg.pushManager.subscribe({
                      userVisibleOnly: true,
                      applicationServerKey: (await get("/push")).key,
                    }));
                  await post("/push", s.toJSON());
                } else if (sub) {
                  await post("/push", { endpoint: sub.endpoint, off: true });
                  await sub.unsubscribe();
                }
                set(enable ? "알림 켜짐" : "알림 꺼짐");
              }}
            >
              {enable ? "켜기" : "끄기"}
            </Attempt>
          ))}
        </div>
        <p>{status}</p>
        <p>⌘/Ctrl K 검색 · ⌘/Ctrl B 메뉴 접기 · Esc 패널 닫기</p>
      </div>
      <h3>예약 발송</h3>
      {jobs.data?.map((j) => (
        <div key={j.id} className="card row">
          {j.subject || "메시지"} · {when(j.due)} {j.state === "failed" ? "발송 실패" : ""}
          <DeleteButton
            label="예약 취소"
            question="발송 예약을 취소할까요?"
            path={"/jobs/" + j.id}
            onDeleted={jobs.reload}
          />
        </div>
      ))}
      {jobs.data?.length === 0 && <Empty />}
    </>
  );
}
export function Search({ close, me }: { close: () => void; me: Me }) {
  const [q, set] = useState(""),
    [data, results] = useState<any>({}),
    [error, fail] = useState(""),
    [person, show] = useState(0);
  useEffect(() => {
    let live = true;
    const timer = setTimeout(async () => {
      try {
        const r = q.trim() ? await get("/search?q=" + encodeURIComponent(q)) : {};
        if (live) {
          results(r);
          fail("");
        }
      } catch (e) {
        if (live) fail(errorText(e));
      }
    }, 220);
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, [q]);
  return (
    <Drawer close={close}>
      <h2>통합 검색</h2>
      <input
        autoFocus
        type="search"
        placeholder="업무, 문서, 사람, 메시지…"
        value={q}
        onChange={(e) => set(e.target.value)}
      />
      <Err text={error} />
      {Object.keys(data).map(
        (k) =>
          data[k].length > 0 && (
            <div key={k}>
              <h3>
                {
                  (
                    {
                      members: "구성원",
                      tasks: "업무",
                      chat: "메시지",
                      docs: "문서",
                      mails: "메일",
                      posts: "게시글",
                    } as any
                  )[k]
                }
              </h3>
              {data[k].map((v: any) => (
                <button
                  className="result"
                  key={v.id}
                  onClick={() => {
                    if (k === "members") {
                      show(v.id);
                      return;
                    }
                    const page = ({ tasks: "projects", posts: "boards", mails: "mail" } as any)[k] ?? k;
                    location.hash = [page, v.project_id || v.channel_id || v.board_id || v.id, v.box || v.id].join(
                      "/",
                    );
                    close();
                  }}
                >
                  {v.display_name || v.title || v.subject}
                </button>
              ))}
            </div>
          ),
      )}
      {q && Object.keys(data).length > 0 && !Object.values(data).some((v: any) => v.length) && (
        <Empty text="검색 결과가 없습니다." />
      )}
      {person > 0 && <Profile me={me} id={person} close={() => show(0)} />}
    </Drawer>
  );
}
export const target = (index = 1) => Number(location.hash.split("/")[index]) || undefined;
