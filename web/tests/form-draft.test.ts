// Pure-logic tests for the form draft store (fix-draft-language, Pha 3).
//
// Run: `node --test web/tests/form-draft.test.ts` from the worktree root
// (Node >= 22; formDraft.ts imports nothing at runtime, so Node's native
// type-stripping imports the .ts source directly — same pattern as
// worker-form-validation.test.ts).
//
// The bug: changing VI↔EN forces a trip to /settings, which unmounts the
// open form; component-local useState loses everything typed. The fix
// keeps a draft snapshot per form outside the component tree: the form
// seeds from the draft on mount, writes the draft on every field change,
// and clears it only after a successful submit. These tests lock the
// store semantics, the key scheme, the seed merge, and the wiring in the
// shipped form sources.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import {
  benchAddDraftKey,
  chatComposerDraftKey,
  connectDraftKey,
  createDraftStore,
  envCreateDraftKey,
  envDescDraftKey,
  envPatDraftKey,
  formDrafts,
  knowledgeDraftKey,
  seedFromDraft,
  settingsDraftKey,
  taskNewDraftKey,
  workerDraftKey,
} from '../src/formDraft.ts'

describe('kho nháp: ghi / đọc / xóa', () => {
  it('chưa ghi thì get trả undefined, has trả false', () => {
    const store = createDraftStore()
    assert.equal(store.get('worker:new:openai'), undefined)
    assert.equal(store.has('worker:new:openai'), false)
  })

  it('ghi rồi đọc lại đúng snapshot (mô phỏng unmount → mount lại)', () => {
    const store = createDraftStore()
    const snapshot = { label: 'Nháp OpenAI', values: { api_key: 'sk-1', model: 'gpt-x', cap: 42.5 } }
    store.set('worker:new:openai', snapshot)
    // Component unmounts (route change); a fresh mount reads the same store.
    const restored = store.get<typeof snapshot>('worker:new:openai')
    assert.deepEqual(restored, snapshot)
    assert.equal(store.has('worker:new:openai'), true)
  })

  it('ghi đè cập nhật snapshot mới nhất', () => {
    const store = createDraftStore()
    store.set('k', { label: 'một' })
    store.set('k', { label: 'hai' })
    assert.deepEqual(store.get('k'), { label: 'hai' })
  })

  it('clear chỉ xóa đúng khóa đó (gửi thành công không đụng nháp form khác)', () => {
    const store = createDraftStore()
    store.set('worker:new:openai', { label: 'A' })
    store.set('worker:new:anthropic', { label: 'B' })
    store.clear('worker:new:openai')
    assert.equal(store.get('worker:new:openai'), undefined)
    assert.deepEqual(store.get('worker:new:anthropic'), { label: 'B' })
  })

  it('snapshot lưu là bản sao nông: sửa object gốc sau khi ghi không đổi nháp đã lưu', () => {
    const store = createDraftStore()
    const snapshot: Record<string, unknown> = { label: 'gốc', cap: 10 }
    store.set('k', snapshot)
    snapshot.label = 'đã sửa ngoài'
    assert.deepEqual(store.get('k'), { label: 'gốc', cap: 10 })
  })

  it('kho dùng chung formDrafts là một instance duy nhất của phiên', () => {
    formDrafts.set('__probe__', { ok: true })
    assert.deepEqual(formDrafts.get('__probe__'), { ok: true })
    formDrafts.clear('__probe__')
    assert.equal(formDrafts.get('__probe__'), undefined)
  })
})

describe('khóa nháp theo form', () => {
  it('worker tạo mới: mỗi hãng một khóa, không lẫn nhau', () => {
    const keys = ['openai', 'anthropic', 'meta', 'kaggle', 'runpod', 'deepseek'].map((b) => workerDraftKey('new', b))
    assert.equal(new Set(keys).size, keys.length)
    assert.equal(workerDraftKey('new', 'openai'), 'worker:new:openai')
  })

  it('worker cấu hình: theo id worker, khác khóa tạo mới cùng hãng', () => {
    assert.equal(workerDraftKey('edit', 'kaggle-han'), 'worker:edit:kaggle-han')
    assert.notEqual(workerDraftKey('edit', 'kaggle-han'), workerDraftKey('new', 'kaggle'))
  })

  it('môi trường: tạo mới một khóa; PAT/mô tả theo từng môi trường', () => {
    assert.equal(envCreateDraftKey(), 'env:create')
    assert.notEqual(envPatDraftKey('7'), envPatDraftKey('8'))
    assert.notEqual(envDescDraftKey('7'), envPatDraftKey('7'))
  })

  it('bench / task / chat / kiến thức / connect / cài đặt có khóa riêng', () => {
    assert.equal(benchAddDraftKey(), 'bench:add')
    assert.equal(taskNewDraftKey(), 'task:new')
    assert.notEqual(chatComposerDraftKey('s1'), chatComposerDraftKey('s2'))
    assert.notEqual(knowledgeDraftKey('file', 'a.md'), knowledgeDraftKey('lesson', 'a.md'))
    assert.notEqual(connectDraftKey('mcp', 'new'), connectDraftKey('mcp', '42'))
    assert.notEqual(settingsDraftKey('notify'), settingsDraftKey('limits'))
    assert.notEqual(settingsDraftKey('caps', 'w1'), settingsDraftKey('caps', 'w2'))
  })
})

describe('seedFromDraft: nháp thắng mặc định, thiếu trường thì lấy mặc định', () => {
  it('không có nháp thì trả nguyên mặc định', () => {
    assert.deepEqual(seedFromDraft({ label: '', cap: null }, undefined), { label: '', cap: null })
  })

  it('trường có trong nháp thắng mặc định của hãng/server', () => {
    const seeded = seedFromDraft(
      { label: '', model: '', cap: null as number | null, capPeriod: 'monthly' },
      { label: 'Nháp', cap: 42.5 },
    )
    assert.deepEqual(seeded, { label: 'Nháp', model: '', cap: 42.5, capPeriod: 'monthly' })
  })

  it('giá trị undefined trong nháp coi như chưa khai (lấy mặc định), null là giá trị thật', () => {
    const seeded = seedFromDraft({ cap: 30 as number | null, model: 'mặc định' }, { cap: null, model: undefined })
    assert.deepEqual(seeded, { cap: null, model: 'mặc định' })
  })

  it('nháp rỗng {} cho ra mặc định', () => {
    assert.deepEqual(seedFromDraft({ a: 1, b: 'x' }, {}), { a: 1, b: 'x' })
  })
})

// --- Dây nối trong mã nguồn đã ship -------------------------------------
// Logic đúng mà form không dùng thì lỗi vẫn còn. Các khẳng định dưới đây
// đọc mã nguồn thật của từng form: phải seed từ kho nháp, ghi nháp khi
// trường đổi, và xóa nháp ở đường gửi thành công.

function source(rel: string): string {
  return readFileSync(new URL(`../src/${rel}`, import.meta.url), 'utf8')
}

describe('dây nối form ↔ kho nháp trong mã nguồn', () => {
  it('WorkerForm: khóa theo mode+hãng/id, seed từ nháp, ghi nháp, xóa khi tạo/lưu thành công', () => {
    const s = source('pages/WorkerForm.tsx')
    assert.match(s, /workerDraftKey\(mode === 'new' \? 'new' : 'edit'/)
    assert.match(s, /useFormDraft/)
    assert.match(s, /saveDraft\(/)
    // Xóa nháp ở cả 3 đường thành công: tạo (Muse + thường) và lưu sửa.
    assert.ok((s.match(/clearDraft\(\)/g) ?? []).length >= 3, 'thiếu xóa nháp ở đường thành công')
    // Xóa nháp phải nằm ở đường thành công (sát setAdded), không ở onClose.
    const addedAt = s.indexOf('setAdded(')
    const clearAt = s.indexOf('clearDraft()')
    assert.ok(addedAt > -1 && clearAt > -1, 'thiếu điểm xóa nháp khi tạo thành công')
    assert.ok(Math.abs(clearAt - addedAt) < 1200, 'xóa nháp phải sát điểm tạo thành công')
    const onCloseSlice = s.slice(s.indexOf('onClose={onClose}'), s.indexOf('onClose={onClose}') + 200)
    assert.ok(!onCloseSlice.includes('clearDraft'), 'đóng modal không được xóa nháp')
  })

  it('Environments: tạo mới + PAT + mô tả đều qua kho nháp', () => {
    const s = source('pages/Environments.tsx')
    assert.match(s, /envCreateDraftKey\(\)/)
    assert.match(s, /envPatDraftKey\(env\.id\)/)
    assert.match(s, /envDescDraftKey\(env\.id\)/)
    assert.match(s, /useFormDraft/)
  })

  it('Bench: modal thêm bộ giữ nháp, đóng modal không reset form', () => {
    const s = source('pages/Bench.tsx')
    assert.match(s, /benchAddDraftKey\(\)/)
    assert.match(s, /useFormDraft/)
    const modalAt = s.indexOf('opened={addOpen}')
    assert.ok(modalAt > -1)
    const onCloseSlice = s.slice(modalAt, modalAt + 300)
    assert.ok(!onCloseSlice.includes('resetAddForm'), 'đóng modal Bench không được reset nháp')
  })

  it('Settings: thông báo + giới hạn toàn hệ + trần worker/quota qua kho nháp', () => {
    const s = source('pages/Settings.tsx')
    assert.match(s, /settingsDraftKey\('notify'\)/)
    assert.match(s, /settingsDraftKey\('limits'\)/)
    assert.match(s, /settingsDraftKey\('caps'/)
    assert.match(s, /settingsDraftKey\('quota'/)
    assert.match(s, /useFormDraft/)
  })

  it('Connect: 6 modal thêm/sửa qua kho nháp', () => {
    const s = source('pages/Connect.tsx')
    assert.match(s, /connectDraftKey\('mcp', 'new'\)/)
    assert.match(s, /connectDraftKey\('skill', 'new'\)/)
    assert.match(s, /connectDraftKey\('platform', 'new'\)/)
    assert.match(s, /connectDraftKey\('mcp', item\.id\)/)
    assert.match(s, /connectDraftKey\('skill', item\.id\)/)
    assert.match(s, /connectDraftKey\('platform', item\.id\)/)
  })

  it('Tasks + Chat + Knowledge: nháp theo khóa riêng', () => {
    assert.match(source('pages/Tasks.tsx'), /taskNewDraftKey\(\)/)
    assert.match(source('pages/Chat.tsx'), /chatComposerDraftKey\(sessionId\)/)
    const k = source('pages/Knowledge.tsx')
    assert.match(k, /knowledgeDraftKey\('file'/)
    assert.match(k, /knowledgeDraftKey\('lesson'/)
  })

  it('kho nháp không ghi web storage (secret không nằm trong localStorage/sessionStorage)', () => {
    const s = source('formDraft.ts')
    assert.ok(!/localStorage|sessionStorage/.test(s), 'formDraft.ts không được dùng web storage')
  })
})

// --- Thứ tự hook ở Connect (React #310, bổ sung Pha 3 Việc 1-B) ----------
// Pha 3 Việc 1-B thấy React error #310 (Rendered more hooks than during
// the previous render) khi tải /connect. Nguyên nhân điển hình: hook nằm
// sau early-return (lượt render đầu bỏ qua hook, lượt sau thêm hook).
// Khóa tĩnh: component chính Connect không có hook nào sau early-return
// skeleton; mỗi modal Connect gọi hết hook trước return JSX đầu tiên.

describe('Connect: thứ tự hook không vỡ (React #310)', () => {
  const HOOK_RE = /\buse(State|Effect|Ref|Memo|Callback|Load|T|FormDraft|Language)\s*\(/g
  const s = source('pages/Connect.tsx')

  it('component chính: mọi hook nằm trước early-return skeleton', () => {
    const start = s.indexOf('export default function Connect()')
    const end = s.indexOf('function ConnectPageSkeleton')
    assert.ok(start > -1 && end > start)
    const main = s.slice(start, end)
    const earlyReturn = main.indexOf('if (!load.data) return')
    assert.ok(earlyReturn > -1, 'không thấy early-return skeleton của Connect')
    const after = main.slice(earlyReturn)
    assert.ok(!HOOK_RE.test(after), 'có hook sau early-return ở Connect (gốc React #310)')
    // Hook chống quét trùng phải nằm trước early-return (đã từng gây #310).
    assert.ok(main.indexOf('scanInFlightRef') < earlyReturn)
  })

  it('các modal Connect: hook xong trước return JSX đầu tiên', () => {
    const modals = ['AddMcpModal', 'AddSkillModal', 'AddPlatformModal', 'EditPlatformModal', 'EditMcpModal', 'EditSkillModal']
    for (const name of modals) {
      const start = s.indexOf(`function ${name}(`)
      assert.ok(start > -1, `không thấy ${name}`)
      const rest = s.slice(start)
      const nextFn = rest.indexOf('\nfunction ', 10)
      const body = nextFn > -1 ? rest.slice(0, nextFn) : rest
      const jsxReturn = body.indexOf('\n  return (')
      assert.ok(jsxReturn > -1, `${name}: không thấy return JSX`)
      assert.ok(!HOOK_RE.test(body.slice(jsxReturn)), `${name}: có hook sau return JSX (gốc React #310)`)
    }
  })
})
