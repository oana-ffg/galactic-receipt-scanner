import { expect, it } from "vitest";
import {
  APP_VERSION,
  copyableReport,
  reportDetails,
  serializeReport,
  validateReport,
} from "./report";
import { browserEnvironment, externalDiagnostics } from "./diagnostics";

const id = "11b48868-33cd-4500-abbf-0402a08c112f";
const text = {
  os: "macOS",
  summary: "  Preview stalled ",
  message: " The preview\n froze. ",
  replyTo: "someone@example.test",
};

it("serializes the exact v1 fields and defaults diagnostics off", () => {
  const details = reportDetails(text);
  const report = { id, details };
  expect(JSON.parse(serializeReport(report, "test-token", "0"))).toEqual({
    reportId: id,
    challengeToken: "test-token",
    challengeNonce: "0",
    project: "galactic-receipt-scanner",
    appVersion: APP_VERSION,
    os: "macOS",
    summary: "Preview stalled",
    message: "The preview\n froze.",
    replyTo: "someone@example.test",
    includeLogs: false,
  });
  expect(APP_VERSION).not.toMatch(/^v/i);
  expect(
    JSON.parse(
      serializeReport(
        {
          id,
          details: reportDetails({
            ...text,
            summary: "",
            replyTo: "",
            logs: "safe preview\n",
          }),
        },
        "test-token",
        "15",
      ),
    ),
  ).toEqual({
    reportId: id,
    project: "galactic-receipt-scanner",
    appVersion: APP_VERSION,
    challengeToken: "test-token",
    challengeNonce: "15",
    os: "macOS",
    message: "The preview\n froze.",
    includeLogs: true,
    logs: "safe preview\n",
  });
});

it("checks trimmed UTF-16 field limits and the single ASCII reply address", () => {
  expect(() =>
    validateReport(reportDetails({ ...text, message: "😀".repeat(2000) })),
  ).not.toThrow();
  for (const patch of [
    { summary: "x".repeat(161) },
    { summary: "two\nlines" },
    { message: " \n " },
    { message: "😀".repeat(2001) },
    { replyTo: "Person <someone@example.test>" },
    { replyTo: "a@example.test,b@example.test" },
    { replyTo: "a..b@example.test" },
    { replyTo: "ç@example.test" },
    { replyTo: `${"a".repeat(65)}@example.test` },
  ])
    expect(() =>
      validateReport(reportDetails({ ...text, ...patch })),
    ).toThrow();
});

it("enforces both UTF-8 byte caps with multibyte and JSON-escaped content", () => {
  const encode = (value: string) => new TextEncoder().encode(value).length;
  const logs = "😀".repeat(12500);
  expect(encode(logs)).toBe(50_000);
  expect(() => validateReport(reportDetails({ ...text, logs }))).not.toThrow();
  expect(() =>
    validateReport(reportDetails({ ...text, logs: logs + "x" })),
  ).toThrow(/50,000/);

  const report = {
    id,
    details: reportDetails({ ...text, logs, message: "\u0001".repeat(2000) }),
  };
  const token = "x".repeat(65_536 - encode(serializeReport(report, "", "0")));
  expect(encode(serializeReport(report, token, "0"))).toBe(65_536);
  expect(() => serializeReport(report, token + "x", "0")).toThrow(/65,536/);
  expect(() =>
    serializeReport(
      {
        id,
        details: reportDetails({ ...text, logs: "\u0001".repeat(50_000) }),
      },
      "test",
      "0",
    ),
  ).toThrow(/65,536/);
});

it("copies only summary, message, project, version, OS and report ID", () => {
  const details = reportDetails({ ...text, logs: "separate diagnostic text" });
  expect(copyableReport({ id, details })).toBe(
    [
      "Project: galactic-receipt-scanner",
      `Version: ${APP_VERSION}`,
      "OS: macOS",
      `Report ID: ${id}`,
      "Summary: Preview stalled",
      "",
      "The preview\n froze.",
    ].join("\n"),
  );
});

it("emits only allowlisted diagnostic categories and counts", () => {
  const privateValue =
    "https://private.example.test/receipts/1234: Vendor A 147.00 Bearer secret";
  const ua = `Mozilla/5.0 (Linux; Android 13; ${privateValue}) Chrome/135.1.2.3`;
  const state = {
    cameraConnected: true,
    detectorReady: true,
    paused: true,
    message: privateValue,
    activeId: privateValue,
    cameraId: privateValue,
  };
  const events = [
    { event: "camera.error", data: { message: privateValue } },
    { event: "runtime.error", data: { stack: privateValue } },
    { event: "runtime.error", data: { url: privateValue } },
    { event: "upload.saved", data: { amount: 147.0, document: privateValue } },
    { event: privateValue },
  ];
  expect(externalDiagnostics(ua, true, state, events)).toBe(
    [
      `App version: ${APP_VERSION}`,
      "Browser: Chrome 135",
      "OS: Android",
      "View: phone camera",
      "Last reported camera state: paused",
      "Recent camera errors: 1",
      "Recent app runtime errors: 2",
    ].join("\n"),
  );
  expect(browserEnvironment(privateValue)).toEqual({
    os: "Unknown",
    browser: "Unknown",
  });
  expect(
    browserEnvironment(
      "Mozilla/5.0 (iPhone) Version/18.2 Mobile/15E148 Safari/604.1",
    ),
  ).toEqual({
    os: "iOS/iPadOS",
    browser: "Safari 18",
  });
});
