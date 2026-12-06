// Đồng bộ tab trình duyệt với trạng thái trang thật báo về (thuần logic,
// không import gì lúc chạy để test bằng `node --test` như
// browserCloseLogic.ts).
//
// Ngăn xếp Lùi/Tiến do FE giữ riêng cho từng tab. Trang Kaggle là SPA nên
// một lần điều hướng có thể báo nhiều URL trung gian qua trạng thái (vd
// /datasets -> /arenas -> /datasets): URL trùng đầu ngăn xếp Tiến nghĩa là
// trang vừa "tiến" tới đó, trùng đỉnh ngăn xếp Lùi nghĩa là vừa "lùi" về
// đó. Coi các URL trung gian đó là điều hướng mới (đẩy Lùi + xóa Tiến) sẽ
// giết nút Tiến ngay sau khi người dùng bấm Lùi — lỗi kiểm chứng thật
// 04/12/2026 (Pha 3 Việc 2-A): bấm Lùi xong nút Tiến tắt dù trang phía
// trước vẫn còn.
//
// Ghi chú của tab có hai nguồn: BE gửi qua WebSocket (lỗi điều hướng thật)
// và FE tự đặt (trang bị chặn ngay ở thanh địa chỉ, BE không hề biết).
// Trạng thái sạch chỉ được xóa ghi chú của BE; ghi chú FE đặt mà bị trạng
// thái sạch xóa ngay thì người dùng không kịp đọc vì sao trang bị chặn.

export type TabHistory = { url: string; back: string[]; forward: string[] }

export type SyncOutcome = { back: string[]; forward: string[]; consumedExpecting: boolean }

/**
 * Ngăn xếp Lùi/Tiến mới khi trang thật báo URL `url`.
 * `expecting` là URL của lần điều hướng FE chủ động gửi (nút Lùi/Tiến,
 * thanh địa chỉ, chuyển tab): URL trùng nó là lần đi đó đã tới đích,
 * ngăn xếp đã được nút bấm cập nhật sẵn nên giữ nguyên.
 */
export function syncHistory(tab: TabHistory, url: string, expecting: string | null): SyncOutcome {
  if (url === tab.url) {
    return { back: tab.back, forward: tab.forward, consumedExpecting: expecting === url }
  }
  // Đang có lần đi do FE gửi mà chưa tới đích: URL báo về khác đích là
  // trạng thái cũ đến muộn hoặc URL trung gian của SPA — giữ nguyên ngăn
  // xếp (nút bấm đã cập nhật lạc quan), không dịch theo. Dịch theo trạng
  // thái cũ trùng đỉnh Lùi sẽ làm rỗng ngăn xếp Lùi và tắt nút Lùi.
  // Người gọi chỉ truyền expecting còn tươi (chưa quá hạn chờ tới đích).
  if (expecting !== null && url !== expecting) {
    return { back: tab.back, forward: tab.forward, consumedExpecting: false }
  }
  // Tới đích của lần đi FE gửi, hoặc không có lần đi nào đang bay: URL
  // trùng đầu Tiến / đỉnh Lùi nghĩa là trang vừa tiến/lùi thật tới đó
  // (chuyển tab, SPA tự đổi URL) — ngăn xếp dịch theo thay vì coi là
  // điều hướng mới xóa Tiến.
  if (tab.forward[0] === url) {
    return {
      back: tab.url ? [...tab.back, tab.url] : tab.back,
      forward: tab.forward.slice(1),
      consumedExpecting: expecting === url,
    }
  }
  if (tab.back[tab.back.length - 1] === url) {
    return {
      back: tab.back.slice(0, -1),
      forward: tab.url ? [tab.url, ...tab.forward] : tab.forward,
      consumedExpecting: expecting === url,
    }
  }
  if (expecting !== null && url === expecting) {
    return { back: tab.back, forward: tab.forward, consumedExpecting: true }
  }
  return {
    back: tab.url ? [...tab.back, tab.url] : tab.back,
    forward: [],
    consumedExpecting: false,
  }
}

/**
 * Rút lại điều hướng lạc quan khi BE từ chối đúng địa chỉ FE đang chờ:
 * gõ từ khóa làm FE chuyển tab sang URL tìm kiếm Google và đẩy trang
 * hiện tại vào Lùi trước khi BE kịp chặn; BE báo `blocked` trùng
 * `expecting` và trang thật vẫn ở `statusUrl`. Mục đỉnh Lùi lúc đó là
 * chính trang đang xem — rút nó để nút Lùi không trỏ vào trang hiện
 * tại. Chặn khác (bấm link trong trang, expecting không trùng) thì
 * không phải lần đi của FE bị từ chối: trả null, ngăn xếp giữ nguyên.
 */
export function refusedRollback(
  tab: TabHistory,
  statusUrl: string,
  blocked: string,
  expecting: string | null,
): SyncOutcome | null {
  if (!blocked || expecting === null || blocked !== expecting) return null
  const back =
    tab.back[tab.back.length - 1] === statusUrl ? tab.back.slice(0, -1) : tab.back
  return { back, forward: tab.forward, consumedExpecting: true }
}

export type TabNote = { note: string; noteFromBe: boolean }

/**
 * Ghi chú của tab sau một lần đồng bộ trạng thái. Điều hướng thật (URL
 * đổi) tới trang sạch thì xóa ghi chú cũ; URL không đổi thì trạng thái
 * sạch chỉ xóa ghi chú do BE đặt — ghi chú FE tự đặt (trang bị chặn ở
 * thanh địa chỉ) phải ở lại cho người dùng đọc.
 */
export function syncNote(tab: TabNote, urlChanged: boolean, clean: boolean): TabNote {
  // Chỉ trả đúng hai trường ghi chú, không bao giờ trả nguyên object
  // tab: người gọi spread kết quả vào tab mới sau url/title/input, trả
  // nguyên tab sẽ ghi đè các trường vừa đồng bộ bằng giá trị cũ (tab
  // kẹt ở URL lạc quan bị chặn — kiểm chứng thật 04/12/2026, ca 2d).
  if (clean && (urlChanged || tab.noteFromBe)) return { note: '', noteFromBe: false }
  return { note: tab.note, noteFromBe: tab.noteFromBe }
}
