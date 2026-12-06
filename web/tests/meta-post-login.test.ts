// Pure-logic tests for the Meta (Muse) post-login chain (V3-5).
//
// Run: `node --test web/tests/meta-post-login.test.ts` from the worktree
// root (Node >= 22; metaPostLoginLogic.ts imports nothing at runtime, so
// Node's native type-stripping imports the .ts source directly — same
// pattern as meta-login.test.ts).
//
// These lock the chain after Meta login: the API-key field is refilled
// from GET /api/workers/muse/sidecar/key once login lands (the first-run
// key is minted by the login bootstrap, after the form already opened),
// Test-connection probes the sidecar base with that key, Create sends a
// muse worker with key/base/model and then realigns the sidecar via
// POST sidecar/start, and editing an existing Muse worker never sends
// api_key/base_url (the key is preserved by omission; the BE refuses
// those fields for Muse workers). The React wiring lives in
// WorkerForm.tsx; the flows here take injected deps so the call order
// (fetch key → test/create → start) is asserted, not assumed.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import {
  buildMuseCreateBody,
  buildMuseEditChanges,
  buildMuseTestBody,
  ensureMuseKey,
  museGatewayErrorCode,
  museKeyAfterFetch,
  museKeyLengthErrorCode,
  museModelErrorCode,
  normalizeMuseGateway,
  runMuseCreateFlow,
  runMuseEditTestFlow,
  runMuseTestFlow,
} from '../src/pages/metaPostLoginLogic.ts'

const BASE = 'http://127.0.0.1:8317/v1'
const MODELS = ['muse-spark-1.3', 'muse-wonder-1.0'] as const
const SIDECAR_KEY = 'k'.repeat(43) // token_urlsafe(32) length class
const ROTATED_KEY = 'r'.repeat(43)
const USER_KEY = 'u'.repeat(43)

const configured = (api_key: string) => ({ api_key, base_url: BASE, configured: true })
const unconfigured = { api_key: null, base_url: BASE, configured: false }

describe('điền key sidecar sau đăng nhập (lấy lại GET key)', () => {
  it('ô trống + sidecar đã có key (sau login bootstrap) → điền key thật', () => {
    const s = museKeyAfterFetch('', null, configured(SIDECAR_KEY), false)
    assert.equal(s.apiKey, SIDECAR_KEY)
    assert.equal(s.autoFilled, SIDECAR_KEY)
    assert.equal(s.noteCode, 'generated')
  })

  it('key tự điền cũ bị sidecar xoay key mới → cập nhật theo key mới', () => {
    const s = museKeyAfterFetch(SIDECAR_KEY, SIDECAR_KEY, configured(ROTATED_KEY), false)
    assert.equal(s.apiKey, ROTATED_KEY)
    assert.equal(s.autoFilled, ROTATED_KEY)
  })

  it('key người dùng tự gõ khác key sidecar → giữ nguyên và cảnh báo', () => {
    const s = museKeyAfterFetch(USER_KEY, null, configured(SIDECAR_KEY), false)
    assert.equal(s.apiKey, USER_KEY)
    assert.equal(s.autoFilled, null)
    assert.equal(s.noteCode, 'differs')
  })

  it('key đang nhập đúng key sidecar → giữ nguyên, nhận làm key tự điền', () => {
    const s = museKeyAfterFetch(SIDECAR_KEY, null, configured(SIDECAR_KEY), false)
    assert.equal(s.apiKey, SIDECAR_KEY)
    assert.equal(s.autoFilled, SIDECAR_KEY)
  })

  it('sidecar chưa có key (chưa login lần nào) → giữ ô trống, ghi rõ Kite tự sinh key khi bấm Đăng nhập Meta lần đầu', () => {
    const s = museKeyAfterFetch('', null, unconfigured, false)
    assert.equal(s.apiKey, '')
    assert.equal(s.autoFilled, null)
    assert.equal(s.noteCode, 'none')
  })

  it('đọc key lỗi → giữ nguyên ô, ghi rõ chưa đọc được', () => {
    const s = museKeyAfterFetch(USER_KEY, null, null, true)
    assert.equal(s.apiKey, USER_KEY)
    assert.equal(s.noteCode, 'unread')
  })

  it('ensureMuseKey: fetch thành công thì áp dụng, fetch hỏng thì giữ key hiện tại', async () => {
    const ok = await ensureMuseKey('', null, async () => configured(SIDECAR_KEY))
    assert.equal(ok.apiKey, SIDECAR_KEY)
    assert.equal(ok.fetchFailed, false)
    const bad = await ensureMuseKey(USER_KEY, null, async () => {
      throw new Error('HTTP 500')
    })
    assert.equal(bad.apiKey, USER_KEY)
    assert.equal(bad.fetchFailed, true)
  })
})

describe('gateway + model + độ dài key của worker Muse', () => {
  it('chuẩn hóa gateway: bỏ khoảng trắng và dấu / cuối', () => {
    assert.equal(normalizeMuseGateway(`  ${BASE}/  `), BASE)
    assert.equal(normalizeMuseGateway(BASE), BASE)
  })

  it('gateway đúng địa chỉ sidecar (kể cả thừa dấu /) thì không lỗi; địa chỉ khác thì lỗi kèm địa chỉ đúng', () => {
    assert.equal(museGatewayErrorCode(`${BASE}/`, BASE), null)
    assert.equal(museGatewayErrorCode(BASE, BASE), null)
    assert.equal(museGatewayErrorCode('http://127.0.0.1:9999/v1', BASE), 'gateway-sidecar')
    assert.equal(museGatewayErrorCode('', BASE), 'gateway-required')
  })

  it('model chỉ nhận bản Standard; trống thì báo cần model', () => {
    assert.equal(museModelErrorCode('muse-spark-1.3', MODELS), null)
    assert.equal(museModelErrorCode(' muse-wonder-1.0 ', MODELS), null)
    assert.equal(museModelErrorCode('muse-spark-1.3-contributor', MODELS), 'model-standard')
    assert.equal(museModelErrorCode('', MODELS), 'model-required')
  })

  it('key ngắn hơn 24 ký tự thì lỗi; trống hoặc đủ dài thì qua', () => {
    assert.equal(museKeyLengthErrorCode(''), null)
    assert.equal(museKeyLengthErrorCode(SIDECAR_KEY), null)
    assert.equal(museKeyLengthErrorCode('ngan'), 'key-too-short')
  })
})

describe('body tạo worker + body thử kết nối', () => {
  it('tạo worker: type muse, đúng key/base/model; trần tháng chỉ gửi khi có đặt', () => {
    const body = buildMuseCreateBody({
      label: ' Meta của Thuận ',
      slug: 'meta-cua-thuan',
      model: ' muse-spark-1.3 ',
      gateway: `${BASE}/`,
      apiKey: SIDECAR_KEY,
      cap: 50,
    })
    assert.deepEqual(body, {
      label: 'Meta của Thuận',
      id: 'meta-cua-thuan',
      type: 'muse',
      models: ['muse-spark-1.3'],
      base_url: BASE,
      api_key: SIDECAR_KEY,
      monthly_cap: 50,
    })
    const noCap = buildMuseCreateBody({ label: 'Meta', slug: 'meta', model: 'muse-wonder-1.0', gateway: BASE, apiKey: '' })
    assert.equal('monthly_cap' in noCap, false)
    // Key trống: không gửi api_key — BE tự sinh key worker rồi start căn lại.
    assert.equal('api_key' in noCap, false)
  })

  it('thử kết nối: đúng base 8317 + key + model, không kèm trường thừa', () => {
    assert.deepEqual(buildMuseTestBody({ model: 'muse-spark-1.3', gateway: `${BASE}/`, apiKey: SIDECAR_KEY }), {
      type: 'muse',
      base_url: BASE,
      api_key: SIDECAR_KEY,
      models: ['muse-spark-1.3'],
    })
  })
})

describe('luồng Thử kết nối sau đăng nhập', () => {
  it('lấy key sidecar trước, rồi thử đúng base + key đó + model', async () => {
    const calls: string[] = []
    const bodies: Record<string, unknown>[] = []
    const r = await runMuseTestFlow(
      {
        fetchKey: async () => {
          calls.push('key')
          return configured(SIDECAR_KEY)
        },
        test: async (body) => {
          calls.push('test')
          bodies.push(body)
          return { ok: true, detail: 'kết nối được; 2 model' }
        },
      },
      { model: 'muse-spark-1.3', gateway: BASE, apiKey: '', autoFilled: null, sidecarBaseUrl: BASE, allowedModels: MODELS },
    )
    assert.deepEqual(calls, ['key', 'test'])
    assert.deepEqual(bodies[0], { type: 'muse', base_url: BASE, api_key: SIDECAR_KEY, models: ['muse-spark-1.3'] })
    assert.equal(r.ok, true)
    if (r.ok) assert.equal(r.result.ok, true)
    assert.equal(r.keyState?.apiKey, SIDECAR_KEY)
  })

  it('không đọc được key và ô trống → báo lỗi rõ, không gọi thử kết nối với key trống', async () => {
    let testCalls = 0
    const r = await runMuseTestFlow(
      {
        fetchKey: async () => {
          throw new Error('Failed to fetch')
        },
        test: async () => {
          testCalls += 1
          return { ok: true }
        },
      },
      { model: 'muse-spark-1.3', gateway: BASE, apiKey: '', autoFilled: null, sidecarBaseUrl: BASE, allowedModels: MODELS },
    )
    assert.equal(r.ok, false)
    assert.equal(testCalls, 0)
    if (!r.ok) assert.equal(r.errorCode, 'key-unread-test')
  })

  it('sidecar chưa có key và ô trống → báo lỗi rõ, không gọi thử kết nối', async () => {
    let testCalls = 0
    const r = await runMuseTestFlow(
      {
        fetchKey: async () => unconfigured,
        test: async () => {
          testCalls += 1
          return { ok: true }
        },
      },
      { model: 'muse-spark-1.3', gateway: BASE, apiKey: '', autoFilled: null, sidecarBaseUrl: BASE, allowedModels: MODELS },
    )
    assert.equal(r.ok, false)
    assert.equal(testCalls, 0)
  })

  it('gateway sai hoặc model contributor → lỗi trước khi gọi mạng', async () => {
    let fetchCalls = 0
    let testCalls = 0
    const deps = {
      fetchKey: async () => {
        fetchCalls += 1
        return configured(SIDECAR_KEY)
      },
      test: async () => {
        testCalls += 1
        return { ok: true }
      },
    }
    const badGateway = await runMuseTestFlow(deps, {
      model: 'muse-spark-1.3',
      gateway: 'http://127.0.0.1:9999/v1',
      apiKey: SIDECAR_KEY,
      autoFilled: SIDECAR_KEY,
      sidecarBaseUrl: BASE,
      allowedModels: MODELS,
    })
    assert.equal(badGateway.ok, false)
    const badModel = await runMuseTestFlow(deps, {
      model: 'muse-spark-1.3-contributor',
      gateway: BASE,
      apiKey: SIDECAR_KEY,
      autoFilled: SIDECAR_KEY,
      sidecarBaseUrl: BASE,
      allowedModels: MODELS,
    })
    assert.equal(badModel.ok, false)
    assert.equal(fetchCalls, 0)
    assert.equal(testCalls, 0)
  })

  it('key tự gõ ngắn hơn 24 ký tự → lỗi độ dài, không gọi thử kết nối', async () => {
    let testCalls = 0
    const r = await runMuseTestFlow(
      {
        fetchKey: async () => configured(SIDECAR_KEY),
        test: async () => {
          testCalls += 1
          return { ok: true }
        },
      },
      { model: 'muse-spark-1.3', gateway: BASE, apiKey: 'ngan', autoFilled: null, sidecarBaseUrl: BASE, allowedModels: MODELS },
    )
    assert.equal(r.ok, false)
    assert.equal(testCalls, 0)
    if (!r.ok) assert.equal(r.errorCode, 'key-too-short')
  })
})

describe('luồng Tạo worker Muse → căn khóa sidecar', () => {
  it('thứ tự: lấy key → tạo worker (kèm key sidecar) → start căn khóa theo worker vừa tạo', async () => {
    const calls: string[] = []
    const createBodies: Record<string, unknown>[] = []
    const startIds: string[] = []
    const r = await runMuseCreateFlow(
      {
        fetchKey: async () => {
          calls.push('key')
          return configured(SIDECAR_KEY)
        },
        create: async (body) => {
          calls.push('create')
          createBodies.push(body)
          return { added: 'meta-cua-thuan', type: 'muse', restart_needed: true }
        },
        startSidecar: async (workerId) => {
          calls.push('start')
          startIds.push(workerId)
          return { running: true }
        },
      },
      {
        label: 'Meta của Thuận',
        slug: 'meta-cua-thuan',
        model: 'muse-spark-1.3',
        gateway: BASE,
        apiKey: '',
        autoFilled: null,
        sidecarBaseUrl: BASE,
        allowedModels: MODELS,
        startFailedText: 'không khởi động được sidecar',
      },
    )
    assert.deepEqual(calls, ['key', 'create', 'start'])
    assert.equal(createBodies[0]?.type, 'muse')
    assert.equal(createBodies[0]?.api_key, SIDECAR_KEY)
    assert.equal(createBodies[0]?.base_url, BASE)
    assert.deepEqual(createBodies[0]?.models, ['muse-spark-1.3'])
    assert.deepEqual(startIds, ['meta-cua-thuan'])
    assert.equal(r.workerId, 'meta-cua-thuan')
    assert.equal(r.startError, null)
    assert.equal(r.keyState.apiKey, SIDECAR_KEY)
  })

  it('response tạo không có id → start căn khóa bằng slug đã gửi', async () => {
    const startIds: string[] = []
    const r = await runMuseCreateFlow(
      {
        fetchKey: async () => configured(SIDECAR_KEY),
        create: async () => ({ restart_needed: true }),
        startSidecar: async (workerId) => {
          startIds.push(workerId)
          return {}
        },
      },
      {
        label: 'Meta',
        slug: 'meta-2',
        model: 'muse-wonder-1.0',
        gateway: BASE,
        apiKey: SIDECAR_KEY,
        autoFilled: SIDECAR_KEY,
        sidecarBaseUrl: BASE,
        allowedModels: MODELS,
        startFailedText: 'không khởi động được sidecar',
      },
    )
    assert.deepEqual(startIds, ['meta-2'])
    assert.equal(r.workerId, 'meta-2')
  })

  it('start căn khóa lỗi → worker vẫn được báo đã tạo kèm cảnh báo căn khóa', async () => {
    const r = await runMuseCreateFlow(
      {
        fetchKey: async () => configured(SIDECAR_KEY),
        create: async () => ({ added: 'meta-x', restart_needed: true }),
        startSidecar: async () => {
          throw new Error('cổng 8317 đang bị tiến trình khác giữ')
        },
      },
      {
        label: 'Meta X',
        slug: 'meta-x',
        model: 'muse-spark-1.3',
        gateway: BASE,
        apiKey: '',
        autoFilled: null,
        sidecarBaseUrl: BASE,
        allowedModels: MODELS,
        startFailedText: 'không khởi động được sidecar',
      },
    )
    assert.equal(r.res.added, 'meta-x')
    assert.match(String(r.startError), /8317/)
    // Chữ cảnh báo căn khóa nằm ở i18n workers.muse.start-warning (form
    // ghép với lý do gốc này); logic chỉ phải giữ nguyên lý do gốc.
    assert.equal(r.startError, 'cổng 8317 đang bị tiến trình khác giữ')
  })

  it('start ném lỗi không có message → startError là câu dự phòng form đưa vào', async () => {
    const r = await runMuseCreateFlow(
      {
        fetchKey: async () => configured(SIDECAR_KEY),
        create: async () => ({ added: 'meta-z', restart_needed: true }),
        startSidecar: async () => {
          throw ''
        },
      },
      {
        label: 'Meta Z',
        slug: 'meta-z',
        model: 'muse-spark-1.3',
        gateway: BASE,
        apiKey: '',
        autoFilled: null,
        sidecarBaseUrl: BASE,
        allowedModels: MODELS,
        startFailedText: 'could not start the sidecar',
      },
    )
    assert.equal(r.startError, 'could not start the sidecar')
  })

  it('tạo worker lỗi → lỗi lan lên, không gọi start', async () => {
    let startCalls = 0
    await assert.rejects(
      runMuseCreateFlow(
        {
          fetchKey: async () => configured(SIDECAR_KEY),
          create: async () => {
            throw new Error('id đã tồn tại')
          },
          startSidecar: async () => {
            startCalls += 1
            return {}
          },
        },
        {
          label: 'Meta',
          slug: 'meta',
          model: 'muse-spark-1.3',
          gateway: BASE,
          apiKey: '',
          autoFilled: null,
          sidecarBaseUrl: BASE,
          allowedModels: MODELS,
          startFailedText: 'không khởi động được sidecar',
        },
      ),
      /id đã tồn tại/,
    )
    assert.equal(startCalls, 0)
  })

  it('không đọc được key → vẫn tạo (BE tự sinh key) và vẫn start căn khóa', async () => {
    const createBodies: Record<string, unknown>[] = []
    let startCalls = 0
    const r = await runMuseCreateFlow(
      {
        fetchKey: async () => {
          throw new Error('HTTP 500')
        },
        create: async (body) => {
          createBodies.push(body)
          return { added: 'meta-y', restart_needed: true }
        },
        startSidecar: async () => {
          startCalls += 1
          return { running: true }
        },
      },
      {
        label: 'Meta Y',
        slug: 'meta-y',
        model: 'muse-spark-1.3',
        gateway: BASE,
        apiKey: '',
        autoFilled: null,
        sidecarBaseUrl: BASE,
        allowedModels: MODELS,
        startFailedText: 'không khởi động được sidecar',
      },
    )
    assert.equal('api_key' in (createBodies[0] ?? {}), false)
    assert.equal(startCalls, 1)
    assert.equal(r.startError, null)
  })
})

describe('sửa worker Muse có sẵn: key giữ nguyên', () => {
  const base = {
    label: 'Meta của Thuận',
    currentLabel: 'Meta của Thuận',
    model: 'muse-spark-1.3',
    currentModel: 'muse-spark-1.3',
    cap: null,
    initialCap: null,
    capPeriod: 'monthly' as const,
    allowedModels: MODELS,
  }

  it('không đổi gì → không có thay đổi nào để gửi', () => {
    assert.deepEqual(buildMuseEditChanges(base), { changes: {} })
  })

  it('đổi tên + model + trần tháng: chỉ gửi 3 trường đó, không bao giờ gửi key/gateway', () => {
    const r = buildMuseEditChanges({ ...base, label: 'Meta mới', model: 'muse-wonder-1.0', cap: 25 })
    assert.deepEqual(r, { changes: { label: 'Meta mới', models: ['muse-wonder-1.0'], monthly_cap: 25 } })
    if ('changes' in r) {
      assert.equal('api_key' in r.changes, false)
      assert.equal('base_url' in r.changes, false)
    }
  })

  it('xóa trần (để trống) gửi monthly_cap null; kỳ ngày gửi daily_cap', () => {
    assert.deepEqual(buildMuseEditChanges({ ...base, initialCap: 25, cap: null }), { changes: { monthly_cap: null } })
    assert.deepEqual(buildMuseEditChanges({ ...base, capPeriod: 'daily', initialCap: null, cap: 5 }), {
      changes: { daily_cap: 5 },
    })
  })

  it('model contributor khi sửa → lỗi, không tạo thay đổi', () => {
    const r = buildMuseEditChanges({ ...base, model: 'muse-wonder-1.0-contributor' })
    assert.equal('errorCode' in r, true)
    if ('errorCode' in r) assert.equal(r.errorCode, 'model-standard')
  })

  it('thử kết nối khi sửa: dùng key riêng của worker, thiếu key thì đọc lại rồi mới thử', async () => {
    const calls: string[] = []
    const bodies: Record<string, unknown>[] = []
    const r = await runMuseEditTestFlow(
      {
        fetchWorkerKey: async () => {
          calls.push('key')
          return configured(SIDECAR_KEY)
        },
        test: async (body) => {
          calls.push('test')
          bodies.push(body)
          return { ok: true }
        },
      },
      { model: 'muse-spark-1.3', editKey: null, sidecarBaseUrl: BASE, allowedModels: MODELS },
    )
    assert.deepEqual(calls, ['key', 'test'])
    assert.deepEqual(bodies[0], { type: 'muse', base_url: BASE, api_key: SIDECAR_KEY, models: ['muse-spark-1.3'] })
    assert.equal(r.ok, true)
    assert.equal(r.editKey, SIDECAR_KEY)
  })

  it('thử kết nối khi sửa: đã có key thì không đọc lại; đọc key hỏng thì báo lỗi, không thử', async () => {
    let fetchCalls = 0
    let testCalls = 0
    const deps = {
      fetchWorkerKey: async () => {
        fetchCalls += 1
        throw new Error('HTTP 409')
      },
      test: async () => {
        testCalls += 1
        return { ok: true }
      },
    }
    const withKey = await runMuseEditTestFlow(deps, {
      model: 'muse-spark-1.3',
      editKey: SIDECAR_KEY,
      sidecarBaseUrl: BASE,
      allowedModels: MODELS,
    })
    assert.equal(withKey.ok, true)
    assert.equal(fetchCalls, 0)
    assert.equal(testCalls, 1)
    const noKey = await runMuseEditTestFlow(deps, {
      model: 'muse-spark-1.3',
      editKey: null,
      sidecarBaseUrl: BASE,
      allowedModels: MODELS,
    })
    assert.equal(noKey.ok, false)
    assert.equal(testCalls, 1)
    if (!noKey.ok) assert.equal(noKey.errorCode, 'key-unread-test')
  })
})
