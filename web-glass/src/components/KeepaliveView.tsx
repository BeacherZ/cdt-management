import {
  Clock,
  Globe2,
  HeartPulse,
  LoaderCircle,
  MapPin,
  Pencil,
  Plus,
  Power,
  PowerOff,
  RefreshCw,
  Trash2,
} from 'lucide-react'
import { regionLabel } from '../regions'
import { windowSummary } from '../keepalive'
import { useMask } from '../privacy'
import type { Keepalive, Server } from '../types'
import { Badge, Empty, Meter, statusLabel, statusTone } from './ui'

/** 后端把多台记录用顿号连成一串（一台可以绑多条），这里拆回一个个小框 */
function dnsRecords(value?: string): string[] {
  return (value || '')
    .split('、')
    .map((item) => item.trim())
    .filter(Boolean)
}

type Props = {
  keepalives: Keepalive[]
  servers: Server[]
  groupedIds: Set<number>
  busyId: number | null
  refreshingId: number | null
  togglingId: number | null
  onAdd: () => void
  onToggle: (item: Keepalive, enabled: boolean) => void
  onEdit: (item: Keepalive) => void
  onRemove: (item: Keepalive) => void
  onAction: (serverId: number, action: 'start' | 'stop') => void
  onRefresh: (serverId: number) => void
}

export default function KeepaliveView({
  keepalives,
  servers,
  groupedIds,
  busyId,
  refreshingId,
  togglingId,
  onAdd,
  onToggle,
  onEdit,
  onRemove,
  onAction,
  onRefresh,
}: Props) {
  const mask = useMask()
  const available = servers.length - keepalives.length

  return (
    <>
      <div className="page-head">
        <div>
          <h1>单机保活</h1>
          <p>
            只做一件事：实例意外停机（或抢占被回收）就自动拉起来，不参与换班。
            可以限定每天几点到几点、每月几号到几号运行，窗口外自动停机、不推通知。
            同一台实例如果已经加入换班组，这里会自动让位，避免两边互相拉扯。
          </p>
        </div>
        <div className="page-actions">
          <button className="btn primary" onClick={onAdd} disabled={available <= 0}>
            <Plus size={14} /> 添加保活
          </button>
        </div>
      </div>

      {keepalives.length === 0 ? (
        <div className="card">
          <Empty icon={<HeartPulse size={20} />} title="还没有保活任务">
            从「实例管理」里挑一台加进来，它掉线后会被自动拉起。多台机器轮流跑请用「联合换班」。
          </Empty>
        </div>
      ) : (
        <div className="server-grid">
          {keepalives.map((item) => {
            const running = item.instance_status === 'Running'
            const inGroup = groupedIds.has(item.server_id)
            // 保活开着的时候手动关机只会被下一轮立刻拉起来，还会伪造一条「保活拉起」，
            // 所以只在暂停 / 让位状态下放开手动启停
            const locked = item.enabled || inGroup
            const powerHint = running ? '关机（按实例设置的停机模式）' : '开机'
            const schedule = windowSummary(item)
            // 窗口外：机器本来就该停着。卡片还写「保活运行中」会让人以为它该在跑，
            // 以为机器挂了。in_window 由后端按同一套判定算好，前端不重复推演。
            const resting = item.enabled && item.in_window === false
            return (
              <div
                className={`card server-card${
                  running && item.enabled && !resting ? ' is-live' : ''
                }`}
                key={item.id}
              >
                <div className="head">
                  <Badge tone={statusTone(item.instance_status)} pulse={running && item.enabled}>
                    {statusLabel(item.instance_status, item.stopped_mode)}
                  </Badge>
                  <strong title={item.label}>{item.label}</strong>
                  <div className="actions">
                    <button
                      className="btn ghost icon sm"
                      title="刷新"
                      disabled={busyId === item.server_id || refreshingId === item.server_id}
                      onClick={() => onRefresh(item.server_id)}
                    >
                      {refreshingId === item.server_id ? (
                        <LoaderCircle size={13} className="spin" />
                      ) : (
                        <RefreshCw size={13} />
                      )}
                    </button>
                    {!locked && (
                      <button
                        className="btn ghost icon sm"
                        title={powerHint}
                        disabled={busyId === item.server_id}
                        onClick={() => onAction(item.server_id, running ? 'stop' : 'start')}
                      >
                        {running ? <PowerOff size={13} /> : <Power size={13} />}
                      </button>
                    )}
                    <button
                      className="btn ghost icon sm"
                      title="编辑保活设置"
                      onClick={() => onEdit(item)}
                    >
                      <Pencil size={13} />
                    </button>
                    <button
                      className="btn ghost icon sm"
                      title="移出保活"
                      onClick={() => onRemove(item)}
                    >
                      <Trash2 size={13} style={{ color: 'var(--red)' }} />
                    </button>
                  </div>
                </div>

                {/* 身份行①：实例 ID 靠左，站点类型靠右 */}
                <div className="meta-line">
                  <code style={{ fontSize: 12 }} title={mask.id(item.instance_id)}>
                    {item.instance_id ? mask.id(item.instance_id) : '未填实例 ID'}
                  </code>
                  <span
                    className={`site-tag meta-right ${item.site === 'international' ? 'intl' : ''}`}
                  >
                    {item.site === 'international' ? '国际站' : '中国站'}
                  </span>
                </div>
                {/* 身份行②：公网 IP 靠左，地域靠右 */}
                <div className="meta-line">
                  <span className="addr-chip" title="公网 IP">
                    {item.public_ip ? mask.ip(item.public_ip) : '无公网 IP'}
                  </span>
                  <span className="card-region meta-right" title={item.region_id}>
                    <MapPin size={11} />
                    {regionLabel(item.region_id)}
                  </span>
                </div>

                <Meter
                  used={item.traffic_used}
                  quota={item.quota_gb}
                  threshold={item.threshold_gb}
                  region={item.region_id}
                />

                {(item.dns_record || schedule) && (
                  <div className="meta-line dns-line">
                    {dnsRecords(item.dns_record).map((record) => (
                      <span className="dns-chip" key={record} title="已绑定的 DNS 记录">
                        <Globe2 size={10} />
                        <span className="dns-chip-text">{mask.domain(record)}</span>
                      </span>
                    ))}
                    {schedule && (
                      <span
                        className="dns-chip"
                        style={{ marginLeft: 'auto', flex: 'none' }}
                        title="运行窗口：窗口内自动拉起，窗口外自动停机"
                      >
                        <Clock size={10} />
                        {schedule}
                      </span>
                    )}
                  </div>
                )}

                {/* 底部开关沉底：同组卡片等高时，开关始终贴齐卡片下沿 */}
                <div
                  className="toggle-row"
                  style={{ marginTop: 'auto', paddingTop: 4, paddingBottom: 0, borderBottom: 0 }}
                >
                  <div className="toggle-text">
                    {groupedIds.has(item.server_id) ? (
                      <>
                        <strong style={{ fontSize: 13, color: 'var(--amber)' }}>已让位给换班组</strong>
                        <span>这台机器在换班组里，启停由班次决定，保活不会插手</span>
                      </>
                    ) : (
                      <>
                        <strong style={{ fontSize: 13 }}>
                          {!item.enabled ? '已暂停' : resting ? '休止时段（窗口外）' : '保活运行中'}
                        </strong>
                        <span>
                          {!item.enabled
                            ? '暂停后不再自动拉起，实例状态保持不变'
                            : resting
                              ? `当前不在 ${schedule || '运行窗口'} 内，窗口外自动停机、到点自动拉起`
                              : schedule
                                ? `只在 ${schedule} 内运行，窗口外自动停机`
                                : '实例停机后自动拉起，不参与换班'}
                        </span>
                      </>
                    )}
                  </div>
                  <button
                    type="button"
                    role="switch"
                    aria-checked={item.enabled}
                    aria-label="保活开关"
                    className={`switch${item.enabled ? ' on' : ''}`}
                    disabled={groupedIds.has(item.server_id) || togglingId === item.id}
                    onClick={() => onToggle(item, !item.enabled)}
                  />
                </div>
              </div>
            )
          })}
        </div>
      )}
    </>
  )
}
