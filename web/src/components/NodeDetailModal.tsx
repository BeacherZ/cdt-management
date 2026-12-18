import { useState } from 'react'
import {
  Check,
  Copy,
  Gauge,
  Globe2,
  HeartPulse,
  LoaderCircle,
  MapPin,
  Pencil,
  Play,
  Radar,
  RefreshCw,
  RotateCcw,
  Server as ServerIcon,
  Square,
  StickyNote,
  Trash2,
  Wallet,
} from 'lucide-react'
import type { Managed, Server } from '../types'
import { ownerActionHint, ownerIcon, ownerLabel, ownerManualFree, ownerTone } from '../owners'
import { regionLabel } from '../regions'
import { timeAgo } from '../time'
import { useMask } from '../privacy'
import { Badge, Meter, Modal, OwnerIcon, gb, money, statusLabel, statusTone } from './ui'

export default function NodeDetailModal({
  server,
  owner,
  busy,
  refreshing,
  billingBusy,
  onClose,
  onAction,
  onRefresh,
  onBilling,
  onEdit,
  onDelete,
  onReplaceEip,
  onRollbackEip,
  onReleaseOldEip,
  onAddToKeepalive,
}: {
  server: Server
  owner: Managed | null
  busy: boolean
  refreshing: boolean
  billingBusy: boolean
  onClose: () => void
  onAction: (action: 'start' | 'stop') => void
  onRefresh: () => void
  onBilling: () => void
  onEdit: () => void
  onDelete: () => void
  onReplaceEip: () => void
  onRollbackEip: () => void
  onReleaseOldEip: () => void
  onAddToKeepalive: () => void
}) {
  const [copied, setCopied] = useState(false)
  const mask = useMask()
  const running = server.instance_status === 'Running'
  const eipPending = Boolean(server.eip?.pending)
  const locked = eipPending || !ownerManualFree(owner)
  const lockHint = eipPending ? '正在更换公网 IP，暂不可启停' : ownerActionHint(owner, running)
  const canKeepalive = !owner
  const probe = server.probe
  const probeEnabled = Boolean(probe?.enabled)
  const probeState = probe?.state ?? 'disabled'
  const probeGb = probe?.probe_gb ?? server.traffic_probe_gb ?? null
  const probeTone =
    probeState === 'active'
      ? 'green'
      : probeState === 'stale'
        ? 'amber'
        : probeState === 'pending'
          ? 'blue'
          : 'gray'
  const probeStateLabel =
    probeState === 'active'
      ? '在线上报'
      : probeState === 'stale'
        ? '上报超时'
        : probeState === 'pending'
          ? '待首次上报'
          : '未启用'
  const probeModeLabel =
    probe?.net_mode === 'shared_bw' ? '出入取大' : '出方向'

  return (
    <Modal
      wide
      title={server.label}
      icon={<ServerIcon size={16} style={{ color: 'var(--accent)' }} />}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn sm nd-del-btn" onClick={onDelete}>
            <Trash2 size={13} /> 删除实例
          </button>
          <span className="spacer" />
          {canKeepalive && (
            <button type="button" className="btn sm" onClick={onAddToKeepalive}>
              <HeartPulse size={13} /> 加入保活
            </button>
          )}
          <button type="button" className="btn primary sm" onClick={onEdit}>
            <Pencil size={13} /> 编辑配置
          </button>
        </>
      }
    >
      <div className={`nd-hero${running ? ' is-live' : ''}`}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <Badge tone={statusTone(server.instance_status)} pulse={running}>
            {statusLabel(server.instance_status, server.stopped_mode)}
          </Badge>
          <span className={`owner-tag ${ownerTone(owner)}${owner && !owner.active ? ' paused' : ''}`}>
            <OwnerIcon kind={ownerIcon(owner)} />
            <span className="owner-tag-text">{ownerLabel(owner)}</span>
          </span>
        </div>

        <div className="nd-actions">
          <button
            type="button"
            className="btn sm"
            disabled={busy || locked}
            title={lockHint}
            onClick={() => onAction(running ? 'stop' : 'start')}
          >
            {busy ? (
              <LoaderCircle size={13} className="spin" />
            ) : running ? (
              <Square size={12} />
            ) : (
              <Play size={12} />
            )}
            {running ? '停机' : '开机'}
          </button>
          <button type="button" className="btn sm" disabled={refreshing} onClick={onRefresh}>
            <RefreshCw size={12} className={refreshing ? 'spin' : ''} /> 刷新
          </button>
        </div>
      </div>

      <div className="nd-meta-strip">
        <div className="nd-meta-cell">
          <span className="nd-kv-label">实例 ID</span>
          <span className="nd-kv-val mono" title={mask.id(server.instance_id)}>
            {server.instance_id ? mask.id(server.instance_id) : '—'}
          </span>
        </div>
        <div className="nd-meta-cell">
          <span className="nd-kv-label">地域 / 站点</span>
          <span className="nd-kv-val" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
            <MapPin size={11} style={{ color: 'var(--muted)', flexShrink: 0 }} />
            {regionLabel(server.region_id)} · {server.site === 'international' ? '国际' : '国内'}
          </span>
        </div>
        <div className="nd-meta-cell">
          <span className="nd-kv-label">停机模式</span>
          <span className="nd-kv-val">
            {server.stop_mode === 'StopCharging' ? '节省停机' : '普通停机'}
          </span>
        </div>
        <div className="nd-meta-cell">
          <span className="nd-kv-label">最近同步</span>
          <span className="nd-kv-val mono">
            {server.status_checked_at ? timeAgo(server.status_checked_at) : '未同步'}
          </span>
        </div>
      </div>

      <div className="nd-two-col nd-row-gap">
        <div className="nd-section">
          <div className="nd-section-head">
            <span className="nd-section-title">
              <Gauge size={13} /> 本月流量
            </span>
            <span className="mono" style={{ fontSize: 11.5, color: 'var(--muted)' }}>
              阈值 {server.threshold_gb} / {server.quota_gb} GB
            </span>
          </div>
          <div className="nd-meter-wrap">
            <Meter
              used={server.traffic_api_gb ?? server.traffic_used}
              quota={server.quota_gb}
              threshold={server.threshold_gb}
              region={server.region_id}
            />
          </div>
        </div>

        <div className="nd-section">
          <div className="nd-section-head">
            <span className="nd-section-title">
              <Radar size={13} /> vnstat 探针
            </span>
            <Badge tone={probeTone} pulse={probeState === 'active'}>
              {probeStateLabel}
            </Badge>
          </div>
          <div className="nd-grid nd-inner-grid">
            <div className="nd-kv">
              <span className="nd-kv-label">
                上报流量{probeEnabled ? ` · ${probeModeLabel}` : ''}
              </span>
              <span className="nd-kv-val mono">
                {probeEnabled && probeGb !== null ? `${gb(probeGb)} GB` : '—'}
              </span>
            </div>
            <div className="nd-kv">
              <span className="nd-kv-label">最近上报</span>
              <span
                className="nd-kv-val mono"
                style={probeState === 'stale' ? { color: 'var(--amber)' } : undefined}
              >
                {probe?.last_at
                  ? timeAgo(probe.last_at)
                  : probeEnabled
                    ? '等待上报'
                    : '未启用'}
              </span>
            </div>
          </div>
        </div>
      </div>

      <div className="nd-two-col">
        <div className="nd-section">
          <div className="nd-section-head">
            <span className="nd-section-title">
              <Globe2 size={13} /> 公网 IP 与解析
            </span>
            <button type="button" className="btn sm" disabled={eipPending} onClick={onReplaceEip}>
              <RotateCcw size={12} /> 更换 IP
            </button>
          </div>

          <div className="nd-grid nd-inner-grid">
            <div className="nd-kv">
              <span className="nd-kv-label">公网 IP</span>
              {server.public_ip ? (
                <button
                  type="button"
                  className="nd-kv-copy mono"
                  title="点击复制公网 IP"
                  onClick={() => {
                    void navigator.clipboard?.writeText(server.public_ip)
                    setCopied(true)
                    window.setTimeout(() => setCopied(false), 1400)
                  }}
                >
                  <span>{mask.ip(server.public_ip)}</span>
                  {copied ? (
                    <Check size={11} style={{ color: 'var(--green)', flexShrink: 0 }} />
                  ) : (
                    <Copy size={11} style={{ color: 'var(--muted)', flexShrink: 0 }} />
                  )}
                </button>
              ) : (
                <span className="nd-kv-val" style={{ color: 'var(--muted)' }}>
                  无公网 IP
                </span>
              )}
            </div>
            <div className="nd-kv">
              <span className="nd-kv-label">绑定域名</span>
              <span
                className="nd-kv-val mono"
                title={server.dns_record ? mask.domain(server.dns_record) : undefined}
                style={!server.dns_record ? { color: 'var(--muted)', fontWeight: 450 } : undefined}
              >
                {server.dns_record ? mask.domain(server.dns_record) : '未绑定 DDNS'}
              </span>
            </div>
          </div>

          {server.eip?.old_kept && (
            <div className="eip-kept-row">
              <span className="eip-kept-text">旧 IP：{mask.ip(server.eip.old_ip)}</span>
              <div style={{ display: 'inline-flex', gap: 6 }}>
                <button type="button" className="btn sm" onClick={onRollbackEip}>
                  回退
                </button>
                <button type="button" className="btn danger sm" onClick={onReleaseOldEip}>
                  释放
                </button>
              </div>
            </div>
          )}
        </div>

        <div className="nd-section">
          <div className="nd-section-head">
            <span className="nd-section-title">
              <Wallet size={13} /> 费用快照
            </span>
            <button type="button" className="btn sm" disabled={billingBusy} onClick={onBilling}>
              <RefreshCw size={12} className={billingBusy ? 'spin' : ''} /> 重查
            </button>
          </div>
          <div className="nd-grid nd-inner-grid">
            <div className="nd-kv">
              <span className="nd-kv-label">本月 {server.billing.cycle || ''}</span>
              <span className="nd-kv-val mono">
                {money(server.billing.monthly_cost, server.billing.currency)}
              </span>
            </div>
            <div className="nd-kv">
              <span className="nd-kv-label">账户余额</span>
              <span className="nd-kv-val mono">
                {money(server.billing.balance, server.billing.currency)}
              </span>
            </div>
          </div>
          {server.billing.error && (
            <div className="hint" style={{ color: 'var(--amber)', fontSize: 11.5 }}>
              {server.billing.error}
            </div>
          )}
        </div>
      </div>

      {server.remark && (
        <div className="nd-remark">
          <StickyNote size={13} style={{ color: 'var(--muted)', flexShrink: 0 }} />
          <span className="nd-remark-label">备注</span>
          <span className="nd-remark-text">{server.remark}</span>
        </div>
      )}
    </Modal>
  )
}
