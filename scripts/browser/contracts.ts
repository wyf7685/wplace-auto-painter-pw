export interface PaintPixel {
  tile: [number, number];
  colorIdx: number;
  pixel: [number, number];
  season: number;
}

interface Painter {
  paint: (pixels: PaintPixel[]) => Promise<{ chargesRecovered?: number }>;
}

type WorkerPaintFunction = (pixels: PaintPixel[]) => Promise<unknown>;

export interface ModuleReference<T> {
  exportName: string;
  modulePath: string;
  readonly __type?: T;
}

export interface ScriptModules {
  painter: ModuleReference<Painter>;
  worker: ModuleReference<WorkerPaintFunction>;
  season: ModuleReference<number>;
}
