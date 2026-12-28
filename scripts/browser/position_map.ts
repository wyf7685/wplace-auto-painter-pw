/// <reference lib="es2024.promise" />
import type { MapLocation, PaintMap, ScriptModules } from "./contracts";

interface PositionRequest {
  mapState: ScriptModules["mapState"];
  location: MapLocation;
  jump: boolean;
  timeoutMs: number;
}

const pixelSource = "pixel-art-layer";

function ready(map: PaintMap) {
  return !map.isMoving() && map.loaded() && map.getSource(pixelSource) && map.isSourceLoaded(pixelSource);
}

export default async function positionMap({ mapState, location, jump, timeoutMs }: PositionRequest) {
  const { modulePath, exportName } = mapState;
  // The page's shared store lives in a release-specific module resolved at runtime.
  const state: { map: PaintMap | null } = (await import(modulePath))[exportName];
  const center: [number, number] = [location.lng, location.lat];
  const deadline = performance.now() + timeoutMs;
  // The opener can appear before the map has published its style and pixel source.
  while (!state.map || !state.map.getSource(pixelSource)) {
    if (performance.now() >= deadline) throw new Error("Map initialization timed out");
    const tick = Promise.withResolvers<void>();
    setTimeout(tick.resolve, 50);
    await tick.promise;
  }
  const map = state.map;
  if (jump || !ready(map)) {
    // moveend may fire synchronously, before the destination tiles are requested.
    const idle = Promise.withResolvers<void>();
    const remaining = Math.max(0, deadline - performance.now());
    const timer = setTimeout(() => idle.reject(new Error("Map idle timed out")), remaining);
    map.on("idle", idle.resolve);
    try {
      if (jump) map.jumpTo({ center, zoom: location.zoom });
      await idle.promise;
    } finally {
      clearTimeout(timer);
      map.off("idle", idle.resolve);
    }
  }

  if (map !== state.map || !ready(map) || map.getZoom() !== location.zoom) {
    throw new Error("Map camera or pixel source is not ready");
  }
  const rect = map.getCanvas().getBoundingClientRect();
  const { x, y } = map.project(center);
  const error = Math.hypot(rect.left + x - window.innerWidth / 2, rect.top + y - window.innerHeight / 2);
  if (!(error < 0.5)) throw new Error("Target pixel is not at the viewport center");
}
