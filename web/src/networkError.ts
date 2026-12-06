// Nhận diện lỗi mạng của fetch — thuần, không import gì lúc chạy, để
// test node nạp trực tiếp bằng type-stripping (cùng mẫu
// workerFormValidation.ts). util.notifyError/useLoad dùng hàm này để
// hiện câu common.network-error theo ngôn ngữ đang chọn thay vì nguyên
// văn chuỗi của trình duyệt ("Failed to fetch"…) dưới tiêu đề tiếng
// Việt. Lỗi máy chủ/lỗi nghiệp vụ (chuỗi BE trả về) không khớp các mẫu
// này và giữ nguyên đường dịch beError.i18n như cũ.

const NETWORK_FAILURE_PATTERNS: readonly RegExp[] = [
  /failed to fetch/i, // Chrome/Edge
  /networkerror when attempting to fetch/i, // Firefox
  /^load failed$/i, // Safari
  /network request failed/i, // fetch polyfill / React Native-style
  /timed out/i, // hết hạn chờ phía FE: "signal timed out" (Chrome) / "The operation timed out." (Safari, Firefox)
  /operation was aborted/i, // AbortError khi signal hủy lượt fetch
  /user aborted/i, // "The user aborted a request." (Safari)
]

export function isNetworkFailure(message: string): boolean {
  return NETWORK_FAILURE_PATTERNS.some((pattern) => pattern.test(message.trim()))
}
