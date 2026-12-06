// Tên file kế hoạch: máy chủ chỉ nhận tên ASCII
// (^[A-Za-z0-9][A-Za-z0-9._-]{0,119}\.md$, không ".." — hợp đồng A6),
// còn form mời người dùng gõ tên tự nhiên ("vd: dọn inbox cuối tuần").
// Module thuần này slugify tên đã gõ thành tên file hợp lệ (demo: tiêu
// đề người đọc + file slug) và dựng tiêu đề hàng kế hoạch từ tên file.
// Không import React/DOM: cùng logic chạy trong trình duyệt và node --test.

const MAX_BASE = 120 // ký tự trước ".md" theo regex máy chủ

/** Tên file kế hoạch từ tên người dùng gõ; null khi không slugify được. */
export function planFileName(rawName: string): string | null {
  const base = rawName
    .trim()
    .replace(/\.md$/i, '')
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .replace(/[đĐ]/g, 'd')
    .toLowerCase()
    .replace(/[^a-z0-9._-]+/g, '-')
    .replace(/-{2,}/g, '-')
    .replace(/\.{2,}/g, '.')
    .replace(/^[-._]+|[-._]+$/g, '')
    .slice(0, MAX_BASE)
    .replace(/[-._]+$/g, '')
  if (!base || !/^[a-z0-9]/.test(base)) return null
  return `${base}.md`
}

/** Tiêu đề hàng kế hoạch từ tên file: bỏ ".md", gạch thành khoảng trắng. */
export function planTitle(fileName: string): string {
  return fileName.replace(/\.md$/i, '').replace(/[-_]+/g, ' ').trim()
}
