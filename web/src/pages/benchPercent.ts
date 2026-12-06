// % đúng/tổng cho kết quả bench ngoài/legacy (chuẩn Bench v2: bộ ngoài
// chỉ % + đúng/tổng), làm tròn nửa-lên 1 chữ số thập phân CHÍNH XÁC như
// bench_criteria của BE (Fraction). Tính bằng số nguyên: phần mười =
// floor((2000*passed + total) / (2*total)) — không qua float
// (passed/total)*100 rồi Math.floor(v*10+0.5)/10, đường đó sai 0,1 ở
// các biên .x5 (11/2000 → 0,5 thay vì 0,6) vì v*10 rơi xuống dưới biên.
//
// Kept import-free so `node --test web/tests/bench-percent.test.ts` can
// load it directly (Node native type-stripping), same pattern as
// components/radarSeries.ts.

/**
 * Percent correct (0–100, one decimal, half-up) from integer counts, or
 * null when the counts cannot form a rate (no tasks, negative, more
 * passed than total, non-integers) — an unknown rate is never a 0.
 */
export function percentFromCounts(passed: number, total: number): number | null {
  if (!Number.isInteger(passed) || !Number.isInteger(total)) return null
  if (total <= 0 || passed < 0 || passed > total) return null
  const tenths = Math.floor((2000 * passed + total) / (2 * total))
  return tenths / 10
}
