import type { PaintMap, ScriptModules, SubmitModules } from "./contracts";
import { MissingModuleExport, resolveModuleReference } from "./module_reference";

type Role = keyof SubmitModules | "mapState";
interface Failure {
  role: Role;
  kind: "import" | "export" | "type";
  module_path: string;
  detail: string;
}

const mapMethods = [
  "getCanvas", "getZoom", "isMoving", "loaded", "getSource", "isSourceLoaded",
  "project", "jumpTo", "on", "off",
] satisfies (keyof PaintMap)[];

// The store and camera can both be class instances. Inspect their prototypes without running site getters.
function descriptor(target: object, key: string): PropertyDescriptor | undefined {
  for (let current: object | null = target; current !== null; current = Object.getPrototypeOf(current)) {
    const property = Object.getOwnPropertyDescriptor(current, key);
    if (property) return property;
  }
}

function mapStateError(value: unknown): string | null {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return "invalid map store";
  const property = descriptor(value, "map");
  if (!property) return "missing map property";
  // A readable accessor is opaque until the paint page mounts the map.
  if (property.get) return null;
  const map: unknown = property.value;
  if (map === null) return null;
  if (typeof map !== "object" || Array.isArray(map)) return "invalid map value";
  for (const method of mapMethods) {
    if (typeof descriptor(map, method)?.value !== "function") return `invalid map.${method}`;
  }
  return null;
}

function typeError(role: Role, value: unknown): string | null {
  switch (role) {
    case "painter": {
      const paint = (value as { paint?: unknown } | null)?.paint;
      if (typeof paint === "function") return null;
      return typeof value === "object" && value !== null
        ? `paint=${typeof paint}`
        : typeof value;
    }
    case "mapState":
      return mapStateError(value);
    case "worker":
      return typeof value === "function" ? null : typeof value;
    case "season":
      return typeof value === "number" && Number.isInteger(value) && value >= 0
        ? null
        : String(value);
  }
}

export default async function verifyModules(modules: ScriptModules) {
  const failures: Failure[] = [];
  const verify = async (role: Role) => {
    const reference = role === "mapState" ? modules.mapState : modules.submit[role];
    const ref = { role, module_path: reference.modulePath };
    let value: unknown;
    try {
      value = await resolveModuleReference<unknown>(reference);
    } catch (error) {
      if (error instanceof MissingModuleExport) {
        failures.push({ ...ref, kind: "export", detail: error.message });
      } else {
        failures.push({ ...ref, kind: "import", detail: String(error) });
      }
      return;
    }
    const detail = typeError(role, value);
    if (detail !== null) failures.push({ ...ref, kind: "type", detail });
  };
  await Promise.all([verify("painter"), verify("worker"), verify("season"), verify("mapState")]);
  return { failures };
}
