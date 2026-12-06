// Khóa nguồn Pha 2 Việc 4 — boot skeleton tĩnh trong index.html: mạng
// chậm (400kbps đo thật: 3s đầu màn trống) phải thấy khung xương ngay
// khi HTML về, trước khi bundle JS chạy. Script chỉnh scheme/nav là
// file ngoài (CSP script-src 'self' chặn inline); React thay #root
// khi mount nên skeleton tĩnh tự biến mất.
//
// Run: `node --test web/tests/boot-skeleton.test.ts` from the worktree root.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'

const here = dirname(fileURLToPath(import.meta.url))
const indexHtml = readFileSync(join(here, '..', 'index.html'), 'utf-8')
const bootJs = readFileSync(join(here, '..', 'public', 'boot-skeleton.js'), 'utf-8')

describe('boot skeleton tĩnh', () => {
  it('index.html có markup skeleton trong #root + style inline + script ngoài', () => {
    assert.match(indexHtml, /<div id="root">\s*<div class="kite-boot-skel" role="status" aria-label="Đang tải…">/)
    assert.match(indexHtml, /\.kite-boot-skel \{/)
    assert.match(indexHtml, /<script src="\/boot-skeleton\.js" fetchpriority="high"><\/script>/)
    assert.match(indexHtml, /kite-boot-shimmer/)
    assert.match(indexHtml, /prefers-reduced-motion/)
  })

  it('không script inline (CSP script-src self chặn) ngoài module bundle', () => {
    const inline = indexHtml.match(/<script(?![^>]*\bsrc=)[^>]*>/g) ?? []
    assert.equal(inline.length, 0)
  })

  it('rail khớp trạng thái panel đã lưu (64 thu / 232 xổ, mobile dải trên)', () => {
    assert.match(indexHtml, /\.kite-boot-rail \{ flex: 0 0 64px/)
    assert.match(indexHtml, /data-boot-nav='expanded'\] \.kite-boot-rail \{ flex-basis: 232px/)
    assert.match(indexHtml, /@media \(max-width: 720px\)/)
  })

  it('boot-skeleton.js đọc đúng khóa lưu trữ của app + có try/catch', () => {
    assert.match(bootJs, /mantine-color-scheme-value/)
    assert.match(bootJs, /kite-nav-collapsed/)
    assert.match(bootJs, /kite-language/)
    assert.match(bootJs, /data-mantine-color-scheme/)
    assert.match(bootJs, /catch/)
  })

  it('có noscript nói rõ cần JavaScript', () => {
    assert.match(indexHtml, /<noscript>/)
  })

  it('preload boot-skeleton.js + nền body theo scheme sáng (Pha 3 Việc 4)', () => {
    assert.match(indexHtml, /<link rel="preload" as="script" href="\/boot-skeleton\.js" fetchpriority="high" \/>/)
    assert.match(indexHtml, /html\[data-mantine-color-scheme='light'\] body \{ background: #ffffff; \}/)
  })

  it('watchdog: bundle không mount sau 30s thì tải lại 1 lần rồi thẻ lỗi + nút', () => {
    assert.match(bootJs, /BOOT_WATCHDOG_MS = 30000/)
    // Cửa sổ nghỉ dài hơn hạn watchdog: bằng nhau thì tự tải lại vòng
    // lặp 30s/lần (đo thật Pha 3 Việc 4).
    assert.match(bootJs, /BOOT_RELOAD_COOLDOWN_MS = 120000/)
    assert.match(bootJs, /kite-boot-reload-at/)
    assert.match(bootJs, /location\.reload\(\)/)
    assert.match(bootJs, /kite-boot-error/)
    assert.match(bootJs, /Không tải được Kite/)
    assert.match(bootJs, /Kite could not load/)
    assert.match(indexHtml, /\.kite-boot-error \{/)
  })

  it('script boot trong head trước stylesheet (không chờ CSSOM)', () => {
    // Script cuối body phải chờ CSSOM mới chạy: ở 400kbps CSS về
    // ~4,4s nên scheme áp muộn vài giây (đo thật Pha 3 Việc 4).
    // Trong head trước <style>/stylesheet, script chạy ngay khi về,
    // scheme áp trước khung hình đầu tiên.
    assert.match(indexHtml, /<link rel="preload" as="script" href="\/boot-skeleton\.js" fetchpriority="high" \/>/)
    assert.match(indexHtml, /<script src="\/boot-skeleton\.js" fetchpriority="high"><\/script>/)
    const headEnd = indexHtml.indexOf('</head>')
    const scriptAt = indexHtml.indexOf('<script src="/boot-skeleton.js"')
    const styleAt = indexHtml.indexOf('<style>')
    assert.ok(scriptAt > 0 && scriptAt < headEnd, 'script boot phải trong head')
    assert.ok(scriptAt < styleAt, 'script boot phải trước style block')
    assert.match(bootJs, /DOMContentLoaded/)
  })
})
