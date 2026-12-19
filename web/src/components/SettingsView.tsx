import { useEffect, useRef, useState } from 'react'
import {
  BellRing,
  Cloud,
  Download,
  FileKey2,
  Github,
  Globe2,
  Info,
  KeyRound,
  Link2,
  LoaderCircle,
  Palette,
  Save,
  Send,
  ShieldCheck,
  SlidersHorizontal,
  TriangleAlert,
  UserRound,
} from 'lucide-react'
import { SLOW_TIMEOUT_MS, fetchLatestRelease, post } from '../api'
import type { Settings } from '../types'
import SecurityBackupPanel from './SecurityBackupPanel'
import { Segmented, Switch } from './ui'

type Props = {
  settings: Settings
  onSaved: (message: string) => void
  /** 有没有未保存的改动：父层据此在切页 / 退出登录前拦一下，别让草稿静默丢掉 */
  onDirtyChange?: (dirty: boolean) => void
}

type Tab = 'general' | 'ddns' | 'notify' | 'security' | 'backup' | 'about'
type NotifyTab = 'channel' | 'category'
type SettingsDraft = Settings & {
  bark: Settings['bark'] & { device_key?: string; basic_password?: string }
}

const TIMEZONES = [
  'Asia/Shanghai',
  'Asia/Hong_Kong',
  'Asia/Taipei',
  'Asia/Singapore',
  'Asia/Tokyo',
  'UTC',
]

const TABS: { key: Tab; label: string; icon: typeof SlidersHorizontal }[] = [
  { key: 'general', label: '常规设置', icon: SlidersHorizontal },
  { key: 'ddns', label: 'DDNS', icon: Cloud },
  { key: 'notify', label: '通知', icon: BellRing },
  { key: 'security', label: '安全', icon: ShieldCheck },
  { key: 'backup', label: '备份', icon: FileKey2 },
  { key: 'about', label: '关于', icon: Info },
]

/** 把接口拿到的设置整理成可编辑草稿：兼容老版本字段与空值 */
function makeDraft(settings: Settings): SettingsDraft {
  const draft: SettingsDraft = structuredClone(settings)
  draft.bark ??= {
    enabled: false,
    url: '',
    device_key_configured: false,
    group: '',
    sound: '',
    basic_username: '',
    basic_password_configured: false,
  }
  draft.bark.device_key = ''
  draft.bark.basic_password = ''
  // 老版本的响应里只有单条 record，补成数组，后面全按数组处理
  if (!Array.isArray(draft.ddns.records)) draft.ddns.records = []
  if (draft.ddns.records.length === 0 && draft.ddns.record) {
    draft.ddns.records = [draft.ddns.record]
  }
  // 1.2.6 及以前没有这个字段，补 0 让输入框保持受控
  if (!draft.reconcile_offset) draft.reconcile_offset = '0'
  // 老后端 / 老配置没有 theme：默认跟随系统，别让分段控件空着
  if (draft.theme !== 'dark' && draft.theme !== 'light') draft.theme = 'system'
  // 老后端 / 老配置没有 skin：默认绿色沉浸，别让分段控件空着
  if (draft.skin !== 'classic' && draft.skin !== 'glass') draft.skin = 'classic'
  return draft
}

/** 递归按 key 排序：只比内容不比顺序，避免「键序不同」被当成有改动 */
function sortKeys(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(sortKeys)
  if (value && typeof value === 'object') {
    return Object.fromEntries(
      Object.entries(value as Record<string, unknown>)
        .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
        .map(([key, item]) => [key, sortKeys(item)]),
    )
  }
  return value
}

/** 表单快照：用来判断「改过没有」，和保存用的 payload 无关 */
function fingerprint(value: unknown): string {
  return JSON.stringify(sortKeys(value))
}

export default function SettingsView({ settings, onSaved, onDirtyChange }: Props) {
  const [tab, setTab] = useState<Tab>('general')
  const [notifyTab, setNotifyTab] = useState<NotifyTab>('channel')
  const [form, setForm] = useState(() => makeDraft(settings))
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [testing, setTesting] = useState('')
  const [testResult, setTestResult] = useState('')
  const [newUsername, setNewUsername] = useState(settings.admin_username ?? '')
  const [newPassword, setNewPassword] = useState('')

  // 判断「改过没有」的基线：后端最近一次返回的设置 / 用户名
  const baseline = useRef<string | null>(null)
  const baselineUser = useRef(settings.admin_username ?? '')
  // 回调每轮渲染都是新的内联函数，放进依赖会让 effect 反复触发，用 ref 兜住
  const dirtyNotify = useRef(onDirtyChange)
  dirtyNotify.current = onDirtyChange

  // 设置被后台刷新（如保存后重新拉取）时，草稿跟着走，避免显示过期值
  useEffect(() => {
    const draft = makeDraft(settings)
    // 基线 = 后端当前的样子；保存成功后会 loadAll，settings 引用一变这里就重设，
    // 于是 dirty 自动回落到 false
    baseline.current = fingerprint(draft)
    baselineUser.current = settings.admin_username ?? ''
    setForm(draft)
    setNewUsername(settings.admin_username ?? '')
    dirtyNotify.current?.(false)
  }, [settings])

  // 只依赖草稿本身：settings 变更那一轮 form 还是旧值，把 settings 放进依赖会
  // 先报一次「有改动」再改回 false，切页拦一下的窗口期里可能误弹
  useEffect(() => {
    if (baseline.current === null) return
    dirtyNotify.current?.(
      fingerprint(form) !== baseline.current ||
        newUsername !== baselineUser.current ||
        newPassword !== '',
    )
  }, [form, newUsername, newPassword])

  function patch(updater: (draft: SettingsDraft) => void) {
    setForm((current) => {
      const draft = structuredClone(current)
      updater(draft)
      return draft
    })
  }

  async function save() {
    setError('')
    setBusy(true)
    // 外观（主题 / 皮肤）变了就要整页刷新：皮肤是整份前端 bundle + favicon，
    // 主题防闪脚本也只在页面加载时跑一次，光改 state 看不到新标签图标
    const oldTheme = settings.theme
    const oldSkin = settings.skin
    try {
      await post('/api/v1/settings', {
        theme: form.theme,
        skin: form.skin,
        timezone: form.timezone,
        public_url: form.public_url,
        traffic_threshold_pct: Number(form.traffic_threshold_pct),
        reconcile_interval: Number(form.reconcile_interval),
        reconcile_offset: Number(form.reconcile_offset),
        billing_enabled: form.billing_enabled,
        billing_interval: Number(form.billing_interval),
        daily_report_enabled: form.daily_report_enabled,
        daily_report_time: form.daily_report_time,
        notify_on_shift: form.notify_on_shift,
        notify_on_balance: form.notify_on_balance,
        notify_on_balance_error: form.notify_on_balance_error,
        notify_on_failover: form.notify_on_failover,
        notify_on_recovery: form.notify_on_recovery,
        notify_on_breaker: form.notify_on_breaker,
        notify_on_limit_stop: form.notify_on_limit_stop,
        notify_on_error: form.notify_on_error,
        notify_on_keepalive: form.notify_on_keepalive,
        ddns: {
          enabled: form.ddns.enabled,
          provider: form.ddns.provider,
          cf_auth_mode: form.ddns.cf_auth_mode,
          cf_token: (form.ddns as unknown as { cf_token?: string }).cf_token || '',
          cf_email: form.ddns.cf_email,
          cf_key: (form.ddns as unknown as { cf_key?: string }).cf_key || '',
          zone_id: form.ddns.zone_id,
          ttl: form.ddns.ttl,
          proxied: form.ddns.proxied,
        },
        telegram: {
          enabled: form.telegram.enabled,
          token: (form.telegram as unknown as { token?: string }).token || '',
          chat_id: form.telegram.chat_id,
          proxy: form.telegram.proxy,
        },
        email: {
          enabled: form.email.enabled,
          host: form.email.host,
          port: form.email.port,
          security: form.email.security,
          username: form.email.username,
          password: (form.email as unknown as { password?: string }).password || '',
          to: form.email.to,
        },
        webhook: {
          enabled: form.webhook.enabled,
          url: form.webhook.url,
          method: form.webhook.method,
          headers: (form.webhook as unknown as { headers?: string }).headers || '',
          body: form.webhook.body,
        },
        bark: {
          enabled: form.bark.enabled,
          url: form.bark.url,
          device_key: form.bark.device_key,
          group: form.bark.group,
          sound: form.bark.sound,
          basic_username: form.bark.basic_username,
          basic_password: form.bark.basic_password,
        },
        new_username: newUsername || undefined,
        new_password: newPassword || undefined,
      })
      // 密码不回显：保存成功后清空，否则密码框一直是「有输入」状态，
      // 明明已经保存完了，切页还会被判成有未保存的改动
      setNewPassword('')
      if (form.theme !== oldTheme || form.skin !== oldSkin) {
        onSaved('设置已保存，正在刷新页面…')
        // 留一帧让提示渲染出来，再整页刷新以更新 favicon / bundle
        window.setTimeout(() => window.location.reload(), 120)
      } else {
        onSaved('设置已保存')
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存失败')
    } finally {
      setBusy(false)
    }
  }

  async function test(channel: string) {
    setTesting(channel)
    setTestResult('')
    try {
      // 把当前表单草稿一起发过去，测的是「此刻填的值」而不是已保存的旧配置；
      // 留空的敏感字段（token / 密码）后端会回退到已保存值。
      const result = await post<{ ok: boolean; detail: string; status?: string }>(
        `/api/v1/settings/test/${channel}`,
        form,
        // 测试连接要真连 Cloudflare / Telegram / SMTP，DNS 那边还会逐条查记录
        SLOW_TIMEOUT_MS,
      )
      // DDNS 后端返回的 status 已带 emoji（如「✅ 连接正常」「❌ DDNS 异常」），
      // 真正的原因在 detail 里，得一起露出来；其它渠道只有不带 emoji 的 detail。
      const status = result.status || ''
      const detail = result.detail && result.detail !== status ? `：${result.detail}` : ''
      const text = status
        ? `${status}${detail}`
        : `${result.ok ? '✅' : '❌'} ${result.detail || '测试完成'}`
      setTestResult(text)
    } catch (err) {
      setTestResult(`❌ ${err instanceof Error ? err.message : '测试失败'}`)
    } finally {
      setTesting('')
    }
  }

  const tgToken = (form.telegram as unknown as { token?: string }).token || ''
  const cfToken = (form.ddns as unknown as { cf_token?: string }).cf_token || ''
  const cfKey = (form.ddns as unknown as { cf_key?: string }).cf_key || ''
  const mailPassword = (form.email as unknown as { password?: string }).password || ''

  return (
    <>
      <div className="page-head">
        <div>
          <h1>设置</h1>
          <p>
            账号、巡检节奏、DDNS 解析与通知推送都在这里配置。切换左侧菜单即可，改完点底部「保存」生效。
          </p>
        </div>
      </div>

      <div className="settings-layout">
        <nav className="settings-nav" role="tablist" aria-label="设置分类">
          {TABS.map((item) => {
            const Icon = item.icon
            return (
              <button
                key={item.key}
                type="button"
                role="tab"
                aria-selected={tab === item.key}
                className={tab === item.key ? 'on' : ''}
                onClick={() => setTab(item.key)}
              >
                <Icon size={14} />
                {item.label}
              </button>
            )
          })}
        </nav>

        <div className="settings-main">
          <div className="settings-body">
            {tab === 'general' && (
              <>
                <div className="section-head">
                  <h2>
                    <KeyRound size={14} /> 账号
                  </h2>
                  <span className="section-sub">登录面板用的账号与密码</span>
                </div>
                <div className="account-card">
                  <div className="grid-2">
                    <div className="field">
                      <label htmlFor="newuser">
                        <UserRound size={12} /> 用户名
                      </label>
                      <input
                        id="newuser"
                        className="input"
                        value={newUsername}
                        onChange={(event) => setNewUsername(event.target.value)}
                        placeholder="至少 3 个字符"
                        autoComplete="username"
                      />
                    </div>
                    <div className="field">
                      <label htmlFor="newpw">登录密码</label>
                      <input
                        id="newpw"
                        className="input"
                        type="password"
                        value={newPassword}
                        onChange={(event) => setNewPassword(event.target.value)}
                        placeholder="留空表示不修改，至少 10 个字符"
                        autoComplete="new-password"
                      />
                    </div>
                  </div>
                  <div className="hint">
                    改用户名或密码后，其它已登录的浏览器会立即退出，需要重新登录。
                  </div>
                </div>

                <div className="section-head">
                  <h2>
                    <SlidersHorizontal size={14} /> 运行参数
                  </h2>
                </div>
                <div className="grid-2">
                  <div className="field">
                    <label htmlFor="interval">巡检间隔（秒）</label>
                    <input
                      id="interval"
                      className="input"
                      type="number"
                      min={30}
                      max={3600}
                      value={form.reconcile_interval}
                      onChange={(event) =>
                        patch((draft) => (draft.reconcile_interval = event.target.value))
                      }
                    />
                    <div className="hint">流量 / 状态 / 保活的查询间隔，默认 60 秒。</div>
                  </div>
                  <div className="field">
                    <label htmlFor="offset">巡检起始秒（0–59）</label>
                    <input
                      id="offset"
                      className="input"
                      type="number"
                      min={0}
                      max={59}
                      value={form.reconcile_offset}
                      onChange={(event) =>
                        patch((draft) => (draft.reconcile_offset = event.target.value))
                      }
                    />
                    <div className="hint">
                      每轮巡检从这一秒开始，默认 0；多台实例串行查询，设一次即可，也可用于错开其他项目。
                    </div>
                  </div>
                  <div className="field">
                    <label htmlFor="tz">
                      <Globe2 size={12} /> 时区
                    </label>
                    <select
                      id="tz"
                      className="select"
                      value={form.timezone}
                      onChange={(event) => patch((draft) => (draft.timezone = event.target.value))}
                    >
                      {TIMEZONES.map((zone) => (
                        <option key={zone} value={zone}>
                          {zone}
                        </option>
                      ))}
                    </select>
                    <div className="hint">排班、日报、事件时间都按这个时区显示。</div>
                  </div>
                  <div className="field">
                    <label htmlFor="publicUrl">
                      <Link2 size={12} /> 对外访问地址
                    </label>
                    <input
                      id="publicUrl"
                      className="input"
                      value={form.public_url}
                      onChange={(event) =>
                        patch((draft) => (draft.public_url = event.target.value))
                      }
                      placeholder="https://cdt.example.com"
                    />
                    <div className="hint">
                      流量探针的一键命令按这个地址生成。面板挂在反向代理的子路径
                      （如 /cdt/）时必填，留空则按当前访问地址自动判断。
                    </div>
                  </div>
                  <div className="field">
                    <label htmlFor="billingInterval">费用查询间隔（秒）</label>
                    <input
                      id="billingInterval"
                      className="input"
                      type="number"
                      min={60}
                      max={86400}
                      value={form.billing_interval}
                      onChange={(event) =>
                        patch((draft) => (draft.billing_interval = event.target.value))
                      }
                    />
                    <div className="hint">账单 / 余额是慢数据，默认 600（10 分钟）。</div>
                  </div>
                  <div className="field">
                    <label htmlFor="pct">新建实例默认阈值（% 配额）</label>
                    <input
                      id="pct"
                      className="input"
                      type="number"
                      min={50}
                      max={100}
                      value={form.traffic_threshold_pct}
                      onChange={(event) =>
                        patch((draft) => (draft.traffic_threshold_pct = event.target.value))
                      }
                    />
                    <div className="hint">
                      每台实例的阈值在「实例管理」里单独配置，这里只是新增时的预填值。
                    </div>
                  </div>
                </div>

                <div>
                  <Switch
                    label="费用与余额"
                    hint="按上方间隔查本月账单和账户余额，显示在实例卡片上；需要 RAM 具备 BSS 只读权限"
                    checked={form.billing_enabled}
                    onChange={(value) => patch((draft) => (draft.billing_enabled = value))}
                  />
                </div>

                <div>
                  <Switch
                    label="每日报告"
                    hint="到点把所有实例的费用、余额、流量与状态推送一次"
                    checked={form.daily_report_enabled}
                    onChange={(value) => patch((draft) => (draft.daily_report_enabled = value))}
                  />
                  {form.daily_report_enabled && (
                    <div className="field" style={{ marginTop: 10 }}>
                      <label htmlFor="reportTime">推送时间</label>
                      <input
                        id="reportTime"
                        className="input"
                        type="time"
                        value={form.daily_report_time}
                        onChange={(event) =>
                          patch((draft) => (draft.daily_report_time = event.target.value))
                        }
                      />
                    </div>
                  )}
                </div>

                <div className="section-head">
                  <h2>
                    <Palette size={14} /> 外观
                  </h2>
                  <span className="section-sub">存在后端；仅「跟随系统」会随客户端变化</span>
                </div>
                <div className="field">
                  <label>
                    <Palette size={12} /> 界面皮肤
                  </label>
                  <Segmented
                    value={form.skin}
                    options={[
                      { value: 'classic', label: '绿色沉浸' },
                      { value: 'glass', label: '蓝色玻璃' },
                    ]}
                    onChange={(value) => patch((draft) => (draft.skin = value))}
                  />
                  <div className="hint">
                    绿色沉浸是默认界面；蓝色玻璃是半透明玻璃 + 淡蓝背景。切换会整页刷新以更新标签图标。
                  </div>
                </div>
                <div className="field">
                  <label>深浅模式</label>
                  <Segmented
                    value={form.theme}
                    options={[
                      { value: 'light', label: '浅色' },
                      { value: 'dark', label: '深色' },
                      { value: 'system', label: '跟随系统' },
                    ]}
                    onChange={(value) => patch((draft) => (draft.theme = value))}
                  />
                  <div className="hint">
                    默认跟随系统。选「浅色 / 深色」就固定下来，换浏览器、换电脑都不变；只有
                    「跟随系统」才会随客户端系统的深浅色切换。改完点保存生效。
                  </div>
                </div>
              </>
            )}

            {tab === 'ddns' && (
              <>
                <Switch
                  label="启用 Cloudflare DDNS"
                  hint="当班实例 IP 变化时自动更新 A 记录，先同步再发通知"
                  checked={form.ddns.enabled}
                  onChange={(value) => patch((draft) => (draft.ddns.enabled = value))}
                />

                <div className="field">
                  <label>
                    <Cloud size={12} /> 认证方式
                  </label>
                  <Segmented
                    value={form.ddns.cf_auth_mode}
                    options={[
                      { value: 'token', label: 'API Token' },
                      { value: 'global_key', label: 'Global Key' },
                    ]}
                    onChange={(value) => patch((draft) => (draft.ddns.cf_auth_mode = value))}
                  />
                  <div className="hint">
                    {form.ddns.cf_auth_mode === 'token'
                      ? '推荐：Cloudflare 后台创建 Token，权限选 Zone.DNS:Edit，范围限定单个域名。'
                      : 'Global API Key 权限过大，泄露等于整个 Cloudflare 账号失守，能用 Token 就别用这个。'}
                  </div>
                </div>

                {form.ddns.cf_auth_mode === 'token' ? (
                  <div className="field">
                    <label htmlFor="cftoken">API Token</label>
                    <input
                      id="cftoken"
                      className="input"
                      type="password"
                      value={cfToken}
                      onChange={(event) =>
                        patch(
                          (draft) =>
                            (draft.ddns as unknown as { cf_token: string }).cf_token =
                              event.target.value,
                        )
                      }
                      placeholder={form.ddns.cf_token_configured ? '已配置，留空不修改' : '粘贴 Token'}
                      autoComplete="new-password"
                    />
                  </div>
                ) : (
                  <div className="grid-2">
                    <div className="field">
                      <label htmlFor="cfemail">注册邮箱</label>
                      <input
                        id="cfemail"
                        className="input"
                        value={form.ddns.cf_email}
                        onChange={(event) =>
                          patch((draft) => (draft.ddns.cf_email = event.target.value))
                        }
                        placeholder="noreply@example.com"
                      />
                    </div>
                    <div className="field">
                      <label htmlFor="cfkey">Global API Key</label>
                      <input
                        id="cfkey"
                        className="input"
                        type="password"
                        value={cfKey}
                        onChange={(event) =>
                          patch(
                            (draft) =>
                              (draft.ddns as unknown as { cf_key: string }).cf_key =
                                event.target.value,
                          )
                        }
                        placeholder={form.ddns.cf_key_configured ? '已配置，留空不修改' : ''}
                        autoComplete="new-password"
                      />
                    </div>
                  </div>
                )}

                <div className="field">
                  <label>域名记录</label>
                  <div className="hint" style={{ lineHeight: 1.7 }}>
                    记录名和绑定都挪到了左侧「DNS」页：那里能加删域名，并把每条域名指派给
                    单机保活实例、闲散实例或某个换班组。这里只负责 Cloudflare 的认证与 TTL。
                    {form.ddns.records.length > 0 && (
                      <div style={{ marginTop: 6, display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                        {form.ddns.records.map((name) => (
                          <code key={name}>{name}</code>
                        ))}
                      </div>
                    )}
                  </div>
                </div>

                <div className="field">
                  <label htmlFor="ttl">TTL（秒）</label>
                  <input
                    id="ttl"
                    className="input"
                    type="number"
                    min={1}
                    value={form.ddns.ttl}
                    onChange={(event) => patch((draft) => (draft.ddns.ttl = event.target.value))}
                  />
                </div>

                <div className="field">
                  <label htmlFor="zone">Zone ID（可留空自动识别）</label>
                  <input
                    id="zone"
                    className="input"
                    value={form.ddns.zone_id}
                    onChange={(event) => patch((draft) => (draft.ddns.zone_id = event.target.value))}
                    placeholder="留空则按记录名反查"
                  />
                </div>

                <Switch
                  label="走 Cloudflare 代理（小云朵）"
                  hint="开启后源站 IP 不会暴露，但非标端口与部分协议不可用；换班场景通常关闭"
                  checked={form.ddns.proxied}
                  onChange={(value) => patch((draft) => (draft.ddns.proxied = value))}
                />

                <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                  <button className="btn" onClick={() => test('ddns')} disabled={testing !== ''}>
                    {testing === 'ddns' ? <LoaderCircle size={14} className="spin" /> : <Send size={14} />}
                    测试连接
                  </button>
                  {form.ddns.last_status && (
                    <span style={{ fontSize: 12, color: 'var(--muted)' }}>
                      上次：{form.ddns.last_status} · {form.ddns.last_ip || '—'}
                    </span>
                  )}
                </div>
              </>
            )}

            {tab === 'notify' && (
              <>
                <div className="sub-tabs">
                  <button
                    className={notifyTab === 'channel' ? 'on' : ''}
                    onClick={() => setNotifyTab('channel')}
                  >
                    通知渠道
                  </button>
                  <button
                    className={notifyTab === 'category' ? 'on' : ''}
                    onClick={() => setNotifyTab('category')}
                  >
                    通知类别
                  </button>
                </div>

                {notifyTab === 'channel' && (
                  <>
                    <div className="section-head" style={{ marginBottom: 2 }}>
                      <h2>
                        <BellRing size={13} /> Telegram
                      </h2>
                    </div>
                    <Switch
                      label="启用 Telegram"
                      checked={form.telegram.enabled}
                      onChange={(value) => patch((draft) => (draft.telegram.enabled = value))}
                    />
                    <div className="grid-2">
                      <div className="field">
                        <label htmlFor="tgtoken">Bot Token</label>
                        <input
                          id="tgtoken"
                          className="input"
                          type="password"
                          value={tgToken}
                          onChange={(event) =>
                            patch(
                              (draft) =>
                                (draft.telegram as unknown as { token: string }).token =
                                  event.target.value,
                            )
                          }
                          placeholder={form.telegram.token_configured ? '已配置，留空不修改' : '123456:AA…'}
                          autoComplete="new-password"
                        />
                      </div>
                      <div className="field">
                        <label htmlFor="tgchat">Chat ID</label>
                        <input
                          id="tgchat"
                          className="input"
                          value={form.telegram.chat_id}
                          onChange={(event) =>
                            patch((draft) => (draft.telegram.chat_id = event.target.value))
                          }
                          placeholder="123456789"
                        />
                      </div>
                    </div>
                    <div className="field">
                      <label htmlFor="tgproxy">代理（可选）</label>
                      <input
                        id="tgproxy"
                        className="input"
                        value={form.telegram.proxy}
                        onChange={(event) =>
                          patch((draft) => (draft.telegram.proxy = event.target.value))
                        }
                        placeholder="http://127.0.0.1:7890 或 socks5h://127.0.0.1:1080"
                      />
                    </div>
                    <div className="test-row">
                      <button
                        className="btn"
                        onClick={() => test('telegram')}
                        disabled={testing !== ''}
                      >
                        {testing === 'telegram' ? (
                          <LoaderCircle size={14} className="spin" />
                        ) : (
                          <Send size={14} />
                        )}
                        发送测试
                      </button>
                    </div>

                    <hr style={{ border: 0, borderTop: '1px solid var(--line)', margin: '6px 0' }} />

                    <div className="section-head" style={{ marginBottom: 2 }}>
                      <h2>邮件（SMTP）</h2>
                    </div>
                    <Switch
                      label="启用邮件通知"
                      checked={form.email.enabled}
                      onChange={(value) => patch((draft) => (draft.email.enabled = value))}
                    />
                    <div className="grid-2">
                      <div className="field">
                        <label htmlFor="mailhost">SMTP 主机</label>
                        <input
                          id="mailhost"
                          className="input"
                          value={form.email.host}
                          onChange={(event) =>
                            patch((draft) => (draft.email.host = event.target.value))
                          }
                          placeholder="smtp.example.com"
                        />
                      </div>
                      <div className="field">
                        <label htmlFor="mailport">端口</label>
                        <input
                          id="mailport"
                          className="input"
                          type="number"
                          value={form.email.port}
                          onChange={(event) =>
                            patch((draft) => (draft.email.port = event.target.value))
                          }
                        />
                      </div>
                    </div>
                    <div className="grid-2">
                      <div className="field">
                        <label htmlFor="mailsec">加密方式</label>
                        <select
                          id="mailsec"
                          className="select"
                          value={form.email.security}
                          onChange={(event) =>
                            patch((draft) => (draft.email.security = event.target.value))
                          }
                        >
                          <option value="ssl">SSL（465）</option>
                          <option value="starttls">STARTTLS（587）</option>
                          <option value="none">不加密</option>
                        </select>
                      </div>
                      <div className="field">
                        <label htmlFor="mailto">收件人</label>
                        <input
                          id="mailto"
                          className="input"
                          value={form.email.to}
                          onChange={(event) =>
                            patch((draft) => (draft.email.to = event.target.value))
                          }
                          placeholder="noreply@example.com"
                        />
                      </div>
                    </div>
                    <div className="grid-2">
                      <div className="field">
                        <label htmlFor="mailuser">用户名</label>
                        <input
                          id="mailuser"
                          className="input"
                          value={form.email.username}
                          onChange={(event) =>
                            patch((draft) => (draft.email.username = event.target.value))
                          }
                          autoComplete="off"
                        />
                      </div>
                      <div className="field">
                        <label htmlFor="mailpass">密码 / 授权码</label>
                        <input
                          id="mailpass"
                          className="input"
                          type="password"
                          value={mailPassword}
                          onChange={(event) =>
                            patch(
                              (draft) =>
                                (draft.email as unknown as { password: string }).password =
                                  event.target.value,
                            )
                          }
                          placeholder={form.email.password_configured ? '已配置，留空不修改' : ''}
                          autoComplete="new-password"
                        />
                      </div>
                    </div>
                    <div className="test-row">
                      <button className="btn" onClick={() => test('email')} disabled={testing !== ''}>
                        {testing === 'email' ? (
                          <LoaderCircle size={14} className="spin" />
                        ) : (
                          <Send size={14} />
                        )}
                        发送测试
                      </button>
                    </div>

                    <hr style={{ border: 0, borderTop: '1px solid var(--line)', margin: '6px 0' }} />

                    <div className="section-head" style={{ marginBottom: 2 }}>
                      <h2>Webhook</h2>
                    </div>
                    <Switch
                      label="启用 Webhook"
                      checked={form.webhook.enabled}
                      onChange={(value) => patch((draft) => (draft.webhook.enabled = value))}
                    />
                    <div className="grid-2">
                      <div className="field">
                        <label htmlFor="whurl">地址</label>
                        <input
                          id="whurl"
                          className="input"
                          value={form.webhook.url}
                          onChange={(event) =>
                            patch((draft) => (draft.webhook.url = event.target.value))
                          }
                          placeholder="https://example.com/hook"
                        />
                      </div>
                      <div className="field">
                        <label htmlFor="whmethod">方法</label>
                        <select
                          id="whmethod"
                          className="select"
                          value={form.webhook.method}
                          onChange={(event) =>
                            patch((draft) => (draft.webhook.method = event.target.value))
                          }
                        >
                          <option value="POST">POST</option>
                          <option value="GET">GET</option>
                        </select>
                      </div>
                    </div>
                    <div className="field">
                      <label htmlFor="whbody">请求体模板（留空用内置 JSON）</label>
                      <textarea
                        id="whbody"
                        className="textarea"
                        value={form.webhook.body}
                        onChange={(event) =>
                          patch((draft) => (draft.webhook.body = event.target.value))
                        }
                        placeholder={'{"text":"{title}\\n{text}"}'}
                      />
                      <div className="hint">可用占位符：{'{title}'} {'{text}'} {'{kind}'}</div>
                    </div>
                    <button
                      className="btn"
                      onClick={() => test('webhook')}
                      disabled={testing !== ''}
                    >
                      {testing === 'webhook' ? (
                        <LoaderCircle size={14} className="spin" />
                      ) : (
                        <Send size={14} />
                      )}
                      发送测试
                    </button>
                    <hr style={{ border: 0, borderTop: '1px solid var(--line)', margin: '6px 0' }} />

                    <div className="section-head" style={{ marginBottom: 2 }}>
                      <h2>Bark</h2>
                    </div>
                    <Switch
                      label="启用 Bark"
                      checked={form.bark.enabled}
                      onChange={(value) => patch((draft) => (draft.bark.enabled = value))}
                    />
                    <div className="grid-2">
                      <div className="field">
                        <label htmlFor="bark-url">Bark 服务器地址</label>
                        <input
                          id="bark-url"
                          className="input"
                          value={form.bark.url}
                          onChange={(event) => patch((draft) => (draft.bark.url = event.target.value))}
                          placeholder="https://api.day.app"
                        />
                        <div className="hint">留空使用官方服务器，自建服务请填写服务器地址。</div>
                      </div>
                      <div className="field">
                        <label htmlFor="bark-device-key">设备密钥</label>
                        <input
                          id="bark-device-key"
                          type="password"
                          autoComplete="new-password"
                          className="input"
                          value={form.bark.device_key ?? ''}
                          onChange={(event) => patch((draft) => (draft.bark.device_key = event.target.value))}
                          placeholder={form.bark.device_key_configured ? '已保存，留空沿用' : '从 Bark App 复制设备密钥'}
                        />
                      </div>
                    </div>
                    <div className="grid-2">
                      <div className="field">
                        <label htmlFor="bark-group">通知分组（可选）</label>
                        <input
                          id="bark-group"
                          className="input"
                          value={form.bark.group}
                          onChange={(event) => patch((draft) => (draft.bark.group = event.target.value))}
                        />
                      </div>
                      <div className="field">
                        <label htmlFor="bark-sound">铃声（可选）</label>
                        <input
                          id="bark-sound"
                          className="input"
                          value={form.bark.sound}
                          onChange={(event) => patch((draft) => (draft.bark.sound = event.target.value))}
                          placeholder="Bark 铃声名称"
                        />
                      </div>
                    </div>
                    <div className="grid-2">
                      <div className="field">
                        <label htmlFor="bark-basic-username">Basic 认证账号（可选）</label>
                        <input
                          id="bark-basic-username"
                          className="input"
                          value={form.bark.basic_username}
                          onChange={(event) => patch((draft) => (draft.bark.basic_username = event.target.value))}
                          placeholder="留空关闭 Basic 认证"
                        />
                      </div>
                      <div className="field">
                        <label htmlFor="bark-basic-password">Basic 认证密码（可选）</label>
                        <input
                          id="bark-basic-password"
                          type="password"
                          autoComplete="new-password"
                          className="input"
                          value={form.bark.basic_password ?? ''}
                          onChange={(event) => patch((draft) => (draft.bark.basic_password = event.target.value))}
                          placeholder={form.bark.basic_password_configured ? '已保存，留空沿用' : '启用 Basic 认证时填写'}
                        />
                      </div>
                    </div>
                    <button className="btn" onClick={() => test('bark')} disabled={testing !== ''}>
                      {testing === 'bark' ? <LoaderCircle size={14} className="spin" /> : <Send size={14} />}
                      发送测试
                    </button>
                  </>
                )}

                {notifyTab === 'category' && (
                  <>
                    <div className="section-head notify-cat-head">
                      <h2>
                        <BellRing size={13} /> 推送哪些事件
                      </h2>
                      <span className="section-sub">勾选后，对应事件会通过已启用的渠道推送</span>
                    </div>
                    <div className="switch-group">
                      <span className="switch-group-label">流程完成</span>
                      <Switch
                        label="联合换班完成"
                        hint="按排班表把域名和运行权交给下一位成员后提醒"
                        checked={form.notify_on_shift}
                        onChange={(value) => patch((draft) => (draft.notify_on_shift = value))}
                      />
                      <Switch
                        label="流量均衡完成"
                        hint="域名切到当前累计用得最少的成员后提醒"
                        checked={form.notify_on_balance}
                        onChange={(value) => patch((draft) => (draft.notify_on_balance = value))}
                      />
                    </div>

                    <div className="switch-group">
                      <span className="switch-group-label">流程异常</span>
                      <Switch
                        label="联合换班异常"
                        hint="准点换班超过 10 分钟仍未就绪时提醒"
                        checked={form.notify_on_error}
                        onChange={(value) => patch((draft) => (draft.notify_on_error = value))}
                      />
                      <Switch
                        label="流量均衡异常"
                        hint="切换超过 10 分钟仍未就绪时提醒，同一组一小时内只提醒一次"
                        checked={form.notify_on_balance_error}
                        onChange={(value) =>
                          patch((draft) => (draft.notify_on_balance_error = value))
                        }
                      />
                    </div>

                    <div className="switch-group">
                      <span className="switch-group-label">实例与保护</span>
                      <Switch
                        label="故障转移"
                        hint="当班流量超限、被抢占后多次拉不起来，或保活超时，自动交给备用实例 / 用量最少的成员接替时提醒"
                        checked={form.notify_on_failover}
                        onChange={(value) => patch((draft) => (draft.notify_on_failover = value))}
                      />
                      <Switch
                        label="实例恢复运行"
                        hint="实例被停掉后自动拉起成功时提醒（掉线被抢占、手动关机后重新开保活都算）；运行窗口到点的自动开关不提醒"
                        checked={form.notify_on_recovery || form.notify_on_keepalive}
                        onChange={(value) =>
                          patch((draft) => {
                            draft.notify_on_recovery = value
                            draft.notify_on_keepalive = value
                          })
                        }
                      />
                      <Switch
                        label="超限停机 / 全局熔断"
                        hint="流量达到阈值被迫停机：换班组无处可换停一台、均衡组全员到阈值整组停；单机保活与闲散机器超限也停"
                        checked={form.notify_on_limit_stop || form.notify_on_breaker}
                        onChange={(value) =>
                          patch((draft) => {
                            draft.notify_on_limit_stop = value
                            draft.notify_on_breaker = value
                          })
                        }
                      />
                    </div>
                  </>
                )}
              </>
            )}

            {(tab === 'security' || tab === 'backup') && (
              <SecurityBackupPanel
                section={tab}
                settings={settings}
                notifyOnLogin={form.notify_on_login ?? true}
                onToggleNotifyLogin={(next) => {
                  patch((draft) => {
                    draft.notify_on_login = next
                  })
                  void post('/api/v1/settings', { notify_on_login: next })
                    .then(() => onSaved(next ? '已开启异常登录通知' : '已关闭异常登录通知'))
                    .catch((err) => setError(err instanceof Error ? err.message : '保存失败'))
                }}
                onChanged={() => onSaved('安全与备份配置已更新')}
                onNotify={(text, tone) => {
                  if (tone === 'err') {
                    setError(text)
                  } else {
                    setError('')
                    setTestResult(`✅ ${text}`)
                  }
                }}
              />
            )}

            {tab === 'about' && <AboutPanel repo={form.repo ?? ''} version={form.version ?? ''} channel={form.channel ?? ''} />}

            {testResult && (
              <div
                className="auth-error"
                style={{
                  background: testResult.startsWith('✅') ? 'var(--green-soft)' : 'var(--red-soft)',
                  color: testResult.startsWith('✅') ? 'var(--green)' : 'var(--red)',
                }}
              >
                {testResult}
              </div>
            )}

            {error && (
              <div className="auth-error">
                <TriangleAlert size={14} />
                {error}
              </div>
            )}
          </div>

          {tab !== 'about' && tab !== 'security' && tab !== 'backup' && (
            <div className="settings-actions">
              <span className="foot-note">所有改动都在点「保存」后生效</span>
              <span className="spacer" />
              <button className="btn primary" onClick={save} disabled={busy}>
                {busy ? <LoaderCircle size={14} className="spin" /> : <Save size={14} />}
                保存
              </button>
            </div>
          )}
        </div>
      </div>
    </>
  )
}

function AboutPanel({ repo, version, channel }: { repo: string; version: string; channel: string }) {
  const [latest, setLatest] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function check() {
    if (!repo) {
      setError('未配置仓库地址')
      return
    }
    setBusy(true)
    setError('')
    try {
      setLatest(await fetchLatestRelease(repo))
    } catch (err) {
      setError(err instanceof Error ? err.message : '检查失败')
    } finally {
      setBusy(false)
    }
  }

  // 打开「关于」时自动查一次最新版本，无需手动点
  useEffect(() => {
    if (repo) void check()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [repo])

  // dev 镜像不参与「有没有新版本」的比较：它的版本号本来就不对应任何发行版
  const isDev = channel === 'dev'
  const newer = !isDev && Boolean(latest) && latest.replace(/^v/, '') !== version
  const repoUrl = repo ? `https://github.com/${repo}` : ''
  const latestText = latest ? latest.replace(/^v/, 'v') : ''

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      <div>
        <h3 className="about-title">关于本项目</h3>
      </div>

      {repoUrl && (
        <a
          className="about-repo"
          href={repoUrl}
          target="_blank"
          rel="noopener noreferrer"
          title="打开 GitHub 仓库"
        >
          <Github size={16} />
          <span>{repo}</span>
        </a>
      )}

      <div className="about-versions">
        <div className="about-version-row">
          <span className="about-key">当前版本</span>
          <b>{isDev ? 'dev' : `v${version || '未知'}`}</b>
          {isDev && <span className="about-latest">开发版</span>}
        </div>
        <div className="about-version-row">
          <span className="about-key">最新版本</span>
          {busy ? (
            <span className="about-latest checking">
              <LoaderCircle size={12} className="spin" /> 检查中…
            </span>
          ) : error ? (
            <span className="about-latest error" title={error}>
              获取失败
            </span>
          ) : latest ? (
            <span className={`about-latest ${newer ? 'newer' : 'latest'}`}>
              <span className="about-dot" />
              {latestText}
              {newer ? '（可更新）' : '（已是最新）'}
            </span>
          ) : (
            <span className="about-latest dim">未检查</span>
          )}
        </div>
      </div>

      <div>
        <button className="btn" onClick={check} disabled={busy || !repo}>
          {busy ? <LoaderCircle size={14} className="spin" /> : <Download size={14} />}
          检查更新
        </button>
      </div>
    </div>
  )
}
