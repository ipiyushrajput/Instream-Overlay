import { IconMoon, IconSun } from "../ui/icons";
import { useTheme } from "../../lib/theme";

/** Sun in light mode, moon in dark mode; click to switch. */
export default function ThemeToggle() {
  const [theme, toggle] = useTheme();
  const dark = theme === "dark";
  return (
    <button type="button" onClick={toggle}
            aria-label={dark ? "Switch to light mode" : "Switch to dark mode"}
            title={dark ? "Light mode" : "Dark mode"}
            className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-pill border border-surface-line bg-surface text-ink-soft transition-colors duration-150 hover:border-surface-lineStrong hover:bg-surface-sunken hover:text-ink">
      {dark ? <IconMoon size={17} /> : <IconSun size={17} />}
    </button>
  );
}
