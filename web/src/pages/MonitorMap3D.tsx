// Bản đồ node 3D của trang Giám sát: 11 dịch vụ là đĩa tròn nền tối, viền phát
// sáng theo màu trạng thái; đường nối BE trả về (indigo #6c6ce5, opacity 0,55)
// kèm chấm sáng chạy dọc. Kéo xoay/phóng bằng chuột + cảm ứng (OrbitControls);
// tự xoay chậm khi không thao tác. Bấm 1 node → onSelect(id).
import * as THREE from 'three'
import { OrbitControls } from 'three/addons/controls/OrbitControls.js'
import { useEffect, useRef, useState } from 'react'
import { Box, Text } from '@mantine/core'
import { STATUS_COLOR, type ServiceEdge, type ServiceIcon, type ServiceNode } from './Monitor.api'

const LINK_COLOR = 0x6c6ce5
const DISC_RADIUS = 0.55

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
  sprite.scale.set(0.72, 0.72, 1)
  return sprite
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
  canvas.height = 56
  const ctx = canvas.getContext('2d')
  if (ctx) {
    ctx.font = font
    ctx.textAlign = 'center'
    ctx.textBaseline = 'middle'
    ctx.fillStyle = selected ? '#ffffff' : '#d5d5e0'
    ctx.fillText(text, width / 2, 30)
  }
  const tex = new THREE.CanvasTexture(canvas)
  tex.colorSpace = THREE.SRGBColorSpace
  const sprite = new THREE.Sprite(new THREE.SpriteMaterial({ map: tex, transparent: true, depthWrite: false }))
  const unit = 0.011
  sprite.scale.set(width * unit, 56 * unit, 1)
  return sprite
}

export default function MonitorMap3D({
  services,
  edges,
  selectedId,
  onSelect,
}: {
  services: ServiceNode[]
  /** Cạnh BE trả về ([] = chưa có dữ liệu cạnh: vẽ node không có đường nối). */
  edges: ServiceEdge[]
  selectedId: string | null
  onSelect: (id: string) => void
}) {
  const holder = useRef<HTMLDivElement>(null)
  const [failed, setFailed] = useState<string | null>(null)
  const servicesRef = useRef(services)
  servicesRef.current = services
  const selectedRef = useRef(selectedId)
  selectedRef.current = selectedId
  const onSelectRef = useRef(onSelect)
  onSelectRef.current = onSelect

  useEffect(() => {
    const el = holder.current
    if (!el) return
    let renderer: THREE.WebGLRenderer | null = null
    let controls: OrbitControls | null = null
    let raf = 0
    let resumeTimer = 0
    const disposables: { dispose(): void }[] = []
    try {
      renderer = new THREE.WebGLRenderer({ antialias: true })
    } catch (e) {
      setFailed(e instanceof Error ? e.message : String(e))
      return
    }
    renderer.setClearColor(0x070709, 1)
    renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2))
    el.appendChild(renderer.domElement)
    const scene = new THREE.Scene()
    scene.background = new THREE.Color(0x070709)
    const camera = new THREE.PerspectiveCamera(45, 1, 0.1, 100)
    camera.position.set(0, 10.5, 11.5)
    controls = new OrbitControls(camera, renderer.domElement)
    controls.target.set(0, 0, 0.4)
    controls.enableDamping = true
    controls.enablePan = false
    controls.minDistance = 6
    controls.maxDistance = 26
    controls.maxPolarAngle = Math.PI / 2.6
    controls.autoRotate = true
    controls.autoRotateSpeed = 0.55
    controls.update()

    const byId = new Map(servicesRef.current.map((s) => [s.id, s]))
    const pickables: THREE.Object3D[] = []
    const nodeGroups = new Map<string, THREE.Group>()
    for (const s of servicesRef.current) {
      const group = new THREE.Group()
      group.position.set(s.x, 0, s.z)
      const color = new THREE.Color(STATUS_COLOR[s.status])
      const disc = new THREE.Mesh(
        new THREE.CircleGeometry(DISC_RADIUS, 48),
        new THREE.MeshBasicMaterial({ color: 0x17171d }),
      )
      disc.rotation.x = -Math.PI / 2
      disc.userData.serviceId = s.id
      const ring = new THREE.Mesh(
        new THREE.RingGeometry(DISC_RADIUS, DISC_RADIUS + 0.13, 48),
        new THREE.MeshBasicMaterial({ color, transparent: true, opacity: 0.95, side: THREE.DoubleSide }),
      )
      ring.rotation.x = -Math.PI / 2
      ring.position.y = 0.01
      const halo = new THREE.Mesh(
        new THREE.RingGeometry(DISC_RADIUS + 0.13, DISC_RADIUS + 0.34, 48),
        new THREE.MeshBasicMaterial({ color, transparent: true, opacity: 0.22, side: THREE.DoubleSide }),
      )
      halo.rotation.x = -Math.PI / 2
      halo.position.y = 0.01
      const icon = makeIconSprite(s.icon, '#e8e8f2')
      icon.position.y = 0.14
      icon.userData.serviceId = s.id
      const label = makeLabelSprite(s.label, selectedRef.current === s.id)
      label.position.y = -1.0
      label.userData.serviceId = s.id
      group.add(disc, ring, halo, icon, label)
      group.userData.disc = disc
      group.userData.ring = ring
      group.userData.halo = halo
      group.userData.label = label
      group.userData.serviceId = s.id
      scene.add(group)
      nodeGroups.set(s.id, group)
      pickables.push(disc, icon, label)
      disposables.push(
        disc.geometry,
        (disc.material as THREE.Material),
        ring.geometry,
        (ring.material as THREE.Material),
        halo.geometry,
        (halo.material as THREE.Material),
        (icon.material as THREE.SpriteMaterial),
        (label.material as THREE.SpriteMaterial),
      )
      for (const tex of [(icon.material as THREE.SpriteMaterial).map, (label.material as THREE.SpriteMaterial).map]) {
        if (tex) disposables.push(tex)
      }
    }

    // Đường nối BE trả về: ống trụ indigo #6c6ce5, opacity 0,55 — thấy rõ trên nền đen.
    const dots: { mesh: THREE.Mesh; a: THREE.Vector3; b: THREE.Vector3; t: number; speed: number; dir: number }[] = []
    for (const [index, edge] of edges.entries()) {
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
      scene.add(tube)
      disposables.push(geo, mat)
      const dot = new THREE.Mesh(
        new THREE.SphereGeometry(0.11, 16, 16),
        new THREE.MeshBasicMaterial({ color: 0xffffff }),
      )
      scene.add(dot)
      disposables.push(dot.geometry, dot.material as THREE.Material)
      dots.push({ mesh: dot, a: va, b: vb, t: (index % 5) / 5, speed: 0.12 + (index % 3) * 0.03, dir: 1 })
    }

    const raycaster = new THREE.Raycaster()
    const pointer = new THREE.Vector2()
    let downX = 0
    let downY = 0
    let downAt = 0
    const onPointerDown = (e: PointerEvent) => {
      downX = e.clientX
      downY = e.clientY
      downAt = Date.now()
    }
    const onPointerUp = (e: PointerEvent) => {
      if (Math.hypot(e.clientX - downX, e.clientY - downY) > 6 || Date.now() - downAt > 500) return
      const rect = renderer!.domElement.getBoundingClientRect()
      pointer.set(((e.clientX - rect.left) / rect.width) * 2 - 1, -((e.clientY - rect.top) / rect.height) * 2 + 1)
      raycaster.setFromCamera(pointer, camera)
      const hit = raycaster.intersectObjects(pickables, false)[0]
      const id = hit?.object.userData.serviceId as string | undefined
      if (id) onSelectRef.current(id)
    }
    const onInteractStart = () => {
      if (controls) controls.autoRotate = false
      window.clearTimeout(resumeTimer)
    }
    const onInteractEnd = () => {
      resumeTimer = window.setTimeout(() => {
        if (controls) controls.autoRotate = true
      }, 6000)
    }
    renderer.domElement.addEventListener('pointerdown', onPointerDown)
    renderer.domElement.addEventListener('pointerup', onPointerUp)
    controls.addEventListener('start', onInteractStart)
    controls.addEventListener('end', onInteractEnd)

    const resize = () => {
      const w = el.clientWidth
      const h = el.clientHeight
      if (!w || !h || !renderer) return
      renderer.setSize(w, h, false)
      camera.aspect = w / h
      camera.updateProjectionMatrix()
    }
    resize()
    const observer = new ResizeObserver(resize)
    observer.observe(el)

    const clock = new THREE.Clock()
    const animate = () => {
      raf = requestAnimationFrame(animate)
      const dt = Math.min(clock.getDelta(), 0.1)
      for (const d of dots) {
        d.t += dt * d.speed * d.dir
        if (d.t > 1) d.t = 0
        if (d.t < 0) d.t = 1
        d.mesh.position.lerpVectors(d.a, d.b, d.t)
        d.mesh.position.y = 0.05
      }
      // Nhấn mạnh node đang chọn: halo nhấp nhẹ.
      for (const [id, group] of nodeGroups) {
        const halo = group.userData.halo as THREE.Mesh
        const mat = halo.material as THREE.MeshBasicMaterial
        mat.opacity = id === selectedRef.current ? 0.35 + 0.15 * Math.sin(clock.elapsedTime * 3) : 0.22
      }
      controls?.update()
      renderer?.render(scene, camera)
    }
    animate()

    return () => {
      cancelAnimationFrame(raf)
      window.clearTimeout(resumeTimer)
      observer.disconnect()
      controls?.removeEventListener('start', onInteractStart)
      controls?.removeEventListener('end', onInteractEnd)
      controls?.dispose()
      renderer?.domElement.removeEventListener('pointerdown', onPointerDown)
      renderer?.domElement.removeEventListener('pointerup', onPointerUp)
      for (const d of disposables) d.dispose()
      renderer?.dispose()
      renderer?.domElement.remove()
    }
    // Scene dựng 1 lần theo dữ liệu lúc mở trang; dữ liệu mới (poll 30s) đi qua
    // update ở Monitor.tsx bằng cách remount khi services thay đổi trạng thái.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  if (failed) {
    return (
      <Box p="md">
        <Text size="sm" c="red">
          Không mở được bản đồ 3D ({failed}) — dùng bản đồ 2D bên dưới.
        </Text>
      </Box>
    )
  }
  return <div ref={holder} className="monitor-map-3d" aria-label="Bản đồ sức khỏe hệ thống 3D" />
}
