// Unit tests for the FE Monitor status normalization (lane U5, Pha 4 vòng 3).
//
// Run: `node --test web/tests/monitor-normalize.test.ts` from the worktree
// root (Node >= 22; monitorNormalize.ts and the i18n dicts import nothing at
// runtime — same pattern as chat-ready.test.ts).
//
// These lock: every BE status code (raw ok/down/not_configured/unknown and
// normalized healthy/error/off/unknown, plus FE-only 'slow') maps to the
// right FE status with a color and a VI+EN label; normalizeServices is
// idempotent across the two endpoint shapes; junk payload entries cannot
// crash the render.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import {
  normalizeLimits,
  normalizeServices,
  statusOf,
  STATUS_COLOR,
  type RawService,
  type ServiceStatus,
} from '../src/pages/monitorNormalize.ts'
import { vi } from '../src/i18n/vi.ts'
import { en } from '../src/i18n/en.ts'

describe('statusOf — mọi mã trạng thái BE', () => {
  const cases: [string, ServiceStatus][] = [
    ['ok', 'healthy'],
    ['down', 'error'],
    ['not_configured', 'off'],
    ['unknown', 'unknown'],
    ['healthy', 'healthy'],
    ['error', 'error'],
    ['off', 'off'],
    ['slow', 'slow'],
    ['garbage', 'unknown'],
    ['', 'unknown'],
    ['OK', 'unknown'],
  ]
  for (const [raw, expected] of cases) {
    it(`${JSON.stringify(raw)} → ${expected}`, () => {
      assert.equal(statusOf(raw), expected)
    })
  }

  it('mọi trạng thái FE đều có màu', () => {
    for (const status of ['healthy', 'slow', 'error', 'off', 'unknown'] as ServiceStatus[]) {
      assert.match(STATUS_COLOR[status], /^#[0-9a-f]{6}$/i, status)
    }
  })

  it('mọi trạng thái FE đều có nhãn VI + EN (monitor.status.*)', () => {
    for (const status of ['healthy', 'slow', 'error', 'off', 'unknown'] as ServiceStatus[]) {
      const key = `monitor.status.${status}` as keyof typeof vi
      assert.ok(vi[key], `vi thiếu ${key}`)
      assert.ok(en[key], `en thiếu ${key}`)
      assert.notEqual(vi[key], en[key], `${key} EN phải khác VI`)
    }
  })

  it('khóa template chi phí Giám sát đủ VI + EN kèm placeholder (không trùng khóa nhãn cũ)', () => {
    // Khóa *-line tách khỏi khóa nhãn ngắn cũ (monitor.cost.relay = "Relay"…):
    // trùng tên từng làm tsc đỏ TS1117 và runtime lấy template đè nhãn.
    const templates: [string, string[]][] = [
      ['monitor.cost.relay-line', ['${month}', '${pin}', '${pout}', '${today}']],
      ['monitor.cost.runpod-line', ['${cost}', '{hours}', '${price}']],
      ['monitor.cost.cap-day-line', ['${value}']],
      ['monitor.cost.cap-month-line', ['${value}']],
      ['monitor.cost.month-today', ['${month}', '${today}']],
      ['monitor.cost.kaggle-quota', ['{used}', '{quota}']],
    ]
    for (const [key, placeholders] of templates) {
      const k = key as keyof typeof vi
      assert.ok(vi[k], `vi thiếu ${key}`)
      assert.ok(en[k], `en thiếu ${key}`)
      for (const ph of placeholders) {
        assert.ok(vi[k].includes(ph), `${key} VI thiếu ${ph}`)
        assert.ok(en[k].includes(ph), `${key} EN thiếu ${ph}`)
      }
    }
    assert.equal(vi['monitor.cost.relay' as keyof typeof vi], 'Relay')
    assert.equal(vi['monitor.cost.cap-day' as keyof typeof vi], 'Trần ngày')
  })

  it('nhãn trạng thái worker Tổng quan đủ VI + EN và không render chữ VI cứng của util', () => {
    for (const key of ['disabled', 'switch-off', 'stopping', 'busy', 'idle', 'starting', 'offline']) {
      const k = `workers.state.${key}` as keyof typeof vi
      assert.ok(vi[k], `vi thiếu ${k}`)
      assert.ok(en[k], `en thiếu ${k}`)
      assert.notEqual(vi[k], en[k], `${k} EN phải khác VI`)
    }
    // st.label (util.workerState) là chữ VI cứng: badge 2D + nhãn 3D phải
    // đi qua useWorkerStateLabel()(st.key), không hiện st.label (U5 Pha 4).
    const panel = readFileSync(new URL('../src/pages/overview/OfficePanel.tsx', import.meta.url), 'utf8')
    const overview = readFileSync(new URL('../src/pages/Overview.tsx', import.meta.url), 'utf8')
    assert.ok(!panel.includes('{st.label}'), 'OfficePanel còn render st.label')
    assert.ok(panel.includes('stateLabel(st.key)'), 'OfficePanel phải dùng stateLabel(st.key)')
    assert.ok(!overview.includes('stateLabel: st.label'), 'Overview còn gán st.label cho cảnh 3D')
    assert.ok(overview.includes('stateLabel(st.key)'), 'Overview phải dùng stateLabel(st.key)')
  })
})

describe('normalizeServices — hai dạng endpoint cho cùng kết quả', () => {
  const raw: RawService[] = [
    {
      id: 'kaggle_browser',
      status: 'not_configured',
      latency_ms: null,
      uptime_ms: null,
      last_error: { at: '2026-12-03T00:00:00', message: 'chưa có phiên trình duyệt' },
      detail: 'chưa có phiên trình duyệt',
    },
    {
      id: 'postgres',
      status: 'ok',
      latency_ms: 4.2,
      uptime_ms: 3723500,
      last_error: null,
      detail: 'Postgres nhận kết nối',
    },
  ]
  const normalized: RawService[] = [
    {
      id: 'kaggle-browser',
      status: 'off',
      latency_ms: null,
      uptime_seconds: null,
      last_error: 'chưa có phiên trình duyệt',
      detail: 'chưa có phiên trình duyệt',
    },
    {
      id: 'postgres',
      status: 'healthy',
      latency_ms: 4.2,
      uptime_seconds: 3723.5,
      last_error: null,
      detail: 'Postgres nhận kết nối',
    },
  ]

  it('dạng thô và dạng đã chuẩn hóa ra cùng ServicesData (idempotent)', () => {
    assert.deepEqual(normalizeServices(raw), normalizeServices(normalized))
    const once = normalizeServices(raw)
    assert.deepEqual(normalizeServices(once.services as RawService[]), once)
  })

  it('uptime_note không bao giờ thành detail', () => {
    const out = normalizeServices([
      {
        id: 'gateway',
        status: 'down',
        latency_ms: null,
        uptime_note: 'chưa có dữ liệu thật: gateway không trả thời gian khởi động',
        last_error: { message: 'không gọi được gateway /status' },
        detail: null,
      },
    ])
    assert.equal(out.services[0].detail, null)
    assert.equal(out.services[0].last_error, 'không gọi được gateway /status')
  })
})

describe('normalizeServices — payload hỏng không sập render', () => {
  it('bỏ mục không phải object / id không phải chuỗi, giữ mục tốt', () => {
    const junk = [
      null,
      'gateway',
      42,
      { id: 7, status: 'ok' },
      { status: 'ok' },
      { id: 'gateway', status: 'ok', latency_ms: 1.5, last_error: null, detail: 'chạy' },
    ] as unknown as RawService[]
    const out = normalizeServices(junk)
    assert.deepEqual(out.services.map((s) => s.id), ['gateway'])
    assert.equal(out.services[0].status, 'healthy')
  })

  it('status/latency/message/detail sai kiểu → giá trị an toàn, không object lọt ra render', () => {
    const junk = [
      {
        id: 'gateway',
        status: 42,
        latency_ms: 'nhanh',
        uptime_ms: 'lâu',
        last_error: { message: { nested: true } },
        detail: '   ',
      },
    ] as unknown as RawService[]
    const out = normalizeServices(junk)
    assert.equal(out.services[0].status, 'unknown')
    assert.equal(out.services[0].latency_ms, null)
    assert.equal(out.services[0].uptime_seconds, null)
    assert.equal(out.services[0].last_error, null)
    assert.equal(out.services[0].detail, null)
  })

  it('latency/uptime vô hạn hoặc NaN → null (không hiện số hỏng)', () => {
    const out = normalizeServices([
      { id: 'gateway', status: 'ok', latency_ms: Infinity, uptime_ms: NaN, last_error: null },
    ])
    assert.equal(out.services[0].latency_ms, null)
    assert.equal(out.services[0].uptime_seconds, null)
  })
})

describe('normalizeLimits — trần chi phí gộp trong payload monitor-page', () => {
  it('khối system + progress đúng dạng → SystemLimitsInput của bảng chi phí', () => {
    const out = normalizeLimits({
      system: { daily_usd: 10, monthly_usd: 100, kaggle_quota_hours: 30, warn_pct: 50, corrupt: false },
      progress: { spend_month_usd: 25, monthly_cap_usd: 100, spend_month_pct: 25, at_warn: false },
    })
    assert.deepEqual(out, { daily_usd: 10, monthly_usd: 100, warn_pct: 50, spend_month_pct: 25 })
  })

  it('chưa đặt trần (null) giữ nguyên null, warn mặc định của BE đi qua', () => {
    const out = normalizeLimits({
      system: { daily_usd: null, monthly_usd: null, warn_pct: 80 },
      progress: { spend_month_pct: null },
    })
    assert.deepEqual(out, { daily_usd: null, monthly_usd: null, warn_pct: 80, spend_month_pct: null })
  })

  it('limits null/thiếu/không phải object → undefined (suy ngưỡng như fetch lỗi trước đây)', () => {
    assert.equal(normalizeLimits(null), undefined)
    assert.equal(normalizeLimits(undefined), undefined)
    assert.equal(normalizeLimits('limits'), undefined)
    assert.equal(normalizeLimits({}), undefined)
    assert.equal(normalizeLimits({ system: null, progress: {} }), undefined)
  })

  it('warn_pct hỏng → undefined; số không hữu hạn/sai kiểu → null, không sập render', () => {
    assert.equal(normalizeLimits({ system: { warn_pct: '80' }, progress: {} }), undefined)
    assert.equal(normalizeLimits({ system: { warn_pct: NaN }, progress: {} }), undefined)
    const out = normalizeLimits({
      system: { daily_usd: Infinity, monthly_usd: '100', warn_pct: 80 },
      progress: { spend_month_pct: NaN },
    })
    assert.deepEqual(out, { daily_usd: null, monthly_usd: null, warn_pct: 80, spend_month_pct: null })
  })

  it('thiếu progress → spend_month_pct null (trần vẫn hiện, trạng thái suy từ chi ngày)', () => {
    const out = normalizeLimits({ system: { daily_usd: 5, monthly_usd: null, warn_pct: 80 } })
    assert.deepEqual(out, { daily_usd: 5, monthly_usd: null, warn_pct: 80, spend_month_pct: null })
  })
})
