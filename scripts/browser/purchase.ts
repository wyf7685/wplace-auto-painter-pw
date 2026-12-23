interface PurchaseRequest {
  url: string;
  product: { id: number; amount: number };
}

interface PurchaseResponse {
  status: number;
  body: string;
  cfMitigated: string | null;
}

export default async function purchase({
  url,
  product,
}: PurchaseRequest): Promise<PurchaseResponse> {
  const response = await fetch(url, {
    method: "POST",
    credentials: "include",
    body: JSON.stringify({ product }),
    signal: AbortSignal.timeout(20_000),
  });
  return {
    status: response.status,
    body: await response.text(),
    cfMitigated: response.headers.get("cf-mitigated"),
  };
}
