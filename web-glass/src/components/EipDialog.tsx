import { useEffect, useRef, useState } from 'react'
import { LoaderCircle, Network, TriangleAlert } from 'lucide-react'
import { APIError, SLOW_TIMEOUT_MS, api, post } from '../api'
import { clockText } from '../time'
import type { EventItem, Server } from '../types'
import { Badge, Modal } from './ui'

type Operation = {
  event: EventItem
  old_ip: string
  new_ip: string
  pending: boolean
  reason: string
  warning: string
  dry_run: boolean
}

type Reply = { operation: Operation | null }

type Preview = {
  old_ip: string
  fields: Record<string, string>
  bandwidth_package_id: string
  confirmation: string
  problem: string
}

const steps = ['准备', '核对配置', '确认执行'] as const

function requestId(): string {
  const bytes = window.crypto.getRandomValues(new Uint8Array(16))
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('')
}

export default function EipDialog({
  server,
  onClose,
  onChange,
}: {
  server: Server
  onClose: () => void
  onChange: () => Promise<void>
}) {
  const path = `/api/v1/servers/${server.id}/replace-eip`
  const [operation, setOperation] = useState<Operation | null>(null)
  const [preview, setPreview] = useState<Preview | null>(null)
  const [step, setStep] = useState(0)
  const [checking, setChecking] = useState(true)
  const [sending, setSending] = useState(false)
  const [error, setError] = useState('')
  const [requestKey] = useState(requestId)
  const submitting = useRef(false)

  useEffect(() => {
    let disposed = false

    async function load() {
      try {
        const { operation: current } = await api<Reply>(path)
        if (disposed) return
        if (current && (current.pending || server.eip_pending)) {
          setOperation(current)
        }
      } catch (err) {
        if (!disposed) setError(err instanceof Error ? err.message : '读取更换 EIP 进度失败')
      } finally {
        if (!disposed) setChecking(false)
      }
    }

    void load()
    return () => {
      disposed = true
    }
  }, [path, server.eip_pending])

  const pollingEvent = operation?.pending ? operation.event.id : null
  useEffect(() => {
    if (pollingEvent === null) return
    let disposed = false
    let timer: number | undefined
    async function update() {
      try {
        const { operation: current } = await api<Reply>(`${path}?event_id=${pollingEvent}`)
        if (disposed) return
        if (!current || current.event.id !== pollingEvent) {
          setError('此操作的最新进度暂不可用')
          timer = window.setTimeout(() => void update(), 3000)
          return
        }
        setOperation(current)
        setError('')
        if (current.pending) {
          timer = window.setTimeout(() => void update(), current.event.status === 'running' ? 2000 : 10_000)
        } else {
          void onChange().catch(() => undefined)
        }
      } catch (err) {
        if (disposed) return
        setError(err instanceof Error ? err.message : '读取更换 EIP 进度失败')
        if (!(err instanceof APIError) || err.status !== 401) {
          timer = window.setTimeout(() => void update(), 3000)
        }
      }
    }
    timer = window.setTimeout(() => void update(), 1000)
    return () => {
      disposed = true
      window.clearTimeout(timer)
    }
  }, [path, pollingEvent, onChange])

  async function queryConfiguration() {
    if (checking || operation) return
    setStep(1)
    setChecking(true)
    setError('')
    setPreview(null)
    try {
      setPreview(await api<Preview>(`${path}/preview`, { timeoutMs: SLOW_TIMEOUT_MS, cache: 'no-store' }))
    } catch (err) {
      setError(err instanceof Error ? err.message : '查询 EIP 配置失败')
    } finally {
      setChecking(false)
    }
  }

  async function confirm() {
    if (step !== 2 || submitting.current || operation || checking || !preview?.confirmation) return
    submitting.current = true
    setSending(true)
    setError('')
    try {
      const result = await post<Reply>(path, {
        request_id: requestKey, expected_ip: preview.old_ip, confirmation: preview.confirmation,
      })
      setOperation(result.operation)
      void onChange().catch(() => undefined)
    } catch (err) {
      if (err instanceof APIError && err.status === 0) {
        setError('提交结果暂未确认。再次确认会复用本次请求。')
      } else {
        setError(err instanceof Error ? err.message : '提交更换 EIP 失败')
      }
    } finally {
      submitting.current = false
      setSending(false)
    }
  }

  const event = operation?.event
  const running = event?.status === 'running'
  const failed = event?.status === 'error'
  const close = () => { if (!submitting.current) onClose() }
  const back = () => {
    setError('')
    setStep(step - 1)
  }
  return (
    <Modal
      title={`更换 EIP · ${server.label}`}
      icon={<Network size={15} />}
      onClose={close}
      footer={
        <>
          <button className="btn ghost" disabled={sending} onClick={close}>
            {event ? '关闭' : '取消'}
          </button>
          {!event && step > 0 && (
            <button className="btn ghost" disabled={checking || sending} onClick={back}>上一步</button>
          )}
          {!event && step === 0 && (
            <button className="btn primary" disabled={checking} onClick={() => void queryConfiguration()}>下一步</button>
          )}
          {!event && step === 1 && (
            preview?.confirmation ? (
              <button className="btn primary" onClick={() => setStep(2)}>下一步</button>
            ) : (
              <button className="btn primary" disabled={checking} onClick={() => void queryConfiguration()}>
                {checking ? '正在查询…' : '重新查询'}
              </button>
            )
          )}
          {!event && step === 2 && (
            <button className="btn danger" disabled={sending || !preview?.confirmation} onClick={() => void confirm()}>
              {sending ? '正在提交…' : '确认更换 EIP'}
            </button>
          )}
        </>
      }
    >
      <div className="confirm-body">
        {!event && (
          <ol className="eip-steps" aria-label="更换 EIP 步骤">
            {steps.map((label, index) => (
              <li key={label} aria-current={index === step ? 'step' : undefined}>{label}</li>
            ))}
          </ol>
        )}
        {event ? (
          <>
            <div role="status">
              <Badge tone={running ? 'blue' : failed ? 'red' : operation.warning ? 'amber' : 'green'}>
                {running && <LoaderCircle size={12} className="spin" />}
                {running ? '进行中' : failed ? '更换失败' : '更换成功'}
              </Badge>
              {operation.dry_run && <span className="confirm-hint"> DRY_RUN 模拟</span>}
              <p className="confirm-text">旧 IP <code>{operation.old_ip || server.public_ip || '待确认'}</code></p>
              <p className="confirm-text">新 IP <code>{operation.new_ip || '尚未分配'}</code></p>
              {running && !event.progress.length && <p className="confirm-text">{event.detail}</p>}
              {failed && <p className="confirm-text">{operation.reason || event.detail}</p>}
              {operation.warning && <p className="confirm-text">{operation.warning}</p>}
            </div>
            <ol className="event-progress" aria-label="更换 EIP 进度">
              {event.progress.map((step, index) => (
                <li key={`${step.ts}-${index}`}>
                  <span className="event-progress-time">{clockText(step.ts)}</span>
                  <span className="event-progress-dot" />
                  <span className="event-progress-text">{step.text}</span>
                </li>
              ))}
            </ol>
          </>
        ) : step === 0 ? (
          <>
            {server.public_ip && <p className="confirm-text">面板记录的公网 IP <code>{server.public_ip}</code></p>}
            <p className="confirm-hint">点击「下一步」，面板会从阿里云查询当前 EIP，并在这里显示带宽、线路、计费方式和共享带宽包等配置。</p>
          </>
        ) : checking ? (
          <p className="confirm-hint" role="status">正在查询阿里云上的 EIP 配置…</p>
        ) : step === 1 && preview ? (
          <>
            {preview.old_ip && <p className="confirm-text">阿里云当前公网 IP <code>{preview.old_ip}</code></p>}
            {Object.keys(preview.fields).length > 0 && (
              <dl className="eip-preview" aria-label="当前 EIP 配置">
                {Object.entries(preview.fields).map(([label, value]) => (
                  <div key={label}>
                    <dt>{label}</dt>
                    <dd>{value}</dd>
                  </div>
                ))}
              </dl>
            )}
            {preview.problem ? (
              <p className="auth-error" role="alert">{preview.problem}</p>
            ) : preview.bandwidth_package_id ? (
              <p className="confirm-text">新 EIP 按上方的独立带宽和计费配置申请，先加入同一个共享带宽包，再切换实例。</p>
            ) : (
              <p className="confirm-text">新 EIP 将沿用上方的地域、峰值带宽、线路、计费方式和已知资源组，使用系统分配的资源名称。</p>
            )}
          </>
        ) : step === 2 && preview ? (
          <>
            <p className="confirm-text">将为 <code>{preview.old_ip}</code> 申请并切换到新 EIP。</p>
            {preview.bandwidth_package_id && (
              <p className="confirm-hint">新旧 EIP 会短暂同时占用原共享带宽包的名额。确认新 EIP 绑定后会移出并释放旧 EIP。</p>
            )}
            <p className="confirm-hint">切换期间公网连接会短暂中断，DNS 缓存可能延长影响。</p>
            <p className="auth-error"><TriangleAlert size={16} aria-hidden="true" /><strong>闲置EIP会收费</strong></p>
            <p className="confirm-hint">实际金额以阿里云账单为准。DDNS 更新失败会记录告警，已确认的新 EIP 会继续使用，旧 EIP 仍会释放。</p>
          </>
        ) : null}
        {error && <p className="auth-error" role="alert">{error}</p>}
      </div>
    </Modal>
  )
}
