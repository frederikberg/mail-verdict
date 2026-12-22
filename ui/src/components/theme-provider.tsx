"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";

type Theme = "light" | "dark" | "system";
type ResolvedTheme = "light" | "dark";

interface ThemeContextValue {
  theme: Theme;
  resolvedTheme: ResolvedTheme;
  setTheme: (theme: Theme) => void;
  /** Whether the dark theme also draws mail in dark; off, every mail keeps
   * its original colours on a white canvas. */
  darkensMail: boolean;
  setDarkensMail: (darkens: boolean) => void;
}

const ThemeContext = createContext<ThemeContextValue>({
  theme: "system",
  resolvedTheme: "dark",
  setTheme: () => {},
  darkensMail: true,
  setDarkensMail: () => {},
});

export function useTheme() {
  return useContext(ThemeContext);
}

/** Both are device preferences, read before the first paint by the script
 * in app/layout.tsx, which sets the same two classes on <html>. */
const THEME_KEY = "theme";
const MAIL_COLOURS_KEY = "mail-colours";

function getSystemTheme(): ResolvedTheme {
  if (typeof window === "undefined") return "dark";
  return window.matchMedia("(prefers-color-scheme: dark)").matches
    ? "dark"
    : "light";
}

function resolveTheme(theme: Theme): ResolvedTheme {
  return theme === "system" ? getSystemTheme() : theme;
}

export function ThemeProvider({ children }: { children: ReactNode }) {
  const [theme, setThemeState] = useState<Theme>("system");
  const [resolvedTheme, setResolvedTheme] = useState<ResolvedTheme>("dark");
  const [darkensMail, setDarkensMailState] = useState(true);
  // What the system listener below compares against: the choice made last,
  // not the one the page loaded with.
  const themeRef = useRef<Theme>("system");

  const applyTheme = useCallback((next: Theme) => {
    themeRef.current = next;
    setThemeState(next);
    const resolved = resolveTheme(next);
    setResolvedTheme(resolved);
    document.documentElement.classList.toggle("dark", resolved === "dark");
  }, []);

  const setTheme = useCallback(
    (newTheme: Theme) => {
      localStorage.setItem(THEME_KEY, newTheme);
      applyTheme(newTheme);
    },
    [applyTheme],
  );

  const setDarkensMail = useCallback((darkens: boolean) => {
    setDarkensMailState(darkens);
    if (darkens) localStorage.removeItem(MAIL_COLOURS_KEY);
    else localStorage.setItem(MAIL_COLOURS_KEY, "original");
    document.documentElement.classList.toggle("mail-original", !darkens);
  }, []);

  useEffect(() => {
    // On load, and when another tab of this browser changes either
    // preference (a `storage` event reaches only the other tabs).
    const applyStored = () => {
      applyTheme((localStorage.getItem(THEME_KEY) as Theme | null) ?? "system");
      const original = localStorage.getItem(MAIL_COLOURS_KEY) === "original";
      setDarkensMailState(!original);
      document.documentElement.classList.toggle("mail-original", original);
    };
    applyStored();
    const onStorage = (e: StorageEvent) => {
      if (e.key === null || e.key === THEME_KEY || e.key === MAIL_COLOURS_KEY) applyStored();
    };
    window.addEventListener("storage", onStorage);

    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    const handler = () => {
      if (themeRef.current === "system") applyTheme("system");
    };
    mq.addEventListener("change", handler);
    return () => {
      window.removeEventListener("storage", onStorage);
      mq.removeEventListener("change", handler);
    };
  }, [applyTheme]);

  return (
    <ThemeContext.Provider
      value={{ theme, resolvedTheme, setTheme, darkensMail, setDarkensMail }}
    >
      {children}
    </ThemeContext.Provider>
  );
}
