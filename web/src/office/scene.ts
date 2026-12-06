// The 3D office of the Overview tab, drawn with three.js from simple shapes (no model files): one desk
// and robot per worker, the lead agent's desk in front, a bookshelf for the
// knowledge store, a workbench for the tool store, and the queue of waiting
// tasks by the door — nine pedestals with the five created workers, joined by
// star bridges from the lead desk to each of the other eight. The gateway has
// no pedestal here: its status lives in the info tab beside the office. The
// info box above each worker and the lead shows the task it is doing, and a
// worker box carries a quota bar at the bottom when the back end returns a
// real used/max pair; the queue box lists the waiting tasks, cut short. A
// model request flies from the lead desk to the worker that answered it.
import * as THREE from 'three'
import { OrbitControls } from 'three/addons/controls/OrbitControls.js'
import { translate } from '../i18n'
import type { QuotaBar } from '../pages/Overview.api'
import { disposeSprite, labelSize, makeLabel, sizeLabel, type Line } from './labels'

export type WorkerState = 'idle' | 'busy' | 'starting' | 'off' | 'error'
export type WorkerView = {
  id: string
  type: string
  state: WorkerState
  stateLabel: string
  model: string
  running: number
  slots: number
  /** The task this worker is doing now (goal, step folded in), or null. */
  task: string | null
  /** Real used/max quota for the bar at the bottom of the info box, or null
   *  when the back end gives no quota (no bar, never a made-up one). */
  quota: QuotaBar | null
}
export type TaskView = { id: string; goal: string; worker: string | null; step: string | null }
export type OfficeState = {
  workers: WorkerView[]
  tasks: TaskView[]
  chatBusy: boolean
  /** The lead agent's own current task (a task with no worker yet), or null. */
  leadTask: string | null
  dark: boolean
}
export type Pick = { kind: 'worker' | 'task' | 'lead' | 'knowledge' | 'tool' | 'queue'; id: string }
// Mọi chuỗi hiển thị trong scene 3D — do component React truyền vào (đã dịch
// qua `overview.*`); scene không tự hard-code chuỗi UI, không tự đọc ngôn ngữ.
export type OfficeLabels = {
  moreTasks: (n: number) => string
  aria: string
  queueTip: string
  workerTip: string
  runningSuffix: (running: number, slots: number) => string
  leadTip: string
  leadName: string
  answering: string
  waiting: string
  queueName: string
  queueWaiting: (n: number) => string
  queueEmpty: string
  knowledgeName: string
  knowledgeTip: string
  toolName: string
  toolTip: string
  /** "12,5 / 30 GPU-giờ/tuần" under a worker's quota bar. */
  quotaText: (q: QuotaBar) => string
}
type Handlers = { onPick: (pick: Pick) => void; onHover: (tip: string | null, x: number, y: number) => void; labels: OfficeLabels }

const STATE_COLOR: Record<WorkerState, number> = {
  idle: 0x20c997,
  busy: 0x5c7cfa,
  starting: 0xfab005,
  off: 0x868e96,
  error: 0xfa5252,
}
// Darker shades for text on the light theme's white labels.
const STATE_TEXT_LIGHT: Record<WorkerState, number> = {
  idle: 0x099268,
  busy: 0x3b5bdb,
  starting: 0xd9480f,
  off: 0x495057,
  error: 0xe03131,
}
const TYPE_COLOR: Record<string, number> = { kaggle: 0x22b8cf, openai: 0x51cf66, anthropic: 0xff922b, runpod: 0xcc5de8 }
const LEAD_COLOR = 0x9775fa
const LEAD_POS = new THREE.Vector3(0, 0, 4.6)
const LABEL_Y = 2.1 // labels sit just above a robot's antenna
const COMPACT_WIDTH = 640 // narrower than this (phones): smaller labels, no model line
const QUEUE_LIST_MAX = 3 // waiting tasks named in the queue box; the rest fold into "+n nữa"

type Shared = {
  desk: THREE.Material
  metal: THREE.Material
  chair: THREE.Material
  dark: THREE.Material
  eye: THREE.Material
  boxGeo: THREE.BoxGeometry
}

function mesh(geo: THREE.BufferGeometry, mat: THREE.Material, shadows: boolean): THREE.Mesh {
  const m = new THREE.Mesh(geo, mat)
  m.castShadow = shadows
  m.receiveShadow = shadows
  return m
}

function box(shared: Shared, w: number, h: number, d: number, mat: THREE.Material, shadows: boolean): THREE.Mesh {
  const m = mesh(shared.boxGeo, mat, shadows)
  m.scale.set(w, h, d)
  return m
}

/** One desk with its robot: a worker, or the lead agent. */
class Station {
  group = new THREE.Group()
  robot = new THREE.Group()
  head: THREE.Mesh
  bulb: THREE.Mesh
  ring: THREE.Mesh
  stripe: THREE.Mesh
  hit: THREE.Mesh
  label: THREE.Sprite | null = null
  labelKey = ''
  zzz: THREE.Sprite | null = null
  state: WorkerState = 'idle'
  phase = Math.random() * 10
  private bulbMat: THREE.MeshStandardMaterial
  private ringMat: THREE.MeshBasicMaterial
  private stripeMat: THREE.MeshStandardMaterial
  private bodyMat: THREE.MeshStandardMaterial

  constructor(
    readonly pick: Pick,
    color: number,
    shared: Shared,
    shadows: boolean,
    wide = false,
  ) {
    const g = this.group
    const deskW = wide ? 2.8 : 2.2
    const top = box(shared, deskW, 0.08, 1.1, shared.desk, shadows)
    top.position.set(0, 0.78, 0)
    g.add(top)
    for (const [x, z] of [
      [-deskW / 2 + 0.1, -0.45],
      [deskW / 2 - 0.1, -0.45],
      [-deskW / 2 + 0.1, 0.45],
      [deskW / 2 - 0.1, 0.45],
    ]) {
      const leg = box(shared, 0.07, 0.76, 0.07, shared.metal, shadows)
      leg.position.set(x, 0.38, z)
      g.add(leg)
    }
    // Monitor: its screen faces the robot; its back, which the camera sees, carries a strip in the state colour.
    const monitor = box(shared, 1.0, 0.6, 0.06, shared.dark, shadows)
    monitor.position.set(0, 1.18, -0.05)
    g.add(monitor)
    const stand = box(shared, 0.08, 0.3, 0.08, shared.metal, shadows)
    stand.position.set(0, 0.95, -0.05)
    g.add(stand)
    this.stripeMat = new THREE.MeshStandardMaterial({ color: 0x000000, emissive: STATE_COLOR.idle, emissiveIntensity: 0.9 })
    this.stripe = box(shared, 0.86, 0.06, 0.02, this.stripeMat, false)
    this.stripe.position.set(0, 1.0, -0.01)
    g.add(this.stripe)
    const keyboard = box(shared, 0.7, 0.03, 0.22, shared.dark, shadows)
    keyboard.position.set(0, 0.835, -0.36)
    g.add(keyboard)
    // Chair.
    const seat = box(shared, 0.7, 0.08, 0.62, shared.chair, shadows)
    seat.position.set(0, 0.46, -0.95)
    g.add(seat)
    const back = box(shared, 0.7, 0.7, 0.08, shared.chair, shadows)
    back.position.set(0, 0.86, -1.27)
    g.add(back)
    const post = box(shared, 0.07, 0.42, 0.07, shared.metal, shadows)
    post.position.set(0, 0.21, -0.95)
    g.add(post)
    // Robot.
    this.bodyMat = new THREE.MeshStandardMaterial({ color, roughness: 0.45, metalness: 0.15 })
    const body = mesh(new THREE.CapsuleGeometry(0.27, 0.42, 6, 14), this.bodyMat, shadows)
    body.position.set(0, 0.92, 0)
    this.robot.add(body)
    this.head = mesh(new THREE.SphereGeometry(0.26, 20, 16), this.bodyMat, shadows)
    this.head.position.set(0, 1.52, 0)
    this.robot.add(this.head)
    for (const x of [-0.09, 0.09]) {
      const eye = mesh(new THREE.SphereGeometry(0.045, 10, 8), shared.eye, false)
      eye.position.set(x, 0.04, 0.23)
      this.head.add(eye)
    }
    const antenna = box(shared, 0.025, 0.2, 0.025, shared.metal, false)
    antenna.position.set(0, 0.33, 0)
    this.head.add(antenna)
    this.bulbMat = new THREE.MeshStandardMaterial({ color: 0x000000, emissive: STATE_COLOR.idle, emissiveIntensity: 1.4 })
    this.bulb = mesh(new THREE.SphereGeometry(0.07, 12, 10), this.bulbMat, false)
    this.bulb.position.set(0, 0.46, 0)
    this.head.add(this.bulb)
    this.robot.position.set(0, 0, -0.95)
    g.add(this.robot)
    // Ring on the floor, in the state colour.
    this.ringMat = new THREE.MeshBasicMaterial({ color: STATE_COLOR.idle, transparent: true, opacity: 0.75 })
    this.ring = new THREE.Mesh(new THREE.RingGeometry(wide ? 1.85 : 1.55, wide ? 2.0 : 1.7, 56), this.ringMat)
    this.ring.rotation.x = -Math.PI / 2
    this.ring.position.set(0, 0.012, -0.3)
    g.add(this.ring)
    // An invisible box that catches the pointer.
    this.hit = new THREE.Mesh(shared.boxGeo, new THREE.MeshBasicMaterial({ visible: false }))
    this.hit.scale.set(deskW + 0.4, 2.6, 2.8)
    this.hit.position.set(0, 1.3, -0.4)
    this.hit.userData.pick = pick
    g.add(this.hit)
  }

  setState(state: WorkerState, tip: string) {
    this.state = state
    const c = STATE_COLOR[state]
    this.bulbMat.emissive.setHex(c)
    this.stripeMat.emissive.setHex(c)
    this.ringMat.color.setHex(c)
    this.bodyMat.color.setHSL(...this.bodyHsl(state))
    this.hit.userData.tip = tip
  }

  private baseHsl: [number, number, number] | null = null
  private bodyHsl(state: WorkerState): [number, number, number] {
    if (!this.baseHsl) {
      const hsl = { h: 0, s: 0, l: 0 }
      this.bodyMat.color.getHSL(hsl)
      this.baseHsl = [hsl.h, hsl.s, hsl.l]
    }
    const [h, s, l] = this.baseHsl
    return state === 'off' ? [h, s * 0.15, l * 0.7] : [h, s, l]
  }

  setLabel(lines: Line[], dark: boolean, bar?: { fraction: number; color?: string; text?: string }) {
    const key = JSON.stringify([lines, dark, bar])
    if (key === this.labelKey) return
    this.labelKey = key
    if (this.label) {
      this.group.remove(this.label)
      disposeSprite(this.label)
    }
    this.label = makeLabel(lines, {
      bg: dark ? 'rgba(24,26,32,0.86)' : 'rgba(255,255,255,0.9)',
      border: dark ? 'rgba(255,255,255,0.08)' : 'rgba(0,0,0,0.08)',
      maxWidth: 180,
      dark,
      bar,
    })
    this.label.position.set(0, LABEL_Y, -0.4)
    this.label.center.set(0.5, 0)
    this.group.add(this.label)
  }

  animate(t: number, still: boolean) {
    const p = t + this.phase
    const s = this.state
    if (still) {
      this.robot.rotation.set(s === 'off' ? 0.3 : 0, 0, 0)
      return
    }
    if (s === 'busy') {
      this.head.position.y = 1.52 + Math.sin(p * 7) * 0.025
      this.robot.rotation.set(0.06 + Math.sin(p * 3.5) * 0.03, Math.sin(p * 1.3) * 0.12, 0)
      this.stripeMat.emissiveIntensity = 0.7 + 0.5 * Math.abs(Math.sin(p * 9))
      this.ringMat.opacity = 0.55 + 0.3 * Math.sin(p * 4)
      this.bulbMat.emissiveIntensity = 1.6
    } else if (s === 'starting') {
      this.robot.rotation.set(0, Math.sin(p * 2) * 0.35, 0)
      this.bulbMat.emissiveIntensity = Math.sin(p * 6) > 0 ? 2.2 : 0.3
      this.ringMat.opacity = 0.4 + 0.4 * Math.abs(Math.sin(p * 2.5))
      this.stripeMat.emissiveIntensity = 0.8
    } else if (s === 'error') {
      this.robot.rotation.set(0.15, 0, Math.sin(p * 8) * 0.05)
      this.bulbMat.emissiveIntensity = Math.sin(p * 10) > 0 ? 2.4 : 0.2
      this.ringMat.opacity = 0.8
    } else if (s === 'off') {
      this.robot.rotation.set(0.32, 0, 0.08)
      this.head.position.y = 1.5
      this.bulbMat.emissiveIntensity = 0.15
      this.stripeMat.emissiveIntensity = 0.15
      this.ringMat.opacity = 0.25
    } else {
      // Idle: a still pose. Only real work (or a worker starting or failing) moves in the office.
      this.head.position.y = 1.52
      this.robot.rotation.set(0, 0, 0)
      this.bulbMat.emissiveIntensity = 1.2
      this.stripeMat.emissiveIntensity = 0.7
      this.ringMat.opacity = 0.7
    }
  }

  /** Whether this desk moves on its own: busy, starting or failing. */
  get moving(): boolean {
    return this.state === 'busy' || this.state === 'starting' || this.state === 'error'
  }

  private zzzDark: boolean | null = null

  setSleeping(on: boolean, dark: boolean) {
    // 'z z z' không có nền: màu xám nhạt cũ (#adb5bd) chìm trên nền sáng → chế độ sáng dùng xám đậm; đổi theme lúc đang ngủ thì vẽ lại.
    if (on && (!this.zzz || this.zzzDark !== dark)) {
      if (this.zzz) {
        this.group.remove(this.zzz)
        disposeSprite(this.zzz)
      }
      this.zzz = makeLabel([{ text: 'z z z', color: dark ? '#adb5bd' : '#495057', bold: true, size: 16 }], { pad: 2, dark })
      this.zzz.position.set(0.55, 1.95, -0.95)
      this.group.add(this.zzz)
      this.zzzDark = dark
    } else if (!on && this.zzz) {
      this.group.remove(this.zzz)
      disposeSprite(this.zzz)
      this.zzz = null
      this.zzzDark = null
    }
  }
}

type Beam = { line: THREE.Line; token: THREE.Mesh; curve: THREE.QuadraticBezierCurve3; offset: number }
type Packet = { mesh: THREE.Mesh; curve: THREE.QuadraticBezierCurve3; start: number; duration: number }

/** A pedestal that is not a desk: the knowledge store (a bookshelf) and the
 *  tool store (a workbench with a gear). No info box — a name label only,
 *  fixed to the model — and a click opens its page. */
class Prop {
  group = new THREE.Group()
  label: THREE.Sprite | null = null
  labelKey = ''
  hit: THREE.Mesh

  constructor(
    readonly pick: Pick,
    accent: number,
    shared: Shared,
    shadows: boolean,
    build: (g: THREE.Group, shared: Shared, shadows: boolean) => void,
  ) {
    const platform = new THREE.Mesh(
      new THREE.CylinderGeometry(1.5, 1.7, 0.22, 40),
      new THREE.MeshStandardMaterial({ color: 0x3a3f4a, roughness: 0.9 }),
    )
    platform.position.y = 0.11
    platform.castShadow = shadows
    platform.receiveShadow = shadows
    this.group.add(platform)
    const ring = new THREE.Mesh(
      new THREE.RingGeometry(1.55, 1.7, 56),
      new THREE.MeshBasicMaterial({ color: accent, transparent: true, opacity: 0.75 }),
    )
    ring.rotation.x = -Math.PI / 2
    ring.position.y = 0.225
    this.group.add(ring)
    build(this.group, shared, shadows)
    this.hit = new THREE.Mesh(shared.boxGeo, new THREE.MeshBasicMaterial({ visible: false }))
    this.hit.scale.set(3.6, 3.4, 3.6)
    this.hit.position.set(0, 1.6, 0)
    this.hit.userData.pick = pick
    this.group.add(this.hit)
  }

  setLabel(lines: Line[], dark: boolean) {
    const key = JSON.stringify([lines, dark])
    if (key === this.labelKey) return
    this.labelKey = key
    if (this.label) {
      this.group.remove(this.label)
      disposeSprite(this.label)
    }
    this.label = makeLabel(lines, {
      bg: dark ? 'rgba(24,26,32,0.86)' : 'rgba(255,255,255,0.9)',
      border: dark ? 'rgba(255,255,255,0.08)' : 'rgba(0,0,0,0.08)',
      maxWidth: 180,
      dark,
    })
    this.label.position.set(0, 2.6, 0)
    this.label.center.set(0.5, 0)
    this.group.add(this.label)
  }
}

const BOOK_COLORS = [0xe03131, 0xfab005, 0x2f9e44, 0x1971c2, 0x9775fa, 0xf76707]

function buildBookshelf(g: THREE.Group, shared: Shared, shadows: boolean) {
  const shelfMat = new THREE.MeshStandardMaterial({ color: 0x8a5a33, roughness: 0.7 })
  const back = box(shared, 1.9, 2.0, 0.08, shelfMat, shadows)
  back.position.set(0, 1.22, -0.32)
  g.add(back)
  for (const x of [-0.92, 0.92]) {
    const side = box(shared, 0.08, 2.0, 0.7, shelfMat, shadows)
    side.position.set(x, 1.22, 0)
    g.add(side)
  }
  for (let row = 0; row < 3; row++) {
    const y = 0.55 + row * 0.62
    const shelf = box(shared, 1.9, 0.06, 0.7, shelfMat, shadows)
    shelf.position.set(0, y, 0)
    g.add(shelf)
    let x = -0.82
    let i = 0
    while (x < 0.8) {
      const w = 0.14 + ((i * 7) % 3) * 0.03
      const h = 0.42 + ((i * 5) % 3) * 0.05
      const book = box(
        shared,
        w,
        h,
        0.5,
        new THREE.MeshStandardMaterial({ color: BOOK_COLORS[(row * 3 + i) % BOOK_COLORS.length], roughness: 0.8 }),
        shadows,
      )
      book.position.set(x + w / 2, y + 0.03 + h / 2, 0)
      book.rotation.z = i === 4 ? -0.16 : 0
      g.add(book)
      x += w + 0.02
      i++
    }
  }
}

function buildWorkbench(g: THREE.Group, shared: Shared, shadows: boolean) {
  const benchMat = new THREE.MeshStandardMaterial({ color: 0x495057, roughness: 0.6, metalness: 0.3 })
  const top = box(shared, 2.0, 0.12, 0.9, benchMat, shadows)
  top.position.set(0, 0.92, 0)
  g.add(top)
  for (const [x, z] of [
    [-0.9, -0.35],
    [0.9, -0.35],
    [-0.9, 0.35],
    [0.9, 0.35],
  ]) {
    const leg = box(shared, 0.09, 0.9, 0.09, shared.metal, shadows)
    leg.position.set(x, 0.45, z)
    g.add(leg)
  }
  // Gear standing on the bench.
  const gear = new THREE.Group()
  const rim = new THREE.Mesh(
    new THREE.TorusGeometry(0.42, 0.09, 12, 32),
    new THREE.MeshStandardMaterial({ color: 0xcc5de8, roughness: 0.4, metalness: 0.4 }),
  )
  rim.castShadow = shadows
  gear.add(rim)
  for (let i = 0; i < 8; i++) {
    const tooth = box(shared, 0.16, 0.16, 0.1, rim.material as THREE.Material, shadows)
    const a = (i / 8) * Math.PI * 2
    tooth.position.set(Math.cos(a) * 0.52, Math.sin(a) * 0.52, 0)
    tooth.rotation.z = a
    gear.add(tooth)
  }
  const hub = new THREE.Mesh(
    new THREE.CylinderGeometry(0.14, 0.14, 0.14, 20),
    new THREE.MeshStandardMaterial({ color: 0x868e96, roughness: 0.4, metalness: 0.6 }),
  )
  hub.rotation.x = Math.PI / 2
  gear.add(hub)
  gear.position.set(-0.45, 1.5, 0)
  g.add(gear)
  // Toolbox + wrench lying on the bench.
  const toolbox = box(shared, 0.7, 0.32, 0.4, new THREE.MeshStandardMaterial({ color: 0xe8590c, roughness: 0.6 }), shadows)
  toolbox.position.set(0.55, 1.14, 0)
  g.add(toolbox)
  const handle = box(shared, 0.5, 0.05, 0.08, shared.metal, shadows)
  handle.position.set(0.55, 1.33, 0)
  g.add(handle)
}

export function webglAvailable(): boolean {
  try {
    const canvas = document.createElement('canvas')
    return !!(canvas.getContext('webgl2') || canvas.getContext('webgl'))
  } catch {
    return false
  }
}

export class OfficeScene {
  private renderer: THREE.WebGLRenderer
  private scene = new THREE.Scene()
  private camera = new THREE.PerspectiveCamera(38, 1, 0.1, 200)
  private controls: OrbitControls
  private shared: Shared
  private shadows: boolean
  private still: boolean
  private stations = new Map<string, Station>()
  // Lead/props dựng theo bước sau khung hình đầu (xem buildSteps) nên có thể
  // chưa tồn tại trong vài khung hình đầu tiên.
  private lead: Station | null = null
  private knowledge: Prop | null = null
  private tool: Prop | null = null
  private knowledgePos = new THREE.Vector3(-8, 0, -1.2)
  private toolPos = new THREE.Vector3(8, 0, -1.2)
  private queuePos = new THREE.Vector3(6.6, 0, 4.2)
  private queueLabel: THREE.Sprite | null = null
  private queue = new THREE.Group()
  private queueKey = ''
  private labels: OfficeLabels
  private queueHit: THREE.Mesh | null = null
  private beams = new Map<string, Beam>()
  private beamMat = new THREE.LineDashedMaterial({ color: 0x748ffc, dashSize: 0.25, gapSize: 0.18, transparent: true, opacity: 0.8 })
  private tokenGeo = new THREE.SphereGeometry(0.09, 10, 8)
  private tokenMat = new THREE.MeshBasicMaterial({ color: 0xbac8ff })
  private packets: Packet[] = []
  private packetOk = new THREE.MeshBasicMaterial({ color: 0x63e6be })
  private packetBad = new THREE.MeshBasicMaterial({ color: 0xff6b6b })
  private pickables: THREE.Object3D[] = []
  private floorMat: THREE.MeshStandardMaterial
  private grid: THREE.GridHelper
  private layoutKey = ''
  private raf = 0
  private last = 0
  private start = performance.now()
  private trafficUntil = 0
  private tokensShown = false
  private observer: ResizeObserver
  private raycaster = new THREE.Raycaster()
  private pointer = new THREE.Vector2()
  private down: { x: number; y: number } | null = null
  private state: OfficeState | null = null
  private wasCompact: boolean | null = null
  private dirty = true // something changed since the last frame was drawn
  // Dựng cảnh tăng dần (Việc 8, perf-3d): constructor chỉ dựng nền + đèn rồi
  // vẽ khung đầu ngay; bàn/ghế/kệ/nhãn dựng theo từng bước trong vòng lặp
  // (mỗi khung một bước, vẽ ngay sau bước đó) để việc biên dịch shader của
  // vật liệu mới và upload texture nhãn dàn theo khung hình thay vì dồn
  // thành một longtask lúc mở trang (đo Việc 8: ngân sách 6ms/khung vẫn
  // chạy hết các bước trong 1–2 khung vì bước dựng rẻ về JS, lần vẽ đầu
  // sau đó biên dịch mọi chương trình cùng lúc — longtask 1,0–1,5s).
  private buildSteps: (() => void)[] = []
  private labelStep = () => {
    // Nhãn worker: mỗi bước một worker để upload texture dàn theo khung
    // hình thay vì dồn vào một lần vẽ; còn worker chưa có nhãn thì bước
    // này tự xếp lại vào đầu hàng đợi cho khung hình sau.
    const state = this.state
    if (!state) return
    const pending = state.workers.filter((w) => {
      const station = this.stations.get(w.id)
      return station && !station.label
    })
    const next = pending[0]
    if (!next) return
    this.applyWorkerLabels(state, next.id)
    if (pending.length > 1) this.buildSteps.unshift(this.labelStep)
  }
  private built = false
  // Fence GPU sau lần hâm nóng chương trình: vòng lặp chờ fence báo GPU đã
  // biên dịch xong mới vẽ canvas lần đầu (xem prewarmPrograms).
  private gpuFence: WebGLSync | null = null
  private gpuReady = false
  // Bóng chỉ vẽ khi cảnh đã dựng xong (hoặc nội dung đổi sau đó): vẽ bóng
  // giữa chừng vừa tốn raster vừa biên dịch chương trình depth sớm dồn vào
  // lần vẽ đầu; bóng xuất hiện cùng lúc cảnh hoàn chỉnh là đủ.
  private shadowDirty = false // shadow map cần vẽ lại (nội dung cảnh đổi)
  private frameCount = 0
  private lastRenderAt = 0
  private inViewport = true
  private io: IntersectionObserver | null = null

  constructor(
    private container: HTMLElement,
    private handlers: Handlers,
  ) {
    this.labels = handlers.labels
    const width = container.clientWidth || 800
    this.shadows = width >= 700
    this.still = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ?? false
    this.renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: 'low-power' })
    // Shader của cảnh đều là vật liệu dựng sẵn của three (đã kiểm ở dev):
    // bỏ kiểm tra lỗi shader lúc chạy để lần dùng đầu không phải chờ truy
    // vấn info-log đồng bộ (đo được 160–240ms trên SwiftShader, Việc 8).
    this.renderer.debug.checkShaderErrors = false
    // Lúc dựng cảnh vẽ ở tỉ lệ pixel 1: raster + readback khi composite
    // rẻ hơn ~3 lần ở 1,75 (chi phí tỉ lệ theo số pixel, đo Việc 8);
    // dựng xong khôi phục tỉ lệ đầy đủ ở bước cuối.
    this.renderer.setPixelRatio(1)
    this.renderer.shadowMap.enabled = this.shadows
    this.renderer.shadowMap.type = THREE.PCFSoftShadowMap
    // Shadow map chỉ vẽ lại khi nội dung cảnh đổi (hoặc mỗi 3 khung khi có
    // robot đang chuyển động) — xoay camera không cần vẽ lại bóng.
    this.renderer.shadowMap.autoUpdate = false
    this.renderer.domElement.style.display = 'block'
    this.renderer.domElement.style.touchAction = 'none'
    this.renderer.domElement.setAttribute('aria-label', this.labels.aria)
    // Canvas chỉ gắn vào DOM khi GPU hâm nóng xong (vòng lặp, lúc fence
    // sẵn sàng): canvas nằm trong DOM thì mỗi lần composite trình duyệt
    // phải ReadPixels chờ GPU biên dịch xong, chặn main thread ngay cả
    // khi chưa vẽ khung nào (đo Việc 8).

    this.shared = {
      desk: new THREE.MeshStandardMaterial({ color: 0xc8a47e, roughness: 0.7 }),
      metal: new THREE.MeshStandardMaterial({ color: 0x868e96, roughness: 0.4, metalness: 0.6 }),
      chair: new THREE.MeshStandardMaterial({ color: 0x343a40, roughness: 0.8 }),
      dark: new THREE.MeshStandardMaterial({ color: 0x212529, roughness: 0.5 }),
      eye: new THREE.MeshBasicMaterial({ color: 0x101113 }),
      boxGeo: new THREE.BoxGeometry(1, 1, 1),
    }

    // Light, floor.
    this.scene.add(new THREE.HemisphereLight(0xffffff, 0x445066, 1.6))
    const sun = new THREE.DirectionalLight(0xffffff, 1.9)
    sun.position.set(8, 16, 10)
    sun.castShadow = this.shadows
    sun.shadow.mapSize.set(1024, 1024)
    const cam = sun.shadow.camera as THREE.OrthographicCamera
    cam.left = -18
    cam.right = 18
    cam.top = 18
    cam.bottom = -18
    sun.shadow.bias = -0.0008
    this.scene.add(sun)
    this.floorMat = new THREE.MeshStandardMaterial({ color: 0x2b2f38, roughness: 0.95 })
    const floor = new THREE.Mesh(new THREE.PlaneGeometry(120, 120), this.floorMat)
    floor.rotation.x = -Math.PI / 2
    floor.receiveShadow = this.shadows
    this.scene.add(floor)
    // White vertex colours, so the material colour alone sets the line colour for each theme.
    this.grid = new THREE.GridHelper(80, 40, 0xffffff, 0xffffff)
    this.grid.position.y = 0.005
    this.scene.add(this.grid)

    // Lead agent, the two stores, and the queue — the gateway has no pedestal:
    // its status lives in the info tab beside the office. Dựng theo bước (xem
    // buildSteps ở trên): khung hình đầu chỉ có sàn + lưới, các bệ hiện dần
    // trong vài khung hình tiếp theo thay vì chặn main thread một lần.
    this.buildSteps.push(
      // Khung đầu chỉ sàn + lưới: chương trình của sàn/lưới đã hâm nóng ở
      // constructor; các chương trình còn lại cũng đã hâm nóng, khung này
      // chỉ còn raster sàn.
      () => {},
      () => {
        this.lead = new Station({ kind: 'lead', id: 'lead' }, LEAD_COLOR, this.shared, this.shadows, true)
        this.lead.group.position.copy(LEAD_POS)
        this.scene.add(this.lead.group)
        this.pickables.push(this.lead.hit)
      },
      () => {
        this.knowledge = new Prop({ kind: 'knowledge', id: 'knowledge' }, 0x6c6ce5, this.shared, this.shadows, buildBookshelf)
        this.knowledge.group.position.copy(this.knowledgePos)
        this.scene.add(this.knowledge.group)
        this.pickables.push(this.knowledge.hit)
        this.knowledge.hit.userData.tip = `${this.labels.knowledgeName} ${this.labels.knowledgeTip}`
      },
      () => {
        this.tool = new Prop({ kind: 'tool', id: 'tool' }, 0x20c997, this.shared, this.shadows, buildWorkbench)
        this.tool.group.position.copy(this.toolPos)
        this.scene.add(this.tool.group)
        this.pickables.push(this.tool.hit)
        this.tool.hit.userData.tip = `${this.labels.toolName} ${this.labels.toolTip}`
      },
      () => {
        this.queue.position.copy(this.queuePos)
        this.scene.add(this.queue)
        const platform = new THREE.Mesh(
          new THREE.CylinderGeometry(1.5, 1.7, 0.22, 40),
          new THREE.MeshStandardMaterial({ color: 0x3a3f4a, roughness: 0.9 }),
        )
        platform.position.y = 0.11
        platform.castShadow = this.shadows
        platform.receiveShadow = this.shadows
        this.queue.add(platform)
        const ring = new THREE.Mesh(
          new THREE.RingGeometry(1.55, 1.7, 56),
          new THREE.MeshBasicMaterial({ color: 0xfab005, transparent: true, opacity: 0.75 }),
        )
        ring.rotation.x = -Math.PI / 2
        ring.position.y = 0.225
        this.queue.add(ring)
        const queueHit = new THREE.Mesh(this.shared.boxGeo, new THREE.MeshBasicMaterial({ visible: false }))
        queueHit.scale.set(2.6, 2.5, 2.6)
        queueHit.position.y = 1.2
        queueHit.userData.pick = { kind: 'queue', id: 'queue' } satisfies Pick
        queueHit.userData.tip = this.labels.queueTip
        this.queueHit = queueHit
        this.queue.add(queueHit)
        this.pickables.push(queueHit)
      },
      () => {
        // Bàn worker + trạng thái (chưa nhãn) theo state mới nhất đã nhận.
        const state = this.state
        if (state) {
          this.applyLayout(state)
          this.applyWorkerStates(state)
        }
      },
      () => {
        const state = this.state
        if (state) this.applyLeadAndProps(state)
      },
      this.labelStep,
      () => {
        const state = this.state
        if (state) {
          this.applyQueueBeams(state)
          this.sizeLabels()
          this.fit()
        }
        this.built = true
        // Cảnh hoàn chỉnh: khôi phục tỉ lệ pixel đầy đủ (lúc dựng vẽ ở 1).
        this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.75))
        this.resize()
        // State đổi trong lúc dựng (poll về giữa chừng): áp bản mới nhất ngay.
        if (this.state) this.applyFull(this.state)
      },
    )

    this.camera.position.set(14, 15, 18)
    this.controls = new OrbitControls(this.camera, this.renderer.domElement)
    this.controls.enableDamping = true
    this.controls.dampingFactor = 0.08
    this.controls.minDistance = 7
    this.controls.maxDistance = 60
    this.controls.maxPolarAngle = Math.PI * 0.44
    this.controls.target.set(0, 0.8, 0)

    const canvas = this.renderer.domElement
    canvas.addEventListener('pointermove', this.onMove)
    canvas.addEventListener('pointerdown', this.onDown)
    canvas.addEventListener('pointerup', this.onUp)
    canvas.addEventListener('pointerleave', this.onLeave)
    canvas.addEventListener('wheel', this.wake, { passive: true })
    this.controls.addEventListener('start', this.wake)
    document.addEventListener('visibilitychange', this.onVisibility)
    this.io = new IntersectionObserver(
      (entries) => {
        this.inViewport = entries.some((e) => e.isIntersecting)
        if (this.inViewport) this.wake()
      },
      { threshold: 0.05 },
    )
    this.io.observe(container)
    this.observer = new ResizeObserver(() => this.resize())
    this.observer.observe(container)
    this.prewarmPrograms()
    this.resize()
    // Khung đầu ở rAF kế tiếp thay vì vẽ đồng bộ trong effect mount: main
    // thread được nhả cho React vẽ trang + API xong trước, GPU biên dịch
    // chương trình đã hâm nóng trong lúc đó.
    this.wake()
  }

  /** Hâm nóng mọi chương trình shader của cảnh vào một render-target nhỏ.
   *
   * Lần vẽ đầu của một WebGL context phải biên dịch + link mọi chương trình
   * (standard/basic/sprite/line/depth của bóng): trên SwiftShader việc này
   * nằm trong lần composite đầu (ReadPixels chờ command buffer) và chặn
   * main thread 0,7–0,9s (đo Việc 8). Vẽ một cảnh mẫu chứa đủ loại vật
   * liệu vào target 4×4 ngay lúc dựng scene sẽ đẩy việc biên dịch sang GPU
   * process sớm; các lần vẽ thật sau đó chỉ còn raster. Target không lên
   * màn hình nên không tốn composite/readback. */
  private prewarmPrograms() {
    const scene = new THREE.Scene()
    const sun = new THREE.DirectionalLight(0xffffff, 1)
    sun.position.set(2, 4, 2)
    sun.castShadow = this.shadows
    scene.add(sun)
    scene.add(new THREE.HemisphereLight(0xffffff, 0x445066, 1))
    const geo = new THREE.BoxGeometry(1, 1, 1)
    const std = new THREE.Mesh(geo, this.shared.desk)
    std.castShadow = this.shadows
    std.receiveShadow = this.shadows
    scene.add(std)
    scene.add(new THREE.Mesh(geo, this.shared.eye))
    const floor = new THREE.Mesh(new THREE.PlaneGeometry(4, 4), this.floorMat)
    floor.rotation.x = -Math.PI / 2
    floor.receiveShadow = this.shadows
    scene.add(floor)
    const lineGeo = new THREE.BufferGeometry().setFromPoints([new THREE.Vector3(), new THREE.Vector3(1, 1, 0)])
    lineGeo.setAttribute('color', new THREE.Float32BufferAttribute([1, 1, 1, 1, 1, 1], 3))
    const lineMat = new THREE.LineBasicMaterial({ vertexColors: true })
    scene.add(new THREE.Line(lineGeo, lineMat))
    scene.add(new THREE.Line(lineGeo, this.beamMat))
    const texCanvas = document.createElement('canvas')
    texCanvas.width = 2
    texCanvas.height = 2
    const tex = new THREE.CanvasTexture(texCanvas)
    const spriteMat = new THREE.SpriteMaterial({ map: tex })
    scene.add(new THREE.Sprite(spriteMat))
    const target = new THREE.WebGLRenderTarget(4, 4)
    this.renderer.shadowMap.needsUpdate = true
    this.renderer.setRenderTarget(target)
    this.renderer.render(scene, this.camera)
    this.renderer.setRenderTarget(null)
    // Fence: vòng lặp hỏi fence mỗi khung (không chặn) và chỉ vẽ canvas
    // khi GPU đã xong việc hâm nóng — trong lúc chờ, main thread rảnh cho
    // trang tương tác + API, thay vì bị lần composite đầu chặn chờ GPU
    // biên dịch (ReadPixels chờ command buffer, đo Việc 8: 0,4–0,75s).
    const gl = this.renderer.getContext() as WebGL2RenderingContext
    if (typeof gl.fenceSync === 'function') {
      this.gpuFence = gl.fenceSync(gl.SYNC_GPU_COMMANDS_COMPLETE, 0)
      gl.flush()
    } else {
      this.gpuReady = true
    }
    target.dispose()
    geo.dispose()
    floor.geometry.dispose()
    lineGeo.dispose()
    lineMat.dispose()
    spriteMat.dispose()
    tex.dispose()
  }

  /** Where each worker's desk goes: rows behind the lead desk, centred. */
  private layout(ids: string[], compact: boolean): Map<string, THREE.Vector3> {
    const n = ids.length
    const cols = compact ? Math.min(Math.max(n, 1), 2) : n <= 3 ? Math.max(n, 1) : n <= 8 ? 4 : 5
    const spots = new Map<string, THREE.Vector3>()
    ids.forEach((id, i) => {
      const row = Math.floor(i / cols)
      const inRow = Math.min(cols, n - row * cols)
      const col = i % cols
      spots.set(id, new THREE.Vector3((col - (inRow - 1) / 2) * 4.4, 0, -0.6 - row * 4.6))
    })
    return spots
  }

  update(state: OfficeState, labels?: OfficeLabels) {
    if (labels) this.labels = labels
    // Tooltip của hit tạo lúc khởi tạo — làm mới theo ngôn ngữ hiện tại.
    if (this.queueHit) this.queueHit.userData.tip = this.labels.queueTip
    if (this.knowledge) this.knowledge.hit.userData.tip = `${this.labels.knowledgeName} ${this.labels.knowledgeTip}`
    if (this.tool) this.tool.hit.userData.tip = `${this.labels.toolName} ${this.labels.toolTip}`
    this.state = state
    this.dirty = true
    this.wake()
    const dark = state.dark
    const background = new THREE.Color(dark ? 0x17191e : 0xeef1f5)
    this.scene.background = background
    this.scene.fog = new THREE.Fog(background, 34, 75)
    this.floorMat.color.setHex(dark ? 0x262a33 : 0xdde2e8)
    ;(this.grid.material as THREE.LineBasicMaterial).color.setHex(dark ? 0x30353f : 0xcfd5dc)
    // Đường nối + hạt bay màu xanh nhạt chỉ nổi trên nền tối: chế độ sáng dùng tông đậm.
    this.beamMat.color.setHex(dark ? 0x748ffc : 0x4263eb)
    this.tokenMat.color.setHex(dark ? 0xbac8ff : 0x5c7cfa)
    this.packetOk.color.setHex(dark ? 0x63e6be : 0x099268)
    // Nhãn truy cập + tooltip dịch theo ngôn ngữ hiện tại; update() chạy lại
    // mỗi khi Overview tính lại state (kể cả khi đổi ngôn ngữ) nên luôn mới.
    this.renderer.domElement.setAttribute('aria-label', translate('overview.office.aria-label'))

    // Cảnh chưa dựng xong: các bước dựng đọc this.state mới nhất; bước cuối
    // áp lại toàn bộ nên không mất cập nhật nào đến giữa chừng.
    if (!this.built) return
    this.applyFull(state)
  }

  private applyFull(state: OfficeState) {
    const relayout = this.applyLayout(state)
    this.applyWorkerStates(state)
    this.applyWorkerLabels(state)
    this.applyLeadAndProps(state)
    this.applyQueueBeams(state)
    this.sizeLabels()
    if (relayout) this.fit()
  }

  /** Desks: add, move or remove when the worker list changes. Returns whether the layout changed. */
  private applyLayout(state: OfficeState): boolean {
    const compact = this.compact()
    const ids = state.workers.map((w) => w.id)
    const key = `${ids.join('|')}${compact ? '#compact' : ''}`
    const relayout = key !== this.layoutKey
    if (relayout) {
      this.layoutKey = key
      for (const [id, station] of this.stations) {
        if (!ids.includes(id)) {
          this.scene.remove(station.group)
          drop(this.pickables, station.hit)
          if (station.label) drop(this.pickables, station.label)
          this.disposeTree(station.group)
          this.stations.delete(id)
        }
      }
      const spots = this.layout(ids, compact)
      for (const w of state.workers) {
        let station = this.stations.get(w.id)
        if (!station) {
          station = new Station({ kind: 'worker', id: w.id }, TYPE_COLOR[w.type] ?? 0x74c0fc, this.shared, this.shadows)
          this.stations.set(w.id, station)
          this.scene.add(station.group)
          this.pickables.push(station.hit)
        }
        station.group.position.copy(spots.get(w.id)!)
      }
      // The two stores flank the desks; the queue rug sits right of the lead desk.
      const xs = [...spots.values()].map((v) => v.x)
      this.knowledgePos.set(Math.min(-2.2, ...xs) - 3.6, 0, -1.2)
      this.toolPos.set(Math.max(2.2, ...xs) + 3.6, 0, -1.2)
      this.queuePos.set(Math.max(4.4, ...xs), 0, 4.2)
      this.knowledge?.group.position.copy(this.knowledgePos)
      this.tool?.group.position.copy(this.toolPos)
      this.queue.position.copy(this.queuePos)
      this.shadowDirty = true
    }
    return relayout
  }

  private workerStateOf(w: WorkerView): WorkerState {
    return w.state === 'idle' && w.task ? 'busy' : w.state
  }

  private applyWorkerStates(state: OfficeState) {
    const dark = state.dark
    for (const w of state.workers) {
      const station = this.stations.get(w.id)
      if (!station) continue
      const state2 = this.workerStateOf(w)
      station.setState(state2, `${w.id} · ${w.stateLabel}${w.model ? ` · ${w.model}` : ''} ${this.labels.workerTip}`)
      station.setSleeping(state2 === 'off', dark)
    }
  }

  private applyWorkerLabels(state: OfficeState, onlyId?: string) {
    const dark = state.dark
    const compact = this.compact()
    for (const w of state.workers) {
      if (onlyId && w.id !== onlyId) continue
      const station = this.stations.get(w.id)
      if (!station) continue
      const state2 = this.workerStateOf(w)
      const lines: Line[] = [
        { text: w.id, bold: true, color: dark ? '#f1f3f5' : '#212529' },
        {
          text: `${w.stateLabel}${w.running ? this.labels.runningSuffix(w.running, w.slots) : ''}`,
          color: hex((dark ? STATE_COLOR : STATE_TEXT_LIGHT)[state2]),
          size: 13,
        },
      ]
      if (w.task) lines.push({ text: w.task, color: dark ? '#adb5bd' : '#495057', size: 12 })
      if (w.model && !compact) lines.push({ text: w.model, color: dark ? '#adb5bd' : '#495057', size: 12 })
      const oldLabel = station.label
      station.setLabel(
        lines,
        dark,
        w.quota ? { fraction: w.quota.used / w.quota.max, color: '#6c6ce5', text: this.labels.quotaText(w.quota) } : undefined,
      )
      this.trackLabel(oldLabel, station.label, { kind: 'worker', id: w.id })
    }
  }

  private applyLeadAndProps(state: OfficeState) {
    const dark = state.dark
    if (!this.lead || !this.knowledge || !this.tool) return
    this.lead.setState(state.chatBusy ? 'busy' : 'idle', this.labels.leadTip)
    const leadLines: Line[] = [
      { text: this.labels.leadName, bold: true, color: dark ? '#f1f3f5' : '#212529' },
      { text: state.chatBusy ? this.labels.answering : this.labels.waiting, color: hex((dark ? STATE_COLOR : STATE_TEXT_LIGHT)[state.chatBusy ? 'busy' : 'idle']), size: 13 },
    ]
    if (state.leadTask) leadLines.push({ text: state.leadTask, color: dark ? '#adb5bd' : '#495057', size: 12 })
    const oldLeadLabel = this.lead.label
    this.lead.setLabel(leadLines, dark)
    this.trackLabel(oldLeadLabel, this.lead.label, { kind: 'lead', id: 'lead' })

    // The two stores carry a name label only — no info box, they hold no task or quota.
    const oldKnowledgeLabel = this.knowledge.label
    this.knowledge.setLabel([{ text: this.labels.knowledgeName, bold: true, color: dark ? '#f1f3f5' : '#212529' }], dark)
    this.trackLabel(oldKnowledgeLabel, this.knowledge.label, { kind: 'knowledge', id: 'knowledge' })
    const oldToolLabel = this.tool.label
    this.tool.setLabel([{ text: this.labels.toolName, bold: true, color: dark ? '#f1f3f5' : '#212529' }], dark)
    this.trackLabel(oldToolLabel, this.tool.label, { kind: 'tool', id: 'tool' })

  }

  private applyQueueBeams(state: OfficeState) {
    const dark = state.dark
    const waiting: TaskView[] = []
    for (const task of state.tasks) {
      if (!(task.worker && this.stations.has(task.worker))) waiting.push(task)
    }
    this.updateQueue(waiting, dark)
    // Star bridges: the lead desk to each of the other eight pedestals
    // (five workers + knowledge + tool + queue). No bridge between the queue
    // and a worker — the star is lead-centred.
    this.updateBeams([
      ...state.workers.filter((w) => this.stations.has(w.id)).map((w) => ({ id: w.id, pos: this.stations.get(w.id)!.group.position })),
      { id: 'knowledge', pos: this.knowledgePos },
      { id: 'tool', pos: this.toolPos },
      { id: 'queue', pos: this.queuePos },
    ])
  }

  /** A label sprite is clickable like its model: drop the old sprite, track the new one. */
  private trackLabel(oldLabel: THREE.Sprite | null, newLabel: THREE.Sprite | null, pick: Pick) {
    if (oldLabel) drop(this.pickables, oldLabel)
    if (!newLabel) return
    newLabel.userData.pick = pick
    if (!this.pickables.includes(newLabel)) this.pickables.push(newLabel)
  }

  private updateQueue(waiting: TaskView[], dark: boolean) {
    const queueText = waiting.length ? this.labels.queueWaiting(waiting.length) : this.labels.queueEmpty
    const shown = waiting.slice(0, QUEUE_LIST_MAX)
    const extra = waiting.length > shown.length ? this.labels.moreTasks(waiting.length - shown.length) : ''
    const key = JSON.stringify([waiting.map((t) => t.id), dark, this.labels.queueName, queueText, extra])
    if (key === this.queueKey) return
    this.queueKey = key
    this.shadowDirty = true
    for (const child of [...this.queue.children]) {
      if (child.userData.queueItem) {
        this.queue.remove(child)
        if (child instanceof THREE.Sprite) disposeSprite(child)
        else if (child instanceof THREE.Mesh) (child.material as THREE.Material).dispose()
      }
    }
    if (this.queueLabel) drop(this.pickables, this.queueLabel)
    const colors = [0xffe066, 0xffd43b, 0xfcc419]
    waiting.slice(0, 10).forEach((_, i) => {
      const paper = box(this.shared, 0.7, 0.1, 0.5, new THREE.MeshStandardMaterial({ color: colors[i % 3] }), this.shadows)
      paper.position.set(Math.sin(i * 1.7) * 0.06, 0.3 + i * 0.11, Math.cos(i * 1.3) * 0.06)
      paper.rotation.y = i * 0.35
      paper.userData.queueItem = true
      this.queue.add(paper)
    })
    const lines: Line[] = [
      { text: this.labels.queueName, bold: true, color: dark ? '#f1f3f5' : '#212529' },
      { text: queueText, color: dark ? '#adb5bd' : '#495057', size: 13 },
    ]
    for (const task of shown) lines.push({ text: task.goal || task.id, color: dark ? '#adb5bd' : '#495057', size: 12 })
    if (extra) lines.push({ text: extra, color: '#868e96', size: 12 })
    const label = makeLabel(lines, {
      bg: dark ? 'rgba(24,26,32,0.86)' : 'rgba(255,255,255,0.9)',
      border: dark ? 'rgba(255,255,255,0.08)' : 'rgba(0,0,0,0.08)',
      dark,
    })
    this.queueLabel = label
    label.position.set(0, 0.47 + Math.min(waiting.length, 10) * 0.11, 0)
    label.center.set(0.5, -0.25)
    label.userData.queueItem = true
    this.queue.add(label)
    this.trackLabel(null, label, { kind: 'queue', id: 'queue' })
  }

  /** Star bridges from the lead desk to every other pedestal. The lines stay
   *  put; their tokens only flow while a model request is in flight (see the
   *  render loop), so a quiet office still costs no frames. */
  private updateBeams(targets: { id: string; pos: THREE.Vector3 }[]) {
    for (const [id, beam] of this.beams) {
      if (!targets.some((t) => t.id === id)) {
        this.scene.remove(beam.line, beam.token)
        beam.line.geometry.dispose()
        this.beams.delete(id)
      }
    }
    for (const target of targets) {
      const to = target.pos.clone().setY(2.0)
      const from = LEAD_POS.clone().setY(2.0)
      const existing = this.beams.get(target.id)
      if (existing && existing.curve.v2.distanceTo(to) < 0.01) continue
      if (existing) {
        this.scene.remove(existing.line, existing.token)
        existing.line.geometry.dispose()
      }
      const mid = from.clone().add(to).multiplyScalar(0.5).setY(4.2)
      const curve = new THREE.QuadraticBezierCurve3(from, mid, to)
      const line = new THREE.Line(new THREE.BufferGeometry().setFromPoints(curve.getPoints(40)), this.beamMat)
      line.computeLineDistances()
      const token = new THREE.Mesh(this.tokenGeo, this.tokenMat)
      token.visible = false
      this.scene.add(line, token)
      this.beams.set(target.id, { line, token, curve, offset: Math.random() })
    }
  }

  /** A model request answered by a worker: a dot flies to its desk from the
   *  lead desk, which handed the task over. (The gateway has no pedestal, so
   *  there is no rack left to fly from.) */
  pulse(worker: string, fromChat: boolean, ok: boolean) {
    const station = this.stations.get(worker)
    if (!station || this.packets.length > 40) return
    const from = LEAD_POS.clone().setY(fromChat ? 2.0 : 2.6)
    const to = station.group.position.clone().setY(1.9)
    const mid = from.clone().add(to).multiplyScalar(0.5).setY(5)
    const meshObj = new THREE.Mesh(this.tokenGeo, ok ? this.packetOk : this.packetBad)
    meshObj.scale.setScalar(1.4)
    this.scene.add(meshObj)
    this.packets.push({ mesh: meshObj, curve: new THREE.QuadraticBezierCurve3(from, mid, to), start: performance.now(), duration: 1100 })
    this.trafficUntil = performance.now() + 1500
    this.wake()
  }

  /** Point the camera at the whole office, labels included, from as close as it can, and centre it. */
  private fit() {
    if (!this.lead || !this.knowledge || !this.tool) return
    type Spot = { p: THREE.Vector3; up: number; half: number } // world point, label pixels above it, half width
    const k = this.compact() ? 0.82 : 1
    const spots: Spot[] = []
    const floor = (c: THREE.Vector3, w: number, d: number) => {
      for (const dx of [-w, w]) for (const dz of [-d, d]) spots.push({ p: new THREE.Vector3(c.x + dx, 0, c.z + dz), up: 0, half: 0 })
    }
    const labels = (at: THREE.Vector3, sprites: (THREE.Sprite | null)[], lift = 0) => {
      let up = lift
      let half = 0
      for (const sprite of sprites) {
        if (!sprite) continue
        const [w, h] = labelSize(sprite).map((v) => v * k)
        up += h + 5
        half = Math.max(half, w / 2)
      }
      if (up) spots.push({ p: at, up, half })
    }
    for (const s of [this.lead, ...this.stations.values()]) {
      floor(s.group.position, 1.3, 1.0)
      labels(s.group.position.clone().add(new THREE.Vector3(0, LABEL_Y, -0.4)), [s.label])
    }
    floor(this.knowledgePos, 1.0, 1.0)
    labels(this.knowledgePos.clone().add(new THREE.Vector3(0, 2.6, 0)), [this.knowledge.label])
    floor(this.toolPos, 1.0, 1.0)
    labels(this.toolPos.clone().add(new THREE.Vector3(0, 2.6, 0)), [this.tool.label])
    floor(this.queuePos, 1.0, 1.0)
    if (this.queueLabel) {
      const lift = labelSize(this.queueLabel)[1] * 0.25
      labels(this.queuePos.clone().add(this.queueLabel.position), [this.queueLabel], lift)
    }

    const width = this.container.clientWidth || 800
    const height = this.container.clientHeight || 480
    const target = new THREE.Box3().setFromPoints(spots.map((s) => s.p)).getCenter(new THREE.Vector3()).setY(0.6)
    const dir = new THREE.Vector3(0.16, 0.8, 1).normalize()
    const place = (distance: number) => {
      this.camera.position.copy(target).addScaledVector(dir, distance)
      this.camera.lookAt(target)
      this.camera.updateMatrixWorld()
    }
    // What the camera sees of it, in screen coordinates from -1 to 1.
    const rect = () => {
      let x0 = Infinity
      let x1 = -Infinity
      let y0 = Infinity
      let y1 = -Infinity
      for (const s of spots) {
        const v = s.p.clone().project(this.camera)
        x0 = Math.min(x0, v.x - (2 * s.half) / width)
        x1 = Math.max(x1, v.x + (2 * s.half) / width)
        y0 = Math.min(y0, v.y)
        y1 = Math.max(y1, v.y + (2 * s.up) / height)
      }
      return { x0, x1, y0, y1 }
    }
    let distance = 9
    for (; distance < 60; distance += 0.5) {
      place(distance)
      const r = rect()
      if (r.x1 - r.x0 < 1.86 && r.y1 - r.y0 < 1.84) break
    }
    // Slide the camera (and the point it turns around) so the picture sits in the middle.
    const tanV = Math.tan(THREE.MathUtils.degToRad(this.camera.fov / 2))
    for (let i = 0; i < 3; i++) {
      const r = rect()
      const right = new THREE.Vector3().setFromMatrixColumn(this.camera.matrixWorld, 0)
      const up = new THREE.Vector3().setFromMatrixColumn(this.camera.matrixWorld, 1)
      target
        .addScaledVector(right, ((r.x0 + r.x1) / 2) * distance * tanV * this.camera.aspect)
        .addScaledVector(up, ((r.y0 + r.y1) / 2) * distance * tanV)
      place(distance)
    }
    this.controls.target.copy(target)
    this.controls.update()
  }

  /** One screen pixel as a sprite scale, for labels that keep their size (see labels.ts). */
  private sizeLabels() {
    const height = this.container.clientHeight || 480
    const unit = ((2 * Math.tan(THREE.MathUtils.degToRad(this.camera.fov / 2))) / height) * (this.compact() ? 0.82 : 1)
    this.scene.traverse((obj) => {
      if (obj instanceof THREE.Sprite) sizeLabel(obj, unit)
    })
  }

  private resize() {
    const w = this.container.clientWidth
    const h = this.container.clientHeight
    if (!w || !h) return
    const first = this.camera.aspect === 1
    const wasCompact = this.wasCompact
    this.renderer.setSize(w, h)
    this.camera.aspect = w / h
    this.camera.updateProjectionMatrix()
    this.wasCompact = this.compact()
    this.dirty = true
    this.wake()
    if (this.state && wasCompact !== this.wasCompact) this.update(this.state)
    if (first && this.layoutKey) this.fit()
    this.sizeLabels()
  }

  private compact(): boolean {
    return (this.container.clientWidth || 800) < COMPACT_WIDTH
  }

  /** Khởi động lại vòng lặp khi nó đang dừng (cảnh yên / tab vừa hiện lại). */
  private wake = () => {
    if (!this.raf && !document.hidden && this.inViewport) this.raf = requestAnimationFrame(this.loop)
  }

  private onVisibility = () => {
    if (!document.hidden) this.wake()
  }

  private loop = () => {
    this.raf = 0
    // Tab ẩn hoặc canvas ngoài viewport: dừng hẳn vòng lặp (không vẽ, không
    // tính chuyển động) cho tới khi visibilitychange / IntersectionObserver
    // gọi wake() — văn phòng ngoài màn hình không tốn CPU/GPU.
    if (document.hidden || !this.inViewport) return
    // Chờ GPU hâm nóng xong mới vẽ canvas (hỏi fence không chặn mỗi khung).
    if (!this.gpuReady) {
      const gl = this.renderer.getContext() as WebGL2RenderingContext
      const status = this.gpuFence ? gl.clientWaitSync(this.gpuFence, 0, 0) : gl.ALREADY_SIGNALED
      if (status === gl.ALREADY_SIGNALED || status === gl.CONDITION_SATISFIED) {
        this.gpuReady = true
        if (this.gpuFence) gl.deleteSync(this.gpuFence)
        this.gpuFence = null
        if (!this.renderer.domElement.parentElement) {
          this.container.appendChild(this.renderer.domElement)
          this.resize()
        }
      } else {
        this.raf = requestAnimationFrame(this.loop)
        return
      }
    }
    const now = performance.now()
    if (now - this.last < 1000 / 30) {
      this.raf = requestAnimationFrame(this.loop)
      return
    }
    this.last = now
    // Dựng cảnh tăng dần: mỗi khung tối đa hai bước dựng rồi vẽ ngay — lần
    // vẽ của khung đó chỉ còn raster phần vừa thêm (chương trình đã hâm
    // nóng), main thread được nhả giữa các khung cho trang tiến triển.
    if (this.buildSteps.length) {
      this.buildSteps.shift()!()
      if (this.buildSteps.length) this.buildSteps.shift()!()
      this.dirty = true
      if (!this.buildSteps.length) this.shadowDirty = true
    }
    const t = (now - this.start) / 1000
    const turning = this.controls.update()
    this.lead?.animate(t, this.still)
    for (const s of this.stations.values()) s.animate(t, this.still)
    // Nothing happening and nothing changed: skip drawing, so an idle office costs no CPU or GPU.
    // The star bridges are static lines; their tokens only flow while a request is in flight.
    const traffic = now < this.trafficUntil
    const live =
      !this.still && ((this.lead?.moving ?? false) || [...this.stations.values()].some((s) => s.moving) || traffic)
    if (this.tokensShown && !traffic) {
      // The last request finished: hide the tokens with one final frame,
      // or they would stay frozen mid-bridge.
      for (const beam of this.beams.values()) beam.token.visible = false
      this.tokensShown = false
      this.dirty = true
    }
    if (!turning && !live && !this.packets.length && !this.dirty && !this.buildSteps.length) return
    // Chỉ chuyển động nền (robot bận/gói bay, camera đứng yên): vẽ 20fps là
    // đủ mượt cho chuyển động chậm này và giảm 1/3 chi phí raster; camera
    // đang quay hoặc cảnh vừa đổi thì vẽ ngay ở trần 30fps như trên.
    if (live && !turning && !this.dirty && !this.buildSteps.length && now - this.lastRenderAt < 50) {
      this.raf = requestAnimationFrame(this.loop)
      return
    }
    this.dirty = false
    this.lastRenderAt = now
    for (const beam of this.beams.values()) {
      beam.token.visible = traffic
      if (!traffic) continue
      const k = (t * 0.45 + beam.offset) % 1
      beam.token.position.copy(beam.curve.getPoint(k))
    }
    this.tokensShown = traffic
    this.packets = this.packets.filter((p) => {
      const k = (now - p.start) / p.duration
      if (k >= 1) {
        this.scene.remove(p.mesh)
        return false
      }
      p.mesh.position.copy(p.curve.getPoint(k))
      return true
    })
    // Bóng: vẽ lại khi nội dung đổi; khi robot đang chuyển động thì mỗi 3
    // khung một lần (bóng trễ 2 khung không nhìn thấy được, chi phí giảm 3×).
    // Đang dựng cảnh thì hoãn bóng tới khung dựng cuối (shadowDirty giữ
    // nguyên, vẽ một lần khi cảnh hoàn chỉnh).
    this.frameCount++
    if (!this.buildSteps.length && (this.shadowDirty || (live && this.frameCount % 4 === 0))) {
      this.renderer.shadowMap.needsUpdate = true
      this.shadowDirty = false
    }
    this.renderer.render(this.scene, this.camera)
    // Cảnh yên hẳn (không chuyển động, không gói bay, không bước dựng dở):
    // dừng vòng lặp; update()/resize()/tương tác sẽ gọi wake() khi cần vẽ lại.
    if (turning || live || this.packets.length || this.buildSteps.length || this.dirty) {
      this.raf = requestAnimationFrame(this.loop)
    }
  }

  private pickAt(event: PointerEvent): THREE.Object3D | null {
    const rect = this.renderer.domElement.getBoundingClientRect()
    this.pointer.set(((event.clientX - rect.left) / rect.width) * 2 - 1, -((event.clientY - rect.top) / rect.height) * 2 + 1)
    this.raycaster.setFromCamera(this.pointer, this.camera)
    const hit = this.raycaster.intersectObjects(this.pickables, false)[0]
    return hit?.object ?? null
  }

  private onMove = (event: PointerEvent) => {
    if (event.buttons) return
    const object = this.pickAt(event)
    this.renderer.domElement.style.cursor = object ? 'pointer' : 'grab'
    this.handlers.onHover(object?.userData.tip ?? null, event.clientX, event.clientY)
  }

  private onDown = (event: PointerEvent) => {
    this.down = { x: event.clientX, y: event.clientY }
    this.wake()
  }

  private onUp = (event: PointerEvent) => {
    if (!this.down) return
    const moved = Math.hypot(event.clientX - this.down.x, event.clientY - this.down.y)
    this.down = null
    if (moved > 6) return
    const object = this.pickAt(event)
    if (object?.userData.pick) this.handlers.onPick(object.userData.pick as Pick)
  }

  private onLeave = () => this.handlers.onHover(null, 0, 0)

  private disposeTree(root: THREE.Object3D) {
    root.traverse((o) => {
      if (o instanceof THREE.Sprite) disposeSprite(o)
      else if (o instanceof THREE.Mesh) {
        if (o.geometry !== this.shared.boxGeo && o.geometry !== this.tokenGeo) o.geometry.dispose()
        const mats = Array.isArray(o.material) ? o.material : [o.material]
        for (const m of mats) if (!Object.values(this.shared).includes(m)) m.dispose()
      }
    })
  }

  dispose() {
    cancelAnimationFrame(this.raf)
    if (this.gpuFence) {
      (this.renderer.getContext() as WebGL2RenderingContext).deleteSync(this.gpuFence)
      this.gpuFence = null
    }
    this.observer.disconnect()
    this.io?.disconnect()
    document.removeEventListener('visibilitychange', this.onVisibility)
    this.controls.removeEventListener('start', this.wake)
    this.controls.dispose()
    const canvas = this.renderer.domElement
    canvas.removeEventListener('pointermove', this.onMove)
    canvas.removeEventListener('pointerdown', this.onDown)
    canvas.removeEventListener('pointerup', this.onUp)
    canvas.removeEventListener('pointerleave', this.onLeave)
    canvas.removeEventListener('wheel', this.wake)
    this.disposeTree(this.scene)
    for (const value of Object.values(this.shared)) value.dispose()
    this.beamMat.dispose()
    this.tokenGeo.dispose()
    this.tokenMat.dispose()
    this.packetOk.dispose()
    this.packetBad.dispose()
    this.renderer.dispose()
    // Trả WebGL context ngay: dispose() không hủy context, phiên dài vào/
    // ra trang 3D nhiều lần sẽ tích lũy context sống làm chậm dần mọi
    // lần dựng cảnh sau (đo Việc 8).
    this.renderer.forceContextLoss()
    canvas.remove()
    this.state = null
  }

  get current(): OfficeState | null {
    return this.state
  }
}

function drop<T>(list: T[], item: T) {
  const i = list.indexOf(item)
  if (i >= 0) list.splice(i, 1)
}

function hex(color: number): string {
  return `#${color.toString(16).padStart(6, '0')}`
}
