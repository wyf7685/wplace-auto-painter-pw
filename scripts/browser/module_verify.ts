import type { ScriptModules } from "./contracts";

type Role = keyof ScriptModules;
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
    const { modulePath, exportName } = modules[role];
    const ref = { role, module_path: modulePath };
    let ns: Record<string, unknown>;
    try {
      ns = await import(modulePath);
    } catch (error) {
      failures.push({ ...ref, kind: "import", detail: String(error) });
      return;
    }
    if (!(exportName in ns)) {
      failures.push({ ...ref, kind: "export", detail: exportName });
      return;
    }
    const detail = typeError(role, ns[exportName]);
    if (detail !== null) failures.push({ ...ref, kind: "type", detail });
  };
  await Promise.all([verify("painter"), verify("worker"), verify("season"), verify("mapState")]);
  return { failures };
}
