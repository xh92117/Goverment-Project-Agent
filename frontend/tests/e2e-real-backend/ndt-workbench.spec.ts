import { randomBytes } from "node:crypto";

import { expect, test } from "@playwright/test";

import { checkDatasets } from "./ndt-datasets.flow";

test("real Gateway cookie/CSRF, project isolation, version review, DOCX and logout", async ({
  page,
  context,
  playwright,
  baseURL,
}) => {
  const gateway = process.env.NDT_TEST_GATEWAY;
  if (!gateway || !baseURL)
    throw new Error(
      "Run scripts/ndt_stage9_smoke.py with disposable application state.",
    );
  const api = await playwright.request.newContext({ baseURL: gateway });
  const initialized = await api.post("/api/v1/auth/initialize", {
    data: {
      email: "ndt-stage9@example.com",
      password: randomBytes(24).toString("hex"),
    },
  });
  expect(initialized.status()).toBe(201);
  const state = await api.storageState();
  await context.addCookies(
    state.cookies.map((cookie) => ({
      ...cookie,
      domain: new URL(baseURL).hostname,
    })),
  );
  // Transport-only proxy to the disposable Gateway; every response is produced by real services.
  await context.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    const response = await route.fetch({
      url: `${gateway}${url.pathname}${url.search}`,
      headers: {
        ...route.request().headers(),
        origin: gateway,
        host: new URL(gateway).host,
      },
    });
    await route.fulfill({ response });
  });
  await page.goto("/workspace/ndt");
  await page
    .getByRole("banner")
    .getByRole("button", { name: "创建项目", exact: true })
    .click();
  await page.getByLabel("新项目名称").fill("真实接口 A 项目");
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "创建项目", exact: true })
    .click();
  await expect(
    page.getByRole("button", { name: "标准问答", exact: true }),
  ).toBeVisible();
  const projectA = await page.getByLabel("当前项目").inputValue();
  await page
    .getByRole("navigation", { name: "主导航" })
    .getByRole("link", { name: "成果中心", exact: true })
    .click();
  await page.getByRole("button", { name: "检测方案", exact: true }).click();
  const candidateResponse = page.waitForResponse((response) =>
    response.url().endsWith("/deliverables/candidate"),
  );
  await page.getByRole("button", { name: "生成候选方案" }).click();
  const candidate = (await (await candidateResponse).json()) as {
    deliverable_id: string;
  };
  const other = await playwright.request.newContext({ baseURL: gateway });
  expect(
    (
      await other.post("/api/v1/auth/register", {
        data: {
          email: "ndt-stage9-other@example.com",
          password: randomBytes(24).toString("hex"),
        },
      })
    ).status(),
  ).toBe(201);
  expect(
    (
      await other.get(`/api/ndt/deliverables/${candidate.deliverable_id}`)
    ).status(),
  ).toBe(404);
  await expect(page.getByLabel("正文版本")).toBeVisible();
  await page.getByRole("button", { name: "编辑当前草稿" }).click();
  await page
    .getByLabel("草稿正文")
    .fill("# 阶段 9 真实接口草稿\n\n现场校准资料待确认。");
  await page.getByRole("button", { name: "保存新版本" }).click();
  await expect(page.getByText("已保存新正文版本，需重新复核。")).toBeVisible();
  await page.getByLabel("本人复核意见").fill("保留待确认字段；未批准。");
  await page.getByRole("button", { name: "记录复核意见" }).click();
  await expect(
    page.getByText("本人复核意见已记录，成果仍为草稿。"),
  ).toBeVisible();
  const download = page.waitForEvent("download");
  await page.getByRole("button", { name: "下载 Word 草稿" }).click();
  const output = await download;
  expect(output.suggestedFilename()).toMatch(/\.docx$/);
  expect(await output.failure()).toBeNull();
  await page.screenshot({
    path: "../.tools/ndt-stage0/stage9-real-ui/workbench.png",
    fullPage: true,
  });
  await page
    .getByRole("banner")
    .getByRole("button", { name: "创建项目", exact: true })
    .click();
  await page.getByLabel("新项目名称").fill("真实接口 B 项目");
  await page
    .getByRole("dialog")
    .getByRole("button", { name: "创建项目", exact: true })
    .click();
  await page
    .getByRole("navigation", { name: "主导航" })
    .getByRole("link", { name: "成果中心", exact: true })
    .click();
  await expect(page.getByText("此项目还没有方案或报告。")).toBeVisible();
  await expect(page.getByLabel("正文版本")).toHaveCount(0);
  await page.getByLabel("当前项目").selectOption(projectA);
  await page.getByRole("button", { name: "检测方案", exact: true }).click();
  await expect(
    page.getByRole("button", { name: /冲击回波检测方案/ }),
  ).toBeVisible();
  await page.getByRole("link", { name: "数据报表中心", exact: true }).click();
  await expect(page.getByText(/分析提交与重试暂不可用/)).toBeVisible();
  await checkDatasets(page, api, other, projectA);
  await other.dispose();
  await page
    .getByRole("navigation", { name: "账号与设置" })
    .getByRole("link", { name: "个人中心", exact: true })
    .click();
  await page.getByRole("button", { name: "退出登录", exact: true }).click();
  await expect(page).toHaveURL(/\/login/);
  await expect(page.getByLabel("当前项目")).toHaveCount(0);
  await api.dispose();
});
