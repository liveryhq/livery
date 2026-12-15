export type ThemeMode = "system" | "light" | "dark";

const COOKIE_NAME = "livery-theme";
const STORAGE_KEY = "livery-theme";
const ONE_YEAR_SECONDS = 31536000;

function isThemeMode(value: string | null | undefined): value is ThemeMode {
  return value === "system" || value === "light" || value === "dark";
}

function isLiveryHost(): boolean {
  const host = window.location.hostname;
  return host === "livery.sh" || host.endsWith(".livery.sh");
}

function readCookieTheme(): ThemeMode | null {
  try {
    const match = document.cookie.match(/(?:^|;\s*)livery-theme=(system|light|dark)(?:;|$)/);
    return match && isThemeMode(match[1]) ? match[1] : null;
  } catch {
    return null;
  }
}

export function readThemeMode(): ThemeMode {
  const cookieVal = readCookieTheme();
  if (cookieVal) return cookieVal;
  try {
    const stored = localStorage.getItem(STORAGE_KEY);
    if (isThemeMode(stored)) return stored;
  } catch {
    // ignore storage refusal
  }
  return "system";
}

export function applyThemeMode(mode: ThemeMode): void {
  const root = document.documentElement;
  if (mode === "light" || mode === "dark") {
    root.setAttribute("data-theme", mode);
  } else {
    root.removeAttribute("data-theme");
  }
}

export function writeThemeMode(mode: ThemeMode): void {
  applyThemeMode(mode);
  try {
    if (isLiveryHost()) {
      const secure = window.location.protocol === "https:" ? "; Secure" : "";
      document.cookie = `${COOKIE_NAME}=${mode}; Domain=.livery.sh; Path=/; Max-Age=${ONE_YEAR_SECONDS}; SameSite=Lax${secure}`;
    }
  } catch {
    // ignore cookie refusal
  }
  try {
    localStorage.setItem(STORAGE_KEY, mode);
  } catch {
    // ignore storage refusal
  }
}

export function mountThemeSwitcher(): void {
  const buttons = document.querySelectorAll<HTMLButtonElement>("[data-theme-option]");
  if (buttons.length === 0) return;

  const syncButtons = (mode: ThemeMode): void => {
    buttons.forEach((btn) => {
      btn.setAttribute("aria-checked", String(btn.dataset.themeOption === mode));
    });
  };

  const initial = readThemeMode();
  applyThemeMode(initial);
  syncButtons(initial);

  buttons.forEach((btn) => {
    btn.addEventListener("click", () => {
      const next = btn.dataset.themeOption;
      if (!isThemeMode(next)) return;
      writeThemeMode(next);
      syncButtons(next);
    });
  });

  window.addEventListener("storage", (e) => {
    if (e.key === STORAGE_KEY) {
      const mode = readThemeMode();
      applyThemeMode(mode);
      syncButtons(mode);
    }
  });
}
