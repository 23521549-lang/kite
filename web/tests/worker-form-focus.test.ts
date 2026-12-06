// Focus đầu modal form worker (Pha 3 review mẫu form hãng, vòng 3).
//
// Run: `node --test web/tests/worker-form-focus.test.ts` from web/.
//
// Modal form mở ra với khung xương Loading (preset đang tải) nên
// FocusTrap của Mantine kích hoạt trước khi field render: focus rơi vào
// nút đóng X ở header, autoFocus của React trên ô Tên không thắng được
// trap. Người dùng bàn phím mở form là phải Tab từ nút X mới tới ô đầu.
// Form phải tự đưa focus vào ô Tên hiển thị ngay khi field render thật
// (ref + effect một lần), modal chọn hãng đưa focus vào nút hãng đầu
// khi danh sách hãng về, và ô Tên ở Bước 2 Kaggle (mount lúc chuyển
// bước, trap đã chạy) nhận focus lúc mount.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const here = dirname(fileURLToPath(import.meta.url))
const formSource = readFileSync(join(here, '../src/pages/WorkerForm.tsx'), 'utf8')
const workersSource = readFileSync(join(here, '../src/pages/Workers.tsx'), 'utf8')

describe('focus đầu form worker (Pha 3 mẫu form hãng)', () => {
  it('ô Tên hiển thị có ref và effect đưa focus vào khi form render thật', () => {
    assert.ok(formSource.includes('nameInputRef'), 'thiếu nameInputRef trong WorkerForm')
    assert.ok(
      /nameInputRef\.current\?\.focus\(\)|nameInputRef\.current\.focus\(\)/.test(formSource),
      'thiếu lệnh focus() vào ô Tên hiển thị',
    )
    const nameFieldAt = formSource.indexOf('const nameField')
    assert.ok(nameFieldAt > 0, 'không thấy nameField')
    const nameField = formSource.slice(nameFieldAt, nameFieldAt + 1200)
    assert.ok(nameField.includes('ref={nameInputRef}'), 'ô Tên hiển thị chưa gắn ref={nameInputRef}')
  })

  it('ô Tên ở Bước 2 Kaggle nhận focus lúc mount (autoFocus)', () => {
    const step2At = formSource.indexOf('kaggle-step2-grid')
    assert.ok(step2At > 0, 'không thấy lưới Bước 2 Kaggle')
    const step2 = formSource.slice(step2At, step2At + 1200)
    assert.ok(step2.includes('autoFocus'), 'ô Tên Bước 2 Kaggle thiếu autoFocus')
  })

  it('modal chọn hãng đưa focus vào nút hãng đầu khi danh sách về', () => {
    assert.ok(workersSource.includes('brandGridRef'), 'thiếu brandGridRef trong Workers')
    assert.ok(
      /brandGridRef\.current\?\.querySelector/.test(workersSource) &&
        workersSource.includes("'.brand-pick'"),
      'thiếu effect focus nút hãng đầu (.brand-pick) khi danh sách hãng về',
    )
  })
})
