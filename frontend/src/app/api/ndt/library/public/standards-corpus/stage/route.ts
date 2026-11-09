// The native Next.js server serves this path before its catch-all rewrite,
// which clones and buffers request bodies. Docker sends it directly to Gateway.
export async function POST(request: Request) {
  const gateway = (
    [
      process.env.AGENT_BASE_INTERNAL_GATEWAY_BASE_URL?.trim(),
      process.env.DEER_FLOW_INTERNAL_GATEWAY_BASE_URL?.trim(),
    ].find(Boolean) ??
    "http://127.0.0.1:10086"
  ).replace(/\/+$/, "");
  const headers = new Headers({ "accept-encoding": "identity" });
  for (const name of [
    "content-type",
    "content-length",
    "content-encoding",
    "cookie",
    "origin",
    "x-csrf-token",
  ]) {
    const value = request.headers.get(name);
    if (value !== null) headers.set(name, value);
  }
  const target = `${gateway}/api/ndt/library/public/standards-corpus/stage${new URL(request.url).search}`;
  const options: RequestInit & { duplex: "half" } = {
    method: "POST",
    headers,
    body: request.body,
    duplex: "half",
    redirect: "manual",
    signal: request.signal,
  };
  try {
    return await fetch(target, options);
  } catch {
    return Response.json(
      { detail: "无法连接标准库服务，请检查后重试。" },
      { status: 502 },
    );
  }
}
