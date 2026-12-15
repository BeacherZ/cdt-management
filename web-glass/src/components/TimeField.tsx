import { useLayoutEffect, useRef, useState } from 'react'
import { Clock } from 'lucide-react'

const HOUR: [number, number] = [0, 2]
const MINUTE: [number, number] = [3, 5]

/** 手输时刻 → HH:MM。接受 24:00 / 2400 / 24 / 9:30；返回 null 表示格式不对。 */
export function parseClock(text: string): string | null {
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

/** 敲一个数字 → 新值 + 新光标，和原生 time 控件一样分段走：
 *
 *  点进去选中小时（蓝色），敲「2」小时变 20 并把光标落到个位，再敲「4」就是 24 并跳到分钟，
 *  接着「0」「0」就是 24:00 —— 全程不用管冒号，也不会把数字插到冒号后面。
 *
 *  原生控件值域只到 23:59，敲 2400 会被夹成 23:59，所以这里自己实现。
 */
function typeDigit(
  value: string,
  start: number,
  end: number,
  digit: string,
): { value: string; caret: [number, number] } {
  const hh = (value.slice(0, 2) || '00').padStart(2, '0')
  const mm = (value.slice(3, 5) || '00').padStart(2, '0')
  if (start <= 2) {
    // 整个小时段被选中：一位数定十位（3 以上直接补 0 进分钟），否则落在个位等第二位
    if (start === 0 && end >= 2) {
      if (digit > '2') return { value: `0${digit}:${mm}`, caret: MINUTE }
      return { value: `${digit}0:${mm}`, caret: [1, 2] }
    }
    // 补个位：2 只能配 0–4（24 点是上限），29 这种不合法就退成 09，别留个红值在框里
    const hour = Number(hh[0] + digit)
    if (hour > 24) return { value: `0${digit}:${mm}`, caret: [1, 2] }
    // 24 点只有 24:00 一种写法，凑成 24 时分钟归零
    if (hour === 24) return { value: '24:00', caret: MINUTE }
    return { value: `${hh[0]}${digit}:${mm}`, caret: MINUTE }
  }
  if (start === 3 && end >= 5) {
    // 24 点整之外没有 24:xx
    if (hh === '24') return { value: '24:00', caret: MINUTE }
    if (digit > '5') return { value: `${hh}:0${digit}`, caret: [4, 5] }
    return { value: `${hh}:${digit}0`, caret: [4, 5] }
  }
  if (hh === '24') return { value: '24:00', caret: [5, 5] }
  // 补分钟个位：79 这种退成 09
  if (Number(mm[0] + digit) > 59) return { value: `${hh}:0${digit}`, caret: [4, 5] }
  return { value: `${hh}:${mm[0]}${digit}`, caret: [5, 5] }
}

type Props = {
  /** 规范值 HH:MM，'' 表示没填 */
  value: string
  /** 显示文本：结束时刻把 00:00 写成 24:00，其余和 value 一样 */
  display?: string
  onChange: (value: string) => void
  title?: string
  ariaLabel?: string
}

/** 起止时刻输入框：文本输入（能敲 24:00 / 2400）+ 右侧时钟按钮（原生选择器）。
 *
 *  两个时刻用同一个组件，点进去都是选中小时，行为、样式、选择器完全一致。
 */
export default function TimeField({ value, display, onChange, title, ariaLabel }: Props) {
  const ref = useRef<HTMLInputElement>(null)
  const [draft, setDraft] = useState<string | null>(null)
  /** 每敲一键 +1：值可能没变（比如从 00:00 再敲 0），但光标一定要重新落一次 */
  const [caretTick, setCaretTick] = useState(0)
  const pendingCaret = useRef<[number, number] | null>(null)
  /** 空值点进去时 seed 了一个 00:00 占位草稿：blur 时若用户没真输入，就恢复成空 */
  const seeded = useRef(false)
  const text = draft ?? display ?? value

  useLayoutEffect(() => {
    const caret = pendingCaret.current
    pendingCaret.current = null
    if (caret && ref.current) ref.current.setSelectionRange(caret[0], caret[1])
  }, [text, caretTick])

  function commit(raw: string) {
    const parsed = parseClock(raw)
    if (parsed === null) return false
    onChange(parsed)
    return true
  }

  return (
    <div className="time-field">
      <input
        ref={ref}
        className="input"
        type="text"
        inputMode="numeric"
        value={text}
        placeholder="--:--"
        title={title}
        aria-label={ariaLabel}
        onFocus={(event) => {
          // 空值点进去：seed 一个 00:00 占位草稿，好让小时段 [0,2] 能被真正选中
          // （受控 input 在 value 为空时 setSelectionRange 会被夹到 0，选不中「小时」）。
          if (!text) {
            setDraft('00:00')
            seeded.current = true
            pendingCaret.current = HOUR
            setCaretTick((tick) => tick + 1)
            return
          }
          event.currentTarget.setSelectionRange(...HOUR)
        }}
        onClick={(event) => {
          if (!text) return
          // 点左半边选小时、右半边选分钟，和原生 time 控件的手感一致
          const rect = event.currentTarget.getBoundingClientRect()
          const offset = event.clientX - rect.left
          const segment = offset < rect.width * 0.45 ? HOUR : MINUTE
          event.currentTarget.setSelectionRange(...segment)
        }}
        onKeyDown={(event) => {
          if (event.key === 'Enter') {
            seeded.current = false
            commit(text)
            setDraft(null)
            event.currentTarget.blur()
            return
          }
          if (!/^\d$/.test(event.key)) return
          event.preventDefault()
          seeded.current = false
          const el = event.currentTarget
          const next = typeDigit(text, el.selectionStart ?? 0, el.selectionEnd ?? 0, event.key)
          setDraft(next.value)
          pendingCaret.current = next.caret
          setCaretTick((tick) => tick + 1)
          commit(next.value)
        }}
        onChange={(event) => {
          // 粘贴 / 输入法走这里：照原文收着，能解析就立刻生效
          seeded.current = false
          setDraft(event.target.value)
          commit(event.target.value)
        }}
        onBlur={() => {
          // 只是点了一下空框、没真敲数字：清掉 seed 的 00:00，恢复成「未填」
          if (seeded.current) {
            seeded.current = false
            setDraft(null)
            return
          }
          const parsed = parseClock(text)
          setDraft(null)
          if (parsed !== null) onChange(parsed)
        }}
      />
      <span className="time-field-pick" title="选择时刻">
        <Clock size={13} />
        <input
          type="time"
          tabIndex={-1}
          aria-label={ariaLabel ? `${ariaLabel}（选择器）` : '选择时刻'}
          // 原生 time 控件值域只到 23:59，24:00 会显示成空面板；文本输入仍显示 24:00，
          // 只有这个透明选择器把 24:00 归一化成等价的 00:00 再喂进去
          value={value === '24:00' ? '00:00' : value}
          onClick={(event) => {
            // 透明控件在部分浏览器里点一下只是聚焦，不展开面板，显式 showPicker 才稳
            const picker = event.currentTarget as HTMLInputElement & { showPicker?: () => void }
            try {
              picker.showPicker?.()
            } catch {
              /* 非用户手势或不支持：退回原生聚焦 */
            }
          }}
          onChange={(event) => {
            // 面板里点「清除」会送空值，别把时长算成 0
            if (!event.target.value) return
            setDraft(null)
            onChange(event.target.value)
          }}
        />
      </span>
    </div>
  )
}
