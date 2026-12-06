// Khóa nguồn Pha 2 Việc 4 — dải ghi chú trang Trình duyệt không được
// làm nhảy bố cục: note phủ absolute trên viewport (trước đây là hàng
// flex riêng, socket chập chờn lúc khởi động làm viewport nhảy 31px
// mỗi lần note bật/tắt, CLS đo thật 1,03), và ghi chú reauth không bị
// xóa bởi lần socket nối lại thoáng qua (chỉ khung hình về mới gỡ).
//
// Run: `node --test web/tests/browser-note-cls.test.ts` from the worktree root.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'

const here = dirname(fileURLToPath(import.meta.url))
const tsx = readFileSync(join(here, '..', 'src', 'components', 'KaggleScreen.tsx'), 'utf-8')
const css = readFileSync(join(here, '..', 'src', 'components', 'KaggleScreen.css'), 'utf-8')

describe('note trình duyệt không gây nhảy bố cục', () => {
  it('CSS note phủ absolute trên viewport, không còn hàng flex', () => {
    const block = css.match(/\.kite-browser__note \{([^}]*)\}/)
    assert.ok(block, 'thiếu khối .kite-browser__note')
    assert.match(block[1], /position:\s*absolute/)
    assert.doesNotMatch(block[1], /flex:\s*none/)
  })

  it('JSX note nằm trong viewport (sau thẻ mở viewport, trước canvas-wrap)', () => {
    const viewportAt = tsx.indexOf('className="kite-browser__viewport"')
    const noteAt = tsx.indexOf('className="kite-browser__note"')
    const canvasAt = tsx.indexOf('className="kite-browser__canvas-wrap"')
    assert.ok(viewportAt >= 0 && noteAt > viewportAt && canvasAt > noteAt,
      `viewport=${viewportAt} note=${noteAt} canvas=${canvasAt}`)
  })

  it('ghi chú reauth chỉ gỡ khi khung hình về, không gỡ ở connected thoáng qua', () => {
    assert.match(tsx, /if \(!reauthRef\.current\) setDisconnectedNote\(''\)/)
    const frameAt = tsx.indexOf("if (m.t === 'frame')")
    const clearAt = tsx.indexOf("setDisconnectedNote('')", frameAt)
    assert.ok(frameAt >= 0 && clearAt > frameAt && clearAt - frameAt < 400,
      'nhánh frame phải gỡ ghi chú mất kết nối')
    assert.match(tsx, /reauthRef\.current = true/)
    assert.match(tsx, /reauthRef\.current = false/)
  })
})
