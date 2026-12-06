// Pure-logic tests for the Kaggle create-form token mint (Unit U2).
//
// Run: `node --test web/tests/kaggle-mint.test.ts` from the worktree root
// (Node >= 22; kaggleMintLogic.ts imports nothing at runtime, so Node's
// native type-stripping imports the .ts source directly — same pattern as
// meta-post-login.test.ts).
//
// These lock "mint exactly once per creation session": StrictMode runs
// the mount effect twice with the same refs, and the second run must not
// mint again; returning to step 1 with a token must not remint; only the
// explicit retry (started cleared, failed cleared) may mint again; a
// reply without a non-empty string token is a failed mint, never a
// fabricated token.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { kaggleMintOutcome, shouldMintKaggleToken } from '../src/pages/kaggleMintLogic.ts'

const BASE = { mode: 'new', brand: 'kaggle', step: 1, token: null, failed: false, started: false }

describe('shouldMintKaggleToken', () => {
  it('mints on first reaching Kaggle step 1 of a new worker', () => {
    assert.equal(shouldMintKaggleToken(BASE), true)
  })

  it('does not mint twice: a StrictMode remount sees started=true', () => {
    // First effect run: mint starts, started flips true synchronously.
    // The remount runs the effect again with the same ref: no second mint.
    assert.equal(shouldMintKaggleToken({ ...BASE, started: true }), false)
  })

  it('does not remint when returning to step 1 with a token', () => {
    assert.equal(shouldMintKaggleToken({ ...BASE, token: 'tok-1', started: true }), false)
    assert.equal(shouldMintKaggleToken({ ...BASE, token: 'tok-1' }), false)
  })

  it('does not auto-remint after a failed mint (retry is explicit)', () => {
    assert.equal(shouldMintKaggleToken({ ...BASE, failed: true, started: true }), false)
  })

  it('mints again only after the retry reset (started+failed cleared)', () => {
    assert.equal(shouldMintKaggleToken({ ...BASE, failed: false, started: false }), true)
  })

  it('never mints outside Kaggle creation step 1', () => {
    assert.equal(shouldMintKaggleToken({ ...BASE, mode: 'edit' }), false)
    assert.equal(shouldMintKaggleToken({ ...BASE, brand: 'meta' }), false)
    assert.equal(shouldMintKaggleToken({ ...BASE, brand: null }), false)
    assert.equal(shouldMintKaggleToken({ ...BASE, step: 2 }), false)
  })
})

describe('kaggleMintOutcome', () => {
  it('accepts a non-empty string token', () => {
    assert.deepEqual(kaggleMintOutcome({ worker_token: 'tok-abc', next: 'x' }), { token: 'tok-abc' })
  })

  it('treats a missing, empty or non-string token as a failed mint', () => {
    for (const reply of [{}, { worker_token: '' }, { worker_token: 42 }, { worker_token: null }, null, undefined, 'tok', []]) {
      assert.deepEqual(kaggleMintOutcome(reply), { failed: true }, JSON.stringify(reply))
    }
  })
})
