import { useEffect, useState } from 'react'
import { ArrowRight, Clock3, Globe2, LoaderCircle, Pencil, Plus, Repeat, Trash2, Zap } from 'lucide-react'
import type { ShiftGroup, ShiftMember } from '../types'
import { regionLabel } from '../regions'
import { currentTs } from '../time'
import { Badge, Empty, Meter, groupStatePulse, groupStateTone, hoursText, statusLabel, statusTone } from './ui'
import { RegionFlag } from './RegionFlag'

type Props = {
  groups: ShiftGroup[]
  serverCount: number
  /** 今天所在月份的天数，由后端按排班时区算好下发（一月一轮的平摊、本月 N 天都读它） */
  monthDays: number
  busyId: number | null
  onAdd: () => void
  onEdit: (group: ShiftGroup) => void
  onDelete: (group: ShiftGroup) => void
  onSwitch: (group: ShiftGroup) => void
}

/** HH:MM → 当天分钟数；非法返回 -1 */
function hhmmMinutes(value: string): number {
  const [hour, minute] = (value || '').split(':').map(Number)
  if (!Number.isFinite(hour) || !Number.isFinite(minute)) return -1
  return hour * 60 + minute
}

/** 组级运行窗口写成人话：全天 / 每天 X–Y 开机。终点早于起点 = 跨午夜。 */
function windowLabel(group: ShiftGroup): string {
  const s = group.window_start || '00:00'
  const e = group.window_end || '00:00'
  if (s === '00:00' && e === '00:00') return '全天开机'
  const span = e === '00:00' ? `${s}–24:00` : e < s ? `${s}–次日 ${e}` : `${s}–${e}`
  return `每天 ${span} 开机`
}

/** 分钟数 → HH:MM；1440 写成 24:00 —— 时间轴是 0–24 点的周期，右端就是 24 点 */
function timelineClock(total: number): string {
  if (total >= 1440) return '24:00'
  const value = ((total % 1440) + 1440) % 1440
  return `${String(Math.floor(value / 60)).padStart(2, '0')}:${String(value % 60).padStart(2, '0')}`
}

/** 一天一轮的时间轴：按 0–24 点真实时钟铺开，每台占自己那一段。
 *
 *  以前是按工时比例首尾相接画的，06:00 才上班的组看起来像从 0 点就在跑，
 *  空档也被挤到条尾。现在整条 = 一天：左边 0 点、右边 24 点，没排到的分钟
 *  就是空档（斜纹），几点谁在班上一眼对得上时刻表。 */
function dayTimeline(members: ShiftMember[]) {
  const live = members.filter((member) => member.enabled)
  const owner: number[] = new Array(1440).fill(-1)
  live.forEach((member, index) => {
    const start = hhmmMinutes(member.start_time)
    const end = hhmmMinutes(member.end_time)
    if (start < 0 || end < 0) return
    // 结束早于开始 = 跨天（22:00–06:00）：拆成 [start, 24:00) 和 [0, end) 两截
    const ranges: Array<[number, number]> = end > start ? [[start, end]] : [[start, 1440], [0, end]]
    for (const [lo, hi] of ranges) {
      for (let minute = lo; minute < hi; minute += 1) owner[minute] = index
    }
  })
  const segments: Array<{ member: ShiftMember | null; from: number; to: number }> = []
  let begin = 0
  for (let minute = 1; minute <= 1440; minute += 1) {
    if (minute === 1440 || owner[minute] !== owner[begin]) {
      segments.push({ member: owner[begin] >= 0 ? live[owner[begin]] : null, from: begin, to: minute })
      begin = minute
    }
  }
  return segments
}

/** 一月一轮的时间轴：整条 = 当月天数，每台占自己那几天，没排到的日子画斜纹。
 *
 *  以前按「天数」首尾相接画，空档只能堆在条尾；现在起止日各管各的，月中也能空
 *  （9–14 号停机），必须按日历铺开才画得出来 —— 和一天一轮的 dayTimeline 同一套思路。
 */
function monthTimeline(members: ShiftMember[], monthDays: number) {
  const owner: Array<ShiftMember | null> = new Array(monthDays + 1).fill(null)
  members
    .filter((member) => member.enabled)
    .forEach((member) => {
      const start = Math.max(1, member.start_day || 0)
      const end = Math.min(member.end_day || 0, monthDays)
      for (let day = start; day <= end; day += 1) owner[day] = member
    })
  const segments: Array<{ member: ShiftMember | null; from: number; to: number }> = []
  let begin = 1
  for (let day = 2; day <= monthDays + 1; day += 1) {
    if (day === monthDays + 1 || owner[day] !== owner[begin]) {
      segments.push({ member: owner[begin], from: begin, to: day - 1 })
      begin = day
    }
  }
  return segments
}

function countdown(target: number, now: number): string {
  const diff = Math.max(0, target - now)
  const hours = Math.floor(diff / 3600)
  const minutes = Math.floor((diff % 3600) / 60)
  const seconds = diff % 60
  if (hours > 24) return `${Math.floor(hours / 24)} 天 ${hours % 24} 小时`
  return `${String(hours).padStart(2, '0')}:${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`
}

// 班次时间段：白班（00:00–12:00）；结束 00:00 按「当天到午夜」显示成 24:00；没填时刻就返回空串
function slotPeriod(name: string, start: string, end: string): string {
  const s = (start || '').trim()
  const e = (end || '').trim()
  if (!s && !e) return ''
  // 时刻表按一天 0–24 点切分，0 点结束只能是午夜（12:00–00:00 读着像第二天凌晨）
  const tail = e === '00:00' && s !== '00:00' ? '24:00' : e
  const span = e ? `${s}–${tail}` : s
  return name.trim() ? `${name.trim()}（${span}）` : span
}

export default function ShiftView({
  groups,
  serverCount,
  monthDays,
  busyId,
  onAdd,
  onEdit,
  onDelete,
  onSwitch,
}: Props) {
  // 秒级倒计时只需要在这一页重渲染。挂在 App 上会让整棵树每秒重置一次，
  // 弹窗里的 <select>、输入框都会被反复打断。
  // 时间基准用后端时钟（currentTs）：同步点 + 浏览器流逝的时间，
  // 用户把本机时间调错、人在别的时区，倒计时都还是对的。
  const [, setTick] = useState(0)
  useEffect(() => {
    const timer = window.setInterval(() => setTick((value) => value + 1), 1000)
    return () => window.clearInterval(timer)
  }, [])
  const nowTs = currentTs()

  return (
    <>
      <div className="page-head">
        <div>
          <h1>联合换班</h1>
          <p>
            把多台实例编成一组，按排班周期轮流当班，同一时刻只保留一台在线，其余节省停机。
            一天一轮按当天 0–24 点的时刻表换（没排到的时段是空档），一月一轮按天换。
            故障转移：当班流量到阈值，或当班连续 3 次拉不起来，就交给组内用量最低的成员顶上；
            接替的成员也拉不起来，继续换下一个；全都超限就全局熔断停机。DDNS 换班时跟着切。
          </p>
        </div>
        <div className="page-actions">
          <button className="btn primary" onClick={onAdd} disabled={serverCount < 2}>
            <Plus size={14} /> 新建换班组
          </button>
        </div>
      </div>

      {groups.length === 0 ? (
        <div className="card">
          <Empty icon={<Repeat size={20} />} title="还没有换班组">
            至少添加两台实例后，把它们编成一组并设定各自运行几小时，例如两台各 12 小时。
          </Empty>
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
          {groups.map((group) => {
            const duty = group.members.find((member) => member.is_duty)
            const monthCycle = group.cycle === 'month'
            // 空档长度由后端算好（时刻表按分钟、月表按当月天数且已按 28/29/30/31 截断），
            // 前端只管画：月模式用天数，时刻表用小时，小时累加模式恒为 0。
            const gapUnits = monthCycle ? group.gap_days || 0 : group.gap_hours || 0
            const gapText = monthCycle ? `${gapUnits} 天` : `${gapUnits} 小时`
            // 倒计时渲染两份（标题行 / 元信息行），由 CSS 按宽度二选一：
            // 手机标题行要同时装下组名 + 状态 + 三个操作，再塞 134px 进去组名就没了
            const countdownOf = (place: 'head' | 'meta') => {
              if (!(group.next_switch_at > 0)) return null
              const remain = countdown(group.next_switch_at, nowTs)
              // 「3 天 14 小时」比「03:14:22」长得多，用同样的粗大字会跳出来抢戏，
              // 长格式单独走 is-long：不放大、不加粗、不用等宽
              return (
                <span
                  className={`group-countdown in-${place}${remain.includes('天') ? ' is-long' : ''}`}
                  title={`距下次自动换班还有 ${remain}`}
                >
                  <Clock3 size={11} />
                  <span className="group-countdown-label">距下次换班</span>
                  <b>{remain}</b>
                </span>
              )
            }
            return (
              <div className="card card-pad" key={group.id}>
                <div className="group-head">
                  <Repeat size={16} className="group-icon shift" />
                  <h3>{group.name}</h3>
                  <Badge
                    tone={groupStateTone(group.state)}
                    pulse={groupStatePulse(group.state)}
                    className="badge-shift"
                  >
                    {group.state_label}
                  </Badge>
                  {/* 倒计时跟在状态胶囊后面：它和「正常排班中」是同一件事的两面，
                      放在下面那行元信息末尾离得太远，扫一眼看不到还剩多久。
                      手机上标题行塞不下（组名会被挤没），同一个组件在元信息行再放一份，
                      由 CSS 二选一显示 */}
                  {countdownOf('head')}
                  {!group.failover_enabled && <Badge tone="gray">故障转移关闭</Badge>}
                  <div className="group-actions">
                    <button
                      className="btn primary sm switch-btn shift-switch"
                      title={
                        group.gap
                          ? '空档期全组停机，没有可换的当班'
                          : '立即换到下一台：拉起下一台、停掉当前当班、同步 DDNS'
                      }
                      disabled={busyId === group.id || group.gap}
                      onClick={() => onSwitch(group)}
                    >
                      {busyId === group.id ? (
                        <LoaderCircle size={13} className="spin" />
                      ) : (
                        <Zap size={13} />
                      )}
                      立即换班
                    </button>
                    <button className="btn ghost icon sm" title="编辑" onClick={() => onEdit(group)}>
                      <Pencil size={14} />
                    </button>
                    <button
                      className="btn ghost icon sm"
                      title="解散换班组"
                      onClick={() => onDelete(group)}
                    >
                      <Trash2 size={14} style={{ color: 'var(--red)' }} />
                    </button>
                  </div>
                </div>

                {/* 时间轴：一天一轮按 0–24 点真实时钟铺开，一月一轮按当月日历铺开；
                    没排到的时段 / 日子画成斜纹空档 */}
                <div className="timeline" style={{ marginTop: 14 }}>
                  {monthCycle ? (
                    monthTimeline(group.members, monthDays).map((segment, index) => (
                      <div
                        key={`${segment.from}-${index}`}
                        className={`timeline-seg${segment.member ? (segment.member.is_duty ? ' duty' : '') : ' is-gap'}`}
                        style={{ flexGrow: segment.to - segment.from + 1 }}
                        title={
                          segment.member
                            ? `${segment.member.server?.label ?? '?'} · ${segment.from}–${segment.to} 日`
                            : `空档 ${segment.from}–${segment.to} 日，全组停机`
                        }
                      />
                    ))
                  ) : (
                    dayTimeline(group.members).map((segment, index) => (
                      <div
                        key={`${segment.from}-${index}`}
                        className={`timeline-seg${segment.member ? (segment.member.is_duty ? ' duty' : '') : ' is-gap'}`}
                        style={{ flexGrow: segment.to - segment.from }}
                        title={
                          segment.member
                            ? `${segment.member.server?.label ?? '?'} · ${timelineClock(segment.from)}–${timelineClock(segment.to)}`
                            : `空档 ${timelineClock(segment.from)}–${timelineClock(segment.to)}，全组停机`
                        }
                      />
                    ))
                  )}
                </div>

                <div
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: 14,
                    marginTop: 10,
                    fontSize: 12,
                    color: 'var(--muted)',
                    flexWrap: 'wrap',
                  }}
                >
                  <span>
                    <Clock3 size={11} style={{ verticalAlign: -1 }} />{' '}
                    {monthCycle ? `本月 ${monthDays} 天，按天轮换` : `一天排班 ${hoursText(group.cycle_hours)}`}
                  </span>
                  {gapUnits > 0 && (
                    <span title="排班表没安排当班的时段，全组按实例停机模式停机">
                      空档 {gapText}
                    </span>
                  )}
                  <span>
                    共 {group.members.filter((member) => member.enabled).length} 台参与
                  </span>
                  {group.ddns_record && (
                    <span className="ddns-item" title="DDNS 记录始终指向当班实例">
                      DDNS
                      <span className="dns-chip">
                        <Globe2 size={10} />
                        <span className="dns-chip-text">{group.ddns_record}</span>
                      </span>
                    </span>
                  )}
                  {countdownOf('meta')}
                  <span style={{ marginLeft: 'auto' }}>
                    {group.gap ? (
                      <>
                        当班 <b>空档中</b>
                      </>
                    ) : (
                      <>
                        当班 <b>{duty?.server?.label ?? '—'}</b>
                      </>
                    )}
                  </span>
                </div>

                {group.note && (
                  <div style={{ marginTop: 8, fontSize: 12, color: 'var(--amber)' }}>
                    {group.note}
                  </div>
                )}

                {/* 成员列表：两两并排（窄屏回落一列） */}
                <div className="slot-grid">
                  {group.members.map((member) => {
                    const server = member.server
                    if (!server) {
                      return (
                        <div key={member.id} className="slot" style={{ opacity: 0.6 }}>
                          <div className="slot-name">实例已被删除</div>
                        </div>
                      )
                    }
                    return (
                      <div
                        key={member.id}
                        className={`slot slot-body${member.is_duty ? ' is-duty is-shift' : ''}`}
                      >
                        <div className="slot-main">
                          <div className="slot-top">
                            <span className="slot-top-main">
                              第 {member.position + 1} 位
                              {monthCycle
                                ? ` · ${member.span_label || '本月未排班'}`
                                : slotPeriod(member.slot_name, member.start_time, member.end_time)
                                  ? ` · ${slotPeriod(member.slot_name, member.start_time, member.end_time)}`
                                  : ` · ${hoursText(member.hours)}`}
                            </span>
                            <span className="slot-top-right">
                              <span className="slot-region" title={server.region_id}>
                                <RegionFlag regionId={server.region_id} />
                                <span className="slot-region-text">{regionLabel(server.region_id)}</span>
                              </span>
                              {!member.enabled && <Badge tone="gray">已禁用</Badge>}
                            </span>
                          </div>
                          <div className="slot-name">{server.label}</div>
                          <div className="slot-line">
                            <Badge tone={statusTone(server.instance_status)}>
                              {statusLabel(server.instance_status, server.stopped_mode)}
                            </Badge>
                            <code>{server.instance_id || '未填实例'}</code>
                          </div>
                        </div>
                        <div className="slot-side">
                          {member.is_duty && <span className="duty-tag">当班</span>}
                          <div className="slot-ip">
                            <span className="addr-chip" title="公网 IP">
                              {server.public_ip || '无公网 IP'}
                            </span>
                          </div>
                          <Meter
                            used={server.traffic_used}
                            quota={server.quota_gb}
                            threshold={server.threshold_gb}
                            region={server.region_id}
                          />
                        </div>
                      </div>
                    )
                  })}
                </div>

                {group.members.filter((member) => member.enabled).length > 1 && (
                  <div
                    className="rotate-order"
                    style={{
                      marginTop: 10,
                      fontSize: 12,
                      color: 'var(--muted-soft)',
                      display: 'flex',
                      alignItems: 'center',
                      gap: 5,
                    }}
                  >
                    <ArrowRight size={11} />
                    轮换顺序：{' '}
                    {group.members
                      .filter((member) => member.enabled)
                      .map(
                        (member) =>
                          `${member.server?.label ?? '?'}(${
                            monthCycle
                              ? // 本月没排到日子（段整段落在月末之外，如 2 月填 29–31）时
                                // 不能退回「N 天」：天数还在，这个月却一天都不当班，
                                // 成员行写着「本月未排班」、这里写「2 天」会自相矛盾
                                member.span_label || '本月未排班'
                              : hoursText(member.hours)
                          })`,
                      )
                      .join(' → ')}
                    {/* 一月一轮的每天几点开机由组级运行窗口决定，日期段本身看不出 */}
                    {monthCycle && `，${windowLabel(group)}`}
                  </div>
                )}
              </div>
            )
          })}
        </div>
      )}
    </>
  )
}
