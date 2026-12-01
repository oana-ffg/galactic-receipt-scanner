import { createHash } from "node:crypto";
import { afterEach, expect, it, vi } from "vitest";
import { solveChallenge } from "./challenge";
import { hasLeadingZeroBits, searchNonce } from "./proof";

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("reads leading bits from the most significant end at byte and nibble boundaries", () => {
  expect(hasLeadingZeroBits(Uint8Array.of(0xff), 0)).toBe(true);
  expect(hasLeadingZeroBits(Uint8Array.of(0x01, 0), 8)).toBe(false);
  expect(hasLeadingZeroBits(Uint8Array.of(0, 0xff), 8)).toBe(true);
  expect(hasLeadingZeroBits(Uint8Array.of(0, 0x10), 12)).toBe(false);
  expect(hasLeadingZeroBits(Uint8Array.of(0, 0x0f), 12)).toBe(true);
  expect(hasLeadingZeroBits(Uint8Array.of(0, 0, 1, 0), 24)).toBe(false);
  expect(hasLeadingZeroBits(Uint8Array.of(0, 0, 0, 0xff), 24)).toBe(true);
});

it("solves SHA-256 over the UTF-8 token, separator and decimal nonce", async () => {
  const token = "test-intake-challenge";
  expect(await searchNonce(token, 0)).toBe("0");
  for (const difficulty of [8, 12]) {
    const nonce = await searchNonce(token, difficulty);
    expect(nonce).toMatch(/^\d+$/);
    const digest = createHash("sha256")
      .update(`${token}:${nonce}`)
      .digest("hex");
    expect(digest).toMatch(difficulty === 8 ? /^00/ : /^000/);
  }
});

it.each(["abort", "expire"] as const)(
  "terminates the proof worker on %s",
  async (end) => {
    vi.useFakeTimers();
    const worker = { postMessage: vi.fn(), terminate: vi.fn() };
    vi.stubGlobal(
      "Worker",
      class {
        constructor() {
          return worker;
        }
      },
    );
    const controller = new AbortController();
    const work = solveChallenge(
      { token: "test", difficulty: 24, deadline: performance.now() + 100 },
      controller.signal,
    );
    expect(worker.postMessage).toHaveBeenCalledWith({
      token: "test",
      difficulty: 24,
    });
    if (end === "abort") {
      controller.abort();
      await expect(work).rejects.toMatchObject({ name: "AbortError" });
    } else {
      await vi.advanceTimersByTimeAsync(100);
      await expect(work).resolves.toBeNull();
    }
    expect(worker.terminate).toHaveBeenCalledOnce();
  },
);
