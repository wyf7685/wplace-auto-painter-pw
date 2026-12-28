import type { ScriptModules, SubmitModules } from "./contracts";
import { MissingModuleExport, resolveModuleReference } from "./module_reference";

type Role = keyof SubmitModules | "mapState";
interface Failure {
  role: Role;
  kind: "import" | "export" | "type";
  module_path: string;
  detail: string;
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
      // The discovery page may still be loading its map style.
      return typeof value === "object" && value !== null && "map" in value
        ? null
        : "missing map property";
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
