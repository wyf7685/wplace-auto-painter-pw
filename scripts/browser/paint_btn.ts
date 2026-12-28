import type { ModuleReference, ScriptModules } from "./contracts";

type PaintArg = [
  tile: [number, number],
  pixel: [number, number],
  colorIdx: number,
];

interface PaintBatch {
  channelId: string;
  paintArgs: PaintArg[];
  modules: ScriptModules;
}

interface SubmitBridge extends HTMLSpanElement {
  runSubmit: () => void;
}

// The resolver supplies content-hashed site modules at runtime.
const resolveModuleReference = <T>(ref: ModuleReference<T>): Promise<T> =>
  import(ref.modulePath).then((module) => module[ref.exportName]);

async function submitPixels({ modules, paintArgs }: PaintBatch) {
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

export default function installBridge(batch: PaintBatch) {
  // Keep a single one-shot bridge even if the panel recreates its controls.
  const bridge = document.createElement("span") as SubmitBridge;
  bridge.id = `bridge-${batch.channelId}`;
  bridge.hidden = true;
  bridge.setAttribute("aria-hidden", "true");
  let submitting = false;
  bridge.runSubmit = () => {
    if (submitting) return;
    submitting = true;
    window.clearInterval(timer);
    void (async () => {
      try {
        const recovered = await submitPixels(batch);
        console.log(`${batch.channelId} submit-success ${recovered}`);
      } catch (error) {
        console.log(`${batch.channelId} submit-error ${error}`);
      } finally {
        bridge.remove();
      }
    })();
  };

  const timer = window.setInterval(() => {
    for (const button of document.querySelectorAll<HTMLButtonElement>(
      ".paint-panel button:has(> .paint-button-content)",
    )) {
      if (!button.getClientRects().length || window.getComputedStyle(button).visibility !== "visible") continue;
      if (bridge.parentElement !== button.parentElement) button.parentElement?.appendChild(bridge);
      break;
    }
  }, 500);
}
