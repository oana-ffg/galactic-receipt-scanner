import { solveChallenge } from "./challenge";
import { ISSUE_INTAKE_ORIGIN } from "./endpoint";
import { serializeReport, validateReport, type ReportAttempt } from "./report";

const RETRY_WINDOW_MS = 23 * 60 * 60 * 1000;
const MAX_CHALLENGE_LIFETIME_MS = 300_000;
const FALLBACK_CHALLENGE_LIFETIME_MS = 270_000;
const REQUEST_TIMEOUT_MS = 45_000;

interface IntakeBody {
  ok?: unknown;
  error?: unknown;
  reportId?: unknown;
  duplicate?: unknown;
  retryAfterSeconds?: unknown;
  token?: unknown;
  difficulty?: unknown;
  expiresAt?: unknown;
}

function abortableRequest(signal: AbortSignal) {
  signal.throwIfAborted();
  const controller = new AbortController();
  const timeoutReason = new DOMException("Request timed out", "TimeoutError");
  const abort = () => controller.abort(signal.reason);
  signal.addEventListener("abort", abort, { once: true });
  const timer = setTimeout(
    () => controller.abort(timeoutReason),
    REQUEST_TIMEOUT_MS,
  );
  return {
    signal: controller.signal,
    timeoutReason,
    dispose() {
      clearTimeout(timer);
      signal.removeEventListener("abort", abort);
    },
  };
}

async function request(
  path: "/v1/challenge" | "/v1/reports",
  signal: AbortSignal,
  body?: string,
) {
  const stage =
    body === undefined ? "requesting a challenge" : "submitting the report";
  let aborter: ReturnType<typeof abortableRequest> | undefined;
  try {
    aborter = abortableRequest(signal);
    const response = await fetch(ISSUE_INTAKE_ORIGIN + path, {
      signal: aborter.signal,
      credentials: "omit",
      mode: "cors",
      cache: "no-store",
      redirect: "error",
      referrerPolicy: "no-referrer",
      ...(body === undefined
        ? { method: "GET" }
        : {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body,
          }),
    });
    const receivedAt = performance.now();
    const content = await response.text();
    let data: IntakeBody | null = null;
    try {
      const parsed: unknown = JSON.parse(content);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed))
        data = parsed;
    } catch (error) {
      // Gateways can send HTML or plain text. The status still carries their failure.
      if (!(error instanceof SyntaxError)) throw error;
    }
    return { response, data, receivedAt };
  } catch {
    signal.throwIfAborted();
    throw new Error(
      aborter && aborter.signal.reason === aborter.timeoutReason
        ? `The support service timed out while ${stage}.`
        : `Could not reach the support service while ${stage}.`,
    );
  } finally {
    aborter?.dispose();
  }
}

function retryAfter(
  response: Response,
  data: IntakeBody | null,
  seconds: number,
): number {
  const now = Date.now();
  const header = response.headers.get("Retry-After");
  if (header && /^\d+$/.test(header) && Number.isSafeInteger(Number(header)))
    return now + Number(header) * 1000;
  if (header && Number.isFinite(Date.parse(header))) return Date.parse(header);
  if (
    typeof data?.retryAfterSeconds === "number" &&
    Number.isSafeInteger(data.retryAfterSeconds) &&
    data.retryAfterSeconds >= 0
  )
    return now + data.retryAfterSeconds * 1000;
  return now + seconds * 1000;
}

export class IssueIntake {
  retryAt = 0;

  restriction(report?: ReportAttempt): string {
    if (report?.duplicate)
      return "Edit the report to send a separate report or use the options below.";
    if (report?.conflict)
      return "This report ID belongs to an earlier attempt with different details. Edit the report to send a separate report or use the options below.";
    if (
      report?.firstPostAt !== undefined &&
      Date.now() >= report.firstPostAt + RETRY_WINDOW_MS
    )
      return "The outcome of the earlier submission is unknown and its retry window has ended. Use the options below.";
    if (this.retryAt > Date.now())
      return `You can retry after ${new Date(this.retryAt).toLocaleString()}.`;
    return "";
  }

  async submit(report: ReportAttempt, signal: AbortSignal): Promise<void> {
    validateReport(report.details);
    serializeReport(report, "", "0"); // Reject bodies already too large before fetching a token.
    let refreshedExpired = false;
    let refreshedRejected = false;
    for (;;) {
      signal.throwIfAborted();
      this.requireRetryAllowed(report);
      const challenge = await this.challenge(report, signal);
      const nonce = await solveChallenge(challenge, signal);
      if (nonce === null || challenge.deadline <= performance.now()) {
        if (refreshedExpired)
          throw new Error(
            "The challenge expired before the report could be sent. Try again.",
          );
        refreshedExpired = true;
        continue;
      }

      const body = serializeReport(report, challenge.token, nonce);
      this.requireRetryAllowed(report);
      signal.throwIfAborted();
      const previousPostAt = report.firstPostAt;
      report.firstPostAt ??= Date.now();
      const { response, data } = await request("/v1/reports", signal, body);
      if (
        (response.status === 201 ||
          (response.status === 200 && data?.duplicate === true)) &&
        data?.ok === true &&
        data.reportId === report.id
      )
        return;
      // These responses rejected this POST before delivery. Any earlier
      // ambiguous attempt still keeps its original retry deadline.
      if ([400, 413, 415, 429].includes(response.status))
        report.firstPostAt = previousPostAt;
      if (
        response.status === 400 &&
        data?.error === "invalid_challenge" &&
        !refreshedRejected
      ) {
        refreshedRejected = true;
        continue;
      }
      this.rejectResponse(response, data, report);
    }
  }

  private requireRetryAllowed(report: ReportAttempt): void {
    const reason = this.restriction(report);
    if (reason) throw new Error(reason);
  }

  private async challenge(report: ReportAttempt, signal: AbortSignal) {
    const { response, data, receivedAt } = await request(
      "/v1/challenge",
      signal,
    );
    if (response.status !== 200) this.rejectResponse(response, data, report);
    const expiresAt =
      typeof data?.expiresAt === "string" ? Date.parse(data.expiresAt) : NaN;
    if (
      typeof data?.token !== "string" ||
      !data.token.trim() ||
      typeof data.difficulty !== "number" ||
      !Number.isInteger(data.difficulty) ||
      data.difficulty < 0 ||
      data.difficulty > 24 ||
      !Number.isFinite(expiresAt)
    )
      throw new Error(
        "The support service returned an invalid challenge. Try again.",
      );
    // Date is only available to cross-origin scripts when the service exposes it.
    const dateHeader = response.headers.get("Date");
    const serverTime = dateHeader === null ? NaN : Date.parse(dateHeader);
    const lifetime = Number.isFinite(serverTime)
      ? Math.min(MAX_CHALLENGE_LIFETIME_MS, Math.max(0, expiresAt - serverTime))
      : FALLBACK_CHALLENGE_LIFETIME_MS;
    return {
      token: data.token,
      difficulty: data.difficulty,
      deadline: receivedAt + lifetime,
    };
  }

  private rejectResponse(
    response: Response,
    data: IntakeBody | null,
    report: ReportAttempt,
  ): never {
    switch (response.status) {
      case 400:
        if (data?.error === "invalid_challenge")
          throw new Error(
            "The support service rejected the refreshed challenge. Try again.",
          );
        throw new Error(
          "The support service rejected the report format. Check the form and try again.",
        );
      case 409:
        if (data?.error === "report_pending") {
          this.retryAt = retryAfter(response, data, 30);
          throw new Error("This report is still being delivered.");
        }
        if (data?.error === "report_id_conflict") {
          report.conflict = true;
          throw new Error(
            "The support service could not match this report to the earlier attempt.",
          );
        }
        break;
      case 413:
        throw new Error(
          "The report is too large. Shorten it or turn off diagnostics.",
        );
      case 415:
        throw new Error(
          "The support service did not accept the report format. Use the options below.",
        );
      case 429:
        if (data?.error === "duplicate_report") {
          report.duplicate = true;
          throw new Error(
            "An identical report was recently submitted or is still being delivered.",
          );
        }
        this.retryAt = retryAfter(response, data, 60);
        throw new Error("The support service is receiving too many requests.");
      case 502:
        this.retryAt = retryAfter(response, data, 30);
        throw new Error("The support service could not deliver your report.");
      case 503:
        this.retryAt = retryAfter(response, data, 0);
        throw new Error("The support service is temporarily unavailable.");
    }
    throw new Error(
      `The support service returned an unexpected response (HTTP ${response.status}).`,
    );
  }
}
