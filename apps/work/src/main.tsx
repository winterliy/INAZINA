import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App.tsx";
import "./styles.css";

createRoot(document.getElementById("root")!).render(<StrictMode><App /></StrictMode>);
document.documentElement.dataset.theme=localStorage.theme??"auto";
if("serviceWorker" in navigator)void navigator.serviceWorker.register(import.meta.env.BASE_URL + "sw.js").catch(console.warn);
