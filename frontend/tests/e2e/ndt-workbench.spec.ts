import { expect, test, type Page } from "@playwright/test";

async function fixture(page: Page) {
  let replaced = false;
  let loggedOut = false;
  let created = false;
  let revision = 1;
  let content = "# A 项目候选方案\n\n校准信息待确认。";
  let findings = "";
  const writes: Array<{ path: string; body: Record<string, unknown> }> = [];
  const draft = () => ({
    deliverable_id: "d1",
    project_id: "A",
    kind: "plan",
    title: "A 方案",
    status: "draft",
    version: revision,
    content,
    content_hash: "a".repeat(64),
    created_at: "2026-09-15T00:00:00Z",
    updated_at: "2026-09-15T00:00:00Z",
  });
  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const path = new URL(req.url()).pathname;
    const body = req.postDataJSON() as Record<string, unknown> | null;
    const json = (data: unknown, status = 200) =>
      route.fulfill({ status, json: data });
    if (path.endsWith("/setup-status")) return json({ needs_setup: false });
    if (path.endsWith("/auth/me"))
      return replaced
        ? json({ detail: { code: "session_replaced" } }, 401)
        : loggedOut
          ? json({}, 401)
          : json({
              id: "alice",
              email: "alice@example.test",
              system_role: "user",
            });
    if (path.endsWith("/auth/logout")) {
      loggedOut = true;
      return json({});
    }
    if (path === "/api/ndt/projects")
      return json(
        ["A", "B"].map((id) => ({
          project_id: id,
          name: `${id} 检测项目`,
          type: "ndt-impact-echo",
          version: 1,
          metadata: { schema_version: "1.0.0", method: "impact_echo" },
        })),
      );
    if (path === "/api/threads/search") return json([]);
    if (path === "/api/models")
      return json({
        models: [{ name: "test-model", display_name: "测试模型" }],
      });
    if (path === "/api/threads") {
      writes.push({ path, body: body! });
      return json({ thread_id: body!.thread_id, metadata: body!.metadata });
    }
    if (path.endsWith("/runs/stream")) {
      writes.push({ path, body: body! });
      return route.fulfill({
        contentType: "text/event-stream",
        body: 'event: updates\ndata: {"type":"tool","name":"ndt_action","tool_call_id":"call","content":"{\\"state\\":\\"waiting_parameters\\",\\"error_code\\":null}"}\n\nevent: messages\ndata: [{"type":"ai","content":"请补充校准资料。"}]\n\n',
      });
    }
    if (path.endsWith("/deliverables/candidate")) {
      created = true;
      writes.push({ path, body: body! });
      return json(draft());
    }
    if (path === "/api/ndt/projects/A/deliverables")
      return json(created ? [draft()] : []);
    if (path === "/api/ndt/projects/B/deliverables") return json([]);
    if (path === "/api/ndt/deliverables/d1") {
      if (req.method() === "PATCH") {
        writes.push({ path, body: body! });
        content = String(body!.content);
        revision++;
      }
      return json(draft());
    }
    if (path.endsWith("/d1/versions"))
      return json([{ ...draft(), version_id: "v1" }]);
    if (path.endsWith("/d1/readiness"))
      return json({
        version: revision,
        version_id: "v1",
        can_approve: false,
        can_finalize: false,
        blockers: ["U06: 模板与签署字段待确认"],
        current_reviews: findings ? ["r1"] : [],
        reviews: findings
          ? [
              {
                review_id: "r1",
                reviewer_id: "alice",
                version_id: "v1",
                findings,
                created_at: "2026-09-15T00:00:00Z",
              },
            ]
          : [],
      });
    if (path.endsWith("/d1/review")) {
      writes.push({ path, body: body! });
      findings = String(body!.findings);
      revision++;
      return json({});
    }
    if (path.endsWith("/export"))
      return route.fulfill({ contentType: "text/markdown", body: content });
    if (path.endsWith("/analyses")) return json([]);
    if (path === "/api/ndt/capabilities")
      return json({
        analysis_available: false,
        recipes: [],
        blockers: ["U01", "U02", "U03b", "U04"],
      });
    return json([]);
  });
  return {
    writes,
    replace: () => {
      replaced = true;
    },
  };
}

test("dataset upload retry retains its key and late A detail cannot appear in B", async ({
  page,
}) => {
  await fixture(page);
  const keys: string[] = [];
  let releaseDetail!: () => void;
  const detailGate = new Promise<void>((resolve) => {
    releaseDetail = resolve;
  });
  let detailStarted!: () => void;
  const started = new Promise<void>((resolve) => {
    detailStarted = resolve;
  });
  const item = {
    dataset_id: "private-a",
    project_id: "A",
    filename: "A-private.bin",
    version: 1,
    validation_status: "needs_parameters",
    parameters: {},
    waveform: null,
    waveform_format: null,
    errors: [],
    raw_sha256: "a".repeat(64),
    raw_artifact_id: "raw-a",
    size_bytes: 3,
    validator_version: "raw-intake-v1",
  };
  await page.route("**/api/ndt/projects/*/datasets**", async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    if (request.method() === "POST") {
      keys.push(request.headers()["idempotency-key"]!);
      if (keys.length === 1) return route.abort("connectionfailed");
      return route.fulfill({ json: item });
    }
    if (path.endsWith("/private-a")) {
      detailStarted();
      await detailGate;
      await route.fulfill({ json: item }).catch(() => undefined);
      return;
    }
    return route.fulfill({
      json: path.includes("/A/") && keys.length > 1 ? [item] : [],
    });
  });
  await page.goto("/workspace/ndt");
  await page.getByLabel("当前项目").selectOption("A");
  await page.getByRole("link", { name: "数据报表中心", exact: true }).click();
  await page.getByLabel("原始数据文件").setInputFiles({
    name: "A-private.bin",
    mimeType: "application/octet-stream",
    buffer: Buffer.from([0, 255, 3]),
  });
  await page.getByRole("button", { name: "上传原件", exact: true }).click();
  await expect(
    page.getByRole("alert").filter({ hasText: "上传未确认" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "上传原件", exact: true }).click();
  await started;
  expect(keys).toHaveLength(2);
  expect(keys[1]).toBe(keys[0]);
  await page.getByLabel("当前项目").selectOption("B");
  releaseDetail();
  await expect(page.getByText("此页没有检测数据。")).toBeVisible();
  await expect(page.getByText(/A-private/)).toHaveCount(0);
  await expect(page.getByLabel("数据版本详情")).toHaveCount(0);
});

test("four modes, bound conversation, candidate review and version export", async ({
  page,
}) => {
  const { writes } = await fixture(page);
  await page.goto("/workspace/ndt");
  await page.getByLabel("当前项目").selectOption("A");
  await page.getByLabel("发送给 NDT 助手").fill("读取项目资料");
  await page.getByRole("button", { name: "发送", exact: true }).click();
  await expect(
    page.getByText("请补充校准资料。", { exact: true }),
  ).toBeVisible();
  expect(
    writes.find((item) => item.path.endsWith("/runs/stream"))?.body,
  ).toMatchObject({ assistant_id: "ndt", context: { project_id: "A" } });
  await page.getByRole("button", { name: "新建对话", exact: true }).click();
  await page.getByRole("button", { name: "检测方案", exact: true }).focus();
  await page.keyboard.press("Enter");
  await expect(
    page.getByRole("button", { name: "检测方案", exact: true }),
  ).toHaveAttribute("aria-pressed", "true");
  await page.getByRole("link", { name: "成果中心", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "成果中心", exact: true }),
  ).toBeVisible();
  await page.getByRole("button", { name: "检测方案", exact: true }).click();
  await page.getByRole("button", { name: "生成候选方案" }).click();
  await expect(page.getByLabel("正文版本")).toBeVisible();
  await page.getByLabel("本人复核意见").fill("补充设备校准有效期");
  await page.getByRole("button", { name: "记录复核意见" }).click();
  await expect(
    page.getByText("本人复核意见已记录，成果仍为草稿。"),
  ).toBeVisible();
  expect(
    writes.find((item) => item.path.endsWith("/review"))?.body,
  ).toMatchObject({
    expected_version: 1,
    version_id: "v1",
    content_hash: "a".repeat(64),
  });
  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "下载 Markdown 草稿" }).click();
  expect((await download).suggestedFilename()).toBe("NDT-v1.md");
  await page.getByRole("button", { name: "编辑当前草稿" }).click();
  await page.getByLabel("草稿正文").fill("# 新版\n现场资料仍待确认。");
  await page.getByRole("button", { name: "保存新版本" }).click();
  await expect(page.getByText("已保存新正文版本，需重新复核。")).toBeVisible();
  expect(
    writes.find((item) => item.path === "/api/ndt/deliverables/d1")?.body
      .expected_version,
  ).toBe(2);
  await page.getByRole("button", { name: "检测报告", exact: true }).click();
  await expect(
    page.getByRole("button", { name: "生成候选报告" }),
  ).toBeVisible();
  await page.getByRole("link", { name: "数据报表中心", exact: true }).click();
  await expect(page.getByText(/分析提交与重试暂不可用/)).toBeVisible();
  await page.screenshot({
    path: "../.tools/ndt-stage0/stage9-mock-ui.png",
    fullPage: true,
  });
});

test("project switch and replaced/logout sessions remove private content", async ({
  page,
}) => {
  const fixtureState = await fixture(page);
  await page.goto("/workspace/ndt");
  await page.getByLabel("当前项目").selectOption("A");
  await page.getByLabel("发送给 NDT 助手").fill("A 项目未提交私密输入");
  await page.getByLabel("当前项目").selectOption("B");
  await expect(page.getByLabel("发送给 NDT 助手")).toHaveValue("");
  fixtureState.replace();
  await expect(
    page.getByRole("heading", { name: "账号已在其他设备登录" }),
  ).toBeVisible({ timeout: 12000 });
  await expect(page.getByLabel("当前项目")).toHaveCount(0);
});

test("history read can retry and a foreign-project thread stays hidden", async ({
  page,
}) => {
  await fixture(page);
  let failed = true;
  await page.route("**/api/threads/saved", (route) => {
    if (failed) {
      return route.fulfill({
        status: 503,
        json: { detail: "temporary read failure" },
      });
    }
    return route.fulfill({
      json: {
        thread_id: "saved",
        metadata: {
          project_id: "A",
          source: "ndt-workbench",
          ndt_mode: "qa",
          title: "恢复测试",
        },
      },
    });
  });
  await page.route("**/api/threads/saved/messages", (route) =>
    route.fulfill({
      json: [
        { type: "human", content: "A 项目历史问题" },
        { type: "ai", content: "A 项目历史回答" },
      ],
    }),
  );
  await page.goto("/workspace/ndt?project=A&thread=saved");
  await expect(
    page.getByRole("alert").filter({ hasText: "temporary read failure" }),
  ).toBeVisible();
  failed = false;
  await page.getByRole("button", { name: "重新读取对话", exact: true }).click();
  await expect(page.getByText("A 项目历史回答", { exact: true })).toBeVisible();
  await page.getByLabel("发送给 NDT 助手").fill("继续");
  await expect(
    page.getByRole("button", { name: "发送", exact: true }),
  ).toBeEnabled();
  await page.goto("/workspace/ndt?project=B&thread=saved");
  await expect(
    page.getByRole("alert").filter({ hasText: "不属于当前项目" }),
  ).toBeVisible();
  await expect(page.getByText("A 项目历史回答", { exact: true })).toHaveCount(
    0,
  );
  await page.getByLabel("发送给 NDT 助手").fill("继续");
  await expect(
    page.getByRole("button", { name: "发送", exact: true }),
  ).toBeDisabled();
});

test("logout clears NDT workbench and legacy navigation remains available", async ({
  page,
}) => {
  await fixture(page);
  await page.goto("/workspace/ndt");
  await page.getByLabel("当前项目").selectOption("A");
  await expect(page.getByRole("link", { name: "知识库系统" })).toHaveAttribute(
    "href",
    "/workspace/knowledge?project=A",
  );
  await page
    .getByRole("navigation", { name: "账号与设置" })
    .getByRole("link", { name: "个人中心", exact: true })
    .click();
  await page.getByRole("button", { name: "退出登录" }).click();
  await expect(page).toHaveURL(/\/login/);
  await expect(page.getByLabel("当前项目")).toHaveCount(0);
});
