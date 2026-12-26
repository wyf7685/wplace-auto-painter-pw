export default function observeHouseHold() {
  const controller = new AbortController();
  const options = { capture: true, signal: controller.signal };
  let origin: { x: number; y: number } | undefined;
  let interrupted = "";

  function interrupt(event: Event) {
    if (origin) interrupted ||= event.type;
  }

  window.addEventListener("pointerdown", (event) => {
    if (event.button === 0 && event.target instanceof Element && event.target.closest(".mine .building")) {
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
  for (const type of ["pointerup", "pointercancel", "blur"]) {
    window.addEventListener(type, interrupt, options);
  }

  return {
    status() {
      const empty = document.querySelector("#map:not(.hot) .mine #energy.empty");
      if (empty?.getClientRects().length) return "empty";
      return interrupted;
    },
    dispose() {
      controller.abort();
    },
  };
}
