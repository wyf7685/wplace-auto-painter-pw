export default function observeHouseHold(house: Element) {
  const root = house.getRootNode() as Document | ShadowRoot;
  const controller = new AbortController();
  const options = { capture: true, signal: controller.signal };
  let origin: { x: number; y: number } | undefined;
  let interrupted = "";

  function interrupt(event: Event) {
    if (origin) interrupted ||= event.type;
  }

  window.addEventListener("pointerdown", (event) => {
    if (event.button === 0 && event.composedPath().some(
      node => node instanceof Element && node.matches(".mine .building") && node.getRootNode() === root,
    )) {
      origin = { x: event.clientX, y: event.clientY };
      interrupted = "";
    }
  }, options);
  window.addEventListener("pointermove", (event) => {
    // The album cancels its repeat timer at six CSS pixels from the press.
    if (origin && Math.hypot(event.clientX - origin.x, event.clientY - origin.y) >= 6) {
      interrupt(event);
    }
  }, options);
  for (const type of ["pointerup", "pointercancel"]) {
    window.addEventListener(type, interrupt, options);
  }
  // Capturing blur would also interrupt when the house takes focus from another element.
  window.addEventListener("blur", interrupt, { signal: controller.signal });

  return {
    status() {
      const empty = root.querySelector("#map:not(.hot) .mine #energy.empty");
      if (empty?.getClientRects().length) return "empty";
      return interrupted;
    },
    dispose() {
      controller.abort();
    },
  };
}
