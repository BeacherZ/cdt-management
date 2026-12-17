import { useEffect, useRef, useState } from 'react'
import { ArrowLeft, ArrowRight, Check, LoaderCircle, Network, TriangleAlert } from 'lucide-react'
import { api, post } from '../api'
import { regionLabel } from '../regions'
import type { EipOperation, Server } from '../types'
import { Modal } from './ui'
import { RegionFlag } from './RegionFlag'

type Props = {
  server: Server
  /** rollback = 回退旧 IP；release = 释放保留的旧 IP */
  action: 'rollback' | 'release'
  onClose: () => void
  onDone: (message: string) => void
}

// 跟更换弹窗同一套语义：以「核对」开头、以「执行」结尾
const STEPS = ['核对影响', '确认', '执行']

const COPY = {
  rollback: {
    title: '回退 IP',
    verb: '回退',
    path: 'rollback',
    target: '旧 IP',
    confirm: '确认回退',
    done: '回退 IP 成功',
    failed: '回退 IP 失败',
  },
  release: {
    title: '释放 IP',
    verb: '释放',
    path: 'release-old',
    target: '旧 IP',
    confirm: '确认释放',
    done: '释放 IP 成功',
    failed: '释放 IP 失败',
  },
} as const

/**
 * 回退 / 释放旧 IP 的流程弹窗。
 *
 * 原来只有一个确认框，点完就关，用户看不到「现在走到哪一步了」。这里跟更换 IP
 * 用同一套步骤条和进度日志：核对 → 确认 → 执行，执行阶段每 2 秒读一次任务进度。
 */
export default function EipActionDialog({ server, action, onClose, onDone }: Props) {
  const copy = COPY[action]
  const [step, setStep] = useState(0)
  const [operation, setOperation] = useState<EipOperation | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const timer = useRef(0)
  // 进度日志只保留滚动，不截断：流程多的时候用户要能往回翻
  const logRef = useRef<HTMLDivElement>(null)
  const followRef = useRef(true)

  const oldIp = server.eip?.old_ip || ''
  const newIp = server.eip?.new_ip || ''
  // 回退是「新 IP → 旧 IP」；释放只是把旧 IP 从账号里删掉，在用的新 IP 不动
  const fromIp = action === 'rollback' ? newIp : ''
  const toIp = action === 'rollback' ? oldIp : ''

  useEffect(() => {
    if (!operation?.pending) {
      window.clearInterval(timer.current)
      return
    }
    timer.current = window.setInterval(() => {
      void api<{ operation: EipOperation | null }>(`/api/v1/servers/${server.id}/replace-eip`)
        .then((data) => {
          if (data.operation) setOperation(data.operation)
        })
        .catch(() => {
          /* 轮询失败不打断流程，下一轮再来 */
        })
    }, 2000)
    return () => window.clearInterval(timer.current)
  }, [operation?.pending, server.id])

  // 新日志进来时贴到底部；用户手动上翻过就不再抢滚动位置
  const logCount = operation?.event?.progress?.length ?? 0
  useEffect(() => {
    const el = logRef.current
    if (el && followRef.current) el.scrollTop = el.scrollHeight
  }, [logCount, operation?.pending])

  async function submit() {
    setBusy(true)
    setError('')
    try {
      const data = await post<{ operation: EipOperation }>(
        `/api/v1/servers/${server.id}/replace-eip/${copy.path}`,
      )
      setOperation(data.operation)
      setStep(2)
    } catch (err) {
      setError(err instanceof Error ? err.message : '提交失败')
    } finally {
      setBusy(false)
    }
  }

  /* -------------------------------------------------- 执行中 / 已收尾 */

  if (operation) {
    const done = !operation.pending
    const failed = done && operation.event?.status === 'error'
    return (
      <Modal
        title={copy.title}
        icon={<Network size={16} style={{ color: failed ? 'var(--red)' : 'var(--green)' }} />}
        onClose={onClose}
        footer={
          <>
            <span className="foot-note">{done ? '' : '执行期间会暂停这台机器的自动化操作'}</span>
            <span className="spacer" />
            {done ? (
              <button
                className="btn primary"
                onClick={() => onDone(failed ? `${copy.failed}，详情见事件` : copy.done)}
              >
                完成
              </button>
            ) : (
              <button className="btn" onClick={onClose}>
                后台继续
              </button>
            )}
          </>
        }
      >
        <div className="eip-progress-head">
          {done ? (
            failed ? (
              <TriangleAlert size={16} style={{ color: 'var(--red)' }} />
            ) : (
              <Check size={16} style={{ color: 'var(--green)' }} />
            )
          ) : (
            <LoaderCircle size={16} className="spin" />
          )}
          <strong>{operation.event?.title || `${copy.verb} IP 进行中`}</strong>
        </div>
        {(operation.old_ip || operation.new_ip) && (
          <div className="eip-ip-flow">
            <span className="addr-chip">
              {action === 'rollback' ? operation.new_ip || newIp || '—' : operation.old_ip || oldIp || '—'}
            </span>
            {action === 'rollback' && (
              <>
                <ArrowRight size={14} />
                <span className="addr-chip">{operation.old_ip || oldIp || '—'}</span>
              </>
            )}
          </div>
        )}
        {operation.warning && (
          <div className="auth-error">
            <TriangleAlert size={14} />
            {operation.warning}
          </div>
        )}
        <div
          className="eip-log"
          ref={logRef}
          onScroll={() => {
            const el = logRef.current
            // 用户往上翻看历史时别把他拽回底部
            if (el) followRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 48
          }}
        >
          {(operation.event?.progress ?? []).map((item) => (
            <div className="eip-log-row" key={`${item.ts}-${item.text}`}>
              <span className="eip-log-time">
                {new Date(item.ts * 1000).toLocaleTimeString('zh-CN', { hour12: false })}
              </span>
              <span>{item.text}</span>
            </div>
          ))}
          {!operation.event?.progress?.length && <div className="eip-log-row">等待执行…</div>}
        </div>
      </Modal>
    )
  }

  /* -------------------------------------------------- 核对 → 确认 */

  return (
    <Modal
      title={copy.title}
      icon={<Network size={16} style={{ color: 'var(--green)' }} />}
      onClose={onClose}
      footer={
        <>
          <span className="foot-note">第 {step + 1} / {STEPS.length} 步</span>
          <span className="spacer" />
          {step > 0 && (
            <button className="btn" onClick={() => setStep(step - 1)} disabled={busy}>
              <ArrowLeft size={13} /> 上一步
            </button>
          )}
          {step === 0 ? (
            <button className="btn primary" onClick={() => setStep(1)}>
              下一步 <ArrowRight size={13} />
            </button>
          ) : (
            <button className="btn primary" onClick={submit} disabled={busy}>
              {busy ? <LoaderCircle size={13} className="spin" /> : <Network size={13} />}
              {copy.confirm}
            </button>
          )}
        </>
      }
    >
      <ol className="eip-steps">
        {STEPS.map((label, index) => (
          <li
            key={label}
            className={`eip-step${index === step ? ' on' : ''}${index < step ? ' done' : ''}`}
          >
            <span className="eip-step-num">{index < step ? <Check size={11} /> : index + 1}</span>
            {label}
          </li>
        ))}
      </ol>

      {step === 0 && (
        <>
          <div className="field">
            <label>实例</label>
            <div className="meta-line" style={{ marginTop: 0 }}>
              <strong style={{ fontSize: 13 }}>{server.label}</strong>
              <code style={{ marginLeft: 8 }}>{server.instance_id || '未填实例 ID'}</code>
              {server.region_id && (
                <span className="card-region meta-right" title={server.region_id}>
                  <RegionFlag regionId={server.region_id} />
                  {regionLabel(server.region_id)}
                </span>
              )}
            </div>
          </div>

          <div className="field">
            <label>{action === 'rollback' ? 'IP 变化' : '要释放的 IP'}</label>
            <div className="meta-line" style={{ marginTop: 0 }}>
              {action === 'rollback' ? (
                <>
                  <span className="addr-chip">{fromIp || '—'}</span>
                  <ArrowRight size={14} />
                  <span className="addr-chip">{toIp || '—'}</span>
                </>
              ) : (
                <span className="addr-chip">{oldIp || '—'}</span>
              )}
            </div>
          </div>

          <div className="field">
            <label>接下来会做什么</label>
            <div className="eip-kv">
              {action === 'rollback' ? (
                <>
                  <div className="eip-kv-row">
                    <span className="eip-kv-key">1. 解绑新 IP</span>
                    <span className="eip-kv-value">{fromIp || '—'}</span>
                  </div>
                  <div className="eip-kv-row">
                    <span className="eip-kv-key">2. 绑回旧 IP</span>
                    <span className="eip-kv-value">{toIp || '—'}</span>
                  </div>
                  <div className="eip-kv-row">
                    <span className="eip-kv-key">3. 解析改回旧 IP</span>
                    <span className="eip-kv-value">按原记录恢复</span>
                  </div>
                  <div className="eip-kv-row">
                    <span className="eip-kv-key">4. 释放新 IP</span>
                    <span className="eip-kv-value">{fromIp || '—'}</span>
                  </div>
                </>
              ) : (
                <>
                  <div className="eip-kv-row">
                    <span className="eip-kv-key">1. 从带宽包移出</span>
                    <span className="eip-kv-value">{oldIp || '—'}</span>
                  </div>
                  <div className="eip-kv-row">
                    <span className="eip-kv-key">2. 释放该 IP</span>
                    <span className="eip-kv-value">停止闲置计费</span>
                  </div>
                </>
              )}
            </div>
          </div>
        </>
      )}

      {step === 1 && (
        <>
          <div className="eip-kv">
            {action === 'rollback' ? (
              <>
                <div className="eip-kv-row">
                  <span className="eip-kv-key">新 IP</span>
                  <span className="eip-kv-value">{fromIp || '—'}</span>
                </div>
                <div className="eip-kv-row">
                  <span className="eip-kv-key">回退到</span>
                  <span className="eip-kv-value">{toIp || '—'}</span>
                </div>
                <div className="eip-kv-row">
                  <span className="eip-kv-key">解析</span>
                  <span className="eip-kv-value">按原记录改回</span>
                </div>
                <div className="eip-kv-row">
                  <span className="eip-kv-key">新 IP</span>
                  <span className="eip-kv-value">回退后释放</span>
                </div>
              </>
            ) : (
              <>
                <div className="eip-kv-row">
                  <span className="eip-kv-key">要释放的 IP</span>
                  <span className="eip-kv-value">{oldIp || '—'}</span>
                </div>
                <div className="eip-kv-row">
                  <span className="eip-kv-key">新 IP</span>
                  <span className="eip-kv-value">{newIp || '—'}</span>
                </div>
                <div className="eip-kv-row">
                  <span className="eip-kv-key">释放后</span>
                  <span className="eip-kv-value">停止计费，不能找回</span>
                </div>
                <div className="eip-kv-row">
                  <span className="eip-kv-key">解析</span>
                  <span className="eip-kv-value">不受影响</span>
                </div>
              </>
            )}
          </div>
          <div className="auth-error" style={{ background: 'transparent', border: 'none', padding: 0 }}>
            <TriangleAlert size={14} />
            {action === 'rollback'
              ? `会先把新 IP ${fromIp || ''} 解绑，再把旧 IP ${toIp || ''} 绑回去并改回解析，整个过程有几十秒解析空窗。新 IP 随后释放，不能再找回。`
              : `${oldIp || '旧 IP'} 释放后无法找回，也不能再回退旧 IP。在用的新 IP ${newIp || ''} 不受影响。`}
          </div>
        </>
      )}

      {error && (
        <div className="auth-error">
          <TriangleAlert size={14} />
          {error}
        </div>
      )}
    </Modal>
  )
}
