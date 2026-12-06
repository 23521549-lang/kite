// Unit tests for the BE-error translation layer (beError.i18n.ts).
//
// Run: `node --test web/tests/be-error-i18n.test.ts` from the worktree root.
//
// Contract (Pha 4 Usability, Luật 8): in EN, every BE `error` string the
// Settings / Environments / Knowledge / Connect / Workers pages can show
// comes out with no Vietnamese left; names, numbers and paths inside
// parameterized messages are preserved. In VI the original string is
// returned verbatim. Machine output with no rule stays verbatim (the BE
// error contract is untouched — translation happens at display points).
// Samples below are verbatim BE f-strings (poc/kaggle_worker/web/*.py)
// with realistic parameter values filled in.

import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { mkdirSync, mkdtempSync, readFileSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

// beError.i18n.ts imports getLanguage from './i18n' and translateBeText from
// './pages/Monitor.i18n' (which imports '../i18n'). Load copies whose
// imports point at stubs that pin the language.
const dir = mkdtempSync(join(tmpdir(), 'be-error-i18n-'))
mkdirSync(join(dir, 'pages'))
writeFileSync(join(dir, 'i18n-en.ts'), "export const getLanguage = () => 'en'\n")
writeFileSync(join(dir, 'i18n-vi.ts'), "export const getLanguage = () => 'vi'\n")
const monitor = readFileSync(new URL('../src/pages/Monitor.i18n.ts', import.meta.url), 'utf-8')
writeFileSync(join(dir, 'pages', 'Monitor.i18n.ts'), monitor.replace("from '../i18n'", "from '../i18n-en.ts'"))
const beError = readFileSync(new URL('../src/beError.i18n.ts', import.meta.url), 'utf-8')
  .replace("from './pages/Monitor.i18n'", "from './pages/Monitor.i18n.ts'")
writeFileSync(join(dir, 'beError.i18n.ts'), beError.replace("from './i18n'", "from './i18n-en.ts'"))
writeFileSync(join(dir, 'beError.vi.ts'), beError.replace("from './i18n'", "from './i18n-vi.ts'"))
const { translateBeError } = await import(join(dir, 'beError.i18n.ts'))
const vi = await import(join(dir, 'beError.vi.ts'))

const VN = /[àáâãèéêìíòóôõùúýăđơưạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ]/i

function clean(samples: string[]) {
  for (const s of samples) {
    const out = translateBeError(s)
    assert.ok(!VN.test(out), `Vietnamese left in: ${s} => ${out}`)
  }
}

describe('translateBeError (EN)', () => {
  it('keeps VI verbatim and leaves machine output untouched', () => {
    const s = 'tài khoản tạm khóa 15 phút vì nhập sai nhiều lần'
    assert.equal(vi.translateBeError(s), s)
    assert.equal(translateBeError('[Errno 2] No such file or directory'), '[Errno 2] No such file or directory')
    assert.equal(translateBeError(''), '')
  })

  it('translates app.py + settings_api errors, preserving parameters', () => {
    clean([
      'tài khoản tạm khóa 15 phút vì nhập sai nhiều lần',
      'sai tên đăng nhập, mật khẩu hoặc mã 2FA',
      'mật khẩu hoặc mã 2FA không đúng',
      'phiên đã đổi địa chỉ IP hoặc trình duyệt; nhập lại mật khẩu và mã 2FA để tiếp tục',
      'đang có task chạy (t-42); khởi động lại sẽ cắt ngang nó',
      'chưa khởi động lại được: không đọc được trạng thái task đang chạy (OperationalError); kiểm tra kho scheduler rồi thử lại',
      'không gửi được thông báo ntfy: ConnectError',
      'gateway không trả lời: khởi động lại Kite rồi thử lại',
      'trường daily_usd phải là số',
      'thiếu trường monthly_usd',
      'trường system.warn_pct không được âm',
      'w-1 không phải relay trả tiền nên không có trần USD ngày/tháng',
      'w-2 không chạy trên Kaggle nên không có trần quota GPU giờ',
      'giới hạn toàn hệ đã lưu; gateway chưa áp dụng trần toàn hệ — trần theo worker vẫn là trần đang bắt buộc, trần toàn hệ cần gói gateway riêng',
    ])
    assert.equal(
      translateBeError('đang có task chạy (t-42); khởi động lại sẽ cắt ngang nó'),
      'tasks are running (t-42); restarting will cut them off')
    assert.equal(translateBeError('trường daily_usd phải là số'), 'field daily_usd must be a number')
  })

  it('translates Environments errors, preserving names and paths', () => {
    clean([
      'môi trường đang clone (pending), chờ clone xong rồi xóa',
      'UNIQUE constraint failed: repos.name (không phân biệt hoa thường): repo-a',
      'còn 2 session đang mở trong môi trường này',
      'còn 1 task đang chạy trong môi trường này',
      'không kiểm được session/task đang mở (thiếu scheduler store)',
      'thư mục clone không an toàn để xóa: /srv/x',
      'không checkout được branch main: error: pathspec did not match',
      'chưa cài graphify',
      'chưa cài graphify — cài thêm gói còn thiếu trên máy Kite rồi tạo lại bản đồ code',
      'không tìm thấy cấu hình của Kite nên job tạo bản đồ không biết state nào để dùng',
      'không khởi động được job tạo bản đồ (PermissionError) — thử lại sau',
      'bản đồ code đang được tạo lại (pid 123, từ 2026-12-04T10:00:00); chờ nó xong rồi thử lại',
      'không có môi trường env-7 trong kho web',
      'tên repo đã tồn tại',
    ])
    assert.equal(
      translateBeError('còn 2 session đang mở trong môi trường này'),
      '2 sessions still open in this environment')
  })

  it('codemap errors carry no install command in EN (Luật 6)', () => {
    const samples = [
      'chưa cài graphify — cài thêm gói còn thiếu trên máy Kite rồi tạo lại bản đồ code',
      // Chuỗi BE cũ từ máy chủ chưa cập nhật cũng phải sạch lệnh ở EN.
      'chưa cài graphify — cài thêm bằng `pip install -e ".[codemap]"` rồi tạo lại bản đồ code',
      'không tìm thấy cấu hình của Kite nên job tạo bản đồ không biết state nào để dùng',
      'không khởi động được job tạo bản đồ (PermissionError) — thử lại sau',
    ]
    for (const s of samples) {
      const out = translateBeError(s)
      assert.ok(!VN.test(out), `Vietnamese left in: ${s} => ${out}`)
      assert.ok(!new RegExp('pip install|play' + 'wright install|/home/|/srv/').test(out), `command/path left in: ${s} => ${out}`)
    }
    assert.equal(
      translateBeError('chưa cài graphify — cài thêm gói còn thiếu trên máy Kite rồi tạo lại bản đồ code'),
      'graphify is not installed — install the missing packages on the Kite machine and rebuild the code map')
  })

  it('translates Meta sidecar health/login details shown as the server reason', () => {
    clean([
      'chưa có cấu hình sidecar',
      'chưa có cấu hình sidecar: đưa khóa client của worker Muse để tạo',
      'cấu hình sidecar không có khóa client — đăng nhập Meta để Kite tạo lại cấu hình',
      'sidecar từ chối khóa — khóa không khớp cấu hình sidecar',
      'không nối được sidecar ở http://127.0.0.1:8317/v1 (chưa chạy?)',
      'đăng nhập Meta quá thời gian chờ (300 giây) — mở lại form để lấy mã mới',
      'khóa sidecar trong cấu hình chứa ký tự điều khiển (vd xuống dòng) nên không gửi được — tạo lại khóa sidecar',
      'không gửi được khóa sidecar (ký tự không hợp lệ trong khóa cấu hình)',
      'chưa đăng nhập Meta: sidecar không liệt kê model Muse nào và auth-dir chưa có credential Meta',
      'chưa cài sidecar CLIProxyAPI (tải bản ghim v7.1.0 rồi kiểm SHA-256 trước khi cài)',
      'chưa cài sidecar CLIProxyAPI — đăng nhập Meta cần binary đã cài',
      'cổng 8317 đang bị tiến trình khác (pid 42) giữ — dừng tiến trình đó trước khi khởi động sidecar này',
      'cổng 8317 đang bị tiến trình khác giữ — dừng tiến trình đó trước khi khởi động sidecar này',
      'sidecar (pid 42) đã thoát ngay khi khởi động — xem muse-sidecar/sidecar.log',
      'sidecar đã chạy (pid 42) nhưng cổng 8317 không mở — xem muse-sidecar/sidecar.log',
      'sidecar không chạy được (binary hỏng hoặc không thực thi được): Permission denied (errno 13)',
      'không khởi động được sidecar: Permission denied (errno 13)',
      'không chuẩn bị được sidecar cho đăng nhập: No space left on device (errno 28)',
      'worker muse-1 chưa có notebook — cấu hình tự bật cho worker này ở trang Worker',
    ])
  })

  it('translates Knowledge errors, preserving ids', () => {
    clean([
      'file quá lớn; tối đa 20 MB',
      "không có file kiến thức 'notes/a.md' trong cây",
      'thiếu từ khóa tìm kiếm (q)',
      'không có tài liệu này',
      'tài liệu đang chuyển đổi; thử lại sau',
      "không có mục chờ duyệt 'p-3'; xem danh sách bằng `kite memory list-pending`",
      "mục chờ duyệt 'p-3' không phải bài học",
      'file quét (ít chữ): đang chuyển đổi lại bằng Docling; tách file chờ chuyển đổi xong',
      'không có bài học id=42',
      'chưa có dữ liệu thật',
    ])
    assert.equal(translateBeError('file quá lớn; tối đa 20 MB'), 'file too large; maximum 20 MB')
  })

  it('translates Connect errors and scan findings', () => {
    clean([
      'không có tool mcp-1',
      'không có MCP srv-a',
      'không có platform plat-2',
      "đường dẫn mã nguồn MCP không phải thư mục: '/opt/x'",
      "đường dẫn skill không phải thư mục: '/opt/y'",
      'file quá 10 MB',
      'zip skill.zip không có file nào',
      'zip có hơn 200 file — từ chối',
      "zip chứa đường dẫn thoát ra ngoài: '../evil'",
      'zip chứa symlink a/b: symlink không được phép trong skill (gói file thật thay vì link)',
      'file main.md trong zip quá 5 MB',
      'verdict quét không hỗ trợ: weird (chỉ pass/fail/wait/safe/warning)',
      'kind MCP không hỗ trợ: weird (chỉ local, remote)',
      'platform plat-2 chưa lưu API key',
      'file API key của plat-2 đã mất: /srv/secrets/x',
    ])
    assert.equal(
      translateBeError("đường dẫn mã nguồn MCP không phải thư mục: '/opt/x'"),
      "the MCP source path is not a directory: '/opt/x'")
  })

  it('translates Workers errors and connection-test details', () => {
    clean([
      'worker Muse w-9 không có khóa sidecar',
      'Dán token này vào Kaggle (Add-ons → Secrets) tên KITE_WORKER_TOKEN; token chỉ hiện một lần và hết hiệu lực sau 24 giờ nếu chưa dùng để tạo worker.',
      'không thử được loại kaggle',
      'không gọi được (ConnectError)',
      'kết nối được; 3 model',
      'sidecar trả HTTP 401: unauthorized',
      'chưa đăng nhập Meta: sidecar không liệt kê model Muse nào (HTTP 401) — đăng nhập Meta ở hộp hướng dẫn rồi thử lại',
      'model muse-x không có trong danh sách sidecar liệt kê (muse-spark-1.3) — chọn model sidecar đang liệt kê',
      'base_url không áp dụng cho worker loại kaggle',
      'label không được để trống',
      'concurrency phải là số nguyên',
      'Tùy chỉnh (api.example.com)',
      'Máy GPU thuê (RunPod)',
      'worker đã tạo nhưng gateway chưa nạp cấu hình: chờ gateway nạp xong (hoặc khởi động lại gateway ở trang Worker) rồi thử lại',
      // doctor.py quota detail shown in the Worker card title attribute.
      'không đọc được quota GPU (bản Kaggle trên máy Kite chưa hỗ trợ đọc quota?)',
    ])
    assert.equal(translateBeError('Tùy chỉnh (api.example.com)'), 'Custom (api.example.com)')
    assert.equal(translateBeError('kết nối được; 3 model'), 'connected; 3 models')
  })
})
