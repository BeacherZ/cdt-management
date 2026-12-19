import { useEffect, useRef, useState } from 'react'
import QRCode from 'qrcode'
import {
  Check,
  Copy,
  Download,
  FileKey2,
  KeyRound,
  LoaderCircle,
  ShieldAlert,
  ShieldCheck,
  Upload,
} from 'lucide-react'
import { post } from '../api'
import type { Settings } from '../types'
import { Badge, Switch } from './ui'

type BackupSummary = {
  app_version: string
  exported_at: number
  counts: {
    servers: number
    keepalives: number
    shift_groups: number
    balance_groups: number
    dns_records: number
    settings: number
  }
}

type Props = {
  section: 'security' | 'backup'
  settings: Settings
  notifyOnLogin: boolean
  onToggleNotifyLogin: (next: boolean) => void
  onChanged: () => Promise<void> | void
  onNotify: (text: string, tone?: 'ok' | 'err' | 'info') => void
}

function fmtTs(ts: number): string {
  if (!ts) return '—'
  const d = new Date(ts * 1000)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

export default function SecurityBackupPanel({
  section,
  settings,
  notifyOnLogin,
  onToggleNotifyLogin,
  onChanged,
  onNotify,
}: Props) {
  // ---- 2FA 状态 ----
  const [setupData, setSetupData] = useState<{ secret: string; uri: string } | null>(null)
  const [qrUrl, setQrUrl] = useState('')
  const [enablePwd, setEnablePwd] = useState('')
  const [enableCode, setEnableCode] = useState('')
  const [recoveryCodes, setRecoveryCodes] = useState<string[] | null>(null)
  const [disabling, setDisabling] = useState(false)
  const [disablePwd, setDisablePwd] = useState('')
  const [disableCode, setDisableCode] = useState('')
  const [totpBusy, setTotpBusy] = useState(false)
  const [copiedKey, setCopiedKey] = useState('')

  // ---- 加密备份 / 恢复状态 ----
  const [exportPass, setExportPass] = useState('')
  const [exportPass2, setExportPass2] = useState('')
  const [exportBusy, setExportBusy] = useState(false)

  const fileRef = useRef<HTMLInputElement>(null)
  const [restoreFileName, setRestoreFileName] = useState('')
  const [restoreContent, setRestoreContent] = useState('')
  const [restorePass, setRestorePass] = useState('')
  const [preview, setPreview] = useState<BackupSummary | null>(null)
  const [restoreBusy, setRestoreBusy] = useState(false)

  const totpEnabled = Boolean(settings.totp_enabled)

  useEffect(() => {
    if (!setupData?.uri) {
      setQrUrl('')
      return
    }
    let alive = true
    void QRCode.toDataURL(setupData.uri, {
      width: 176,
      margin: 2,
      errorCorrectionLevel: 'M',
      color: { dark: '#0f172a', light: '#ffffff' },
    })
      .then((url) => {
        if (alive) setQrUrl(url)
      })
      .catch(() => {
        if (alive) setQrUrl('')
      })
    return () => {
      alive = false
    }
  }, [setupData?.uri])

  function copyText(key: string, text: string, label: string) {
    void navigator.clipboard?.writeText(text)
    setCopiedKey(key)
    onNotify(`已复制${label}`, 'ok')
    window.setTimeout(() => setCopiedKey((cur) => (cur === key ? '' : cur)), 1600)
  }

  async function start2faSetup() {
    setTotpBusy(true)
    try {
      const res = await post<{ secret: string; uri: string }>('/api/v1/auth/2fa/setup')
      setSetupData(res)
      setRecoveryCodes(null)
      setEnablePwd('')
      setEnableCode('')
    } catch (err) {
      onNotify(err instanceof Error ? err.message : '生成密钥失败', 'err')
    } finally {
      setTotpBusy(false)
    }
  }

  async function confirm2faEnable() {
    if (!setupData) return
    if (!enablePwd || !enableCode.trim()) {
      onNotify('请填写当前登录密码和 6 位动态验证码', 'err')
      return
    }
    setTotpBusy(true)
    try {
      const res = await post<{ ok: boolean; recovery_codes: string[] }>('/api/v1/auth/2fa/enable', {
        secret: setupData.secret,
        password: enablePwd,
        code: enableCode.trim(),
      })
      setRecoveryCodes(res.recovery_codes)
      setSetupData(null)
      setEnablePwd('')
      setEnableCode('')
      onNotify('二步验证已开启，请妥善保存恢复码', 'ok')
      await onChanged()
    } catch (err) {
      onNotify(err instanceof Error ? err.message : '开启失败', 'err')
    } finally {
      setTotpBusy(false)
    }
  }

  async function confirm2faDisable() {
    if (!disablePwd || !disableCode.trim()) {
      onNotify('请填写当前密码与 6 位验证码（或恢复码）', 'err')
      return
    }
    setTotpBusy(true)
    try {
      await post('/api/v1/auth/2fa/disable', {
        password: disablePwd,
        code: disableCode.trim(),
      })
      setDisabling(false)
      setDisablePwd('')
      setDisableCode('')
      setRecoveryCodes(null)
      onNotify('二步验证已关闭', 'info')
      await onChanged()
    } catch (err) {
      onNotify(err instanceof Error ? err.message : '关闭失败', 'err')
    } finally {
      setTotpBusy(false)
    }
  }

  async function doExport() {
    if (exportPass.length < 8) {
      onNotify('备份口令至少需要 8 个字符', 'err')
      return
    }
    if (exportPass !== exportPass2) {
      onNotify('两次输入的备份口令不一致', 'err')
      return
    }
    setExportBusy(true)
    try {
      const res = await post<{ filename: string; backup: Record<string, unknown>; summary: BackupSummary }>(
        '/api/v1/backup/export',
        { passphrase: exportPass },
      )
      const blob = new Blob([JSON.stringify(res.backup, null, 2)], { type: 'application/json' })
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = res.filename || 'cdt-backup.cdtbackup.json'
      a.click()
      URL.revokeObjectURL(url)
      setExportPass('')
      setExportPass2('')
      onNotify(`已导出加密备份（${res.summary.counts.servers} 台实例）`, 'ok')
    } catch (err) {
      onNotify(err instanceof Error ? err.message : '导出失败', 'err')
    } finally {
      setExportBusy(false)
    }
  }

  async function doPreview() {
    if (!restoreContent) {
      onNotify('请先选择备份文件', 'err')
      return
    }
    if (!restorePass) {
      onNotify('请输入备份口令', 'err')
      return
    }
    setRestoreBusy(true)
    try {
      const res = await post<{ summary: BackupSummary }>('/api/v1/backup/preview', {
        passphrase: restorePass,
        content: restoreContent,
      })
      setPreview(res.summary)
      onNotify('口令校验通过，请确认内容后执行恢复', 'ok')
    } catch (err) {
      setPreview(null)
      onNotify(err instanceof Error ? err.message : '校验失败', 'err')
    } finally {
      setRestoreBusy(false)
    }
  }

  async function doRestore() {
    if (!restoreContent || !restorePass || !preview) return
    setRestoreBusy(true)
    try {
      const res = await post<{ summary: BackupSummary }>('/api/v1/backup/restore', {
        passphrase: restorePass,
        content: restoreContent,
      })
      setPreview(null)
      setRestoreContent('')
      setRestoreFileName('')
      setRestorePass('')
      if (fileRef.current) fileRef.current.value = ''
      onNotify(`已恢复配置（${res.summary.counts.servers} 台实例），正在刷新面板`, 'ok')
      await onChanged()
    } catch (err) {
      onNotify(err instanceof Error ? err.message : '恢复失败', 'err')
    } finally {
      setRestoreBusy(false)
    }
  }

  return (
    <div className="sb-stack">
      {section === 'security' && (
        <>
          {/* 二步验证（TOTP 2FA） */}
          <div className="section-head">
        <h2>
          <ShieldCheck size={14} /> 登录安全与二步验证（2FA）
        </h2>
        <Badge tone={totpEnabled ? 'green' : 'gray'}>
          {totpEnabled ? '2FA 已开启' : '2FA 未开启'}
        </Badge>
      </div>

      <Switch
        label="异常登录通知"
        hint="新 IP 登录、连续输错 3 次密码或使用恢复码登录时，通过已启用的通知渠道推送提醒"
        checked={notifyOnLogin}
        onChange={onToggleNotifyLogin}
      />

      <div className="sb-box">
        <div className="sb-row">
          <div>
            <div className="sb-title">TOTP 动态口令保护</div>
            <div className="sb-sub">
              兼容 Google Authenticator、1Password、Bitwarden 等标准验证器。
              {totpEnabled && (
                <>
                  {' '}
                  剩余一次性恢复码：<strong className="mono">{settings.totp_recovery_remaining ?? 0}</strong> 个
                </>
              )}
              {settings.last_login_ip && (
                <>
                  {' '}
                  · 最近登录 IP：<code className="mono">{settings.last_login_ip}</code>
                </>
              )}
            </div>
          </div>

          {!totpEnabled && !setupData && (
            <button type="button" className="btn primary sm" disabled={totpBusy} onClick={() => void start2faSetup()}>
              {totpBusy ? <LoaderCircle size={13} className="spin" /> : <KeyRound size={13} />}
              开启二步验证
            </button>
          )}
          {totpEnabled && !disabling && (
            <button type="button" className="btn sm" onClick={() => setDisabling(true)}>
              关闭二步验证
            </button>
          )}
        </div>

        {setupData && (
          <div className="sb-subpanel">
            <div className="sb-qr-layout">
              <div className="sb-qr-box">
                {qrUrl ? (
                  <img src={qrUrl} alt="2FA 二维码" width={168} height={168} className="sb-qr-img" />
                ) : (
                  <div className="sb-qr-loading">
                    <LoaderCircle size={18} className="spin" />
                  </div>
                )}
                <span className="sb-qr-hint">验证器 App 扫一扫绑定</span>
              </div>

              <div className="sb-qr-form">
                <div className="sb-sub">
                  打开 Google Authenticator / 1Password / Bitwarden 扫描左侧二维码，或手动输入下方密钥：
                </div>
                <div className="sb-secret-line">
                  <span className="sb-secret-label">手动密钥</span>
                  <code className="mono sb-secret-code">{setupData.secret}</code>
                  <button
                    type="button"
                    className="btn ghost sm"
                    onClick={() => copyText('secret', setupData.secret, '密钥')}
                  >
                    {copiedKey === 'secret' ? <Check size={12} /> : <Copy size={12} />} 复制
                  </button>
                </div>
                <div className="form-grid">
                  <div className="field">
                    <label>当前登录密码</label>
                    <input
                      type="password"
                      className="input"
                      value={enablePwd}
                      onChange={(e) => setEnablePwd(e.target.value)}
                      placeholder="确认本人操作"
                    />
                  </div>
                  <div className="field">
                    <label>验证器 6 位动态码</label>
                    <input
                      className="input mono"
                      value={enableCode}
                      onChange={(e) => setEnableCode(e.target.value)}
                      placeholder="例如 123456"
                      maxLength={8}
                    />
                  </div>
                </div>
                <div className="sb-actions">
                  <button type="button" className="btn primary sm" disabled={totpBusy} onClick={() => void confirm2faEnable()}>
                    {totpBusy ? <LoaderCircle size={13} className="spin" /> : <ShieldCheck size={13} />}
                    确认开启 2FA
                  </button>
                  <button type="button" className="btn ghost sm" onClick={() => setSetupData(null)}>
                    取消
                  </button>
                </div>
              </div>
            </div>
          </div>
        )}

        {recoveryCodes && recoveryCodes.length > 0 && (
          <div className="sb-subpanel sb-recovery">
            <div className="sb-row" style={{ marginBottom: 8 }}>
              <div className="sb-title" style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                <ShieldAlert size={14} style={{ color: 'var(--amber)' }} />
                请立即保存以下 8 个一次性恢复码（仅展示这一次）
              </div>
              <button
                type="button"
                className="btn sm"
                onClick={() => copyText('rc', recoveryCodes.join('\n'), '全部恢复码')}
              >
                {copiedKey === 'rc' ? <Check size={12} /> : <Copy size={12} />} 复制全部
              </button>
            </div>
            <div className="sb-rc-grid">
              {recoveryCodes.map((c) => (
                <code key={c} className="mono sb-rc-item">
                  {c}
                </code>
              ))}
            </div>
          </div>
        )}

        {disabling && (
          <div className="sb-subpanel">
            <div className="form-grid">
              <div className="field">
                <label>当前登录密码</label>
                <input
                  type="password"
                  className="input"
                  value={disablePwd}
                  onChange={(e) => setDisablePwd(e.target.value)}
                />
              </div>
              <div className="field">
                <label>6 位验证码或恢复码</label>
                <input
                  className="input mono"
                  value={disableCode}
                  onChange={(e) => setDisableCode(e.target.value)}
                  placeholder="6 位数字或 XXXX-XXXX"
                />
              </div>
            </div>
            <div className="sb-actions">
              <button type="button" className="btn danger sm" disabled={totpBusy} onClick={() => void confirm2faDisable()}>
                {totpBusy ? <LoaderCircle size={13} className="spin" /> : null}
                确认关闭 2FA
              </button>
              <button type="button" className="btn ghost sm" onClick={() => setDisabling(false)}>
                取消
              </button>
            </div>
          </div>
        )}
      </div>

      {/* 加密备份与恢复 */}
        </>
      )}

      {section === 'backup' && (
        <>
          <div className="section-head">
            <h2>
              <FileKey2 size={14} /> 配置加密备份与恢复
            </h2>
          </div>

      <div className="sb-two-col">
        <div className="sb-box">
          <div className="sb-title" style={{ marginBottom: 4 }}>导出加密备份</div>
          <div className="sb-sub" style={{ marginBottom: 10 }}>
            使用 AES-256-GCM + PBKDF2 口令加密打包全部实例、AK/SK、换班/均衡/保活/DNS、通知配置与近 30 天流量采样，支持跨宿主机直接迁移。口令仅用于本次加密且服务端不保存，请妥善保管。
          </div>
          <div className="field">
            <label>设置加密口令（至少 8 位）</label>
            <input
              type="password"
              className="input"
              value={exportPass}
              onChange={(e) => setExportPass(e.target.value)}
              placeholder="请牢记此口令，恢复时必须提供"
            />
          </div>
          <div className="field" style={{ marginTop: 8 }}>
            <label>确认加密口令</label>
            <input
              type="password"
              className="input"
              value={exportPass2}
              onChange={(e) => setExportPass2(e.target.value)}
              placeholder="再次输入口令"
            />
          </div>
          <div className="sb-actions">
            <button type="button" className="btn primary sm" disabled={exportBusy} onClick={() => void doExport()}>
              {exportBusy ? <LoaderCircle size={13} className="spin" /> : <Download size={13} />}
              导出加密备份
            </button>
          </div>
        </div>

        <div className="sb-box">
          <div className="sb-title" style={{ marginBottom: 4 }}>从备份恢复</div>
          <div className="sb-sub" style={{ marginBottom: 10 }}>
            恢复会覆盖当前实例与规则，自动用本机主密钥重加密凭据；<strong>不会覆盖当前管理员密码与 2FA</strong>。
            若实例装过 <code>vnstat</code> 探针，新宿主机需绑定相同的对外访问域名/HTTPS 地址才能无缝继续上报（换了域名可在恢复后重新复制安装命令覆盖）。
          </div>
          <div className="field">
            <label>选择备份文件（.cdtbackup.json）</label>
            <div className="sb-file-row">
              <input
                ref={fileRef}
                type="file"
                accept=".json,.cdtbackup.json"
                style={{ display: 'none' }}
                onChange={(e) => {
                  const file = e.target.files?.[0]
                  if (!file) return
                  setRestoreFileName(file.name)
                  setPreview(null)
                  const reader = new FileReader()
                  reader.onload = () => setRestoreContent(String(reader.result || ''))
                  reader.readAsText(file)
                }}
              />
              <button type="button" className="btn sm" onClick={() => fileRef.current?.click()}>
                <Upload size={13} /> 选择文件
              </button>
              <span className="sb-file-name mono">{restoreFileName || '未选择文件'}</span>
            </div>
          </div>
          <div className="field" style={{ marginTop: 8 }}>
            <label>备份口令</label>
            <input
              type="password"
              className="input"
              value={restorePass}
              onChange={(e) => {
                setRestorePass(e.target.value)
                setPreview(null)
              }}
              placeholder="输入导出时设置的口令"
            />
          </div>

          {preview && (
            <div className="sb-preview">
              <div>
                备份时间：<span className="mono">{fmtTs(preview.exported_at)}</span> · 版本{' '}
                <span className="mono">v{preview.app_version || '—'}</span>
              </div>
              <div className="sb-preview-counts">
                <span>实例 {preview.counts.servers}</span>
                <span>保活 {preview.counts.keepalives}</span>
                <span>换班组 {preview.counts.shift_groups}</span>
                <span>均衡组 {preview.counts.balance_groups}</span>
                <span>DNS {preview.counts.dns_records}</span>
              </div>
            </div>
          )}

          <div className="sb-actions">
            {!preview ? (
              <button type="button" className="btn sm" disabled={restoreBusy} onClick={() => void doPreview()}>
                {restoreBusy ? <LoaderCircle size={13} className="spin" /> : <FileKey2 size={13} />}
                校验并预览
              </button>
            ) : (
              <>
                <button type="button" className="btn danger sm" disabled={restoreBusy} onClick={() => void doRestore()}>
                  {restoreBusy ? <LoaderCircle size={13} className="spin" /> : null}
                  确认覆盖恢复
                </button>
                <button type="button" className="btn ghost sm" onClick={() => setPreview(null)}>
                  取消
                </button>
              </>
            )}
          </div>
        </div>
      </div>
        </>
      )}
    </div>
  )
}
