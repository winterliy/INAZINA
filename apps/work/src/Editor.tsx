import { useState, useEffect } from "react";
import { EditorContent, useEditor } from "@tiptap/react";
import StarterKit from "@tiptap/starter-kit";
import Collaboration from "@tiptap/extension-collaboration";
import * as Y from "yjs";
import { post, get, api, errorText } from "./api.ts";
import { Attempt, Err, useLoad, when } from "./ui.tsx";
import { Pick } from "./Tools.tsx";
const encode = (bytes: Uint8Array) => {
  let s = "";
  for (const v of bytes) s += String.fromCharCode(v);
  return btoa(s);
};
const decode = (s: string) => Uint8Array.from(atob(s), (v) => v.charCodeAt(0));
const plain = (s: string) => ({
  type: "doc",
  content: s.split("\n").map((text) => ({ type: "paragraph", content: text ? [{ type: "text", text }] : [] })),
});
const parse = (s: string) => {
  try {
    const v = JSON.parse(s);
    if (v.type === "doc") return v;
  } catch {}
  return plain(s);
};
const textOf = (v: any): string => v.text ?? v.content?.map(textOf).join(v.type === "doc" ? "\n" : "") ?? "";
export default function Editor({
  doc,
  docs,
  mine,
  reload,
}: {
  doc: any;
  docs: any[];
  mine: boolean;
  reload: () => void;
}) {
  const [ydoc, ready] = useState<Y.Doc>(),
    [error, fail] = useState("");
  const url = "/docs/" + doc.id + "/sync";
  const edit = doc.permission === "edit";
  useEffect(() => {
    let live = true,
      revision = 0,
      sending = false,
      dirty = false,
      initialized = false;
    const y = new Y.Doc();
    const sync = async () => {
      if (sending) return;
      sending = true;
      const write = dirty;
      dirty = false;
      let success = false;
      try {
        const data = await post(url, { revision, update: write ? encode(Y.encodeStateAsUpdate(y)) : undefined });
        revision = data.revision;
        if (data.payload) {
          Y.applyUpdate(y, decode(data.payload), "remote");
          if (live) ready(y);
        }
        success = true;
        if (live) fail("");
      } catch (e) {
        dirty ||= write;
        if (live) fail(errorText(e));
      } finally {
        sending = false;
        if (dirty && success) void sync();
      }
    };
    const change = (_: unknown, origin: unknown) => {
      if (edit && origin !== "remote") {
        dirty = true;
        void sync();
      }
    };
    async function init() {
      let data = await post(url, {});
      if (!data.payload) {
        const seed = new Y.Doc(),
          root = seed.getXmlFragment("default");
        for (const line of textOf(parse(doc.content)).split("\n")) {
          const p = new Y.XmlElement("paragraph");
          root.push([p]);
          if (line) {
            const t = new Y.XmlText();
            p.push([t]);
            t.insert(0, line);
          }
        }
        if (edit) data = await post(url, { init: true, update: encode(Y.encodeStateAsUpdate(seed)) });
        else {
          if (live) {
            ready(seed);
            initialized = true;
          }
          return;
        }
      }
      if (!live) return;
      revision = data.revision;
      Y.applyUpdate(y, decode(data.payload), "remote");
      y.on("update", change);
      initialized = true;
      ready(y);
    }
    void init().catch((e) => fail(errorText(e)));
    const timer = setInterval(() => {
      if (initialized) void sync();
    }, 1200);
    return () => {
      live = false;
      clearInterval(timer);
      y.off("update", change);
      if (dirty) void sync();
    };
  }, [url, edit]);
  return (
    <>
      <Err text={error} />
      {ydoc && <Blocks key={ydoc.guid} ydoc={ydoc} doc={doc} docs={docs} mine={mine} reload={reload} />}
    </>
  );
}
function Blocks({ ydoc, doc, docs, mine, reload }: any) {
  const edit = doc.permission === "edit";
  const editor = useEditor({
    extensions: [
      StarterKit.configure({ undoRedo: false, link: false }),
      Collaboration.configure({ document: ydoc }),
    ],
    editable: edit,
  });
  const [folder, set] = useState(doc.folder ?? ""),
    [parent, move] = useState(doc.parent_doc ?? "");
  const [history, show] = useState(false),
    [v, select] = useState("");
  const versions = useLoad<any[]>(
    () => (history ? get("/docs/" + doc.id + "/versions") : Promise.resolve([])),
    [history, doc.version],
  );
  const old = versions.data?.find((r) => String(r.version) === v);
  if (!editor) return null;
  return (
    <>
      {edit && (
        <div className="row format">
          <button onClick={() => editor.chain().focus().toggleHeading({ level: 2 }).run()}>제목</button>
          <button onClick={() => editor.chain().focus().toggleBold().run()}>
            <b>굵게</b>
          </button>
          <button onClick={() => editor.chain().focus().toggleItalic().run()}>
            <i>기울임</i>
          </button>
          <button onClick={() => editor.chain().focus().toggleBulletList().run()}>목록</button>
          <button onClick={() => editor.chain().focus().toggleBlockquote().run()}>인용</button>
          <button onClick={() => editor.chain().focus().toggleCodeBlock().run()}>코드</button>
        </div>
      )}
      <EditorContent editor={editor} />
      <div className="row">
        {edit && (
          <Attempt
            action={async () => {
              try {
                await api("PUT", "/docs/" + doc.id, {
                  content: JSON.stringify(editor.getJSON()),
                  baseVersion: doc.version,
                });
              } finally {
                reload();
              }
            }}
          >
            버전 저장
          </Attempt>
        )}
        <button className="ghost" onClick={() => show(!history)}>
          변경 이력
        </button>
      </div>
      {history && (
        <>
          <Pick
            label="비교할 버전"
            value={v}
            set={select}
            items={[
              ["", "선택"],
              ...(versions.data ?? []).map((x) => [
                x.version,
                "v" + x.version + " · " + x.edited_by + " · " + when(x.edited_at),
              ]),
            ]}
          />
          {old && (
            <>
              <div className="grid">
                <div className="prose">
                  v{v}
                  <hr />
                  {textOf(parse(old.content))}
                </div>
                <div className="prose">
                  현재
                  <hr />
                  {editor.getText()}
                </div>
              </div>
              {edit && (
                <button
                  className="ghost"
                  onClick={() => {
                    if (confirm("공동 편집 내용을 이 버전으로 복원할까요?"))
                      editor.commands.setContent(parse(old.content));
                  }}
                >
                  복원
                </button>
              )}
            </>
          )}
        </>
      )}
      {mine && (
        <details>
          <summary>폴더와 상위 문서</summary>
          <input placeholder="폴더 이름" value={folder} onChange={(e) => set(e.target.value)} />
          <Pick
            label="상위 문서"
            value={parent}
            set={move}
            items={[
              ["", "최상위"],
              ...docs
                .filter((d: any) => d.id !== doc.id && d.owner_id === doc.owner_id)
                .map((d: any) => [d.id, d.title]),
            ]}
          />
          <Attempt
            action={async () => {
              await api("PATCH", "/docs/" + doc.id + "/location", { folder, parent });
              reload();
            }}
          >
            이동
          </Attempt>
        </details>
      )}
    </>
  );
}
