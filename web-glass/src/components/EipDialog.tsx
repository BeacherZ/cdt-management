import { useEffect, useRef, useState } from 'react'
import {
  ArrowLeft,
  ArrowRight,
  Check,
  Globe2,
  LoaderCircle,
  RefreshCw,
  TriangleAlert,
} from 'lucide-react'
import { api, post } from '../api'
import type { EipOperation, EipPreview, Server } from '../types'
import { Modal } from './ui'

type Props = {
  server: Server
  onClose: () => void
  /** 换完之后回调：父组件刷新列表并提示 */
  onDone: (message: string) => void
}

/** 四步：准备 → 核对配置 → 换完怎么处理 → 确认执行 */
const STEPS = ['准备', '核对配置', '换完怎么处理', '确认执行']

function newRequestId(): string {
  const cryptoObj = window.crypto
  if (cryptoObj && 'randomUUID' in cryptoObj) return cryptoObj.randomUUID().replace(/-/g, '')
  // 老浏览器兜底：32 位十六进制，后端只要求 uuid 形态
  return Array.from({ length: 32 }, () => Math.floor(Math.random() * 16).toString(16)).join('')
}

/**
 * 更换 EIP。
 *
 * 分成四步不是为了好看：换 IP 会有一段解析空窗，用户在动手之前必须看清
 * 「按什么规格换」「换完旧 IP 怎么处理」。第 3 步的两个选项决定了结尾：
 * - 释放旧 IP：换完立刻释放，最省钱，但新 IP 不好用就回不去了
 * - 保留旧 IP：旧 IP 留在账号里（未绑定，闲置计费约 ¥0.02/小时），
 *   卡片上会出现「退回旧 IP / 释放旧 IP」两个按钮，随时可以退
 */
export default function EipDialog({ server, onClose, onDone }: Props) {
  const [step, setStep] = useState(0)
  const [preview, setPreview] = useState<EipPreview | null>(null)
  const [loading, setLoading] = useState(true)
  const [problem, setProblem] = useState('')
  const [keepOld, setKeepOld] = useState(false)
  const [operation, setOperation] = useState<EipOperation | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const requestId = useRef(newRequestId())
  const timer = useRef(0)

  async function load(force: boolean) {
    setLoading(true)
    setProblem('')
    try {
      const data = await api<EipPreview>(
        `/api/v1/servers/${server.id}/replace-eip/preview${force ? '?force=1' : ''}`,
      )
      setPreview(data)
      setProblem(data.problem || '')
    } catch (err) {
      // 这里几乎不会走到：预览接口自己吞掉超时，永远返回 200 + problem
      setProblem(err instanceof Error ? err.message : '查询失败')
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void load(false)
    return () => window.clearInterval(timer.current)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // 执行期间每 2 秒读一次任务进度；收尾后停掉，交给用户点「完成」
  useEffect(() => {
    if (!operation?.pending) {
      window.clearInterval(timer.current)
      return
    }
    timer.current = window.setInterval(() => {
      void api<{ operation: EipOperation | null }>(
        `/api/v1/servers/${server.id}/replace-eip`,
      )
        .then((data) => {
          if (data.operation) setOperation(data.operation)
        })
        .catch(() => {
          /* 轮询失败不打断流程，下一轮再来 */
        })
    }, 2000)
    return () => window.clearInterval(timer.current)
  }, [operation?.pending, server.id])

  async function submit() {
    if (!preview) return
    setBusy(true)
    setError('')
    try {
      const data = await post<{ operation: EipOperation }>(
        `/api/v1/servers/${server.id}/replace-eip`,
        {
          request_id: requestId.current,
          expected_ip: preview.old_ip,
          confirmation: preview.confirmation,
          keep_old: keepOld,
        },
      )
      setOperation(data.operation)
    } catch (err) {
      setError(err instanceof Error ? err.message : '提交失败')
    } finally {
      setBusy(false)
    }
  }

  const ready = Boolean(preview?.confirmation)
  const fields = Object.entries(preview?.fields ?? {})

  /* -------------------------------------------------- 执行中 / 已收尾 */

  if (operation) {
    const done = !operation.pending
    const failed = done && operation.event?.status === 'error'
    return (
      <Modal
        title="更换 EIP"
        icon={<Globe2 size={16} style={{ color: 'var(--green)' }} />}
        onClose={onClose}
        footer={
          <>
            <span className="foot-note">
              {done ? '' : '换 IP 期间会自动暂停这台机器的启停、换班与均衡'}
            </span>
            <span className="spacer" />
            {done ? (
              <button
                className="btn primary"
                onClick={() =>
                  onDone(
                    failed
                      ? '更换 EIP 失败，详情见事件'
                      : operation.old_kept
                        ? 'EIP 已更换，旧 IP 已保留，可随时退回'
                        : 'EIP 已更换',
                  )
                }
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
          <strong>{operation.event?.title || '正在更换 EIP'}</strong>
        </div>
        <div className="eip-ip-flow">
          <span className="addr-chip">{operation.old_ip || preview?.old_ip || '—'}</span>
          <ArrowRight size={14} />
          <span className="addr-chip">
            {operation.new_ip || (operation.pending ? '申请中…' : '—')}
          </span>
        </div>
        {operation.old_kept && (
          <div className="hint">
            旧 IP {operation.old_ip} 未释放，仍挂在账号里（未绑定，按闲置计费）。
            在实例卡片上可以「退回旧 IP」或「释放旧 IP」。
          </div>
        )}
        {operation.warning && (
          <div className="auth-error">
            <TriangleAlert size={14} />
            {operation.warning}
          </div>
        )}
        <div className="eip-log">
          {(operation.event?.progress ?? []).slice(-8).map((item) => (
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

  /* -------------------------------------------------- 四步流程 */

  return (
    <Modal
      title="更换 EIP"
      icon={<Globe2 size={16} style={{ color: 'var(--green)' }} />}
      onClose={onClose}
      wide
      footer={
        <>
          <span className="foot-note">
            {step === 3 ? '执行期间会暂停这台机器的自动化操作' : `第 ${step + 1} / ${STEPS.length} 步`}
          </span>
          <span className="spacer" />
          {step > 0 && (
            <button className="btn" onClick={() => setStep(step - 1)} disabled={busy}>
              <ArrowLeft size={13} /> 上一步
            </button>
          )}
          {step < 3 ? (
            <button
              className="btn primary"
              onClick={() => setStep(step + 1)}
              disabled={!ready || loading}
            >
              下一步 <ArrowRight size={13} />
            </button>
          ) : (
            <button className="btn primary" onClick={submit} disabled={busy || !ready}>
              {busy ? <LoaderCircle size={13} className="spin" /> : <Globe2 size={13} />}
              确认执行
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
            </div>
            <div className="hint">
              只支持绑定在 ECS 上的普通按量 EIP；固定公网 IP、预付费或带宽计费的实例不支持。
            </div>
          </div>

          <div className="field">
            <label>当前公网 IP</label>
            <div className="meta-line" style={{ marginTop: 0 }}>
              <span className="addr-chip">{preview?.old_ip || server.public_ip || '—'}</span>
              {loading && <span className="hint">正在读取 EIP 配置…</span>}
            </div>
          </div>

          {problem && (
            <div className="auth-error">
              <TriangleAlert size={14} />
              <span style={{ flex: 1 }}>{problem}</span>
              <button className="btn ghost sm" onClick={() => void load(true)} disabled={loading}>
                <RefreshCw size={12} /> 重新查询
              </button>
            </div>
          )}
        </>
      )}

      {step === 1 && (
        <>
          <div className="eip-kv">
            {fields.map(([key, value]) => (
              <div className="eip-kv-row" key={key}>
                <span className="eip-kv-key">{key}</span>
                <span className="eip-kv-value" title={value}>
                  {value}
                </span>
              </div>
            ))}
          </div>
          <div className="hint">
            新 EIP 按上面这套配置申请：带宽、线路、计费方式、资源组都保持一致
            {preview?.bandwidth_package_id ? '，并先加入原共享带宽包再切换' : ''}。
          </div>
          <div style={{ marginTop: 8 }}>
            <button className="btn ghost sm" onClick={() => void load(true)} disabled={loading}>
              {loading ? <LoaderCircle size={12} className="spin" /> : <RefreshCw size={12} />}
              重新查询
            </button>
          </div>
        </>
      )}

      {step === 2 && (
        <>
          <div className="eip-choices">
            <button
              type="button"
              className={`eip-choice${keepOld ? '' : ' on'}`}
              onClick={() => setKeepOld(false)}
            >
              <span className="eip-choice-head">
                <strong>换完释放旧 IP</strong>
                {!keepOld && <Check size={14} />}
              </span>
              <span className="eip-choice-body">
                旧 IP 立即释放、停止计费。新 IP 不好用就只能再换一次。
              </span>
              <span className="eip-choice-note">省钱，适合确定要换的情况</span>
            </button>
            <button
              type="button"
              className={`eip-choice${keepOld ? ' on' : ''}`}
              onClick={() => setKeepOld(true)}
            >
              <span className="eip-choice-head">
                <strong>先保留旧 IP</strong>
                {keepOld && <Check size={14} />}
              </span>
              <span className="eip-choice-body">
                旧 IP 解绑但不释放，留在账号里当退路。之后在实例卡片上可以「退回旧 IP」
                或「释放旧 IP」。
              </span>
              <span className="eip-choice-note">旧 IP 闲置计费约 ¥0.02/小时</span>
            </button>
          </div>
          <div className="hint">
            「保留旧 IP」不是自动退回：换完先按新 IP 跑，确认没问题再释放旧 IP，有问题就点退回。
          </div>
        </>
      )}

      {step === 3 && (
        <>
          <div className="eip-kv">
            <div className="eip-kv-row">
              <span className="eip-kv-key">旧 IP</span>
              <span className="eip-kv-value">{preview?.old_ip || '—'}</span>
            </div>
            <div className="eip-kv-row">
              <span className="eip-kv-key">申请规格</span>
              <span className="eip-kv-value">
                {preview?.fields['峰值带宽'] || '—'} / {preview?.fields['线路'] || '—'} /{' '}
                {preview?.fields['公网计费'] || '—'}
              </span>
            </div>
            <div className="eip-kv-row">
              <span className="eip-kv-key">旧 IP 处理</span>
              <span className="eip-kv-value">{keepOld ? '保留（可退回）' : '换完立即释放'}</span>
            </div>
            <div className="eip-kv-row">
              <span className="eip-kv-key">DDNS</span>
              <span className="eip-kv-value">换完后自动改指向新 IP</span>
            </div>
          </div>
          <div className="auth-error" style={{ background: 'transparent', border: 'none', padding: 0 }}>
            <TriangleAlert size={14} />
            切换过程中有几十秒到一两分钟的解析空窗；实例必须处于运行或已停机状态，且当前没有启停 /
            换班 / 均衡任务在跑。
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
