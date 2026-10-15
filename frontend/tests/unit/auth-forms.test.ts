import { readFileSync } from "node:fs";

import { describe, expect, it } from "vitest";

import { authErrorMessage, validatePasswordConfirmation } from "@/features/auth/form-validation";

describe("authentication forms", () => {
  it("explains how to recover from bootstrap configuration and token errors", () => {
    expect(authErrorMessage(new Error("Administrator bootstrap token is not configured"))).toBe("初始化密钥尚未配置，请联系部署管理员配置后重试");
    expect(authErrorMessage(new Error("Administrator bootstrap token is missing or invalid"))).toBe("初始化密钥不正确，请向部署管理员核对后重试");
  });

  it("validates minimum password length and matching confirmation", () => {
    expect(validatePasswordConfirmation("short", "short")).toBe("密码至少需要 8 位");
    expect(validatePasswordConfirmation("Secure2026", "Secure2027")).toBe("两次输入的密码不一致");
    expect(validatePasswordConfirmation("Secure2026", "Secure2026")).toBeNull();
  });

  it("wires login, registration and administrator setup through auth gates", () => {
    const login = readFileSync(new URL("../../src/app/(auth)/login/page.tsx", import.meta.url), "utf8");
    const register = readFileSync(new URL("../../src/app/(auth)/register/page.tsx", import.meta.url), "utf8");
    const setup = readFileSync(new URL("../../src/app/(auth)/setup/page.tsx", import.meta.url), "utf8");

    expect(login).toContain('<AuthGate surface="login">');
    expect(login).toContain('href="/register"');
    expect(login).toContain("safeWorkspaceDestination");
    expect(register).toContain('<AuthGate surface="register">');
    expect(register).toContain("registerLocal");
    expect(register).toContain("confirmPassword");
    expect(register).toContain('role="status"');
    expect(register).toContain('router.push("/login")');
    expect(register).not.toContain("loginLocal");
    expect(register).not.toContain("invalidateQueries");
    expect(setup).toContain('<AuthGate surface="setup">');
    expect(setup).toContain("initializeAdmin");
    expect(setup).toContain("confirmPassword");
    expect(setup).toContain('type="password"');
    expect(setup).toContain('name="bootstrap-token"');
    expect(setup).toContain("bootstrap_token: bootstrapToken");
    expect(setup).toContain('aria-describedby="setup-bootstrap-token-hint"');
  });

  it("polls active sessions and renders a forced-login dialog when replaced", () => {
    const authGate = readFileSync(
      new URL("../../src/features/auth/auth-gate.tsx", import.meta.url),
      "utf8",
    );

    expect(authGate).toContain("refetchIntervalInBackground: true");
    expect(authGate).toContain('authState.data?.kind === "session-replaced"');
    expect(authGate).toContain('role="alertdialog"');
    expect(authGate).toContain("账号已在其他设备登录");
  });
});
