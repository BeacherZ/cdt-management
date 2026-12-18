import { useEffect, useId, useState } from 'react'
import { Check, ChevronDown, Copy, LoaderCircle, Radar, TriangleAlert } from 'lucide-react'
import { api, del, post } from '../api'
import type { NetMode, Server } from '../types'
import { monthDayTimeText } from '../time'
import { Segmented, gb } from './ui'

/** 公网计费口径：探针按它决定「出方向」还是「出入取大」。 */
const NET_MODE_OPTIONS: { value: NetMode; label: string }[] = [
  { value: 'eip', label: '弹性公网 IP' },
  { value: 'shared_bw', label: '共享带宽' },
]

/* 四个状态统一用「启用」这一条轴：胶囊只回答「探针在用没」，
   上报不正常时补一个短后缀，不再混用「已生效 / 未启用」两套说法。
   按钮也是同一条轴（生成令牌 → 已启用，停用探针 → 未启用）。 */
const STATE_TEXT: Record<string, string> = {
  disabled: '未启用',
  pending: '已启用 · 待上报',
  stale: '已启用 · 上报超时',
  active: '已启用',
}

type Commands = { install: string; uninstall: string }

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
  // 默认展开跟随「是否已启用」：已启用（含待上报 / 上报超时）展开，未启用收起。
  // 用户点过之后以点击为准，status 变化不再把它翻回去。
  const [openPref, setOpenPref] = useState<boolean | null>(null)
  // 生成/停用之后列表还没重新拉回来，先用本地标记把状态翻过去，
  // 否则按钮点完界面毫无反应，用户会以为没生效。
  const [localEnabled, setLocalEnabled] = useState<boolean | null>(null)
  const [localMode, setLocalMode] = useState<NetMode | null>(null)
  // 对话框里同时只会有一个探针卡片，但 aria-controls 的 id 仍然按实例生成，
  // 免得将来把它挪到列表行里出现重复 id。
  const bodyId = useId()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  // 安装命令和卸载命令都常显：重装系统、换机器之后要能再复制一次，
  // 所以令牌明文入库，展开这块时现取命令（地址跟着反代设置走）。
  const [commands, setCommands] = useState<Commands>({ install: '', uninstall: '' })
  const [copied, setCopied] = useState<'install' | 'uninstall' | ''>('')

  const probe = server.probe
  const enabled = localEnabled ?? probe?.enabled ?? false
  const remoteState = probe?.state ?? 'disabled'
  const state = enabled && remoteState === 'disabled' ? 'pending' : remoteState
  const netMode: NetMode = localMode ?? probe?.net_mode ?? 'eip'
  const expanded = openPref ?? enabled

  useEffect(() => {
    if (!expanded || !enabled) return
    let alive = true
    void (async () => {
      try {
        const data = await api<{
          install: string
          uninstall: string
          token_missing?: boolean
        }>(`/api/v1/servers/${server.id}/probe-command`)
        if (!alive) return
        if (data.token_missing) {
          // 老版本只存了哈希，明文找不回来：直接说清楚，别让人对着空白发呆
          setError('这台实例的令牌是旧版本生成的，点「重置令牌」生成一条新命令')
        }
        setCommands({ install: data.install || '', uninstall: data.uninstall || '' })
      } catch {
        // 取不到就保持原样：generate() 的返回值里也带命令，不挡主流程
      }
    })()
    return () => {
      alive = false
    }
  }, [expanded, enabled, server.id])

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
      const data = await post<{ token: string; command: string; uninstall_command: string }>(
        `/api/v1/servers/${server.id}/probe-token`,
      )
      setCommands({ install: data.command, uninstall: data.uninstall_command || '' })
      setCopied('')
      setLocalEnabled(true)
      onChanged?.()
    })
  }

  function disable() {
    void run(async () => {
      await del(`/api/v1/servers/${server.id}/probe-token`)
      setCommands({ install: '', uninstall: '' })
      setLocalEnabled(false)
      onChanged?.()
    })
  }

  function changeMode(next: NetMode) {
    // 切口径只是改服务端一个字段，不涉及令牌和命令，所以不进 run()：
    // 进了 busy 会让下面两个按钮 disabled 一下，看着像整块重载（闪一下）。
    // 先乐观更新，失败再回滚到服务端的值。
    setLocalMode(next)
    setError('')
    void (async () => {
      try {
        await post(`/api/v1/servers/${server.id}/net-mode`, { net_mode: next })
        onChanged?.()
      } catch (err) {
        setLocalMode(null)
        setError(err instanceof Error ? err.message : '保存计费口径失败')
      }
    })()
  }

  async function copy(text: string, which: 'install' | 'uninstall') {
    if (!text) return
    try {
      await navigator.clipboard.writeText(text)
      setCopied(which)
      window.setTimeout(() => setCopied(''), 2000)
    } catch {
      // http 环境（非 localhost）拿不到 clipboard API，退回到手选复制
      setError('浏览器不允许自动复制，请手动选中命令复制')
    }
  }

  function commandBlock(title: string, text: string, which: 'install' | 'uninstall') {
    if (!text) return null
    return (
      <div className="probe-command">
        <div className="probe-command-head">
          <span>{title}</span>
          <button type="button" className="btn ghost sm" onClick={() => copy(text, which)}>
            {copied === which ? <Check size={12} /> : <Copy size={12} />}
            {copied === which ? '已复制' : '复制'}
          </button>
        </div>
        <code className="probe-command-text">{text}</code>
      </div>
    )
  }

  return (
    <div className={`probe-fold${expanded ? ' is-open' : ''}`}>
      <button
        type="button"
        className="probe-fold-head"
        aria-expanded={expanded}
        aria-controls={bodyId}
        onClick={() => setOpenPref((prev) => !(prev ?? enabled))}
      >
        <Radar size={13} aria-hidden />
        {/* 「（可选）」单独一层：手机端藏起来，省略号才不至于卡在括号上 */}
        <span className="probe-fold-title">
          {'高级选项 · 流量探针'}
          <span className="probe-opt">（可选）</span>
        </span>
        <span className={`probe-state is-${state}`}>{STATE_TEXT[state] ?? state}</span>
        <ChevronDown size={14} className="probe-caret" aria-hidden />
      </button>

      {expanded && (
        <div className="probe-body" id={bodyId}>
          <div className="hint">
            {/* 整段写成单个字符串：JSX 多行中文会被折成一个空格，读起来像多打了一个空格 */}
            {'装 vnstat 探针后每 1 分钟上报一次，判定值取接口值与探针值中较大者 —— 只让保护更早，不会更晚。不装不影响现有功能。'}
          </div>

          {enabled && (
            <div className="probe-status">
              <span>
                最近上报：{probe?.last_at ? monthDayTimeText(probe.last_at) : '还没上报过'}
              </span>
              {probe?.probe_gb !== null && probe?.probe_gb !== undefined && (
                <span>探针读数：{gb(probe.probe_gb)} GB</span>
              )}
            </div>
          )}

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
              {'弹性公网 IP 只计出方向；共享带宽取出入较大者。请按实例后台设置选择口径。'}
            </div>
          </div>

          {enabled ? (
            <>
              <div className="probe-actions">
                <button type="button" className="btn warn" onClick={generate} disabled={busy}>
                  {busy ? <LoaderCircle size={13} className="spin" /> : null}
                  重置令牌
                </button>
                <button type="button" className="btn danger" onClick={disable} disabled={busy}>
                  停用探针
                </button>
              </div>
              <div className="hint">
                {'重置后旧脚本立刻失效，需用新命令重跑。停用会清掉令牌和读数。'}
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

          {commandBlock('安装 / 重装（SSH 执行）', commands.install, 'install')}
          {commandBlock('卸载命令', commands.uninstall, 'uninstall')}

          {commands.install && (
            <div className="hint">
              {'安装/重跑时会交互修正一次本月已用量（回车默认填入面板接口值）。'}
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
