// Chấm trạng thái nhỏ ở thanh bên (App) và panel Tổng quan. Tách khỏi
// common.tsx để App không kéo cả chunk common (Modal, JsonView, Bars...)
// vào lần tải đầu — chunk đầu chỉ còn shell (Việc 8, lane perf-fe).
// common.tsx xuất lại Dot từ đây nên các trang không đổi import.
export function Dot({ color, title }: { color: string; title?: string }) {
  return <span className="dot" title={title} style={{ background: `var(--mantine-color-${color}-6)` }} />
}
