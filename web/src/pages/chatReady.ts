// Logic "chat sẵn sàng" phía FE (V1-1/V1-3, trích thành module thuần ở
// lane U1 Pha 4 để test đơn vị bằng node — web/tests/chat-ready.test.ts).
//
// Máy chủ (/api/chat/info) nói chat có bắt đầu được không qua `ready` +
// `reason` (no_worker | gateway_pending | gateway_down |
// chat_setup_failed | config_error | null) và `opencode.reachable` tách
// riêng. Module này ghép các trường đó thành một "kind" duy nhất cho
// khung chưa sẵn sàng + khóa composer/nút Phiên mới, và chọn khóa chữ
// i18n theo kind. Không import React/DOM: cùng một logic chạy trong
// trình duyệt và trong node --test.

import type { DictKey } from '../i18n'

export type NotReadyKind = 'need-worker' | 'gateway-pending' | 'chat-error' | 'opencode-down' | 'load-error'

/**
 * Hạn chờ một lượt nạp /api/chat/info (Pha 3 Việc 1-A). Máy chủ tự giới
 * hạn các lượt gọi con (gateway 3s, OpenCode 5s), nhưng khi máy chủ đói
 * CPU thì fetch có thể treo lâu hơn nhiều; không có hạn phía FE thì
 * skeleton "Đang tải…" treo vô hạn và single-flight của useLoad chặn cả
 * các vòng poll sau. Hết hạn → fetch reject → khung load-error có nút
 * Kiểm tra lại, vòng poll 30s vẫn chạy tiếp.
 */
export const CHAT_INFO_TIMEOUT_MS = 15000

export function chatInfoSignal(ms: number = CHAT_INFO_TIMEOUT_MS): AbortSignal {
  return AbortSignal.timeout(ms)
}

export type ChatInfoLike = {
  ready: boolean
  // Lý do chưa sẵn sàng từ máy chủ (V1-3). Thiếu trường này (máy chủ cũ)
  // thì !ready vẫn hiểu là cần tạo worker như trước.
  reason?: string | null
  opencode: { reachable: boolean; version: string | null; error: string | null }
}

/**
 * Kind của khung chưa sẵn sàng, hoặc null khi chat dùng được (hoặc khi
 * trạng thái còn đang tải và chưa có lỗi — cột giữa hiện skeleton).
 */
export function chatNotReadyKind(info: ChatInfoLike | undefined, hasLoadError: boolean): NotReadyKind | null {
  // Lỗi tải chỉ thành khung load-error khi chưa từng có info: useLoad giữ
  // info cũ khi một vòng poll hỏng, và một vòng hỏng thoáng qua không
  // được tháo khung chat đang dùng (Conversation mất EventSource/trạng
  // thái trực tiếp) — info cũ vẫn là trạng thái tốt nhất đang có, vòng
  // poll kế tiếp tự sửa lại.
  if (!info) return hasLoadError ? 'load-error' : null
  if (!info.ready) {
    if (info.reason === 'gateway_pending') return 'gateway-pending'
    // Thiếu reason (máy chủ cũ) hoặc no_worker: hướng tạo worker như
    // trước. Reason lạ (máy chủ mới hơn FE): lỗi chat chung, không hướng
    // tạo worker sai khi worker có thể đã có.
    if (info.reason == null || info.reason === 'no_worker') return 'need-worker'
    return 'chat-error'
  }
  // Payload thiếu trường opencode (máy chủ lạ/hỏng) không được làm sập
  // trang: coi như chưa nối được máy chủ chat.
  return info.opencode?.reachable ? null : 'opencode-down'
}

/** Chat bắt đầu được ngay: máy chủ nói ready và máy chủ chat trả lời. */
export function isChatReady(info: ChatInfoLike | undefined): boolean {
  return !!info?.ready && !!info.opencode?.reachable
}

/** Khóa chữ cho từng kind: nội dung khung, lý do khóa composer, lý do khóa nút Phiên mới. */
export function notReadyTextKeys(kind: NotReadyKind): { body: DictKey; locked: DictKey; newSession: DictKey } {
  switch (kind) {
    case 'need-worker':
      return {
        body: 'chat.not-ready-need-worker',
        locked: 'chat.composer-locked-need-worker',
        newSession: 'chat.new-session-locked',
      }
    case 'gateway-pending':
      return {
        body: 'chat.not-ready-gateway-pending',
        locked: 'chat.composer-locked-gateway-pending',
        newSession: 'chat.composer-locked-gateway-pending',
      }
    case 'chat-error':
      return {
        body: 'chat.not-ready-chat-error',
        locked: 'chat.composer-locked-chat-error',
        newSession: 'chat.composer-locked-chat-error',
      }
    case 'opencode-down':
      return {
        body: 'chat.not-ready-opencode',
        locked: 'chat.composer-locked-opencode',
        newSession: 'chat.composer-locked-opencode',
      }
    case 'load-error':
      return {
        body: 'chat.not-ready-load-error',
        locked: 'chat.composer-locked-load-error',
        newSession: 'chat.composer-locked-load-error',
      }
  }
}
