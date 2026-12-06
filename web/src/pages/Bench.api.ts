// Bench — API riêng của trang Bench (không sửa web/src/api.ts).
//
// Endpoint BE thật — router mới poc/kaggle_worker/web/bench_api.py
// (ĐÃ mount vào app.py ở wave tích hợp: include_router(create_bench_router)
// trong create_app, trước catch-all /{path:path}):
//   GET  /api/bench/sets               -> { sets: BenchSet[] }
//        Mỗi bộ: task_count_loaded = số task thật chạy được ngay (số
//        chính; chưa nạp thì 0), source_name/source_total = tên/cỡ danh
//        nghĩa của bộ gốc (89/500 cho bộ ngoài; null cho Kite nội bộ).
//        runnable/imported/dataset_total/task_count là trường cũ tương
//        thích — xem chú thích từng trường ở type BenchSet.
//   POST /api/bench/sets               -> multipart: `file` XOR `link`, kèm
//        `name` (tên bench; để trống thì lấy tên file); trả 201 entry của bộ
//        mới { id, name, kind, format, origin, task_count, imported,
//        task_count_loaded, source_total, source_name, task_ids, skipped,
//        status, note, created_at }. task_count_loaded = số bài đã nạp
//        chạy được ngay (số chính); source_total = tổng bài trong file
//        (= task_count cũ). status có thể là
//        'pending_checkout' khi file JSON là SWE-bench mà chưa có
//        repo_checkout để giải test_patch (khi đó chưa chạy được).
//   POST /api/bench/sets/{id}/run      -> body { worker, model, label,
//        network_hosts, network_ack }; chạy nền qua ops.bench_start, 409 khi
//        bộ chưa có task / đang chờ checkout / đang có task chạy / đang có
//        lần đo chạy. Trả về { set_id, set_name, label, suites, ... }.
//   DELETE /api/bench/sets/{id}        -> xóa bộ TỰ THÊM (Việc 5): thư mục
//        bài + lịch sử chạy của bộ mất theo. 3 bộ có sẵn -> 409, đang có
//        lần đo chạy -> 409, không có bộ -> 404. Trả { ok, id, name,
//        removed_tasks, removed_runs }.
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
// Quy ước điểm (chuẩn thống nhất v2, Thuận duyệt 02/12/2026;
// poc/kaggle_worker/bench_criteria.py):
//   * Mỗi task gắn đúng 1 trục chính lúc nhập/tạo; điểm trục = tỉ lệ task
//     đạt của trục đó. Trục có <3 task (axes_status insufficient/no_tasks)
//     là "chưa đủ dữ liệu" — điểm null, không hiện 0 hay số giả.
//   * Điểm tổng = trung bình các trục CÓ dữ liệu, làm tròn 1 chữ số thập
//     phân (nửa lên) TRƯỚC khi tra bậc; hiển thị dạng "69,8%" (dấu phẩy
//     thập phân vi-VN), kèm "trên N/8 trục" khi overall_axes < 8.
//   * Bậc Dreyfus lấy từ BE, một nguồn duy nhất: số bậc của lần chạy là
//     tem `row.level.level` của BE; bảng 5 bậc (tên VI/EN + khoảng điểm,
//     mốc chia đều 20) lấy từ GET /api/bench/levels. Dòng cũ thiếu tem
//     level thì tra bậc bằng khoảng của chính bảng BE đó — FE không còn
//     mốc demo 0/40/55/75/90. 69,8% -> bậc 4 "Thành thạo · Proficient".
//     Chỉ lần chạy RIÊNG của Kite (có trục) mới có bậc; dòng bộ ngoài chỉ
//     có % đạt, không quy ra trục/bậc.

import { requireArrayField } from '../responseShapeLogic'
import { ApiError, del, get, post, type BenchLevel, type BenchRunRow, type BenchTaskRow, type BenchTasks, type WorkerRow } from '../api'
import { useKite } from '../store'
import { percentFromCounts } from './benchPercent'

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

// --- Dịch chữ BE sinh ra cho trang Bench (Pha 3, Việc 5-B) ------------------
// BE viết lý do/lỗi bằng tiếng Việt (người viết bài đọc). Ở chế độ EN trang
// không được hiện nguyên văn tiếng Việt cạnh khung đã dịch: lỗi validate
// dịch theo mã có cấu trúc (code/field của bench_standard), lý do văn bản
// tự do dịch theo các khung câu đã biết của BE (bench_api /
// bench_importers / bench_store / mcp_server). Khung lạ giữ nguyên văn —
// thà còn sót một câu lạ còn hơn dịch sai. Chế độ VI giữ nguyên văn BE.

const AXIS_EN_LABEL: Record<string, string> = {
  Coding: 'Coding',
  'Phân tích': 'Analysis',
  'Suy luận': 'Reasoning',
  'Tốc độ': 'Speed',
  'Đúng việc': 'Right task',
  'Chi phí': 'Cost',
  'Ổn định': 'Stability',
  'Trí nhớ': 'Memory',
}
const AXES_EN_LIST = 'Coding, Analysis, Reasoning, Speed, Right task, Cost, Stability, Memory'

function benchLang(): 'en' | 'vi' {
  try {
    return localStorage.getItem('kite-language') === 'en' ? 'en' : 'vi'
  } catch {
    return 'vi'
  }
}

function axisEnLabel(name: string): string {
  return AXIS_EN_LABEL[name] ?? name
}

function quotedValues(message: string): string[] {
  return [...message.matchAll(/'([^']*)'/g)].map((m) => m[1])
}

function dangLaTail(message: string): string | null {
  const m = message.match(/đang là (.+)$/)
  return m ? m[1] : null
}

/**
 * Dịch một lỗi validate của BE (bench_standard.ValidationError) sang EN
 * theo code + field; `null` khi không nhận ra khung (nơi gọi tự dự phòng).
 * Cũng nhận diện được các khung khi code vắng mặt (lý do skip của
 * importer chỉ còn chuỗi "field: message").
 */
function localizeValidationMessage(field: string, code: string | undefined, message: string): string | null {
  const q = quotedValues(message)
  const axisInMessage = q.find((v) => v in AXIS_EN_LABEL)
  if (code === 'missing_required_for_axis' || /bắt buộc có trường/.test(message) || /bắt buộc khai ít nhất một ngân sách/.test(message)) {
    if (/ít nhất một ngân sách/.test(message)) {
      return "primary axis 'Cost' requires at least one budget: 'cost_budget_gpu_minutes' (GPU minutes, GPU worker) or 'cost_budget_usd' (USD, paid worker)"
    }
    const axis = axisInMessage ?? q[0] ?? ''
    return `primary axis '${axisEnLabel(axis)}' requires field '${field}' (the task declares primary axis '${axisEnLabel(axis)}' but is missing it)`
  }
  if (code === 'missing_field' || /thiếu trường bắt buộc/.test(message) || /bắt buộc có/.test(message) || /phải đi cùng nhau/.test(message)) {
    if (field === 'axis') {
      return "missing required field 'axis' (the task's single primary axis; a legacy v1 'axes: [...]' list is still accepted and migrates to its first element)"
    }
    if (field === 'environment.network.hosts') return 'network must declare hosts'
    if (/kind=repo bắt buộc có/.test(message)) return `kind=repo requires ${field}`
    if (/phải đi cùng nhau/.test(message)) return 'repo and base_commit must come together'
    if (field === 'scenario') return 'kind=scenario requires a scenario block'
    if (field === 'scenario.prompt') return 'scenario.prompt is required and must be a non-empty string'
    if (field === 'scenario.expect') return 'scenario.expect is required (a list of tools; empty means answering without tools)'
    return `missing required field '${field}'`
  }
  if (code === 'invalid_enum' || /không hợp lệ:.*\(8 trục/.test(message) || /phải là một trong/.test(message) || /phải là 'vi' hoặc 'en'/.test(message)) {
    if (field === 'axis' || field.startsWith('axes[')) {
      return `invalid primary axis: '${q[0] ?? ''}' (the 8 axes: ${AXES_EN_LIST})`
    }
    if (field === 'kind') {
      const list = message.match(/\[([^\]]*)\]/)?.[1] ?? ''
      return `kind must be one of [${list}], got '${q[q.length - 1] ?? ''}'`
    }
    if (field === 'language') return `language must be 'vi' or 'en', got '${q[q.length - 1] ?? ''}'`
    return `${field} is not an allowed value`
  }
  if (code === 'duplicate_axis' || /khai trùng/.test(message)) {
    return `axis '${axisEnLabel(q[0] ?? '')}' is declared twice`
  }
  if (code === 'conflicting_axis' || /mâu thuẫn với axes\[0\]/.test(message)) {
    return `axis '${axisEnLabel(q[0] ?? '')}' conflicts with axes[0] '${axisEnLabel(q[1] ?? '')}': the primary axis must be the first element of axes (or drop axes and declare only axis)`
  }
  if (code === 'duplicate_id' || /đã có ở .*\(id phải duy nhất/.test(message)) {
    return `id '${q[0] ?? ''}' already exists elsewhere (ids must be unique within one task set)`
  }
  if (code === 'empty_hosts') {
    return 'an empty network.hosts makes the task invalid: an offline task omits the network block entirely'
  }
  if (code === 'too_many_hosts') {
    const nums = message.match(/\d+/g) ?? []
    return `network.hosts allows at most ${nums[0] ?? ''} entries, got ${nums[1] ?? ''}`
  }
  if (code === 'invalid_hostname') {
    return `invalid hostname: '${q[0] ?? ''}' (a bare hostname: no scheme, no * wildcard, no bare IP)`
  }
  if (code === 'missing_file') {
    if (/không còn trên đĩa/.test(message)) {
      return 'the task folder or task.yaml is no longer on disk (the set loaded this task at import but it cannot be found now); restore the task folder or re-import the set'
    }
    const m = message.match(/không đọc được (.+): (.+)$/)
    if (m) return `could not read ${m[1]}: ${m[2]}`
    return 'task.yaml is missing or unreadable'
  }
  if (code === 'invalid_encoding') {
    return `task.yaml is not UTF-8 text: ${message.replace(/^task\.yaml không phải văn bản UTF-8: /, '')}`
  }
  if (code === 'yaml_error') {
    return `task.yaml YAML syntax error: ${message.replace(/^task\.yaml lỗi cú pháp YAML: /, '').replace(/^task\.yaml không phải.*$/, 'task.yaml must be a YAML mapping')}`
  }
  if (code === 'unreadable') {
    const m = message.match(/không liệt kê được thư mục bài bench (.+): (.+)$/)
    return m ? `could not list the bench task folder ${m[1]}: ${m[2]}` : 'the bench task folder could not be listed'
  }
  if (code === 'invalid_type' || /phải là mapping/.test(message) || /phải là danh sách/.test(message)) {
    if (field === '$') return 'task.yaml must be a YAML mapping at the top level'
    if (field.endsWith('hosts')) return 'hosts must be a list of hostnames'
    if (/phải là danh sách chuỗi/.test(message)) return 'must be a list of strings'
    if (field === 'environment.requires.gpu') return 'requires.gpu must be true/false'
    if (field === 'scenario.optional') return 'scenario.optional must be true/false'
    if (/phải là mapping/.test(message)) return `${field} must be a mapping`
    return `${field} has the wrong type`
  }
  if (code === 'invalid_value' || message) {
    const tail = dangLaTail(message)
    if (field === 'id') {
      if (/chuỗi không rỗng/.test(message)) return 'id must be a non-empty string'
      const max = message.match(/tối đa (\d+) ký tự/)?.[1] ?? '128'
      return `id may only contain letters/digits/. _ -, must start with a letter/digit, at most ${max} characters`
    }
    if (field === 'goal') return 'goal must be a non-empty string'
    if (field === 'difficulty') return 'difficulty must be a non-empty string or a positive number'
    if (field === 'timeouts') return 'timeouts must be a non-empty mapping (e.g. {setup: 600, test: 300})'
    if (field.startsWith('timeouts.')) return `timeout '${field.slice('timeouts.'.length)}' must be a positive number (seconds), got ${tail ?? ''}`
    if (field === 'environment.setup' || field === 'environment.dockerfile') {
      return `${field.slice('environment.'.length)} must be a non-empty string`
    }
    if (field === 'environment.requires.network') {
      return 'declare networking only at environment.network, not requires.network'
    }
    if (field.startsWith('environment.network.')) {
      return `v1 only allows the 'hosts' key in network, got '${q[q.length - 1] ?? ''}'`
    }
    if (field === 'par_seconds') return `par_seconds must be a positive number (seconds), got ${tail ?? ''}`
    if (field === 'cost_budget_gpu_minutes') return `cost_budget_gpu_minutes must be a positive number (GPU minutes), got ${tail ?? ''}`
    if (field === 'cost_budget_usd') return `cost_budget_usd must be a positive number (USD), got ${tail ?? ''}`
    if (field === 'lesson_ref') return 'lesson_ref must be a non-empty string'
    if (field === 'axes') return 'axes must be a non-empty list'
    if (field === 'fault.type') return 'fault.type must be a non-empty string'
    if (field === 'repo') return 'repo must be a non-empty string'
    if (field === 'base_commit') return 'base_commit must be a git SHA (7-40 hex characters)'
    if (field === 'scenario.expect') return 'scenario.expect must be a list of tool names'
    if (field === 'scenario.args') return 'scenario.args must be a mapping of parameter name -> regex (string)'
    if (field === 'scenario.count') return 'scenario.count must be a mapping of tool name -> integer >= 1'
    if (field === 'scenario.category') return 'scenario.category must be a non-empty string'
    if (/danh sách không được rỗng/.test(message)) return 'the list must not be empty'
    if (/mọi phần tử phải là chuỗi không rỗng/.test(message)) {
      const bad = message.match(/sai: (.+)$/)?.[1] ?? ''
      return `every item must be a non-empty string, invalid: ${bad}`
    }
    if (code === 'invalid_value') return `${field} is invalid`
  }
  return null
}

/** Một lỗi validate của BE → chữ hiện trên trang ("field: lý do"). */
export function localizeBenchError(error: { field?: string; code?: string; message?: string }): string {
  const field = error.field ?? ''
  const message = error.message ?? ''
  if (benchLang() === 'vi') return [field, message].filter(Boolean).join(': ')
  const en = localizeValidationMessage(field, error.code, message) ?? localizeBenchBeText(message)
  return field ? `${field}: ${en}` : en
}

/** Dịch các mảnh "field: message" lồng trong lý do ghép của BE. */
function localizeValidationFragments(text: string): string {
  const withParens = text.replace(/\(([\w.$]+(?:\[\d+\])?): ([^)]+)\)/g, (whole, field: string, msg: string) => {
    const en = localizeValidationMessage(field, undefined, msg)
    return en ? `(${field}: ${en})` : whole
  })
  return withParens.replace(/(^|[:;] )([\w.$]+(?:\[\d+\])?): ([^;]+)/g, (whole, pre: string, field: string, msg: string) => {
    const en = localizeValidationMessage(field, undefined, msg)
    return en ? `${pre}${field}: ${en}` : whole
  })
}

type BeFrame = [RegExp, string | ((...args: string[]) => string)]

const BE_TEXT_FRAMES: BeFrame[] = [
  // --- khung ghép lý do nhập bài ---
  [/không ghi được bài v1 nào: /g, 'no v1 task could be written: '],
  [/không ghi được bài nào từ file \.md: /g, 'no task could be written from the .md file: '],
  [/file zip không nhập được bài nào: /g, 'no task could be imported from the zip file: '],
  [/file zip không có thư mục bài nào \(cần thư mục con chứa task\.yaml\)/g, 'the zip file has no task folder (it needs subfolders containing task.yaml)'],
  [/không nhập được instance SWE-bench nào: /g, 'no SWE-bench instance could be imported: '],
  [/bài '([^']+)' không đạt chuẩn v1: /g, "task '$1' does not meet the v1 standard: "],
  [/bài '([^']+)' sau khi nhập không đạt chuẩn bench: /g, "task '$1' does not meet the bench standard after import: "],
  [/bài không đạt chuẩn v1: /g, 'the task does not meet the v1 standard: '],
  [/thư mục bài sau khi nhập không nạp được: /g, 'the task folder could not be loaded after import: '],
  [/bài '([^']+)' đã tồn tại \(đã có thư mục trên đĩa, không ghi đè\)/g, "task '$1' already exists (its folder is already on disk; not overwritten)"],
  [/bài '([^']+)' đã có thư mục trên đĩa \(không ghi đè\)/g, "task '$1' already has a folder on disk (not overwritten)"],
  [/không ghi được bài '([^']+)': /g, "could not write task '$1': "],
  [/id bài không hợp lệ \(không dùng làm tên thư mục được\): /g, 'invalid task id (cannot be used as a folder name): '],
  [/id bài trong task\.yaml không hợp lệ: /g, 'invalid task id in task.yaml: '],
  [/id bài không hợp lệ: /g, 'invalid task id: '],
  [/id bài '([^']+)' trùng với bài đã nhập trong cùng file zip/g, "task id '$1' duplicates a task already imported from the same zip file"],
  [/không đọc được task\.yaml: /g, 'could not read task.yaml: '],
  [/import thất bại bất ngờ: /g, 'unexpected import failure: '],
  [/import thất bại/g, 'import failed'],
  [/không chép được thư mục bài: /g, 'could not copy the task folder: '],
  [/task\.yaml nằm ở gốc zip: mỗi bài cần nằm trong một thư mục con riêng \(tên thư mục là id bài\)/g, 'task.yaml sits at the zip root: each task needs its own subfolder (the folder name is the task id)'],
  [/task\.yaml không phải bài Terminal-Bench \(thiếu instruction\) cũng không phải bài v1 \(thiếu id\/goal\/kind\)/g, 'task.yaml is neither a Terminal-Bench task (missing instruction) nor a v1 task (missing id/goal/kind)'],
  [/bài '([^']+)': trường (\w+) phải là mapping đường dẫn -> nội dung text, đang là (\w+)/g, "task '$1': field $2 must be a mapping of path -> text content, got $3"],
  [/bài '([^']+)': đường dẫn (\w+) không an toàn: ('[^']+') \(phải tương đối, nằm trong thư mục bài, không chứa '\.\.'\)/g, "task '$1': unsafe $2 path: $3 (must be relative, inside the task folder, no '..')"],
  [/bài '([^']+)': đường dẫn (\w+) trùng nhau sau chuẩn hóa: ('[^']+')/g, "task '$1': $2 paths collide after normalization: $3"],
  [/bài '([^']+)': nội dung (\w+) ('[^']+') phải là chuỗi text, đang là (\w+)/g, "task '$1': $2 content $3 must be text, got $4"],
  [/chưa có repo_checkout/g, 'no repo_checkout yet'],
  // --- lỗi file/JSON/link lúc thêm bộ ---
  [/dòng JSON lỗi cú pháp: /g, 'JSON syntax error: '],
  [/JSON không phải instance SWE-bench \(cần instance_id\) cũng không phải bài v1 \(cần id\/goal\/kind cho mỗi bài\)/g, 'the JSON is neither SWE-bench instances (needs instance_id) nor v1 tasks (needs id/goal/kind per task)'],
  [/không nhận ra định dạng file ('[^']+'): không phải zip\/json\/markdown/g, 'could not recognize the format of file $1: not zip/json/markdown'],
  [/file \.md không phải UTF-8: /g, 'the .md file is not UTF-8: '],
  [/file \.md không có mục ## <id> nào có nội dung \(mỗi bài là một mục ##, thân mục là đề bài\)/g, 'the .md file has no ## <id> section with content (each task is a ## section; the section body is the task prompt)'],
  [/file zip lỗi khi giải nén mục ('[^']+'): /g, 'zip error while extracting entry $1: '],
  [/file zip lỗi: /g, 'zip file error: '],
  [/file zip có quá nhiều mục \((\d+); tối đa (\d+)\)/g, 'the zip file has too many entries ($1; at most $2)'],
  [/file zip chứa symlink ('[^']+'): symlink không được phép [^;]*/g, 'the zip file contains symlink $1: symlinks are not allowed'],
  [/file zip chứa đường dẫn không an toàn ('[^']+'): [^;]*/g, 'the zip file contains an unsafe path $1'],
  [/file zip chứa hai mục cùng đường dẫn ('[^']+'): [^;]*/g, 'the zip file contains two entries with the same path $1'],
  [/mục ('[^']+') trong zip quá lớn khi giải nén [^;]*/g, 'entry $1 in the zip is too large when extracted'],
  [/file zip quá lớn khi giải nén \(tổng trên [^)]*\)/g, 'the zip file is too large when extracted'],
  [/thêm bench bằng đúng một cách: tải file lên HOẶC dán link ngoài/g, 'add a bench in exactly one way: upload a file OR paste an external link'],
  [/file quá lớn; tối đa 50 MB/g, 'file too large; at most 50 MB'],
  [/link phải là http\(s\), đang là ('[^']+')/g, 'the link must be http(s), got $1'],
  [/file ở link quá lớn \(giới hạn (\d+) MB\)/g, 'the linked file is too large (limit $1 MB)'],
  [/tải link quá lâu \(quá 30 giây\)/g, 'downloading the link took too long (over 30 seconds)'],
  [/tải link thất bại: /g, 'downloading the link failed: '],
  [/(\w+) phải là số giây dương hữu hạn/g, '$1 must be a positive finite number of seconds'],
  [/TB (\w+) phải là số dương hữu hạn \(giây\), đang là (.+?)(;|$)/g, 'TB $1 must be a positive finite number (seconds), got $2$3'],
  [/(\w+) phải là số dương hữu hạn, đang là (.+?)(;|$)/g, '$1 must be a positive finite number, got $2$3'],
  [/(\w+) phải là số dương hữu hạn/g, '$1 must be a positive finite number'],
  [/đè trục \(axis\) và các trường par\/ngân sách\/expected_files\/lesson_ref ở form thêm bộ chỉ áp cho import Terminal-Bench \(zip\) và SWE-bench \(JSON\); file này là bộ bài tự khai trục trong task nên khai báo trục ở form không áp được — bỏ các trường trục, hoặc khai trục ngay trong từng task/g, "the axis override and the par/budget/expected_files/lesson_ref fields on the add form only apply to Terminal-Bench (zip) and SWE-bench (JSON) imports; this file's tasks declare their own axis, so the form's axis declaration does not apply — clear the axis fields, or declare the axis inside each task"],
  [/repo_checkout (.+?) không phải thư mục/g, 'repo_checkout $1 is not a directory'],
  [/đã có bộ bench tên ('[^']+') \(id ('[^']+')\): đổi tên bộ bench rồi thêm lại/g, 'a bench named $1 already exists (id $2): rename the bench and add it again'],
  [/không có bộ bench ('[^']+')/g, 'no bench suite $1'],
  // --- khai báo trục lúc nhập ---
  [/trục '([^']+)' không hợp lệ \(8 trục: \[[^\]]*\]\)/g, (_m, a: string) => `invalid axis '${a}' (the 8 axes: ${AXES_EN_LIST})`],
  [/axis override ('[^']+') có mục rỗng \(dạng đúng: ([^)]*)\)/g, 'axis override $1 has an empty entry (expected form: $2)'],
  [/ hoặc /g, ' or '],
  [/axis override ('[^']+') thiếu category trước dấu '='/g, "axis override $1 is missing the category before '='"],
  [/axis override ('[^']+') thiếu repo\/instance trước dấu '='/g, "axis override $1 is missing the repo/instance before '='"],
  [/axis override khai category ('[^']+') hai lần/g, 'axis override declares category $1 twice'],
  [/axis override khai repo ('[^']+') hai lần/g, 'axis override declares repo $1 twice'],
  [/axis override khai instance ('[^']+') hai lần/g, 'axis override declares instance $1 twice'],
  [/axis override ('[^']+') khai hai trục toàn cục [^;]*/g, 'axis override $1 declares two global axes'],
  [/expected_files phải là danh sách không rỗng các đường dẫn chuỗi không rỗng, [^;]*/g, 'expected_files must be a non-empty list of non-empty path strings'],
  [/lesson_ref phải là chuỗi không rỗng, đang là (.+?)(;|$)/g, 'lesson_ref must be a non-empty string, got $1$2'],
  [/instance SWE-bench phải là mapping, đang là (\w+)/g, 'a SWE-bench instance must be a mapping, got $1'],
  [/timeouts phải là mapping không rỗng, mọi giá trị là số giây dương hữu hạn/g, 'timeouts must be a non-empty mapping; every value must be a positive finite number of seconds'],
  // --- importer TB/SWE: lý do bỏ qua + cảnh báo ---
  [/thiếu task\.yaml trong (.+?) \(không phải thư mục bài Terminal-Bench\)/g, 'missing task.yaml in $1 (not a Terminal-Bench task folder)'],
  [/task\.yaml lỗi cú pháp YAML: /g, 'task.yaml YAML syntax error: '],
  [/task\.yaml của Terminal-Bench phải là một mapping YAML/g, 'a Terminal-Bench task.yaml must be a YAML mapping'],
  [/thiếu instruction \(mô tả bài\) trong task\.yaml/g, 'missing instruction (the task description) in task.yaml'],
  [/parser_name ('[^']+') không nhập được: Kite chỉ chạy test ẩn bằng pytest, hỗ trợ (\[[^\]]*\])/g, 'parser_name $1 cannot be imported: Kite only runs hidden tests with pytest; supported: $2'],
  [/thiếu tests\/ \(test ẩn\) trong bài Terminal-Bench/g, 'missing tests/ (hidden tests) in the Terminal-Bench task'],
  [/thiếu Dockerfile: trạng thái bắt đầu của bài Terminal-Bench nằm trong image, không có Dockerfile thì không tái tạo được điểm bắt đầu/g, "missing Dockerfile: a Terminal-Bench task's starting state lives in its image, so without a Dockerfile the starting point cannot be recreated"],
  [/TB thiếu (\w+), dùng mặc định của Terminal-Bench \((\d+)s\)/g, 'TB is missing $1; using the Terminal-Bench default ($2s)'],
  [/TB thiếu difficulty, dùng 'unknown'/g, "TB is missing difficulty; using 'unknown'"],
  [/bài (\S+): trường TB (\w+) đang là (.+?) \(không hữu hạn\) nên không ghi vào provenance của task\.yaml/g, 'task $1: TB field $2 is $3 (not finite), so it is not written into task.yaml provenance'],
  [/bài (\S+): trường TB tags đang là (\w+) \(không phải danh sách hay chuỗi\) nên không dùng khi gán trục/g, 'task $1: the TB tags field has type $2 (not a list or string), so it is not used when assigning the axis'],
  [/(\w+) đang là (.+?) \(không phải số dương hữu hạn\)/g, '$1 is $2 (not a positive finite number)'],
  [/expert_time_estimate_min đang là (.+?) \(× 60 vượt quá số hữu hạn\)/g, 'expert_time_estimate_min is $1 (x60 exceeds finite numbers)'],
  [/par của bài TB hỏng \(([^)]*)\)/g, "the TB task's par is broken ($1)"],
  [/par của instance hỏng \(([^)]*)\)/g, "the instance's par is broken ($1)"],
  [/bài TB không có expert_time_estimate_min \(hay trường par\)/g, 'the TB task has no expert_time_estimate_min (or par field)'],
  [/instance SWE-bench không có par/g, 'the SWE-bench instance has no par'],
  [/ngân sách của bài TB hỏng \(([^)]*)\)/g, "the TB task's budget is broken ($1)"],
  [/ngân sách của instance hỏng \(([^)]*)\)/g, "the instance's budget is broken ($1)"],
  [/TB không có ngân sách/g, 'TB has no budget'],
  [/instance SWE-bench không có ngân sách/g, 'the SWE-bench instance has no budget'],
  [/trục đè 'Tốc độ' cho bài ('[^']+') cần par_seconds nhưng (.+?) và khi nhập cũng không cấp par_seconds; cấp par khi nhập \(--par-seconds\) hoặc chọn trục khác/g, "the Speed axis override for task $1 needs par_seconds, but $2 and no par_seconds was provided at import; provide par at import (--par-seconds) or choose another axis"],
  [/trục đè 'Tốc độ' cho bài ('[^']+') cần par_seconds nhưng (.+?) và khi nhập cũng không cấp par_seconds \(timeout là trần cứng, không dùng làm par\); cấp par khi nhập \(--par-seconds \/ par_seconds\) hoặc chọn trục khác/g, "the Speed axis override for task $1 needs par_seconds, but $2 and no par_seconds was provided at import (the timeout is a hard cap, not a par); provide par at import (--par-seconds / par_seconds) or choose another axis"],
  [/bài (\S+): ('[^']+') map sang trục Tốc độ nhưng (.+?) nên hạ về Coding; cấp par khi nhập để giữ Tốc độ/g, 'task $1: $2 maps to the Speed axis but $3, so it is downgraded to Coding; provide par at import to keep Speed'],
  [/trục 'Chi phí' cho bài ('[^']+') cần ngân sách \(cost_budget_gpu_minutes phút GPU hoặc cost_budget_usd USD\) nhưng (.+?) và khi nhập cũng không cấp; cấp ngân sách khi nhập \(--cost-budget-gpu-minutes \/ --cost-budget-usd\) hoặc chọn trục khác/g, "the Cost axis for task $1 needs a budget (cost_budget_gpu_minutes GPU minutes or cost_budget_usd USD), but $2 and none was provided at import; provide a budget at import (--cost-budget-gpu-minutes / --cost-budget-usd) or choose another axis"],
  [/trục 'Chi phí' cho bài ('[^']+') cần ngân sách \(cost_budget_gpu_minutes phút GPU hoặc cost_budget_usd USD\) nhưng (.+?) và khi nhập cũng không cấp; cấp ngân sách khi nhập \(--cost-budget-gpu-minutes \/ --cost-budget-usd\) hoặc chọn trục khác/g, "the Cost axis for task $1 needs a budget (cost_budget_gpu_minutes GPU minutes or cost_budget_usd USD), but $2 and none was provided at import; provide a budget at import (--cost-budget-gpu-minutes / --cost-budget-usd) or choose another axis"],
  [/trục ('[^']+') cho bài ('[^']+') cần expected_files nhưng Terminal-Bench không có trường này \(không suy từ tests\/solution\) và khi nhập cũng không cấp expected_files; cấp khi nhập \(--expected-files \/ expected_files\), hoặc nhập với trục mặc định rồi tự thêm axis \+ expected_files vào task\.yaml, hoặc chọn trục khác/g, 'the $1 axis for task $2 needs expected_files, but Terminal-Bench has no such field (it is not derived from tests/solution) and none was provided at import; provide it at import (--expected-files / expected_files), or import with the default axis and add axis + expected_files to task.yaml yourself, or choose another axis'],
  [/trục ('[^']+') cho bài ('[^']+') cần expected_files nhưng gold patch chỉ chạm file test nên không suy được file kỳ vọng, và khi nhập cũng không cấp expected_files; cấp khi nhập \(--expected-files \/ expected_files\), hoặc nhập với trục mặc định rồi tự thêm axis \+ expected_files vào task\.yaml, hoặc chọn trục khác/g, 'the $1 axis for task $2 needs expected_files, but the gold patch only touches test files so the expected files cannot be derived, and none was provided at import; provide it at import (--expected-files / expected_files), or import with the default axis and add axis + expected_files to task.yaml yourself, or choose another axis'],
  [/trục 'Trí nhớ' cho bài ('[^']+') cần lesson_ref nhưng bài TB không có bài học nào để tham chiếu và khi nhập cũng không cấp lesson_ref; cấp khi nhập \(--lesson-ref \/ lesson_ref\), hoặc nhập với trục mặc định rồi tự thêm axis \+ lesson_ref vào task\.yaml, hoặc chọn trục khác/g, "the Memory axis for task $1 needs lesson_ref, but the TB task has no lesson to reference and none was provided at import; provide it at import (--lesson-ref / lesson_ref), or import with the default axis and add axis + lesson_ref to task.yaml yourself, or choose another axis"],
  [/trục 'Trí nhớ' cho bài ('[^']+') cần lesson_ref nhưng instance SWE-bench không có bài học nào để tham chiếu và khi nhập cũng không cấp lesson_ref; cấp khi nhập \(--lesson-ref \/ lesson_ref\), hoặc nhập với trục mặc định rồi tự thêm axis \+ lesson_ref vào task\.yaml, hoặc chọn trục khác/g, "the Memory axis for task $1 needs lesson_ref, but the SWE-bench instance has no lesson to reference and none was provided at import; provide it at import (--lesson-ref / lesson_ref), or import with the default axis and add axis + lesson_ref to task.yaml yourself, or choose another axis"],
  [/bài (\S+): category ('[^']*') không có trong bảng map TB→trục nên dùng trục mặc định Coding \(khai trục đè khi nhập nếu muốn khác\)/g, 'task $1: category $2 is not in the TB-to-axis map, so the default axis Coding is used (declare an axis override at import to change it)'],
  [/patch chỉ chạm file test nên không có expected_files từ gold patch \(trục chính mặc định vẫn là Coding\)/g, 'the patch only touches test files, so there are no expected_files from the gold patch (the default primary axis stays Coding)'],
  [/patch \(gold\) rỗng: không biết bản sửa chạm file nào/g, 'the gold patch is empty: which files the fix touches is unknown'],
  [/environment trống: setup theo repo chưa tự động, tác giả bài phải thêm setup của repo/g, 'empty environment: repo setup is not automated yet; the task author must add the repo setup'],
  [/test_patch không chạm file nào \(không có test ẩn để nhập\)/g, 'test_patch touches no file (there are no hidden tests to import)'],
  [/test_patch chạm đường dẫn không an toàn ('[^']+') \(đường dẫn phải tương đối và nằm trong repo\)/g, 'test_patch touches an unsafe path $1 (paths must be relative and inside the repo)'],
  [/không tạo được worktree của (.+?) ở (\S+): /g, 'could not create a worktree of $1 at $2: '],
  [/không áp được test_patch lên checkout ở base_commit: /g, 'could not apply test_patch to the checkout at base_commit: '],
  // --- cổng chạy (run 409) + checkout + xóa ---
  [/bộ bench này chưa nhập được \(đang chờ repo_checkout để giải test_patch\); hoàn tất bằng checkout \(POST \/api\/bench\/sets\/\{id\}\/checkout\) rồi mới chạy được/g, 'this bench is not imported yet (waiting for a repo_checkout to resolve test_patch); complete the checkout (POST /api/bench/sets/{id}/checkout) before running'],
  [/bộ bench này có (\d+) bài không đạt chuẩn v2 nên chưa chạy được: /g, 'this bench has $1 task(s) that do not meet the v2 standard, so it cannot run yet: '],
  [/và (\d+) bài nữa/g, 'and $1 more task(s)'],
  [/\. Sửa task\.yaml \(khai trục chính `axis` và trường bắt buộc của trục\) rồi chạy lại/g, ". Fix task.yaml (declare the primary axis `axis` and the axis's required fields), then run again"],
  [/chưa chạy bench được: /g, 'cannot run the bench yet: '],
  [/không liệt kê được thư mục bài bench (.+?): /g, 'could not list the bench task folder $1: '],
  [/; kiểm tra quyền đọc thư mục bench rồi chạy lại/g, "; check the bench folder's read permissions, then run again"],
  [/có (\d+) thư mục bài bench hỏng \(còn files\/\/tests\/ nhưng thiếu task\.yaml\) nên chưa chạy được: /g, '$1 bench task folder(s) are broken (files//tests/ remain but task.yaml is missing), so the bench cannot run yet: '],
  [/và (\d+) thư mục nữa/g, 'and $1 more folder(s)'],
  [/\. Khôi phục task\.yaml \(khai trục chính `axis` theo chuẩn v2\) hoặc xóa thư mục bài hỏng rồi chạy lại/g, '. Restore task.yaml (declare the primary axis `axis` per the v2 standard) or delete the broken task folder, then run again'],
  [/bộ SWE-bench chưa có bài nào chạy được \(chưa nạp instance nào\): nhập instance SWE-bench kèm repo_checkout \(checkout của repo ở base_commit\) để nạp bài rồi chạy lại/g, 'the SWE-bench suite has no runnable task yet (no instance loaded): import SWE-bench instances with a repo_checkout (the repo checked out at base_commit) to load tasks, then run again'],
  [/bộ bench này chưa có bài nào chạy được \(chưa nạp task nào\) nên không chạy được/g, 'this bench has no runnable task yet (no task loaded), so it cannot run'],
  [/đang có task chạy \((.+)\): bench giữ GPU nên không đo cùng lúc được\. Chờ task xong hoặc hủy rồi đo tiếp/g, 'a task is running ($1): the bench holds the GPU, so it cannot measure at the same time. Wait for the task to finish or cancel it, then measure again'],
  [/không có tiêu đề/g, 'untitled'],
  [/đang có một lần đo chạy \(([^)]*)\): chờ nó xong rồi đo tiếp/g, 'a measurement is already running ($1): wait for it to finish, then measure again'],
  [/đang có một lần đo chạy: (.+?) \(từ ([^)]*)\); chờ nó xong rồi đo tiếp/g, 'a measurement is already running: $1 (since $2); wait for it to finish, then measure again'],
  [/không lấy được khóa bench \S+ \(một task có thể vừa được giao cho worker\); thử chạy lại sau ít giây/g, 'could not take the bench lock (a task may just have been assigned to a worker); try running again in a few seconds'],
  [/không rõ nhãn/g, 'unknown label'],
  [/ops chưa có bench_start nên chưa chạy bench được/g, 'ops has no bench_start yet, so the bench cannot run'],
  [/model không được gateway phục vụ: (.+?) \(gateway đang phục vụ: (.+?)\); chọn model trong danh sách, hoặc tạo\/bật worker phục vụ model đó trước/g, 'model not served by the gateway: $1 (the gateway serves: $2); choose a model from the list, or create/start a worker serving that model first'],
  [/không có model nào/g, 'no models'],
  [/chưa có worker nào phục vụ model để đo bench: tạo worker ở trang Worker và bật nó \(worker Kaggle: mở notebook rồi bấm Save Version\) rồi đo lại/g, 'no worker serves a model for bench measurement yet: create a worker on the Worker page and start it (Kaggle worker: open the notebook and press Save Version), then measure again'],
  [/không có worker '([^']+)' \(có: (.+?)\); chọn worker có thật hoặc bỏ ghim worker/g, "no worker '$1' (available: $2); choose a real worker or unpin the worker"],
  [/\(available: không có\)/g, '(available: none)'],
  [/không đọc được trạng thái gateway \((.+)\)/g, 'could not read the gateway status ($1)'],
  [/worker '([^']+)' chưa sẵn sàng phục vụ model (.+?): worker đang draining \(ngừng nhận việc mới\) — chờ worker sẵn sàng lại rồi đo lại/g, "worker '$1' is not ready to serve model $2: the worker is draining (not taking new work) — wait until it is ready again, then measure again"],
  [/worker '([^']+)' chưa sẵn sàng phục vụ model (.+?): worker chưa kết nối gateway hoặc chưa tải model — bật notebook Kaggle \(Save Version\) hoặc chạy `kite worker start ([^`]+)` rồi đo lại/g, "worker '$1' is not ready to serve model $2: the worker is not connected to the gateway or has not loaded the model — start the Kaggle notebook (Save Version) or run `kite worker start $3`, then measure again"],
  [/chưa có worker sẵn sàng cho model (.+?): worker đang draining \(ngừng nhận việc mới\): (.+?) — chờ worker sẵn sàng lại rồi đo lại/g, 'no worker is ready for model $1: workers are draining (not taking new work): $2 — wait until one is ready again, then measure again'],
  [/chưa có worker sẵn sàng cho model (.+?): chưa worker Kaggle nào đang kết nối gateway — bật notebook Kaggle \(Save Version\) hoặc chạy `kite worker start <worker>` rồi đo lại/g, 'no worker is ready for model $1: no Kaggle worker is connected to the gateway — start the Kaggle notebook (Save Version) or run `kite worker start <worker>`, then measure again'],
  [/chưa có worker sẵn sàng phục vụ model (.+?) \(worker đang sống: (.+?)\): bật worker phục vụ model này rồi đo lại/g, 'no worker is ready to serve model $1 (live workers: $2): start a worker serving this model, then measure again'],
  [/bộ bench này không ở trạng thái chờ checkout \(pending_checkout\) nên không hoàn tất bằng checkout được/g, 'this bench is not waiting for a checkout (pending_checkout), so it cannot be completed by checkout'],
  [/bộ chờ này không còn dữ liệu instance đã lưu \(bộ được tạo trước khi có lưu khai báo trục\); nhập lại file kèm repo_checkout để hoàn tất/g, 'this pending bench no longer has stored instance data (it was created before axis declarations were stored); re-import the file with a repo_checkout to complete it'],
  [/cần repo_checkout: đường dẫn checkout của repo ở base_commit để giải test_patch thành file test/g, 'repo_checkout is required: the repo checkout path at base_commit, to resolve test_patch into test files'],
  [/bộ có sẵn không xóa được: Kite \(nội bộ\), Terminal-Bench và SWE-bench là bộ gốc của Kite/g, "built-in suites cannot be deleted: Kite (internal), Terminal-Bench and SWE-bench are Kite's original suites"],
  [/bộ bench này đang chạy \(([^)]*)\): chờ lần đo xong rồi xóa/g, 'this bench is running ($1): wait for the measurement to finish, then delete it'],
  [/đang có một lần đo chạy \(([^)]*)\): lần đo thực thi mọi bài trên đĩa nên chờ nó xong rồi xóa bộ/g, 'a measurement is running ($1): it executes every task on disk, so wait for it to finish, then delete the suite'],
  [/đang xóa bộ bench ([^\s)]+)/g, 'deleting bench suite $1'],
  [/chưa xóa được bộ bench trên đĩa: (.+?); bộ vẫn còn nguyên, sửa lỗi đĩa rồi xóa lại/g, 'could not delete the bench on disk: $1; the suite is intact — fix the disk error and delete again'],
  // --- ghi chú lịch sử + stamp ---
  [/lần chạy chưa có dấu chấm điểm \(chưa chạy bài nào khai trục chính\)/g, 'this run has no scoring stamp yet (no task declaring a primary axis has run)'],
  [/stamp bị từ chối: /g, 'stamp rejected: '],
  [/stamp không đọc được: /g, 'the stamp could not be read: '],
  [/record stamp không phải mapping \((\w+)\)/g, 'the stamp record is not a mapping ($1)'],
  [/không rõ version của stamp \(criteria_version=(.+?)\); chỉ nhận 'v1'\/'v2' đúng chữ nên điểm của stamp này không được hiện và không vào official/g, "unknown stamp version (criteria_version=$1); only the exact spellings 'v1'/'v2' are accepted, so this stamp's scores are not shown and do not enter the official summary"],
  [/stamp (\S+) không đạt cổng điểm trục: /g, 'the $1 stamp failed the axis-score gate: '],
  [/stamp v2 không đạt cổng chống bịa: /g, 'the v2 stamp failed the anti-fabrication gate: '],
  [/overall của stamp (v\d) không phải điểm hợp lệ trong \[0, 100\]: /g, "the $1 stamp's overall is not a valid score in [0, 100]: "],
  [/bậc \(level\) của stamp v1 không hợp lệ: /g, "the v1 stamp's level is invalid: "],
  [/stamp v2 thiếu axes_counts: điểm trục v2 là tỉ lệ đạt nên không có số task chống lưng thì không hiện điểm và không vào official/g, 'the v2 stamp is missing axes_counts: v2 axis scores are pass rates, so without backing task counts no score is shown and nothing enters the official summary'],
  [/overall của stamp v2 \((.+?)\) không khớp overall tính lại từ axes_counts \((.+?)\)/g, "the v2 stamp's overall ($1) does not match the overall recomputed from axes_counts ($2)"],
  [/overall của stamp v2 \((.+?)\) lệch overall tính lại từ axes_counts \((.+?)\) quá 0,1 — ngoài sai số làm tròn float ở biên \.x5/g, "the v2 stamp's overall ($1) deviates from the overall recomputed from axes_counts ($2) by more than 0.1 — beyond float rounding at a .x5 boundary"],
  [/axes_status của stamp v2 không khớp axes_counts: /g, "the v2 stamp's axes_status does not match axes_counts: "],
  [/stamp v2 có overall nhưng thiếu level \(bậc Dreyfus\)/g, 'the v2 stamp has an overall but no level (Dreyfus level)'],
  [/bậc \(level\) của stamp v2 không khớp overall đã lưu: stamp ghi (.+?), overall đã lưu (.+?) là bậc (.+)/g, "the v2 stamp's level does not match the stored overall: the stamp says $1, the stored overall $2 is level $3"],
  [/overall tính lại chính xác từ axes_counts: ([\d.]+) \(stamp lưu ([\d.]+) do làm tròn float ở biên \.x5\)/g, 'overall recomputed exactly from axes_counts: $1 (the stamp stored $2 due to float rounding at a .x5 boundary)'],
  [/stamp v1 chưa có điểm tổng \(giữ nguyên số v1, không tính lại\)/g, 'the v1 stamp has no overall score (v1 numbers kept as-is, not recomputed)'],
  [/chưa trục nào đủ dữ liệu \(mỗi trục cần ít nhất 3 task có trục chính là trục đó\)/g, 'no axis has enough data yet (each axis needs at least 3 tasks whose primary axis it is)'],
  [/axes phải là mapping 8 trục, nhận được (\w+)/g, 'axes must be a mapping of the 8 axes, got $1'],
  [/lần chạy bench Kite thiếu trục: /g, 'the Kite bench run is missing axes: '],
  [/trục không thuộc 8 trục chuẩn: /g, 'axes outside the standard 8: '],
  [/điểm trục '([^']+)' phải là số hữu hạn hoặc None, nhận được (.+?)(;|$)/g, "axis score '$1' must be a finite number or None, got $2$3"],
  [/điểm trục '([^']+)' phải trong \[0, 100\], nhận được (.+?)(;|$)/g, "axis score '$1' must be within [0, 100], got $2$3"],
  [/axes_counts không hợp lệ: /g, 'axes_counts is invalid: '],
  [/điểm trục '([^']+)' \((.+?)\) không khớp axes_counts (.+?) \(tỉ lệ đạt (.+?)\)/g, "axis score '$1' ($2) does not match axes_counts $3 (pass rate $4)"],
  [/criteria_version phải là 'v1' hoặc 'v2' đúng chữ, nhận được (.+?)(;|$)/g, "criteria_version must be the exact spelling 'v1' or 'v2', got $1$2"],
  // --- lỗi FE tự sinh ở lớp API bench ---
  [/BE chưa cung cấp (\S+) (\S+) \((.+)\); router bench_api\.py chưa được mount vào app\.py/g, 'the back end does not provide $1 $2 ($3); the bench_api.py router is not mounted in app.py'],
  [/chạy riêng bộ /g, 'running suite '],
  [/thêm bench mới \(tải file \/ dán link\)/g, 'adding a new bench (file upload / link)'],
  [/BE trả về thiếu id\/task_count sau khi thêm bench\./g, 'the back end returned no id/task_count after adding the bench.'],
]

/** Dịch một chuỗi chữ do BE sinh ra sang ngôn ngữ trang (EN); VI giữ nguyên. */
export function localizeBenchBeText(text: string): string {
  if (!text || benchLang() === 'vi') return text
  let out = localizeValidationFragments(text)
  for (const [pattern, replacement] of BE_TEXT_FRAMES) {
    out = out.replace(pattern, replacement as string)
  }
  for (const [vi, en] of Object.entries(AXIS_EN_LABEL)) {
    if (vi !== en) {
      out = out.split(`'${vi}'`).join(`'${en}'`)
      out = out.split(`=${vi}`).join(`=${en}`)
    }
  }
  return out
}

/** Lỗi API bench → lỗi cùng trạng thái, thông điệp theo ngôn ngữ trang. */
function localizedBenchError(error: unknown): unknown {
  if (error instanceof ApiError) {
    return new ApiError(error.status, localizeBenchBeText(error.message), error.data)
  }
  if (error instanceof Error) return new Error(localizeBenchBeText(error.message))
  return error
}

/** Cỡ gốc đã công bố của 2 bộ ngoài (bench_api.DATASET_TOTALS, kiểm 29/11/2026:
// Terminal-Bench 2.0 = 89 task, SWE-bench Verified = 500 instance). BE trả
// số này ở `source_total` (kèm `source_name`) — hằng số này chỉ còn là dự
// phòng cho chế độ legacy (endpoint cũ không có source_total). Số task
// chạy được thật luôn lấy từ `task_count_loaded`, không bao giờ từ đây. */
export const DATASET_TOTALS: Record<string, number> = { [SET_TERMINAL_BENCH]: 89, [SET_SWE_BENCH]: 500 }

/** Tên bộ gốc của 2 bộ ngoài (bench_api.SOURCE_NAMES) — dự phòng legacy. */
export const SOURCE_NAMES: Record<string, string> = {
  [SET_TERMINAL_BENCH]: 'Terminal-Bench 2.0',
  [SET_SWE_BENCH]: 'SWE-bench Verified',
}

/** Một bộ bench trong "Danh sách bench" (GET /api/bench/sets). */
/** Khai báo trục chính đã lưu trên bộ (BE trả ở GET /api/bench/sets). */
export type AxisDeclaration = {
  axis?: string
  par_seconds?: number | null
  cost_budget_gpu_minutes?: number | null
  cost_budget_usd?: number | null
  expected_files?: string[]
  lesson_ref?: string | null
  agent_timeout?: number
  test_timeout?: number
}

export type BenchSet = {
  id: string
  name: string
  kind: 'kite' | 'external' | 'custom' | string
  /** Trường cũ, ngữ nghĩa theo loại bộ (đừng dùng làm số chính):
      Kite = số kịch bản (scenario_count); bộ ngoài có sẵn = số đã nạp;
      bộ tự thêm = tổng bài trong file lúc nhập (source_total). */
  task_count: number
  imported?: number
  /** Số task THẬT chạy được ngay — SỐ CHÍNH trang hiện cho người dùng.
      Kite = kịch bản nội bộ trong mã + bài v1 hợp lệ trên đĩa; bộ
      ngoài/tự thêm = bài đã nạp hợp lệ trên đĩa (bộ tự thêm đếm theo
      membership: bài bộ đã nạp, kể cả bài Terminal-Bench/SWE mang
      provenance — task đó đồng thời đếm ở bộ ngoài có sẵn, nên không
      cộng dồn task_count_loaded giữa các bộ). Bộ chưa nạp bài nào thì
      0, dù bộ gốc có 89/500 bài. */
  task_count_loaded?: number
  /** Alias cũ của task_count_loaded (BE vẫn trả; ưu tiên task_count_loaded). */
  runnable?: number
  /** Số bài của bộ đang không đạt chuẩn v2 trên đĩa (BE đếm đúng như cổng
      chạy): > 0 thì cổng chạy từ chối 409, trang khóa nút kèm lý do. */
  invalid_task_count?: number
  /** Tên bộ gốc: "Terminal-Bench 2.0" / "SWE-bench Verified" / tên file
      nguồn của bộ tự thêm; null khi không có bộ gốc (Kite nội bộ). */
  source_name?: string | null
  /** Cỡ danh nghĩa của bộ gốc: 89/500 cho bộ ngoài có sẵn; tổng bài
      trong file lúc nhập cho bộ tự thêm; null cho Kite. Chỉ để hiện
      "đã nạp X/Y" — không phải số task chạy được. */
  source_total?: number | null
  /** Số kịch bản agent trưởng nội bộ của bộ Kite (đếm từ mã, L01–L24). */
  scenario_count?: number
  /** Số bài v1 nội bộ của bộ Kite (task_count của Kite là số kịch bản). */
  v1_task_count?: number
  /** Alias cũ của source_total cho bộ ngoài có sẵn. */
  dataset_total?: number | null
  status?: string
  note?: string
  origin?: { type?: string; url?: string; filename?: string } | null
  format?: string
  task_ids?: string[]
  /** Khai báo trục lúc nhập đã lưu (bộ pending_checkout áp nguyên khi checkout). */
  axis_declaration?: AxisDeclaration
  /** Số instance SWE đang chờ checkout. */
  pending_count?: number
}

/** "70%" cho trục, "69,8%" cho điểm tổng (dấu phẩy thập phân vi-VN). */
export function formatPct(value: number, digits = 0): string {
  return `${value.toLocaleString('vi-VN', { minimumFractionDigits: digits, maximumFractionDigits: digits })}%`
}

/** % đúng/tổng nửa-lên chính xác từ số đếm nguyên (benchPercent.ts —
 * khớp bench_criteria phía BE; đường float cũ sai 0,1 ở biên .x5). */
export { percentFromCounts }

/** Một bậc Dreyfus trong bảng BE trả về (GET /api/bench/levels). */
export type BenchLevelInfo = {
  level: number
  nameVi: string
  nameEn: string
  range: [number, number]
}

/** Bảng bậc + ngưỡng task tối thiểu mỗi trục, từ GET /api/bench/levels. */
export type BenchLevelsData = {
  levels: BenchLevelInfo[]
  minTasksPerAxis: number | null
}

/**
 * Tra bậc từ điểm tổng bằng khoảng của bảng BE (biên thuộc bậc cao hơn,
 * 100 thuộc bậc cao nhất — như level_for của bench_criteria). Chỉ dùng
 * khi dòng chạy thiếu tem `level` của BE; không có bảng BE thì null.
 */
export function levelFromTable(
  overall: number | null | undefined,
  levels: BenchLevelInfo[] | null | undefined,
): number | null {
  if (overall == null || Number.isNaN(overall) || overall < 0 || overall > 100 || !levels?.length) return null
  const sorted = [...levels].sort((a, b) => a.level - b.level)
  for (const lv of sorted) {
    const [lo, hi] = lv.range
    if (overall >= lo && (overall < hi || (lv === sorted[sorted.length - 1] && overall <= hi))) return lv.level
  }
  return null
}

/** Trạng thái dữ liệu của một trục trong lần chạy (chuẩn v2). */
export type AxisStatus = 'ok' | 'insufficient' | 'no_tasks'

/** Số task đạt/tổng của một trục (axes_counts của BE). */
export type AxisCounts = { passed: number; total: number }

function parseAxesCounts(raw: unknown): Record<string, AxisCounts> | null {
  if (!raw || typeof raw !== 'object') return null
  const out: Record<string, AxisCounts> = {}
  for (const axis of AXES) {
    const c = (raw as Record<string, unknown>)[axis] as Record<string, unknown> | undefined
    if (c && typeof c.passed === 'number' && typeof c.total === 'number') {
      out[axis] = { passed: c.passed, total: c.total }
    }
  }
  return Object.keys(out).length ? out : null
}

function parseAxesStatus(
  raw: unknown,
  axes: Record<string, number | null>,
): Record<string, AxisStatus> {
  const src = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {}
  const out: Record<string, AxisStatus> = {}
  for (const axis of AXES) {
    const st = src[axis]
    // BE không trả trạng thái (dòng cũ): trục không có điểm = chưa đủ dữ liệu.
    out[axis] =
      st === 'ok' || st === 'insufficient' || st === 'no_tasks' ? st : axes[axis] == null ? 'insufficient' : 'ok'
  }
  return out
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
  return new Error(
    localizeBenchBeText(`BE chưa cung cấp ${method} ${path} (${why}); router bench_api.py chưa được mount vào app.py`),
  )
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
  | {
      kind: 'kite'
      /** Điểm tổng của BE (trung bình trục có dữ liệu); null khi chưa trục nào đủ dữ liệu. */
      overall: number | null
      /** Bậc Dreyfus của BE (tem level, hoặc tra từ bảng /levels khi dòng thiếu tem); null khi không xác định được từ BE. */
      level: number | null
      /** Tên bậc trong tem BE của chính lần chạy (dự phòng khi bảng /levels không tải được). */
      levelNameVi: string | null
      levelNameEn: string | null
      axes: Record<string, number | null>
      /** Trạng thái từng trục: trục insufficient/no_tasks hiện "Chưa đủ dữ liệu", không hiện điểm. */
      axesStatus: Record<string, AxisStatus>
      /** Số task đạt/tổng từng trục (để hiện "2/3 task"); null khi BE không trả. */
      axesCounts: Record<string, AxisCounts> | null
      /** Số trục có dữ liệu trong điểm tổng (overall_axes của BE). */
      overallAxes: number
      /** Đúng/tổng task của lần chạy (để hiện "Kết quả: 17/24 task đúng · đạt 70,8%"); null khi BE không trả. */
      passed: number | null
      total: number | null
      pct: number | null
    }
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
  axes_counts?: Record<string, AxisCounts> | null
  axes_status?: Record<string, string> | null
  overall?: number | null
  overall_axes?: number | null
  level?: BenchLevel | null
  note?: string
}

/** Bậc của một lần chạy từ BE: tem `level` trước, thiếu tem mới tra bảng /levels. */
function beLevel(
  stamp: BenchLevel | null | undefined,
  overall: number | null,
  levels: BenchLevelInfo[] | null | undefined,
): { level: number | null; nameVi: string | null; nameEn: string | null } {
  const stamped = typeof stamp?.level === 'number' && stamp.level >= 1 && stamp.level <= 5 ? stamp.level : null
  return {
    level: stamped ?? levelFromTable(overall, levels),
    nameVi: typeof stamp?.name_vi === 'string' && stamp.name_vi ? stamp.name_vi : null,
    nameEn: typeof stamp?.name_en === 'string' && stamp.name_en ? stamp.name_en : null,
  }
}

/** Chuẩn hoá dòng GET /api/bench/runs (mới nhất trước). */
export function deriveRunEntries(rows: NewRunRow[], levels?: BenchLevelInfo[] | null): BenchHistoryEntry[] {
  const entries = rows.map((row, i) => {
    const kind = row.kind === 'external' ? 'external' : 'kite'
    const passed = typeof row.passed === 'number' ? row.passed : null
    const total = typeof row.total === 'number' ? row.total : null
    const pct = typeof row.percent === 'number' ? row.percent : passed != null && total != null ? percentFromCounts(passed, total) : null
    let result: HistoryResult
    if (kind === 'external') {
      // Dòng bộ ngoài: chỉ % đạt + đúng/tổng task. Không 8 trục, không cấp độ.
      result = passed != null && total != null ? { kind: 'external', passed, total, pct } : { kind: 'none' }
    } else if (typeof row.overall === 'number' || row.axes) {
      // Dòng Kite v2: overall có thể null khi chưa trục nào đủ dữ liệu —
      // vẫn hiện các trục kèm trạng thái của chúng, không bịa điểm tổng.
      const overall = typeof row.overall === 'number' ? row.overall : null
      const axes = row.axes ?? {}
      const { level, nameVi, nameEn } = beLevel(row.level, overall, levels)
      result = {
        kind: 'kite',
        overall,
        level,
        levelNameVi: nameVi,
        levelNameEn: nameEn,
        axes,
        axesStatus: parseAxesStatus(row.axes_status, axes),
        axesCounts: parseAxesCounts(row.axes_counts),
        overallAxes:
          typeof row.overall_axes === 'number'
            ? row.overall_axes
            : AXES.filter((axis) => axes[axis] != null).length,
        passed,
        total,
        pct,
      }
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
      note: typeof row.note === 'string' ? localizeBenchBeText(row.note) : '',
    }
  })
  return entries.reverse()
}

/**
 * Chuẩn hoá dòng GET /api/bench/history cũ (chế độ dự phòng khi router mới
 * chưa mount). Phân loại — và KHÔNG bịa:
 * - Dòng có điểm trục = lần chạy RIÊNG của Kite: điểm tổng % + bậc của BE.
 * - Dòng cũ (chỉ có code "x/y", chưa có criteria): % code, không bậc.
 * Điểm tổng lấy nguyên từ tem của lần chạy, KHÔNG tính lại từ các trục:
 * stamp v1 giữ nguyên theo luật chuẩn (lần đầu v1 có overall null vì Chi
 * phí chưa có baseline — hiện không có tổng, không sinh tổng v2 từ 7 trục
 * còn lại); stamp có overall thì hiện đúng số đã đóng dấu.
 */
export function deriveLegacyEntries(rows: BenchRunRow[], levels?: BenchLevelInfo[] | null): BenchHistoryEntry[] {
  const entries = rows.map((row, i) => {
    const systemConfig = (row.system_config ?? null) as Record<string, unknown> | null
    const worker =
      typeof row.worker === 'string' && row.worker
        ? row.worker
        : typeof systemConfig?.worker === 'string' && systemConfig.worker
          ? systemConfig.worker
          : null
    const axes = (row.axes ?? null) as Record<string, number | null> | null
    const overall = typeof row.overall === 'number' ? row.overall : null
    const code = parsePassTotal(row.code)
    let result: HistoryResult
    if (axes && AXES.some((axis) => axes[axis] != null)) {
      const { level, nameVi, nameEn } = beLevel(row.level, overall, levels)
      result = {
        kind: 'kite',
        overall,
        level,
        levelNameVi: nameVi,
        levelNameEn: nameEn,
        axes,
        axesStatus: parseAxesStatus((row as Record<string, unknown>).axes_status, axes),
        axesCounts: parseAxesCounts((row as Record<string, unknown>).axes_counts),
        overallAxes:
          typeof (row as Record<string, unknown>).overall_axes === 'number'
            ? ((row as Record<string, unknown>).overall_axes as number)
            : AXES.filter((axis) => axes[axis] != null).length,
        passed: code?.passed ?? null,
        total: code?.total ?? null,
        pct: code ? percentFromCounts(code.passed, code.total) : null,
      }
    } else {
      result = code ? { kind: 'legacy', ...code, pct: percentFromCounts(code.passed, code.total) } : { kind: 'none' }
    }
    return {
      key: `${String(row.folder ?? '')}::${String(row.model ?? '')}::${i}`,
      setId: SET_KITE,
      setName: SET_NAME_VI[SET_KITE],
      started: row.started ?? null,
      model: typeof row.model === 'string' ? row.model : '—',
      worker,
      result,
      // Lý do thật của BE cho dòng này (vd stamp bị cổng từ chối):
      // note nguyên văn, thiếu note thì dựng từ stamp_error — chế độ
      // dự phòng cũng phải hiện vì sao dòng không có điểm trục.
      note: localizeBenchBeText(
        typeof (row as Record<string, unknown>).note === 'string' &&
          (row as Record<string, unknown>).note
          ? ((row as Record<string, unknown>).note as string)
          : typeof (row as Record<string, unknown>).stamp_error === 'string' &&
              (row as Record<string, unknown>).stamp_error
            ? `stamp bị từ chối: ${(row as Record<string, unknown>).stamp_error as string}`
            : '',
      ),
    }
  })
  return entries.reverse()
}

/**
 * Gom task cũ (GET /api/bench/tasks) thành 3 bộ — chỉ dùng ở chế độ dự phòng.
 * task_count_loaded chỉ đếm task `ok` (task lỗi không chạy được). Giới hạn
 * của endpoint cũ: nó chỉ liệt kê thư mục v1 trên đĩa, KHÔNG lộ 24 kịch bản
 * nội bộ của Kite — nên loaded của Kite ở chế độ legacy chỉ là số bài v1,
 * thiếu phần kịch bản (scenario_count để trống vì FE không biết số thật;
 * không bịa 24 vào đây). Router mới đã mount thì đường này không chạy.
 */
export function deriveLegacySets(tasks: BenchTaskRow[]): BenchSet[] {
  const loadedOf = (source: string) => tasks.filter((t) => t.source === source && t.ok).length
  const kiteLoaded = loadedOf('kite')
  const tbLoaded = loadedOf('terminal-bench')
  const sweLoaded = loadedOf('swe-bench')
  return [
    { id: SET_KITE, name: SET_NAME_VI[SET_KITE], kind: 'kite', task_count: kiteLoaded, imported: kiteLoaded, task_count_loaded: kiteLoaded, runnable: kiteLoaded, v1_task_count: kiteLoaded, source_name: null, source_total: null, dataset_total: null, status: 'ready' },
    { id: SET_TERMINAL_BENCH, name: SET_NAME_VI[SET_TERMINAL_BENCH], kind: 'external', task_count: tbLoaded, imported: tbLoaded, task_count_loaded: tbLoaded, runnable: tbLoaded, source_name: SOURCE_NAMES[SET_TERMINAL_BENCH], source_total: DATASET_TOTALS[SET_TERMINAL_BENCH], dataset_total: DATASET_TOTALS[SET_TERMINAL_BENCH], status: 'ready' },
    { id: SET_SWE_BENCH, name: SET_NAME_VI[SET_SWE_BENCH], kind: 'external', task_count: sweLoaded, imported: sweLoaded, task_count_loaded: sweLoaded, runnable: sweLoaded, source_name: SOURCE_NAMES[SET_SWE_BENCH], source_total: DATASET_TOTALS[SET_SWE_BENCH], dataset_total: DATASET_TOTALS[SET_SWE_BENCH], status: 'ready' },
  ]
}

export type BenchPageData = {
  /** 'new' = router bench_api.py đã mount; 'legacy' = rơi về endpoint cũ Gói 7. */
  mode: 'new' | 'legacy'
  sets: BenchSet[]
  /** Thư mục bài hỏng trên đĩa (còn files/tests mà thiếu task.yaml): cổng
      chạy toàn cục từ chối mọi lần đo khi còn thư mục này. */
  brokenTaskDirs: string[]
  entries: BenchHistoryEntry[]
  /** Bảng bậc Dreyfus của BE (GET /api/bench/levels); null khi không tải được. */
  levels: BenchLevelsData | null
}

/**
 * Bảng bậc Dreyfus từ BE — nguồn duy nhất cho tên bậc + khoảng điểm +
 * ngưỡng task tối thiểu mỗi trục. Không tải được (router cũ chưa có
 * endpoint, lỗi mạng) thì null: trang vẫn hiện bậc từ tem của từng lần
 * chạy, chỉ mất bảng tên dự phòng — không bịa mốc thay thế.
 */
export async function loadBenchLevels(): Promise<BenchLevelsData | null> {
  try {
    // Hình dạng thật của BE (bench_store.dreyfus_levels): mỗi bậc là
    // { number, name_vi, name_en, low, high } — khác tem level của một
    // lần chạy ({ level, range }). Nhận cả hai dạng để không gãy khi BE
    // đổi hình dạng.
    const data = await get<{
      levels?: {
        number?: number
        level?: number
        name_vi?: string
        name_en?: string
        low?: number
        high?: number
        range?: [number, number]
      }[]
      min_tasks_per_axis?: number
    }>('/api/bench/levels')
    const levels = (data.levels ?? [])
      .map((lv) => {
        const level = typeof lv.number === 'number' ? lv.number : lv.level
        const lo = typeof lv.low === 'number' ? lv.low : lv.range?.[0]
        const hi = typeof lv.high === 'number' ? lv.high : lv.range?.[1]
        if (typeof level !== 'number' || typeof lo !== 'number' || typeof hi !== 'number') return null
        return {
          level,
          nameVi: lv.name_vi ?? '',
          nameEn: lv.name_en ?? '',
          range: [lo, hi] as [number, number],
        }
      })
      .filter((lv): lv is BenchLevelInfo => lv !== null)
      .sort((a, b) => a.level - b.level)
    if (!levels.length) return null
    return {
      levels,
      minTasksPerAxis: typeof data.min_tasks_per_axis === 'number' ? data.min_tasks_per_axis : null,
    }
  } catch {
    return null
  }
}

/**
 * Tải riêng "Danh sách bench" (C5): chỉ GET /api/bench/sets (chế độ dự
 * phòng: GET /api/bench/tasks rồi gom thành 3 bộ). Nút "Tải lại" của thẻ
 * danh sách gọi đúng hàm này — không chạm tới lịch sử chạy.
 */
export async function loadBenchSets(): Promise<{
  mode: 'new' | 'legacy'
  sets: BenchSet[]
  brokenTaskDirs: string[]
}> {
  try {
    const data = await get<{ sets: BenchSet[]; broken_task_dirs?: string[] }>('/api/bench/sets')
    // Thiếu trường sets là dữ liệu sai định dạng, không phải "chưa có
    // bộ bench nào" (Pha 3 Việc 4).
    requireArrayField(data, 'sets')
    return { mode: 'new', sets: data.sets, brokenTaskDirs: data.broken_task_dirs ?? [] }
  } catch (error) {
    if (!isEndpointMissing(error)) throw localizedBenchError(error)
    try {
      const { tasks } = await get<BenchTasks>('/api/bench/tasks')
      return { mode: 'legacy', sets: deriveLegacySets(tasks), brokenTaskDirs: [] }
    } catch (legacyError) {
      throw localizedBenchError(legacyError)
    }
  }
}

/**
 * Tải riêng "Lịch sử chạy bench" (E3): chỉ GET /api/bench/runs (chế độ
 * dự phòng: GET /api/bench/history). Nút "Tải lại" của thẻ lịch sử gọi
 * đúng hàm này — không chạm tới danh sách bench.
 */
export async function loadBenchRuns(): Promise<{
  mode: 'new' | 'legacy'
  entries: BenchHistoryEntry[]
  levels: BenchLevelsData | null
}> {
  const levels = await loadBenchLevels()
  try {
    const data = await get<{ runs: NewRunRow[] }>('/api/bench/runs')
    requireArrayField(data, 'runs')
    return { mode: 'new', entries: deriveRunEntries(data.runs, levels?.levels), levels }
  } catch (error) {
    if (!isEndpointMissing(error)) throw localizedBenchError(error)
    try {
      const history = await get<{ runs: BenchRunRow[] }>('/api/bench/history')
      return { mode: 'legacy', entries: deriveLegacyEntries(history.runs ?? [], levels?.levels), levels }
    } catch (legacyError) {
      throw localizedBenchError(legacyError)
    }
  }
}

/**
 * Tải toàn bộ dữ liệu trang: thử router mới trước, 404/405 thì rơi về
 * endpoint cũ. Cả hai đường đều không bịa số liệu.
 */
export async function loadBenchPage(): Promise<BenchPageData> {
  const [setsRes, runsRes] = await Promise.all([loadBenchSets(), loadBenchRuns()])
  return {
    mode: setsRes.mode === 'new' && runsRes.mode === 'new' ? 'new' : 'legacy',
    sets: setsRes.sets,
    brokenTaskDirs: setsRes.brokenTaskDirs,
    entries: runsRes.entries,
    levels: runsRes.levels,
  }
}

/** Một task trong danh sách task của một bộ bench (GET /api/bench/sets/{id}). */
export type BenchSetTask = {
  id: string
  kind: string | null
  /** Mục tiêu của task (BE trả ở entry.tasks); null khi BE không trả (vd bài skipped lúc nhập). */
  goal: string | null
  /** Trục chính của task (chuẩn v2); null khi task chưa khai/không hợp lệ. */
  axis: string | null
  /** Danh sách trục task cũ đã khai khi di trú từ v1 nhiều trục; [] khi không di trú. */
  migratedFromAxes: string[]
  ok: boolean
  /** Lý do task chưa hợp lệ (lỗi validate của BE, "field: message"); null khi task hợp lệ. */
  errorText: string | null
}

type BenchSetTaskRow = {
  id?: string
  kind?: string | null
  goal?: string | null
  axis?: string | null
  axes?: string[]
  migrated_from_axes?: string[]
  ok?: boolean
  errors?: { field?: string; code?: string; message?: string }[]
}

function setTaskFrom(row: BenchSetTaskRow): BenchSetTask {
  const declared = Array.isArray(row.axes) ? row.axes : []
  const migrated = Array.isArray(row.migrated_from_axes) ? row.migrated_from_axes : []
  const ok = row.ok !== false
  // Task chưa hợp lệ (task.yaml hỏng) vẫn nằm trong danh sách của BE kèm
  // lỗi validate — giữ nguyên lý do để trang hiện rõ task đó không chạy
  // được, thay vì hiện như một task thường (số task chạy được của thẻ
  // không đếm các task này).
  const errorText = ok
    ? null
    : (Array.isArray(row.errors) ? row.errors : [])
        .map((e) => localizeBenchError(e))
        .filter(Boolean)
        .join('; ') || null
  return {
    id: typeof row.id === 'string' ? row.id : '—',
    kind: typeof row.kind === 'string' ? row.kind : null,
    goal: typeof row.goal === 'string' && row.goal.trim() ? row.goal.trim() : null,
    // Đường cũ chỉ trả axes: trục chính là phần tử đầu (luật di trú v2 của BE).
    axis: typeof row.axis === 'string' && row.axis ? row.axis : (declared[0] ?? null),
    migratedFromAxes: migrated.length ? migrated : declared.length > 1 ? declared : [],
    ok,
    errorText,
  }
}

/**
 * Danh sách task của một bộ bench kèm trục chính từng task.
 * - Router mới: GET /api/bench/sets/{id} -> entry.tasks (axis +
 *   migrated_from_axes do BE trả).
 * - Chế độ dự phòng: GET /api/bench/tasks rồi lọc theo nguồn của bộ.
 */
export async function loadBenchSetTasks(setId: string, mode: 'new' | 'legacy'): Promise<BenchSetTask[]> {
  try {
    return await loadBenchSetTasksInner(setId, mode)
  } catch (error) {
    throw localizedBenchError(error)
  }
}

async function loadBenchSetTasksInner(setId: string, mode: 'new' | 'legacy'): Promise<BenchSetTask[]> {
  if (mode === 'new') {
    const entry = await get<{
      tasks?: BenchSetTaskRow[]
      skipped?: { task_id?: string; reason?: string }[]
    }>(`/api/bench/sets/${encodeURIComponent(setId)}`)
    const tasks = (entry.tasks ?? []).map(setTaskFrom)
    // Bài bị importer bỏ qua lúc nhập không có thư mục trên đĩa nên không
    // nằm trong entry.tasks; BE vẫn trả chúng ở entry.skipped kèm lý do.
    // Gộp vào danh sách như task chưa hợp lệ (chip + lý do, cùng cách hiện
    // bài hỏng trên đĩa) — nếu không, thẻ ghi "1 task chạy được (trong
    // file nhập 2 task)" mà bài hỏng biến mất không dấu vết sau khi tải
    // lại trang (báo cáo nhập chỉ hiện ngay sau khi thêm bằng giao diện).
    const seen = new Set(tasks.map((t) => t.id))
    for (const row of entry.skipped ?? []) {
      const id = typeof row.task_id === 'string' && row.task_id ? row.task_id : null
      if (!id || seen.has(id)) continue
      seen.add(id)
      tasks.push({
        id,
        kind: null,
        goal: null,
        axis: null,
        migratedFromAxes: [],
        ok: false,
        errorText: typeof row.reason === 'string' && row.reason ? localizeBenchBeText(row.reason) : null,
      })
    }
    return tasks
  }
  const { tasks } = await get<BenchTasks>('/api/bench/tasks')
  const source = setId === SET_KITE ? 'kite' : setId
  return tasks.filter((t) => t.source === source).map((t) => setTaskFrom(t))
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
  try {
    return await runBenchSetInner(set, kaggleWorker, mode)
  } catch (error) {
    throw localizedBenchError(error)
  }
}

async function runBenchSetInner(set: BenchSet, kaggleWorker: WorkerRow, mode: 'new' | 'legacy'): Promise<{ label: string }> {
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

/** Khóa ghi chú của dòng "Tự nhận" (chuỗi VI/EN nằm ở STR của trang). */
export type InferredNoteKey =
  | 'inferNoteSwe'
  | 'inferNoteJsonList'
  | 'inferNoteJsonUncountable'
  | 'inferNoteJsonUnreadable'
  | 'inferNoteZip'
  | 'inferNoteMd'
  | 'inferNoteUnknownFormat'

/** Kết quả suy ra từ file người dùng tải lên (chưa qua BE — chỉ để hiển thị). */
export type InferredSuite = {
  name: string
  kind: 'kite' | 'terminal-bench' | 'swe-bench' | 'unknown'
  /** null = chưa đếm được từ file (vd .zip, .md); BE đếm sau khi tải lên. */
  taskCount: number | null
  note: InferredNoteKey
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
          note: looksSwe ? 'inferNoteSwe' : 'inferNoteJsonList',
        }
      }
      return { name, kind: 'unknown', taskCount: null, note: 'inferNoteJsonUncountable' }
    } catch {
      return { name, kind: 'unknown', taskCount: null, note: 'inferNoteJsonUnreadable' }
    }
  }
  if (ext === 'zip') {
    return { name, kind: 'unknown', taskCount: null, note: 'inferNoteZip' }
  }
  if (ext === 'md') {
    return { name, kind: 'unknown', taskCount: null, note: 'inferNoteMd' }
  }
  return { name, kind: 'unknown', taskCount: null, note: 'inferNoteUnknownFormat' }
}

/** Một dòng báo cáo nhập từng bài: trục chính đã gán + cách quyết định. */
export type ImportReportRow = {
  taskId: string
  axis: string | null
  /** default | category_map | tag_map | downgraded_no_par | override* | task_yaml */
  axisSource: string | null
  warnings: string[]
}

export type AddedSet = {
  id: string
  name: string
  kind: string
  /** Tổng bài trong file lúc nhập (= source_total) — không phải số đã nạp. */
  task_count: number
  /** Số bài đã nạp chạy được ngay sau khi thêm/checkout (pending = 0).
      Thông báo "đã thêm" phải dùng số này làm số chính. */
  task_count_loaded: number
  /** Tổng bài trong file nguồn (gồm bài bị bỏ qua/chờ checkout). */
  source_total: number
  /** Tên file/link nguồn; null khi BE không trả. */
  source_name: string | null
  status: string
  note: string
  /** Số instance SWE đang chờ checkout (0 khi bộ đã nhập xong). */
  pending_count: number
  /** Cảnh báo cấp bộ khi nhập (bài dùng trục mặc định, bài hạ cấp thiếu par…). */
  warnings: string[]
  /** Quyết định trục từng bài đã nhập. */
  importReport: ImportReportRow[]
  /** Bài bị bỏ qua kèm lý do. */
  skipped: { taskId: string; reason: string }[]
}

function strList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((v): v is string => typeof v === 'string') : []
}

function addedSetFrom(data: unknown, fallbackName: string): AddedSet {
  const d = (data ?? {}) as Record<string, unknown>
  if (typeof d.id !== 'string' || typeof d.task_count !== 'number') {
    throw new Error(localizeBenchBeText('BE trả về thiếu id/task_count sau khi thêm bench.'))
  }
  const importReport: ImportReportRow[] = (Array.isArray(d.import_report) ? d.import_report : [])
    .filter((row): row is Record<string, unknown> => !!row && typeof row === 'object')
    .map((row) => ({
      taskId: typeof row.task_id === 'string' ? row.task_id : '',
      axis: typeof row.axis === 'string' && row.axis ? row.axis : null,
      axisSource: typeof row.axis_source === 'string' && row.axis_source ? row.axis_source : null,
      warnings: strList(row.warnings).map((w) => localizeBenchBeText(w)),
    }))
  const skipped = (Array.isArray(d.skipped) ? d.skipped : [])
    .filter((row): row is Record<string, unknown> => !!row && typeof row === 'object')
    .map((row) => ({
      taskId: typeof row.task_id === 'string' ? row.task_id : '',
      reason: typeof row.reason === 'string' ? localizeBenchBeText(row.reason) : '',
    }))
  return {
    id: d.id,
    name: typeof d.name === 'string' && d.name ? d.name : fallbackName,
    kind: typeof d.kind === 'string' ? d.kind : 'custom',
    task_count: d.task_count,
    // BE cũ chưa có task_count_loaded thì suy từ imported (số đã nạp
    // thật), không bao giờ lấy task_count (tổng trong file) làm số nạp.
    task_count_loaded:
      typeof d.task_count_loaded === 'number'
        ? d.task_count_loaded
        : typeof d.imported === 'number'
          ? d.imported
          : d.task_count,
    source_total: typeof d.source_total === 'number' ? d.source_total : d.task_count,
    source_name: typeof d.source_name === 'string' && d.source_name ? d.source_name : null,
    status: typeof d.status === 'string' ? d.status : 'ready',
    note: typeof d.note === 'string' ? localizeBenchBeText(d.note) : '',
    pending_count: typeof d.pending_count === 'number' ? d.pending_count : 0,
    warnings: strList(d.warnings).map((w) => localizeBenchBeText(w)),
    importReport,
    skipped,
  }
}

/**
 * Khai báo trục chính lúc nhập (chuẩn v2, trước khi bài chạy): `axis`
 * rỗng = theo bảng map/mặc định của importer; có trục thì các trường
 * bắt buộc theo trục đi kèm (Tốc độ: parSeconds; Chi phí: một trong hai
 * ngân sách; Phân tích/Đúng việc: expectedFiles; Trí nhớ: lessonRef).
 */
export type BenchImportAxisInput = {
  axis?: string
  parSeconds?: number | null
  costBudgetGpuMinutes?: number | null
  costBudgetUsd?: number | null
  expectedFiles?: string
  lessonRef?: string
}

/**
 * Thêm bench mới — POST /api/bench/sets (multipart, đúng 1 trong 2 cách):
 * (1) tải file từ máy: FormData { file, name }; (2) dán link ngoài:
 * FormData { link, name } — BE tự tải về (tối đa 50 MB, timeout 30s).
 * Khai báo trục (nếu có) gửi kèm các trường axis/par_seconds/… của BE.
 * 201 khi xong; lỗi 400/409 của BE (file/link không ra task nào, link
 * tải không được, trùng tên...) hiện theo ngôn ngữ trang (EN dịch qua
 * localizeBenchBeText, VI nguyên văn BE).
 */
export async function createBenchSet(
  input: ({ name: string; file: File } | { name: string; link: string }) & BenchImportAxisInput,
): Promise<AddedSet> {
  const csrf = useKite.getState().me?.csrf ?? ''
  const form = new FormData()
  if ('file' in input) {
    form.append('file', input.file)
  } else {
    form.append('link', input.link)
  }
  form.append('name', input.name)
  if (input.axis) form.append('axis', input.axis)
  if (input.parSeconds != null) form.append('par_seconds', String(input.parSeconds))
  if (input.costBudgetGpuMinutes != null) form.append('cost_budget_gpu_minutes', String(input.costBudgetGpuMinutes))
  if (input.costBudgetUsd != null) form.append('cost_budget_usd', String(input.costBudgetUsd))
  if (input.expectedFiles?.trim()) form.append('expected_files', input.expectedFiles.trim())
  if (input.lessonRef?.trim()) form.append('lesson_ref', input.lessonRef.trim())
  let res: Response
  try {
    res = await fetch('/api/bench/sets', {
      method: 'POST',
      headers: { 'X-CSRF-Token': csrf },
      body: form,
      credentials: 'same-origin',
    })
  } catch (error) {
    throw new Error(
      benchLang() === 'en'
        ? `Could not send: ${error instanceof Error ? error.message : String(error)}`
        : `Không gửi được: ${error instanceof Error ? error.message : String(error)}`,
    )
  }
  if (res.status === 404 || res.status === 405) {
    throw endpointMissingError('POST', '/api/bench/sets', 'thêm bench mới (tải file / dán link)')
  }
  if (res.status === 401) {
    throw new Error(
      benchLang() === 'en'
        ? 'Your session has expired — sign in again and retry.'
        : 'Hết phiên đăng nhập, đăng nhập lại rồi thử tiếp.',
    )
  }
  const data: unknown = await res.json().catch(() => null)
  if (!res.ok) {
    const msg = (data as Record<string, unknown> | null)?.detail ?? (data as Record<string, unknown> | null)?.error
    throw new Error(
      typeof msg === 'string'
        ? localizeBenchBeText(msg)
        : benchLang() === 'en'
          ? `Adding the bench failed (HTTP ${res.status})`
          : `Thêm bench thất bại (HTTP ${res.status})`,
    )
  }
  return addedSetFrom(data, 'file' in input ? fileBaseName(input.file.name) : input.name)
}

/**
 * Hoàn tất bộ SWE đang chờ checkout — POST /api/bench/sets/{id}/checkout.
 * Chỉ gửi đường dẫn checkout: BE áp nguyên khai báo trục + instance đã
 * lưu lúc nhập, không khai lại gì. Lỗi (checkout sai, không nhập được
 * bài nào) ném lý do của BE theo ngôn ngữ trang và bộ giữ nguyên pending.
 */
export async function checkoutBenchSet(setId: string, repoCheckout: string): Promise<AddedSet> {
  try {
    const data = await post<unknown>(`/api/bench/sets/${encodeURIComponent(setId)}/checkout`, {
      repo_checkout: repoCheckout,
    })
    return addedSetFrom(data, setId)
  } catch (error) {
    throw localizedBenchError(error)
  }
}

/** Kết quả xóa một bộ bench tự thêm (DELETE /api/bench/sets/{id}). */
export type DeletedSet = {
  id: string
  name: string
  /** Số thư mục bài của bộ đã bị xóa trên đĩa. */
  removedTasks: number
  /** Số thư mục kết quả (lịch sử chạy) của bộ đã bị xóa. */
  removedRuns: number
}

/**
 * Xóa một bộ bench tự thêm — DELETE /api/bench/sets/{id}. BE xóa cả
 * thư mục bài lẫn lịch sử chạy của bộ; bộ có sẵn / đang có lần đo chạy
 * thì 409 kèm lý do thật (ApiError, thông điệp theo ngôn ngữ trang),
 * bộ không còn tồn tại thì 404.
 */
export async function deleteBenchSet(setId: string): Promise<DeletedSet> {
  try {
    const data = await del<{ id?: string; name?: string; removed_tasks?: number; removed_runs?: number }>(
      `/api/bench/sets/${encodeURIComponent(setId)}`,
    )
    return {
      id: typeof data.id === 'string' && data.id ? data.id : setId,
      name: typeof data.name === 'string' && data.name ? data.name : setId,
      removedTasks: typeof data.removed_tasks === 'number' ? data.removed_tasks : 0,
      removedRuns: typeof data.removed_runs === 'number' ? data.removed_runs : 0,
    }
  } catch (error) {
    throw localizedBenchError(error)
  }
}
