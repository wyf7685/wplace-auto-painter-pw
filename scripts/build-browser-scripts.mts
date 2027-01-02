import { mkdir, readdir, readFile, unlink, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { build, type BuildOptions, type OutputFile } from "esbuild";

const source = join(import.meta.dirname, "browser");
const outdir = join(import.meta.dirname, "../app/assets/scripts");
const spec: unknown = JSON.parse(await readFile(join(source, "spec.json"), "utf8"));
type ModeOptions = Pick<BuildOptions, "globalName" | "banner" | "footer">;
const modes: Record<string, ModeOptions> = {
  init: {},
  // Playwright evaluates a callable expression, not a self-executing script.
  evaluate: {
    globalName: "entry",
    banner: { js: "(arg => {" },
    footer: { js: "return entry.default(arg); })" },
  },
};

if (!spec || typeof spec !== "object" || Array.isArray(spec)) {
  throw new Error("Browser spec must be an object");
}
const groups = new Map<string, string[]>();
const expected = new Set<string>();
for (const [mode, names] of Object.entries(spec)) {
  if (!Object.hasOwn(modes, mode) || !Array.isArray(names)) {
    throw new Error(`Invalid browser script group: ${mode}`);
  }
  for (const name of names) {
    if (typeof name !== "string" || !/^[a-z][a-z0-9_]*$/.test(name)) {
      throw new Error(`Invalid browser script name: ${JSON.stringify(name)}`);
    }
    if (expected.has(`${name}.js`)) {
      throw new Error(`Duplicate browser script: ${name}`);
    }
    expected.add(`${name}.js`);
  }
  groups.set(mode, names);
}
if (!expected.size) throw new Error("Browser spec has no entries");

// Compile every group before replacing any previously usable output.
const outputs: OutputFile[] = [];
for (const [mode, names] of groups) {
  if (!names.length) continue;
  const result = await build({
    entryPoints: names.map((name) => join(source, `${name}.ts`)),
    bundle: true,
    minify: true,
    target: "es2022",
    format: "iife",
    outdir,
    write: false,
    ...modes[mode],
  });
  outputs.push(...result.outputFiles);
}

await mkdir(outdir, { recursive: true });
for (const { path, contents } of outputs) {
  await writeFile(path, contents);
}
for (const file of await readdir(outdir, { withFileTypes: true })) {
  if (file.isFile() && file.name.endsWith(".js") && !expected.has(file.name)) {
    await unlink(join(outdir, file.name));
  }
}
