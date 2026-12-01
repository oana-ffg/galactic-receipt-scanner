import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { solveChallenge } from "./challenge";
import { ISSUE_INTAKE_ORIGIN } from "./endpoint";
import { IssueIntake } from "./intake";
import { reportDetails, type ReportAttempt } from "./report";

vi.mock("./challenge", () => ({ solveChallenge: vi.fn() }));
const fetchMock = vi.fn<typeof fetch>();
const solve = vi.mocked(solveChallenge);
const now = new Date("2026-01-02T03:04:05Z").getTime();
const id = "11b48868-33cd-4500-abbf-0402a08c112f";
const signal = () => new AbortController().signal;
const attempt = (): ReportAttempt => ({
  id,
  details: reportDetails({
    message: "Camera did not start",
    os: "Linux",
    summary: "",
    replyTo: "",
  }),
});
const challenge = (token = "test-token", expiresAt = now + 300_000) =>
  Response.json({
    token,
    difficulty: 0,
    expiresAt: new Date(expiresAt).toISOString(),
  });
const success = (status = 201, reportId = id) =>
  Response.json(
    { ok: true, reportId, ...(status === 200 && { duplicate: true }) },
    { status },
  );
const failure = (
  status: number,
  error: string,
  retryAfter?: string,
  retryAfterSeconds?: number,
) =>
  Response.json(
    { ok: false, error, retryAfterSeconds },
    { status, headers: retryAfter ? { "Retry-After": retryAfter } : undefined },
  );
const sentBodies = () =>
  fetchMock.mock.calls
    .filter(([url]) => url === `${ISSUE_INTAKE_ORIGIN}/v1/reports`)
    .map(([, init]) => JSON.parse(init?.body as string));

beforeEach(() => {
  vi.setSystemTime(now);
  vi.stubGlobal("fetch", fetchMock);
  solve.mockReset().mockResolvedValue("0");
  fetchMock.mockReset();
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it.each([200, 201])(
  "accepts an acknowledged HTTP %s and omits credentials and referrers",
  async (status) => {
    fetchMock
      .mockResolvedValueOnce(challenge())
      .mockResolvedValueOnce(success(status));
    await new IssueIntake().submit(attempt(), signal());
    expect(fetchMock).toHaveBeenNthCalledWith(
      1,
      `${ISSUE_INTAKE_ORIGIN}/v1/challenge`,
      expect.objectContaining({
        method: "GET",
        credentials: "omit",
        referrerPolicy: "no-referrer",
        redirect: "error",
        mode: "cors",
      }),
    );
    expect(fetchMock).toHaveBeenNthCalledWith(
      2,
      `${ISSUE_INTAKE_ORIGIN}/v1/reports`,
      expect.objectContaining({
        method: "POST",
        credentials: "omit",
        referrerPolicy: "no-referrer",
        redirect: "error",
        headers: { "Content-Type": "application/json" },
      }),
    );
    expect(sentBodies()).toEqual([
      expect.objectContaining({ reportId: id, challengeNonce: "0" }),
    ]);
  },
);

it("refreshes an expired proof before POST and a rejected challenge once, keeping the ID", async () => {
  fetchMock
    .mockResolvedValueOnce(challenge("expired", now - 1))
    .mockResolvedValueOnce(challenge("first"))
    .mockResolvedValueOnce(failure(400, "invalid_challenge"))
    .mockResolvedValueOnce(challenge("second"))
    .mockResolvedValueOnce(success());
  solve.mockResolvedValueOnce(null);
  await new IssueIntake().submit(attempt(), signal());
  expect(sentBodies()).toEqual([
    expect.objectContaining({ reportId: id, challengeToken: "first" }),
    expect.objectContaining({ reportId: id, challengeToken: "second" }),
  ]);
});

it("stops after the refreshed challenge is rejected", async () => {
  fetchMock
    .mockResolvedValueOnce(challenge("first"))
    .mockResolvedValueOnce(failure(400, "invalid_challenge"))
    .mockResolvedValueOnce(challenge("second"))
    .mockResolvedValueOnce(failure(400, "invalid_challenge"));
  await expect(new IssueIntake().submit(attempt(), signal())).rejects.toThrow(
    /refreshed challenge/,
  );
  expect(fetchMock).toHaveBeenCalledTimes(4);
});

it.each([
  [409, "report_pending", /still being delivered/],
  [429, "rate_limited", /too many requests/],
  [502, "delivery_failed", /could not deliver/],
  [503, "service_unavailable", /temporarily unavailable/],
] as const)(
  "honors HTTP %s %s Retry-After before fetching another challenge",
  async (status, code, message) => {
    const intake = new IssueIntake();
    const report = attempt();
    fetchMock
      .mockResolvedValueOnce(challenge("first"))
      .mockResolvedValueOnce(failure(status, code, "30", 5))
      .mockResolvedValueOnce(challenge("second"))
      .mockResolvedValueOnce(success(200));
    await expect(intake.submit(report, signal())).rejects.toThrow(message);
    vi.setSystemTime(now + 29_000);
    await expect(intake.submit(report, signal())).rejects.toThrow(
      /retry after/,
    );
    expect(fetchMock).toHaveBeenCalledTimes(2);
    vi.setSystemTime(now + 30_000);
    await intake.submit(report, signal());
    expect(
      sentBodies().map((body) => [body.reportId, body.challengeToken]),
    ).toEqual([
      [id, "first"],
      [id, "second"],
    ]);
  },
);

it("handles rate limits on challenge requests, using the JSON delay when necessary", async () => {
  fetchMock.mockResolvedValueOnce(failure(429, "rate_limited", undefined, 60));
  const intake = new IssueIntake();
  await expect(intake.submit(attempt(), signal())).rejects.toThrow(
    /too many requests/,
  );
  expect(intake.retryAt).toBe(now + 60_000);
  expect(fetchMock).toHaveBeenCalledOnce();
});

it.each([
  [400, "invalid_report", /rejected the report format/],
  [400, "invalid_json", /rejected the report format/],
  [413, "body_too_large", /too large/],
  [415, "unsupported_media_type", /did not accept the report format/],
  [429, "duplicate_report", /identical report/],
] as const)(
  "reports HTTP %s %s without automatically resubmitting",
  async (status, code, message) => {
    fetchMock
      .mockResolvedValueOnce(challenge())
      .mockResolvedValueOnce(failure(status, code));
    await expect(new IssueIntake().submit(attempt(), signal())).rejects.toThrow(
      message,
    );
    expect(fetchMock).toHaveBeenCalledTimes(2);
  },
);

it("holds an ID conflict on the original attempt and permits an explicitly changed report", async () => {
  const intake = new IssueIntake();
  const report = attempt();
  fetchMock
    .mockResolvedValueOnce(challenge())
    .mockResolvedValueOnce(failure(409, "report_id_conflict"));
  await expect(intake.submit(report, signal())).rejects.toThrow(
    /earlier attempt/,
  );
  expect(intake.restriction(report)).toContain("separate report");
  await expect(intake.submit(report, signal())).rejects.toThrow(
    /different details/,
  );
  expect(fetchMock).toHaveBeenCalledTimes(2);
  const edited = {
    id: crypto.randomUUID(),
    details: reportDetails({ ...report.details, message: "Edited report" }),
  };
  fetchMock
    .mockResolvedValueOnce(challenge("new"))
    .mockResolvedValueOnce(success(201, edited.id));
  await intake.submit(edited, signal());
  expect(sentBodies().at(-1)).toMatchObject({
    reportId: edited.id,
    message: "Edited report",
  });
});

it("stops an ambiguous delivery retry after 23 hours and never discards the draft", async () => {
  const intake = new IssueIntake();
  const report = attempt();
  fetchMock
    .mockResolvedValueOnce(challenge())
    .mockRejectedValueOnce(new TypeError("disconnected"));
  await expect(intake.submit(report, signal())).rejects.toThrow(
    /submitting the report/,
  );
  expect(report.details.message).toBe("Camera did not start");
  expect(report.firstPostAt).toBe(now);
  vi.setSystemTime(now + 23 * 60 * 60 * 1000);
  await expect(intake.submit(report, signal())).rejects.toThrow(
    /retry window has ended/,
  );
  expect(fetchMock).toHaveBeenCalledTimes(2);
});

it("rejects malformed or out-of-range challenges before POST", async () => {
  fetchMock.mockResolvedValueOnce(
    Response.json({
      token: "test",
      difficulty: 25,
      expiresAt: new Date(now + 1000).toISOString(),
    }),
  );
  await expect(new IssueIntake().submit(attempt(), signal())).rejects.toThrow(
    /invalid challenge/,
  );
  expect(solve).not.toHaveBeenCalled();
  expect(fetchMock).toHaveBeenCalledOnce();
});

it("does not mistake an unrelated success body for an acknowledgement", async () => {
  fetchMock
    .mockResolvedValueOnce(challenge())
    .mockResolvedValueOnce(success(201, "unexpected-id"));
  await expect(new IssueIntake().submit(attempt(), signal())).rejects.toThrow(
    /unexpected response/,
  );
});

it("validates fields and rejects an oversize body before requesting a challenge", async () => {
  const intake = new IssueIntake();
  const report = attempt();
  report.details.message = "";
  await expect(intake.submit(report, signal())).rejects.toThrow(
    /Enter a description/,
  );
  report.details = reportDetails({
    ...report.details,
    message: "Valid text",
    logs: "\u0001".repeat(50_000),
  });
  await expect(intake.submit(report, signal())).rejects.toThrow(/65,536/);
  expect(fetchMock).not.toHaveBeenCalled();
});
