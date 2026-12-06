// Regression lock (Pha 4 Smoke, vòng 3): Connect page crashed with React
// #310 ("Rendered more hooks than during the previous render") because
// `scanInFlightRef` (useRef) sat AFTER the `if (!load.data) return
// <ConnectPageSkeleton/>` early return — the first render (no data yet)
// skipped the hook, the render after data arrived added it, and React
// unmounted the whole app (black screen on /connect).
//
// This test pins the invariant in source: inside the Connect page
// component, every top-level hook call must appear before the skeleton
// early return. It is a static check because the web test harness runs
// pure-logic node tests only (no React renderer); the behavioural proof
// is the Pha 4 Smoke rerun on the fresh deploy.
//
// Run: `node --test web/tests/connect-hooks-order.test.ts` from the
// worktree root.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'

const here = dirname(fileURLToPath(import.meta.url))
const src = readFileSync(join(here, '..', 'src', 'pages', 'Connect.tsx'), 'utf8')
const lines = src.split('\n')

const earlyReturnIdx = lines.findIndex((l) => /if\s*\(!load\.data\)\s*return/.test(l))
// The page component ends where the next top-level function starts.
const componentEndIdx = lines.findIndex(
  (l, i) => i > earlyReturnIdx && /^function\s/.test(l),
)
const end = componentEndIdx === -1 ? lines.length : componentEndIdx

describe('Connect page hooks order', () => {
  it('has the skeleton early return the invariant is anchored on', () => {
    assert.ok(earlyReturnIdx >= 0, 'early return `if (!load.data) return` not found')
  })

  it('calls no hook after the skeleton early return', () => {
    const hookAfter = lines
      .slice(earlyReturnIdx + 1, end)
      .map((l, i) => ({ line: earlyReturnIdx + 2 + i, text: l }))
      .filter(({ text }) => /^\s{2}const\s+.*=\s*use[A-Z]/.test(text) || /^\s{2}use[A-Z][a-zA-Z]*\(/.test(text))
    assert.deepEqual(
      hookAfter,
      [],
      `hook(s) after early return (React #310): ${hookAfter.map((h) => `line ${h.line}`).join(', ')}`,
    )
  })

  it('declares scanInFlightRef before the early return', () => {
    const refIdx = lines.findIndex((l) => /const scanInFlightRef = useRef/.test(l))
    assert.ok(refIdx >= 0 && refIdx < earlyReturnIdx)
  })
})
