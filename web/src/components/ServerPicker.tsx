import { useState } from 'react'
import { Check, HeartPulse, TriangleAlert } from 'lucide-react'
import { del } from '../api'
import { ownerBase, ownerIcon, ownerLabel, ownerTone } from '../owners'
import { regionLabel } from '../regions'
import type { Server } from '../types'
import { Modal, OwnerIcon } from './ui'
import { RegionFlag } from './RegionFlag'

type Props = {
  servers: Server[]
  /**
   * 正在编辑的是哪一类组：换班组（group）还是均衡组（balance）。
   * 决定「本组成员」的判定口径——均衡组成员在换班组里必须算占用，反之亦然。
   */
  currentKind?: 'group' | 'balance'
  /** 正在编辑的组 id：new 时为 undefined，用于区分「本组」和「别的组」 */
  currentGroupId?: number
  /** 本组其它行已经占用的实例 id，避免同一台被选两次 */
  taken: Set<number>
  onClose: () => void
  onPick: (server: Server) => void
  /** 取消保活成功后通知父级刷新实例归属 */
  onKeepaliveCleared?: () => void
}

/**
 * 选实例：一次列出全部机器，右侧标出它现在的归属。
 *
 * - 闲散手动：直接选中
 * - 单机保活：先问一句「取消保活并加入」，因为保活记录不删的话两边会抢同一台机器
 * - 已加入别的换班组 / 均衡组：灰掉，不给选（一台机器只能归一个流程管）
 */
export default function ServerPicker({
  servers,
  currentKind = 'group',
  currentGroupId,
  taken,
  onClose,
  onPick,
  onKeepaliveCleared,
}: Props) {
  const [confirming, setConfirming] = useState<Server | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  function pick(server: Server) {
    setError('')
    if (server.managed?.kind === 'keepalive') {
      setConfirming(server)
      return
    }
    onPick(server)
  }

  async function dropKeepalive(server: Server) {
    const keepaliveId = server.managed?.keepalive_id
    if (!keepaliveId) {
      setError('这条保活记录没有 ID，请到「单机保活」页手动移出后再选')
      return
    }
    setBusy(true)
    setError('')
    try {
      await del(`/api/v1/keepalives/${keepaliveId}`)
      onKeepaliveCleared?.()
      onPick(server)
    } catch (err) {
      setError(err instanceof Error ? err.message : '取消保活失败')
    } finally {
      setBusy(false)
    }
  }

  if (confirming) {
    const owner = confirming.managed
    return (
      <Modal
        title="取消单机保活并加入？"
        icon={<HeartPulse size={16} style={{ color: 'var(--amber)' }} />}
        onClose={() => !busy && setConfirming(null)}
        footer={
          <>
            <span style={{ fontSize: 12, color: 'var(--muted)' }}>
              {owner ? ownerLabel(owner) : ''}
            </span>
            <span className="spacer" />
            <button className="btn" onClick={() => setConfirming(null)} disabled={busy}>
              取消
            </button>
            <button className="btn primary" onClick={() => void dropKeepalive(confirming)} disabled={busy}>
              {busy ? '处理中…' : '取消保活并加入'}
            </button>
          </>
        }
      >
        <div className="confirm-body">
          <p className="confirm-text">
            {owner?.active
              ? `「${confirming.label}」现在归「单机保活」托管。`
              : `「${confirming.label}」有一条停用中的单机保活记录。`}
          </p>
          <p className="confirm-hint">
            加入这个组前会先删掉这台机器的保活配置（只删配置，机器不启停）；
            之后它只听这个组的调度。想反悔得重新加回单机保活。
          </p>
        </div>
        {error && (
          <div className="auth-error">
            <TriangleAlert size={14} />
            {error}
          </div>
        )}
      </Modal>
    )
  }

  return (
    <Modal
      title="选择实例"
      icon={<Check size={16} style={{ color: 'var(--green)' }} />}
      onClose={onClose}
      footer={
        <>
          <span style={{ fontSize: 12, color: 'var(--muted)' }}>
            灰掉的是已归其他流程的实例：一台只能归单机保活 / 联合换班 / 流量均衡其中之一
          </span>
          <span className="spacer" />
          <button className="btn" onClick={onClose}>
            关闭
          </button>
        </>
      }
    >
      {servers.length === 0 ? (
        <div className="hint">还没有实例，先去「实例管理」页添加</div>
      ) : (
        <div className="server-pick-list">
          {servers.map((server) => {
            const owner = server.managed ?? null
            // 本组自己的成员可以留在这里（编辑已有组时不至于把自己的机器灰掉）
            const sameGroup =
              owner?.kind === currentKind &&
              currentGroupId != null &&
              owner.group_id === currentGroupId
            // 别的换班组、均衡组都算占用；单机保活不灰，走上面「取消保活并加入」的确认
            const otherFlow = owner != null && !sameGroup && owner.kind !== 'keepalive'
            const used = taken.has(server.id)
            const blocked = otherFlow || used
            const reason = used
              ? '本组别的行已经选了这台'
              : otherFlow
                ? `已加入${ownerBase(owner)}，一台实例只能归一个流程管，先移出后再添加`
                : ''
            return (
              <button
                type="button"
                key={server.id}
                className={`server-pick-row${blocked ? ' is-disabled' : ''}`}
                disabled={blocked}
                title={reason || `选择「${server.label}」`}
                onClick={() => pick(server)}
              >
                <span className="server-pick-main">
                  <span className="server-pick-name">{server.label}</span>
                  <span className="server-pick-meta">
                    <code className="server-pick-id">{server.instance_id || '未填实例 ID'}</code>
                    <span className="server-pick-region" title={server.region_id}>
                      <RegionFlag regionId={server.region_id} size={14} />
                      <span>{regionLabel(server.region_id)}</span>
                    </span>
                  </span>
                </span>
                <span
                  className={`owner-tag ${ownerTone(owner)}${owner && !owner.active ? ' paused' : ''}`}
                  title={ownerLabel(owner)}
                >
                  <OwnerIcon kind={ownerIcon(owner)} />
                  <span className="owner-tag-text">{owner ? ownerBase(owner) : '闲散手动'}</span>
                </span>
                {used && <span className="server-pick-note">已在其他行</span>}
                {otherFlow && <span className="server-pick-note">已占用</span>}
              </button>
            )
          })}
        </div>
      )}
    </Modal>
  )
}
