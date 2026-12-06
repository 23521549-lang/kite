// Trang Trình duyệt: mở ra là trình duyệt lấp đầy khung chính, không tiêu đề
// H1 hay phụ đề. Mọi UI nằm trong KaggleScreen (thanh tab, thanh địa chỉ,
// khung web); trang này chỉ bọc nó ở chế độ đầy trang. KaggleScreen mount là
// mở trình duyệt thật ngay: hỏi GET /api/browser/status — đang mở thì để yên,
// chưa mở (chưa có worker) thì POST /api/browser/open {} mở kaggle.com thật
// rồi nối WebSocket (xem effect mount trong KaggleScreen.tsx + Browser.api.ts).
// Đóng trang chỉ ẩn trình duyệt (chạy nền); chỉ "Dừng trình duyệt" có xác
// nhận mới dừng hẳn. Nav "Trình duyệt" nằm trong panel trái ngay sau Worker,
// route "/browser" (xem web/src/App.tsx).
import KaggleScreen from '../components/KaggleScreen'

export default function Browser({ parts }: { parts: string[] }) {
  return <KaggleScreen key={parts.join('/')} mode="page" />
}
