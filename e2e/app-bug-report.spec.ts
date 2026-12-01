import { createHash } from "node:crypto";
import { expect, test } from "@playwright/test";
import { ISSUE_INTAKE_ORIGIN } from "../web/app-bug/endpoint";

const cors = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type",
  "Access-Control-Expose-Headers": "Date, Retry-After",
};

test("sends a reviewed diagnostic snapshot through the separate external report flow", async ({
  page,
}) => {
  const reports: Record<string, unknown>[] = [];
  let challenges = 0;
  const serverTime = Date.now();
  await page.clock.setFixedTime(serverTime + 360_000);
  await page.addInitScript(() => {
    Object.defineProperty(navigator, "clipboard", {
      value: {
        writeText: async () => {
          throw new Error("Synthetic clipboard denial");
        },
      },
    });
  });
  await page.route(`${ISSUE_INTAKE_ORIGIN}/**`, async (route) => {
    const request = route.request();
    if (request.method() === "OPTIONS") {
      await route.fulfill({ status: 204, headers: cors });
      return;
    }
    if (request.url().endsWith("/v1/challenge")) {
      await route.fulfill({
        headers: { ...cors, Date: new Date(serverTime).toUTCString() },
        json: {
          token: `test-token-${++challenges}`,
          difficulty: challenges === 1 ? 12 : 0,
          expiresAt: new Date(serverTime + 300_000).toISOString(),
        },
      });
      return;
    }
    expect(request.url()).toBe(`${ISSUE_INTAKE_ORIGIN}/v1/reports`);
    const headers = await request.allHeaders();
    expect(headers["content-type"]).toBe("application/json");
    expect(headers.referer).toBeUndefined();
    expect(headers.cookie).toBeUndefined();
    expect(headers.authorization).toBeUndefined();
    const report = request.postDataJSON();
    reports.push(report);
    if (reports.length === 1) {
      await route.fulfill({
        status: 503,
        headers: cors,
        json: { ok: false, error: "service_unavailable" },
      });
      return;
    }
    await route.fulfill({
      status: 200,
      headers: cors,
      json: { ok: true, reportId: report.reportId, duplicate: true },
    });
  });
  await page.goto("/");
  await expect(
    page.getByRole("button", { name: "Report issue", exact: true }),
  ).toBeVisible();
  await expect(
    page.getByRole("link", { name: "Private issues" }),
  ).toHaveAttribute("href", "/issues");

  const trigger = page.getByRole("button", {
    name: "Report App Bug (FireFun Games)",
    exact: true,
  });
  await trigger.click();
  const dialog = page.getByRole("dialog", {
    name: "Report App Bug (FireFun Games)",
  });
  const logs = dialog.getByRole("checkbox", {
    name: "Include diagnostic logs",
  });
  const preview = dialog.getByLabel("Diagnostic text to be sent");
  await expect(logs).not.toBeChecked();
  await expect(preview).toBeHidden();
  await expect(dialog).toContainText(
    "The app version and OS family are always sent, even with diagnostic logs off.",
  );
  expect(challenges).toBe(0);

  await dialog.getByLabel("Summary (optional)").fill("Preview froze");
  await dialog.getByLabel("Description").fill("The preview stopped updating.");
  await dialog.getByLabel("Reply email (optional)").fill("test@example.test");
  await logs.check();
  const reviewedText = await preview.inputValue();
  expect(reviewedText).toMatch(/App build: [\w-]{8}/);
  expect(reviewedText).not.toContain("127.0.0.1");

  const workerStarted = page.waitForEvent("worker", (worker) =>
    worker.url().includes("proof.worker"),
  );
  await dialog.getByRole("button", { name: "Send report" }).click();
  await workerStarted;
  await expect(dialog.getByRole("alert")).toContainText(
    "temporarily unavailable",
  );
  await expect(dialog.getByLabel("Description")).toHaveValue(
    "The preview stopped updating.",
  );
  await expect(preview).toHaveValue(reviewedText);
  expect(reports[0]).toMatchObject({
    project: "galactic-receipt-scanner",
    reportId: expect.stringMatching(
      /^[\da-f]{8}-[\da-f]{4}-4[\da-f]{3}-[89ab][\da-f]{3}-[\da-f]{12}$/i,
    ),
    includeLogs: true,
    logs: reviewedText,
    replyTo: "test@example.test",
  });
  expect(
    createHash("sha256")
      .update(`${reports[0].challengeToken}:${reports[0].challengeNonce}`)
      .digest("hex"),
  ).toMatch(/^000/);
  await expect(
    dialog.getByRole("link", { name: "Open Public GitHub Issues" }),
  ).toHaveAttribute(
    "href",
    "https://github.com/oana-ffg/galactic-receipt-scanner/issues",
  );
  await expect(dialog).toContainText(
    "GitHub issues are public — never post receipts, financial details, or personal info.",
  );
  await dialog.getByRole("button", { name: "Copy Report" }).click();
  const copied = await dialog.getByLabel("Text to copy").inputValue();
  expect(copied).toContain(`Report ID: ${reports[0].reportId}`);
  expect(copied).toContain("The preview stopped updating.");
  expect(copied).not.toContain("test@example.test");
  expect(copied).not.toContain(reviewedText);
  await dialog.getByRole("button", { name: "Copy diagnostics" }).click();
  await expect(dialog.getByLabel("Text to copy")).toHaveValue(reviewedText);

  await dialog.getByLabel("Description").fill("A separate problem");
  await dialog.getByRole("button", { name: "Copy Report" }).click();
  await expect(dialog.getByLabel("Text to copy")).toHaveValue(
    /A separate problem/,
  );
  await expect(dialog.getByLabel("Text to copy")).not.toHaveValue(
    new RegExp(String(reports[0].reportId)),
  );
  await dialog.getByLabel("Description").fill("The preview stopped updating.");
  await dialog.getByRole("button", { name: "Close", exact: true }).click();
  await expect(trigger).toBeFocused();
  await trigger.click();
  await expect(preview).toHaveValue(reviewedText);
  await dialog.getByRole("button", { name: "Send report" }).click();
  await expect(
    dialog.getByRole("status", { name: "Report status" }),
  ).toContainText("Your report was submitted");
  expect(reports[1]).toEqual({
    ...reports[0],
    challengeToken: "test-token-2",
    challengeNonce: "0",
  });
  await dialog.getByRole("button", { name: "Close", exact: true }).click();
  await trigger.click();
  await expect(logs).not.toBeChecked();
  await expect(dialog.getByLabel("Description")).toBeEmpty();
});

test("cancels the phone submission and omits diagnostics after turning them off", async ({
  page,
}) => {
  let allowChallenge: () => void = () => {
    throw new Error("Challenge was not requested");
  };
  let challenges = 0;
  const reports: Record<string, unknown>[] = [];
  await page.route(`${ISSUE_INTAKE_ORIGIN}/**`, async (route) => {
    const request = route.request();
    if (request.method() === "OPTIONS") {
      await route.fulfill({ status: 204, headers: cors });
      return;
    }
    if (request.url().endsWith("/v1/challenge")) {
      if (++challenges === 1) {
        await new Promise<void>((resolve) => {
          allowChallenge = resolve;
        });
        await route.abort();
        return;
      }
      await route.fulfill({
        headers: cors,
        json: {
          token: "test-phone",
          difficulty: 0,
          expiresAt: new Date(Date.now() + 300_000).toISOString(),
        },
      });
      return;
    }
    const report = request.postDataJSON();
    reports.push(report);
    await route.fulfill({
      status: 201,
      headers: cors,
      json: { ok: true, reportId: report.reportId },
    });
  });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/camera");
  await page
    .getByRole("button", { name: "Report App Bug (FireFun Games)" })
    .click();
  const dialog = page.getByRole("dialog");
  await dialog
    .getByLabel("Description")
    .fill("Camera controls became unresponsive.");
  const send = dialog.getByRole("button", { name: "Send report" });
  await send.click();
  await expect.poll(() => challenges).toBe(1);
  await page.keyboard.press("Escape");
  await expect(dialog.getByRole("alert")).toContainText("Sending was canceled");
  allowChallenge();
  expect(reports).toHaveLength(0);
  await expect(
    dialog.getByRole("button", { name: "Copy diagnostics" }),
  ).toBeHidden();
  await expect(dialog.getByLabel("Description")).toHaveValue(
    "Camera controls became unresponsive.",
  );
  const logs = dialog.getByRole("checkbox", {
    name: "Include diagnostic logs",
  });
  const preview = dialog.getByLabel("Diagnostic text to be sent");
  await logs.check();
  await expect(preview).toBeVisible();
  await logs.uncheck();
  await expect(preview).toBeHidden();
  await send.click();
  await expect(
    dialog.getByRole("status", { name: "Report status" }),
  ).toContainText("Your report was submitted");
  expect(reports).toHaveLength(1);
  expect(reports[0]).toMatchObject({
    appVersion: expect.stringMatching(/^\d+\.\d+\.\d+/),
    os: expect.stringMatching(/\S/),
    includeLogs: false,
  });
  expect(reports[0]).not.toHaveProperty("logs");
});

test("offers fallback after HTTP 415 and blocks resending a duplicate draft", async ({
  page,
}) => {
  let posts = 0;
  await page.route(`${ISSUE_INTAKE_ORIGIN}/**`, async (route) => {
    const request = route.request();
    if (request.method() === "OPTIONS") {
      await route.fulfill({ status: 204, headers: cors });
      return;
    }
    if (request.url().endsWith("/v1/challenge")) {
      await route.fulfill({
        headers: cors,
        json: {
          token: "test-fallback",
          difficulty: 0,
          expiresAt: new Date(Date.now() + 300_000).toISOString(),
        },
      });
      return;
    }
    expect(request.url()).toBe(`${ISSUE_INTAKE_ORIGIN}/v1/reports`);
    const unsupported = ++posts === 1;
    await route.fulfill({
      status: unsupported ? 415 : 429,
      headers: cors,
      json: {
        ok: false,
        error: unsupported ? "unsupported_media_type" : "duplicate_report",
      },
    });
  });
  await page.goto("/");
  await page
    .getByRole("button", { name: "Report App Bug (FireFun Games)" })
    .click();
  const dialog = page.getByRole("dialog");
  const description = dialog.getByLabel("Description");
  const send = dialog.getByRole("button", { name: "Send report" });
  await description.fill("The preview stopped updating.");
  await send.click();
  await expect(dialog.getByRole("alert")).toContainText(
    "The support service did not accept the report format.",
  );
  await expect(
    dialog.getByRole("button", { name: "Copy Report" }),
  ).toBeVisible();
  await expect(description).toHaveValue("The preview stopped updating.");
  await expect(send).toBeEnabled();
  expect(posts).toBe(1);

  await send.click();
  await expect(dialog.getByRole("alert")).toContainText("An identical report");
  await expect(send).toBeDisabled();
  await expect(
    dialog.getByRole("link", { name: "Open Public GitHub Issues" }),
  ).toBeVisible();
  await description.fill("A different problem");
  await expect(send).toBeEnabled();
  await description.fill("The preview stopped updating.");
  await expect(send).toBeDisabled();
  expect(posts).toBe(2);
});
