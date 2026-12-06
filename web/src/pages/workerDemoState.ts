// Nhãn trạng thái thẻ worker theo đúng demo (chỉ 4 nhãn, chữ hoa qua CSS):
// Sẵn sàng / Đang chạy / Đã tắt / Chưa kết nối. workerState() có 7 key nên
// 3 key tạm thời gộp vào nhãn gần nhất: đang khởi động → Đang chạy;
// đang dừng / tắt trong cấu hình / công tắc tắt → Đã tắt.
//
// Nhãn đi qua i18n (workers.state.*) như Giám sát đã làm với
// monitor.status.* (lane U5): module này chỉ giữ ánh xạ key → khóa i18n +
// lớp màu, chữ hiển thị lấy từ từ điển VI/EN lúc render. Logic thuần,
// khóa bằng web/tests/worker-demo-state.test.ts.
import type { DictKey } from '../i18n'
import type { WorkerStateKey } from '../util'

export type WorkerDemoStateCls = 'ok' | 'run' | 'off'

export const WORKER_DEMO_STATE: Record<
  WorkerStateKey,
  { labelKey: DictKey; cls: WorkerDemoStateCls }
> = {
  idle: { labelKey: 'workers.state.ready', cls: 'ok' },
  busy: { labelKey: 'workers.state.running', cls: 'run' },
  starting: { labelKey: 'workers.state.running', cls: 'run' },
  stopping: { labelKey: 'workers.state.off', cls: 'off' },
  disabled: { labelKey: 'workers.state.off', cls: 'off' },
  'switch-off': { labelKey: 'workers.state.off', cls: 'off' },
  offline: { labelKey: 'workers.state.disconnected', cls: 'off' },
}
