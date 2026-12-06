// Đồng bộ ngăn xếp Lùi/Tiến + ghi chú tab với trạng thái trang thật.
// Ca hồi quy chính: trang Kaggle (SPA) báo URL trung gian qua lại
// (/datasets -> /arenas -> /datasets) làm nút Tiến tắt sau khi bấm Lùi,
// và ghi chú "trang bị chặn" của FE bị trạng thái sạch xóa ngay.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { refusedRollback, syncHistory, syncNote } from '../src/pages/browserTabSync.ts'

const HOME = 'https://www.kaggle.com/'
const ARENAS = 'https://www.kaggle.com/arenas'
const DATASETS = 'https://www.kaggle.com/datasets'

test('URL không đổi: ngăn xếp giữ nguyên, expecting trùng URL được tiêu thụ', () => {
  const tab = { url: DATASETS, back: [HOME], forward: [ARENAS] }
  assert.deepEqual(syncHistory(tab, DATASETS, null), {
    back: [HOME],
    forward: [ARENAS],
    consumedExpecting: false,
  })
  assert.equal(syncHistory(tab, DATASETS, DATASETS).consumedExpecting, true)
})

test('URL trùng expecting (FE chủ động đi): giữ ngăn xếp, tiêu thụ expecting', () => {
  const tab = { url: HOME, back: [], forward: [] }
  assert.deepEqual(syncHistory(tab, DATASETS, DATASETS), {
    back: [],
    forward: [],
    consumedExpecting: true,
  })
})

test('URL trùng đầu ngăn xếp Tiến: coi là đã tiến, không xóa Tiến', () => {
  const tab = { url: ARENAS, back: [HOME], forward: [DATASETS] }
  assert.deepEqual(syncHistory(tab, DATASETS, null), {
    back: [HOME, ARENAS],
    forward: [],
    consumedExpecting: false,
  })
})

test('URL trùng đỉnh ngăn xếp Lùi: coi là đã lùi, Tiến nhận trang hiện tại', () => {
  const tab = { url: DATASETS, back: [HOME, ARENAS], forward: [] }
  assert.deepEqual(syncHistory(tab, ARENAS, null), {
    back: [HOME],
    forward: [DATASETS],
    consumedExpecting: false,
  })
})

test('hồi quy SPA nảy URL: sau Lùi, Tiến vẫn sống qua các URL trung gian', () => {
  // Bấm Lùi từ /datasets: FE cập nhật lạc quan url=/arenas, forward=[/datasets],
  // expecting=/arenas.
  let tab = { url: ARENAS, back: [HOME], forward: [DATASETS] }
  // SPA báo /datasets (URL trung gian, lần đi chưa tới đích): giữ nguyên
  // ngăn xếp, trang hiển thị /datasets.
  let out = syncHistory(tab, DATASETS, ARENAS)
  tab = { url: DATASETS, back: out.back, forward: out.forward }
  assert.deepEqual(tab, { url: DATASETS, back: [HOME], forward: [DATASETS] })
  assert.equal(out.consumedExpecting, false)
  // SPA báo /arenas: tới đích, tiêu thụ expecting — Tiến vẫn có /datasets.
  out = syncHistory(tab, ARENAS, ARENAS)
  tab = { url: ARENAS, back: out.back, forward: out.forward }
  assert.deepEqual(tab, { url: ARENAS, back: [HOME], forward: [DATASETS] })
  assert.equal(out.consumedExpecting, true)
})

test('hồi quy trạng thái cũ đến muộn: không làm rỗng ngăn xếp Lùi', () => {
  // Gõ địa chỉ /datasets từ trang chủ: FE cập nhật lạc quan back=[HOME],
  // expecting=/datasets. Trạng thái cũ (trang chủ) đến muộn trùng đỉnh Lùi
  // nhưng lần đi chưa tới đích — không được hiểu là đã lùi.
  let tab = { url: DATASETS, back: [HOME], forward: [] }
  let out = syncHistory(tab, HOME, DATASETS)
  tab = { url: HOME, back: out.back, forward: out.forward }
  assert.deepEqual(tab, { url: HOME, back: [HOME], forward: [] })
  // Trạng thái /datasets tới: tới đích, Lùi vẫn còn trang chủ.
  out = syncHistory(tab, DATASETS, DATASETS)
  tab = { url: DATASETS, back: out.back, forward: out.forward }
  assert.deepEqual(tab, { url: DATASETS, back: [HOME], forward: [] })
  assert.equal(out.consumedExpecting, true)
})

test('chuyển tab tới URL ở đỉnh Lùi: ngăn xếp dịch như đã lùi', () => {
  const tab = { url: DATASETS, back: [HOME, ARENAS], forward: [] }
  assert.deepEqual(syncHistory(tab, ARENAS, ARENAS), {
    back: [HOME],
    forward: [DATASETS],
    consumedExpecting: true,
  })
})

test('điều hướng mới thật (bấm link trong trang): đẩy Lùi, xóa Tiến', () => {
  const tab = { url: ARENAS, back: [HOME], forward: [DATASETS] }
  assert.deepEqual(syncHistory(tab, 'https://www.kaggle.com/competitions', null), {
    back: [HOME, ARENAS],
    forward: [],
    consumedExpecting: false,
  })
})

test('tab chưa có URL: điều hướng đầu tiên không đẩy URL rỗng vào Lùi', () => {
  const tab = { url: '', back: [], forward: [] }
  assert.deepEqual(syncHistory(tab, HOME, null), { back: [], forward: [], consumedExpecting: false })
})

test('ghi chú FE tự đặt sống qua trạng thái sạch khi URL không đổi', () => {
  const fe = { note: 'Đã chặn trang ngoài kaggle.com', noteFromBe: false }
  assert.deepEqual(syncNote(fe, false, true), fe)
})

test('ghi chú của BE bị trạng thái sạch xóa khi URL không đổi', () => {
  const be = { note: 'Kaggle phản hồi quá chậm', noteFromBe: true }
  assert.deepEqual(syncNote(be, false, true), { note: '', noteFromBe: false })
})

test('điều hướng tới trang sạch xóa mọi ghi chú cũ', () => {
  const fe = { note: 'Đã chặn trang ngoài kaggle.com', noteFromBe: false }
  assert.deepEqual(syncNote(fe, true, true), { note: '', noteFromBe: false })
})

test('BE từ chối đúng địa chỉ FE đang chờ: rút mục Lùi lạc quan trùng trang hiện tại', () => {
  // Gõ từ khóa: FE lạc quan chuyển tab sang URL tìm kiếm Google và đẩy
  // trang hiện tại vào Lùi; BE chặn URL đó (status.blocked trùng
  // expecting) và trang thật vẫn ở URL cũ — mục Lùi vừa đẩy là trùng
  // trang hiện tại nên phải rút, không để nút Lùi trỏ vào chính trang đang xem.
  const google = 'https://www.google.com/search?q=site%3Akaggle.com%20hello'
  const tab = { url: google, back: [HOME, ARENAS], forward: [] }
  assert.deepEqual(refusedRollback(tab, ARENAS, google, google), {
    back: [HOME],
    forward: [],
    consumedExpecting: true,
  })
})

test('chặn không trùng expecting (bấm link trong trang): không rút ngăn xếp', () => {
  const tab = { url: ARENAS, back: [HOME], forward: [] }
  assert.equal(refusedRollback(tab, ARENAS, 'https://example.com/', null), null)
  assert.equal(refusedRollback(tab, ARENAS, 'https://example.com/', DATASETS), null)
  assert.equal(refusedRollback(tab, ARENAS, '', ARENAS), null)
})

test('trạng thái không sạch không xóa ghi chú nào', () => {
  const be = { note: 'Kaggle phản hồi quá chậm', noteFromBe: true }
  assert.deepEqual(syncNote(be, true, false), be)
  assert.deepEqual(syncNote(be, false, false), be)
})

test('syncNote chỉ trả hai trường ghi chú: spread không ghi đè url/title mới của tab', () => {
  // Người gọi ghép tab mới bằng { ...tab, url, title, ...syncNote(...) }.
  // syncNote mà trả nguyên object tab (có url/title cũ) thì spread cuối
  // ghi đè url/title vừa đồng bộ: tab kẹt ở URL lạc quan bị BE chặn
  // (google.com/search) dù trạng thái thật đã báo về kaggle.com — lỗi
  // kiểm chứng thật 04/12/2026 (Pha 3 Việc 2-A, ca 2d đo lại).
  const google = 'https://www.google.com/search?q=site%3Akaggle.com%20hello'
  const tab = {
    url: google,
    title: 'google.com/search',
    input: google,
    note: 'trình duyệt Kite chỉ mở trang kaggle.com',
    noteFromBe: true,
  }
  for (const [urlChanged, clean] of [
    [true, false],
    [false, false],
    [false, true],
  ] as const) {
    const note = syncNote(tab, urlChanged, clean)
    assert.deepEqual(Object.keys(note).sort(), ['note', 'noteFromBe'])
    const merged = { ...tab, url: HOME, title: 'Kaggle', input: HOME, ...note }
    assert.equal(merged.url, HOME)
    assert.equal(merged.title, 'Kaggle')
    assert.equal(merged.input, HOME)
  }
})
