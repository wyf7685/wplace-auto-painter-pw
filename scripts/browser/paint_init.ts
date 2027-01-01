import { isWplaceMainFrame } from "./shared/page_scope";

if (isWplaceMainFrame()) {
  // The site reads both markers before creating its stores and patch preview.
  const version = sessionStorage.getItem("wap:patch") ?? "{{patch_version}}";
  localStorage.setItem("last_seen_patch_version", version);
  localStorage.setItem("last_shown_patch_version", version);
}
