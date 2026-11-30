// Trang Trình duyệt: mở ra là trình duyệt lấp đầy khung chính, không tiêu đề
// H1 hay phụ đề. Mọi UI nằm trong KaggleScreen (thanh tab, thanh địa chỉ,
// khung web); trang này chỉ bọc nó ở chế độ đầy trang. Nav "Trình duyệt" nằm
// trong panel trái ngay sau Worker, route "/browser" (xem web/src/App.tsx).
import KaggleScreen from '../components/KaggleScreen'

export default function Browser({ parts }: { parts: string[] }) {
  return <KaggleScreen key={parts.join('/')} mode="page" />
}
