// The app hosts' session cookie (naru, console): a signed, expiring value, dropped when the browser closes.
// The expiry is fixed when the person signs in; nothing renews it except signing in again.
import { createHmac, timingSafeEqual } from "node:crypto";

export const sessionCookie = "inazina_session";
export const sessionSeconds = 43_200;
// `by`: the administrator who signed in as this country or company account ($login on the web); authVersion is then theirs.
export type SessionPayload = { kind: "session"; userId: string; exp: number; authVersion?: number; by?: string };

export function createSessions(secret: string, secureCookies: boolean, now: () => number = () => Math.floor(Date.now() / 1000)) {
  const secure = secureCookies ? "; Secure" : "";
  const mac = (body: string) => createHmac("sha256", secret).update(body).digest();
  return {
    // `exp`: pass the current session's expiry when reissuing, so switching accounts or changing a password never extends a login.
    header(userId: string, authVersion: number, by?: string, exp: number = now() + sessionSeconds): string {
      const payload: SessionPayload = { kind: "session", userId, authVersion, ...(by ? { by } : {}), exp };
      const body = Buffer.from(JSON.stringify(payload)).toString("base64url");
      return `${sessionCookie}=${encodeURIComponent(`${body}.${mac(body).toString("base64url")}`)}; HttpOnly; SameSite=Lax; Path=/${secure}`;
    },
    clear: (): string => `${sessionCookie}=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0${secure}`,
    read(value: string | undefined): SessionPayload | undefined {
      const [body, signature] = (value ?? "").split(".");
      if (!body || !signature) return undefined;
      const expected = mac(body);
      const actual = Buffer.from(signature, "base64url");
      if (actual.length !== expected.length || !timingSafeEqual(actual, expected)) return undefined;
      try {
        const result = JSON.parse(Buffer.from(body, "base64url").toString("utf8")) as SessionPayload;
        return result.kind === "session" && result.exp > now() ? result : undefined;
      } catch { return undefined; }
    },
  };
}

// Leaving a country or company account returns to the administrator only while that delegated session would itself still be
// accepted: same credential version (no password change or logout since) and still an administrator.
export function mayReturnToAdmin(session: SessionPayload, admin: { role: string; authVersion: number } | undefined): boolean {
  return Boolean(session.by) && admin?.role === "admin" && admin.authVersion === session.authVersion;
}
