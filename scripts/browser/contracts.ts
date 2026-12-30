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

export interface MapLocation {
  lat: number;
  lng: number;
  zoom: number;
}

export interface PaintMap {
  getCanvas(): HTMLCanvasElement;
  getZoom(): number;
  isMoving(): boolean;
  loaded(): boolean;
  getSource(id: string): unknown;
  isSourceLoaded(id: string): boolean;
  project(center: [number, number]): { x: number; y: number };
  jumpTo(options: { center: [number, number]; zoom: number }): void;
  on(event: "idle", listener: () => void): void;
  off(event: "idle", listener: () => void): void;
}

export interface SubmitModules {
  painter: ModuleReference<Painter>;
  worker: ModuleReference<WorkerPaintFunction>;
  season: ModuleReference<number>;
}

export interface ScriptModules {
  submit: SubmitModules;
  mapState: ModuleReference<{ map: PaintMap | null }>;
}
