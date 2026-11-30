// Bench — API riêng của trang Bench (không sửa web/src/api.ts).
//
// Endpoint BE thật — router mới poc/kaggle_worker/web/bench_api.py
// (ĐÃ mount vào app.py ở wave tích hợp: include_router(create_bench_router)
// trong create_app, trước catch-all /{path:path}):
//   GET  /api/bench/sets               -> { sets: BenchSet[] }
//   POST /api/bench/sets               -> multipart: `file` XOR `link`, kèm
//        `name` (tên bench; để trống thì lấy tên file); trả 201 entry của bộ
//        mới { id, name, kind, format, origin, task_count, imported,
//        task_ids, skipped, status, note, created_at }. status có thể là
//        'pending_checkout' khi file JSON là SWE-bench mà chưa có
//        repo_checkout để giải test_patch (khi đó chưa chạy được).
//   POST /api/bench/sets/{id}/run      -> body { worker, model, label,
//        network_hosts, network_ack }; chạy nền qua ops.bench_start, 409 khi
//        bộ chưa có task / đang chờ checkout / đang có task chạy / đang có
//        lần đo chạy. Trả về { set_id, set_name, label, suites, ... }.
//   GET  /api/bench/runs               -> { runs: BenchRunRow[], official }
//        Mỗi dòng: { folder, label, started, model, worker, set_id,
//        set_name, kind: 'kite' | 'external', passed, total, percent, ci95,
//        tasks, failed, axes, overall, level, level_unstable,
//        criteria_version, gate_set, note }.
//        Dòng bộ NGOÀI: axes/overall/level LUÔN null — chỉ có passed/total
//        và percent. Dòng Kite: đủ 8 trục + overall + level (copy từ criteria
//        stamp; dòng cũ chưa có stamp thì axes null kèm note).
//   GET  /api/workers                  -> { workers: WorkerRow[] }.
//
// Dự phòng khi router chưa mount (404/405): trang rơi về endpoint cũ Gói 7
// (GET /api/bench/tasks, GET /api/bench/history, POST /api/bench/run cho bộ
// nội bộ Kite). Chế độ dự phòng không bịa được dòng bộ ngoài (endpoint cũ
// không lộ kết quả v1) và không chạy riêng được bộ ngoài — nút bấm báo rõ
// tên endpoint thiếu thay vì chạy chui rồi gán nhãn sai.
//
// Quy ước điểm (bench-standard v1, poc/kaggle_worker/bench_criteria.py):
//   * Mỗi trục 0-100% (100% = làm đúng hết task kiểm tra trục đó); hiển thị
//     dạng "70%", không phải "70 điểm".
//   * Điểm tổng = trung bình cộng 8 trục, làm tròn 1 chữ số thập phân (nửa lên)
//     TRƯỚC khi tra cấp độ; hiển thị dạng "69,8%" (dấu phẩy thập phân vi-VN).
//   * Cấp độ Dreyfus 5 bậc, mỗi bậc 20 điểm: 0-<20, 20-<40, 40-<60, 60-<80,
//     80-100. Chỉ lần chạy RIÊNG của Kite (có đủ 8 trục) mới có cấp độ.

import { ApiError, get, post, type BenchLevel, type BenchRunRow, type BenchTaskRow, type BenchTasks, type WorkerRow } from '../api'
import { useKite } from '../store'

export type { BenchLevel, BenchRunRow, BenchTaskRow, BenchTasks, WorkerRow }

/** 8 trục, đúng thứ tự radar của bench-standard §6 (tên chuẩn tiếng Việt). */
export const AXES: readonly string[] = ['Coding', 'Phân tích', 'Suy luận', 'Tốc độ', 'Đúng việc', 'Chi phí', 'Ổn định', 'Trí nhớ']

/** Bộ bench nội bộ Kite + 2 bộ ngoài có sẵn. */
export const SET_KITE = 'kite'
export const SET_TERMINAL_BENCH = 'terminal-bench'
export const SET_SWE_BENCH = 'swe-bench'

export const SET_NAME_VI: Record<string, string> = {
  [SET_KITE]: 'Bench nội bộ Kite',
  [SET_TERMINAL_BENCH]: 'Terminal-Bench',
  [SET_SWE_BENCH]: 'SWE-bench',
}

/** Cỡ gốc đã công bố của 2 bộ ngoài (bench_api.DATASET_TOTALS, kiểm 29/11/2026:
// Terminal-Bench 2.0 = 89 task, SWE-bench Verified = 500 instance) — chỉ để
// hiện "đã nhập X/Y", số task thật của Kite lấy từ task_count/imported. */
export const DATASET_TOTALS: Record<string, number> = { [SET_TERMINAL_BENCH]: 89, [SET_SWE_BENCH]: 500 }

/** Một bộ bench trong "Danh sách bench" (GET /api/bench/sets). */
export type BenchSet = {
  id: string
  name: string
  kind: 'kite' | 'external' | 'custom' | string
  task_count: number
  imported?: number
  dataset_total?: number | null
  status?: string
  note?: string
  origin?: { type?: string; url?: string; filename?: string } | null
  format?: string
  task_ids?: string[]
}

/** "70%" cho trục, "69,8%" cho điểm tổng (dấu phẩy thập phân vi-VN). */
export function formatPct(value: number, digits = 0): string {
  return `${value.toLocaleString('vi-VN', { minimumFractionDigits: digits, maximumFractionDigits: digits })}%`
}

/** Làm tròn 1 chữ số thập phân, nửa lên (như bench_criteria.round_score). */
export function round1HalfUp(value: number): number {
  return Math.floor(value * 10 + 0.5) / 10
}

/**
 * Điểm tổng = trung bình cộng 8 trục. null khi thiếu bất kỳ trục nào
 * (trung bình trên ít hơn 8 trục không phải điểm tổng — như run_overall).
 */
export function overallFromAxes(axes: Record<string, number | null> | null | undefined): number | null {
  if (!axes) return null
  const values: number[] = []
  for (const axis of AXES) {
    const score = axes[axis]
    if (score == null || Number.isNaN(score)) return null
    values.push(score)
  }
  return round1HalfUp(values.reduce((a, b) => a + b, 0) / values.length)
}

/** Cấp độ Dreyfus 1-5 theo điểm tổng đã làm tròn; null khi chưa có điểm tổng. */
export function dreyfusLevel(overall: number | null | undefined): number | null {
  if (overall == null || Number.isNaN(overall)) return null
  if (overall < 0 || overall > 100) return null
  if (overall === 100) return 5
  return Math.min(5, Math.floor(overall / 20) + 1)
}

/** Worker hãng Kaggle đang rảnh đầu tiên (type hoặc brand là kaggle). */
export function firstIdleKaggleWorker(workers: WorkerRow[]): WorkerRow | null {
  return (
    workers.find(
      (w) => (w.type === 'kaggle' || w.brand.toLowerCase() === 'kaggle') && w.enabled && w.alive && !w.busy,
    ) ?? null
  )
}

/** Lỗi khi BE chưa cung cấp/mount endpoint (404/405). */
export function isEndpointMissing(error: unknown): boolean {
  return error instanceof ApiError && (error.status === 404 || error.status === 405)
}

export function endpointMissingError(method: string, path: string, why: string): Error {
  return new Error(`BE chưa cung cấp ${method} ${path} (${why}); router bench_api.py chưa được mount vào app.py`)
}

/** "12/34" -> { passed: 12, total: 34 }; null khi không đúng dạng. */
export function parsePassTotal(text: unknown): { passed: number; total: number } | null {
  if (typeof text !== 'string') return null
  const m = text.trim().match(/^(\d+)\s*\/\s*(\d+)$/)
  if (!m) return null
  const passed = Number(m[1])
  const total = Number(m[2])
  if (total <= 0 || passed < 0 || passed > total) return null
  return { passed, total }
}

export type HistoryResult =
  | { kind: 'kite'; overall: number; level: number; axes: Record<string, number | null> }
  | { kind: 'external'; passed: number; total: number; pct: number | null }
  | { kind: 'legacy'; passed: number; total: number; pct: number | null }
  | { kind: 'none' }

export type BenchHistoryEntry = {
  key: string
  setId: string
  /** Tên bộ bench hiển thị; '—' khi không suy ra được. */
  setName: string
  started: unknown
  model: string
  /** ID worker Kaggle đã chạy; null = BE chưa trả (không bịa). */
  worker: string | null
  result: HistoryResult
  /** Ghi chú của BE cho dòng này (vd dòng cũ chưa có điểm trục). */
  note: string
}

type NewRunRow = {
  folder?: string
  label?: string
  started?: string
  model?: string | null
  worker?: string | null
  set_id?: string
  set_name?: string
  kind?: string
  passed?: number
  total?: number
  percent?: number | null
  axes?: Record<string, number | null> | null
  overall?: number | null
  level?: BenchLevel | null
  note?: string
}

/** Chuẩn hoá dòng GET /api/bench/runs (mới nhất trước). */
export function deriveRunEntries(rows: NewRunRow[]): BenchHistoryEntry[] {
  const entries = rows.map((row, i) => {
    const kind = row.kind === 'external' ? 'external' : 'kite'
    const passed = typeof row.passed === 'number' ? row.passed : null
    const total = typeof row.total === 'number' ? row.total : null
    const pct = typeof row.percent === 'number' ? row.percent : passed != null && total ? round1HalfUp((passed / total) * 100) : null
    let result: HistoryResult
    if (kind === 'external') {
      // Dòng bộ ngoài: chỉ % đạt + đúng/tổng task. Không 8 trục, không cấp độ.
      result = passed != null && total != null ? { kind: 'external', passed, total, pct } : { kind: 'none' }
    } else if (typeof row.overall === 'number' && row.axes) {
      const overall = row.overall
      const level = typeof row.level?.level === 'number' ? row.level.level : dreyfusLevel(overall)
      result = level != null ? { kind: 'kite', overall, level, axes: row.axes } : { kind: 'none' }
    } else if (passed != null && total != null) {
      result = { kind: 'legacy', passed, total, pct }
    } else {
      result = { kind: 'none' }
    }
    return {
      key: `${String(row.folder ?? '')}::${String(row.model ?? '')}::${i}`,
      setId: typeof row.set_id === 'string' ? row.set_id : 'unknown',
      setName: typeof row.set_name === 'string' && row.set_name ? row.set_name : '—',
      started: row.started ?? null,
      model: typeof row.model === 'string' && row.model ? row.model : '—',
      worker: typeof row.worker === 'string' && row.worker ? row.worker : null,
      result,
      note: typeof row.note === 'string' ? row.note : '',
    }
  })
  return entries.reverse()
}

/**
 * Chuẩn hoá dòng GET /api/bench/history cũ (chế độ dự phòng khi router mới
 * chưa mount). Phân loại — và KHÔNG bịa:
 * - Dòng có đủ 8 trục = lần chạy RIÊNG của Kite: điểm tổng % + cấp Dreyfus.
 * - Dòng cũ (chỉ có code "x/y", chưa có criteria): % code, không cấp độ.
 */
export function deriveLegacyEntries(rows: BenchRunRow[]): BenchHistoryEntry[] {
  const entries = rows.map((row, i) => {
    const systemConfig = (row.system_config ?? null) as Record<string, unknown> | null
    const worker =
      typeof row.worker === 'string' && row.worker
        ? row.worker
        : typeof systemConfig?.worker === 'string' && systemConfig.worker
          ? systemConfig.worker
          : null
    const axes = (row.axes ?? null) as Record<string, number | null> | null
    const overall = typeof row.overall === 'number' ? row.overall : overallFromAxes(axes)
    const level = overall != null ? dreyfusLevel(overall) : null
    let result: HistoryResult
    if (overall != null && axes && level != null) {
      result = { kind: 'kite', overall, level, axes }
    } else {
      const code = parsePassTotal(row.code)
      result = code ? { kind: 'legacy', ...code, pct: round1HalfUp((code.passed / code.total) * 100) } : { kind: 'none' }
    }
    return {
      key: `${String(row.folder ?? '')}::${String(row.model ?? '')}::${i}`,
      setId: SET_KITE,
      setName: SET_NAME_VI[SET_KITE],
      started: row.started ?? null,
      model: typeof row.model === 'string' ? row.model : '—',
      worker,
      result,
      note: '',
    }
  })
  return entries.reverse()
}

/** Gom task cũ (GET /api/bench/tasks) thành 3 bộ — chỉ dùng ở chế độ dự phòng. */
export function deriveLegacySets(tasks: BenchTaskRow[]): BenchSet[] {
  const bySource = (source: string) => tasks.filter((t) => t.source === source)
  return [
    { id: SET_KITE, name: SET_NAME_VI[SET_KITE], kind: 'kite', task_count: bySource('kite').length, imported: bySource('kite').length, dataset_total: null, status: 'ready' },
    { id: SET_TERMINAL_BENCH, name: SET_NAME_VI[SET_TERMINAL_BENCH], kind: 'external', task_count: bySource('terminal-bench').length, imported: bySource('terminal-bench').length, dataset_total: DATASET_TOTALS[SET_TERMINAL_BENCH], status: 'ready' },
    { id: SET_SWE_BENCH, name: SET_NAME_VI[SET_SWE_BENCH], kind: 'external', task_count: bySource('swe-bench').length, imported: bySource('swe-bench').length, dataset_total: DATASET_TOTALS[SET_SWE_BENCH], status: 'ready' },
  ]
}

export type BenchPageData = {
  /** 'new' = router bench_api.py đã mount; 'legacy' = rơi về endpoint cũ Gói 7. */
  mode: 'new' | 'legacy'
  sets: BenchSet[]
  entries: BenchHistoryEntry[]
}

/**
 * Tải toàn bộ dữ liệu trang: thử router mới trước, 404/405 thì rơi về
 * endpoint cũ. Cả hai đường đều không bịa số liệu.
 */
export async function loadBenchPage(): Promise<BenchPageData> {
  try {
    const [{ sets }, { runs }] = await Promise.all([
      get<{ sets: BenchSet[] }>('/api/bench/sets'),
      get<{ runs: NewRunRow[] }>('/api/bench/runs'),
    ])
    return { mode: 'new', sets, entries: deriveRunEntries(runs) }
  } catch (error) {
    if (!isEndpointMissing(error)) throw error
    const [{ tasks }, history] = await Promise.all([
      get<BenchTasks>('/api/bench/tasks'),
      get<{ runs: BenchRunRow[] }>('/api/bench/history'),
    ])
    return { mode: 'legacy', sets: deriveLegacySets(tasks), entries: deriveLegacyEntries(history.runs ?? []) }
  }
}

export function listWorkers() {
  return get<{ workers: WorkerRow[] }>('/api/workers')
}

/**
 * Chạy một bộ bench trên worker Kaggle đang rảnh (Bench CHỈ đo worker hãng
 * Kaggle; trang không có bộ chọn worker).
 * - Router mới: POST /api/bench/sets/{id}/run { worker, model: '', label: '',
 *   network_hosts: [], network_ack: false }.
 * - Chế độ dự phòng: chỉ bộ Kite chạy được qua POST /api/bench/run thật
 *   (suites 'code,lead,speed'); bộ ngoài báo rõ endpoint thiếu.
 */
export async function runBenchSet(set: BenchSet, kaggleWorker: WorkerRow, mode: 'new' | 'legacy'): Promise<{ label: string }> {
  if (mode === 'new') {
    const data = await post<{ label?: string; set_id?: string }>(`/api/bench/sets/${encodeURIComponent(set.id)}/run`, {
      worker: kaggleWorker.id,
      model: '',
      label: '',
      network_hosts: [],
      network_ack: false,
    })
    return { label: typeof data.label === 'string' && data.label ? data.label : set.id }
  }
  if (set.id !== SET_KITE) {
    throw endpointMissingError('POST', `/api/bench/sets/${set.id}/run`, `chạy riêng bộ ${set.name}`)
  }
  const data = await post<{ label?: string }>('/api/bench/run', {
    label: '',
    suites: 'code,lead,speed',
    models: '',
    worker: kaggleWorker.id,
    network_ack: false,
    network_hosts: [],
  })
  return { label: typeof data.label === 'string' && data.label ? data.label : set.id }
}

/** Kết quả suy ra từ file người dùng tải lên (chưa qua BE — chỉ để hiển thị). */
export type InferredSuite = {
  name: string
  kind: 'kite' | 'terminal-bench' | 'swe-bench' | 'unknown'
  /** null = chưa đếm được từ file (vd .zip, .md); BE đếm sau khi tải lên. */
  taskCount: number | null
  note: string
}

function fileBaseName(fileName: string): string {
  return fileName.replace(/\.(zip|json|md)$/i, '')
}

/**
 * Suy ra tên / loại / số task từ file local (.zip/.json/.md).
 * Chỉ suy ra khi có bằng chứng trong file; không đoán loại từ tên file.
 * BE tự sniff lại khi nhận file (bench_api.sniff_format) — đây chỉ là
 * dòng "Tự nhận" hiển thị trước khi tải lên.
 */
export async function inferSuiteFromFile(file: File): Promise<InferredSuite> {
  const name = fileBaseName(file.name) || 'bench-moi'
  const ext = file.name.split('.').pop()?.toLowerCase() ?? ''
  if (ext === 'json') {
    try {
      const text = await file.text()
      const data: unknown = JSON.parse(text)
      const items = Array.isArray(data) ? data : (data as Record<string, unknown>)?.tasks ?? (data as Record<string, unknown>)?.instances
      if (Array.isArray(items)) {
        const first = items[0] as Record<string, unknown> | undefined
        const looksSwe = !!first && typeof first.instance_id === 'string' && typeof first.repo === 'string'
        return {
          name,
          kind: looksSwe ? 'swe-bench' : 'unknown',
          taskCount: items.length,
          note: looksSwe ? 'file JSON chứa instance SWE-bench' : 'file JSON chứa danh sách task',
        }
      }
      return { name, kind: 'unknown', taskCount: null, note: 'file JSON không đếm được số task' }
    } catch {
      return { name, kind: 'unknown', taskCount: null, note: 'file JSON đọc không được' }
    }
  }
  if (ext === 'zip') {
    return { name, kind: 'unknown', taskCount: null, note: 'file .zip — loại và số task do BE đếm sau khi tải lên' }
  }
  if (ext === 'md') {
    return { name, kind: 'unknown', taskCount: null, note: 'file .md — mỗi bài là một mục ##, BE đếm sau khi tải lên' }
  }
  return { name, kind: 'unknown', taskCount: null, note: 'định dạng chưa nhận diện được' }
}

export type AddedSet = {
  id: string
  name: string
  kind: string
  task_count: number
  status: string
  note: string
}

function addedSetFrom(data: unknown, fallbackName: string): AddedSet {
  const d = (data ?? {}) as Record<string, unknown>
  if (typeof d.id !== 'string' || typeof d.task_count !== 'number') {
    throw new Error('BE trả về thiếu id/task_count sau khi thêm bench.')
  }
  return {
    id: d.id,
    name: typeof d.name === 'string' && d.name ? d.name : fallbackName,
    kind: typeof d.kind === 'string' ? d.kind : 'custom',
    task_count: d.task_count,
    status: typeof d.status === 'string' ? d.status : 'ready',
    note: typeof d.note === 'string' ? d.note : '',
  }
}

/**
 * Thêm bench mới — POST /api/bench/sets (multipart, đúng 1 trong 2 cách):
 * (1) tải file từ máy: FormData { file, name }; (2) dán link ngoài:
 * FormData { link, name } — BE tự tải về (tối đa 50 MB, timeout 30s).
 * 201 khi xong; lỗi 400 của BE (file/link không ra task nào, link tải
 * không được...) được hiện nguyên văn.
 */
export async function createBenchSet(input: { name: string; file: File } | { name: string; link: string }): Promise<AddedSet> {
  const csrf = useKite.getState().me?.csrf ?? ''
  const form = new FormData()
  if ('file' in input) {
    form.append('file', input.file)
  } else {
    form.append('link', input.link)
  }
  form.append('name', input.name)
  let res: Response
  try {
    res = await fetch('/api/bench/sets', {
      method: 'POST',
      headers: { 'X-CSRF-Token': csrf },
      body: form,
      credentials: 'same-origin',
    })
  } catch (error) {
    throw new Error(`Không gửi được: ${error instanceof Error ? error.message : String(error)}`)
  }
  if (res.status === 404 || res.status === 405) {
    throw endpointMissingError('POST', '/api/bench/sets', 'thêm bench mới (tải file / dán link)')
  }
  if (res.status === 401) throw new Error('Hết phiên đăng nhập, đăng nhập lại rồi thử tiếp.')
  const data: unknown = await res.json().catch(() => null)
  if (!res.ok) {
    const msg = (data as Record<string, unknown> | null)?.detail ?? (data as Record<string, unknown> | null)?.error
    throw new Error(typeof msg === 'string' ? msg : `Thêm bench thất bại (HTTP ${res.status})`)
  }
  return addedSetFrom(data, 'file' in input ? fileBaseName(input.file.name) : input.name)
}
