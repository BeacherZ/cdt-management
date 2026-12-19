import { useState, type FormEvent } from 'react'
import { ArrowRight, KeyRound, LoaderCircle, LockKeyhole, ShieldCheck, TriangleAlert, UserCog } from 'lucide-react'
import { post } from '../api'

type Props = {
  mode: 'setup' | 'login'
  brand: string
  onDone: () => void
}

export default function Auth({ mode, brand, onDone }: Props) {
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [confirm, setConfirm] = useState('')
  const [need2fa, setNeed2fa] = useState(false)
  const [totpCode, setTotpCode] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  async function submit(event: FormEvent) {
    event.preventDefault()
    setError('')
    if (mode === 'setup') {
      if (password.length < 10) {
        setError('密码至少 10 个字符')
        return
      }
      if (password !== confirm) {
        setError('两次输入的密码不一致')
        return
      }
    }
    setBusy(true)
    try {
      if (mode === 'setup') {
        await post('/api/v1/setup', { username, password })
        onDone()
      } else {
        const res = await post<{ ok?: boolean; require_2fa?: boolean }>('/api/v1/auth/login', {
          username,
          password,
          totp_code: need2fa ? totpCode.trim() : '',
        })
        if (res.require_2fa) {
          setNeed2fa(true)
          setTotpCode('')
          return
        }
        onDone()
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '操作失败')
    } finally {
      setBusy(false)
    }
  }

  const isSetup = mode === 'setup'

  return (
    <div className="auth">
      <form className="card auth-card" onSubmit={submit}>
        <div className="auth-brand">
          <div className="brand-mark">
            {isSetup ? <ShieldCheck size={21} /> : <LockKeyhole size={20} />}
          </div>
          <div className="brand-text">
            <strong>{brand}</strong>
          </div>
        </div>

        <div>
          <h1>{isSetup ? '设置管理员账号' : '登录面板'}</h1>
          <p className="lede">
            {isSetup
              ? '首次使用，先创建管理员。密码用于登录面板，不会发送到任何第三方；AccessKey 等凭据会另外用本机主密钥加密存储。'
              : '输入管理员账号进入控制台。连续失败 8 次会锁定 5 分钟。'}
          </p>
        </div>

        <div className="auth-form">
          {!need2fa ? (
            <>
              <div className="field">
                <label htmlFor="username">
                  <UserCog size={13} /> 用户名
                </label>
                <input
                  id="username"
                  className="input"
                  value={username}
                  autoComplete="username"
                  autoFocus
                  onChange={(event) => setUsername(event.target.value)}
                  placeholder={isSetup ? '例如 admin' : ''}
                  required
                />
              </div>

              <div className="field">
                <label htmlFor="password">
                  <LockKeyhole size={13} /> 密码
                </label>
                <input
                  id="password"
                  className="input"
                  type="password"
                  value={password}
                  autoComplete={isSetup ? 'new-password' : 'current-password'}
                  onChange={(event) => setPassword(event.target.value)}
                  placeholder={isSetup ? '至少 10 个字符' : ''}
                  required
                />
              </div>

              {isSetup && (
                <div className="field">
                  <label htmlFor="confirm">
                    <LockKeyhole size={13} /> 确认密码
                  </label>
                  <input
                    id="confirm"
                    className="input"
                    type="password"
                    value={confirm}
                    autoComplete="new-password"
                    onChange={(event) => setConfirm(event.target.value)}
                    required
                  />
                </div>
              )}
            </>
          ) : (
            <div className="field">
              <label htmlFor="totp-code">
                <KeyRound size={13} /> 二步验证码 / 恢复码
              </label>
              <input
                id="totp-code"
                className="input mono"
                value={totpCode}
                autoComplete="one-time-code"
                autoFocus
                onChange={(event) => setTotpCode(event.target.value)}
                placeholder="输入验证器 6 位数字或 XXXX-XXXX 恢复码"
                required
              />
            </div>
          )}

          {error && (
            <div className="auth-error">
              <TriangleAlert size={14} />
              {error}
            </div>
          )}

          <button className="btn primary block" type="submit" disabled={busy}>
            {busy ? <LoaderCircle size={15} className="spin" /> : <ArrowRight size={15} />}
            {isSetup ? '创建并进入' : need2fa ? '验证并登录' : '登录'}
          </button>

          {need2fa && (
            <button
              type="button"
              className="btn ghost block sm"
              onClick={() => {
                setNeed2fa(false)
                setTotpCode('')
                setError('')
              }}
            >
              返回修改账号密码
            </button>
          )}
        </div>

        <div className="auth-foot">
          {isSetup
            ? '初始化完成后可用环境变量 CDT_ADMIN_USERNAME / CDT_ADMIN_PASSWORD 跳过这一步'
            : '忘记密码：删除数据目录下的 cdt-management.db 会重置所有配置'}
        </div>
      </form>
    </div>
  )
}
