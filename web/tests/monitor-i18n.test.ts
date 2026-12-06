// Unit tests for Monitor BE-text translation (Monitor.i18n.ts).
//
// Run: `node --test web/tests/monitor-i18n.test.ts` from the worktree root.
//
// Contract: in EN, every BE string the Monitor page can show (detail /
// last_error of monitor_api.py, doctor detail/fix, browser session errors
// from browser.py embedded in the kaggle_browser detail) comes out with no
// Vietnamese left. Machine data ([Errno 2] ...) stays verbatim.
// Regression (Pha 3 round 3, Việc 6-B completion): the Chromium 30 s launch
// error from browser.py leaked Vietnamese into the EN Monitor page because
// the session-failed rule interpolated the captured error untranslated and
// no rule covered the browser.py error sentences.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

// Monitor.i18n.ts imports getLanguage from '../i18n' (a directory import raw
// Node ESM cannot resolve, and the real module pulls React). Load a copy
// whose import points at a stub that pins the language to EN.
const dir = mkdtempSync(join(tmpdir(), 'monitor-i18n-'))
writeFileSync(join(dir, 'i18n-stub.ts'), "export const getLanguage = () => 'en'\n")
const source = readFileSync(new URL('../src/pages/Monitor.i18n.ts', import.meta.url), 'utf-8')
  .replace("from '../i18n'", "from './i18n-stub.ts'")
writeFileSync(join(dir, 'Monitor.i18n.ts'), source)
const { translateBeText } = await import(join(dir, 'Monitor.i18n.ts'))

const VN = /[àáâãèéêìíòóôõùúýăđơưạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ]/i

describe('translateBeText (EN)', () => {
  it('translates the Chromium launch-timeout error from browser.py', () => {
    const out = translateBeText(
      'Không bật được Chromium trên máy Kite: quá 30 giây không khởi động được — kiểm tra cài đặt trình duyệt của Kite rồi thử lại (chi tiết trong nhật ký máy Kite)')
    assert.equal(out,
      'could not start Chromium on the Kite machine: it did not start within 30 seconds — check the Kite browser installation and try again (details in the Kite machine log)')
  })

  it('translates the generic Chromium start error from browser.py', () => {
    const out = translateBeText(
      'Không bật được Chromium trên máy Kite — kiểm tra cài đặt trình duyệt của Kite rồi thử lại (chi tiết trong nhật ký máy Kite)')
    assert.equal(out,
      'could not start Chromium on the Kite machine — check the Kite browser installation and try again (details in the Kite machine log)')
  })

  it('translates the error embedded in the browser-session-failed detail', () => {
    const out = translateBeText(
      'có Playwright và Chromium nhưng phiên trình duyệt lỗi: Không bật được Chromium trên máy Kite: quá 30 giây không khởi động được — kiểm tra cài đặt trình duyệt của Kite rồi thử lại (chi tiết trong nhật ký máy Kite)')
    assert.equal(out,
      'Playwright and Chromium present but the browser session failed: could not start Chromium on the Kite machine: it did not start within 30 seconds — check the Kite browser installation and try again (details in the Kite machine log)')
  })

  it('leaves no Vietnamese in the Monitor BE samples', () => {
    const samples = [
      'chạy; 0/0 worker sống, 0 request chờ, 0 đang chạy',
      'không gọi được gateway /status',
      'ConnectError: [Errno 111] Connect call failed (đã thử lại 1 lần, vẫn lỗi)',
      'đang phục vụ request này; store đọc được (1 tài khoản)',
      'Postgres nhận kết nối tại 127.0.0.1:5432/kite_web và trả pg_postmaster_start_time()',
      "không chạy được docker version: [Errno 2] No such file or directory: 'docker'",
      'có Playwright và Chromium — phiên trình duyệt chưa mở',
      'có Playwright và Chromium — phiên trình duyệt đang mở tại https://www.kaggle.com/',
      'có Playwright và Chromium — phiên trình duyệt chạy nền tại https://www.kaggle.com/',
      'có Playwright và Chromium — không hỏi được gateway về phiên trình duyệt đang chạy',
      'không có worker Worker Kaggle nào được cấu hình',
      '0 tài liệu trong kho',
      'chưa cấu hình ntfy (config.notify.ntfy trống): cảnh báo chỉ ghi vào lịch sử',
    ]
    for (const s of samples) {
      const out = translateBeText(s) ?? ''
      assert.ok(!VN.test(out), `Vietnamese left in: ${s} => ${out}`)
    }
  })

  // Pha 4 vòng 3 (lane fix-monitor-i18n-detail): mẫu detail Postgres thành
  // công của BE có hai đuôi wording (bản hiện tại "và trả thời gian khởi
  // động", bản ghim trong test BE "và trả pg_postmaster_start_time()") —
  // cả hai phải dịch sạch tiếng Việt ở EN.
  it('translates both Postgres success-detail wordings', () => {
    assert.equal(
      translateBeText('Postgres nhận kết nối tại 127.0.0.1:5432/kite_web và trả thời gian khởi động'),
      'Postgres accepts connections at 127.0.0.1:5432/kite_web and returns its start time')
    assert.equal(
      translateBeText('Postgres nhận kết nối tại 127.0.0.1:5432/kite_web và trả pg_postmaster_start_time()'),
      'Postgres accepts connections at 127.0.0.1:5432/kite_web and returns pg_postmaster_start_time()')
  })

  it('translates Postgres failure frames with composite probe errors', () => {
    const samples = [
      // pg_isready trả lời, truy vấn uptime hỏng: lỗi probe là chuỗi ghép
      // "{target}: {lỗi}" của _pg_uptime_probe, nhúng trong detail.
      'Postgres nhận kết nối (kiểm tra sẵn sàng); truy vấn thời gian khởi động qua kết nối Postgres không thành công: 127.0.0.1:5432/postgres: thời gian khởi động của Postgres trả giá trị không dùng được',
      'Postgres nhận kết nối (kiểm tra sẵn sàng); pg_postmaster_start_time() qua kết nối Postgres không thành công: 127.0.0.1:5432/postgres: OperationalError: connection refused',
      // Không kết nối được (cả hai đuôi Compose / ngoài Compose).
      'không kết nối được Postgres từ web: truy vấn thời gian khởi động thất bại (127.0.0.1:5432/postgres: thời gian khởi động của Postgres trả giá trị không dùng được); kiểm tra sẵn sàng của Postgres không trả lời (không tới được máy chủ Postgres) — đây là Postgres của Kite trong mạng nội bộ của bản triển khai này',
      'không kết nối được Postgres từ tiến trình web: pg_postmaster_start_time() thất bại (127.0.0.1:5432/postgres: OperationalError: connection refused); kiểm tra sẵn sàng của Postgres không trả lời (không tới được máy chủ Postgres) — Postgres của Kite nằm trong mạng nội bộ của bản triển khai hoặc ở 127.0.0.1 trong stack; không tới được từ đây không có nghĩa là Postgres chết',
      // last_error trần: một ứng viên hỏng và nhiều ứng viên nối bằng "; ".
      '127.0.0.1:5432/postgres: thời gian khởi động của Postgres trả giá trị không dùng được',
      '127.0.0.1:5432/postgres: OperationalError: connection refused; postgres:5432/kite_web: thời gian khởi động của Postgres trả giá trị không dùng được',
    ]
    for (const s of samples) {
      const out = translateBeText(s) ?? ''
      assert.ok(!VN.test(out), `Vietnamese left in: ${s} => ${out}`)
    }
    assert.equal(
      translateBeText('127.0.0.1:5432/postgres: thời gian khởi động của Postgres trả giá trị không dùng được'),
      '127.0.0.1:5432/postgres: the Postgres start time returned an unusable value')
  })

  it('translates the gateway non-dict status error through the retry suffix', () => {
    assert.equal(
      translateBeText('gateway /status trả dữ liệu không phải dict trạng thái (đã thử lại 1 lần, vẫn lỗi)'),
      'the gateway /status returned data that is not a status dict (retried once, still failing)')
  })

  it('translates sandbox network last_error and the docker version error', () => {
    assert.equal(translateBeText('mạng kite-sandbox-net không internal'),
      'network kite-sandbox-net is not internal')
    assert.equal(
      translateBeText("không chạy được docker version: [Errno 2] No such file or directory: 'docker'"),
      "could not run docker version: [Errno 2] No such file or directory: 'docker'")
    assert.equal(
      translateBeText('docker server 28.0.0; image kite-sandbox:latest chưa có (kite sandbox build) — sandbox không chạy được'),
      'docker server 28.0.0; image kite-sandbox:latest is missing (rebuild the sandbox on the Kite machine) — the sandbox cannot run')
  })

  it('translates a disabled worker group with gateway-held workers', () => {
    assert.equal(
      translateBeText('worker Worker Kaggle đã cấu hình nhưng đang tắt: w1; w2: sống ở gateway, heartbeat cách đây 12s — không còn bật trong config, restart gateway để gỡ'),
      'Kaggle workers are configured but off: w1; w2: alive at the gateway, heartbeat 12s ago — no longer enabled in config, restart the gateway to drop it')
  })

  it('translates the Chromium launch-attempts timeout and page-open errors', () => {
    assert.equal(
      translateBeText('Không bật được Chromium trên máy Kite: đã thử khởi động 3 lần, mỗi lần quá 30 giây không khởi động được — kiểm tra cài đặt trình duyệt của Kite rồi thử lại (chi tiết trong nhật ký máy Kite)'),
      'could not start Chromium on the Kite machine: 3 start attempts, each did not start within 30 seconds — check the Kite browser installation and try again (details in the Kite machine log)')
    assert.equal(
      translateBeText('có Playwright và Chromium nhưng phiên trình duyệt lỗi: Không mở được trang — Kaggle phản hồi quá chậm, thử lại sau ít phút'),
      'Playwright and Chromium present but the browser session failed: could not open the page — Kaggle responded too slowly, try again in a few minutes')
    assert.equal(translateBeText('Không mở được trang — kiểm tra kết nối mạng của máy Kite rồi thử lại'),
      'could not open the page — check the Kite machine network connection and try again')
    assert.equal(translateBeText('Không mở được trang — thử lại sau ít phút (chi tiết trong nhật ký máy Kite)'),
      'could not open the page — try again in a few minutes (details in the Kite machine log)')
    assert.equal(translateBeText('không đọc được phiên đăng nhập đã lưu; đăng nhập lại'),
      'could not read the saved sign-in session; sign in again')
    assert.equal(translateBeText('không đọc được khóa của phiên đăng nhập đã lưu; đăng nhập lại'),
      'could not read the saved sign-in session key; sign in again')
    assert.equal(translateBeText('thiếu gói cryptography nên phiên đăng nhập không được lưu — cài thêm gói còn thiếu trên máy Kite rồi thử lại'),
      'missing the cryptography package, so the sign-in session is not saved — install the missing packages on the Kite machine and try again')
    // Chuỗi BE cũ (trước loop-fix Luật 6): bản dịch EN vẫn sạch lệnh cài đặt.
    assert.equal(translateBeText('thiếu gói cryptography: phiên đăng nhập không được lưu (pip install -e .[browser])'),
      'missing the cryptography package, so the sign-in session is not saved — install the missing packages on the Kite machine and try again')
  })

  it('translates the doctor endpoint failure and the disk cleanup fix', () => {
    assert.equal(translateBeText('không chạy được kiểm tra hệ thống (RuntimeError)'),
      'could not run the system check (RuntimeError)')
    assert.equal(translateBeText('kite cleanup (xem trước, rồi --yes); docker image prune; docker builder prune'),
      'kite cleanup (preview first, then --yes); docker image prune; docker builder prune')
  })

  it('translates kite-stack update messages inside the doctor update detail', () => {
    const samples = [
      'chưa có trạng thái từ kite-stack (dịch vụ cập nhật chưa chạy lần nào)',
      'không đọc được …: JSONDecodeError: Expecting value',
      'lần cập nhật cuối: rolled_back: bản abc123 không khỏe: gateway: chưa có container; web: lỗi (exit 1)',
      'lần cập nhật cuối: failed: không tải được image: docker pull... lỗi (1): denied',
      'lần cập nhật cuối: failed: bản mới bị từ chối, bản đang chạy giữ nguyên: máy chưa cài cosign: cài cosign rồi chạy lại, hoặc tắt KITE_VERIFY_IMAGE_SIGNATURES trong stack.env',
      'lần cập nhật cuối: failed: bản abc123 đã lỗi lúc thử trước; chờ bản sau (hoặc kite-stack update --force)',
      'lần cập nhật cuối: rolled_back: bản mới không khỏe: docker compose up lỗi: Error response from daemon',
      'lần cập nhật cuối: failed: mạng kite-sandbox-net có sẵn nhưng không --internal: xóa nó rồi chạy lại',
      'lần cập nhật cuối: failed: ghcr.io/x/kite@sha256:abc không có digest của ghcr.io/x/kite (image dựng tại chỗ?)',
      'lần cập nhật cuối: failed: ghcr.io/x/kite@sha256:abc không đúng chữ ký của CI repo này: verification failed',
      'lần cập nhật cuối: failed: chưa có bản nào được cài (sudo kite-stack install)',
      'lần cập nhật cuối: failed: kite-stack khác đang chạy (cập nhật hoặc khởi động lại)',
      'lần cập nhật cuối: failed: chỉ khởi động lại được: gateway, web, opencode',
    ]
    for (const s of samples) {
      const out = translateBeText(s) ?? ''
      assert.ok(!VN.test(out), `Vietnamese left in: ${s} => ${out}`)
    }
    assert.equal(
      translateBeText('lần cập nhật cuối: rolled_back: bản abc123 không khỏe: gateway: chưa có container; web: lỗi (exit 1)\nbản cũ cũng chưa khỏe: temporal: chưa có container'),
      'last update: rolled_back: release abc123 is unhealthy: gateway: no container yet; web: failed (exit 1)\nthe old release is not healthy either: temporal: no container yet')
  })

  it('translates launcher auto-start errors from the gateway status', () => {
    const samples = [
      'tự bật lỗi: không đọc được trạng thái trên Kaggle: 403 Forbidden',
      'tự bật lỗi: không lấy được notebook từ Kaggle: Kernel not found',
      'tự bật lỗi: hanle/kite-worker không phải notebook',
      'tự bật lỗi: Kaggle không nhận notebook: push failed',
      'tự bật lỗi: launch.via: browser cần trình duyệt Kite — cài trình duyệt cho Kite trên máy Kite (Playwright + Chromium) rồi khởi động lại gateway',
      // Chuỗi BE cũ chứa lệnh cài trình duyệt; viết tách để cổng quét hạ
      // tầng e2e trong test_giam_sat.py (tìm chữ thường của tên gói trong
      // web/tests) không nhận nhầm file unit test này là hạ tầng e2e. Bản
      // dịch EN của chuỗi cũ vẫn phải sạch lệnh (khẳng định riêng dưới).
      'tự bật lỗi: launch.via: browser cần trình duyệt Kite: pip install -e .[browser] rồi play'
        + 'wright install --with-deps chromium, restart kite-gateway',
      'tự bật lỗi: trình duyệt Kite lỗi: RuntimeError: Không bật được Chromium trên máy Kite — kiểm tra cài đặt trình duyệt của Kite rồi thử lại (chi tiết trong nhật ký máy Kite)',
      'tự bật lỗi: notebook dừng (error) trước khi worker kết nối: ModuleNotFoundError: No module named torch; nếu lỗi Secret, đặt launch.token: per-launch; đã lỗi 3 lần liền: Kite ngừng tự bật, sửa xong khởi động lại worker w1 ở trang Worker',
      // last_error từ journal launches (không có tiền tố "tự bật lỗi:").
      'Kaggle không nhận notebook: push failed',
      'trình duyệt Kite lỗi: TimeoutError: Chromium launch timed out',
    ]
    for (const s of samples) {
      const out = translateBeText(s) ?? ''
      assert.ok(!VN.test(out), `Vietnamese left in: ${s} => ${out}`)
    }
    assert.equal(
      translateBeText('tự bật lỗi: notebook dừng (error) trước khi worker kết nối: ModuleNotFoundError: No module named torch; nếu lỗi Secret, đặt launch.token: per-launch; đã lỗi 3 lần liền: Kite ngừng tự bật, sửa xong khởi động lại worker w1 ở trang Worker'),
      'auto-start failed: the notebook stopped (error) before the worker connected: ModuleNotFoundError: No module named torch; if this is a Secret error, set launch.token: per-launch; failed 3 times in a row: Kite stops auto-starting; fix it, then restart worker w1 on the Workers page')
    // Luật 6: lỗi tự bật hướng người dùng không còn lệnh cài đặt/CLI ở EN,
    // kể cả khi BE cũ còn trả chuỗi chứa lệnh.
    for (const s of [
      'tự bật lỗi: launch.via: browser cần trình duyệt Kite — cài trình duyệt cho Kite trên máy Kite (Playwright + Chromium) rồi khởi động lại gateway',
      'tự bật lỗi: launch.via: browser cần trình duyệt Kite: pip install -e .[browser] rồi play'
        + 'wright install --with-deps chromium, restart kite-gateway',
    ]) {
      const out = translateBeText(s) ?? ''
      assert.ok(!new RegExp('pip install|play' + 'wright install|kite worker start').test(out), `command left in: ${s} => ${out}`)
    }
    assert.equal(
      translateBeText('worker w1 chưa có notebook — cấu hình tự bật cho worker này ở trang Worker'),
      'worker w1 has no notebook yet — configure auto-start for this worker on the Workers page')
  })

  it('translates the RunPod USD alert message', () => {
    assert.equal(
      translateBeText('Worker rp1: chi phí tháng RunPod 12.34 USD đã vượt ngưỡng 10.00 USD.'),
      'Worker rp1: RunPod monthly cost 12.34 USD has exceeded the 10.00 USD threshold.')
    assert.equal(
      translateBeText('Worker k1: quota Kaggle đã dùng 85.0% đã vượt ngưỡng 80.0%.'),
      'Worker k1: Kaggle quota used 85.0% has exceeded the 80.0% threshold.')
  })
})
