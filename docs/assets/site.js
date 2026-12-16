/* Wire the livery.sh 3-state theme switcher on docs.livery.sh to Zensical's
   native palette inputs and sync with the shared .livery.sh theme cookie. */
(() => {
  const COOKIE_NAME = "livery-theme";
  const ONE_YEAR_SECONDS = 31536000;
  const MODE_TO_INDEX = { system: 0, light: 1, dark: 2 };
  const INDEX_TO_MODE = ["system", "light", "dark"];

  function isLiveryHost() {
    const h = window.location.hostname;
    return h === "livery.sh" || h.endsWith(".livery.sh");
  }

  function isValidMode(v) {
    return v === "system" || v === "light" || v === "dark";
  }

  function readCookieMode() {
    try {
      const m = document.cookie.match(/(?:^|;\s*)livery-theme=(system|light|dark)(?:;|$)/);
      return m && isValidMode(m[1]) ? m[1] : null;
    } catch (_) {
      return null;
    }
  }

  function readStoredMode() {
    const fromCookie = readCookieMode();
    if (fromCookie) return fromCookie;
    try {
      const raw = localStorage.getItem(COOKIE_NAME);
      if (isValidMode(raw)) return raw;
    } catch (_) {}
    try {
      if (typeof window.__md_get === "function") {
        const pal = window.__md_get("__palette");
        if (pal && typeof pal.index === "number" && INDEX_TO_MODE[pal.index]) {
          return INDEX_TO_MODE[pal.index];
        }
      }
    } catch (_) {}
    return "system";
  }

  function writeCookieMode(mode) {
    try {
      if (isLiveryHost()) {
        const secure = window.location.protocol === "https:" ? "; Secure" : "";
        document.cookie = `${COOKIE_NAME}=${mode}; Domain=.livery.sh; Path=/; Max-Age=${ONE_YEAR_SECONDS}; SameSite=Lax${secure}`;
      }
    } catch (_) {}
    try {
      localStorage.setItem(COOKIE_NAME, mode);
    } catch (_) {}
  }

  function modeForInput(input) {
    const media = input.getAttribute("data-md-color-media") || "";
    const scheme = input.getAttribute("data-md-color-scheme") || "";
    if (media === "(prefers-color-scheme)") return "system";
    if (scheme === "slate" || media.includes("dark")) return "dark";
    return "light";
  }

  function updateButtons(mode) {
    document.querySelectorAll("[data-theme-option]").forEach((btn) => {
      btn.setAttribute("aria-checked", String(btn.getAttribute("data-theme-option") === mode));
    });
  }

  let applyingProgrammatically = false;

  function selectMode(mode, persist) {
    if (!isValidMode(mode)) return;
    const idx = MODE_TO_INDEX[mode];
    const target = document.getElementById(`__palette_${idx}`);
    updateButtons(mode);
    if (persist) {
      writeCookieMode(mode);
    }
    if (target instanceof HTMLInputElement) {
      if (!target.checked) {
        applyingProgrammatically = true;
        target.checked = true;
        target.dispatchEvent(new Event("change", { bubbles: true }));
        applyingProgrammatically = false;
      }
    }
  }

  function wireControls() {
    document.querySelectorAll('input[name="__palette"]').forEach((el) => {
      if (!(el instanceof HTMLInputElement) || el.dataset.liveryThemeWired) return;
      el.dataset.liveryThemeWired = "1";
      el.addEventListener("change", () => {
        if (!el.checked) return;
        const mode = modeForInput(el);
        updateButtons(mode);
        if (!applyingProgrammatically) {
          writeCookieMode(mode);
        }
      });
    });

    document.querySelectorAll("[data-theme-option]").forEach((btn) => {
      if (btn.dataset.liveryBtnWired) return;
      btn.dataset.liveryBtnWired = "1";
      btn.addEventListener("click", () => {
        const mode = btn.getAttribute("data-theme-option");
        if (isValidMode(mode)) {
          selectMode(mode, true);
        }
      });
    });
  }

  function init() {
    wireControls();
    const mode = readStoredMode();
    selectMode(mode, false);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }

  window.addEventListener("storage", (e) => {
    if (e.key === COOKIE_NAME) {
      selectMode(readStoredMode(), false);
    }
  });

  // Re-sync after Zensical instant navigation swaps DOM nodes.
  if (typeof window.document$ !== "undefined" && typeof window.document$.subscribe === "function") {
    window.document$.subscribe(init);
  }
})();
