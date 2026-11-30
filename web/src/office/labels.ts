// Text for the 3D office: drawn on a canvas, shown as a sprite that always faces the camera and keeps
// the same size on screen however far the camera is (the scene sets the scale, see sizeLabel).
import * as THREE from 'three'

export type Line = { text: string; color?: string; bold?: boolean; size?: number }
/** `dark`: chế độ của nền nhãn — quyết định màu chữ mặc định của dòng không ghi `color` (sáng: chữ đậm, tối: chữ sáng). */
export type LabelStyle = {
  bg?: string
  border?: string
  pad?: number
  maxWidth?: number
  radius?: number
  dark?: boolean
  /** Progress bar at the bottom of the label (quota used/max). `fraction` is
   *  clamped to 0..1; `text` (e.g. "12,5 / 30 GPU-giờ") sits under the bar. */
  bar?: { fraction: number; color?: string; text?: string }
}

const FONT = 'system-ui, -apple-system, "Segoe UI", Roboto, sans-serif'

function fit(ctx: CanvasRenderingContext2D, text: string, max: number): string {
  if (ctx.measureText(text).width <= max) return text
  let lo = 0
  let hi = text.length
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1
    if (ctx.measureText(`${text.slice(0, mid)}…`).width <= max) lo = mid
    else hi = mid - 1
  }
  return `${text.slice(0, lo)}…`
}

function roundRect(ctx: CanvasRenderingContext2D, x: number, y: number, w: number, h: number, r: number) {
  ctx.beginPath()
  ctx.moveTo(x + r, y)
  ctx.arcTo(x + w, y, x + w, y + h, r)
  ctx.arcTo(x + w, y + h, x, y + h, r)
  ctx.arcTo(x, y + h, x, y, r)
  ctx.arcTo(x, y, x + w, y, r)
  ctx.closePath()
}

/** A sprite with one or more lines of text; `key` lets the caller skip redrawing unchanged labels. */
export function makeLabel(lines: Line[], style: LabelStyle = {}): THREE.Sprite {
  const scale = 2
  const pad = (style.pad ?? 10) * scale
  const maxWidth = (style.maxWidth ?? 300) * scale
  const canvas = document.createElement('canvas')
  const ctx = canvas.getContext('2d')!
  const fonts = lines.map((l) => `${l.bold ? 600 : 400} ${(l.size ?? 15) * scale}px ${FONT}`)
  const texts = lines.map((l, i) => {
    ctx.font = fonts[i]
    return fit(ctx, l.text, maxWidth)
  })
  const widths = texts.map((t, i) => {
    ctx.font = fonts[i]
    return ctx.measureText(t).width
  })
  const heights = lines.map((l) => (l.size ?? 15) * scale * 1.35)
  const bar = style.bar
  const barText = bar?.text ?? ''
  // The bar's text sits under the bar: its width must size the canvas too.
  // Without it a quota line longer than the label lines ("0 / 30
  // GPU-giờ/tuần" vs "kaggle-han") is drawn past the canvas edge and clipped
  // on both sides — the bar itself fits, only its text overflows.
  const barTextW = barText
    ? (() => {
        ctx.font = `400 ${12 * scale}px ${FONT}`
        return ctx.measureText(barText).width
      })()
    : 0
  const barH = bar ? 6 * scale : 0
  const barTextH = barText ? 12 * scale * 1.35 : 0
  const barGap = bar ? 6 * scale + (barText ? 2 * scale : 0) : 0
  canvas.width = Math.ceil(Math.max(...widths, barTextW, 10) + pad * 2)
  canvas.height = Math.ceil(heights.reduce((a, b) => a + b, 0) + pad * 1.6 + barH + barTextH + barGap)
  if (style.bg) {
    roundRect(ctx, 1, 1, canvas.width - 2, canvas.height - 2, (style.radius ?? 10) * scale)
    ctx.fillStyle = style.bg
    ctx.fill()
    if (style.border) {
      ctx.lineWidth = 2 * scale
      ctx.strokeStyle = style.border
      ctx.stroke()
    }
  }
  let y = pad * 0.8
  lines.forEach((l, i) => {
    ctx.font = fonts[i]
    // Mặc định cũ '#e9ecef' chỉ đọc được trên nền tối; nhãn nền sáng (chế độ sáng, thẻ task vàng) phải dùng chữ đậm.
    ctx.fillStyle = l.color ?? (style.dark === false ? '#212529' : '#e9ecef')
    ctx.textBaseline = 'top'
    ctx.fillText(texts[i], (canvas.width - widths[i]) / 2, y + (heights[i] - (l.size ?? 15) * scale) / 2.4)
    y += heights[i]
  })
  if (bar) {
    const frac = Math.min(1, Math.max(0, bar.fraction))
    const bx = pad
    const bw = canvas.width - pad * 2
    const by = y + 3 * scale
    roundRect(ctx, bx, by, bw, barH, barH / 2)
    ctx.fillStyle = style.dark === false ? 'rgba(0,0,0,0.12)' : 'rgba(255,255,255,0.15)'
    ctx.fill()
    if (frac > 0) {
      roundRect(ctx, bx, by, Math.max(barH, bw * frac), barH, barH / 2)
      ctx.fillStyle = bar.color ?? '#6c6ce5'
      ctx.fill()
    }
    if (barText) {
      ctx.font = `400 ${12 * scale}px ${FONT}`
      ctx.fillStyle = style.dark === false ? '#495057' : '#adb5bd'
      ctx.textBaseline = 'top'
      const tw = ctx.measureText(barText).width
      ctx.fillText(barText, (canvas.width - tw) / 2, by + barH + 2 * scale)
    }
  }
  const texture = new THREE.CanvasTexture(canvas)
  texture.colorSpace = THREE.SRGBColorSpace
  texture.anisotropy = 4
  const material = new THREE.SpriteMaterial({ map: texture, transparent: true, depthWrite: false, sizeAttenuation: false })
  const sprite = new THREE.Sprite(material)
  sprite.userData.px = [canvas.width / scale, canvas.height / scale]
  sprite.scale.set(0.0001, 0.0001, 1)
  sprite.renderOrder = 10
  return sprite
}

/** Size in CSS pixels of a label made by makeLabel. */
export function labelSize(sprite: THREE.Sprite): [number, number] {
  return (sprite.userData.px as [number, number] | undefined) ?? [0, 0]
}

/** Scale a label so one canvas pixel is one screen pixel; `unit` is the sprite scale of one pixel. */
export function sizeLabel(sprite: THREE.Sprite, unit: number) {
  const [w, h] = labelSize(sprite)
  if (w) sprite.scale.set(w * unit, h * unit, 1)
}

export function disposeSprite(sprite: THREE.Sprite) {
  sprite.material.map?.dispose()
  sprite.material.dispose()
}
