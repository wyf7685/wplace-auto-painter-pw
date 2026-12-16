interface PaintPixel {
  tile: [number, number];
  colorIdx: number;
  pixel: [number, number];
  season: number;
}
interface Painter {
  paint: (pixels: PaintPixel[]) => Promise<{ chargesRecovered?: number }>;
}
interface WorkerPaintFunction {
  (pixels: PaintPixel[]): Promise<unknown>;
}

interface ModuleReference<T> {
  exportName: string;
  modulePath: string;
  readonly __type?: T;
}

type PaintArg = [
  tile: [number, number],
  pixel: [number, number],
  colorIdx: number,
];
type MessageTopic = "version" | "submit-success" | "submit-error";

// Sync with app/wplace/script_data.py:ScriptData
interface ScriptData {
  channelId: string;
  paintArgs: PaintArg[];
  location: { lat: number; lng: number; zoom: number };
  modules: {
    painter: ModuleReference<Painter>;
    worker: ModuleReference<WorkerPaintFunction>;
    season: ModuleReference<number>;
  };
  patchVersion: string;
}

interface SubmitBridge extends HTMLSpanElement {
  runSubmit: () => void;
}

((document, window) => {
  // Init scripts also run in subframes; only the main frame owns storage and the bridge.
  if (window !== window.top) {
    return;
  }

  const { channelId, paintArgs, location, modules, patchVersion }: ScriptData =
    JSON.parse(atob("{{script_data}}"));

  const bridgeId = `bridge-${channelId}`;
  const paintSubmitSelector =
    ".paint-panel button:has(> .paint-button-content)";
  const emit = (topic: MessageTopic, content: string) =>
    console.log(`${channelId} ${topic} ${content}`);

  localStorage.setItem("location", JSON.stringify(location));
  // Initialize markers before WPlace creates its stores and patch preview.
  localStorage.setItem("last_seen_patch_version", patchVersion);
  localStorage.setItem("last_shown_patch_version", patchVersion);
  emit("version", patchVersion);

  const resolveModuleReference = <T>(ref: ModuleReference<T>): Promise<T> =>
    import(ref.modulePath).then((module) => module[ref.exportName]);

  const submitPixels = async (): Promise<number | null> => {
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
    return chargesRecovered === undefined ? null : chargesRecovered;
  };

  // One page owns one payload, including after its controls are recreated.
  let submitting = false;

  const createBridge = (): SubmitBridge => {
    const bridge = document.createElement("span") as SubmitBridge;

    bridge.id = bridgeId;
    bridge.hidden = true;
    bridge.setAttribute("aria-hidden", "true");
    bridge.runSubmit = () => {
      if (submitting) {
        return;
      }
      submitting = true;

      void (async () => {
        try {
          const chargesRecovered = await submitPixels();
          emit("submit-success", `${chargesRecovered ?? "null"}`);
        } catch (error) {
          emit("submit-error", `${error}`);
        } finally {
          bridge.remove();
        }
      })();
    };
    return bridge;
  };

  document.addEventListener("DOMContentLoaded", () =>
    window.setInterval(() => {
      if (submitting) {
        return;
      }
      for (const submitButton of document.querySelectorAll<HTMLButtonElement>(
        paintSubmitSelector,
      )) {
        if (
          submitButton.getClientRects().length === 0 ||
          window.getComputedStyle(submitButton).visibility !== "visible"
        ) {
          continue;
        }
        const bridge = document.getElementById(bridgeId) ?? createBridge();
        if (bridge.parentElement !== submitButton.parentElement) {
          submitButton.parentElement?.appendChild(bridge);
        }
        break;
      }
    }, 500),
  );
})(document, window);
