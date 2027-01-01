import { Recent } from "./Recent.tsx";
import { AuthScene } from "../../shared/AuthScene.tsx";
import "../../shared/auth.css";
import { Search, Tools, tools } from "./Tools.tsx";
import { Logo } from "../../shared/Logo.tsx";
import { useEffect, useState } from "react";
import { workApi, ApiError, errorText, get, post } from "./api.ts";
import { Attempt, Err, Field, useLoad } from "./ui.tsx";
import { Calendar, Chat, Contacts, Home, Mail, type Me } from "./pages1.tsx";
import { Approvals, Boards, Docs, Drive } from "./pages2.tsx";
import { Attendance, Org, Projects } from "./pages3.tsx";

const pages = [
  ["home", "홈"],
  ["mail", "내부 메일"],
  ["chat", "메신저"],
  ["calendar", "캘린더"],
  ["drive", "드라이브"],
  ["docs", "문서"],
  ["approvals", "전자결재"],
  ["boards", "게시판/공지"],
  ["projects", "프로젝트/업무"],
  ["attendance", "근태/휴가"],
  ["contacts", "연락처"],
  ["org", "계정/조직"],
  ...tools,
] as const;

const icons = [
  "M3 10 12 3l9 7v11h-6v-7H9v7H3Z",
  "M2 5h20v14H2ZM2 6l10 8L22 6",
  "M4 17Q1 14 2 10C4 0 22 2 22 11Q22 21 9 19L3 22Z",
  "M3 5h18v16H3ZM3 10h18M7 3v4m10-4v4M8 15h2",
  "M2 5h8l2 3h10v12H2ZM2 11h20",
  "M5 2h9l5 5v15H5ZM9 11h6m-6 5h6",
  "M4 3h16v18H4ZM8 12l3 3 5-6",
  "M3 9h5l12-5v16L8 15H3ZM8 15l2 6H6l-1-6",
  "M3 6l2 2 4-5m3 3h9M3 16l2 2 4-5m3 3h9",
  "M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M12 6v6l4 2",
  "M16 8a4 4 0 1 1-8 0 4 4 0 1 1 8 0M4 21C4 13 20 13 20 21Z",
  "M9 2h6v6H9ZM12 8v5M5 16v-3h14v3M2 16h6v6H2Zm14 0h6v6h-6Z",
  "M12 6Q7 3 2 5v14q5-2 10 1 5-3 10-1V5q-5-2-10 1v14",
  "M5 3H19V21H5ZM8 8h8M8 12h8M8 16h4",
  "M2 7l10-5 10 5v10l-10 5-10-5ZM2 7l10 5 10-5M12 12v10",
  "M3 5H21V19H3ZM3 10H21M7 15h3",
  "M14 2L4 14h7l-1 8 10-12h-7Z",
  "M12 2l9 4v6q-1 7-9 10-8-3-9-10V6ZM8 12l3 3 5-6",
  "M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7m4-7v7",
  "M3 6h5m4 0h9M3 18h9m4 0h5M8 4h4v4H8ZM12 16h4v4h-4Z",
];

function WorkspaceLogo({ onHome }: { onHome?: () => void }) {
  return (
    <a className="workspace-logo" href="#home" aria-label="INAZINA Workspace 홈" onClick={onHome}>
      <Logo />
      <span>Workspace</span>
    </a>
  );
}

function Login({ done }: { done: () => void }) {
  const [joining, setJoining] = useState(false);
  const [f, setF] = useState({ id: "", password: "", name: "", code: "" });
  const set = (k: keyof typeof f) => (e: { target: { value: string } }) => setF({ ...f, [k]: e.target.value });
  const switchMode = (join: boolean) => {
    setJoining(join);
    setF({ ...f, password: "", code: "" });
  };
  const [busy, pending] = useState(false),
    [error, fail] = useState(""),
    [show, reveal] = useState(false);
  return (
    <main className="auth-shell">
      <aside className="auth-visual" aria-hidden="true">
        <AuthScene />
      </aside>
      <section className="auth-panel" aria-labelledby="auth-title">
        <WorkspaceLogo
          onHome={() => {
            switchMode(false);
            fail("");
            reveal(false);
          }}
        />
        <div className="auth-body">
          <h1 id="auth-title">{joining ? "초대 가입" : "다시 만나서 반갑습니다"}</h1>
          <form
            className="auth-form"
            onSubmit={async (e) => {
              e.preventDefault();
              if (busy) return;
              pending(true);
              fail("");
              try {
                if (joining) await post("/auth/signup", { ...f, id: f.id.trim().toLowerCase() });
                else await post("/auth/login", { id: f.id, password: f.password });
                done();
              } catch (e) {
                fail(errorText(e));
              } finally {
                pending(false);
              }
            }}
          >
            <label>
              <span>아이디</span>
              <input
                value={f.id}
                onChange={set("id")}
                autoComplete="username"
                autoCapitalize="none"
                placeholder="아이디"
                required
              />
            </label>
            {joining && (
              <label>
                <span>이름</span>
                <input value={f.name} onChange={set("name")} maxLength={80} required />
              </label>
            )}
            <label>
              <span>{joining ? "비밀번호 (10자 이상)" : "비밀번호"}</span>
              <span className="auth-secret">
                <input
                  type={show ? "text" : "password"}
                  value={f.password}
                  onChange={set("password")}
                  autoComplete={joining ? "new-password" : "current-password"}
                  placeholder="비밀번호"
                  required
                />
                <button
                  type="button"
                  className="auth-eye"
                  aria-label={show ? "비밀번호 숨기기" : "비밀번호 보기"}
                  aria-pressed={show}
                  onClick={() => reveal(!show)}
                >
                  <svg
                    width="20"
                    height="20"
                    viewBox="0 0 24 24"
                    stroke="currentColor"
                    fill="none"
                    strokeWidth="1.7"
                  >
                    <path d="M2 12Q12 -3 22 12Q12 27 2 12Z" />
                    <circle cx="12" cy="12" r="3" />
                    {show && <path d="M3 3L21 21" />}
                  </svg>
                </button>
              </span>
            </label>
            {joining && (
              <label>
                <span>초대 코드</span>
                <input value={f.code} onChange={set("code")} autoComplete="off" required />
              </label>
            )}
            <Err text={error} />
            <button className="auth-primary" disabled={busy}>
              {joining ? "가입하고 입장" : "로그인"}
            </button>
          </form>
          <button
            type="button"
            disabled={busy}
            className="auth-link auth-switch"
            onClick={() => {
              switchMode(!joining);
              fail("");
              reveal(false);
            }}
          >
            {joining ? "로그인으로 돌아가기" : "초대 가입"}
          </button>
        </div>
      </section>
    </main>
  );
}

function ForceChange({ done }: { done: () => void }) {
  const [cur, setCur] = useState("");
  const [next, setNext] = useState("");
  return (
    <main className="auth">
      <div className="card">
        <h2>비밀번호를 바꿔 주세요</h2>
        <p className="muted">임시 비밀번호로 로그인했습니다. 새 비밀번호를 정해야 계속 쓸 수 있습니다.</p>
        <Field label="현재(임시) 비밀번호">
          <input
            type="password"
            value={cur}
            onChange={(e) => setCur(e.target.value)}
            autoComplete="current-password"
          />
        </Field>
        <Field label="새 비밀번호(10자 이상)">
          <input
            type="password"
            value={next}
            onChange={(e) => setNext(e.target.value)}
            autoComplete="new-password"
          />
        </Field>
        <Attempt
          action={async () => {
            await post("/auth/password", { current: cur, next });
            done();
          }}
        >
          변경
        </Attempt>
      </div>
    </main>
  );
}

export function App() {
  const [me, setMe] = useState<Me | "none" | undefined>();
  const [error, setError] = useState<{ message: string; network?: boolean }>();
  const load = (afterLogin = false) =>
    get<Me>("/me")
      .then(setMe)
      .catch((e) => {
        if (e instanceof ApiError && e.status === 401) {
          if (afterLogin) setError({ message: "로그인 쿠키를 저장할 수 없습니다. 이 사이트의 쿠키 설정을 확인해 주세요." });
          else setMe("none");
        } else setError({ message: errorText(e), network: e instanceof TypeError });
      });
  useEffect(() => {
    void load();
  }, []);
  if (error)
    return (
      <main className="auth-shell">
        <aside className="auth-visual" aria-hidden="true"><AuthScene /></aside>
        <section className="auth-panel" aria-labelledby="connection-title">
          <WorkspaceLogo onHome={() => location.reload()} />
          <div className="auth-body">
            <h1 id="connection-title">Workspace에 연결할 수 없습니다</h1>
            <div className="auth-form">
              <p role="alert">{error.message}</p>
              {error.network && (
                <p>이 기기에서 Tailscale을 사용한다면 브라우저의 사이트 설정에서 로컬 네트워크 접근을 허용해 주세요. 문제가 계속되면 서버가 켜져 있는지 확인해 주세요.</p>
              )}
              <button type="button" className="auth-primary" onClick={() => location.reload()}>다시 연결</button>
            </div>
          </div>
        </section>
      </main>
    );
  if (!me)
    return (
      <main>
        <p className="muted">불러오는 중…</p>
      </main>
    );
  if (me === "none") return <Login done={() => void load(true)} />;
  if (me.member.mustChange) return <ForceChange done={() => void load()} />;
  return (
    <Workspace
      me={me}
      onLogout={() => {
        setMe("none");
      }}
    />
  );
}

function Workspace({ me: first, onLogout }: { me: Me; onLogout: () => void }) {
  const current = () => pages.find(([key]) => key === location.hash.slice(1).split("/")[0])?.[0] ?? "home";
  const [page, setPage] = useState(current);
  const [route, setRoute] = useState(location.hash);
  const [search, find] = useState(false),
    [fold, collapse] = useState(false);
  const [menu, context] = useState("");
  const storage = "workspace-" + first.member.id;
  const [pins, pin] = useState<string[]>(() => JSON.parse(localStorage.getItem(storage + "pins") ?? "[]"));
  const [recent, visit] = useState<string[]>(() => JSON.parse(localStorage.getItem(storage + "recent") ?? "[]"));
  useEffect(() => {
    const keys = (e: KeyboardEvent) => {
      if (e.key === "Escape") { context(""); if ((e.target as HTMLElement).matches("dialog input[type=search]")) {e.preventDefault();find(false)} }
      if (!(e.metaKey || e.ctrlKey)) return;
      if (e.key.toLowerCase() === "k") {
        e.preventDefault();
        find(true);
      }
      if (e.key.toLowerCase() === "b" && !(e.target as HTMLElement).isContentEditable) {
        e.preventDefault();
        collapse((v) => !v);
      }
    };
    window.addEventListener("keydown", keys);
    return () => window.removeEventListener("keydown", keys);
  }, []);
  useEffect(() => {
    if (page !== "home") visit((old) => [page, ...old.filter((x) => x !== page)].slice(0, 4));
  }, [page]);
  useEffect(() => {
    localStorage.setItem(storage + "pins", JSON.stringify(pins));
    localStorage.setItem(storage + "recent", JSON.stringify(recent));
  }, [pins, recent, storage]);
  const [open, setOpen] = useState(false);
  useEffect(() => {
    const sync = () => {
      setRoute(location.hash); find(false);
      setPage(current());
      setOpen(false);
      window.scrollTo(0, 0);
    };
    window.addEventListener("hashchange", sync);
    return () => window.removeEventListener("hashchange", sync);
  }, []);
  const me = { data: first };
  const home = useLoad<any>(() => get("/home"), [page]);
  useEffect(() => {
    const stream = new EventSource(workApi + "/updates", { withCredentials: true });
    const refresh = () => {
      home.reload();
      window.dispatchEvent(new Event("workspace-update"));
    };
    stream.onmessage = refresh;
    const fallback = setInterval(refresh, 30000);
    return () => {
      clearInterval(fallback);
      stream.close();
    };
  }, [home.reload]);
  const go = (p: string) => {
    setOpen(false);
    location.hash = p;
  };
  const badge: Record<string, number> = {
    mail: home.data?.unreadMail ?? 0,
    approvals: home.data?.pendingApprovals ?? 0,
  };
  const visible = pages.filter(
    ([k]) => first.member.role === "admin" || (!["admin", "automation"].includes(k) && !first.denied?.includes(k)),
  );
  const shortcuts = (keys: string[]) =>
    keys
      .map((k) => visible.find(([key]) => key === k))
      .filter(Boolean)
      .map((v) => (
        <button className="ghost" key={v![0]} onClick={() => go(v![0])}>
          {v![1]}
        </button>
      ));
  return (
    <div className={fold ? "shell folded" : "shell"} onClick={() => context("")}>
      {search && <Search close={() => find(false)} me={first} />}
      <nav aria-label="업무 메뉴" className={open ? "open" : ""}>
        <h1>
          <WorkspaceLogo
            onHome={() => {
              setOpen(false);
              window.scrollTo(0, 0);
            }}
          />
          <button className="menu" aria-expanded={open} onClick={() => setOpen(!open)}>
            {open ? "닫기" : "메뉴"}
          </button>
        </h1>
        <button
          className="searchbar"
          onClick={() => {
            find(true);
            setOpen(false);
          }}
        >
          통합 검색 <small>⌘ K</small>
        </button>
        {pins.length > 0 && <div className="pins">{shortcuts(pins)}</div>}
        {visible.map(([key, label]) => (
          <button
            onContextMenu={(e) => {
              e.preventDefault();
              context(key);
            }}
            title={label}
            data-item={key}
            key={key}
            aria-current={page === key ? "page" : undefined}
            className={page === key ? "on" : ""}
            onClick={() => go(key)}
          >
            <svg
              width="22"
              height="22"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="1.8"
              strokeLinejoin="round"
              strokeLinecap="round"
              aria-hidden="true"
            >
              <path d={icons[pages.findIndex(([k]) => k === key)]} />
            </svg>
            {label}
            {badge[key] ? <span className="badge new">{badge[key]}</span> : null}
          </button>
        ))}
        <div className="me">
          <div>
            <strong>{me.data.member.name}</strong>
            <br />
            {me.data.member.role === "admin" ? "관리자" : "멤버"}
          </div>
          <Attempt
            className="ghost"
            action={async () => {
              await post("/auth/logout");
              onLogout();
            }}
          >
            로그아웃
          </Attempt>
        </div>
      </nav>
      <main>
        <div className="row quick">
          <button className="ghost fold" onClick={() => collapse(!fold)}>
            {fold ? "메뉴 펼치기" : "메뉴 접기"}
          </button>
          <button className="ghost" onClick={() => find(true)}>
            검색
          </button>
          <button
            className="ghost"
            onClick={() => pin(pins.includes(page) ? pins.filter((v) => v !== page) : [page, ...pins])}
          >
            {pins.includes(page) ? "★ 즐겨찾기 해제" : "☆ 즐겨찾기"}
          </button>
          <button className="ghost" onClick={() => go("home")}>
            알림 {home.data?.notifications?.filter((n: any) => !n.read_at).length || 0}
          </button>
        </div>
        {menu && (
          <div className="context">
            <button onClick={() => pin(pins.includes(menu) ? pins.filter((v) => v !== menu) : [menu, ...pins])}>
              {visible.find((v) => v[0] === menu)?.[1]} · 즐겨찾기 {pins.includes(menu) ? "해제" : "추가"}
            </button>
            <button className="ghost" onClick={() => window.open("#" + menu, "_blank", "noopener")}>
              새 탭
            </button>
          </div>
        )}
        {page === "home" && recent.length > 0 && (
          <div className="row quick">
            <small>최근 방문</small>
            {shortcuts(recent)}
          </div>
        )}
        <div className="current-view" key={route}>
          {!visible.some(([k]) => k === page) ? (
            <Err text="이 메뉴에 접근할 권한이 없습니다." />
          ) : (
            <>
              {tools.some(([k]) => k === page) && <Tools page={page} me={first} />}
              {page === "home" && <Home go={go} />}
              {page === "mail" && <Mail />}
              {page === "chat" && <Chat me={me.data} />}
              {page === "calendar" && <Calendar me={me.data} />}
              {page === "drive" && <Drive me={first} />}
              {page === "docs" && <Docs me={me.data} />}
              {page === "approvals" && <Approvals me={me.data} />}
              {page === "boards" && <Boards me={me.data} />}
              {page === "projects" && <Projects me={me.data} />}
              {page === "attendance" && <Attendance me={me.data} />}
              {page === "contacts" && <Contacts me={first} />}
              {page === "org" && <Org me={me.data} onLeft={onLogout} />}
            </>
          )}
        </div>
        <Recent uid={first.member.id} home={page === "home"} />
      </main>
    </div>
  );
}
