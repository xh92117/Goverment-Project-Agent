import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";

import { expect, type APIRequestContext, type Page } from "@playwright/test";

// Synthetic file-format fixture only: no native result, calibration or engineering assertion.
export async function checkDatasets(
  page: Page,
  api: APIRequestContext,
  other: APIRequestContext,
  project: string,
) {
  const raw = Buffer.alloc(2 * 8192 * 2 * 4);
  for (let index = 0; index < raw.length / 4; index++)
    raw.writeFloatLE((index % 97) / 16 - 3, index * 4);
  const hash = createHash("sha256").update(raw).digest("hex");
  const oac = JSON.stringify({
    SmpInfo_Scan: 8192,
    SmpInfo_Channels: 2,
    SmpInfo_SmpClk: 4,
    SmpInfo_SmpDatatype: 1351,
    SmpInfo_dataformat: 0,
    SmpInfo_DetDataSaveCounter: 2,
  });
  await page.getByLabel("原始数据文件").setInputFiles({
    name: "stage10.bin",
    mimeType: "application/octet-stream",
    buffer: raw,
  });
  const imported = page.waitForResponse(
    (response) =>
      response.request().method() === "POST" &&
      response.url().includes("/datasets?filename="),
  );
  await page.getByRole("button", { name: "上传原件", exact: true }).click();
  const item = (await (await imported).json()) as { dataset_id: string };
  const path = `/api/ndt/projects/${project}/datasets/${item.dataset_id}`;
  await expect(page.getByLabel("输入格式")).toHaveValue("");
  await page.getByLabel("输入格式").selectOption("bin-oac-f32le-v1");
  await page.getByLabel("OAC 元数据文件").setInputFiles({
    name: "stage10.oac",
    mimeType: "application/json",
    buffer: Buffer.from(oac),
  });
  await expect(page.getByLabel("OAC 完整 JSON")).toHaveValue(oac);
  await page.getByRole("button", { name: "校验并保存新版本" }).click();
  await expect(
    page.getByRole("heading", { name: "stage10.bin · 数据版本 2" }),
  ).toBeVisible();
  await expect(
    page.getByRole("img", { name: /原始电压波形，数据版本 2/ }),
  ).toBeVisible();
  const preview = (await (
    await api.get(`${path}/preview?version=2&record=0&channel=0&limit=1024`)
  ).json()) as { points: { voltage: number }[] };
  expect(preview.points).toHaveLength(1024);
  expect(preview.points[0]?.voltage).toBe(raw.readFloatLE(0));
  await page.getByText("原件、版本与参数来源", { exact: true }).click();
  await expect(page.getByText(`SHA256：${hash}`)).toBeVisible();
  await page.getByLabel("记录序号（从 0 开始）").fill("1");
  await page.getByRole("combobox", { name: /^传感器/ }).selectOption("1");
  await expect(
    page.getByRole("img", { name: /记录 1，传感器 2/ }),
  ).toBeVisible();
  const download = page.waitForEvent("download");
  await page.getByRole("link", { name: "下载原件", exact: true }).click();
  const original = await download;
  expect(
    createHash("sha256")
      .update(await readFile(await original.path()))
      .digest("hex"),
  ).toBe(hash);
  const exchangeDownload = page.waitForEvent("download");
  await page.getByRole("link", { name: "下载逐点 CSV" }).click();
  const exchange = await exchangeDownload;
  const csv = await readFile(await exchange.path());
  expect(csv.toString("utf8").split("\n").length).toBeGreaterThan(16384);
  // Another logged-in context cannot read the same identifiers or file content.
  for (const suffix of [
    "",
    "?version=2",
    "/raw",
    "/preview?version=2",
    "/exchange?version=2",
  ])
    expect((await other.get(`${path}${suffix}`)).status()).toBe(404);
  await page
    .getByRole("img", { name: /原始电压波形/ })
    .scrollIntoViewIfNeeded();
  await page.screenshot({
    path: "../.tools/ndt-stage0/stage10-real-ui/datasets.png",
    fullPage: true,
  });
  await page
    .getByRole("heading", { name: "NDT 工作台", exact: true })
    .scrollIntoViewIfNeeded();
  await page.screenshot({
    path: "../.tools/ndt-stage0/stage10-real-ui/intake.png",
    fullPage: true,
  });
  // A second tab writes a new validation while this tab still holds v2.
  const tab = await page.context().newPage();
  await tab.goto("/workspace/ndt");
  await tab.getByLabel("当前项目").selectOption(project);
  await tab.getByRole("button", { name: "数据分析", exact: true }).click();
  await tab
    .getByRole("button", { name: "stage10.bin · v2", exact: true })
    .click();
  await tab.getByLabel("OAC 完整 JSON").fill("{}");
  await tab.getByRole("button", { name: "校验并保存新版本" }).click();
  await expect(
    tab.getByRole("heading", { name: "stage10.bin · 数据版本 3" }),
  ).toBeVisible();
  await expect(tab.getByRole("img", { name: /原始电压波形/ })).toHaveCount(0);
  await page.getByRole("button", { name: "校验并保存新版本" }).click();
  await expect(
    page.getByRole("alert").filter({ hasText: "校验未确认" }),
  ).toBeVisible();
  await page.getByRole("button", { name: "读取最新版本" }).click();
  await expect(
    page.getByRole("heading", { name: "stage10.bin · 数据版本 3" }),
  ).toBeVisible();
  await page.getByLabel("历史数据版本").fill("2");
  await page.getByRole("button", { name: "读取历史版本" }).click();
  await expect(
    page.getByRole("img", { name: /原始电压波形，数据版本 2/ }),
  ).toBeVisible();
  await expect(
    page.getByRole("button", { name: "校验并保存新版本" }),
  ).toHaveCount(0);
  const history = await (
    await api.get(`${path}/preview?version=2&record=0&channel=0&limit=1024`)
  ).json();
  expect(history).toEqual(preview);
  await tab.close();
  await page.reload();
  await page.getByLabel("当前项目").selectOption(project);
  await page.getByRole("button", { name: "数据分析", exact: true }).click();
  await page
    .getByRole("button", { name: "stage10.bin · v3", exact: true })
    .click();
  await expect(
    page.getByRole("heading", { name: "stage10.bin · 数据版本 3" }),
  ).toBeVisible();
  // Exchange output can return through the same UI as an explicitly selected CSV dialect.
  await page
    .getByLabel("原始数据文件")
    .setInputFiles({ name: "stage10.csv", mimeType: "text/csv", buffer: csv });
  await page.getByRole("button", { name: "上传原件", exact: true }).click();
  await expect(
    page.getByRole("heading", { name: "stage10.csv · 数据版本 1" }),
  ).toBeVisible();
  await page.getByLabel("输入格式").selectOption("waveform-csv-v1");
  await page.getByRole("button", { name: "校验并保存新版本" }).click();
  await expect(
    page.getByRole("heading", { name: "stage10.csv · 数据版本 2" }),
  ).toBeVisible();
  await expect(
    page.getByRole("img", { name: /原始电压波形，数据版本 2/ }),
  ).toBeVisible();
}
