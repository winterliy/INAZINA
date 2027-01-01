import { useMemo, useState } from "react";
import { Marked } from "marked";
import DOMPurify from "dompurify";
import "./wiki.css";

const markdown = new Marked({
  gfm: true,
  breaks: true,
  renderer: {
    html({ text }) {
      return text.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
    },
  },
});

function render(source: string) {
  const html = markdown.parse(source, { async: false });
  const fragment = DOMPurify.sanitize(html, {
    RETURN_DOM_FRAGMENT: true,
    ALLOWED_TAGS: [
      "p",
      "br",
      "hr",
      "strong",
      "em",
      "del",
      "a",
      "img",
      "pre",
      "code",
      "blockquote",
      "h1",
      "h2",
      "h3",
      "h4",
      "h5",
      "h6",
      "ul",
      "ol",
      "li",
      "input",
      "table",
      "thead",
      "tbody",
      "tr",
      "td",
      "th",
    ],
    ALLOWED_ATTR: ["href", "src", "alt", "title", "start", "align", "checked", "disabled", "type"],
    ALLOW_DATA_ATTR: false,
  });
  if (!fragment) return "";
  fragment.querySelectorAll("input").forEach((input) => {
    input.type = "checkbox";
    input.disabled = true;
  });
  fragment.querySelectorAll("a[href]").forEach((link) => {
    link.setAttribute("rel", "noreferrer noopener");
    link.setAttribute("target", "_blank");
  });
  fragment.querySelectorAll("img").forEach((img) => {
    img.referrerPolicy = "no-referrer";
    img.loading = "lazy";
  });
  const wrapper = document.createElement("div");
  wrapper.append(fragment);
  return wrapper.innerHTML;
}

export function WikiBody({ source }: { source: string }) {
  const html = useMemo(() => render(source), [source]);
  return <div className="wiki-body" dangerouslySetInnerHTML={{ __html: html }} />;
}

export function WikiEditor({ value, change }: { value: string; change: (value: string) => void }) {
  const [preview, setPreview] = useState(false);
  return (
    <div className="wiki-editor">
      <div className="row">
        <button
          type="button"
          className={preview ? "ghost" : ""}
          aria-pressed={!preview}
          onClick={() => setPreview(false)}
        >
          Markdown 작성
        </button>
        <button
          type="button"
          className={preview ? "" : "ghost"}
          aria-pressed={preview}
          onClick={() => setPreview(true)}
        >
          미리보기
        </button>
      </div>
      {preview ? (
        value ? (
          <WikiBody source={value} />
        ) : (
          <p className="muted">미리 볼 내용이 없습니다.</p>
        )
      ) : (
        <textarea
          aria-label="Markdown 본문"
          maxLength={50000}
          value={value}
          onChange={(e) => change(e.target.value)}
          placeholder={"## 제목\n\n**강조**와 [링크](https://example.com)\n\n- [ ] 할 일"}
        />
      )}
    </div>
  );
}
