import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { del, errorText } from "./api.ts";

export function useLoad<T>(loader: () => Promise<T>, deps: unknown[] = []) {
  const [data, setData] = useState<T>();
  const [error, setError] = useState("");
  const request = useRef(0);
  const reload = useCallback(() => {
    const token = ++request.current;
    loader()
      .then((d) => {
        if (token === request.current) {
          setData(d);
          setError("");
        }
      })
      .catch((e) => {
        if (token === request.current) setError(errorText(e));
      });
  }, deps);
  useEffect(() => {
    reload();
    return () => {
      request.current++;
    };
  }, [reload]);
  return { data, error, reload };
}

export function Attempt({
  action,
  children,
  className,
  disabled,
}: {
  disabled?: boolean;
  action: () => Promise<unknown>;
  children: ReactNode;
  className?: string;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  return (
    <>
      <button
        className={className}
        disabled={busy || disabled}
        onClick={async () => {
          setBusy(true);
          setError("");
          try {
            await action();
          } catch (e) {
            setError(errorText(e));
          } finally {
            setBusy(false);
          }
        }}
      >
        {children}
      </button>
      {error && <span className="err"> {error}</span>}
    </>
  );
}
export const Err = ({ text }: { text: string }) => (text ? <p className="err">{text}</p> : null);
export const Empty = ({ text = "비어 있습니다." }: { text?: string }) => <p className="muted">{text}</p>;
export const when = (value?: string | null) => (value ? value.slice(0, 16).replace("T", " ") : "");
export function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <label className="field">
      <span>{label}</span>
      {children}
    </label>
  );
}

export function DeleteButton({
  path,
  question,
  onDeleted,
  label = "삭제",
}: {
  path: string;
  question: string;
  onDeleted: () => void;
  label?: string;
}) {
  return (
    <Attempt
      key={path}
      className="remove"
      action={async () => {
        if (!window.confirm(question)) return;
        await del(path);
        onDeleted();
      }}
    >
      {label}
    </Attempt>
  );
}
