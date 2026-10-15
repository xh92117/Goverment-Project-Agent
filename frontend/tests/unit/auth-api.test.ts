import { afterEach, describe, expect, it, vi } from "vitest";

import { initializeAdmin, loginLocal, registerLocal } from "@/features/auth/api";
import { ApiError } from "@/shared/api/client";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("auth api", () => {
  it("sends the bootstrap token in the initialization body", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ id: "admin-1", email: "admin_test", system_role: "admin" }), {
        status: 201,
        headers: { "Content-Type": "application/json" },
      }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const input = { email: "admin_test", password: "Secure2026", bootstrap_token: "private-bootstrap-token" };

    await expect(initializeAdmin(input)).resolves.toMatchObject({ system_role: "admin" });
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/auth/initialize",
      expect.objectContaining({ method: "POST", body: JSON.stringify(input), credentials: "include" }),
    );
  });

  it("returns a generic registration acknowledgement without account details", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({ message: "Registration request processed. Sign in with your email and password." }),
        { status: 202, headers: { "Content-Type": "application/json" } },
      ),
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(registerLocal({ email: "member@example.com", password: "Secure2026" })).resolves.toMatchObject({
      message: "Registration request processed. Sign in with your email and password.",
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/auth/register",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ email: "member@example.com", password: "Secure2026" }),
        credentials: "include",
      }),
    );
  });

  it("surfaces the backend nested error message on login", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({ detail: { code: "invalid_credentials", message: "Incorrect email or password" } }),
          { status: 401, headers: { "Content-Type": "application/json" } },
        ),
      ),
    );

    const error = await loginLocal("member@example.com", "wrong-password").catch((caught) => caught);

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 401, message: "Incorrect email or password" });
  });
});
