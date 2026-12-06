// Boot skeleton setup (Pha 2 Việc 4): runs right after the static
// skeleton markup in index.html, before the app bundle arrives, so the
// pre-JS window on slow networks shows the page frame instead of a
// blank screen. External file because the web CSP is script-src 'self'
// (no inline scripts). Mirrors the app's stored preferences: color
// scheme (Mantine storage key), nav collapsed (Sidebar NAV_COLLAPSED_KEY,
// default collapsed), language (i18n LANGUAGE_STORAGE_KEY) for the
// skeleton's aria-label. React replaces #root on mount, removing the
// boot skeleton; nothing here runs again.
(function () {
  var scheme = 'dark'
  var collapsed = true
  var lang = 'vi'
  try {
    var stored = localStorage.getItem('mantine-color-scheme-value')
    if (stored === 'light' || stored === 'dark') scheme = stored
    else if (stored === 'auto') {
      scheme = window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
    }
    collapsed = localStorage.getItem('kite-nav-collapsed') !== '0'
    if (localStorage.getItem('kite-language') === 'en') lang = 'en'
  } catch (e) {
    /* storage unavailable: app defaults (dark, collapsed, vi) */
  }
  document.documentElement.setAttribute('data-mantine-color-scheme', scheme)
  document.documentElement.setAttribute('data-boot-nav', collapsed ? 'collapsed' : 'expanded')
  // Script chạy trong <head> trước khi body được vẽ: nhãn aria đặt
  // khi DOM sẵn sàng (skeleton chưa có trong DOM lúc script chạy).
  var applyLabel = function () {
    var skel = document.querySelector('.kite-boot-skel')
    if (skel && lang === 'en') skel.setAttribute('aria-label', 'Loading…')
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', applyLabel)
  else applyLabel()

  // Watchdog (Pha 3 Việc 4): bundle entry hỏng (chunk cũ 404 sau khi
  // máy chủ cập nhật, mạng chết giữa chừng) thì React không bao giờ
  // mount — skeleton tĩnh treo vô hạn, không lỗi, không đường thoát.
  // Sau 30s mà skeleton còn đó: tự tải lại một lần trong cửa sổ nghỉ
  // 30s (cùng luật chunk của app: lấy index + bundle mới); vẫn hỏng
  // thì thay skeleton bằng thẻ lỗi + nút tải lại. React mount trước
  // hạn thì #root bị thay nội dung, watchdog thấy skeleton đã mất và
  // không làm gì.
  var BOOT_WATCHDOG_MS = 30000
  // Cửa sổ nghỉ phải DÀI HƠN hạn watchdog: bằng nhau thì lần watchdog
  // sau khi tự tải lại thấy mốc vừa đủ cũ và tải lại tiếp — vòng lặp
  // 30s/lần vô hạn (đo thật Pha 3 Việc 4). 120s: lần hai hiện thẻ lỗi.
  var BOOT_RELOAD_COOLDOWN_MS = 120000
  var BOOT_RELOAD_KEY = 'kite-boot-reload-at'
  setTimeout(function () {
    var still = document.querySelector('.kite-boot-skel')
    if (!still) return
    var last = null
    try {
      var raw = sessionStorage.getItem(BOOT_RELOAD_KEY)
      last = raw ? Number(raw) : null
    } catch (e) {
      /* storage unavailable: show the error card without auto-reload */
    }
    if (last == null || !isFinite(last) || Date.now() - last >= BOOT_RELOAD_COOLDOWN_MS) {
      try {
        sessionStorage.setItem(BOOT_RELOAD_KEY, String(Date.now()))
        location.reload()
        return
      } catch (e) {
        /* fall through to the error card */
      }
    }
    var card = document.createElement('div')
    card.className = 'kite-boot-error'
    card.setAttribute('role', 'alert')
    var text = document.createElement('p')
    text.textContent =
      lang === 'en'
        ? 'Kite could not load. Check your connection and reload the page.'
        : 'Không tải được Kite. Kiểm tra kết nối rồi tải lại trang.'
    var btn = document.createElement('button')
    btn.type = 'button'
    btn.textContent = lang === 'en' ? 'Reload page' : 'Tải lại trang'
    btn.addEventListener('click', function () {
      location.reload()
    })
    card.appendChild(text)
    card.appendChild(btn)
    still.replaceWith(card)
  }, BOOT_WATCHDOG_MS)
})()
