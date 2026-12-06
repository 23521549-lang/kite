// Source tests for fmtHours (Pha 3 Việc 2-B, lỗi B2): the Kaggle card's
// GPU quota value used to hard-code the Vietnamese unit ("21,5 giờ"), so
// the EN card still showed Vietnamese. fmtHours now takes the UI language
// and MetricCell passes it. Workers.api.ts cannot be imported by Node
// (extensionless '../api' import), so — like meta-login.test.ts — this
// pins the source text instead; the rendered EN/VI values are verified
// live in the Pha 3 Việc 2-B harness (viec2-b.md).
//
// Run: `node --test web/tests/worker-fmt-hours.test.ts` from the worktree
// root (Node >= 22).

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'

const api = readFileSync(new URL('../src/pages/Workers.api.ts', import.meta.url), 'utf8')
const page = readFileSync(new URL('../src/pages/Workers.tsx', import.meta.url), 'utf8')

describe('fmtHours language', () => {
  it('renders English hours when lang is en, Vietnamese demo text otherwise', () => {
    assert.ok(api.includes("export function fmtHours(value: number, lang: 'vi' | 'en' = 'vi')"))
    assert.ok(api.includes("value.toLocaleString('en-US', { maximumFractionDigits: 1 })} h`"))
    assert.ok(api.includes("value.toLocaleString('vi-VN', { maximumFractionDigits: 1 })} giờ`"))
  })

  it('MetricCell passes the UI language to every fmtHours call', () => {
    assert.ok(page.includes('fmtHours(parsed.remaining, language)'))
    assert.ok(page.includes('fmtHours(hours.remaining, language)'))
    assert.ok(page.includes('fmtHours(hours.total, language)'))
    assert.ok(!page.includes('fmtHours(parsed.remaining)'))
  })
})
