// Pure logic for minting the Kaggle worker token in the create form
// (WorkerForm.tsx, Kaggle step 1): the token is minted exactly once per
// creation session and shown in the Secrets box before step 2 redeems it.
//
// "Once per session" must survive React StrictMode's double effect
// invocation (main.tsx mounts <StrictMode>): the first effect run starts
// the mint, the simulated unmount/remount runs the effect again with the
// same refs — the second run must not mint a second token (the backend
// keeps up to 10 pending digests for 24h, so a stray mint is a live,
// owner-invisible credential). WorkerForm therefore keeps a
// ``started`` ref that the cleanup does NOT reset; only the explicit
// "Cấp lại token" retry clears it. The single in-flight promise's
// handlers set state directly (React 18+ makes setState after a real
// unmount a harmless no-op), so the token still lands after a StrictMode
// remount instead of being dropped by an ``alive`` flag.

export interface KaggleMintGate {
  mode: string
  brand: string | null | undefined
  step: number
  token: string | null
  failed: boolean
  /** The mint for this creation session already started (ref, survives remounts). */
  started: boolean
}

/** True only when this effect run is the one that must start the mint. */
export function shouldMintKaggleToken(gate: KaggleMintGate): boolean {
  return (
    gate.mode === 'new' &&
    gate.brand === 'kaggle' &&
    gate.step === 1 &&
    !gate.token &&
    !gate.failed &&
    !gate.started
  )
}

export type KaggleMintOutcome = { token: string } | { failed: true }

/** A mint reply counts only when it carries a non-empty string token:
 * anything else is a failed mint (empty Secrets box + retry), never a
 * fabricated token. */
export function kaggleMintOutcome(reply: unknown): KaggleMintOutcome {
  if (reply !== null && typeof reply === 'object') {
    const token = (reply as { worker_token?: unknown }).worker_token
    if (typeof token === 'string' && token) return { token }
  }
  return { failed: true }
}
