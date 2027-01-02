import { isWplaceMainFrame } from "./shared/page_scope";

interface SiteRequest {
  url: string;
  product?: { id: number; amount: number };
}

interface SiteResponse {
  status: number;
  body: string;
  cfMitigated: string | null;
}

export default async function siteRequest({
  url,
  product,
}: SiteRequest): Promise<SiteResponse> {
  if (!isWplaceMainFrame()) throw new Error("WPlace page navigated before request");
  const response = await fetch(url, {
    method: product ? "POST" : "GET",
    credentials: "include",
    cache: "no-store",
    body: product ? JSON.stringify({ product }) : undefined,
    signal: AbortSignal.timeout(20_000),
  });
  return {
    status: response.status,
    body: await response.text(),
    cfMitigated: response.headers.get("cf-mitigated"),
  };
}
