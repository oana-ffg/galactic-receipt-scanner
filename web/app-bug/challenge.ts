export interface Challenge {
  token: string;
  difficulty: number;
  deadline: number;
}

export function solveChallenge(
  { token, difficulty, deadline }: Challenge,
  signal: AbortSignal,
): Promise<string | null> {
  signal.throwIfAborted();
  const remaining = deadline - performance.now();
  if (remaining <= 0) return Promise.resolve(null);
  if (difficulty === 0) return Promise.resolve("0");

  return new Promise((resolve, reject) => {
    const worker = new Worker(new URL("./proof.worker.ts", import.meta.url));
    const timer = setTimeout(() => {
      cleanUp();
      resolve(null);
    }, remaining);
    const abort = () => {
      cleanUp();
      reject(signal.reason);
    };
    const fail = () => {
      cleanUp();
      reject(
        new Error("Could not compute the proof for this report. Try again."),
      );
    };
    const cleanUp = () => {
      clearTimeout(timer);
      signal.removeEventListener("abort", abort);
      worker.terminate();
    };
    signal.addEventListener("abort", abort, { once: true });
    worker.onmessage = (event: MessageEvent<string | null>) => {
      if (event.data === null) {
        fail();
        return;
      }
      cleanUp();
      resolve(event.data);
    };
    worker.onerror = (event) => {
      event.preventDefault();
      fail();
    };
    worker.onmessageerror = fail;
    worker.postMessage({ token, difficulty });
  });
}
