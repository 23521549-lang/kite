// Bản đồ node 3D của trang Giám sát: 11 dịch vụ là đĩa tròn nền tối, viền phát
// sáng theo màu trạng thái; đường nối BE trả về (indigo #6c6ce5, opacity 0,55),
// đường tím trơn như demo (không chấm trên cạnh). Kéo xoay/phóng bằng chuột +
// cảm ứng (OrbitControls); tự xoay chậm khi không thao tác. Bấm 1 node → onSelect(id).
//
// Hiệu năng (Việc 8, perf-3d): render theo nhu cầu — chỉ vẽ khi camera đang
// chuyển động (xoay tự động trong cửa sổ ân hạn, quán tính damping), khi node
// đang chọn nhấp nhấn mạnh trong 2s sau khi đổi chọn, hoặc khi dữ liệu/kích
// thước đổi. Tự xoay dừng sau vài giây không tương tác (chuột rời canvas hoặc
// không còn thao tác) và dừng hẳn khi tab ẩn / canvas ngoài viewport
// (visibilitychange + IntersectionObserver); tương tác lại thì xoay tiếp.
// Cảnh dựng tăng dần theo từng khung hình (cạnh trước, node theo đợt) để
// khung hình đầu đến sớm và không có longtask dựng cảnh; trạng thái/cạnh mới
// từ poll cập nhật tại chỗ (đổi màu viền, vẽ lại đường nối) thay vì dựng lại
// toàn bộ cảnh — camera giữ nguyên vị trí người dùng đang xem.
//
// Camera fit (V6-1): khoảng cách + tâm nhìn tính từ hộp bao của toàn bộ node
// (vòng halo + nhãn + biểu tượng) theo tỉ lệ khung hiện tại, lấp 95% chiều
// giới hạn và căn giữa cảnh — không còn khoảng cách cố định làm cảnh nhỏ
// giữa khung. Khi khung đổi kích thước, fit tính lại (móc ở applySize của
// V6-2); người dùng tự phóng (cuộn/chụm) thì fit nhường quyền điều khiển
// khoảng cách, đổi kích thước sau đó chỉ co giãn khoảng cách theo tỉ lệ fit
// để giữ nguyên mức phóng tương đối. Hướng nhìn ban đầu giữ nguyên góc cũ.
import * as THREE from 'three'
import { OrbitControls } from 'three/addons/controls/OrbitControls.js'
import { useEffect, useRef, useState } from 'react'
import { Box, Text } from '@mantine/core'
import { useT } from '../i18n'
import { STATUS_COLOR, type ServiceEdge, type ServiceIcon, type ServiceNode } from './Monitor.api'
import { computeFit as computeFitPure } from './monitorFit'

const LINK_COLOR = 0x6c6ce5
const DISC_RADIUS = 0.55
/** Bán kính ngoài vòng halo (DISC_RADIUS + 0,34 như hình học trong buildNode). */
const HALO_RADIUS = DISC_RADIUS + 0.34
/** Nhãn node nằm dưới tâm node ở cao độ này (D2 — xem buildNode). */
const LABEL_Y = -1.6
/** Kích thước sprite nhãn: canvas cao 56px, mỗi px = 0,0088 đơn vị thế giới.
 * Pha 2 vòng 3: 0,011 cho nhãn cao 30–60px ở khung 1276×640 (đo hình học
 * theo đúng computeFit) — gấp ~2,5 lần nhãn demo (14–22px) và hộp nhãn
 * Worker Kaggle chạm hộp nhãn Trình duyệt Kaggle ở azimuth 180°. 0,0088
 * (×0,8) đưa nhãn về 24–48px, mực chữ nhỏ nhất ~17px (vẫn trên mức demo),
 * hết chạm hộp ở 180° và giảm phần nhãn chạy qua đĩa node khác; fit đọc
 * cùng hằng số này nên cảnh vẫn lấp khung như cũ. */
const LABEL_CANVAS_H = 56
const LABEL_UNIT = 0.0088
const LABEL_HALF_H = (LABEL_CANVAS_H * LABEL_UNIT) / 2
/** Biểu tượng node: sprite 0,72×0,72 ở cao độ 0,14 (xem buildNode). */
const ICON_Y = 0.14
const ICON_HALF = 0.36
/**
 * Góc nhìn dọc của camera (V6-1). 32° thay vì 45° cũ: fit lấp khung buộc
 * camera tiến gần hơn, giữ fov 45° thì tỉ lệ phóng đại node gần/xa lên
 * ~2,4 (node gần phình to bất thường); 32° đưa camera lùi lại tương ứng,
 * tỉ lệ gần/xa ~1,8 — gần mức 1,64 của khung hình cũ — mà mức lấp khung
 * giữ nguyên vì khoảng cách fit tính theo fov này.
 */
const CAMERA_FOV = 32
/** Cảnh lấp tỉ lệ này của chiều giới hạn (margin nhỏ 2,5% mỗi phía). */
const FIT_FILL = 0.95
/** Tự xoay chạy trong cửa sổ này sau khi mở trang / quay lại trang / thao tác xong. */
const ROTATE_GRACE_MS = 2000
/** Chuột còn hoạt động trên canvas thì gia hạn xoay tới mốc này. */
const ROTATE_HOVER_MS = 4000
/** Sau khi đổi node đang chọn, halo nhấp trong khoảng này rồi đứng yên. */
const PULSE_MS = 2000
/** Trần khung hình cho xoay tự động/nhấp halo (xoay chậm 0,55 không cần
 *  60fps). Lúc người dùng đang kéo/chụm/cuộn, frame() bỏ trần này (V6-4). */
const FRAME_MS = 1000 / 24

/** Vẽ biểu tượng riêng của từng dịch vụ lên canvas 2D (dùng làm texture sprite). */
function drawIcon(ctx: CanvasRenderingContext2D, icon: ServiceIcon, s: number, color: string) {
  ctx.strokeStyle = color
  ctx.fillStyle = color
  ctx.lineWidth = s * 0.09
  ctx.lineCap = 'round'
  ctx.lineJoin = 'round'
  const c = s / 2
  switch (icon) {
    case 'arch': // cổng vòm
      ctx.beginPath()
      ctx.arc(c, c + s * 0.12, s * 0.3, Math.PI, 0)
      ctx.moveTo(c - s * 0.3, c + s * 0.42)
      ctx.lineTo(c - s * 0.3, c + s * 0.12)
      ctx.moveTo(c + s * 0.3, c + s * 0.42)
      ctx.lineTo(c + s * 0.3, c + s * 0.12)
      ctx.stroke()
      break
    case 'browser': // cửa sổ trình duyệt
      ctx.strokeRect(s * 0.14, s * 0.2, s * 0.72, s * 0.6)
      ctx.beginPath()
      ctx.moveTo(s * 0.14, s * 0.36)
      ctx.lineTo(s * 0.86, s * 0.36)
      ctx.stroke()
      ctx.beginPath()
      ctx.arc(s * 0.26, s * 0.28, s * 0.03, 0, Math.PI * 2)
      ctx.fill()
      break
    case 'clock': // đồng hồ
      ctx.beginPath()
      ctx.arc(c, c, s * 0.32, 0, Math.PI * 2)
      ctx.stroke()
      ctx.beginPath()
      ctx.moveTo(c, c)
      ctx.lineTo(c, c - s * 0.2)
      ctx.moveTo(c, c)
      ctx.lineTo(c + s * 0.14, c)
      ctx.stroke()
      break
    case 'database': // cơ sở dữ liệu
      ctx.beginPath()
      ctx.ellipse(c, c - s * 0.2, s * 0.3, s * 0.1, 0, 0, Math.PI * 2)
      ctx.stroke()
      ctx.beginPath()
      ctx.moveTo(c - s * 0.3, c - s * 0.2)
      ctx.lineTo(c - s * 0.3, c + s * 0.2)
      ctx.ellipse(c, c + s * 0.2, s * 0.3, s * 0.1, 0, Math.PI, 0)
      ctx.lineTo(c + s * 0.3, c - s * 0.2)
      ctx.stroke()
      ctx.beginPath()
      ctx.moveTo(c - s * 0.3, c)
      ctx.ellipse(c, c, s * 0.3, s * 0.1, 0, Math.PI, 0)
      ctx.stroke()
      break
    case 'loop': // vòng lặp
      ctx.beginPath()
      ctx.arc(c, c, s * 0.26, -0.4, Math.PI * 1.4)
      ctx.stroke()
      ctx.beginPath()
      ctx.moveTo(c + s * 0.28, c - s * 0.2)
      ctx.lineTo(c + s * 0.3, c + s * 0.02)
      ctx.lineTo(c + s * 0.08, c - s * 0.08)
      ctx.stroke()
      break
    case 'server': // máy chủ
      ctx.strokeRect(s * 0.2, s * 0.16, s * 0.6, s * 0.24)
      ctx.strokeRect(s * 0.2, s * 0.6, s * 0.6, s * 0.24)
      ctx.beginPath()
      ctx.arc(s * 0.3, s * 0.28, s * 0.03, 0, Math.PI * 2)
      ctx.arc(s * 0.3, s * 0.72, s * 0.03, 0, Math.PI * 2)
      ctx.fill()
      break
    case 'chip': // chip
      ctx.strokeRect(s * 0.26, s * 0.26, s * 0.48, s * 0.48)
      ctx.strokeRect(s * 0.42, s * 0.42, s * 0.16, s * 0.16)
      for (const [x1, y1, x2, y2] of [
        [0.36, 0.14, 0.36, 0.26],
        [0.5, 0.14, 0.5, 0.26],
        [0.64, 0.14, 0.64, 0.26],
        [0.36, 0.74, 0.36, 0.86],
        [0.5, 0.74, 0.5, 0.86],
        [0.64, 0.74, 0.64, 0.86],
        [0.14, 0.36, 0.26, 0.36],
        [0.14, 0.64, 0.26, 0.64],
        [0.74, 0.36, 0.86, 0.36],
        [0.74, 0.64, 0.86, 0.64],
      ] as const) {
        ctx.beginPath()
        ctx.moveTo(s * x1, s * y1)
        ctx.lineTo(s * x2, s * y2)
        ctx.stroke()
      }
      break
    case 'box': // hộp
      ctx.beginPath()
      ctx.moveTo(c, c - s * 0.3)
      ctx.lineTo(c + s * 0.32, c - s * 0.12)
      ctx.lineTo(c + s * 0.32, c + s * 0.22)
      ctx.lineTo(c, c + s * 0.4)
      ctx.lineTo(c - s * 0.32, c + s * 0.22)
      ctx.lineTo(c - s * 0.32, c - s * 0.12)
      ctx.closePath()
      ctx.stroke()
      ctx.beginPath()
      ctx.moveTo(c - s * 0.32, c - s * 0.12)
      ctx.lineTo(c, c + s * 0.06)
      ctx.lineTo(c + s * 0.32, c - s * 0.12)
      ctx.moveTo(c, c + s * 0.06)
      ctx.lineTo(c, c + s * 0.4)
      ctx.stroke()
      break
    case 'k': // chữ K
      ctx.font = `700 ${s * 0.62}px 'Be Vietnam Pro', sans-serif`
      ctx.textAlign = 'center'
      ctx.textBaseline = 'middle'
      ctx.fillText('K', c, c + s * 0.02)
      break
    case 'book': // sách
      ctx.beginPath()
      ctx.moveTo(c, c - s * 0.28)
      ctx.lineTo(c, c + s * 0.3)
      ctx.moveTo(c, c - s * 0.28)
      ctx.quadraticCurveTo(c - s * 0.2, c - s * 0.34, c - s * 0.32, c - s * 0.2)
      ctx.lineTo(c - s * 0.32, c + s * 0.28)
      ctx.quadraticCurveTo(c - s * 0.16, c + s * 0.16, c, c + s * 0.3)
      ctx.moveTo(c, c - s * 0.28)
      ctx.quadraticCurveTo(c + s * 0.2, c - s * 0.34, c + s * 0.32, c - s * 0.2)
      ctx.lineTo(c + s * 0.32, c + s * 0.28)
      ctx.quadraticCurveTo(c + s * 0.16, c + s * 0.16, c, c + s * 0.3)
      ctx.stroke()
      break
    case 'bell': // chuông
      ctx.beginPath()
      ctx.arc(c, c - s * 0.02, s * 0.26, Math.PI, 0)
      ctx.lineTo(c + s * 0.26, c + s * 0.2)
      ctx.lineTo(c - s * 0.26, c + s * 0.2)
      ctx.closePath()
      ctx.stroke()
      ctx.beginPath()
      ctx.moveTo(c - s * 0.3, c + s * 0.26)
      ctx.lineTo(c + s * 0.3, c + s * 0.26)
      ctx.stroke()
      ctx.beginPath()
      ctx.arc(c, c + s * 0.34, s * 0.045, 0, Math.PI * 2)
      ctx.fill()
      break
  }
}

function makeIconSprite(icon: ServiceIcon, color: string): THREE.Sprite {
  const size = 128
  const canvas = document.createElement('canvas')
  canvas.width = size
  canvas.height = size
  const ctx = canvas.getContext('2d')
  if (ctx) drawIcon(ctx, icon, size, color)
  const tex = new THREE.CanvasTexture(canvas)
  tex.colorSpace = THREE.SRGBColorSpace
  const sprite = new THREE.Sprite(new THREE.SpriteMaterial({ map: tex, transparent: true, depthWrite: false }))
  sprite.scale.set(ICON_HALF * 2, ICON_HALF * 2, 1)
  return sprite
}

/**
 * Nửa bề rộng sprite nhãn (đơn vị thế giới) cho camera fit: đo đúng công
 * thức của makeLabelSprite nhưng ở nét 700 (nhãn node đang chọn — bản rộng
 * nhất) để fit bao được cả hai trạng thái nhãn.
 */
let measureCtx: CanvasRenderingContext2D | null | undefined
function measureLabelHalfWidth(text: string): number {
  if (measureCtx === undefined) measureCtx = document.createElement('canvas').getContext('2d')
  if (!measureCtx) return text.length * 0.11 + 0.2
  measureCtx.font = `700 40px 'Be Vietnam Pro', sans-serif`
  return ((Math.ceil(measureCtx.measureText(text).width) + 24) * LABEL_UNIT) / 2
}

function makeLabelSprite(text: string, selected: boolean): THREE.Sprite {
  const font = `${selected ? 700 : 600} 40px 'Be Vietnam Pro', sans-serif`
  const measure = document.createElement('canvas').getContext('2d')
  let width = 200
  if (measure) {
    measure.font = font
    width = Math.ceil(measure.measureText(text).width) + 24
  }
  const canvas = document.createElement('canvas')
  canvas.width = width
  canvas.height = LABEL_CANVAS_H
  const ctx = canvas.getContext('2d')
  if (ctx) {
    ctx.font = font
    ctx.textAlign = 'center'
    ctx.textBaseline = 'middle'
    // Bóng mờ đen như demo (mmLabelSprite: shadowBlur 7) để chữ đọc được
    // khi nền sau là vòng/đường nối.
    ctx.shadowColor = 'rgba(0,0,0,0.9)'
    ctx.shadowBlur = 7
    ctx.fillStyle = selected ? '#ffffff' : '#d5d5e0'
    ctx.fillText(text, width / 2, 30)
  }
  const tex = new THREE.CanvasTexture(canvas)
  tex.colorSpace = THREE.SRGBColorSpace
  // D2: nhãn luôn vẽ trên vòng/đường nối (depthTest: false + renderOrder cao)
  // để vòng không bao giờ đè/cắt chữ: ở node gần camera, góc nhìn dốc làm
  // vòng (nằm ngang) hiện thành ellipse cao, mép dưới vòng chạm tới nhãn dù
  // nhãn đã đẩy xuống y=-1,6 — mức chồng đổi theo góc xoay nên chỉ dời nhãn
  // không hết; cho nhãn vẽ trên cùng thì chữ luôn đọc đủ ở mọi góc.
  const sprite = new THREE.Sprite(new THREE.SpriteMaterial({ map: tex, transparent: true, depthWrite: false, depthTest: false }))
  sprite.renderOrder = 100
  sprite.scale.set(width * LABEL_UNIT, LABEL_CANVAS_H * LABEL_UNIT, 1)
  return sprite
}

type NodeParts = {
  group: THREE.Group
  ringMat: THREE.MeshBasicMaterial
  haloMat: THREE.MeshBasicMaterial
  label: THREE.Sprite
  labelText: string
}

export default function MonitorMap3D({
  services,
  edges,
  selectedId,
  onSelect,
}: {
  services: ServiceNode[]
  /** Cạnh BE trả về (khi BE chưa trả, Monitor.tsx đưa danh sách dự phòng —
   *  bản sao 18 cạnh chuẩn của BE — nên mảng này không bao giờ rỗng). */
  edges: ServiceEdge[]
  selectedId: string | null
  onSelect: (id: string) => void
}) {
  const t = useT()
  const holder = useRef<HTMLDivElement>(null)
  const [failed, setFailed] = useState<string | null>(null)
  const servicesRef = useRef(services)
  servicesRef.current = services
  const edgesRef = useRef(edges)
  edgesRef.current = edges
  const selectedRef = useRef(selectedId)
  selectedRef.current = selectedId
  const onSelectRef = useRef(onSelect)
  onSelectRef.current = onSelect
  // Cầu nối từ effect dựng cảnh sang effect cập nhật dữ liệu (poll/đổi chọn):
  // effect dựng cảnh đăng ký các hàm này, effect cập nhật gọi khi prop đổi.
  const bridge = useRef<{
    applyData: () => void
    applySelection: () => void
  } | null>(null)

  useEffect(() => {
    const el = holder.current
    if (!el) return
    let renderer: THREE.WebGLRenderer | null = null
    let controls: OrbitControls | null = null
    let raf = 0
    let resumeTimer = 0
    let cancelled = false
    let gpuFence: WebGLSync | null = null
    let gpuReady = false
    const disposables: { dispose(): void }[] = []
    try {
      // alpha: nền cảnh là gradient CSS của .monitor-map như demo
      // (.monmap-wrap radial-gradient #15151f → #0b0b10, canvas trong suốt)
      // thay nền phẳng #070709 cũ.
      renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true })
    } catch (e) {
      setFailed(e instanceof Error ? e.message : String(e))
      return
    }
    renderer.setClearColor(0x000000, 0)
    // Shader của cảnh đều là vật liệu dựng sẵn của three (đã kiểm ở dev):
    // bỏ kiểm tra lỗi shader lúc chạy để lần dùng đầu không phải chờ truy
    // vấn info-log đồng bộ (đo được 160–240ms trên SwiftShader, Việc 8).
    renderer.debug.checkShaderErrors = false
    // Lúc dựng + xoay ân hạn vẽ ở tỉ lệ pixel 1 (raster + readback khi
    // composite rẻ hơn theo số pixel, đo Việc 8); vòng render dừng lần đầu
    // thì khôi phục 1,5 (xem frame()).
    renderer.setPixelRatio(1)
    // Canvas gắn vào DOM khi GPU hâm nóng xong (runBuildStep): canvas nằm
    // trong DOM thì mỗi lần composite trình duyệt phải ReadPixels chờ GPU
    // biên dịch xong, chặn main thread ngay cả khi chưa vẽ khung nào.
    const scene = new THREE.Scene()
    // Không scene.background: canvas trong suốt để gradient CSS của khung
    // hiện qua như demo (xem renderer alpha ở trên).
    // ---- Camera fit theo hộp bao node (V6-1) ----
    // Tâm hộp bao: x/z từ vòng halo của các node ngoài cùng, y từ mép trên
    // biểu tượng tới mép dưới nhãn. Vị trí node cố định theo SERVICE_DEFS
    // (poll chỉ đổi trạng thái/màu) nên tâm này tính một lần lúc dựng cảnh.
    const fitServices = servicesRef.current
    const labelHalfW = new Map<string, number>()
    let fitMinX = Infinity
    let fitMaxX = -Infinity
    let fitMinZ = Infinity
    let fitMaxZ = -Infinity
    for (const s of fitServices) {
      fitMinX = Math.min(fitMinX, s.x - HALO_RADIUS)
      fitMaxX = Math.max(fitMaxX, s.x + HALO_RADIUS)
      fitMinZ = Math.min(fitMinZ, s.z - HALO_RADIUS)
      fitMaxZ = Math.max(fitMaxZ, s.z + HALO_RADIUS)
      labelHalfW.set(s.id, measureLabelHalfWidth(s.label))
    }
    const baseTarget = fitServices.length
      ? new THREE.Vector3((fitMinX + fitMaxX) / 2, (ICON_Y + ICON_HALF + LABEL_Y - LABEL_HALF_H) / 2, (fitMinZ + fitMaxZ) / 2)
      : new THREE.Vector3(0, 0, 0.4)
    const camera = new THREE.PerspectiveCamera(CAMERA_FOV, 1, 0.1, 100)
    // Hướng nhìn ban đầu giữ nguyên góc của camera cũ (từ tâm (0,0,0,4) tới
    // (0,10,14,5) — cực ~54,7°, nhìn xuống ~35°): fit chỉ đổi khoảng cách +
    // tâm nhìn, không đổi góc nhìn đã được duyệt ở REDO-100. Vị trí dưới đây
    // chỉ là chỗ đặt tạm theo hướng đó; applySize đầu tiên chạy fit đặt lại
    // khoảng cách thật trước khung hình đầu tiên.
    const initialDir = new THREE.Vector3(0, 10, 14.1).normalize()
    camera.position.copy(baseTarget).addScaledVector(initialDir, 18)
    controls = new OrbitControls(camera, renderer.domElement)
    controls.target.copy(baseTarget)
    controls.enableDamping = true
    // Quán tính tắt nhanh hơn mặc định (0,05): đuôi xoay tự động dừng trong
    // ~0,5s thay vì ~2,3s (đo Việc 8: đuôi quán tính giữ vòng render chạy
    // thêm 2,3s sau khi hết ân hạn xoay, đốt CPU lúc trang tưởng đã yên).
    controls.dampingFactor = 0.1
    controls.enablePan = false
    // Giới hạn phóng tạm thời; fit đặt lại theo khoảng cách fit mỗi lần
    // tính (0,3×–2,5×) để mức phóng tương đối không đổi theo tỉ lệ khung.
    controls.minDistance = 3
    controls.maxDistance = 60
    controls.maxPolarAngle = Math.PI / 2.6
    controls.autoRotateSpeed = 0.55
    controls.update()

    // framed = camera đang theo fit (chưa bị người dùng tự phóng). fitDistance
    // là khoảng cách fit gần nhất — mốc để nhận biết người dùng vừa cuộn/chụm
    // phóng (khoảng cách sau controls.update lệch khỏi mốc) và để co giãn
    // khoảng cách khi khung đổi kích thước sau khi người dùng đã phóng.
    let framed = true
    let fitDistance = 0
    // Độ lệch khoảng cách tích lũy do người dùng phóng trong lúc còn theo
    // fit: chụm phóng chậm đổi khoảng cách từng khung dưới ngưỡng nhận
    // biết, fit kéo về mốc mỗi khung nên phải cộng dồn mới thấy ý định phóng.
    let dollyDrift = 0
    /**
     * Fit camera theo hộp bao node: toán thuần ở monitorFit.ts (test node
     * khóa hình học — U5 Pha 4); ở đây chỉ đổi node/THREE vector sang dạng
     * thuần của hàm đó.
     */
    const computeFit = (dir: THREE.Vector3, aspect: number): { distance: number; target: THREE.Vector3 } | null => {
      const fit = computeFitPure(
        servicesRef.current.map((s) => ({ x: s.x, z: s.z, labelHalfW: labelHalfW.get(s.id) ?? 1 })),
        { x: dir.x, y: dir.y, z: dir.z },
        aspect,
        {
          fovDeg: camera.fov,
          fitFill: FIT_FILL,
          haloRadius: HALO_RADIUS,
          labelY: LABEL_Y,
          labelHalfH: LABEL_HALF_H,
          iconY: ICON_Y,
          iconHalf: ICON_HALF,
          baseTarget: { x: baseTarget.x, y: baseTarget.y, z: baseTarget.z },
        },
      )
      if (!fit) return null
      return { distance: fit.distance, target: new THREE.Vector3(fit.target.x, fit.target.y, fit.target.z) }
    }
    const applyFit = () => {
      if (!controls) return
      const dir = camera.position.clone().sub(controls.target)
      if (dir.lengthSq() < 1e-6) return
      dir.normalize()
      const fit = computeFit(dir, camera.aspect)
      if (!fit) return
      fitDistance = fit.distance
      controls.target.copy(fit.target)
      camera.position.copy(fit.target).addScaledVector(dir, fit.distance)
      controls.minDistance = Math.max(2.5, fit.distance * 0.3)
      controls.maxDistance = fit.distance * 2.5
    }
    // Móc từ applySize (V6-2) sau khi aspect/projection đã cập nhật: đang
    // theo fit thì fit lại ngay; người dùng đã tự phóng thì chỉ co giãn
    // khoảng cách theo tỉ lệ fit mới/cũ để giữ mức phóng tương đối.
    const onAspectChanged = () => {
      if (!controls) return
      dollyDrift = 0
      if (framed || fitDistance <= 0) {
        applyFit()
        return
      }
      const offset = camera.position.clone().sub(controls.target)
      if (offset.lengthSq() < 1e-6) return
      const fit = computeFit(offset.clone().normalize(), camera.aspect)
      if (!fit) return
      const ratio = fit.distance / fitDistance
      fitDistance = fit.distance
      camera.position.copy(controls.target).addScaledVector(offset, ratio)
      controls.minDistance = Math.max(2.5, fit.distance * 0.3)
      controls.maxDistance = fit.distance * 2.5
    }

    // Hâm nóng chương trình basic + sprite vào render-target nhỏ: lần vẽ
    // thật đầu tiên chỉ còn raster, không phải chờ biên dịch shader trong
    // lần composite đầu (đo Việc 8).
    {
      const warm = new THREE.Scene()
      const geo = new THREE.SphereGeometry(0.5, 8, 8)
      const mat = new THREE.MeshBasicMaterial({ color: 0xffffff })
      warm.add(new THREE.Mesh(geo, mat))
      const texCanvas = document.createElement('canvas')
      texCanvas.width = 2
      texCanvas.height = 2
      const tex = new THREE.CanvasTexture(texCanvas)
      const spriteMat = new THREE.SpriteMaterial({ map: tex, transparent: true, depthWrite: false })
      warm.add(new THREE.Sprite(spriteMat))
      const target = new THREE.WebGLRenderTarget(4, 4)
      renderer.setRenderTarget(target)
      renderer.render(warm, camera)
      renderer.setRenderTarget(null)
      // Fence: dựng cảnh chỉ bắt đầu vẽ canvas khi GPU báo đã xong việc
      // hâm nóng (hỏi không chặn mỗi khung trong runBuildStep/frame).
      const gl = renderer.getContext() as WebGL2RenderingContext
      if (typeof gl.fenceSync === 'function') {
        gpuFence = gl.fenceSync(gl.SYNC_GPU_COMMANDS_COMPLETE, 0)
        gl.flush()
      } else {
        gpuReady = true
      }
      target.dispose()
      geo.dispose()
      mat.dispose()
      spriteMat.dispose()
      tex.dispose()
    }

    const nodes = new Map<string, NodeParts>()
    const pickables: THREE.Object3D[] = []
    const edgeGroup = new THREE.Group()
    scene.add(edgeGroup)
    let edgeDisposables: { dispose(): void }[] = []
    let builtEdgeKey = ''

    const buildEdges = () => {
      const byId = new Map(servicesRef.current.map((s) => [s.id, s]))
      for (const d of edgeDisposables) d.dispose()
      edgeDisposables = []
      edgeGroup.clear()
      // Đường nối BE trả về: ống trụ indigo #6c6ce5, opacity 0,55 — thấy rõ trên nền đen.
      // D3: KHÔNG vẽ chấm trên cạnh — demo chỉ có đường tím trơn (bản 2D demo
      // không có chấm nào; bản 3D demo chỉ có pulse mờ #cfcfff gần như không
      // thấy, khác hẳn sphere trắng đặc cũ nên đã bỏ hẳn theo hướng D3).
      for (const edge of edgesRef.current) {
        const a = byId.get(edge.from)
        const b = byId.get(edge.to)
        if (!a || !b) continue
        const va = new THREE.Vector3(a.x, 0, a.z)
        const vb = new THREE.Vector3(b.x, 0, b.z)
        const dir = vb.clone().sub(va)
        const len = dir.length()
        const geo = new THREE.CylinderGeometry(0.035, 0.035, len, 8)
        const mat = new THREE.MeshBasicMaterial({ color: LINK_COLOR, transparent: true, opacity: 0.55 })
        const tube = new THREE.Mesh(geo, mat)
        tube.position.copy(va).add(vb).multiplyScalar(0.5)
        tube.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), dir.clone().normalize())
        edgeGroup.add(tube)
        edgeDisposables.push(geo, mat)
      }
      builtEdgeKey = edgesRef.current.map((e) => `${e.from}>${e.to}`).join('|')
    }

    const buildNode = (s: ServiceNode) => {
      const group = new THREE.Group()
      group.position.set(s.x, 0, s.z)
      const color = new THREE.Color(STATUS_COLOR[s.status])
      const disc = new THREE.Mesh(
        new THREE.CircleGeometry(DISC_RADIUS, 48),
        new THREE.MeshBasicMaterial({ color: 0x17171d }),
      )
      disc.rotation.x = -Math.PI / 2
      disc.userData.serviceId = s.id
      const ringMat = new THREE.MeshBasicMaterial({ color, transparent: true, opacity: 0.95, side: THREE.DoubleSide })
      const ring = new THREE.Mesh(new THREE.RingGeometry(DISC_RADIUS, DISC_RADIUS + 0.13, 48), ringMat)
      ring.rotation.x = -Math.PI / 2
      ring.position.y = 0.01
      ring.userData.serviceId = s.id
      const haloMat = new THREE.MeshBasicMaterial({ color, transparent: true, opacity: 0.22, side: THREE.DoubleSide })
      const halo = new THREE.Mesh(new THREE.RingGeometry(DISC_RADIUS + 0.13, HALO_RADIUS, 48), haloMat)
      halo.rotation.x = -Math.PI / 2
      halo.position.y = 0.01
      halo.userData.serviceId = s.id
      const icon = makeIconSprite(s.icon, '#e8e8f2')
      icon.position.y = ICON_Y
      icon.userData.serviceId = s.id
      const label = makeLabelSprite(s.label, selectedRef.current === s.id)
      // D2: nhãn ở y=-1.0 bị chính vòng halo (r ngoài 0,89) cắt ngang chữ
      // ("Trình duyệt Kaggle" bị vòng đỏ đè) ở góc camera mặc định
      // (0, 10,5, 11,5 — nhìn xuống ~42°, vòng hiện thành ellipse cao).
      // Đẩy xuống -1,6: mép trên chữ cách mép dưới vòng ~10px ở node gần
      // nhất; demo để -1,18 với camera thấp (~19°) nên không đủ ở đây.
      // Vẫn chưa hết chồng ở node gần camera (góc nhìn dốc → ellipse vòng cao
      // hơn, nhãn lọt vào vùng vòng) nên nhãn còn được vẽ trên cùng
      // (depthTest: false + renderOrder 100 trong makeLabelSprite) — xem đó.
      // Nhãn không còn bị cắt ở mép khung nhờ camera fit (V6-1) tính cả góc
      // nhãn vào hộp bao.
      label.position.y = LABEL_Y
      label.userData.serviceId = s.id
      group.add(disc, ring, halo, icon, label)
      scene.add(group)
      nodes.set(s.id, { group, ringMat, haloMat, label, labelText: s.label })
      // Vòng viền + halo cũng bấm được (V6-4): trước đây chỉ đĩa/biểu tượng/
      // nhãn nhận bấm nên bấm trúng viền phát sáng (phần nhìn thấy rõ nhất
      // của node) lại trượt — đo raycast: 50/77 điểm trúng trước, 77/77 sau.
      pickables.push(disc, ring, halo, icon, label)
      disposables.push(
        disc.geometry,
        disc.material as THREE.Material,
        ring.geometry,
        ringMat,
        halo.geometry,
        haloMat,
        icon.material as THREE.SpriteMaterial,
        label.material as THREE.SpriteMaterial,
      )
      for (const tex of [(icon.material as THREE.SpriteMaterial).map, (label.material as THREE.SpriteMaterial).map]) {
        if (tex) disposables.push(tex)
      }
    }

    // ---- Vòng render theo nhu cầu ----
    let inViewport = true
    let wasInViewport = false
    let ioSeen = false
    let buildDone = false
    let fullRatio = false
    // Xoay tự động chỉ bắt đầu khi cảnh dựng xong (runBuildStep): lúc mới mở
    // trang CPU dành cho dựng cảnh + API trạng thái, xoay sớm chỉ tranh CPU
    // với hai việc đó và kéo dài đuôi quán tính vào lúc trang đã yên.
    let rotateUntil = 0
    // Người dùng đang kéo/chụm/cuộn (controls 'start'..'end'): frame() bỏ
    // trần 24fps trong lúc này để kéo mượt (V6-4).
    let interacting = false
    let pulseUntil = 0
    let lastFrameAt = 0
    let lastUpdateAt = performance.now()
    let lastSelected = selectedRef.current
    const lastCamPos = camera.position.clone()

    const pollGpuReady = (): boolean => {
      if (gpuReady) return true
      const gl = renderer!.getContext() as WebGL2RenderingContext
      const status = gpuFence ? gl.clientWaitSync(gpuFence, 0, 0) : gl.ALREADY_SIGNALED
      if (status === gl.ALREADY_SIGNALED || status === gl.CONDITION_SATISFIED) {
        gpuReady = true
        if (gpuFence) gl.deleteSync(gpuFence)
        gpuFence = null
        return true
      }
      return false
    }
    const schedule = () => {
      if (!raf && !cancelled && !document.hidden && inViewport) raf = requestAnimationFrame(frame)
    }
    const stopLoop = () => {
      cancelAnimationFrame(raf)
      raf = 0
    }
    const frame = () => {
      raf = 0
      if (cancelled || document.hidden || !inViewport || !renderer || !controls) return
      // Chưa vẽ canvas khi GPU còn hâm nóng: runBuildStep hỏi fence mỗi
      // khung và sẽ schedule lại khi GPU sẵn sàng.
      if (!pollGpuReady()) return
      const now = performance.now()
      // Trần 24fps chỉ cho xoay tự động/nhấp halo (chuyển động chậm). Người
      // dùng đang kéo/chụm/cuộn thì bỏ trần: kéo ở 24fps thấy giật rõ trên
      // màn 60Hz+ (V6-4). Hết tương tác, đuôi quán tính quay lại 24fps —
      // idle không đổi (vòng render vẫn dừng hẳn khi cảnh yên).
      if (!interacting && now - lastFrameAt < FRAME_MS - 1) {
        raf = requestAnimationFrame(frame)
        return
      }
      lastFrameAt = now
      if (selectedRef.current !== lastSelected) {
        lastSelected = selectedRef.current
        pulseUntil = now + PULSE_MS
      }
      controls.autoRotate = now < rotateUntil
      // deltaTime: tốc độ xoay tự động tính theo thời gian thật, không phụ
      // thuộc trần khung hình 24fps (không truyền thì xoay chậm đi 60/24 lần).
      const dt = Math.min(0.1, (now - lastUpdateAt) / 1000)
      lastUpdateAt = now
      const movedRaw = controls.update(dt)
      // Camera fit (V6-1): khoảng cách sau update lệch khỏi mốc fit nghĩa là
      // người dùng vừa cuộn/chụm phóng (xoay không đổi khoảng cách) — từ đó
      // fit nhường quyền điều khiển khoảng cách. Còn đang theo fit thì tính
      // lại theo hướng nhìn hiện tại để cảnh luôn lấp khung + giữa khung
      // trong lúc xoay (tự xoay/kéo xoay đều qua đây); fit là hàm thuần của
      // hướng nhìn + aspect nên cảnh đứng yên thì kết quả không đổi, vòng
      // render vẫn dừng như cũ nhờ cổng camDist bên dưới.
      if (framed && fitDistance > 0) {
        const distNow = camera.position.distanceTo(controls.target)
        dollyDrift += distNow - fitDistance
        if (Math.abs(dollyDrift) > Math.max(0.02, fitDistance * 0.01)) {
          framed = false
          // Áp phần phóng đã tích lũy (các khung trước bị fit kéo về mốc).
          const dirNow = camera.position.clone().sub(controls.target).normalize()
          camera.position.copy(controls.target).addScaledVector(dirNow, fitDistance + dollyDrift)
          dollyDrift = 0
        }
      }
      if (framed) applyFit()
      // Đuôi quán tính damping decay theo (1-dampingFactor)^n: camera còn
      // nhích dưới ngưỡng nhìn thấy trong nhiều khung nữa. Dưới ngưỡng dịch
      // chuyển này coi như đã dừng — vẽ khung cuối rồi nghỉ, không đốt CPU
      // vì chuyển động không nhìn thấy được (tương tác lại sẽ áp nốt phần
      // dư, không nhận ra).
      const camDist = camera.position.distanceTo(lastCamPos)
      lastCamPos.copy(camera.position)
      const moved = movedRaw && (controls.autoRotate || camDist > 0.012)
      const pulsing = controls.autoRotate || moved || now < pulseUntil
      // Nhấn mạnh node đang chọn: halo nhấp nhẹ khi cảnh đang chuyển động;
      // khi cảnh đứng yên, halo giữ mức sáng cố định (không vẽ lại chỉ vì nhấp).
      const t = now / 1000
      for (const [id, parts] of nodes) {
        parts.haloMat.opacity = id === selectedRef.current ? (pulsing ? 0.35 + 0.15 * Math.sin(t * 3) : 0.35) : 0.22
      }
      renderer.render(scene, camera)
      if (controls.autoRotate || moved || now < pulseUntil) schedule()
      else if (!fullRatio) {
        // Cảnh đã yên lần đầu: khôi phục tỉ lệ pixel đầy đủ và vẽ một khung
        // sắc nét cuối (lúc dựng + xoay vẽ ở tỉ lệ 1 cho rẻ). Đi qua
        // applySize(true) thay vì setSize trần để aspect/projection cũng
        // được cập nhật nếu container đã đổi kích thước trong lúc dựng cảnh
        // (V6-2: setSize trần cũ giữ aspect cũ tới lần ResizeObserver sau).
        fullRatio = true
        renderer.setPixelRatio(Math.min(window.devicePixelRatio, 1.5))
        applySize(true)
        schedule()
      }
    }
    // ---- Cập nhật tại chỗ khi dữ liệu đổi (poll trạng thái / cạnh mới) ----
    const applyData = () => {
      for (const s of servicesRef.current) {
        const parts = nodes.get(s.id)
        if (!parts) continue
        const color = new THREE.Color(STATUS_COLOR[s.status])
        parts.ringMat.color.copy(color)
        parts.haloMat.color.copy(color)
      }
      const edgeKey = edgesRef.current.map((e) => `${e.from}>${e.to}`).join('|')
      if (edgeKey !== builtEdgeKey) buildEdges()
      schedule()
    }
    let labelSelectedId = selectedRef.current
    const applySelection = () => {
      // Nhãn của node vừa chọn/bỏ chọn vẽ lại (đậm + trắng khi đang chọn)
      // để trạng thái chọn đọc rõ như bản dựng lại toàn cảnh trước đây.
      // Chỉ 2 nhãn đổi trạng thái nên chỉ vẽ lại đúng 2 nhãn đó.
      const prev = labelSelectedId
      labelSelectedId = selectedRef.current
      for (const [id, parts] of nodes) {
        const selected = id === selectedRef.current
        if (selected === (id === prev)) continue
        const label = makeLabelSprite(parts.labelText, selected)
        label.position.y = LABEL_Y
        label.userData.serviceId = id
        const idx = pickables.indexOf(parts.label)
        if (idx >= 0) pickables[idx] = label
        parts.group.remove(parts.label)
        ;(parts.label.material as THREE.SpriteMaterial).map?.dispose()
        ;(parts.label.material as THREE.SpriteMaterial).dispose()
        parts.group.add(label)
        parts.label = label
        disposables.push(label.material as THREE.SpriteMaterial)
        const tex = (label.material as THREE.SpriteMaterial).map
        if (tex) disposables.push(tex)
      }
      if (prev !== selectedRef.current) pulseUntil = performance.now() + PULSE_MS
      schedule()
    }
    bridge.current = { applyData, applySelection }

    // ---- Dựng cảnh tăng dần: cạnh trước, node theo đợt 4, mỗi đợt một
    // khung hình để việc dựng không dồn thành một longtask. Chỉ vẽ khi dựng
    // xong: mỗi lần vẽ canvas là một lần composite chờ GPU (ReadPixels) vài
    // trăm ms trên máy yếu, vẽ sau mỗi đợt làm trang chậm "ổn định" dù dữ
    // liệu đã về (đo Việc 8) — bản đồ hiện trọn một lần thay vì hiện dần.
    const buildSteps: (() => void)[] = [
      () => buildEdges(),
    ]
    const initial = servicesRef.current
    for (let i = 0; i < initial.length; i += 4) {
      const batch = initial.slice(i, i + 4)
      // Dựng node theo trạng thái MỚI NHẤT lúc bước dựng chạy, không theo
      // ảnh chụp `initial` lúc effect bắt đầu: dữ liệu trạng thái về giữa
      // lúc dựng (API nhanh hơn dựng cảnh) mà dựng theo ảnh chụp cũ thì
      // node giữ màu xám "chưa rõ" dù applyData đã bắn trong lúc dựng —
      // applyData bỏ qua node chưa dựng nên không ai sửa lại (Pha 2 vòng 3:
      // tải nhanh cho canvas 0 pixel màu trạng thái, tải chậm thì đúng).
      buildSteps.push(() =>
        batch.forEach((b) => buildNode(servicesRef.current.find((x) => x.id === b.id) ?? b)),
      )
    }
    const runBuildStep = () => {
      // raf dùng chung với vòng frame: callback này đã tiêu thụ id của nó,
      // không xóa thì schedule() tưởng còn khung đang chờ và không bao giờ
      // khởi động vòng render sau khi dựng xong.
      raf = 0
      if (cancelled) return
      if (!pollGpuReady()) {
        raf = requestAnimationFrame(runBuildStep)
        return
      }
      if (renderer && !renderer.domElement.parentElement) {
        el.appendChild(renderer.domElement)
        applySize()
      }
      const finishBuild = () => {
        buildDone = true
        // Đồng bộ màu/cạnh theo dữ liệu mới nhất trước khung hình đầu:
        // applyData bắn trong lúc dựng chỉ chạm được node đã dựng, phần
        // còn lại phải nhận trạng thái hiện tại ở đây (xem buildSteps).
        applyData()
        schedule()
        // Ân hạn xoay bắt đầu trễ 800ms: khung hình xoay đầu tiên chờ GPU
        // vài trăm ms trên máy yếu, xoay ngay lúc dựng xong làm trang chậm
        // "ổn định" dù dữ liệu + bản đồ đã sẵn sàng (đo Việc 8). Bản đồ
        // hiện trọn trước, xoay ngay sau đó; người dùng kéo/chạm trước thì
        // onInteractStart hủy hẹn giờ này.
        resumeTimer = window.setTimeout(() => {
          rotateUntil = performance.now() + ROTATE_GRACE_MS
          schedule()
        }, 800)
      }
      const step = buildSteps.shift()
      if (!step) {
        finishBuild()
        return
      }
      step()
      if (buildSteps.length) raf = requestAnimationFrame(runBuildStep)
      else finishBuild()
    }

    // ---- Tương tác ----
    const raycaster = new THREE.Raycaster()
    const pointer = new THREE.Vector2()
    let downX = 0
    let downY = 0
    // Chụm 2 ngón (zoom cảm ứng) kết thúc bằng pointerup của ngón đầu: nếu
    // không chặn, ngón đó nhả gần điểm chạm ban đầu sẽ chọn nhầm node dưới
    // ngón. Đếm pointer đang chạm; hễ từng có >1 pointer trong cùng cử chỉ
    // thì pointerup không chọn node (V6-4).
    const activePointers = new Set<number>()
    let multiTouch = false
    const pickAt = (clientX: number, clientY: number): string | undefined => {
      const rect = renderer!.domElement.getBoundingClientRect()
      pointer.set(((clientX - rect.left) / rect.width) * 2 - 1, -((clientY - rect.top) / rect.height) * 2 + 1)
      raycaster.setFromCamera(pointer, camera)
      const hit = raycaster.intersectObjects(pickables, false)[0]
      return hit?.object.userData.serviceId as string | undefined
    }
    const onPointerDown = (e: PointerEvent) => {
      activePointers.add(e.pointerId)
      if (activePointers.size > 1) multiTouch = true
      downX = e.clientX
      downY = e.clientY
    }
    const onPointerUp = (e: PointerEvent) => {
      activePointers.delete(e.pointerId)
      const wasMultiTouch = multiTouch
      if (activePointers.size === 0) multiTouch = false
      // Chỉ ngưỡng dịch chuyển phân biệt bấm/kéo: bỏ ngưỡng thời gian 500ms
      // cũ — nhấn giữ lâu hơn 500ms rồi nhả đúng trên node vẫn là bấm chọn
      // (tia chọn bắn tại điểm nhả nên kéo vòng về chỗ cũ vẫn chọn đúng
      // node dưới con trỏ).
      if (wasMultiTouch || Math.hypot(e.clientX - downX, e.clientY - downY) > 6) return
      const id = pickAt(e.clientX, e.clientY)
      if (id) onSelectRef.current(id)
    }
    const onPointerCancel = (e: PointerEvent) => {
      activePointers.delete(e.pointerId)
      if (activePointers.size === 0) multiTouch = false
    }
    let hoverCursor = ''
    const onPointerMove = (e: PointerEvent) => {
      // Chuột còn hoạt động trên bản đồ: giữ xoay tiếp (người dùng đang xem).
      // Đang kéo thì không gia hạn: onInteractStart đã tắt xoay, gia hạn ở
      // đây làm cảnh tự trôi tiếp ngay khi vừa thả chuột.
      if (!interacting) {
        const until = performance.now() + ROTATE_HOVER_MS
        if (until > rotateUntil) rotateUntil = until
      }
      // Con trỏ pointer khi hover trúng node (đĩa/viền/halo/biểu tượng/nhãn)
      // để người dùng thấy bấm được; raycast 55 vật thể rẻ hơn một khung vẽ.
      if (e.pointerType !== 'touch' && !interacting) {
        const cursor = pickAt(e.clientX, e.clientY) ? 'pointer' : ''
        if (cursor !== hoverCursor) {
          hoverCursor = cursor
          renderer!.domElement.style.cursor = cursor
        }
      }
      schedule()
    }
    const onPointerLeave = () => {
      hoverCursor = ''
      renderer!.domElement.style.cursor = ''
    }
    const onInteractStart = () => {
      interacting = true
      if (controls) controls.autoRotate = false
      rotateUntil = 0
      window.clearTimeout(resumeTimer)
      schedule()
    }
    const onInteractEnd = () => {
      interacting = false
      // Cảnh đứng yên ngay sau khi thả (chỉ còn đuôi quán tính tắt dần);
      // xoay tự động chỉ quay lại sau 6s không tương tác như thiết kế cũ.
      rotateUntil = 0
      resumeTimer = window.setTimeout(() => {
        rotateUntil = performance.now() + ROTATE_GRACE_MS
        schedule()
      }, 6000)
      schedule()
    }
    renderer.domElement.addEventListener('pointerdown', onPointerDown)
    renderer.domElement.addEventListener('pointerup', onPointerUp)
    renderer.domElement.addEventListener('pointercancel', onPointerCancel)
    renderer.domElement.addEventListener('pointermove', onPointerMove)
    renderer.domElement.addEventListener('pointerleave', onPointerLeave)
    controls.addEventListener('start', onInteractStart)
    controls.addEventListener('end', onInteractEnd)

    // ---- Kích thước canvas bám container (V6-2 sở hữu khối này) ----
    // applySize là điểm duy nhất ghi kích thước buffer + camera.aspect.
    // V6-1 (camera fit) móc onAspectChanged ở cuối applySize (sau
    // updateProjectionMatrix): khối này chỉ gọi móc, việc sửa
    // camera.position/target nằm trong khối fit của V6-1 ở trên.
    let lastW = 0
    let lastH = 0
    let resizeRaf = 0
    const applySize = (force = false) => {
      const w = Math.round(el.clientWidth)
      const h = Math.round(el.clientHeight)
      if (!w || !h || !renderer) return
      // Kích thước không đổi thì setSize chỉ cấp phát lại buffer + xóa
      // canvas vô ích; force dùng khi tỉ lệ pixel đổi (buffer phải cấp
      // phát lại dù kích thước CSS giữ nguyên).
      if (!force && w === lastW && h === lastH) return
      lastW = w
      lastH = h
      renderer.setSize(w, h, false)
      camera.aspect = w / h
      camera.updateProjectionMatrix()
      onAspectChanged()
      schedule()
    }
    // ResizeObserver bắn liên tục khi kéo đổi cỡ cửa sổ (và chiều cao khung
    // nay đổi theo bề rộng qua aspect-ratio nên mỗi lần bắn đổi cả hai
    // chiều): gom các lần bắn trong cùng một khung hình thành một
    // applySize ở rAF kế tiếp. Trong lúc chờ, CSS canvas 100%×100% đã kéo
    // khung hình cũ theo container nên cảnh bám sát ngay, buffer sắc nét
    // theo sau tối đa một khung hình.
    const resize = () => {
      if (resizeRaf) return
      resizeRaf = requestAnimationFrame(() => {
        resizeRaf = 0
        applySize()
      })
    }
    applySize()
    const observer = new ResizeObserver(resize)
    observer.observe(el)
    // Đổi tỉ lệ pixel thiết bị (zoom trình duyệt, kéo cửa sổ sang màn hình
    // khác) không làm ResizeObserver bắn khi kích thước CSS không đổi:
    // nghe matchMedia resolution để cấp phát lại buffer đúng tỉ lệ, nếu
    // không canvas mờ tới lần đổi kích thước sau. Chỉ áp khi đã khôi phục
    // tỉ lệ đầy đủ (fullRatio) — lúc dựng cảnh tỉ lệ 1 là cố ý (Việc 8).
    let dprMq: MediaQueryList | null = null
    const onDprChange = () => {
      if (fullRatio && renderer) {
        renderer.setPixelRatio(Math.min(window.devicePixelRatio, 1.5))
        applySize(true)
      }
      watchDpr()
    }
    const watchDpr = () => {
      dprMq?.removeEventListener('change', onDprChange)
      dprMq = window.matchMedia(`(resolution: ${window.devicePixelRatio}dppx)`)
      dprMq.addEventListener('change', onDprChange)
    }
    watchDpr()

    // Tạm dừng vòng render khi tab ẩn hoặc canvas ngoài viewport; quay lại
    // thì vẽ ngay một khung + xoay tiếp trong cửa sổ ân hạn ngắn.
    const onVisibility = () => {
      if (document.hidden) stopLoop()
      else {
        // rAF gom resize không chạy khi tab ẩn: container có thể đã đổi cỡ
        // trong lúc ẩn, áp kích thước ngay trước khi vẽ khung quay lại
        // (applySize tự bỏ qua nếu kích thước không đổi).
        applySize()
        rotateUntil = Math.max(rotateUntil, performance.now() + 3000)
        schedule()
      }
    }
    document.addEventListener('visibilitychange', onVisibility)
    const io = new IntersectionObserver(
      (entries) => {
        inViewport = entries.some((e) => e.isIntersecting)
        if (inViewport) {
          // Chỉ gia hạn xoay khi thật sự quay lại viewport sau khi đã ra
          // ngoài: lần báo đầu tiên lúc mount không phải "quay lại" (ân hạn
          // mở trang do runBuildStep đặt khi dựng xong).
          if (ioSeen && !wasInViewport && buildDone) rotateUntil = Math.max(rotateUntil, performance.now() + 3000)
          schedule()
        } else stopLoop()
        wasInViewport = inViewport
        ioSeen = true
      },
      { threshold: 0.05 },
    )
    io.observe(el)

    raf = requestAnimationFrame(runBuildStep)

    return () => {
      cancelled = true
      bridge.current = null
      stopLoop()
      if (gpuFence && renderer) {
        (renderer.getContext() as WebGL2RenderingContext).deleteSync(gpuFence)
        gpuFence = null
      }
      window.clearTimeout(resumeTimer)
      cancelAnimationFrame(resizeRaf)
      dprMq?.removeEventListener('change', onDprChange)
      observer.disconnect()
      io.disconnect()
      document.removeEventListener('visibilitychange', onVisibility)
      controls?.removeEventListener('start', onInteractStart)
      controls?.removeEventListener('end', onInteractEnd)
      controls?.dispose()
      renderer?.domElement.removeEventListener('pointerdown', onPointerDown)
      renderer?.domElement.removeEventListener('pointerup', onPointerUp)
      renderer?.domElement.removeEventListener('pointercancel', onPointerCancel)
      renderer?.domElement.removeEventListener('pointermove', onPointerMove)
      renderer?.domElement.removeEventListener('pointerleave', onPointerLeave)
      for (const d of disposables) d.dispose()
      for (const d of edgeDisposables) d.dispose()
      renderer?.dispose()
      // Trả WebGL context ngay: dispose() không hủy context, phiên dài vào/
      // ra trang 3D nhiều lần sẽ tích lũy context sống làm chậm dần mọi
      // lần dựng cảnh sau (đo Việc 8).
      renderer?.forceContextLoss()
      renderer?.domElement.remove()
    }
    // Cảnh dựng 1 lần; dữ liệu mới (poll 30s, cạnh về sau) cập nhật tại chỗ
    // qua bridge ở effect dưới — không dựng lại cảnh, camera không bị reset.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // Trạng thái node / danh sách cạnh đổi → đổi màu viền + vẽ lại đường nối tại chỗ.
  const statusKey = services.map((s) => `${s.id}:${s.status}`).join('|')
  const edgeKey = edges.map((e) => `${e.from}>${e.to}`).join('|')
  useEffect(() => {
    bridge.current?.applyData()
  }, [statusKey, edgeKey])

  // Đổi node đang chọn → vẽ lại nhãn đậm/trắng + nhấp halo 2s.
  useEffect(() => {
    bridge.current?.applySelection()
  }, [selectedId])

  if (failed) {
    return (
      <Box p="md">
        <Text size="sm" c="red">
          {t('monitor.map.failed-3d', { error: failed })}
        </Text>
    </Box>
    )
  }
  return <div ref={holder} className="monitor-map-3d" aria-label={t('monitor.map.aria-3d')} />
}
