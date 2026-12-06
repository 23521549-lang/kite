// Unit tests for the Connect page pure logic (lane U9, Pha 4 vòng 3):
// scan-state machine labels, the client enable gate + switch locking,
// per-tab search (diacritic/case folding) + counts, and the
// auto-rescan decision after an edit.
//
// Run: `node --test web/tests/connect-logic.test.ts` from the worktree
// root (Node >= 22 type-stripping; connectLogic.ts imports nothing at
// runtime — same pattern as chat-ready.test.ts).

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import {
  canEnableConnect,
  connectSearchMatch,
  effectiveOn,
  enableSwitchDisabled,
  filterBySearch,
  foldSearchText,
  mcpHaystack,
  platformHaystack,
  scanLabelState,
  shouldAutoRescan,
  showRescanHint,
  skillHaystack,
  tabCounts,
  type ConnectItemLike,
} from '../src/pages/connectLogic.ts'

function item(partial: Partial<ConnectItemLike>): ConnectItemLike {
  return { id: 'x', name: 'X', enabled: false, last_scan: null, ...partial }
}

describe('scanLabelState — máy trạng thái nhãn quét', () => {
  it('chưa quét → unscanned; pass → safe; fail → warning; wait → waiting', () => {
    assert.equal(scanLabelState(item({}), false), 'unscanned')
    assert.equal(scanLabelState(item({ last_scan: { verdict: 'pass' } }), false), 'safe')
    assert.equal(scanLabelState(item({ last_scan: { verdict: 'fail' } }), false), 'warning')
    assert.equal(scanLabelState(item({ last_scan: { verdict: 'wait' } }), false), 'waiting')
  })

  it('đang quét thắng kết quả cũ (kể cả An toàn cũ) → scanning', () => {
    assert.equal(scanLabelState(item({ last_scan: { verdict: 'pass' } }), true), 'scanning')
    assert.equal(scanLabelState(item({}), true), 'scanning')
  })
})

describe('effectiveOn + showRescanHint — cờ bật vs trạng thái BE', () => {
  it('cờ bật còn True mà status Chờ quét (mã đổi ngoài API) → hiện tắt + gợi ý quét lại', () => {
    const stale = item({ enabled: true, status: 'pending_scan', last_scan: { verdict: 'pass' } })
    assert.equal(effectiveOn(stale), false)
    assert.equal(showRescanHint(stale), true)
  })

  it('status enabled → hiện bật; chưa quét thật → không gợi ý quét-lại-vì-mã-đổi', () => {
    assert.equal(effectiveOn(item({ enabled: true, status: 'enabled', last_scan: { verdict: 'pass' } })), true)
    assert.equal(showRescanHint(item({ status: 'pending_scan' })), false)
    assert.equal(showRescanHint(item({ status: 'pending_approval', last_scan: { verdict: 'pass' } })), false)
  })

  it('thiếu status (dữ liệu cũ) → theo cờ bật', () => {
    assert.equal(effectiveOn(item({ enabled: true })), true)
    assert.equal(effectiveOn(item({ enabled: false })), false)
  })
})

describe('canEnableConnect — cổng Bật phía client', () => {
  it('chỉ pass mới mở; chưa quét/fail/wait đều đóng', () => {
    assert.equal(canEnableConnect(item({ last_scan: { verdict: 'pass' } })).ok, true)
    assert.equal(canEnableConnect(item({})).ok, false)
    assert.equal(canEnableConnect(item({ last_scan: { verdict: 'fail' } })).ok, false)
    assert.equal(canEnableConnect(item({ last_scan: { verdict: 'wait' } })).ok, false)
  })

  it('lock lệch đóng cổng kể cả khi pass, với lý do lock', () => {
    const gate = canEnableConnect(item({ last_scan: { verdict: 'pass' }, lock_mismatch: true }))
    assert.equal(gate.ok, false)
    assert.equal(gate.reason, 'connect.enable.blocked-lock')
  })
})

describe('enableSwitchDisabled — khóa công tắc', () => {
  it('đang quét → khóa cả bật lẫn tắt (không bật chen giữa lúc quét)', () => {
    assert.equal(enableSwitchDisabled({ enabled: false, gateOk: true, enableBusy: false, scanBusy: true }), true)
    assert.equal(enableSwitchDisabled({ enabled: true, gateOk: true, enableBusy: false, scanBusy: true }), true)
  })

  it('đang tắt + cổng đóng → khóa; đang bật + cổng đóng → vẫn tắt tay được', () => {
    assert.equal(enableSwitchDisabled({ enabled: false, gateOk: false, enableBusy: false, scanBusy: false }), true)
    assert.equal(enableSwitchDisabled({ enabled: true, gateOk: false, enableBusy: false, scanBusy: false }), false)
  })

  it('đang gọi bật/tắt → khóa; trạng thái thường → mở', () => {
    assert.equal(enableSwitchDisabled({ enabled: false, gateOk: true, enableBusy: true, scanBusy: false }), true)
    assert.equal(enableSwitchDisabled({ enabled: false, gateOk: true, enableBusy: false, scanBusy: false }), false)
    assert.equal(enableSwitchDisabled({ enabled: true, gateOk: true, enableBusy: false, scanBusy: false }), false)
  })
})

describe('foldSearchText + connectSearchMatch — tìm kiếm tiếng Việt', () => {
  it('gấp dấu, đ→d, hoa thường', () => {
    assert.equal(foldSearchText('Công cụ Đang quét'), 'cong cu dang quet')
    assert.equal(foldSearchText('ĐƯỜNG DẪN'), 'duong dan')
  })

  it('không dấu khớp có dấu và ngược lại; hoa thường không quan trọng', () => {
    assert.equal(connectSearchMatch('cong cu', 'Công cụ GitHub'), true)
    assert.equal(connectSearchMatch('công cụ', 'Cong cu GitHub'), true)
    assert.equal(connectSearchMatch('QUET', 'quét bảo mật'), true)
    assert.equal(connectSearchMatch('dang', 'Đang bật'), true)
    assert.equal(connectSearchMatch('khong-co', 'Công cụ GitHub'), false)
  })

  it('truy vấn rỗng/toàn khoảng trắng khớp mọi thứ', () => {
    assert.equal(connectSearchMatch('', 'bất kỳ'), true)
    assert.equal(connectSearchMatch('   ', 'bất kỳ'), true)
  })
})

describe('filterBySearch + haystack từng tab', () => {
  const mcps = [
    { name: 'Filesystem', id: 'm1', kind: 'package', package_name: '@modelcontextprotocol/server-filesystem', version: '1.2.3' },
    { name: 'Máy chủ cục bộ', id: 'm2', kind: 'source', command: 'python3', path: '/srv/mcp-local' },
    { name: 'Remote xa', id: 'm3', kind: 'remote', url: 'https://mcp.example.com/mcp' },
  ]
  const skills = [
    { name: 'Kỹ năng viết', id: 's1', path: '/skills/viet-lach' },
    { name: 'Review code', id: 's2', path: '/skills/review' },
  ]
  const platforms = [
    { name: 'Công cụ GitHub', id: 'github', kind: 'platform', apiUrl: 'https://api.github.com' },
    { name: 'ntfy', id: 'ntfy', kind: 'platform', apiUrl: 'https://ntfy.sh' },
  ]

  it('MCP package tìm được theo tên gói + phiên bản (không chỉ tên hiển thị)', () => {
    assert.deepEqual(filterBySearch(mcps, 'server-filesystem', mcpHaystack).map((i) => i.id), ['m1'])
    assert.deepEqual(filterBySearch(mcps, '1.2.3', mcpHaystack).map((i) => i.id), ['m1'])
  })

  it('MCP tìm không dấu theo tên/path/url', () => {
    assert.deepEqual(filterBySearch(mcps, 'may chu', mcpHaystack).map((i) => i.id), ['m2'])
    assert.deepEqual(filterBySearch(mcps, 'mcp-local', mcpHaystack).map((i) => i.id), ['m2'])
    assert.deepEqual(filterBySearch(mcps, 'EXAMPLE.com', mcpHaystack).map((i) => i.id), ['m3'])
  })

  it('Skill tìm theo tên không dấu + path; tab độc lập với MCP', () => {
    assert.deepEqual(filterBySearch(skills, 'ky nang', skillHaystack).map((i) => i.id), ['s1'])
    assert.deepEqual(filterBySearch(skills, 'viet-lach', skillHaystack).map((i) => i.id), ['s1'])
    assert.deepEqual(filterBySearch(skills, 'server-filesystem', skillHaystack), [])
  })

  it('Công cụ tìm không dấu theo tên + địa chỉ API', () => {
    assert.deepEqual(filterBySearch(platforms, 'cong cu', platformHaystack).map((i) => i.id), ['github'])
    assert.deepEqual(filterBySearch(platforms, 'ntfy.sh', platformHaystack).map((i) => i.id), ['ntfy'])
  })
})

describe('tabCounts — đếm X mục · Y đang bật', () => {
  it('đếm trên tập đang hiển thị: Y ≤ X kể cả khi đang lọc', () => {
    const all = [
      { id: 'a', enabled: true },
      { id: 'b', enabled: true },
      { id: 'c', enabled: false },
    ]
    assert.deepEqual(tabCounts(all), { total: 3, on: 2 })
    assert.deepEqual(tabCounts(all.filter((i) => i.id === 'c')), { total: 1, on: 0 })
    assert.deepEqual(tabCounts([]), { total: 0, on: 0 })
  })

  it('bật/tắt/xóa → đếm lại đúng ngay', () => {
    let items = [
      { id: 'a', enabled: false },
      { id: 'b', enabled: false },
    ]
    assert.deepEqual(tabCounts(items), { total: 2, on: 0 })
    items = items.map((i) => (i.id === 'a' ? { ...i, enabled: true } : i))
    assert.deepEqual(tabCounts(items), { total: 2, on: 1 })
    items = items.filter((i) => i.id !== 'a')
    assert.deepEqual(tabCounts(items), { total: 1, on: 0 })
  })
})

describe('shouldAutoRescan — quét lại tự động sau sửa', () => {
  const scanned = { last_scan: { verdict: 'pass' } }
  const unscanned = { last_scan: null }

  it('đổi mã chạy + BE vô hiệu quét → quét lại', () => {
    assert.equal(shouldAutoRescan(scanned, unscanned, true), true)
  })

  it('đổi tên riêng + BE giữ quét → không quét lại', () => {
    assert.equal(shouldAutoRescan(scanned, scanned, false), false)
  })

  it('không đổi trường mã mà BE vẫn vô hiệu (mã nguồn stale ngoài API) → quét lại', () => {
    assert.equal(shouldAutoRescan(scanned, unscanned, false), true)
  })

  it('mục chưa từng quét: đổi mã → quét; chỉ đổi tên → không quét', () => {
    assert.equal(shouldAutoRescan(unscanned, unscanned, true), true)
    assert.equal(shouldAutoRescan(unscanned, unscanned, false), false)
  })

  it('BE còn giữ báo cáo thì không bao giờ quét lại, kể cả khi form tưởng mã đổi', () => {
    assert.equal(shouldAutoRescan(scanned, scanned, true), false)
  })
})
