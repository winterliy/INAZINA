import { remember } from "./Recent.tsx";
import { Grades } from "./Grades.tsx";
import { Task, Timeline, Agenda } from "./Task.tsx";
import { Profile, target } from "./Tools.tsx";
import { MoveDepartment, OrgChart } from "./Organization.tsx";
import { useState } from "react";
import { errorText, api, get, post } from "./api.ts";
import { Attempt, DeleteButton, Empty, Err, Field, useLoad, when } from "./ui.tsx";
import { MemberPick, type Me } from "./pages1.tsx";

export function Projects({ me }: { me: Me }) {
  const list = useLoad<any[]>(() => get("/projects"));
  const [id, setId] = useState<number | undefined>(target());
  const [selected, select] = useState<number | undefined>(target(2));
  const [failure, fail] = useState("");
  const p = useLoad<any>(() => (id ? get(`/projects/${id}`) : Promise.resolve(undefined)), [id]);
  const [name, setName] = useState("");
  const [people, setPeople] = useState<number[]>([]);
  const [t, setT] = useState({ title: "", assigneeId: "", dueDate: "" });
  const cols: [string, string][] = [
    ["todo", "할 일"],
    ["doing", "진행 중"],
    ["done", "완료"],
  ];
  const move = (task: any, status: string) =>
    api("PATCH", `/tasks/${task.id}`, { status, assigneeId: task.assignee_id, dueDate: task.due_date })
      .then(() => {
        fail("");
        p.reload();
        list.reload();
      })
      .catch((e) => fail(errorText(e)));
  return (
    <>
      <h2>프로젝트/업무</h2>
      <Err text={list.error || p.error} />
      <div className="split">
        <div>
          <div className="card list">
            {(list.data ?? []).map((x) => (
              <div
                key={x.id}
                className={id === x.id ? "on" : ""}
                onClick={() => {
                  setId(x.id);
                  remember("projects/" + x.id, x.name);
                }}
              >
                <span>{x.name}</span>
                <span className="badge">{x.open_tasks}</span>
              </div>
            ))}
            {(list.data ?? []).length === 0 && <Empty />}
          </div>
          <div className="card">
            <Field label="새 프로젝트">
              <input value={name} onChange={(e) => setName(e.target.value)} />
            </Field>
            <Field label="참여자">
              <MemberPick value={people} onChange={setPeople} />
            </Field>
            <Attempt
              action={async () => {
                const r = await post("/projects", { name, memberIds: people });
                setName("");
                setPeople([]);
                list.reload();
                setId(r.id);
              }}
            >
              만들기
            </Attempt>
          </div>
        </div>
        <div className="project">
          {!p.data || p.data.id !== id ? (
            <div className="card">
              <Empty text="프로젝트를 선택하세요." />
            </div>
          ) : (
            <>
              <div className="card">
                <h3>
                  {p.data.name}
                  {p.data.owner_id === me.member.id && (
                    <DeleteButton
                      label="프로젝트 삭제"
                      path={`/projects/${p.data.id}`}
                      question={`“${p.data.name}” 프로젝트를 휴지통으로 옮길까요? 모든 참여자의 화면에서 업무와 댓글도 사라집니다.`}
                      onDeleted={() => {
                        setId((current) => (current === id ? undefined : current));
                        setT({ title: "", assigneeId: "", dueDate: "" });
                        list.reload();
                      }}
                    />
                  )}
                </h3>
                <div className="row">
                  <input
                    placeholder="새 업무"
                    value={t.title}
                    onChange={(e) => setT({ ...t, title: e.target.value })}
                  />
                  <select value={t.assigneeId} onChange={(e) => setT({ ...t, assigneeId: e.target.value })}>
                    <option value="">담당자 없음</option>
                    {p.data.members.map((m: any) => (
                      <option key={m.id} value={m.id}>
                        {m.display_name}
                      </option>
                    ))}
                  </select>
                  <input type="date" value={t.dueDate} onChange={(e) => setT({ ...t, dueDate: e.target.value })} />
                  <Attempt
                    action={async () => {
                      await post(`/projects/${id}/tasks`, {
                        title: t.title,
                        assigneeId: t.assigneeId || null,
                        dueDate: t.dueDate || null,
                      });
                      setT({ title: "", assigneeId: "", dueDate: "" });
                      p.reload();
                      list.reload();
                    }}
                  >
                    추가
                  </Attempt>
                </div>
              </div>
              <Err text={failure} />
              <div className="card">
                진행률 · {p.data.tasks.filter((x: any) => x.status === "done").length} / {p.data.tasks.length}
                <progress
                  value={p.data.tasks.filter((x: any) => x.status === "done").length}
                  max={p.data.tasks.length || 1}
                />
              </div>
              <Timeline tasks={p.data.tasks} select={select} />
              {p.data.tasks.map(
                (x: any) =>
                  x.id === selected && (
                    <Task
                      key={x.id}
                      task={x}
                      project={p.data}
                      close={() => select(undefined)}
                      reload={() => {
                        p.reload();
                        list.reload();
                      }}
                    />
                  ),
              )}
              <div className="grid board">
                {cols.map(([s, label]) => (
                  <div
                    key={s}
                    className="card"
                    onDragOver={(e) => e.preventDefault()}
                    onDrop={(e) => {
                      e.preventDefault();
                      const task = p.data.tasks.find(
                        (v: any) => v.id === Number(e.dataTransfer.getData("application/task")),
                      );
                      if (task) void move(task, s);
                    }}
                  >
                    <h3>{label}</h3>
                    {p.data.tasks
                      .filter((x: any) => x.status === s)
                      .map((x: any) => (
                        <div
                          key={x.id}
                          className="card"
                          draggable
                          onDragStart={(e) => e.dataTransfer.setData("application/task", String(x.id))}
                          onContextMenu={(e) => {
                            e.preventDefault();
                            select(x.id);
                          }}
                        >
                          <button
                            className="result"
                            onClick={() => {
                              select(x.id);
                              remember("projects/" + id + "/" + x.id, x.title);
                            }}
                          >
                            {x.details?.parent ? "↳ " : ""}
                            {x.title}
                          </button>
                          <small>{x.details?.priority}</small>{" "}
                          <span className="muted">
                            {p.data.members.find((m: any) => m.id === x.assignee_id)?.display_name ?? "담당 없음"}
                            {x.due_date ? ` · ~${x.due_date}` : ""}
                          </span>
                          <div className="row">
                            {cols
                              .filter(([o]) => o !== s)
                              .map(([o, l]) => (
                                <button key={o} className="ghost" onClick={() => move(x, o)}>
                                  → {l}
                                </button>
                              ))}
                            {(p.data.owner_id === me.member.id || x.assignee_id === me.member.id) && (
                              <DeleteButton
                                path={`/tasks/${x.id}`}
                                question={`“${x.title}” 업무와 댓글을 삭제할까요?`}
                                onDeleted={() => {
                                  p.reload();
                                  list.reload();
                                }}
                              />
                            )}
                          </div>
                        </div>
                      ))}
                  </div>
                ))}
              </div>
            </>
          )}
        </div>
      </div>
    </>
  );
}

export function Attendance({ me }: { me: Me }) {
  const month = new Date().toISOString().slice(0, 7);
  const list = useLoad<any[]>(() => get(`/attendance?month=${month}`));
  const leave = useLoad<any[]>(() => get("/leave"));
  const all = useLoad<any[]>(() => (me.member.role === "admin" ? get("/leave?all=1") : Promise.resolve([])));
  const [f, setF] = useState({ kind: "annual", startsOn: "", endsOn: "", reason: "" });
  const kinds: Record<string, string> = { annual: "연차", half: "반차", sick: "병가", other: "기타" };
  const states: Record<string, string> = {
    pending: "대기",
    approved: "승인",
    rejected: "반려",
    cancelled: "취소",
  };
  function refreshLeave() {
    leave.reload();
    all.reload();
    window.dispatchEvent(new Event("workspace-update"));
  }
  function deleteLeave(l: any) {
    if (me.member.role !== "admin") return null;
    const linked = l.approval_id
      ? l.status === "pending"
        ? " 연결된 대기 결재도 회수됩니다."
        : " 기존 결재 문서는 유지됩니다."
      : "";
    return (
      <DeleteButton
        path={`/leave/${l.id}`}
        question={`${l.member ?? "내"} ${kinds[l.kind]} (${l.starts_on}~${l.ends_on}, ${states[l.status]}) 기록을 삭제할까요? 신청자와 관리자 목록에서 삭제되며 복구할 수 없습니다.${linked}`}
        onDeleted={refreshLeave}
      />
    );
  }
  return (
    <>
      <h2>근태/휴가</h2>
      <Agenda month={month} />
      <Err text={list.error || leave.error || all.error} />
      <div className="grid">
        <div className="card">
          <h3>출퇴근 ({month})</h3>
          <div className="row">
            <Attempt
              action={async () => {
                await post("/attendance/clock-in");
                list.reload();
              }}
            >
              출근
            </Attempt>
            <Attempt
              className="ghost"
              action={async () => {
                await post("/attendance/clock-out");
                list.reload();
              }}
            >
              퇴근
            </Attempt>
          </div>
          <table>
            <tbody>
              {(list.data ?? []).map((a) => (
                <tr key={a.work_date}>
                  <td>{a.work_date}</td>
                  <td>{when(a.clock_in).slice(11)}</td>
                  <td>{when(a.clock_out).slice(11)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <div className="card">
          <h3>휴가 신청</h3>
          <Field label="종류">
            <select value={f.kind} onChange={(e) => setF({ ...f, kind: e.target.value })}>
              {Object.entries(kinds).map(([k, v]) => (
                <option key={k} value={k}>
                  {v}
                </option>
              ))}
            </select>
          </Field>
          <div className="dates">
            <Field label="시작">
              <input type="date" value={f.startsOn} onChange={(e) => setF({ ...f, startsOn: e.target.value })} />
            </Field>
            <Field label="끝">
              <input type="date" value={f.endsOn} onChange={(e) => setF({ ...f, endsOn: e.target.value })} />
            </Field>
          </div>
          <Field label="사유">
            <input value={f.reason} onChange={(e) => setF({ ...f, reason: e.target.value })} />
          </Field>
          <Attempt
            action={async () => {
              await post("/leave", f);
              refreshLeave();
            }}
          >
            신청
          </Attempt>
          <table>
            <tbody>
              {(leave.data ?? []).map((l) => (
                <tr key={l.id}>
                  <td>{kinds[l.kind]}</td>
                  <td>
                    {l.starts_on}~{l.ends_on}
                  </td>
                  <td>{states[l.status]}</td>
                  <td>
                    {l.status === "pending" && !l.approval_id && (
                      <Attempt
                        className="ghost"
                        action={async () => {
                          await post(`/leave/${l.id}/cancel`);
                          refreshLeave();
                        }}
                      >
                        취소
                      </Attempt>
                    )}
                    {deleteLeave(l)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {me.member.role === "admin" && (
          <div className="card wide">
            <h3>휴가 승인(관리자)</h3>
            <table>
              <tbody>
                {(all.data ?? []).map((l) => (
                  <tr key={l.id}>
                    <td>{l.member}</td>
                    <td>
                      {kinds[l.kind]} {l.starts_on}~{l.ends_on}
                    </td>
                    <td>{states[l.status]}</td>
                    <td>
                      {l.status === "pending" && !l.approval_id && (
                        <div className="row">
                          <Attempt
                            action={async () => {
                              await post(`/leave/${l.id}/decide`, { decision: "approved" });
                              refreshLeave();
                            }}
                          >
                            승인
                          </Attempt>
                          <Attempt
                            className="danger"
                            action={async () => {
                              await post(`/leave/${l.id}/decide`, { decision: "rejected" });
                              refreshLeave();
                            }}
                          >
                            반려
                          </Attempt>
                        </div>
                      )}
                      {deleteLeave(l)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </>
  );
}

function Access() {
  const invites = useLoad<any[]>(() => get("/invites"));
  const [note, setNote] = useState("");
  const [issued, setIssued] = useState<{ id: number; code: string }>();
  return (
    <div className="card">
      <h3>초대 코드 관리</h3>
      <p className="muted">초대 코드를 받은 사람만 가입할 수 있습니다.</p>
      <div className="row">
        <input
          placeholder="메모(누구에게 주는지)"
          value={note}
          onChange={(e) => setNote(e.target.value)}
          maxLength={120}
        />
        <Attempt
          action={async () => {
            const r = await post("/invites", { note, days: 7 });
            setIssued(r);
            setNote("");
            invites.reload();
          }}
        >
          7일짜리 코드 만들기
        </Attempt>
      </div>
      {issued && (
        <p>
          코드: <b>{issued.code}</b>{" "}
          <span className="muted">(지금 한 번만 보입니다. 한 사람만 쓸 수 있습니다.)</span>
        </p>
      )}
      <Err text={invites.error} />
      <h4>초대 생성 기록</h4>
      {invites.data?.length === 0 && <Empty text="최근 30일간 생성한 초대가 없습니다." />}
      <table>
        <tbody>
          {(invites.data ?? []).map((i) => (
            <tr key={i.id}>
              <td>
                {i.note || "초대 #" + i.id}
                <br />
                <small>
                  {i.created_by} · {when(i.created_at)} 생성
                </small>
              </td>
              <td className="muted">~{when(i.expires_at)}</td>
              <td>{i.used_at ? `사용됨(${i.used_by_ref ?? "-"})` : i.expired ? "만료" : "미사용"}</td>
              <td>
                <DeleteButton
                  path={`/invites/${i.id}`}
                  label={i.used_at || i.expired ? "기록 삭제" : "취소 및 삭제"}
                  question={`‘${i.note || "초대 #" + i.id}’ 초대 기록과 생성 감사로그를 삭제할까요? ${i.used_at ? "이미 가입한 계정은 유지됩니다." : i.expired ? "이미 만료된 코드입니다." : "코드가 즉시 무효화됩니다."}`}
                  onDeleted={() => {
                    setIssued((current) => (current?.id === i.id ? undefined : current));
                    invites.reload();
                  }}
                />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Security({ onLeft }: { onLeft: () => void }) {
  const [f, setF] = useState({ current: "", next: "" });
  const [done, setDone] = useState(false);
  const [pw, setPw] = useState("");
  const [sure, setSure] = useState(false);
  return (
    <div className="card">
      <h3>비밀번호/탈퇴</h3>
      <Field label="현재 비밀번호">
        <input
          type="password"
          value={f.current}
          onChange={(e) => setF({ ...f, current: e.target.value })}
          autoComplete="current-password"
        />
      </Field>
      <Field label="새 비밀번호(10자 이상)">
        <input
          type="password"
          value={f.next}
          onChange={(e) => setF({ ...f, next: e.target.value })}
          autoComplete="new-password"
        />
      </Field>
      <Attempt
        action={async () => {
          await post("/auth/password", { current: f.current, next: f.next });
          setF({ current: "", next: "" });
          setDone(true);
        }}
      >
        비밀번호 변경
      </Attempt>
      {done && <span className="muted"> 바뀌었습니다. 다른 기기는 로그아웃됩니다.</span>}
      <h3>워크스페이스 탈퇴</h3>
      <p className="muted">
        메일·메신저·드라이브·내 문서·연락처가 삭제되고, 결재·근태·게시글 기록은 '탈퇴한 사용자'로 남습니다. 되돌릴
        수 없습니다.
      </p>
      {!sure ? (
        <button className="danger" onClick={() => setSure(true)}>
          탈퇴하기
        </button>
      ) : (
        <div className="row">
          <input type="password" placeholder="비밀번호 확인" value={pw} onChange={(e) => setPw(e.target.value)} />
          <Attempt
            className="danger"
            action={async () => {
              await post("/me/withdraw", { password: pw });
              onLeft();
            }}
          >
            정말 탈퇴
          </Attempt>
          <button className="ghost" onClick={() => setSure(false)}>
            취소
          </button>
        </div>
      )}
    </div>
  );
}

export function Org({ me, onLeft }: { me: Me; onLeft: () => void }) {
  const members = useLoad<any[]>(() => get("/members"));
  const deps = useLoad<any>(() => get("/departments"));
  const profile = useLoad<any>(() => get("/me"));
  const [p, setP] = useState<{ displayName: string; jobTitle: string; phone: string }>();
  const [dep, setDep] = useState({ name: "", parentId: "" });
  const [assign, setAssign] = useState({ departmentId: "", memberId: "" });
  const form =
    p ??
    (profile.data
      ? {
          displayName: profile.data.profile.display_name,
          jobTitle: profile.data.profile.job_title ?? "",
          phone: profile.data.profile.phone ?? "",
        }
      : undefined);
  const isAdmin = me.member.role === "admin";
  const [person, show] = useState(0),
    [head, lead] = useState(false);
  const tree = (parent: number | null, depth = 0): any[] =>
    (deps.data?.departments ?? [])
      .filter((d: any) => d.parent_id === parent)
      .flatMap((d: any) => [
        <div key={d.id} className="msg" style={{ paddingLeft: `min(${depth * 18}px, 40%)` }}>
          <b>{d.name}</b>{" "}
          <span className="muted">
            {(deps.data.members as any[])
              .filter((m) => m.department_id === d.id)
              .map((m) => (
                <span key={m.member_id}>
                  <button className="ghost" onClick={() => show(m.member_id)}>
                    {members.data?.find((x) => x.id === m.member_id)?.display_name}
                    {m.is_head ? " · 부서장" : ""}
                  </button>
                  {isAdmin && (
                    <DeleteButton
                      label="해제"
                      question="부서 배정과 채팅방 참여를 해제할까요?"
                      path={`/departments/${d.id}/members/${m.member_id}`}
                      onDeleted={deps.reload}
                    />
                  )}
                </span>
              ))}
          </span>
          {isAdmin && (
            <DeleteButton
              path={`/departments/${d.id}`}
              label="부서 삭제"
              question={`“${d.name}” 부서를 삭제할까요? 직속 하위 부서는 최상위로 이동하고 이 부서의 구성원 배정과 공유 권한이 해제됩니다. 계정은 유지됩니다.`}
              onDeleted={() => {
                setDep({ name: "", parentId: "" });
                setAssign({ departmentId: "", memberId: "" });
                deps.reload();
              }}
            />
          )}
        </div>,
        ...tree(d.id, depth + 1),
      ]);
  return (
    <>
      <div className="row toolbar">
        <h2>계정/조직</h2>
        {isAdmin && (
          <button
            className="ghost"
            onClick={() => document.getElementById("grades")?.scrollIntoView({ block: "start" })}
          >
            직급 설정
          </button>
        )}
      </div>
      {person > 0 && (
        <Profile
          id={person}
          me={me}
          close={() => {
            show(0);
            members.reload();
            profile.reload();
          }}
        />
      )}
      <Err text={members.error || deps.error} />
      <div className="grid">
        <div className="card wide">
          <h3>조직도</h3>
          {deps.data &&
            (deps.data.departments.length ? (
              <>
                <OrgChart
                  departments={deps.data.departments}
                  assignments={deps.data.members}
                  people={members.data ?? []}
                  profile={show}
                />
                <details>
                  <summary>부서별 구성원{isAdmin && " 및 배정 관리"}</summary>
                  {tree(null)}
                </details>
                {isAdmin && <MoveDepartment departments={deps.data.departments} reload={deps.reload} />}
              </>
            ) : (
              <Empty text="등록된 부서가 없습니다." />
            ))}
          {isAdmin && (
            <>
              <h3>부서 추가</h3>
              <div className="row">
                <input
                  placeholder="부서 이름"
                  value={dep.name}
                  onChange={(e) => setDep({ ...dep, name: e.target.value })}
                />
                <select value={dep.parentId} onChange={(e) => setDep({ ...dep, parentId: e.target.value })}>
                  <option value="">최상위</option>
                  {(deps.data?.departments ?? []).map((d: any) => (
                    <option key={d.id} value={d.id}>
                      {d.name}
                    </option>
                  ))}
                </select>
                <Attempt
                  action={async () => {
                    await post("/departments", { name: dep.name, parentId: dep.parentId || null });
                    setDep({ name: "", parentId: "" });
                    deps.reload();
                  }}
                >
                  추가
                </Attempt>
              </div>
              <h3>구성원 배정</h3>
              <label>
                <input type="checkbox" checked={head} onChange={(e) => lead(e.target.checked)} /> 부서장으로 지정
              </label>
              <div className="row">
                <select
                  value={assign.departmentId}
                  onChange={(e) => setAssign({ ...assign, departmentId: e.target.value })}
                >
                  <option value="">부서</option>
                  {(deps.data?.departments ?? []).map((d: any) => (
                    <option key={d.id} value={d.id}>
                      {d.name}
                    </option>
                  ))}
                </select>
                <select
                  value={assign.memberId}
                  onChange={(e) => setAssign({ ...assign, memberId: e.target.value })}
                >
                  <option value="">구성원</option>
                  {(members.data ?? []).map((m) => (
                    <option key={m.id} value={m.id}>
                      {m.display_name}
                    </option>
                  ))}
                </select>
                <Attempt
                  action={async () => {
                    await post(`/departments/${assign.departmentId}/members`, {
                      memberId: Number(assign.memberId),
                      isHead: head,
                    });
                    deps.reload();
                  }}
                >
                  배정
                </Attempt>
              </div>
            </>
          )}
        </div>
        {isAdmin && <Grades refresh={members.reload} />}
        <div className="card">
          <h3>내 프로필</h3>
          {form && (
            <>
              <Field label="이름">
                <input value={form.displayName} onChange={(e) => setP({ ...form, displayName: e.target.value })} />
              </Field>
              <Field label="직책 · 관리자 지정">
                <input value={form.jobTitle} readOnly />
              </Field>
              <Field label="전화">
                <input value={form.phone} onChange={(e) => setP({ ...form, phone: e.target.value })} />
              </Field>
              <Attempt
                action={async () => {
                  await api("PATCH", "/me", form);
                  setP(undefined);
                  members.reload();
                  profile.reload();
                }}
              >
                저장
              </Attempt>
            </>
          )}
        </div>
        <Security onLeft={onLeft} />
        {isAdmin && <Access />}
        <div className="card wide">
          <h3>구성원</h3>
          <table>
            <tbody>
              {(members.data ?? []).map((m) => (
                <tr key={m.id}>
                  <td>
                    <button className="ghost" onClick={() => show(m.id)}>
                      {m.display_name}
                    </button>
                  </td>
                  <td>{m.grade || "직급 미지정"}</td>
                  <td className="muted">{m.job_title}</td>
                  <td className="muted">{m.phone}</td>
                  <td>
                    {isAdmin && m.id !== me.member.id ? (
                      <div className="row">
                        <select
                          value={m.role}
                          onChange={(e) =>
                            api("PATCH", `/members/${m.id}`, { role: e.target.value }).then(members.reload)
                          }
                        >
                          <option value="admin">관리자</option>
                          <option value="member">멤버</option>
                          <option value="guest">게스트</option>
                        </select>
                        <span className="muted">{m.login_id}</span>
                        <Attempt
                          className="ghost"
                          action={async () => {
                            const r = await post(`/members/${m.id}/reset-password`);
                            alert(
                              `임시 비밀번호(한 번만 표시): ${r.temporaryPassword}\n본인에게 전달하세요. 첫 로그인 때 바꾸게 됩니다.`,
                            );
                          }}
                        >
                          비밀번호 재설정
                        </Attempt>
                        <Attempt
                          className="ghost"
                          action={async () => {
                            if (confirm(`${m.display_name} 님을 탈퇴 처리할까요? 되돌릴 수 없습니다.`)) {
                              await post(`/members/${m.id}/withdraw`);
                              members.reload();
                              deps.reload();
                            }
                          }}
                        >
                          탈퇴 처리
                        </Attempt>
                      </div>
                    ) : (
                      <span className="badge">{m.role}</span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </>
  );
}
