import { searchNonce } from "./proof";

self.onmessage = async (
  event: MessageEvent<{ token: string; difficulty: number }>,
) => {
  const { token, difficulty } = event.data;
  try {
    self.postMessage(await searchNonce(token, difficulty));
  } catch {
    self.postMessage(null);
  }
};
