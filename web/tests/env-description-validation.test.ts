// Pure-logic tests for the environment description length validation
// (Pha 3 Việc 2 — maxLength cắt lặng).
//
// Run: `node --test web/tests/env-description-validation.test.ts` from the
// worktree root (Node >= 22; envDescriptionValidation.ts imports nothing at
// runtime, so Node's native type-stripping imports the .ts source directly
// — same pattern as worker-form-validation.test.ts).
//
// The backend caps the repo description at 2000 characters
// (EnvPatchIn.description, environments_api.py). The three description
// fields used to carry maxLength={2000}: pasting a longer description
// silently lost the overflow and saved the truncated text. The limit must
// be reported at the field instead — these tests lock the rule (counted
// in code points like Python's len(), so 1001 emoji = 1001 characters,
// not 2002 UTF-16 units) and pin that Environments.tsx carries no
// maxLength prop anymore.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import {
  ENV_DESCRIPTION_MAX,
  envDescriptionErrorCode,
  envDescriptionLength,
} from '../src/pages/envDescriptionValidation.ts'

const envSource = readFileSync(new URL('../src/pages/Environments.tsx', import.meta.url), 'utf8')
const viSource = readFileSync(new URL('../src/i18n/vi.ts', import.meta.url), 'utf8')
const enSource = readFileSync(new URL('../src/i18n/en.ts', import.meta.url), 'utf8')

describe('mô tả môi trường — trần 2000 ký tự', () => {
  it('trần khớp backend EnvPatchIn (2000)', () => {
    assert.equal(ENV_DESCRIPTION_MAX, 2000)
  })

  it('rỗng và đúng 2000 ký tự thì hợp lệ', () => {
    assert.equal(envDescriptionErrorCode(''), null)
    assert.equal(envDescriptionErrorCode('a'.repeat(2000)), null)
    assert.equal(envDescriptionErrorCode('Mô tả ngắn'), null)
  })

  it('2001 ký tự thì lỗi tại trường', () => {
    assert.equal(envDescriptionErrorCode('a'.repeat(2001)), 'max')
    assert.equal(envDescriptionErrorCode('a'.repeat(5000)), 'max')
  })

  it('đếm theo code point như backend: 1001 emoji hợp lệ, 2001 emoji lỗi', () => {
    // HTML maxlength counts UTF-16 units and would cut 1001 emoji to
    // 1000; the backend counts code points, so the field validation must
    // too — 1001 emoji is a valid description.
    assert.equal(envDescriptionLength('😀'.repeat(1001)), 1001)
    assert.equal(envDescriptionErrorCode('😀'.repeat(1001)), null)
    assert.equal(envDescriptionErrorCode('😀'.repeat(2001)), 'max')
  })

  it('tiếng Việt có dấu đếm đúng số ký tự nhìn thấy', () => {
    assert.equal(envDescriptionLength('Mô tả'), 5)
    assert.equal(envDescriptionErrorCode('ế'.repeat(2001)), 'max')
  })
})

describe('không maxLength cắt lặng trong Environments (Pha 3 Việc 2)', () => {
  it('Environments.tsx không còn prop maxLength', () => {
    assert.ok(!/maxLength=\{/.test(envSource), 'Environments.tsx còn prop maxLength — bỏ và để validation tại trường báo')
  })

  it('cả ba bề mặt mô tả đều qua envDescriptionErrorCode', () => {
    const calls = envSource.match(/envDescriptionErrorCode\(/g) ?? []
    assert.ok(calls.length >= 3, `chỉ thấy ${calls.length} lời gọi envDescriptionErrorCode — cần đủ 3 bề mặt (tạo, Sửa mô tả, tab Ngữ cảnh)`)
  })

  it('khóa i18n lỗi mô tả có ở cả VI và EN', () => {
    assert.ok(viSource.includes('"env.description-error-max"'), 'vi.ts thiếu env.description-error-max')
    assert.ok(enSource.includes('"env.description-error-max"'), 'en.ts thiếu env.description-error-max')
  })
})
