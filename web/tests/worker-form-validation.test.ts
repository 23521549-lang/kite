// Pure-logic tests for the worker form field validation (V3-9).
//
// Run: `node --test web/tests/worker-form-validation.test.ts` from the
// worktree root (Node >= 22; workerFormValidation.ts imports nothing at
// runtime, so Node's native type-stripping imports the .ts source
// directly — same pattern as meta-login.test.ts).
//
// These lock the field-level rules the Meta (Muse) form enforces before
// anything is sent: display name, model (Standard-only for Muse),
// gateway address (must be the local CLIProxyAPI sidecar), spending cap
// (non-negative number), and the sidecar key length. The functions
// return error codes; WorkerForm.tsx maps each code to an i18n key and
// shows it on the field that failed.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import {
  capErrorCode,
  editNameErrorCode,
  gatewayErrorCode,
  idleErrorCode,
  kaggleKernelErrorCode,
  modelErrorCode,
  museKeyErrorCode,
  nameErrorCode,
  normalizeCap,
  portErrorCode,
} from '../src/pages/workerFormValidation.ts'

// slugifyLabel lives in WorkerForm.tsx (the Python gate pins SLUG_RE there);
// extract its real source so these tests attack the shipped function, not a copy.
const formSource = readFileSync(new URL('../src/pages/WorkerForm.tsx', import.meta.url), 'utf8')
const slugMatch = formSource.match(/export function slugifyLabel\(label: string\): string \{([\s\S]*?)\n\}/)
assert.ok(slugMatch, 'không trích được slugifyLabel từ WorkerForm.tsx')
const slugifyLabel = new Function('label', slugMatch[1]) as (label: string) => string
const SLUG_RE = /^[a-z][a-z0-9-]{1,62}$/

const SIDECAR = 'http://127.0.0.1:8317/v1'
const MUSE_MODELS = ['muse-spark-1.3', 'muse-wonder-1.0']

describe('tên hiển thị (tạo mới)', () => {
  it('trống hoặc toàn khoảng trắng thì lỗi ở trường tên', () => {
    assert.equal(nameErrorCode('', ''), 'required')
    assert.equal(nameErrorCode('   ', ''), 'required')
  })

  it('quá 100 ký tự thì lỗi', () => {
    assert.equal(nameErrorCode('a'.repeat(101), 'a'.repeat(63)), 'required')
    assert.equal(nameErrorCode('a'.repeat(100), 'a'.repeat(63)), null)
  })

  it('tên không tạo được id (slug sai mẫu) thì lỗi slug', () => {
    assert.equal(nameErrorCode('123', '123'), 'slug')
    assert.equal(nameErrorCode('1a', '1a'), 'slug')
    assert.equal(nameErrorCode('!!!', ''), 'slug')
  })

  it('tên hợp lệ thì qua', () => {
    assert.equal(nameErrorCode('Kaggle của Thuận', 'kaggle-cua-thuan'), null)
    assert.equal(nameErrorCode('Meta chính', 'meta-chinh'), null)
  })
})

describe('tên hiển thị (sửa)', () => {
  it('xóa trắng tên đang có thì lỗi, không gửi được', () => {
    assert.equal(editNameErrorCode('', 'Meta chính'), 'required')
    assert.equal(editNameErrorCode('   ', 'Meta chính'), 'required')
  })

  it('worker chưa có tên (hiện id) thì để trống vẫn sửa được', () => {
    assert.equal(editNameErrorCode('', null), null)
    assert.equal(editNameErrorCode('', ''), null)
  })

  it('quá 100 ký tự thì lỗi max', () => {
    assert.equal(editNameErrorCode('a'.repeat(101), 'cũ'), 'max')
    assert.equal(editNameErrorCode('Tên mới', 'cũ'), null)
  })
})

describe('model', () => {
  it('trống thì lỗi ở trường model (mọi loại API/RunPod/Muse)', () => {
    assert.equal(modelErrorCode('', false, MUSE_MODELS), 'required')
    assert.equal(modelErrorCode('   ', true, MUSE_MODELS), 'required')
    assert.equal(modelErrorCode(undefined, false, MUSE_MODELS), 'required')
  })

  it('Muse chỉ nhận bản Standard', () => {
    assert.equal(modelErrorCode('muse-spark-1.3', true, MUSE_MODELS), null)
    assert.equal(modelErrorCode('muse-wonder-1.0', true, MUSE_MODELS), null)
    assert.equal(modelErrorCode('muse-spark-1.3-contributor', true, MUSE_MODELS), 'muse-standard')
    assert.equal(modelErrorCode('gpt-5', true, MUSE_MODELS), 'muse-standard')
  })

  it('loại API nhận mọi model không trống', () => {
    assert.equal(modelErrorCode('gpt-5', false, MUSE_MODELS), null)
    assert.equal(modelErrorCode('muse-spark-1.3-contributor', false, MUSE_MODELS), null)
  })
})

describe('địa chỉ gateway (Muse)', () => {
  it('trống thì lỗi required', () => {
    assert.equal(gatewayErrorCode('', SIDECAR), 'required')
    assert.equal(gatewayErrorCode('   ', SIDECAR), 'required')
    assert.equal(gatewayErrorCode(undefined, SIDECAR), 'required')
  })

  it('sai định dạng URL thì lỗi format', () => {
    assert.equal(gatewayErrorCode('khong-phai-url', SIDECAR), 'format')
    assert.equal(gatewayErrorCode('127.0.0.1:8317/v1', SIDECAR), 'format')
    assert.equal(gatewayErrorCode('ftp://127.0.0.1:8317/v1', SIDECAR), 'format')
  })

  it('URL hợp lệ nhưng không phải sidecar thì lỗi sidecar', () => {
    assert.equal(gatewayErrorCode('http://127.0.0.1:8317', SIDECAR), 'sidecar')
    assert.equal(gatewayErrorCode('http://localhost:8317/v1', SIDECAR), 'sidecar')
    assert.equal(gatewayErrorCode('https://api.meta.ai/v1', SIDECAR), 'sidecar')
  })

  it('đúng địa chỉ sidecar (kể cả dấu / cuối) thì qua', () => {
    assert.equal(gatewayErrorCode(SIDECAR, SIDECAR), null)
    assert.equal(gatewayErrorCode(`${SIDECAR}/`, SIDECAR), null)
    assert.equal(gatewayErrorCode(`  ${SIDECAR}  `, SIDECAR), null)
  })
})

describe('trần chi tiêu', () => {
  it('để trống nghĩa là không đặt trần — hợp lệ', () => {
    assert.equal(capErrorCode(null), null)
    assert.equal(capErrorCode(undefined), null)
    assert.equal(capErrorCode(''), null)
    assert.equal(capErrorCode('   '), null)
  })

  it('số không âm thì qua, kể cả 0', () => {
    assert.equal(capErrorCode(0), null)
    assert.equal(capErrorCode(10.5), null)
    assert.equal(capErrorCode('12.5'), null)
  })

  it('âm, chữ, NaN, vô cực thì lỗi ở trường trần chi', () => {
    assert.equal(capErrorCode(-1), 'invalid')
    assert.equal(capErrorCode(-0.01), 'invalid')
    assert.equal(capErrorCode('-5'), 'invalid')
    assert.equal(capErrorCode('abc'), 'invalid')
    assert.equal(capErrorCode('10usd'), 'invalid')
    assert.equal(capErrorCode(Number.NaN), 'invalid')
    assert.equal(capErrorCode(Number.POSITIVE_INFINITY), 'invalid')
  })

  it('normalizeCap đưa về số hoặc null để gửi', () => {
    assert.equal(normalizeCap(null), null)
    assert.equal(normalizeCap(''), null)
    assert.equal(normalizeCap(7), 7)
    assert.equal(normalizeCap('12.5'), 12.5)
  })
})

describe('khóa sidecar (Muse)', () => {
  it('để trống thì hợp lệ — Kite tự sinh khi tạo worker', () => {
    assert.equal(museKeyErrorCode(''), null)
    assert.equal(museKeyErrorCode(undefined), null)
  })

  it('có khóa mà ngắn hơn 24 ký tự thì lỗi', () => {
    assert.equal(museKeyErrorCode('ngan'), 'too-short')
    assert.equal(museKeyErrorCode('a'.repeat(23)), 'too-short')
    assert.equal(museKeyErrorCode('a'.repeat(24)), null)
  })

  it('khóa chứa ký tự điều khiển (xuống dòng ở giữa) thì lỗi riêng', () => {
    assert.equal(museKeyErrorCode('a'.repeat(12) + '\n' + 'a'.repeat(11)), 'control-chars')
    assert.equal(museKeyErrorCode('a'.repeat(24) + '\r'), null) // khoảng trắng cuối bị cắt như backend
  })
})

describe('slugifyLabel (trích từ WorkerForm.tsx)', () => {
  it('tên toàn ký tự đặc biệt/emoji thì slug rỗng → lỗi slug rõ ràng', () => {
    for (const name of ['!!!', '😀😀', '___', '你好世界']) {
      assert.equal(slugifyLabel(name), '')
      assert.equal(nameErrorCode(name, slugifyLabel(name)), 'slug')
    }
  })

  it('tên bắt đầu bằng số hoặc một chữ cái thì lỗi slug (id phải ≥2 ký tự, đầu là chữ)', () => {
    for (const name of ['123', '1abc', 'a', 'A']) {
      assert.equal(nameErrorCode(name, slugifyLabel(name)), 'slug', name)
    }
  })

  it('tên tiếng Việt/emoji lẫn chữ cho slug hợp lệ khớp mẫu backend', () => {
    const cases: [string, string][] = [
      ['Kaggle của Thuận', 'kaggle-cua-thuan'],
      ['Đà Nẵng', 'da-nang'],
      ['😀ab', 'ab'],
      ['İstanbul', 'istanbul'],
      ['e\u0301quipe', 'equipe'],
      ['-abc-', 'abc'],
      ['Muse 2.0', 'muse-2-0'],
    ]
    for (const [name, slug] of cases) {
      assert.equal(slugifyLabel(name), slug, name)
      assert.ok(SLUG_RE.test(slug))
      assert.equal(nameErrorCode(name, slug), null)
    }
  })

  it('tên dài bị cắt slug ở 63 ký tự và không để dấu - ở cuối', () => {
    const slug = slugifyLabel('a-'.repeat(50))
    assert.ok(slug.length <= 63 && !slug.endsWith('-'))
    assert.ok(SLUG_RE.test(slug))
    assert.equal(slugifyLabel('!' + 'a'.repeat(99)), 'a'.repeat(62))
  })

  it('ba cách viết cùng một tên cho cùng slug (trùng → backend 409)', () => {
    const slugs = ['Kaggle của Thuận', 'kaggle cua thuan', 'KAGGLE-CUA-THUAN'].map(slugifyLabel)
    assert.deepEqual([...new Set(slugs)], ['kaggle-cua-thuan'])
  })
})

describe('trần chi tiêu — ép kiểu lạ (U7)', () => {
  it('mảng/boolean/object không phải số trần hợp lệ', () => {
    assert.equal(capErrorCode([]), 'invalid')
    assert.equal(capErrorCode([5]), 'invalid')
    assert.equal(capErrorCode(true), 'invalid')
    assert.equal(capErrorCode(false), 'invalid')
    assert.equal(capErrorCode({}), 'invalid')
  })

  it('normalizeCap không bao giờ phát số âm hay số ép từ kiểu lạ', () => {
    assert.equal(normalizeCap(-1), null)
    assert.equal(normalizeCap('-5'), null)
    assert.equal(normalizeCap([]), null)
    assert.equal(normalizeCap(true), null)
    assert.equal(normalizeCap(0), 0)
  })
})

describe('độ dài tên đếm theo code point như backend (U7)', () => {
  it('60 emoji = 60 ký tự (không phải 120 đơn vị UTF-16)', () => {
    const name = '😀'.repeat(60)
    assert.equal(editNameErrorCode(name, 'cũ'), null)
    assert.equal(editNameErrorCode('😀'.repeat(101), 'cũ'), 'max')
  })
})

describe('không maxLength cắt lặng trong WorkerForm (Pha 3 Việc 2)', () => {
  // maxLength của trình duyệt cắt giá trị dán/gõ quá giới hạn mà không
  // báo: tên 101 ký tự thành 100 ký tự hợp lệ rồi được gửi đi (V3-B lỗi
  // #2 ở form chính, còn sót ở modal Kaggle). Giới hạn độ dài phải do
  // validation tại trường báo (nameErrorCode/editNameErrorCode ở trên),
  // nên WorkerForm không được còn prop maxLength nào — form này không có
  // trường mã cố định độ dài nào để ngoại lệ.
  it('WorkerForm.tsx không còn prop maxLength', () => {
    assert.ok(!/maxLength=\{/.test(formSource), 'WorkerForm.tsx còn prop maxLength — bỏ và để validation tại trường báo')
  })
})

describe('tự tắt sau (phút) — Pha 3 Việc 3', () => {
  // Backend (config.py) bắt idle_minutes 5–720 cho cả Kaggle lẫn RunPod.
  // Ô NumberInput min=0 mặc định kẹp số âm về 0 lúc rời ô: -3 thành 0 rồi
  // gửi đi, backend từ chối bằng thông báo cấu hình khó hiểu. Validation
  // phải chặn tại form trước khi gửi.
  it('trong khoảng 5–720 thì qua', () => {
    assert.equal(idleErrorCode(30), null)
    assert.equal(idleErrorCode(5), null)
    assert.equal(idleErrorCode(720), null)
    assert.equal(idleErrorCode('45'), null)
  })

  it('âm, 0, dưới 5, trên 720, thập phân, chữ thì lỗi', () => {
    assert.equal(idleErrorCode(-3), 'range')
    assert.equal(idleErrorCode(0), 'range')
    assert.equal(idleErrorCode(4), 'range')
    assert.equal(idleErrorCode(721), 'range')
    assert.equal(idleErrorCode(30.5), 'range')
    assert.equal(idleErrorCode('abc'), 'range')
    assert.equal(idleErrorCode(Number.NaN), 'range')
  })

  it('để trống thì lỗi (form luôn gửi idle, mặc định 30)', () => {
    assert.equal(idleErrorCode(null), 'range')
    assert.equal(idleErrorCode(''), 'range')
    assert.equal(idleErrorCode(undefined), 'range')
  })
})

describe('cổng pod (RunPod) — Pha 3 Việc 3', () => {
  it('1–65535 thì qua', () => {
    assert.equal(portErrorCode(8000), null)
    assert.equal(portErrorCode(1), null)
    assert.equal(portErrorCode(65535), null)
  })

  it('âm, 0, trên 65535, thập phân, chữ thì lỗi', () => {
    assert.equal(portErrorCode(-5), 'range')
    assert.equal(portErrorCode(0), 'range')
    assert.equal(portErrorCode(99999), 'range')
    assert.equal(portErrorCode(8000.5), 'range')
    assert.equal(portErrorCode('abc'), 'range')
  })
})

describe('kernel Kaggle — Pha 3 Việc 3', () => {
  // Mẫu backend _KERNEL: ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}/[a-z0-9][a-z0-9-]{0,99}$
  it('đúng dạng <user>/<slug> thì qua', () => {
    assert.equal(kaggleKernelErrorCode('han/kite-worker-moi'), null)
    assert.equal(kaggleKernelErrorCode('  han/kite-worker-moi  '), null)
  })

  it('trống thì lỗi required (form tạo/sửa có launch luôn cần kernel)', () => {
    assert.equal(kaggleKernelErrorCode(''), 'required')
    assert.equal(kaggleKernelErrorCode('   '), 'required')
    assert.equal(kaggleKernelErrorCode(undefined), 'required')
  })

  it('sai định dạng thì lỗi format', () => {
    assert.equal(kaggleKernelErrorCode('khong co dau gach'), 'format')
    assert.equal(kaggleKernelErrorCode('han/'), 'format')
    assert.equal(kaggleKernelErrorCode('/kite-worker'), 'format')
    assert.equal(kaggleKernelErrorCode('han/Kite_Worker'), 'format')
    assert.equal(kaggleKernelErrorCode('han/kite worker'), 'format')
    assert.equal(kaggleKernelErrorCode('a/b/c'), 'format')
  })
})

describe('NumberInput không kẹp lặng số âm (Pha 3 Việc 3)', () => {
  // Mantine NumberInput mặc định kẹp về min lúc rời ô (clampBehavior
  // 'blur'): trần quota GPU -5 thành 0 (quota 0 lưu im lặng), giá/giờ -2
  // thành 0 (chi phí pod ghi 0). Ô trần chi đã dùng clampBehavior="none"
  // để lỗi hiện tại trường; các ô số còn lại (quota GPU, tự tắt, giá/giờ,
  // cổng) phải cùng cách — số âm ở lại để validation báo.
  it('mọi NumberInput min=0 trong WorkerForm đều có clampBehavior="none"', () => {
    const starts = [...formSource.matchAll(/<NumberInput/g)].map((m) => m.index)
    assert.ok(starts.length >= 5, `chỉ thấy ${starts.length} NumberInput`)
    starts.forEach((start, i) => {
      const end = starts[i + 1] ?? start + 1500
      const input = formSource.slice(start, Math.min(end, start + 1500))
      assert.ok(
        input.includes('clampBehavior="none"'),
        `NumberInput thiếu clampBehavior="none": ${input.slice(0, 160)}`,
      )
    })
  })
})
