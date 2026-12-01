const encoder = new TextEncoder();
const BATCH_SIZE = 32;

export function hasLeadingZeroBits(
  hash: Uint8Array,
  difficulty: number,
): boolean {
  const wholeBytes = Math.floor(difficulty / 8);
  const remainingBits = difficulty % 8;
  for (let index = 0; index < wholeBytes; index++)
    if (hash[index] !== 0) return false;
  return remainingBits === 0 || hash[wholeBytes] >>> (8 - remainingBits) === 0;
}

// Called only in the worker. Batching avoids waiting on each Web Crypto round trip.
export async function searchNonce(
  token: string,
  difficulty: number,
): Promise<string> {
  if (difficulty === 0) return "0";
  for (let start = 0; ; start += BATCH_SIZE) {
    const nonces = Array.from({ length: BATCH_SIZE }, (_, offset) =>
      String(start + offset),
    );
    const digests = await Promise.all(
      nonces.map((nonce) =>
        crypto.subtle.digest("SHA-256", encoder.encode(`${token}:${nonce}`)),
      ),
    );
    const match = digests.findIndex((hash) =>
      hasLeadingZeroBits(new Uint8Array(hash), difficulty),
    );
    if (match !== -1) return nonces[match];
  }
}
