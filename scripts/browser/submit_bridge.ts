import type { SubmitModules } from "./shared/contracts";
import { resolveModuleReference } from "./shared/module_reference";

type PaintArg = [
  tile: [number, number],
  pixel: [number, number],
  colorIdx: number,
];

interface SubmitBridgeArgs {
  channelId: string;
  paintArgs: PaintArg[];
  modules: SubmitModules;
}

interface SubmitBridge extends HTMLSpanElement {
  runSubmit: () => void;
}

async function submitPixels({ modules, paintArgs }: SubmitBridgeArgs) {
  const [season, painter, workerPaint] = await Promise.all([
    resolveModuleReference(modules.season),
    resolveModuleReference(modules.painter),
    resolveModuleReference(modules.worker),
  ]);
  const pixels = paintArgs.map(([tile, pixel, colorIdx]) => ({
    tile,
    colorIdx,
    pixel,
    season,
  }));
  const { chargesRecovered } = await painter.paint(pixels);
  await workerPaint(pixels);
  return chargesRecovered ?? null;
}

export default function installBridge(args: SubmitBridgeArgs) {
  // Keep a single one-shot bridge even if the panel recreates its controls.
  const bridge = document.createElement("span") as SubmitBridge;
  bridge.id = `bridge-${args.channelId}`;
  bridge.hidden = true;
  bridge.setAttribute("aria-hidden", "true");
  let submitting = false;
  bridge.runSubmit = () => {
    if (submitting) return;
    submitting = true;
    window.clearInterval(timer);
    void (async () => {
      try {
        const recovered = await submitPixels(args);
        console.log(`${args.channelId} submit-success ${recovered}`);
      } catch (error) {
        console.log(`${args.channelId} submit-error ${error}`);
      } finally {
        bridge.remove();
      }
    })();
  };

  const timer = window.setInterval(() => {
    for (const button of document.querySelectorAll<HTMLButtonElement>(
      ".paint-panel button:has(> .paint-button-content)",
    )) {
      if (
        !button.getClientRects().length ||
        window.getComputedStyle(button).visibility !== "visible"
      )
        continue;
      if (bridge.parentElement !== button.parentElement)
        button.parentElement?.appendChild(bridge);
      break;
    }
  }, 500);
}
