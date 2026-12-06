// Unit tests for plan file-name slugging (Pha 3, Việc 1-A).
//
// Run: `node --test web/tests/plan-name.test.ts` from the worktree root.
//
// The server contract (A6) only accepts ASCII plan file names
// (^[A-Za-z0-9][A-Za-z0-9._-]{0,119}\.md$, no ".."), while the add-plan
// form invites a human name ("vd: dọn inbox cuối tuần"). planFileName
// turns the typed name into a contract-safe file name; planTitle turns a
// file name back into the readable row title (demo: human title + file).

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { planFileName, planTitle } from '../src/pages/planName.ts'

const BE_RULE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,119}\.md$/

describe('planFileName — tên người dùng gõ → tên file hợp đồng A6', () => {
  it('tên tiếng Việt có dấu + khoảng trắng thành slug ASCII', () => {
    assert.equal(planFileName('Dọn inbox cuối tuần'), 'don-inbox-cuoi-tuan.md')
    assert.equal(planFileName('Kế hoạch rà soát tuần'), 'ke-hoach-ra-soat-tuan.md')
    assert.equal(planFileName('Pha3 ke hoach khong lich'), 'pha3-ke-hoach-khong-lich.md')
  })

  it('đ/Đ thành d, chữ hoa thành chữ thường', () => {
    assert.equal(planFileName('Đọc ĐẦU tuần'), 'doc-dau-tuan.md')
  })

  it('giữ nguyên tên file ASCII đã đúng dạng (có/không .md)', () => {
    assert.equal(planFileName('ke-hoach.md'), 'ke-hoach.md')
    assert.equal(planFileName('Ke_Hoach.2026'), 'ke_hoach.2026.md')
  })

  it('ký tự lạ thành gạch nối, không sinh "..", không dẫn đầu bằng dấu', () => {
    assert.equal(planFileName('  --báo cáo / tuần!! '), 'bao-cao-tuan.md')
    assert.equal(planFileName('a...b'), 'a.b.md')
    assert.equal(planFileName('../x'), 'x.md')
  })

  it('tên chỉ gồm ký tự lạ/rỗng: null (form hiện lỗi trường)', () => {
    assert.equal(planFileName(''), null)
    assert.equal(planFileName('   '), null)
    assert.equal(planFileName('!!!'), null)
    assert.equal(planFileName('.md'), null)
  })

  it('tên quá dài: cắt ở trần hợp đồng, vẫn qua regex máy chủ', () => {
    const out = planFileName('a'.repeat(200))
    assert.ok(out !== null)
    assert.match(out, BE_RULE)
    assert.ok(!out.includes('..'))
  })

  it('mọi đầu ra không-null đều qua regex máy chủ', () => {
    for (const raw of ['Kế hoạch', 'a b c', 'x'.repeat(150), 'T2/4/6 lúc 8h', 'ünïcödé']) {
      const out = planFileName(raw)
      assert.ok(out !== null, raw)
      assert.match(out, BE_RULE, raw)
      assert.ok(!out.includes('..'), raw)
    }
  })
})

describe('planTitle — tên file → tiêu đề hàng kế hoạch', () => {
  it('bỏ .md, gạch nối/gạch dưới thành khoảng trắng', () => {
    assert.equal(planTitle('ke-hoach-ra-soat-tuan.md'), 'ke hoach ra soat tuan')
    assert.equal(planTitle('a.md'), 'a')
    assert.equal(planTitle('ke_hoach.2026.md'), 'ke hoach.2026')
  })
})
