import {useEffect,useRef} from "react";
import { forcedMotion, stillLogoOnly } from "./sceneGuard";
import sceneSvg from "./scene.svg?raw";

// Retry WebGL on each login. The SVG keeps moving on slower devices and
// respects prefers-reduced-motion through its own media query.
export function AuthScene() {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const element = ref.current;
    if (!element) return;
    if (stillLogoOnly(false)) return;
    let cancelled = false;
    let dispose: (() => void) | undefined;
    const fallback = () => {
      dispose?.();
      dispose = undefined;
      element.classList.remove("is-3d");
    };
    void import("./loginScene3d").then((scene) => {
      if (cancelled) return;
      dispose = scene.mountLoginScene(element, forcedMotion() ? undefined : fallback);
      element.classList.add("is-3d");
    }).catch(fallback);
    return () => { cancelled = true; fallback(); };
  }, []);
  return <div className="auth-scene" ref={ref}><div className="auth-scene-svg" dangerouslySetInnerHTML={{ __html: sceneSvg }} /></div>;
}
