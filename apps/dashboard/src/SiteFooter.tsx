import type { ReactNode } from "react";
import { Logo } from "../../shared/Logo";
import { appUrl } from "../../shared/api";
import { footerBar, footerColumns } from "./footerLinks";
import { NAV_GROUPS } from "./nav";

/** Admin console only: the server states (left of the bottom row) and every console tab by group (shortcuts). */
export type FooterConsole = { connected: boolean; labels: Map<string, string>; onPage: (page: string) => void };

/** The one foot of the console: shortcuts to the tabs, the link columns, and the bottom row (states or copyright on the left, contact and policies on the right). */
export function SiteFooter({ console: admin }: { console?: FooterConsole }) {
  const columns = footerColumns(appUrl("hts"), appUrl("hts", "/board"));
  const external = (href: string) => href.startsWith("http") ? { target: "_blank", rel: "noopener noreferrer" } : {};
  const dot = admin?.connected ? "sv ok" : "sv";
  const port = (number: number) => `${location.protocol}//${location.hostname}:${number}/`;
  const server = (label: string, number: number | undefined, text: string): ReactNode => number
    ? <a className={dot} href={port(number)} target="_blank" rel="noopener noreferrer" aria-label={`${text} ${number} 열기`}><i />{label} <em>:{number}</em></a>
    : <span className={dot}><i />{label}</span>;
  return <footer className="site-foot" aria-label="사이트 안내">
    {admin && <nav className="site-foot-tabs" aria-label="콘솔 바로가기">
      <p className="site-foot-lab">콘솔 바로가기</p>
      <div className="idx">{NAV_GROUPS.map((group) => <div key={group.id}><h2>{group.label}</h2>
        {group.pages.filter((id) => admin.labels.has(id)).map((id) => <a key={id} className="link-out" href={`#${id}`} onClick={(event) => { event.preventDefault(); admin.onPage(id); }}>{admin.labels.get(id)}</a>)}
        {group.external && <a className="link-out" href={group.external.hash} target="_blank" rel="noopener noreferrer">{group.external.label}</a>}</div>)}</div>
    </nav>}
    <div className="site-foot-main">
      <div className="site-foot-brand">
        <p className="site-foot-mark"><span aria-hidden="true">©</span><Logo className="site-foot-logo" title="INAZINA" /></p>
      </div>
      <nav className="site-foot-cols" aria-label="바로가기">
        {columns.map((column) => <div key={column.title}>
          <h2>{column.title}</h2>
          <ul>{column.links.map((link) => <li key={link.label}><a href={link.href} {...external(link.href)}>{link.label}</a></li>)}</ul>
        </div>)}
      </nav>
    </div>
    <div className="site-foot-bar">
      {admin
        ? <div className="site-foot-status" aria-label="서버 상태">{server("웹 API", 4312, "API 서버")}{server("Python 서버", 4313, "데이터 서비스")}{server("SQL 서버", undefined, "")}</div>
        : <small>© INAZINA</small>}
      <nav aria-label="약관과 정책">{footerBar().map((link) => <a key={link.label} href={link.href} {...external(link.href)}>{link.label}</a>)}</nav>
    </div>
  </footer>;
}
