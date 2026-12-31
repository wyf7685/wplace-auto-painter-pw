import type { ScriptModules, SubmitModules } from "./shared/contracts";
import {
  MissingModuleExport,
  resolveModuleReference,
} from "./shared/module_reference";

type Role = keyof SubmitModules | "mapState";
interface Failure {
  role: Role;
  kind: "import" | "export" | "type";
  module_path: string;
  detail: string;
}

// The store can expose map through an inherited getter. Never invoke it during discovery.
function descriptor(
  target: object,
  key: string,
): PropertyDescriptor | undefined {
  for (
    let current: object | null = target;
    current !== null;
    current = Object.getPrototypeOf(current)
  ) {
    const property = Object.getOwnPropertyDescriptor(current, key);
    if (property) return property;
  }
}

function mapStateError(value: unknown): string | null {
  if (typeof value !== "object" || value === null || Array.isArray(value))
    return "invalid map store";
  const property = descriptor(value, "map");
  if (!property) return "missing map property";
  if (property.get || property.value === null) return null;
  const map: unknown = property.value;
  return typeof map === "object" && !Array.isArray(map)
    ? null
    : "invalid map value";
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
    const reference =
      role === "mapState" ? modules.mapState : modules.submit[role];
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
  await Promise.all([
    verify("painter"),
    verify("worker"),
    verify("season"),
    verify("mapState"),
  ]);
  return { failures };
}
