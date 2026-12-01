import type { ScanState } from "../types";
import { APP_VERSION } from "./report";

export function browserEnvironment(userAgent: string) {
  const os = /\bAndroid\b/i.test(userAgent)
    ? "Android"
    : /\b(?:iPhone|iPad|iPod)\b/i.test(userAgent)
      ? "iOS/iPadOS"
      : /\bWindows\b/i.test(userAgent)
        ? "Windows"
        : /\bCrOS\b/i.test(userAgent)
          ? "ChromeOS"
          : /\bMacintosh\b/i.test(userAgent)
            ? "macOS"
            : /\bLinux\b/i.test(userAgent)
              ? "Linux"
              : "Unknown";
  const browsers = [
    ["Edge", /\b(?:Edg|EdgA|EdgiOS)\/(\d{1,4})[.\s]/],
    ["Opera", /\b(?:OPR|OPiOS)\/(\d{1,4})[.\s]/],
    ["Firefox", /\b(?:Firefox|FxiOS)\/(\d{1,4})[.\s]/],
    ["Chrome", /\b(?:Chrome|CriOS|Chromium)\/(\d{1,4})[.\s]/],
    ["Safari", /\bVersion\/(\d{1,4})[.\s].*\bSafari\//],
  ] as const;
  for (const [family, pattern] of browsers) {
    const major = pattern.exec(userAgent)?.[1];
    if (major) return { os, browser: `${family} ${major}` };
  }
  return { os, browser: "Unknown" };
}

export function externalDiagnostics(
  userAgent: string,
  cameraPage: boolean,
  state:
    Pick<ScanState, "cameraConnected" | "detectorReady" | "paused"> | undefined,
  recentEvents: readonly { event: string }[],
): string {
  const { os, browser } = browserEnvironment(userAgent);
  const assetPath = new URL(import.meta.url).pathname;
  const build = /^\/assets\/index-([\w-]{8})\.js$/.exec(assetPath)?.[1];
  const camera = !state
    ? "unknown"
    : state.cameraConnected === false
      ? "disconnected"
      : state.detectorReady === false
        ? "initializing"
        : state.paused === true
          ? "paused"
          : "ready";
  // Only count allowlisted event names. Their timestamps and data never leave the app.
  const cameraErrors = recentEvents.filter(
    ({ event }) => event === "camera.error",
  ).length;
  const runtimeErrors = recentEvents.filter(
    ({ event }) => event === "runtime.error",
  ).length;
  return [
    `App version: ${APP_VERSION}`,
    ...(build ? [`App build: ${build}`] : []),
    `Browser: ${browser}`,
    `OS: ${os}`,
    `View: ${cameraPage ? "phone camera" : "desktop scanner"}`,
    `Last reported camera state: ${camera}`,
    `Recent camera errors: ${cameraErrors}`,
    `Recent app runtime errors: ${runtimeErrors}`,
  ].join("\n");
}
