import { version } from "../../package.json";

export const APP_VERSION = version.trim().replace(/^v/i, "");
export const PROJECT = "galactic-receipt-scanner";
export const GITHUB_ISSUES =
  "https://github.com/oana-ffg/galactic-receipt-scanner/issues";
export const SUMMARY_LIMIT = 160;
export const MESSAGE_LIMIT = 4000;
export const EMAIL_LIMIT = 254;
const LOG_BYTES = 50_000;
const BODY_BYTES = 65_536;
const encoder = new TextEncoder();
// Match the intake's single ASCII mailbox syntax, including its DNS domain rules.
const EMAIL =
  /^[a-z0-9!#$%&'*+/=?^_\x60{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_\x60{|}~-]+)*@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/i;

export interface ReportDetails {
  os: string;
  summary: string;
  message: string;
  replyTo: string;
  includeLogs: boolean;
  logs: string;
}

export interface ReportAttempt {
  id: string;
  details: ReportDetails;
  firstPostAt?: number;
  conflict?: boolean;
  duplicate?: boolean;
}

export function reportDetails(
  input: Omit<ReportDetails, "includeLogs" | "logs"> & { logs?: string },
): ReportDetails {
  return {
    os: input.os.trim(),
    summary: input.summary.trim(),
    message: input.message.trim(),
    replyTo: input.replyTo.trim(),
    includeLogs: Boolean(input.logs),
    logs: input.logs ?? "",
  };
}

export function validateReport(details: ReportDetails): void {
  const { os, summary, message, replyTo, includeLogs, logs } = details;
  if (!APP_VERSION || APP_VERSION.length > 64 || /[\r\n]/.test(APP_VERSION))
    throw new Error("The app version is invalid for issue reporting.");
  if (os.length > 120 || /[\r\n]/.test(os))
    throw new Error(
      "The operating system label is invalid for issue reporting.",
    );
  if (summary.length > SUMMARY_LIMIT || /[\r\n]/.test(summary))
    throw new Error("Use a single-line summary of at most 160 characters.");
  if (!message || message.length > MESSAGE_LIMIT)
    throw new Error("Enter a description between 1 and 4,000 characters.");
  if (
    replyTo &&
    (replyTo.length > EMAIL_LIMIT ||
      replyTo.indexOf("@") > 64 ||
      !EMAIL.test(replyTo) ||
      /[\r\n]/.test(replyTo))
  )
    throw new Error("Enter a single reply email address or leave it blank.");
  if (includeLogs && encoder.encode(logs).byteLength > LOG_BYTES)
    throw new Error(
      "The diagnostics exceed 50,000 bytes. Turn them off to send the report.",
    );
}

export function serializeReport(
  { id, details }: ReportAttempt,
  challengeToken: string,
  challengeNonce: string,
): string {
  const { os, summary, message, replyTo, includeLogs, logs } = details;
  const body = JSON.stringify({
    reportId: id,
    challengeToken,
    challengeNonce,
    project: PROJECT,
    appVersion: APP_VERSION,
    ...(os && { os }),
    ...(summary && { summary }),
    message,
    ...(replyTo && { replyTo }),
    includeLogs,
    ...(includeLogs && { logs }),
  });
  if (encoder.encode(body).byteLength > BODY_BYTES)
    throw new Error(
      "The report exceeds 65,536 bytes. Shorten it or turn off diagnostics.",
    );
  return body;
}

export function copyableReport({ id, details }: ReportAttempt): string {
  const { os, summary, message } = details;
  return [
    `Project: ${PROJECT}`,
    `Version: ${APP_VERSION}`,
    `OS: ${os}`,
    `Report ID: ${id}`,
    ...(summary ? [`Summary: ${summary}`] : []),
    "",
    message,
  ].join("\n");
}
