/* Sync Zensical's 3-state palette (system/light/dark) with the shared .livery.sh cookie. */
(() => {
  const COOKIE_NAME = "livery-theme";
  const ONE_YEAR_SECONDS = 31536000;
  const MODE_TO_INDEX = { system: 0, light: 1, dark: 2 };

  function isLiveryHost() {
    const h = window.location.hostname;
    return h === "livery.sh" || h.endsWith(".livery.sh");
  }

  function readCookieMode() {
    try {
      const m = document.cookie.match(/(?:^|;\s*)livery-theme=(system|light|dark)(?:;|$)/);
      return m ? m[1] : null;
    } catch (_) {
      return null;
    }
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

  let applyingFromCookie = false;

  function syncFromCookie() {
    const mode = readCookieMode();
    if (!mode) return;
    const idx = MODE_TO_INDEX[mode];
    const target = document.getElementById(`__palette_${idx}`);
    if (!(target instanceof HTMLInputElement)) return;
    if (!target.checked) {
      applyingFromCookie = true;
      target.checked = true;
      target.dispatchEvent(new Event("change", { bubbles: true }));
      applyingFromCookie = false;
    }
  }

  function wirePaletteListeners() {
    const inputs = document.querySelectorAll('input[name="__palette"]');
    inputs.forEach((el) => {
      if (!(el instanceof HTMLInputElement) || el.dataset.liveryThemeWired) return;
      el.dataset.liveryThemeWired = "1";
      el.addEventListener("change", () => {
        if (applyingFromCookie || !el.checked) return;
        writeCookieMode(modeForInput(el));
      });
    });
  }

  function init() {
    wirePaletteListeners();
    syncFromCookie();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }

  // Re-sync after Zensical instant navigation swaps DOM nodes
  if (typeof window.document$ !== "undefined" && typeof window.document$.subscribe === "function") {
    window.document$.subscribe(init);
  }
})();
