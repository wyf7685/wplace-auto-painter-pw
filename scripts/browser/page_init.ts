import { isWplaceMainFrame } from "./shared/page_scope";

function setPreference(key: string, value: string) {
  if (localStorage.getItem(key) !== value) localStorage.setItem(key, value);
}

Object.defineProperty(navigator, "webdriver", { get: () => undefined });
if (isWplaceMainFrame()) {
  setPreference("muted", "1");
  setPreference("show-all-colors", "true");
  setPreference("show-paint-more-than-one-pixel-msg", "false");
}
