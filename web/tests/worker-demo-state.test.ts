// Unit tests for the worker card demo-state labels (Việc 3/Worker bổ sung
// U5, Pha 2 vòng 3): the 4 demo chip labels (Sẵn sàng / Đang chạy / Đã tắt /
// Chưa kết nối) go through i18n workers.state.* instead of hard-coded
// Vietnamese, so the EN UI no longer shows Vietnamese status chips.
//
// Run: `node --test web/tests/worker-demo-state.test.ts` from the worktree
// root (Node >= 22; workerDemoState.ts imports types only and the i18n
// dicts import nothing at runtime — same pattern as monitor-normalize.test.ts).
//
// These lock: every workerState() key maps to a demo label key + color
// class; the temporary keys keep their demo grouping (starting → running;
// stopping/disabled/switch-off → off); every label key exists in both
// dicts; the VI texts are exactly the demo labels the e2e asserts
// ("Đang chạy", "Đã tắt"); the EN texts are the English equivalents.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { WORKER_DEMO_STATE } from '../src/pages/workerDemoState.ts'
import { vi } from '../src/i18n/vi.ts'
import { en } from '../src/i18n/en.ts'

const ALL_KEYS = ['disabled', 'switch-off', 'stopping', 'busy', 'idle', 'starting', 'offline'] as const

describe('worker demo state labels', () => {
  it('maps every workerState key to a label key and a known class', () => {
    assert.deepEqual(Object.keys(WORKER_DEMO_STATE).sort(), [...ALL_KEYS].sort())
    for (const key of ALL_KEYS) {
      const entry = WORKER_DEMO_STATE[key]
      assert.ok(entry.labelKey.startsWith('workers.state.'), `${key}: ${entry.labelKey}`)
      assert.ok(['ok', 'run', 'off'].includes(entry.cls), `${key}: ${entry.cls}`)
    }
  })

  it('keeps the demo grouping for temporary states', () => {
    assert.equal(WORKER_DEMO_STATE.idle.labelKey, 'workers.state.ready')
    assert.equal(WORKER_DEMO_STATE.busy.labelKey, 'workers.state.running')
    assert.equal(WORKER_DEMO_STATE.starting.labelKey, 'workers.state.running')
    assert.equal(WORKER_DEMO_STATE.stopping.labelKey, 'workers.state.off')
    assert.equal(WORKER_DEMO_STATE.disabled.labelKey, 'workers.state.off')
    assert.equal(WORKER_DEMO_STATE['switch-off'].labelKey, 'workers.state.off')
    assert.equal(WORKER_DEMO_STATE.offline.labelKey, 'workers.state.disconnected')
    assert.equal(WORKER_DEMO_STATE.idle.cls, 'ok')
    assert.equal(WORKER_DEMO_STATE.busy.cls, 'run')
    assert.equal(WORKER_DEMO_STATE.starting.cls, 'run')
    assert.equal(WORKER_DEMO_STATE.disabled.cls, 'off')
    assert.equal(WORKER_DEMO_STATE.offline.cls, 'off')
  })

  it('has every label key in both dicts with the demo VI texts', () => {
    const expectedVi: Record<string, string> = {
      'workers.state.ready': 'Sẵn sàng',
      'workers.state.running': 'Đang chạy',
      'workers.state.off': 'Đã tắt',
      'workers.state.disconnected': 'Chưa kết nối',
    }
    const expectedEn: Record<string, string> = {
      'workers.state.ready': 'Ready',
      'workers.state.running': 'Running',
      'workers.state.off': 'Off',
      'workers.state.disconnected': 'Not connected',
    }
    for (const key of ALL_KEYS) {
      const labelKey = WORKER_DEMO_STATE[key].labelKey
      assert.equal(vi[labelKey], expectedVi[labelKey], `vi ${labelKey}`)
      assert.equal(en[labelKey], expectedEn[labelKey], `en ${labelKey}`)
    }
  })
})
