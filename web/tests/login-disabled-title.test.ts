// Luật UI 4 lock for the Login submit button (Pha 4 Usability loop-fix):
// while the button is disabled for missing input its title must name the
// fields still missing, and once every field is filled the button enables.
//
// Run: `node --test web/tests/login-disabled-title.test.ts` from the
// worktree root. The field logic is the pure helper Login.tsx renders
// with (loginMissing.ts); the wiring assertions read Login.tsx + the
// vi/en dictionaries so the title cannot silently detach from the logic.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { missingLoginFields } from '../src/pages/loginMissing.ts'

const LABELS = { username: 'Tên đăng nhập', password: 'Mật khẩu', code: 'Mã 2FA' }

describe('missingLoginFields (Login disabled reason)', () => {
  it('lists every missing field when the form is empty', () => {
    assert.deepEqual(missingLoginFields({ username: '', password: '', codeOk: false }, LABELS), [
      'Tên đăng nhập',
      'Mật khẩu',
      'Mã 2FA',
    ])
  })

  it('drops fields as they are filled', () => {
    assert.deepEqual(missingLoginFields({ username: 'han', password: '', codeOk: false }, LABELS), [
      'Mật khẩu',
      'Mã 2FA',
    ])
    assert.deepEqual(missingLoginFields({ username: 'han', password: 'secret', codeOk: false }, LABELS), ['Mã 2FA'])
  })

  it('is empty once username, password and code are all present', () => {
    assert.deepEqual(missingLoginFields({ username: 'han', password: 'secret', codeOk: true }, LABELS), [])
  })

  it('treats a whitespace-only username as missing', () => {
    assert.deepEqual(missingLoginFields({ username: '   ', password: 'secret', codeOk: true }, LABELS), [
      'Tên đăng nhập',
    ])
  })

  it('uses the caller-provided code label (recovery path)', () => {
    assert.deepEqual(
      missingLoginFields({ username: 'han', password: 'secret', codeOk: false }, { ...LABELS, code: 'Mã khôi phục' }),
      ['Mã khôi phục'],
    )
  })
})

describe('Login submit button wiring', () => {
  const login = readFileSync(new URL('../src/pages/Login.tsx', import.meta.url), 'utf-8')

  it('drives disabled and title from the same missing-fields list', () => {
    assert.match(login, /missingLoginFields\(/)
    assert.match(login, /disabled=\{submitDisabled\}/)
    assert.match(login, /title=\{submitTitle\}/)
    assert.match(login, /t\('login\.missing', \{ fields: missing\.join\(', '\) \}\)/)
  })

  it('has the login.missing title text in both dictionaries', () => {
    for (const lang of ['vi', 'en'] as const) {
      const dict = readFileSync(new URL(`../src/i18n/${lang}.ts`, import.meta.url), 'utf-8')
      assert.match(dict, new RegExp(`"login\\.missing": "[^"]*\\{fields\\}[^"]*"`), `${lang} login.missing`)
    }
  })
})
