import type { ReactNode } from "react";
import { Logo } from "../../shared/Logo";
import { appUrl } from "../../shared/api";
import { footerBar, footerColumns } from "./footerLinks";
import { NAV_GROUPS } from "./nav";

/** Admin console only: the server states (bottom row, next to the wordmark) and every console tab by group. */
export type FooterConsole = { connected: boolean; labels: Map<string, string>; onPage: (page: string) => void };

/** The one foot of the console. One row of columns: the console's tabs (admin console), then services, support, terms and policies.
 *  Along the bottom: the wordmark and the server states on the left, contact and the policies on the right. */
export function SiteFooter({ console: admin }: { console?: FooterConsole }) {
  const columns = footerColumns(appUrl("hts"), appUrl("hts", "/board"));
  const outside = (href: string) => href.startsWith("http");
  const external = (href: string) => outside(href) ? { target: "_blank", rel: "noopener noreferrer" } : {};
  const dot = admin?.connected ? "sv ok" : "sv";
  const port = (number: number) => `${location.protocol}//${location.hostname}:${number}/`;
  const server = (label: string, number: number | undefined, text: string): ReactNode => number
    ? <a className={dot} href={port(number)} target="_blank" rel="noopener noreferrer" aria-label={`${text} ${number} 열기`}><i />{label} <em>:{number}</em></a>
    : <span className={dot}><i />{label}</span>;
  const tabGroups = admin ? NAV_GROUPS : [];
  const count = tabGroups.length + columns.length;
  return <footer className="site-foot" aria-label="사이트 안내">
    <nav className="site-foot-cols" aria-label="바로가기" style={{ "--cols": count } as React.CSSProperties}>
      {tabGroups.map((group) => <div key={group.id}><h2>{group.label}</h2>
        {group.pages.filter((id) => admin!.labels.has(id)).map((id) => <a key={id} className="link-out" href={`#${id}`} onClick={(event) => { event.preventDefault(); admin!.onPage(id); }}>{admin!.labels.get(id)}</a>)}
        {group.external && <a className="link-out" href={group.external.hash} target="_blank" rel="noopener noreferrer">{group.external.label}</a>}</div>)}
      {columns.map((column) => <div key={column.title}><h2>{column.title}</h2>
        {column.links.map((link) => <a key={link.label} className={outside(link.href) ? "link-out" : undefined} href={link.href} {...external(link.href)}>{link.label}</a>)}</div>)}
    </nav>
    <div className="site-foot-bar">
      <div className="site-foot-left">
        <Logo className="site-foot-logo" title="INAZINA" />
        {admin && <div className="site-foot-status" aria-label="서버 상태">{server("웹 API", 4312, "API 서버")}{server("Python 서버", 4313, "데이터 서비스")}{server("SQL 서버", undefined, "")}</div>}
      </div>
      <nav aria-label="약관과 정책">{footerBar().map((link) => <a key={link.label} href={link.href} {...external(link.href)}>{link.label}</a>)}</nav>
    </div>
  </footer>;
}
