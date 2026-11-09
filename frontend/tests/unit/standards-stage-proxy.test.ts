import { afterEach, expect, it, vi } from "vitest";

import { POST } from "@/app/api/ndt/library/public/standards-corpus/stage/route";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

it("forwards the original ZIP stream and session to the fixed Gateway route", async () => {
  vi.stubEnv("AGENT_BASE_INTERNAL_GATEWAY_BASE_URL", "http://gateway.test/");
  const upstream = vi
    .fn()
    .mockResolvedValue(Response.json({ status: "staged" }));
  vi.stubGlobal("fetch", upstream);
  const request = new Request("http://localhost/stage?sha256=digest", {
    method: "POST",
    headers: {
      "content-type": "application/zip",
      cookie: "session=synthetic",
      "x-csrf-token": "synthetic",
    },
    body: new Blob(["synthetic ZIP"]),
  });
  await expect((await POST(request)).json()).resolves.toEqual({
    status: "staged",
  });
  const [url, options] = upstream.mock.calls[0]!;
  expect(url).toBe(
    "http://gateway.test/api/ndt/library/public/standards-corpus/stage?sha256=digest",
  );
  expect(options.body).toBe(request.body);
  expect(request.bodyUsed).toBe(false);
  expect(options.headers.get("cookie")).toBe("session=synthetic");
  expect(options.headers.get("x-csrf-token")).toBe("synthetic");
  expect(options.redirect).toBe("manual");
});
