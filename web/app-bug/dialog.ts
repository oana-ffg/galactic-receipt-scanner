import { diagnostics } from "../diagnostics";
import type { ScanState } from "../types";
import { browserEnvironment, externalDiagnostics } from "./diagnostics";
import { IssueIntake } from "./intake";
import {
  copyableReport,
  EMAIL_LIMIT,
  GITHUB_ISSUES,
  MESSAGE_LIMIT,
  reportDetails,
  SUMMARY_LIMIT,
  type ReportAttempt,
} from "./report";

export function mountAppBugReport(
  trigger: HTMLButtonElement,
  cameraPage: boolean,
  scanState: () => ScanState | undefined,
): void {
  const dialog = document.createElement("dialog");
  dialog.className = "app-bug-dialog";
  dialog.setAttribute("data-html2canvas-ignore", "");
  dialog.setAttribute("aria-labelledby", "app-bug-title");
  dialog.setAttribute("aria-describedby", "app-bug-description");
  dialog.innerHTML = `
    <h2 id="app-bug-title">Report App Bug (FireFun Games)</h2>
    <p id="app-bug-description">Send a text report to FireFun Games. Screenshots and receipts are never attached. Leave private receipt or account details out of the report. The app version and OS family are always sent, even with diagnostic logs off.</p>
    <form novalidate>
      <fieldset class="app-bug-fields">
        <label>Summary (optional)<input name="summary" maxlength="${SUMMARY_LIMIT}" autofocus></label>
        <label>Description<textarea name="message" rows="5" maxlength="${MESSAGE_LIMIT}" required></textarea></label>
        <label>Reply email (optional)<input name="replyTo" type="email" maxlength="${EMAIL_LIMIT}" autocomplete="off"></label>
        <label><input name="includeLogs" type="checkbox" autocomplete="off" aria-controls="app-bug-preview"> Include diagnostic logs</label>
        <div id="app-bug-preview" hidden>
          <label>Diagnostic text to be sent<textarea name="preview" rows="6" readonly></textarea></label>
        </div>
      </fieldset>
      <p class="error" role="alert"></p>
      <p class="app-bug-status" role="status" aria-label="Report status"></p>
      <div class="app-bug-actions">
        <button type="submit">Send report</button>
        <button type="button" class="secondary app-bug-close">Close</button>
      </div>
      <div class="app-bug-fallback" hidden>
        <div class="app-bug-actions">
          <button type="button" class="secondary app-bug-copy">Copy Report</button>
          <button type="button" class="secondary app-bug-copy-diagnostics" hidden>Copy diagnostics</button>
          <a href="${GITHUB_ISSUES}" target="_blank" rel="noopener noreferrer">Open Public GitHub Issues</a>
        </div>
        <p>GitHub issues are public — never post receipts, financial details, or personal info.</p>
        <p class="app-bug-copy-status" role="status"></p>
        <label class="app-bug-manual-copy" hidden>Text to copy<textarea rows="5" readonly></textarea></label>
      </div>
    </form>`;
  document.body.append(dialog);

  const form = dialog.querySelector("form")!;
  const fields = form.querySelector("fieldset")!;
  const summary = form.querySelector<HTMLInputElement>('[name="summary"]')!;
  const message = form.querySelector<HTMLTextAreaElement>('[name="message"]')!;
  const replyTo = form.querySelector<HTMLInputElement>('[name="replyTo"]')!;
  const includeLogs = form.querySelector<HTMLInputElement>(
    '[name="includeLogs"]',
  )!;
  const preview = form.querySelector<HTMLElement>("#app-bug-preview")!;
  const previewText = preview.querySelector("textarea")!;
  const error = form.querySelector<HTMLElement>(".error")!;
  const status = form.querySelector<HTMLElement>(".app-bug-status")!;
  const send = form.querySelector<HTMLButtonElement>('[type="submit"]')!;
  const close = form.querySelector<HTMLButtonElement>(".app-bug-close")!;
  const fallback = form.querySelector<HTMLElement>(".app-bug-fallback")!;
  const copy = form.querySelector<HTMLButtonElement>(".app-bug-copy")!;
  const copyDiagnostics = form.querySelector<HTMLButtonElement>(
    ".app-bug-copy-diagnostics",
  )!;
  const copyStatus = form.querySelector<HTMLElement>(".app-bug-copy-status")!;
  const manualCopy = form.querySelector<HTMLElement>(".app-bug-manual-copy")!;
  const manualText = manualCopy.querySelector("textarea")!;

  const intake = new IssueIntake();
  const { os } = browserEnvironment(navigator.userAgent);
  const attempts = new Map<string, ReportAttempt>();
  let controller: AbortController | undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let sent = false;
  includeLogs.checked = false;

  function details() {
    return reportDetails({
      os,
      summary: summary.value,
      message: message.value,
      replyTo: replyTo.value,
      logs: includeLogs.checked ? previewText.value : undefined,
    });
  }

  function matchingAttempt() {
    return attempts.get(JSON.stringify(details()));
  }

  function getAttempt() {
    const report = details();
    const key = JSON.stringify(report);
    const attempt = attempts.get(key) ?? {
      id: crypto.randomUUID(),
      details: report,
    };
    attempts.set(key, attempt);
    return attempt;
  }

  function update() {
    clearTimeout(timer);
    const restriction = intake.restriction(matchingAttempt());
    fields.disabled = Boolean(controller);
    fields.hidden = sent;
    send.disabled = Boolean(controller) || Boolean(restriction);
    send.hidden = sent;
    close.textContent = controller ? "Cancel sending" : "Close";
    copyDiagnostics.hidden = !includeLogs.checked;
    status.textContent = sent
      ? "Your report was submitted to FireFun Games."
      : controller
        ? "Preparing and sending your report…"
        : restriction;
    if (dialog.open && !controller && !sent && intake.retryAt > Date.now()) {
      timer = setTimeout(
        update,
        Math.min(intake.retryAt - Date.now(), 2_147_483_647),
      );
    }
  }

  function clearCopy() {
    copyStatus.textContent = "";
    manualCopy.hidden = true;
    manualText.value = "";
  }

  async function copyText(text: string, confirmation: string) {
    clearCopy();
    try {
      await navigator.clipboard.writeText(text);
      copyStatus.textContent = confirmation;
    } catch {
      manualText.value = text;
      manualCopy.hidden = false;
      manualText.focus();
      manualText.select();
      copyStatus.textContent =
        "Clipboard access is unavailable. Copy the selected text.";
    }
  }

  trigger.onclick = () => {
    if (sent) {
      form.reset();
      sent = false;
      attempts.clear();
      preview.hidden = true;
      previewText.value = "";
    }
    update();
    dialog.showModal();
    update();
  };
  close.onclick = () => {
    if (controller) controller.abort();
    else dialog.close();
  };
  dialog.addEventListener("cancel", (event) => {
    if (controller) {
      event.preventDefault();
      controller.abort();
    }
  });
  dialog.addEventListener("close", () => {
    clearTimeout(timer);
    clearCopy();
    trigger.focus();
  });
  form.oninput = () => {
    clearCopy();
    update();
  };
  includeLogs.onchange = () => {
    preview.hidden = !includeLogs.checked;
    previewText.value = includeLogs.checked
      ? externalDiagnostics(
          navigator.userAgent,
          cameraPage,
          scanState(),
          diagnostics.snapshot(),
        )
      : "";
    update();
  };
  copy.onclick = () =>
    void copyText(copyableReport(getAttempt()), "Report copied.");
  copyDiagnostics.onclick = () => {
    if (includeLogs.checked)
      void copyText(previewText.value, "Diagnostics copied.");
  };
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (controller || sent) return;
    if (intake.restriction(matchingAttempt())) {
      update();
      return;
    }
    const report = getAttempt();
    controller = new AbortController();
    error.textContent = "";
    clearCopy();
    fallback.hidden = true;
    update();
    close.focus();
    try {
      await intake.submit(report, controller.signal);
      sent = true;
    } catch (problem) {
      error.textContent = controller.signal.aborted
        ? report.firstPostAt === undefined
          ? "Sending was canceled. Your report is still here."
          : "Sending was canceled after submission started. You can retry to confirm delivery."
        : problem instanceof Error
          ? problem.message
          : "Could not submit the report. Try again or use the options below.";
      fallback.hidden = false;
    } finally {
      controller = undefined;
      update();
    }
  };
}
