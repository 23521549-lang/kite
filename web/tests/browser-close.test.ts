// Pure-logic tests for browser screen WebSocket close-code handling.
//
// Run: `node --test web/tests/browser-close.test.ts` from the worktree root
// (Node >= 22; browserCloseLogic.ts imports nothing at runtime, so Node's
// native type-stripping imports the .ts source directly — same pattern as
// kaggle-mint.test.ts).
//
// These lock the 4403 contract (Pha 3 Việc 2A, ca 4c): a session that moved
// to a new IP/browser must be sent to re-authenticate — never retried (the
// old session is closed 4403 again) and never probed via status (reads still
// pass on a drifted session, so the probe would wrongly say "reconnecting"
// and the page would sit on the opening skeleton forever).

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { closeCodeAction, retriesAfterClose } from '../src/pages/browserCloseLogic.ts'

describe('closeCodeAction', () => {
  it('4401 is session-over (sign-in flow handles it)', () => {
    assert.equal(closeCodeAction(4401), 'session-over')
  })

  it('4403 is reauth (drifted session must re-authenticate)', () => {
    assert.equal(closeCodeAction(4403), 'reauth')
  })

  it('4503 is not-started (backend already distinguished it)', () => {
    assert.equal(closeCodeAction(4503), 'not-started')
  })

  it('4502 and abnormal drops are probed against real status', () => {
    assert.equal(closeCodeAction(4502), 'probe')
    assert.equal(closeCodeAction(1006), 'probe')
    assert.equal(closeCodeAction(1011), 'probe')
    assert.equal(closeCodeAction(1000), 'probe')
  })
})

describe('retriesAfterClose', () => {
  it('never retries 4401 or 4403', () => {
    assert.equal(retriesAfterClose(4401), false)
    assert.equal(retriesAfterClose(4403), false)
  })

  it('retries 4503 and probed drops', () => {
    assert.equal(retriesAfterClose(4503), true)
    assert.equal(retriesAfterClose(4502), true)
    assert.equal(retriesAfterClose(1006), true)
  })
})
