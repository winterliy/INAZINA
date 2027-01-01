import { remember } from "./Recent.tsx";
import { Upload, Download, target } from "./Tools.tsx";
import { Agenda, Convert } from "./Task.tsx";
import { useEffect, useState } from "react";
import { get, post } from "./api.ts";
import { Attempt, DeleteButton, Empty, Err, Field, useLoad, when } from "./ui.tsx";

export type Me = { denied?: string[]; member: { id: number; name: string; role: string; mustChange?: boolean } };
type Member = { id: number; display_name: string; job_title: string | null; phone: string | null; role: string };
export const useMembers = () => useLoad<Member[]>(() => get("/members"));

function MemberPick({
  value,
  onChange,
  exclude,
}: {
  value: number[];
  onChange: (v: number[]) => void;
  exclude?: number;
}) {
  const { data } = useMembers();
  return (
    <select
      multiple
      value={value.map(String)}
      onChange={(e) => onChange([...e.target.selectedOptions].map((o) => Number(o.value)))}
      className="people"
    >
      {(data ?? [])
        .filter((m) => m.id !== exclude)
        .map((m) => (
          <option key={m.id} value={m.id}>
            {m.display_name}
            {m.job_title ? ` (${m.job_title})` : ""}
          </option>
        ))}
    </select>
  );
}
export { MemberPick };

export function Home({ go }: { go: (page: string) => void }) {
  const { data, error, reload } = useLoad<any>(() => get("/home"));
  useEffect(() => {
    window.addEventListener("workspace-update", reload);
    return () => window.removeEventListener("workspace-update", reload);
  }, [reload]);
  if (!data) return <Err text={error} />;
  return (
    <>
      <h2>홈</h2>
      <Agenda />
      <Err text={error} />
      <div className="grid overview">
        <div className="card">
          <h3>내 할 일</h3>
          <p>
            안 읽은 메일 <b>{data.unreadMail}</b> · 내 차례 결재 <b>{data.pendingApprovals}</b>
          </p>
          <div className="row">
            <button className="ghost" onClick={() => go("mail")}>
              메일
            </button>
            <button className="ghost" onClick={() => go("approvals")}>
              결재
            </button>
          </div>
          {data.myTasks.length === 0 ? (
            <Empty text="맡은 업무가 없습니다." />
          ) : (
            data.myTasks.map((t: any) => (
              <div key={t.id} className="msg">
                {t.title}{" "}
                <span className="muted">
                  {t.project}
                  {t.due_date ? ` · ~${t.due_date}` : ""}
                </span>
              </div>
            ))
          )}
        </div>
        <div className="card">
          <h3>이번 주 일정</h3>
          {data.events.length === 0 ? (
            <Empty />
          ) : (
            data.events.map((e: any) => (
              <div key={e.id} className="msg">
                <b>{when(e.starts_at)}</b>
                {e.title}
              </div>
            ))
          )}
        </div>
        <div className="card">
          <h3>공지</h3>
          {data.notices.length === 0 ? (
            <Empty />
          ) : (
            data.notices.map((n: any) => (
              <div key={n.id} className="msg">
                {n.must_read && !n.read_by_me ? <span className="badge new">필독</span> : null} {n.title}{" "}
                <span className="muted">{when(n.created_at)}</span>
              </div>
            ))
          )}
        </div>
        <div className="card">
          <h3>
            알림{" "}
            <Attempt
              className="ghost"
              action={async () => {
                await post("/notifications/read");
                reload();
              }}
            >
              모두 읽음
            </Attempt>
          </h3>
          {data.notifications.length === 0 ? (
            <Empty text="알림이 없습니다." />
          ) : (
            data.notifications.map((n: any) => (
              <div key={n.id} className="msg notification">
                <div>
                  <div className={n.read_at ? "muted" : undefined}>{n.text}</div>
                  <time className="muted">{when(n.created_at)}</time>
                </div>
                <DeleteButton
                  path={`/notifications/${n.id}`}
                  question={`“${n.text}” 알림을 삭제할까요? 원본은 그대로 유지됩니다.`}
                  onDeleted={reload}
                />
              </div>
            ))
          )}
        </div>
      </div>
    </>
  );
}

export function Mail() {
  const [box, setBox] = useState(location.hash.split("/")[2] || "inbox");
  const [openId, setOpenId] = useState<number | undefined>(target());
  const [file, attach] = useState(0),
    [sendAt, schedule] = useState("");
  const [composing, setComposing] = useState(false);
  const list = useLoad<any[]>(() => get(`/mail?box=${box}`), [box]);
  const detail = useLoad<any>(() => (openId ? get(`/mail/${openId}`) : Promise.resolve(undefined)), [openId]);
  const [to, setTo] = useState<number[]>([]);
  const [cc, setCc] = useState<number[]>([]);
  const [subject, setSubject] = useState("");
  const [text, setText] = useState("");
  return (
    <>
      <h2>내부 메일</h2>
      <div className="row toolbar">
        {["inbox", "sent", "trash"].map((b) => (
          <button
            key={b}
            className={box === b ? "" : "ghost"}
            onClick={() => {
              setBox(b);
              setOpenId(undefined);
            }}
          >
            {{ inbox: "받은 편지함", sent: "보낸 편지함", trash: "휴지통" }[b]}
          </button>
        ))}
        <button onClick={() => setComposing(!composing)}>{composing ? "닫기" : "새 메일"}</button>
      </div>
      {composing && (
        <div className="card">
          <Field label="받는 사람(여러 명: Cmd/Ctrl 클릭)">
            <MemberPick value={to} onChange={setTo} />
          </Field>
          <Field label="참조">
            <MemberPick value={cc} onChange={setCc} />
          </Field>
          <Field label="제목">
            <input value={subject} onChange={(e) => setSubject(e.target.value)} maxLength={200} />
          </Field>
          <Field label="내용">
            <textarea value={text} onChange={(e) => setText(e.target.value)} />
          </Field>
          <Upload set={attach} />
          <Field label="예약 발송 (선택)">
            <input type="datetime-local" value={sendAt} onChange={(e) => schedule(e.target.value)} />
          </Field>
          <Attempt
            action={async () => {
              await post("/mail", { to, cc, subject, body: text, file, sendAt });
              attach(0);
              schedule("");
              setComposing(false);
              setSubject("");
              setText("");
              setTo([]);
              setCc([]);
              list.reload();
            }}
          >
            {sendAt ? "예약하기" : "보내기"}
          </Attempt>
        </div>
      )}
      <Err text={list.error} />
      <div className="split">
        <div className="card list">
          {(list.data ?? []).length === 0 ? (
            <Empty />
          ) : (
            list.data!.map((m) => (
              <div
                key={m.id}
                className={openId === m.id ? "on" : ""}
                onClick={() => {
                  setOpenId(m.id);
                  remember("mail/" + m.id + "/" + box, m.subject);
                }}
              >
                <span>
                  {!m.read_at && box === "inbox" && <span className="badge new">NEW</span>} {m.subject}
                  <br />
                  <span className="muted">{m.sender ?? m.recipients}</span>
                </span>
                <span className="muted">{when(m.sent_at)}</span>
              </div>
            ))
          )}
        </div>
        <div className="card">
          {detail.data && detail.data.id === openId ? (
            <>
              <h3>{detail.data.subject}</h3>
              <p className="muted">
                보낸 사람 {detail.data.sender} · 받는 사람{" "}
                {detail.data.recipients
                  .map((r: any) => r.display_name + (box === "sent" ? (r.read_at ? " (읽음)" : " (안 읽음)") : ""))
                  .join(", ")}{" "}
                · {when(detail.data.sent_at)}
              </p>
              <pre style={{ whiteSpace: "pre-wrap", font: "inherit" }}>{detail.data.body}</pre>
              <div className="row">
                <Download file={detail.data.file_id} />
                <button
                  className="ghost"
                  onClick={() => {
                    setTo([detail.data.sender_id]);
                    setCc([]);
                    setSubject("Re: " + detail.data.subject);
                    setText("");
                    attach(0);
                    schedule("");
                    setComposing(true);
                    window.scrollTo(0, 0);
                  }}
                >
                  답장
                </button>
                <Convert title={detail.data.subject} text={detail.data.body} />
                {box === "trash" && (
                  <Attempt
                    action={async () => {
                      await post("/mail/" + openId + "/restore");
                      setOpenId(undefined);
                      list.reload();
                    }}
                  >
                    복원
                  </Attempt>
                )}
              </div>
              <DeleteButton
                path={`/mail/${openId}?box=${box}`}
                label={box === "inbox" ? "휴지통으로" : "삭제"}
                question={`“${detail.data.subject}” 메일을 ${box === "inbox" ? "휴지통으로 옮길까요?" : "내 메일함에서 삭제할까요? 다른 사람의 메일함에는 남습니다. 되돌릴 수 없습니다."}`}
                onDeleted={() => {
                  setOpenId(undefined);
                  list.reload();
                }}
              />
            </>
          ) : (
            <Empty text="메일을 선택하세요." />
          )}
        </div>
      </div>
    </>
  );
}

export function Chat({ me }: { me: Me }) {
  const channels = useLoad<any[]>(() => get("/chat/channels"));
  const [current, setCurrent] = useState<number | undefined>(target());
  const [file, attach] = useState(0),
    [sendAt, schedule] = useState(""),
    [reply, respond] = useState<any>();
  const users = useMembers();
  const [messages, setMessages] = useState<any[]>([]);
  const [text, setText] = useState("");
  const [picked, setPicked] = useState<number[]>([]);
  const [name, setName] = useState("");
  const [error, setError] = useState("");
  useEffect(() => {
    setMessages([]);
    respond(undefined);
    attach(0);
    schedule("");
    setText("");
    if (!current) return;
    let alive = true;
    const pull = () =>
      get(`/chat/channels/${current}/messages`)
        .then((m) => alive && setMessages(m))
        .catch(() => {});
    window.addEventListener("workspace-update", pull);
    void pull();
    const timer = setInterval(pull, 4000);
    return () => {
      alive = false;
      window.removeEventListener("workspace-update", pull);
      clearInterval(timer);
    };
  }, [current]);
  useEffect(() => {
    const t = setInterval(channels.reload, 8000);
    return () => clearInterval(t);
  }, [channels.reload]);
  return (
    <>
      <h2>메신저</h2>
      <Err text={error || channels.error} />
      <div className="split">
        <div>
          <div className="card list">
            {(channels.data ?? []).map((c) => (
              <div
                key={c.id}
                className={current === c.id ? "on" : ""}
                onClick={() => {
                  setCurrent(c.id);
                  remember("chat/" + c.id, c.name);
                }}
              >
                <span>
                  {c.kind === "group" ? "# " : ""}
                  {c.name}
                </span>
                {c.unread > 0 && <span className="badge new">{c.unread}</span>}
              </div>
            ))}
          </div>
          <div className="card">
            <Field label="대화 상대(1명이면 1:1, 여러 명이면 그룹)">
              <MemberPick value={picked} onChange={setPicked} exclude={me.member.id} />
            </Field>
            {picked.length > 1 && (
              <Field label="그룹 이름">
                <input value={name} onChange={(e) => setName(e.target.value)} maxLength={80} />
              </Field>
            )}
            <Attempt
              action={async () => {
                const r = await post("/chat/channels", {
                  kind: picked.length > 1 ? "group" : "direct",
                  name,
                  memberIds: picked,
                });
                setPicked([]);
                setName("");
                channels.reload();
                setCurrent(r.id);
              }}
            >
              대화 시작
            </Attempt>
          </div>
        </div>
        <div className="card">
          {!current ? (
            <Empty text="대화를 선택하세요." />
          ) : (
            <>
              <div style={{ minHeight: 260, maxHeight: 460, overflow: "auto" }}>
                {messages.map((m) => (
                  <div key={m.id} className={target(2) === m.id ? "msg highlight" : "msg"}>
                    {m.parent_id && (
                      <blockquote>{messages.find((r) => r.id === m.parent_id)?.body ?? "이전 메시지"}</blockquote>
                    )}
                    <b>{m.sender}</b>
                    {m.body ?? <i className="muted">삭제된 메시지</i>}{" "}
                    <span className="muted">{when(m.created_at)}</span>
                    {m.sender_id === me.member.id && m.body && (
                      <DeleteButton
                        path={`/chat/messages/${m.id}`}
                        question="이 메시지를 삭제할까요? 대화 참여자 모두에게 삭제된 메시지로 표시됩니다."
                        onDeleted={() =>
                          setMessages((items) =>
                            items.map((item) => (item.id === m.id ? { ...item, body: null } : item)),
                          )
                        }
                      />
                    )}
                    {m.body && (
                      <>
                        <Download file={m.file_id} />
                        <small> · 읽음 {m.seen}</small>
                        <div className="row reactions">
                          <button className="ghost" onClick={() => respond(m)}>
                            답장
                          </button>
                          {["👍", "❤️", "🎉"].map((emoji) => (
                            <Attempt
                              key={emoji}
                              className="ghost"
                              action={async () => {
                                await post("/chat/messages/" + m.id + "/react", {
                                  emoji: m.reactions?.some(
                                    (r: any) => r.member_id === me.member.id && r.emoji === emoji,
                                  )
                                    ? ""
                                    : emoji,
                                });
                                setMessages(await get("/chat/channels/" + current + "/messages"));
                              }}
                            >
                              {emoji} {m.reactions?.filter((r: any) => r.emoji === emoji).length || ""}
                            </Attempt>
                          ))}
                          <Convert title={m.body} text={m.body} />
                        </div>
                      </>
                    )}
                  </div>
                ))}
              </div>
              {reply && (
                <p>
                  {reply.sender}에게 답장{" "}
                  <button className="ghost" onClick={() => respond(undefined)}>
                    취소
                  </button>
                </p>
              )}
              <form
                className="row"
                onSubmit={async (e) => {
                  e.preventDefault();
                  if (!text.trim() && !file) return;
                  try {
                    await post("/chat/channels/" + current + "/messages", {
                      body: text || "첨부파일",
                      file,
                      sendAt,
                      parentId: reply?.id,
                    });
                    setText("");
                    respond(undefined);
                    attach(0);
                    schedule("");
                    setError("");
                    setMessages(await get("/chat/channels/" + current + "/messages"));
                  } catch {
                    setError("보내지 못했습니다.");
                  }
                }}
              >
                <input
                  placeholder="메시지 입력"
                  maxLength={4000}
                  value={text}
                  onChange={(e) => setText(e.target.value)}
                />
                <button>{sendAt ? "예약" : "전송"}</button>
              </form>
              <details key={current}>
                <summary>멘션 · 파일 · 예약 발송</summary>
                <select aria-label="멘션" value="" onChange={(e) => setText(text + "@" + e.target.value + " ")}>
                  <option value="">@ 이름</option>
                  {users.data?.map((u) => (
                    <option key={u.id}>{u.display_name}</option>
                  ))}
                </select>
                <Upload key={file} set={attach} />
                {!!file && <small>첨부 준비 완료</small>}
                <Field label="예약 시간">
                  <input type="datetime-local" value={sendAt} onChange={(e) => schedule(e.target.value)} />
                </Field>
              </details>
            </>
          )}
        </div>
      </div>
    </>
  );
}

export function Calendar({ me }: { me: Me }) {
  const [month, setMonth] = useState(new Date().toISOString().slice(0, 7));
  const events = useLoad<any[]>(() => {
    const [y, m] = month.split("-").map(Number);
    const last = new Date(y, m, 0).getDate();
    return get(`/calendar/events?from=${month}-01&to=${month}-${String(last).padStart(2, "0")}`);
  }, [month]);
  const cals = useLoad<any[]>(() => get("/calendar/calendars"));
  const [f, setF] = useState({
    minutes: false,
    calendarId: "",
    title: "",
    startsAt: "",
    endsAt: "",
    location: "",
  });
  const [guests, setGuests] = useState<number[]>([]);
  return (
    <>
      <h2>캘린더</h2>
      <div className="row toolbar">
        <input type="month" value={month} onChange={(e) => setMonth(e.target.value)} />
      </div>
      <Err text={events.error} />
      <Agenda month={month} />
      <div className="grid">
        <div className="card">
          <h3>일정</h3>
          {(events.data ?? []).length === 0 ? (
            <Empty />
          ) : (
            events.data!.map((e) => (
              <div key={e.id} className="msg">
                <b>{when(e.starts_at)}</b>
                {e.title}{" "}
                <span className="muted">
                  [{e.calendar}]{e.location ? ` ${e.location}` : ""}
                  {e.attendees ? ` · ${e.attendees}` : ""}
                </span>
                {e.my_response && (
                  <span>
                    {" "}
                    <select
                      value={e.my_response}
                      onChange={(x) =>
                        post(`/calendar/events/${e.id}/respond`, { response: x.target.value }).then(events.reload)
                      }
                    >
                      <option value="pending" disabled>
                        응답 전
                      </option>
                      <option value="yes">참석</option>
                      <option value="maybe">미정</option>
                      <option value="no">불참</option>
                    </select>
                  </span>
                )}
                {(e.created_by === me.member.id || me.member.role === "admin") && (
                  <DeleteButton
                    path={`/calendar/events/${e.id}`}
                    question={`“${e.title}” 일정을 모든 참석자의 캘린더에서 삭제할까요?`}
                    onDeleted={events.reload}
                  />
                )}
              </div>
            ))
          )}
        </div>
        <div className="card">
          <h3>일정 추가</h3>
          <Field label="캘린더">
            <select value={f.calendarId} onChange={(e) => setF({ ...f, calendarId: e.target.value })}>
              <option value="">선택</option>
              {(cals.data ?? []).map((c) => (
                <option key={c.id} value={c.id}>
                  {c.name} ({c.kind === "personal" ? "개인" : c.kind === "shared" ? "공유" : "자원"})
                </option>
              ))}
            </select>
          </Field>
          <Field label="제목">
            <input value={f.title} onChange={(e) => setF({ ...f, title: e.target.value })} />
          </Field>
          <div className="dates">
            <Field label="시작">
              <input
                type="datetime-local"
                value={f.startsAt}
                onChange={(e) => setF({ ...f, startsAt: e.target.value })}
              />
            </Field>
            <Field label="끝">
              <input
                type="datetime-local"
                value={f.endsAt}
                onChange={(e) => setF({ ...f, endsAt: e.target.value })}
              />
            </Field>
          </div>
          <Field label="장소">
            <input value={f.location} onChange={(e) => setF({ ...f, location: e.target.value })} />
          </Field>
          <Field label="참석자">
            <MemberPick value={guests} onChange={setGuests} />
          </Field>
          <label>
            <input
              type="checkbox"
              checked={f.minutes}
              onChange={(e) => setF({ ...f, minutes: e.target.checked })}
            />{" "}
            회의록 문서를 만들고 참석자에게 편집 권한 부여
          </label>
          <Attempt
            action={async () => {
              await post("/calendar/events", { ...f, calendarId: Number(f.calendarId), attendees: guests });
              setF({ ...f, title: "" });
              events.reload();
            }}
          >
            추가
          </Attempt>
          <p className="muted">개인 캘린더가 없으면 먼저 만드세요.</p>
          <Attempt
            className="ghost"
            action={async () => {
              await post("/calendar/calendars", { kind: "personal", name: "내 캘린더" });
              cals.reload();
            }}
          >
            내 캘린더 만들기
          </Attempt>
        </div>
      </div>
    </>
  );
}

export function Contacts({ me }: { me: Me }) {
  const list = useLoad<any[]>(() => get("/contacts"));
  const [f, setF] = useState({ name: "", organization: "", email: "", phone: "", memo: "", shared: false });
  return (
    <>
      <h2>연락처</h2>
      <Err text={list.error} />
      <div className="grid contacts">
        <div className="card">
          <h3>연락처 목록</h3>
          <table>
            <tbody>
              {(list.data ?? []).map((c) => (
                <tr key={c.id}>
                  <td>
                    {c.name}
                    {c.shared ? <span className="badge">공유</span> : null}
                  </td>
                  <td>{c.organization}</td>
                  <td>{c.email}</td>
                  <td>{c.phone}</td>
                  <td>
                    {c.owner_id === me.member.id && (
                      <DeleteButton
                        path={"/contacts/" + c.id}
                        question={c.name + " 연락처를 삭제할까요?"}
                        onDeleted={list.reload}
                      />
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {(list.data ?? []).length === 0 && <Empty />}
        </div>
        <div className="card">
          <h3>연락처 추가</h3>
          {(["name", "organization", "email", "phone", "memo"] as const).map((k) => (
            <Field
              key={k}
              label={{ name: "이름", organization: "소속", email: "이메일", phone: "전화", memo: "메모" }[k]}
            >
              <input value={f[k]} onChange={(e) => setF({ ...f, [k]: e.target.value })} />
            </Field>
          ))}
          <label>
            <input type="checkbox" checked={f.shared} onChange={(e) => setF({ ...f, shared: e.target.checked })} />{" "}
            모두에게 공유
          </label>
          <br />
          <br />
          <Attempt
            action={async () => {
              await post("/contacts", f);
              setF({ name: "", organization: "", email: "", phone: "", memo: "", shared: false });
              list.reload();
            }}
          >
            저장
          </Attempt>
        </div>
      </div>
    </>
  );
}
