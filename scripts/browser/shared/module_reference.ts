import type { ModuleReference } from "./contracts";

export class MissingModuleExport extends Error {}

export async function resolveModuleReference<T>(
  ref: ModuleReference<T>,
): Promise<T> {
  // The site's content-hashed paths and export names are discovered at runtime.
  const namespace: Record<string, unknown> = await import(ref.modulePath);
  if (!Object.hasOwn(namespace, ref.exportName)) {
    throw new MissingModuleExport(ref.exportName);
  }
  // The anonymous resolver verifies each role's shape before publishing references.
  return namespace[ref.exportName] as T;
}
