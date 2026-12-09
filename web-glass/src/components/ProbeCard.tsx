import { useId, useState } from 'react'
import { Check, ChevronDown, Copy, LoaderCircle, Radar, TriangleAlert } from 'lucide-react'
import { del, post } from '../api'
import type { NetMode, Server } from '../types'
import { monthDayTimeText } from '../time'
import { Segmented } from './ui'

/** 公网计费口径：探针按它决定「出方向」还是「出入取大」。 */
const NET_MODE_OPTIONS: { value: NetMode; label: string }[] = [
  { value: 'eip', label: '弹性公网 IP' },
  { value: 'shared_bw', label: '共享带宽' },
]

const STATE_TEXT: Record<string, string> = {
  disabled: '未启用',
  pending: '等待首次上报',
  stale: '已过期（超过 15 分钟没上报）',
  active: '已生效',
}

/**
 * 实例设置里的「高级选项 · 流量探针」。
 *
 * 这是一个**可选**功能：不生成令牌的实例，后端 `probe_last_at` 恒为 0，
 * 巡检直接走纯 API 判定，卡片上也不会多出那一行。所以整块默认收起，
 * 展开后也只给「生成令牌 / 复制命令 / 停用」三件事，不塞别的开关。
 *
 * 为什么值得存在：阿里云的 CDT 用量是分钟级聚合，突发流量下等接口反映出
 * 超限时额度已经烧穿了。vnstat 装在机器上，能把这段延迟补掉 —— 判定值取
 * 两者较大的那个，探针只能让保护更早，不会更晚。
 */
export default function ProbeCard({
  server,
  onChanged,
}: {
  server: Server
  onChanged?: () => void
}) {
  const [open, setOpen] = useState(false)
  // 生成/停用之后列表还没重新拉回来，先用本地标记把状态翻过去，
  // 否则按钮点完界面毫无反应，用户会以为没生效。
  const [localEnabled, setLocalEnabled] = useState<boolean | null>(null)
  const [localMode, setLocalMode] = useState<NetMode | null>(null)
  // 对话框里同时只会有一个探针卡片，但 aria-controls 的 id 仍然按实例生成，
  // 免得将来把它挪到列表行里出现重复 id。
  const bodyId = useId()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [command, setCommand] = useState('')
  const [copied, setCopied] = useState(false)

  const probe = server.probe
  const enabled = localEnabled ?? probe?.enabled ?? false
  const remoteState = probe?.state ?? 'disabled'
  const state = enabled && remoteState === 'disabled' ? 'pending' : remoteState
  const netMode: NetMode = localMode ?? probe?.net_mode ?? 'eip'

  async function run(fn: () => Promise<void>) {
    setBusy(true)
    setError('')
    try {
      await fn()
    } catch (err) {
      setError(err instanceof Error ? err.message : '操作失败')
    } finally {
      setBusy(false)
    }
  }

  function generate() {
    void run(async () => {
      const data = await post<{ token: string; command: string }>(
        `/api/v1/servers/${server.id}/probe-token`,
      )
      setCommand(data.command)
      setCopied(false)
      setLocalEnabled(true)
      onChanged?.()
    })
  }

  function disable() {
    void run(async () => {
      await del(`/api/v1/servers/${server.id}/probe-token`)
      setCommand('')
      setLocalEnabled(false)
      onChanged?.()
    })
  }

  function changeMode(next: NetMode) {
    void run(async () => {
      await post(`/api/v1/servers/${server.id}/net-mode`, { net_mode: next })
      setLocalMode(next)
      onChanged?.()
    })
  }

  async function copy() {
    if (!command) return
    try {
      await navigator.clipboard.writeText(command)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 2000)
    } catch {
      // http 环境（非 localhost）拿不到 clipboard API，退回到手选复制
      setError('浏览器不允许自动复制，请手动选中命令复制')
    }
  }

  return (
    <div className={`probe-fold${open ? ' is-open' : ''}`}>
      <button
        type="button"
        className="probe-fold-head"
        aria-expanded={open}
        aria-controls={bodyId}
        onClick={() => setOpen((prev) => !prev)}
      >
        <Radar size={13} aria-hidden />
        <span className="probe-fold-title">高级选项 · 流量探针（可选）</span>
        <span className={`probe-state is-${state}`}>{STATE_TEXT[state] ?? state}</span>
        <ChevronDown size={14} className="probe-caret" aria-hidden />
      </button>

      {open && (
        <div className="probe-body" id={bodyId}>
          <div className="hint">
            默认按阿里云接口的池合计判定，开箱即用。想更实时可以在这台机器上装
            vnstat 探针：判定值取「接口值」与「探针值」中较大的那个，探针只能让
            保护更早触发，不会更晚。不装不影响任何现有功能。
          </div>

          <div className="field">
            <label>公网计费口径</label>
            <Segmented
              value={netMode}
              options={NET_MODE_OPTIONS}
              onChange={(next) => {
                if (next !== netMode) changeMode(next)
              }}
            />
            <div className="hint">
              弹性公网 IP 按使用流量只计出方向；共享带宽按主流量计入方向与出方向中较大的
              那个。只影响探针怎么折算，不影响阿里云那边的实际计费。
            </div>
          </div>

          {enabled ? (
            <>
              <div className="probe-status">
                <span>
                  最近上报：{probe?.last_at ? monthDayTimeText(probe.last_at) : '还没上报过'}
                </span>
                {probe?.probe_gb !== null && probe?.probe_gb !== undefined && (
                  <span>探针读数：{probe.probe_gb.toFixed(2)} GB</span>
                )}
              </div>

              <div className="probe-actions">
                <button type="button" className="btn" onClick={generate} disabled={busy}>
                  {busy ? <LoaderCircle size={13} className="spin" /> : null}
                  重置令牌
                </button>
                <button type="button" className="btn ghost" onClick={disable} disabled={busy}>
                  停用探针
                </button>
              </div>
              <div className="hint">
                重置令牌后，机器上的脚本会立刻失效，需要重新执行新命令；已上报的读数保留。
                停用会清掉令牌和读数，判定马上回退到纯接口值。
              </div>
            </>
          ) : (
            <div className="probe-actions">
              <button type="button" className="btn primary" onClick={generate} disabled={busy}>
                {busy ? <LoaderCircle size={13} className="spin" /> : null}
                生成令牌与安装命令
              </button>
            </div>
          )}

          {command && (
            <div className="probe-command">
              <div className="probe-command-head">
                <span>在 SSH 里执行（只显示一次）</span>
                <button type="button" className="btn ghost sm" onClick={copy}>
                  {copied ? <Check size={12} /> : <Copy size={12} />}
                  {copied ? '已复制' : '复制'}
                </button>
              </div>
              <code className="probe-command-text">{command}</code>
              <div className="hint">
                命令里带着令牌，别贴到公开的地方。脚本会自动装 vnstat、按默认出口网卡统计、
                每 5 分钟上报一次；Alpine（OpenRC）和 Debian/Ubuntu（systemd）都支持。
                卸载加 <code>sh -s -- --uninstall</code>。
              </div>
            </div>
          )}

          {error && (
            <div className="auth-error">
              <TriangleAlert size={14} />
              {error}
            </div>
          )}
        </div>
      )}
    </div>
  )
}
