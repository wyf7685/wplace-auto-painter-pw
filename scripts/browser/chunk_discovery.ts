type DiscoveryResult =
  | { chunk_names: string[]; resource?: never }
  | { chunk_names: []; resource: string; status?: number; retry_after?: string | null };

export default async function discoverChunks(): Promise<DiscoveryResult> {
  const prefix = "/_app/immutable/";
  const dependency = /(?:\.\.\/|\.\/)(?:chunks|nodes|entry)\/[A-Za-z0-9._-]+\.js/g;
  const scripts = new Set<string>();
  const pendingNodes: string[] = [];

  const addScript = (url: URL) => {
    if (url.origin !== location.origin || !url.pathname.startsWith(prefix)) {
      return;
    }
    const path = url.pathname.slice(prefix.length);
    if (
      !/^(?:chunks|nodes|entry)\/[A-Za-z0-9_-][A-Za-z0-9._-]*\.js$/.test(path) ||
      scripts.has(path)
    ) {
      return;
    }
    scripts.add(path);
    if (path.startsWith("nodes/")) {
      pendingNodes.push(path);
    }
  };

  for (const link of document.querySelectorAll<HTMLLinkElement>(
    'head link[rel="modulepreload"]',
  )) {
    addScript(new URL(link.href, location.href));
  }

  // Iteration includes nodes appended while resolving dependencies.
  for (const path of pendingNodes) {
    const node = new URL(prefix + path, location.origin);
    try {
      const response = await fetch(node, { credentials: "same-origin" });
      if (!response.ok) {
        return {
          chunk_names: [],
          resource: node.href,
          status: response.status,
          retry_after: response.headers.get("Retry-After"),
        };
      }
      const source = await response.text();
      for (const match of source.matchAll(dependency)) {
        addScript(new URL(match[0], node));
      }
    } catch {
      return { chunk_names: [], resource: node.href };
    }
  }
  return { chunk_names: [...scripts] };
}
