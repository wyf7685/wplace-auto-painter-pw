export function isWplaceMainFrame(): boolean {
  return window === window.top && window.location.origin === "https://wplace.live";
}
