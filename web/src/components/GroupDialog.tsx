import { useEffect, useRef, useState } from 'react'
import { Divide, GripVertical, Plus, Repeat, Trash2, TriangleAlert } from 'lucide-react'
import { api, post, SLOW_TIMEOUT_MS } from '../api'
import type { Server, ShiftGroup } from '../types'
import { Modal, Segmented, Switch, hoursText } from './ui'
import ServerPicker from './ServerPicker'

type Cycle = 'day' | 'month'

type Row = {
  /** 行身份，只在前端用（不提交）：server_id 当 key 时空行全是 0，会撞成同一个 key */
  uid: string
  /** 0 = 还没选实例 */
  server_id: number
  hours: number
  /** 一月一轮用：本月从几号上到几号（含首尾）。0 = 还没填 */
  start_day: number
  end_day: number
  enabled: boolean
  slot_name: string
  start_time: string
  end_time: string
}

let rowSeq = 0

/** 行 id：拖动排序后行对象跟着数据走，key 就不能再用下标 */
function nextUid(): string {
  rowSeq += 1
  return `row-${rowSeq}`
}

/** 新建时先摆两行空位：选择框留空，由用户自己挑，不自动塞前两台 */
function emptyRow(): Row {
  return {
    uid: nextUid(),
    server_id: 0,
    hours: 12,
    start_day: 0,
    end_day: 0,
    enabled: true,
    slot_name: '',
    start_time: '',
    end_time: '',
  }
}

/** 把 total 天分给 count 个人，除不尽的余数全给最后一位 */
function spreadDays(count: number, total: number): number[] {
  if (count <= 0) return []
  const base = Math.max(1, Math.floor(total / count))
  return Array.from({ length: count }, (_, index) =>
    index < count - 1 ? base : Math.max(1, total - base * (count - 1)),
  )
}

type MonthSpan = {
  startDay: number
  endDay: number
  span: number
  filled: boolean
}

/** 一月一轮：把每行填的起止日整理成「几号到几号」。
 *
 * 位置就是用户填的起止日，不再从 1 号顺序累加 —— 所以段与段之间可以留空
 * （1–8 当班、9–14 停机、15–24 再当班），月初、月中、月末都能空。
 * 止日超过当月天数时截到月末（2 月填 30 号 → 28 号），整段落在月末之外的算没排上。
 *
 * 停用的成员不占日子：引擎的 active_members 会把他过滤掉，这里要是还给他排段，
 * 界面上写着「1–10 / 11–20 / 21–31」，实际跑起来是「1–10 / 11–31」，表里不一。
 */
function monthSpans(rows: Row[], monthDays: number): MonthSpan[] {
  return rows.map((row) => {
    if (!row.enabled || !row.start_day || !row.end_day) {
      return { startDay: 0, endDay: 0, span: 0, filled: false }
    }
    const startDay = Math.max(1, Math.min(row.start_day, monthDays))
    const endDay = Math.min(Math.max(row.end_day, startDay), monthDays)
    if (row.start_day > monthDays) {
      // 整段都在月末之外（2 月填 30–31）：这一段当月不生效
      return { startDay: 0, endDay: 0, span: 0, filled: false }
    }
    return {
      startDay,
      endDay,
      span: endDay - startDay + 1,
      filled: true,
    }
  })
}

/** 把已排的日子涂成一张月历，返回没被排到的连续区间（空档）。
 *
 *  以前只有末尾能空，一句「X–月末 空档」就够；现在月中也能空，空档可能有好几段
 *  （9–14、25–31），必须按实际排班算，不能再用「总天数 - 已排」凑一个区间。
 */
function gapRanges(spans: MonthSpan[], monthDays: number): Array<[number, number]> {
  const used = new Array(monthDays + 1).fill(false)
  for (const span of spans) {
    if (!span.filled) continue
    for (let day = span.startDay; day <= span.endDay; day += 1) used[day] = true
  }
  const ranges: Array<[number, number]> = []
  let begin = 0
  for (let day = 1; day <= monthDays + 1; day += 1) {
    const free = day <= monthDays && !used[day]
    if (free && !begin) begin = day
    if (!free && begin) {
      ranges.push([begin, day - 1])
      begin = 0
    }
  }
  return ranges
}

/** 把「HH:MM 起始 + 时长小时」换算成「HH:MM 结束」；算到 24:00 归零成 00:00（表示到午夜） */
/** 由起止时刻算时长（小时）；end 为 00:00 表示到午夜，按 +24 小时算 */
function slotDuration(start: string, end: string): number {
  if (!start || !end) return 0
  const [sh, sm] = start.split(':').map(Number)
  const [eh, em] = end.split(':').map(Number)
  if ([sh, sm, eh, em].some(Number.isNaN)) return 0
  let minutes = eh * 60 + em - (sh * 60 + sm)
  if (minutes <= 0) minutes += 24 * 60
  return Math.round((minutes / 60) * 2) / 2
}

/** 结束时刻的显示值：库里存 00:00 表示午夜，界面上写 24:00。
 *
 *  一天一轮是「当天 0–24 点」的一张表，结束写 00:00 会让人以为是当天 0 点结束；
 *  卡片提示、页头说明都按 24:00 写，输入框也得能填 24:00 才对得上。
 *  起始也是 00:00 时保持 00:00（0 点到 0 点 = 全天，写成 24:00 反而绕）。
 */
function endDisplay(start: string, end: string): string {
  if (end === '00:00' && start !== '00:00') return '24:00'
  return end
}

/** 手输时刻 → HH:MM。接受 24:00 / 2400 / 24 / 9:30；返回 null 表示格式不对。
 *
 *  原生 time 控件上限是 23:59，填不进 24:00，所以结束时刻用文本框自己解析。
 */
function normalizeClock(text: string): string | null {
  const value = text.trim().replace('：', ':')
  if (!value) return ''
  const pair = value.match(/^(\d{1,2}):?(\d{2})$/)
  const hourOnly = value.match(/^(\d{1,2})$/)
  const hour = Number(pair ? pair[1] : hourOnly ? hourOnly[1] : NaN)
  const minute = Number(pair ? pair[2] : 0)
  if (Number.isNaN(hour) || Number.isNaN(minute)) return null
  // 24:00 是「到午夜」的写法，只在整点成立；24:30 这种不存在
  if (hour === 24 && minute === 0) return '24:00'
  if (hour > 23 || minute > 59) return null
  return `${String(hour).padStart(2, '0')}:${String(minute).padStart(2, '0')}`
}

/** 把「距 0 点的分钟数」转成 HH:MM，1440 归零 */
function minuteToHHMM(total: number): string {
  const t = ((total % 1440) + 1440) % 1440
  const h = Math.floor(t / 60)
  const m = t % 60
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}`
}

/** HH:MM → 距 0 点的分钟数；24:00 / 00:00 当「到午夜」算 1440 */
/** 分钟数写成人话：「8 小时」「1 小时 30 分」 */
function spanText(minutes: number): string {
  if (minutes <= 0) return '0 小时'
  const h = Math.floor(minutes / 60)
  const m = minutes % 60
  if (h && m) return `${h} 小时 ${m} 分`
  return h ? `${h} 小时` : `${m} 分`
}

type Props = {
  group: ShiftGroup | null
  servers: Server[]
  /** 今天所在月份的天数，由后端按排班时区算好下发：平摊、日期区间、"本月 N 天" 全用它 */
  monthDays: number
  onClose: () => void
  onSaved: (message: string) => void
  /** 在选择器里取消了某台机器的单机保活后，让父级刷新一次归属 */
  onKeepaliveCleared?: () => void
}

export default function GroupDialog({
  group,
  servers,
  monthDays,
  onClose,
  onSaved,
  onKeepaliveCleared,
}: Props) {
  const editing = Boolean(group && group.id)
  const [name, setName] = useState(group?.name ?? '联合换班')
  const [enabled, setEnabled] = useState(group?.enabled ?? true)
  const [failover, setFailover] = useState(group?.failover_enabled ?? true)
  const [cycle, setCycle] = useState<Cycle>(group?.cycle === 'month' ? 'month' : 'day')
  // 一月一轮的换班时刻：每段最后一天到这个点才交接，默认 0 点（老行为）
  const [switchTime, setSwitchTime] = useState(group?.switch_time || '00:00')
  const [rows, setRows] = useState<Row[]>(() => {
    if (group?.members?.length) {
      return group.members.map((member) => ({
        uid: nextUid(),
        server_id: member.server_id,
        hours: member.hours,
        start_day: member.start_day ?? 0,
        end_day: member.end_day ?? 0,
        enabled: member.enabled,
        slot_name: member.slot_name ?? '',
        start_time: member.start_time ?? '',
        end_time: member.end_time ?? '',
      }))
    }
    return [emptyRow(), emptyRow()]
  })
  const [picking, setPicking] = useState<number | null>(null)
  // 组绑定的记录改在这里选：一条域名只归一个组，选项只列还没被占用的
  const [record, setRecord] = useState(group?.ddns_record?.split('、')[0] ?? '')
  const [recordOptions, setRecordOptions] = useState<string[]>([])
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  // 拖动排序：from 是拿起来那行，to 是高亮的目标行（松手才落位）
  const [dragFrom, setDragFrom] = useState<number | null>(null)
  const [dragTo, setDragTo] = useState<number | null>(null)
  const dragRef = useRef<{ from: number; to: number } | null>(null)
  // 只在这个容器里找行：均衡组弹窗（BalanceDialog）也用了 .member-row，
  // 全局查会让两边的行混在一起，将来复用这段逻辑必错。
  const editorRef = useRef<HTMLDivElement>(null)
  // 日期框正在敲数字时的临时值：不然「9→20」敲到「2」就被夹到 9，第二位数字进不来
  const [dayDraft, setDayDraft] = useState<{ index: number; field: 'start' | 'end'; text: string } | null>(
    null,
  )
  // 结束时刻正在手输时的原文：「24:00」敲到「24」时不能立刻当 24:00 提交，
  // 否则光标一移动就跳回 00:00，后面的「:00」没法继续敲
  const [timeDraft, setTimeDraft] = useState<{ index: number; text: string } | null>(null)

  const total = rows
    .filter((row) => row.enabled && row.server_id)
    .reduce((sum, row) => sum + (row.hours || 0), 0)

  // 月模式每行的实际日期段：直接取用户填的起止日（停用行不占日子）
  const spans = monthSpans(rows, monthDays)
  // 「最后一位」指最后一个启用的成员：停用的行不参与排班，止日不该锁在他身上
  const isLastRow = (index: number) => !rows.slice(index + 1).some((row) => row.enabled)
  // 「第一位」同理：停用行排在前面时，起日锁在第一个启用的成员身上
  const firstLive = (index: number) =>
    Boolean(rows[index]?.enabled) && !rows.slice(0, index).some((row) => row.enabled)

  /** 切周期：只切模式，不替用户预填上半月/下半月，日期由他自己选 */
  function changeCycle(next: Cycle) {
    setCycle(next)
    setError('')
  }

  function labelOf(serverId: number): string {
    return servers.find((server) => server.id === serverId)?.label ?? '（实例已删除）'
  }

  /** 底部预览：把当月怎么分的直接写成日期段，空档在哪几号一眼可见 */
  function monthPreview(): string {
    const parts = rows
      .map((row, index) => ({ row, span: spans[index] }))
      .filter((item) => item.span.span > 0 && item.row.server_id)
      // 按起日排序：引擎的排班表也是按起日排的，行顺序可以随便拖，
      // 但这句话得读成「几号到几号 → 几号到几号」，不能按拖动顺序跳着说
      .sort((a, b) => a.span.startDay - b.span.startDay)
      .map((item) => `${item.span.startDay}–${item.span.endDay} 日 ${labelOf(item.row.server_id)}`)
    if (parts.length === 0) return '选好实例后，这里显示当月怎么分'
    // 空档可能有好几段（月初、月中、月末），按实际没排到的日子算出来再合并
    const gaps = gapRanges(spans, monthDays)
    const gapText = gaps.length
      ? `，空档 ${gaps.map(([from, to]) => (from === to ? `${from} 日` : `${from}–${to} 日`)).join('、')}（全组停机）`
      : ''
    // 换班时刻只影响「几点交接」，不改变日期段，所以放在句末一句带过
    return `本月 ${monthDays} 天：${parts.join(' ｜ ')}${gapText}，换班日 ${switchTime || '00:00'} 交班`
  }

  /** 一天一轮的底部预览：按起止时刻算覆盖多少、空档多少（当天 0–24 点那张表） */
  function dayPreview(): string {
    const live = rows.filter((row) => row.enabled && row.server_id)
    if (live.length === 0) return '选好实例后，这里显示一天怎么分'
    const missing = live.filter((row) => !row.start_time || !row.end_time)
    if (missing.length > 0) {
      return `还有 ${missing.length} 位没填起止时刻 —— 一天一轮要排进当天 0–24 点`
    }
    // 用 slotDuration 而不是直接减：00:00 在起点是「0 点」、在终点是「到午夜」，
    // 统一换算成分钟会把 00:00–08:00 算成 0 分钟，空档就凭空多出 8 小时
    const covered = live.reduce(
      (sum, row) => sum + Math.round(slotDuration(row.start_time, row.end_time) * 60),
      0,
    )
    const gap = Math.max(0, 1440 - covered)
    if (covered > 1440) {
      // 超过 24 小时只可能是时段重叠：保存时会被拦下，这里先说清楚，
      // 否则会掉进下面「没有空档」那句，看着像排得满满当当
      return `一天排班 ${spanText(covered)}，超过 24 小时 —— 有班次重叠，保存会报错`
    }
    if (gap > 0) return `一天排班 ${spanText(covered)}，空档 ${spanText(gap)}（全组停机）`
    return '一天排班 24 小时，没有空档'
  }

  function update(index: number, patch: Partial<Row>) {
    setRows((current) => current.map((row, i) => (i === index ? { ...row, ...patch } : row)))
  }

  function moveTo(from: number, to: number) {
    setRows((current) => {
      if (from === to || from < 0 || to < 0 || from >= current.length || to >= current.length) {
        return current
      }
      const next = [...current]
      const [moved] = next.splice(from, 1)
      next.splice(to, 0, moved)
      return next
    })
  }

  /** 拖动排序：按住左侧手柄拖到目标行，松手落位。
   *
   *  用 pointer 事件而不是 HTML5 拖放：桌面鼠标和手机触摸都能用，
   *  也不会和行内的输入框、下拉框抢事件（手柄上单独设了 touch-action: none）。
   *  目标行按「鼠标落在上半还是下半」判定，拖动过程中只高亮，松手才真正交换，
   *  避免边拖边重排把行晃来晃去。
   *
   *  指针捕获（setPointerCapture）必须设：手指按住手柄快速划到弹窗外再松开时，
   *  没有捕获会收不到 pointerup，行就永远停在「虚化 + 高亮」的拖动态。
   */
  function beginDrag(event: React.PointerEvent, index: number) {
    if (event.pointerType === 'mouse' && event.button !== 0) return
    event.preventDefault()
    const handle = event.currentTarget as HTMLElement
    try {
      handle.setPointerCapture(event.pointerId)
    } catch {
      // 老浏览器不支持捕获：下面 document 上的监听仍然能兜住大部分情况
    }
    dragRef.current = { from: index, to: index }
    setDragFrom(index)
    setDragTo(index)

    const rowsInEditor = () => Array.from(editorRef.current?.querySelectorAll<HTMLElement>('.member-row') ?? [])

    const onMove = (moveEvent: PointerEvent) => {
      const state = dragRef.current
      if (!state) return
      // 成员多到一屏放不下时，拖到弹窗上下边缘要跟着滚，否则拖不过去
      const scroller = editorRef.current?.closest<HTMLElement>('.modal-body')
      if (scroller) {
        const box = scroller.getBoundingClientRect()
        const edge = Math.min(56, box.height / 4)
        if (moveEvent.clientY < box.top + edge) scroller.scrollTop -= 14
        else if (moveEvent.clientY > box.bottom - edge) scroller.scrollTop += 14
      }
      const elements = rowsInEditor()
      if (!elements.length) return
      let target = elements.length - 1
      for (let i = 0; i < elements.length; i += 1) {
        const rect = elements[i].getBoundingClientRect()
        if (moveEvent.clientY < rect.top + rect.height / 2) {
          target = i
          break
        }
      }
      if (target !== state.to) {
        state.to = target
        setDragTo(target)
      }
    }
    const finish = () => {
      document.removeEventListener('pointermove', onMove)
      document.removeEventListener('pointerup', finish)
      document.removeEventListener('pointercancel', finish)
      handle.removeEventListener('lostpointercapture', finish)
      try {
        if (handle.hasPointerCapture(event.pointerId)) handle.releasePointerCapture(event.pointerId)
      } catch {
        // 捕获已经没了，忽略
      }
      const state = dragRef.current
      dragRef.current = null
      setDragFrom(null)
      setDragTo(null)
      if (state) moveTo(state.from, state.to)
    }
    document.addEventListener('pointermove', onMove)
    document.addEventListener('pointerup', finish)
    document.addEventListener('pointercancel', finish)
    handle.addEventListener('lostpointercapture', finish)
  }

  function remove(index: number) {
    setRows((current) => current.filter((_, i) => i !== index))
  }

  function add() {
    const used = new Set(rows.map((row) => row.server_id))
    if (!servers.some((server) => !used.has(server.id))) {
      setError('所有实例都已经在这个组里了')
      return
    }
    setRows((current) => [...current, emptyRow()])
    setError('')
  }

  /** 平摊工时：24 小时按成员数均分，组员 1 从 0 点起步，依次首尾相接 */
  function splitEvenly() {
    if (rows.length === 0) return
    if (rows.some((row) => !row.server_id)) {
      setError('先把每行的实例选上，再平摊工时')
      return
    }
    const count = rows.length
    // 用分钟做整数均分，除不尽的余数补给最后一位，保证总和正好 24 小时
    const base = Math.floor((24 * 60) / count)
    const remainder = 24 * 60 - base * count
    let cursor = 0
    setRows((current) =>
      current.map((row, index) => {
        const start = minuteToHHMM(cursor)
        const thisMinutes = index === count - 1 ? 24 * 60 - cursor : base + (index < remainder ? 1 : 0)
        cursor += thisMinutes
        const end = minuteToHHMM(cursor)
        return { ...row, start_time: start, end_time: end, hours: slotDuration(start, end) }
      }),
    )
    setError('')
  }

  /** 平摊天数：当月天数按启用成员数均分，组员 1 从 1 号起步，余数给最后一位 */
  function splitDays() {
    if (rows.length === 0) return
    if (rows.some((row) => !row.server_id)) {
      setError('先把每行的实例选上，再平摊天数')
      return
    }
    const live = rows.filter((row) => row.enabled)
    const spread = spreadDays(live.length, monthDays)
    let cursor = 0
    let day = 1
    setRows((current) =>
      current.map((row) => {
        if (!row.enabled) return { ...row, start_day: 0, end_day: 0 }
        const span = spread[cursor] ?? 0
        cursor += 1
        const start = day
        const end = Math.min(day + span - 1, monthDays)
        day = end + 1
        return { ...row, start_day: start, end_day: end }
      }),
    )
    setError('')
  }

  /** 改月模式的止日：只改本行，不动前后任何人 —— 段与段之间空出来的就是空档 */
  function setEndDay(index: number, value: number) {
    if (!rows[index]?.enabled) return
    // 起日还没填时按 1 号起算，用户接着改起日就行；这样单填一个止日也能落地
    const start = rows[index].start_day || 1
    const day = Math.min(Math.max(Math.round(value) || start, start), monthDays)
    update(index, { start_day: start, end_day: day })
  }

  /** 改月模式的起始日：同样只改本行。
   *
   *  以前这里是「让上一个成员提前收工」—— 改本行起日会连带改上一行止日，
   *  于是永远首尾相接、月中排不出空档。现在位置各管各的，重叠交给保存时校验。
   */
  function setStartDay(index: number, value: number) {
    if (!rows[index]?.enabled) return
    const end = rows[index].end_day || monthDays
    const day = Math.min(Math.max(Math.round(value) || 1, 1), Math.max(end, 1))
    update(index, { start_day: day, end_day: rows[index].end_day || day })
  }

  /** 日期输入框显示值：正在输入时用草稿，否则直接读这一行填的数 */
  function dayValue(index: number, field: 'start' | 'end'): string {
    if (dayDraft && dayDraft.index === index && dayDraft.field === field) return dayDraft.text
    const row = rows[index]
    const value = field === 'start' ? row.start_day : row.end_day
    return value > 0 ? String(value) : ''
  }

  /** 边敲边生效：草稿留原文，实际排班按数字走 */
  function typeDay(index: number, field: 'start' | 'end', raw: string) {
    const text = raw.replace(/[^0-9]/g, '').slice(0, 2)
    setDayDraft({ index, field, text })
    if (!text) {
      // 清空要真的清掉。只清草稿的话，框里看着是空的、保存时却还在用旧日期，
      // 用户以为「这台这月没排」，实际它还在排班表上。置 0 之后预览会少这一段，
      // 保存时也会照实提示「要填起止日」。
      update(index, field === 'end' ? { end_day: 0 } : { start_day: 0 })
      return
    }
    if (field === 'end') setEndDay(index, Number(text))
    else setStartDay(index, Number(text))
  }

  /** 改起止时刻 → 实时回填该行工时 */
  function updateTime(index: number, patch: { start_time?: string; end_time?: string }) {
    setRows((current) =>
      current.map((row, i) => {
        if (i !== index) return row
        const next = { ...row, ...patch }
        // 库里统一存 00:00 表示午夜（引擎、事件、DDNS 都按这个约定），界面显示 24:00
        if (next.end_time === '24:00') next.end_time = '00:00'
        if (next.start_time === '24:00') next.start_time = '00:00'
        next.hours = slotDuration(next.start_time, next.end_time)
        return next
      }),
    )
  }

  /** 结束时刻框的显示值：手输中用原文，否则把 00:00 显示成 24:00 */
  function clockText(index: number): string {
    if (timeDraft && timeDraft.index === index) return timeDraft.text
    const row = rows[index]
    return endDisplay(row.start_time, row.end_time)
  }

  /** 结束时刻边输边解析：能解析成完整时刻就立刻写回，不必等失焦。
   *
   *  只靠 onBlur 提交的话，用户输完「24:00」直接点保存，草稿还没落地，
   *  存进去的还是旧值 —— 而「能不能填 24:00」正是这次要解决的。
   *
   *  输满（4 位数字或带冒号的 HH:MM）就交回受控值，显示规范化后的写法：
   *  敲「2400」立刻变成「24:00」，而不是留一串裸数字在框里。
   *  只敲了「2」「24」这类半截输入时保留草稿，否则光标一停就被改写成 02:00。
   */
  function typeClock(index: number, raw: string) {
    const parsed = normalizeClock(raw)
    const digits = raw.replace(/[^0-9]/g, '')
    const complete = digits.length >= 4 || /^\d{1,2}:\d{2}$/.test(raw.trim())
    if (parsed) updateTime(index, { end_time: parsed })
    if (parsed && complete) {
      setTimeDraft(null)
      return
    }
    setTimeDraft({ index, text: raw })
  }

  /** 结束时刻失焦：把草稿规范化（「9」→「09:00」），解析不了就退回原值 */
  function commitClock(index: number) {
    if (!timeDraft || timeDraft.index !== index) {
      setTimeDraft(null)
      return
    }
    const parsed = normalizeClock(timeDraft.text)
    setTimeDraft(null)
    if (parsed === null) return
    updateTime(index, { end_time: parsed })
  }


  useEffect(() => {
    let alive = true
    api<{ items: string[] }>(`/api/v1/dns/options?kind=group&target_id=${group?.id ?? 0}`)
      .then((result) => {
        if (alive) setRecordOptions(result.items ?? [])
      })
      .catch(() => {
        if (alive) setRecordOptions(record ? [record] : [])
      })
    return () => {
      alive = false
    }
    // 只在打开 / 切换组时取一次；record 变化不需要重拉选项
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [group?.id])

  async function save() {
    setError('')
    const blank = rows.findIndex((row) => !row.server_id)
    if (blank >= 0) {
      setError(`第 ${blank + 1} 行还没选实例`)
      return
    }
    if (rows.length < 2) {
      setError('至少需要两台实例')
      return
    }
    if (cycle === 'month') {
      // 一月一轮：每台启用的成员都要有起止日，成对才算数。位置各管各的，
      // 中间空出来的日子就是空档（全组停机），所以不再要求首尾相接。
      const live = rows.filter((row) => row.enabled)
      const missing = live.filter((row) => !row.start_day || !row.end_day)
      if (missing.length > 0) {
        setError('每台启用的成员都要填起止日（想整月铺满就点「平摊天数」）')
        return
      }
      // 重叠：同一天排两台，引擎只能随机挑一台，用户却以为两台都在跑
      const ordered = [...live].sort((a, b) => a.start_day - b.start_day)
      for (let i = 1; i < ordered.length; i += 1) {
        if (ordered[i].start_day <= ordered[i - 1].end_day) {
          setError(
            `「${ordered[i - 1].start_day}–${ordered[i - 1].end_day} 日」和 ` +
              `「${ordered[i].start_day}–${ordered[i].end_day} 日」有重叠，同一天只能排一台`,
          )
          return
        }
      }
    } else if (total <= 0) {
      setError('先给每台填好起止时刻（或点「平摊工时」）')
      return
    }
    const ids = rows.map((row) => row.server_id)
    if (new Set(ids).size !== ids.length) {
      setError('同一台实例不能重复添加')
      return
    }
    // 一天一轮就是当天 0–24 点的一张排班表：每台启用的成员都必须有起止时刻。
    // 只填一半或漏填一台都会被引擎排成一张和界面对不上的表 —— 直接拦住。
    const enabledRows = cycle === 'month' ? [] : rows.filter((row) => row.enabled)
    for (const row of enabledRows) {
      if (!row.start_time || !row.end_time) {
        setError('每台启用的成员都要填起止时刻（想一天铺满就点「平摊工时」）')
        return
      }
    }
    setBusy(true)
    try {
      const result = await post<{ id: number; bootstrap?: { error?: string } }>(
        '/api/v1/groups',
        {
          id: group?.id ?? 0,
          name,
          enabled,
          failover_enabled: failover,
          cycle,
          switch_time: cycle === 'month' ? switchTime || '00:00' : '00:00',
          ddns_record: record,
          members: rows.map((row) => ({
            server_id: row.server_id,
            hours: row.hours,
            // 月模式提交起止日：位置就是用户填的那几天，不再由天数推算，
            // 所以月中空档才存得住、读回来还是原样
            start_day: cycle === 'month' ? row.start_day : 0,
            end_day: cycle === 'month' ? row.end_day : 0,
            enabled: row.enabled,
            slot_name: row.slot_name,
            start_time: cycle === 'month' ? '' : row.start_time,
            end_time: cycle === 'month' ? '' : row.end_time,
          })),
        },
        // 新建组会立刻按排班表整队（等引擎锁 + 开机 + 停待机），普通 20 秒不够
        SLOW_TIMEOUT_MS,
      )
      if (editing) {
        onSaved('换班组已更新')
      } else if (result?.bootstrap?.error) {
        // 组本身已经存好，只是首轮整队没跑通 —— 说清楚，别让人以为组没建成
        onSaved('换班组已创建，但校正组员状态失败，详情见最近事件')
      } else {
        onSaved('换班组已创建，正在按排班表校正组员状态')
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <Modal
      title={editing ? '编辑换班组' : '新建换班组'}
      icon={<Repeat size={16} style={{ color: 'var(--green)' }} />}
      onClose={onClose}
      wide
      footer={
        <>
          <span style={{ fontSize: 12, color: 'var(--muted)' }}>
            {cycle === 'month' ? monthPreview() : dayPreview()}
          </span>
          <span className="spacer" />
          <button className="btn" onClick={onClose}>
            取消
          </button>
          <button className="btn primary" onClick={save} disabled={busy}>
            保存
          </button>
        </>
      }
    >
      {servers.length < 2 && (
        <div className="auth-error">
          <TriangleAlert size={14} />
          先去「实例管理」页添加至少两台实例
        </div>
      )}

      <div className="field">
        <label htmlFor="gname">组名称</label>
        <input
          id="gname"
          className="input"
          value={name}
          onChange={(event) => setName(event.target.value)}
          placeholder="联合换班"
        />
      </div>

      <div className="field">
        <label>排班周期</label>
        <Segmented
          value={cycle}
          options={[
            { value: 'day', label: '一天一轮' },
            { value: 'month', label: '一月一轮' },
          ]}
          onChange={changeCycle}
        />
        <div className="hint">
          {cycle === 'month'
            ? '周期 1 个月：组员按天轮换，每台各填自己的当班起止日；中间没排到的日子就是空档，那几天全组停机。'
            : '周期 1 天：组员在当天 0–24 点里轮换，没排到的时段是空档。'}
        </div>
      </div>

      {cycle === 'month' && (
        <div className="field">
          <label htmlFor="gswitch">换班时刻</label>
          <div className="member-times">
            <input
              id="gswitch"
              className="input"
              type="time"
              value={switchTime}
              onChange={(event) => setSwitchTime(event.target.value)}
            />
          </div>
          <div className="hint">换班日到这个点交班，跨月也一样；推荐设为睡眠时间点，可无感切换。</div>
        </div>
      )}

      <div className="field">
        <label>
          {cycle === 'month'
            ? '轮换顺序（拖动排序 · 每台当班几号到几号）'
            : '轮换顺序（拖动排序 · 每台填班次时刻，工时自动算）'}
        </label>
        <div className="member-editor" ref={editorRef}>
          {rows.map((row, index) => (
            <div
              className={`member-row${dragFrom === index ? ' is-dragging' : ''}${
                dragFrom !== null && dragTo === index && dragFrom !== index ? ' is-drop' : ''
              }`}
              key={row.uid}
            >
              <span
                className="member-grip"
                title="按住拖动调整顺序"
                onPointerDown={(event) => beginDrag(event, index)}
              >
                <GripVertical size={14} />
              </span>
              <span className="member-order">{index + 1}</span>
              <button
                type="button"
                className={`select member-pick${row.server_id ? '' : ' is-empty'}`}
                title="点击选择实例"
                onClick={() => setPicking(index)}
              >
                <span className="member-pick-text">
                  {row.server_id ? labelOf(row.server_id) : '选择实例'}
                </span>
              </button>
              <input
                className="input member-slot"
                value={row.slot_name}
                placeholder="班次名称"
                onChange={(event) => update(index, { slot_name: event.target.value })}
              />
              {cycle === 'day' ? (
                <>
                  <div className="member-times">
                    <input
                      className="input"
                      type="time"
                      value={row.start_time}
                      onChange={(event) => updateTime(index, { start_time: event.target.value })}
                      title="起始时刻"
                    />
                    <span className="member-time-sep">–</span>
                    {/* 结束时刻用文本框：原生 time 控件上限 23:59，填不进 24:00，
                        而一天一轮的表就是 0–24 点，卡片提示也写 24:00 */}
                    <input
                      className="input"
                      type="text"
                      inputMode="numeric"
                      value={clockText(index)}
                      placeholder="24:00"
                      title="结束时刻：可填 24:00 表示到午夜，也可用 00:00"
                      onChange={(event) => typeClock(index, event.target.value)}
                      onBlur={() => commitClock(index)}
                    />
                  </div>
                  {/* 工时是派生值：改起止时刻就跟着变，不让人手填一个和时刻对不上的数 */}
                  <div className="member-hours" title="由起止时刻算出来">
                    {row.start_time && row.end_time ? hoursText(row.hours) : '—'}
                  </div>
                </>
              ) : (
                <div className="member-days">
                  <input
                    className="input"
                    type="text"
                    inputMode="numeric"
                    value={dayValue(index, 'start')}
                    placeholder={firstLive(index) ? '1' : ''}
                    readOnly={!row.enabled}
                    title={
                      !row.enabled
                        ? '这个成员已停用，本月不排班'
                        : '起始日：只改这一行，前面空出来的日子就是空档（全组停机）'
                    }
                    onChange={(event) => typeDay(index, 'start', event.target.value)}
                    onBlur={() => setDayDraft(null)}
                  />
                  <span className="member-time-sep">–</span>
                  <input
                    className="input"
                    type="text"
                    inputMode="numeric"
                    value={dayValue(index, 'end')}
                    placeholder={isLastRow(index) ? String(monthDays) : ''}
                    readOnly={!row.enabled}
                    title={
                      !row.enabled
                        ? '这个成员已停用，本月不排班'
                        : `结束日：只改这一行；填到 ${monthDays} 号就是上到月末，后面没排的就是空档`
                    }
                    onChange={(event) => typeDay(index, 'end', event.target.value)}
                    onBlur={() => setDayDraft(null)}
                  />
                  <span>日</span>
                </div>
              )}
              <button
                type="button"
                className="btn ghost icon sm"
                title="移除"
                onClick={() => remove(index)}
              >
                <Trash2 size={13} style={{ color: 'var(--red)' }} />
              </button>
            </div>
          ))}
        </div>
        <div className="member-toolbar">
          <button className="btn sm" onClick={add}>
            <Plus size={13} /> 添加成员
          </button>
          {cycle === 'month' ? (
            <button
              className="btn sm"
              title="当月天数按成员数均分，除不尽的余数给最后一位"
              onClick={splitDays}
            >
              <Divide size={13} /> 平摊天数
            </button>
          ) : (
            <button
              className="btn sm"
              title="24 小时按成员数均分，组员 1 从 0 点起步"
              onClick={splitEvenly}
            >
              <Divide size={13} /> 平摊工时
            </button>
          )}
        </div>
        <div className="hint">
          {cycle === 'month'
            ? '从 1 号起按日期轮换，不看小时边界。每台各填自己的起止日，段与段之间空出来的日子就是空档，那几天全组停机（想铺满整月就点「平摊天数」）。2 月只有 28/29 天时，填超的止日会自动截到月末。交班时先给下一位开机，确认运行后才把上一位节省停机。'
            : '一天一轮就是当天 0–24 点的一张排班表：每台填「班次名称 + 起止时刻」，小时数由时刻算出来。没排到的时段是空档，那段时间全组停机（想铺满就点「平摊工时」）。交接同样先开下一位、确认运行后才停上一位。'}
        </div>
      </div>

      <div className="field">
        <label htmlFor="gdns">DDNS 记录</label>
        <select
          id="gdns"
          className="select"
          value={record}
          onChange={(event) => setRecord(event.target.value)}
        >
          <option value="">不绑定 —— 换班时不改任何域名</option>
          {recordOptions.map((item) => (
            <option key={item} value={item}>
              {item}
            </option>
          ))}
        </select>
        <div className="hint">
          只列出还没被其他组占用的记录；一条域名只归一个组。要先在 DNS 页登记，这里才选得到。
        </div>
      </div>

      <div>
        <Switch label="启用该换班组" checked={enabled} onChange={setEnabled} />
        <Switch
          label="允许故障转移"
          hint="换班组、均衡组通用 —— 当班流量到阈值，或当班连续 3 次拉不起来，就交给组内用量最低的成员顶上；接替的成员也拉不起来，继续换下一个；全都超限就全局熔断停机。一月一轮按天代班：每天 0 点重新试原当班。"
          checked={failover}
          onChange={setFailover}
        />
      </div>

      {error && (
        <div className="auth-error">
          <TriangleAlert size={14} />
          {error}
        </div>
      )}

      {picking !== null && (
        <ServerPicker
          servers={servers}
          currentKind="group"
          currentGroupId={group?.id || undefined}
          taken={
            new Set(
              rows
                .filter((row, index) => index !== picking && row.server_id)
                .map((row) => row.server_id),
            )
          }
          onClose={() => setPicking(null)}
          onKeepaliveCleared={onKeepaliveCleared}
          onPick={(server) => {
            const index = picking
            setRows((current) =>
              current.map((row, i) => (i === index ? { ...row, server_id: server.id } : row)),
            )
            setPicking(null)
            setError('')
          }}
        />
      )}
    </Modal>
  )
}
