// Unit tests for chunk-load recovery (Pha 2 Việc 4): a stale lazy chunk
// after a redeploy must auto-reload once and otherwise show the page
// error card — never black out the whole app. Pure logic lives in
// chunkLoadLogic.ts; the source-lock suite pins the App.tsx wiring
// (retryImport on every page factory, PageErrorBoundary around every
// page Suspense, preload rejections swallowed).
//
// Run: `node --test web/tests/chunk-load.test.ts` from the worktree root.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'

import {
  CHUNK_RELOAD_COOLDOWN_MS,
  chunkRecoveryDecision,
  createPageSource,
  isChunkLoadError,
  retryImport,
} from '../src/chunkLoadLogic.ts'

const here = dirname(fileURLToPath(import.meta.url))
const appTsx = readFileSync(join(here, '..', 'src', 'App.tsx'), 'utf-8')

describe('isChunkLoadError', () => {
  it('nhận diện lỗi chunk của Chrome/Firefox/Safari/webpack', () => {
    assert.equal(isChunkLoadError(new Error('Failed to fetch dynamically imported module: http://x/assets/Workers-abc.js')), true)
    assert.equal(isChunkLoadError(new Error('Importing a module script failed.')), true)
    assert.equal(isChunkLoadError(new Error('error loading dynamically imported module')), true)
    const webpack = new Error('Loading chunk workers failed.')
    webpack.name = 'ChunkLoadError'
    assert.equal(isChunkLoadError(webpack), true)
  })

  it('lỗi render thường không phải lỗi chunk', () => {
    assert.equal(isChunkLoadError(new TypeError('Cannot read properties of undefined')), false)
    assert.equal(isChunkLoadError('boom'), false)
    assert.equal(isChunkLoadError(null), false)
    assert.equal(isChunkLoadError(undefined), false)
    assert.equal(isChunkLoadError({ message: 'Failed to fetch dynamically imported module' }), false)
  })
})

describe('chunkRecoveryDecision', () => {
  const chunkError = new Error('Failed to fetch dynamically imported module: http://x/a.js')
  const now = 1_000_000

  it('lỗi chunk, chưa từng tự tải lại: tải lại một lần', () => {
    assert.equal(chunkRecoveryDecision({ error: chunkError, lastReloadAt: null, now }), 'reload')
  })

  it('lỗi chunk ngay sau lần tự tải lại trước: hiện thẻ lỗi, không vòng lặp', () => {
    assert.equal(chunkRecoveryDecision({ error: chunkError, lastReloadAt: now - 1_000, now }), 'show-error')
    assert.equal(chunkRecoveryDecision({ error: chunkError, lastReloadAt: now - CHUNK_RELOAD_COOLDOWN_MS + 1, now }), 'show-error')
  })

  it('lỗi chunk sau cửa sổ nghỉ: được tự tải lại lần nữa', () => {
    assert.equal(chunkRecoveryDecision({ error: chunkError, lastReloadAt: now - CHUNK_RELOAD_COOLDOWN_MS, now }), 'reload')
  })

  it('lỗi không phải chunk: không bao giờ tự tải lại', () => {
    assert.equal(chunkRecoveryDecision({ error: new Error('render boom'), lastReloadAt: null, now }), 'show-error')
  })

  it('mốc tải lại hỏng (NaN) coi như chưa từng tải lại', () => {
    assert.equal(chunkRecoveryDecision({ error: chunkError, lastReloadAt: Number.NaN, now }), 'reload')
  })
})

describe('retryImport', () => {
  it('thành công ngay lần đầu: không ngủ, không thử lại', async () => {
    let calls = 0
    let sleeps = 0
    const out = await retryImport(async () => { calls++; return 'ok' }, 2, 10, async () => { sleeps++ })
    assert.equal(out, 'ok')
    assert.equal(calls, 1)
    assert.equal(sleeps, 0)
  })

  it('hỏng lần đầu, được lần hai: trả kết quả lần hai', async () => {
    let calls = 0
    const out = await retryImport(async () => {
      calls++
      if (calls === 1) throw new Error('Failed to fetch dynamically imported module')
      return 'ok2'
    }, 2, 10, async () => {})
    assert.equal(out, 'ok2')
    assert.equal(calls, 2)
  })

  it('hỏng hết số lần: ném lỗi cuối, dừng ở trần lần thử', async () => {
    let calls = 0
    await assert.rejects(
      retryImport(async () => { calls++; throw new Error(`fail ${calls}`) }, 2, 10, async () => {}),
      /fail 2/,
    )
    assert.equal(calls, 2)
  })

  it('attempts sai (0/âm) kẹp về 1 lần thử', async () => {
    let calls = 0
    await assert.rejects(retryImport(async () => { calls++; throw new Error('x') }, 0, 10, async () => {}))
    assert.equal(calls, 1)
  })
})

describe('createPageSource — trang tự hồi sau lỗi chunk (Pha 3 Việc 4)', () => {
  it('pending: cùng một promise cho mọi lần load, factory gọi một lần', async () => {
    let calls = 0
    const source = createPageSource(async () => {
      calls++
      return { default: 'Page' }
    })
    const a = source.load()
    const b = source.load()
    assert.equal(a.status, 'pending')
    assert.equal(a, b)
    if (a.status === 'pending') await a.promise
    assert.equal(calls, 1)
    assert.deepEqual(source.load(), { status: 'ready', value: 'Page' })
  })

  it('ready được giữ: load lại không gọi factory nữa', async () => {
    let calls = 0
    const source = createPageSource(async () => {
      calls++
      return { default: calls }
    })
    const first = source.load()
    if (first.status === 'pending') await first.promise
    assert.deepEqual(source.load(), { status: 'ready', value: 1 })
    assert.deepEqual(source.load(), { status: 'ready', value: 1 })
    assert.equal(calls, 1)
  })

  it('lỗi giữ nguyên tới khi reset; reset xong nạp lại từ đầu và hồi được', async () => {
    let calls = 0
    const source = createPageSource(async () => {
      calls++
      if (calls <= 2) throw new Error('Failed to fetch dynamically imported module')
      return { default: 'Recovered' }
    })
    const first = source.load()
    if (first.status === 'pending') await first.promise
    const err = source.load()
    assert.equal(err.status, 'error')
    // Chưa reset: không gọi factory thêm (retryImport đã thử 2 lần trong loader).
    assert.equal(source.load().status, 'error')
    assert.equal(calls, 2)
    source.reset()
    const again = source.load()
    assert.equal(again.status, 'pending')
    if (again.status === 'pending') await again.promise
    assert.deepEqual(source.load(), { status: 'ready', value: 'Recovered' })
    assert.equal(calls, 3)
  })
})

describe('khóa nguồn — App.tsx hồi phục chunk', () => {
  it('mọi trang + Login nạp qua lazyPage (loader thuần tự reset sau lỗi)', () => {
    const factories = appTsx.match(/lazyPage\(pageChunks\[/g) ?? []
    assert.equal(factories.length, 13)
    assert.match(appTsx, /const Login = lazyPage\(loadLogin, \{ full: true \}\)/)
    assert.match(appTsx, /createPageSource\(factory\)/)
    assert.match(appTsx, /source\.reset\(\)/)
  })

  it('lỗi chunk render thẻ lỗi đã mount, không reset+rồi ném (vòng lặp React)', () => {
    // reset() ngay trước throw làm React render lại thành pending thay
    // vì chốt boundary: vòng lặp nạp chunk vô hạn (đo thật 140
    // request/30s). Thẻ lỗi phải mount thật: quyết định reload trong
    // effect, reset nguồn khi unmount.
    assert.match(appTsx, /<ChunkErrorFallback error=\{state\.error\}/)
    assert.match(appTsx, /function ChunkErrorFallback/)
    assert.match(appTsx, /return \(\) => resetRef\.current\(\)/)
    assert.doesNotMatch(appTsx, /source\.reset\(\)\n\s*throw/)
  })

  it('PageErrorBoundary bọc cả ba Suspense trang (Login, Chat, shell chính)', () => {
    const wraps = appTsx.match(/<PageErrorBoundary/g) ?? []
    assert.equal(wraps.length, 3)
    assert.match(appTsx, /<PageErrorBoundary key=\{path\} full>/)
    assert.match(appTsx, /<PageErrorBoundary key=\{path\}>/)
  })

  it('boundary quyết định qua chunkRecoveryDecision + mốc sessionStorage', () => {
    assert.match(appTsx, /chunkRecoveryDecision\(\{ error, lastReloadAt, now: Date\.now\(\) \}\)/)
    assert.match(appTsx, /CHUNK_RELOAD_STORAGE_KEY/)
    assert.match(appTsx, /location\.reload\(\)/)
  })

  it('nạp trước chunk nuốt rejection (boundary xử lý ở lần render thật)', () => {
    assert.match(appTsx, /pageChunks\[path\]\?\.\(\)\.catch\(\(\) => \{\}\)/)
  })

  it('thẻ lỗi có nút tải lại trang + đường về Tổng quan', () => {
    assert.match(appTsx, /common\.page-crash/)
    assert.match(appTsx, /common\.reload-page/)
    assert.match(appTsx, /role="alert"/)
  })
})
