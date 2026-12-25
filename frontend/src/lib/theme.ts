import { useEffect, useState } from "react";

// The chosen theme is remembered per browser; with no choice yet, the system setting is used.
const KEY = "tvps-theme";

export type Theme = "light" | "dark";

export function currentTheme(): Theme {
  return document.documentElement.classList.contains("dark") ? "dark" : "light";
}

export function setTheme(theme: Theme): void {
  document.documentElement.classList.toggle("dark", theme === "dark");
  try { localStorage.setItem(KEY, theme); } catch { /* private mode */ }
  window.dispatchEvent(new CustomEvent("tvps-theme", { detail: theme }));
}

export function useTheme(): [Theme, () => void] {
  const [theme, set] = useState<Theme>(currentTheme);
  useEffect(() => {
    const on = (e: Event) => set((e as CustomEvent<Theme>).detail);
    window.addEventListener("tvps-theme", on);
    return () => window.removeEventListener("tvps-theme", on);
  }, []);
  return [theme, () => setTheme(theme === "dark" ? "light" : "dark")];
}
