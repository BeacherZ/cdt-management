import { useCallback, useEffect, useRef, useState } from 'react'
import {
  AlertTriangle,
  ChevronDown,
  Eye,
  EyeOff,
  Gauge,
  Globe2,
  HeartPulse,
  LoaderCircle,
  LogOut,
  Moon,
  MoreHorizontal,
  RefreshCw,
  Repeat,
  Scale,
  Search,
  Server as ServerIcon,
  Settings as SettingsIcon,
  Sun,
  Zap,
} from 'lucide-react'
import { APIError, SLOW_TIMEOUT_MS, api, del, post } from './api'
import type {
  BalanceGroup,
  InitStatus,
  Keepalive,
  Managed,
  Overview,
  Server,
  Settings,
  ShiftGroup,
} from './types'
import Auth from './components/Auth'
import DashboardView from './components/DashboardView'
import KeepaliveView from './components/KeepaliveView'
import EipActionDialog from './components/EipActionDialog'
import EipDialog from './components/EipDialog'
import KeepaliveDialog from './components/KeepaliveDialog'
import ServersView from './components/ServersView'
import ShiftView from './components/ShiftView'
import ServerDialog from './components/ServerDialog'
import BalanceDialog from './components/BalanceDialog'
import BalanceView from './components/BalanceView'
import GroupDialog from './components/GroupDialog'
import SettingsView from './components/SettingsView'
import ConfirmDialog from './components/ConfirmDialog'
import DNSView from './components/DNSView'
import CommandPalette from './components/CommandPalette'
import NodeDetailModal from './components/NodeDetailModal'
import { Badge, Modal, OwnerIcon } from './components/ui'
import { ownerIcon, ownerLabel, ownerTone } from './owners'
import { syncClock } from './time'
import { applyTheme, resolveTheme, watchSystemTheme } from './theme'
import { PrivacyProvider } from './privacy'

type Phase = 'loading' | 'setup' | 'login' | 'ready' | 'fatal'
type View = 'dashboard' | 'servers' | 'automation' | 'dns' | 'settings'
type AutoTab = 'keepalive' | 'shift' | 'balance'
type Toast = { id: number; tone: 'success' | 'error' | 'info'; message: string }

type ConfirmRequest = {
  title: string
  message: string
  hint?: string
  confirmText?: string
  failText?: string
  notice?: boolean
  run: () => Promise<void>
}

const REFRESH_MS = 10_000

const NAV_MAIN: { key: Exclude<View, 'settings'>; label: string; hint: string; icon: typeof Gauge }[] = [
  { key: 'dashboard', label: '总览', hint: '运行状态与事件', icon: Gauge },
  { key: 'servers', label: '实例', hint: '全部实例与流量', icon: ServerIcon },
  { key: 'dns', label: '解析', hint: 'DNS 解析记录与绑定', icon: Globe2 },
  { key: 'automation', label: '自动化', hint: '单机保活 / 联合换班 / 流量均衡', icon: Zap },
]

function ownerMap(overview: Overview): Map<number, Managed> {
  const owners = new Map<number, Managed>()
  for (const item of overview.keepalives) {
    owners.set(item.server_id, {
      kind: 'keepalive',
      name: item.label,
      active: item.enabled,
      keepalive_id: item.id,
    })
  }
  for (const group of overview.balances ?? []) {
    for (const member of group.members) {
      owners.set(member.server_id, {
        kind: 'balance',
        name: group.name,
        active: group.enabled && member.enabled,
        group_id: group.id,
        duty: member.is_duty,
      })
    }
  }
  for (const group of overview.groups) {
    for (const member of group.members) {
      owners.set(member.server_id, {
        kind: 'group',
        name: group.name,
        active: group.enabled && member.enabled,
        group_id: group.id,
        duty: member.is_duty,
      })
    }
  }
  return owners
}

function navCount(key: Exclude<View, 'settings'>, overview: Overview): number {
  if (key === 'servers') return overview.servers.length
  if (key === 'dns') return overview.dns?.records.length ?? 0
  if (key === 'automation') {
    return overview.keepalives.length + overview.groups.length + (overview.balances?.length ?? 0)
  }
  return 0
}

export default function App() {
  const [phase, setPhase] = useState<Phase>('loading')
  const [view, setView] = useState<View>('dashboard')
  const [autoTab, setAutoTab] = useState<AutoTab>('keepalive')
  const [settingsDirty, setSettingsDirty] = useState(false)
  const [meta, setMeta] = useState<InitStatus>({
    initialized: false,
    brand: 'CDT-Management',
    version: '',
    repo: '',
  })
  const [overview, setOverview] = useState<Overview | null>(null)
  const [settings, setSettings] = useState<Settings | null>(null)
  const [fatal, setFatal] = useState('')
  const [toasts, setToasts] = useState<Toast[]>([])
  const [busyServer, setBusyServer] = useState<number | null>(null)
  const [refreshingServer, setRefreshingServer] = useState<number | null>(null)
  const [billingServer, setBillingServer] = useState<number | null>(null)
  const [busyGroup, setBusyGroup] = useState<number | null>(null)
  const [serverDialog, setServerDialog] = useState<{ open: boolean; server: Server | null }>({
    open: false,
    server: null,
  })
  const [detailServerId, setDetailServerId] = useState<number | null>(null)
  const [cmdOpen, setCmdOpen] = useState(false)
  const [autoMenuOpen, setAutoMenuOpen] = useState(false)
  const [mobileAutoOpen, setMobileAutoOpen] = useState(false)
  const [mobileToolsOpen, setMobileToolsOpen] = useState(false)
  const mobileToolsRef = useRef<HTMLDivElement | null>(null)
  const autoMenuTimer = useRef<number | null>(null)
  const [busyBalance, setBusyBalance] = useState<number | null>(null)
  const [balanceDialog, setBalanceDialog] = useState<{ open: boolean; group: BalanceGroup | null }>({
    open: false,
    group: null,
  })
  const [groupDialog, setGroupDialog] = useState<{ open: boolean; group: ShiftGroup | null }>({
    open: false,
    group: null,
  })
  const [keepalivePicker, setKeepalivePicker] = useState(false)
  const [eipDialog, setEipDialog] = useState<{ server: Server } | null>(null)
  const [eipAction, setEipAction] = useState<{ server: Server; action: 'rollback' | 'release' } | null>(null)
  const [keepaliveDialog, setKeepaliveDialog] = useState<{
    server: Server | null
    item: Keepalive | null
  } | null>(null)
  const [confirmBox, setConfirmBox] = useState<ConfirmRequest | null>(null)
  const [confirmBusy, setConfirmBusy] = useState(false)
  const [busyDns, setBusyDns] = useState<string | null>(null)
  const [dnsSyncingAll, setDnsSyncingAll] = useState(false)
  const [reconciling, setReconciling] = useState(false)
  const [busyKeepalive, setBusyKeepalive] = useState<number | null>(null)
  const [stale, setStale] = useState(false)
  const [resolvedDark, setResolvedDark] = useState(false)
  const [privacyMode, setPrivacyMode] = useState(false)
  const polling = useRef<number | null>(null)
  const pollingBusy = useRef(false)
  const failedRounds = useRef(0)
  const settingsRef = useRef<Settings | null>(null)

  const toast = useCallback((message: string, tone: Toast['tone'] = 'info') => {
    const id = Date.now() + Math.random()
    setToasts((current) => [...current, { id, message, tone }])
    window.setTimeout(() => setToasts((current) => current.filter((item) => item.id !== id)), 4200)
  }, [])

  const loadAll = useCallback(async (): Promise<void> => {
    const [overviewResult, settingsResult] = await Promise.allSettled([
      api<Overview>('/api/v1/overview'),
      api<Settings>('/api/v1/settings'),
    ])

    if (overviewResult.status === 'rejected') {
      const error = overviewResult.reason
      if (error instanceof APIError && error.status === 401) {
        setPhase('login')
        return
      }
      throw error
    }
    setOverview(overviewResult.value)

    if (settingsResult.status === 'fulfilled') {
      settingsRef.current = settingsResult.value
      setSettings(settingsResult.value)
    } else if (!settingsRef.current) {
      throw settingsResult.reason
    }
    setPhase('ready')
  }, [])

  async function refreshAfterSave(message: string) {
    try {
      await loadAll()
      toast(message, 'success')
    } catch (error) {
      toast(`已保存，但刷新数据失败：${error instanceof Error ? error.message : '请稍后重试'}`, 'error')
    }
  }

  useEffect(() => {
    if (overview) syncClock(overview)
  }, [overview])

  useEffect(() => {
    const mode = phase === 'ready' ? settings?.theme : 'light'
    const resolved = resolveTheme(mode)
    applyTheme(mode)
    setResolvedDark(resolved === 'dark')
    if (mode !== 'system') return
    return watchSystemTheme((next) => {
      applyTheme(next)
      setResolvedDark(next === 'dark')
    })
  }, [phase, settings?.theme])

  useEffect(() => {
    if (phase !== 'ready') return
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault()
        setCmdOpen((v) => !v)
      }
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [phase])

  useEffect(() => {
    if (view !== 'settings') setSettingsDirty(false)
  }, [view])

  useEffect(() => {
    window.scrollTo({ top: 0, left: 0, behavior: 'auto' })
  }, [view])

  useEffect(() => {
    if (phase === 'ready' && settings) {
      setPrivacyMode(Boolean(settings.privacy_mask))
    }
  }, [phase, settings?.privacy_mask])

  useEffect(() => {
    if (!mobileToolsOpen) return
    const onDown = (e: MouseEvent) => {
      if (mobileToolsRef.current && !mobileToolsRef.current.contains(e.target as Node)) {
        setMobileToolsOpen(false)
      }
    }
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setMobileToolsOpen(false)
    }
    document.addEventListener('mousedown', onDown)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDown)
      document.removeEventListener('keydown', onKey)
    }
  }, [mobileToolsOpen])

  useEffect(() => {
    return () => {
      if (autoMenuTimer.current) window.clearTimeout(autoMenuTimer.current)
    }
  }, [])

  useEffect(() => {
    void (async () => {
      try {
        const init = await api<InitStatus>('/api/v1/system/init-status')
        setMeta(init)
        if (!init.initialized) {
          setPhase('setup')
          return
        }
        await loadAll()
      } catch (error) {
        if (error instanceof APIError && error.status === 401) {
          setPhase('login')
          return
        }
        setFatal(error instanceof Error ? error.message : '无法连接后端')
        setPhase('fatal')
      }
    })()
  }, [loadAll])

  useEffect(() => {
    if (phase !== 'ready') {
      if (polling.current) window.clearInterval(polling.current)
      return
    }
    polling.current = window.setInterval(() => {
      if (pollingBusy.current) return
      pollingBusy.current = true
      void api<Overview>('/api/v1/overview')
        .then((next) => {
          setOverview(next)
          failedRounds.current = 0
          setStale(false)
        })
        .catch((error) => {
          if (error instanceof APIError && error.status === 401) {
            setPhase('login')
            return
          }
          failedRounds.current += 1
          if (failedRounds.current >= 2) setStale(true)
        })
        .finally(() => {
          pollingBusy.current = false
        })
    }, REFRESH_MS)
    return () => {
      if (polling.current) window.clearInterval(polling.current)
    }
  }, [phase])

  async function toggleQuickTheme() {
    const next = resolvedDark ? 'light' : 'dark'
    applyTheme(next)
    setResolvedDark(next === 'dark')
    setSettings((cur) => (cur ? { ...cur, theme: next } : cur))
    try {
      await post('/api/v1/settings', { theme: next })
    } catch {
      // 后端保存失败不打断当前视觉切换
    }
  }

  async function togglePrivacyMask() {
    const next = !privacyMode
    setPrivacyMode(next)
    setSettings((cur) => (cur ? { ...cur, privacy_mask: next } : cur))
    toast(next ? '隐私打码已开启' : '隐私打码已关闭', 'info')
    try {
      await post('/api/v1/settings', { privacy_mask: next })
    } catch {
      // 后端保存失败不打断当前视觉切换
    }
  }

  async function reconcile() {
    if (reconciling) return
    setReconciling(true)
    try {
      const result = await post<{ busy?: boolean }>('/api/v1/reconcile', undefined, SLOW_TIMEOUT_MS)
      await loadAll()
      if (result?.busy) {
        toast('上一轮同步还没结束，稍等几秒再试', 'info')
      } else {
        toast('已触发一轮同步', 'success')
      }
    } catch (error) {
      toast(error instanceof Error ? error.message : '同步失败', 'error')
    } finally {
      setReconciling(false)
    }
  }

  async function serverAction(serverId: number, action: 'start' | 'stop') {
    setBusyServer(serverId)
    try {
      const result = await post<{
        status?: string
        target_status?: string
        stopped_mode?: string
        managed_note?: string
      }>(`/api/v1/servers/${serverId}/actions/${action}`)
      await loadAll()
      toast(
        action === 'start' ? '已下发开机指令，正在确认状态…' : '已下发停机指令，正在确认状态…',
        'success',
      )
      if (result?.managed_note) {
        toast(result.managed_note, 'info')
      }
    } catch (error) {
      toast(error instanceof Error ? error.message : '操作失败', 'error')
    } finally {
      setBusyServer(null)
    }
  }

  async function reorderServers(orderedIds: number[]) {
    try {
      await post('/api/v1/servers/reorder', { ids: orderedIds })
      await loadAll()
    } catch (error) {
      toast(error instanceof Error ? error.message : '排序保存失败', 'error')
    }
  }

  async function refreshServer(serverId: number) {
    setRefreshingServer(serverId)
    try {
      await post(`/api/v1/servers/${serverId}/refresh`)
      await loadAll()
      toast('已刷新', 'success')
    } catch (error) {
      toast(error instanceof Error ? error.message : '刷新失败', 'error')
    } finally {
      setRefreshingServer(null)
    }
  }

  async function serverBilling(server: Server) {
    setBillingServer(server.id)
    try {
      const result = await post<{ error?: string }>(
        `/api/v1/servers/${server.id}/billing`,
        undefined,
        SLOW_TIMEOUT_MS,
      )
      await loadAll()
      if (result?.error) {
        toast(`费用已刷新，但${result.error}`, 'info')
      } else {
        toast('费用已更新', 'success')
      }
    } catch (error) {
      toast(error instanceof Error ? error.message : '费用查询失败', 'error')
    } finally {
      setBillingServer(null)
    }
  }

  function deleteServer(server: Server) {
    setConfirmBox({
      title: '删除实例',
      message: `确定删除「${server.label}」？`,
      hint: '只删除本机保存的账号配置与密钥，阿里云上的实例本身不受影响，也不会被停机。',
      confirmText: '删除实例',
      failText: '删除失败',
      run: async () => {
        await del(`/api/v1/servers/${server.id}`)
        setDetailServerId((cur) => (cur === server.id ? null : cur))
        await loadAll()
        toast('实例已删除', 'success')
      },
    })
  }

  function replaceEip(server: Server) {
    if (server.eip?.old_kept) {
      setConfirmBox({
        title: '旧 IP 未释放',
        message: `「${server.label}」还保留着旧 IP ${server.eip.old_ip || ''}，不能再次更换 IP。`,
        hint: '请先「回退」或「释放」旧 IP，再换新的 IP。',
        notice: true,
        run: async () => {},
      })
      return
    }
    setEipDialog({ server })
  }

  function rollbackEip(server: Server) {
    setConfirmBox(null)
    setEipAction({ server, action: 'rollback' })
  }

  function releaseOldEip(server: Server) {
    setConfirmBox(null)
    setEipAction({ server, action: 'release' })
  }

  async function switchGroup(group: ShiftGroup) {
    setBusyGroup(group.id)
    try {
      await post(`/api/v1/groups/${group.id}/switch`, undefined, SLOW_TIMEOUT_MS)
      await loadAll()
      toast('正在切到下一台，完成后会推送通知', 'success')
    } catch (error) {
      toast(error instanceof Error ? error.message : '换班失败', 'error')
    } finally {
      setBusyGroup(null)
    }
  }

  function deleteGroup(group: ShiftGroup) {
    setConfirmBox({
      title: '解散换班组',
      message: `确定解散「${group.name}」？`,
      hint: `组内 ${group.members.length} 台实例保持当前状态：跑着的继续跑，停着的继续停着。解散后它们回到闲散手动，不会被单机保活拉起；组绑定的域名会一并解除。`,
      confirmText: '解散换班组',
      failText: '解散失败',
      run: async () => {
        await del(`/api/v1/groups/${group.id}`)
        await loadAll()
        toast('换班组已解散，组员已回到闲散手动', 'success')
      },
    })
  }

  async function switchBalance(group: BalanceGroup) {
    setBusyBalance(group.id)
    try {
      const res = await post<{ result?: { state?: string; note?: string } }>(
        `/api/v1/balances/${group.id}/switch`,
        undefined,
        SLOW_TIMEOUT_MS,
      )
      await loadAll()
      if (res?.result?.state === 'best') {
        toast(res.result.note || '当班已是用量最少的成员，无需切换', 'info')
      } else {
        toast('正在交给流量最少的成员，完成后会推送通知', 'success')
      }
    } catch (error) {
      toast(error instanceof Error ? error.message : '均衡失败', 'error')
    } finally {
      setBusyBalance(null)
    }
  }

  function deleteBalance(group: BalanceGroup) {
    setConfirmBox({
      title: '解散均衡组',
      message: `确定解散「${group.name}」？`,
      hint: `组内 ${group.members.length} 台实例保持当前状态，不会被停机。解散后它们回到闲散手动，组绑定的域名会一并解除。`,
      confirmText: '解散均衡组',
      failText: '解散失败',
      run: async () => {
        await del(`/api/v1/balances/${group.id}`)
        await loadAll()
        toast('均衡组已解散，组员已回到闲散手动', 'success')
      },
    })
  }

  function openKeepaliveDialog(server: Server) {
    setKeepalivePicker(false)
    setKeepaliveDialog({ server, item: null })
  }

  async function toggleKeepalive(item: Keepalive, enabled: boolean) {
    if (busyKeepalive !== null) return
    setBusyKeepalive(item.id)
    try {
      await post(`/api/v1/keepalives/${item.id}/toggle`, { enabled })
      await loadAll()
    } catch (error) {
      toast(error instanceof Error ? error.message : '操作失败', 'error')
    } finally {
      setBusyKeepalive(null)
    }
  }

  function removeKeepalive(item: Keepalive) {
    setConfirmBox({
      title: '移出单机保活',
      message: `确定把「${item.label}」移出单机保活？`,
      hint: '移出后这台机器不再自动拉起，实例记录本身保留，可以随时重新加入。',
      confirmText: '移出保活',
      failText: '操作失败',
      run: async () => {
        await del(`/api/v1/keepalives/${item.id}`)
        await loadAll()
        toast('已移出保活', 'success')
      },
    })
  }

  async function reorderDns(ordered: string[]) {
    try {
      await post('/api/v1/dns/reorder', { records: ordered })
      await loadAll()
    } catch (error) {
      toast(error instanceof Error ? error.message : '排序保存失败', 'error')
    }
  }

  async function bindDns(record: string, kind: string, id: number) {
    setBusyDns(record)
    try {
      const result = await post<{
        records?: string[]
        sync?: { status: string; detail?: string }
      }>(
        `/api/v1/dns/records/${encodeURIComponent(record)}/bind`,
        { kind, id },
        SLOW_TIMEOUT_MS,
      )
      await loadAll()
      const sync = result?.sync?.status ? `，解析${result.sync.status}` : ''
      if (!kind) {
        toast('已解绑，这条记录不再被动', 'success')
      } else if ((result?.records?.length ?? 0) > 1) {
        toast(`已绑定${sync}，该目标现在有 ${result?.records?.length} 条域名`, 'success')
      } else {
        toast(`已绑定${sync}`, 'success')
      }
    } catch (error) {
      toast(error instanceof Error ? error.message : '绑定失败', 'error')
    } finally {
      setBusyDns(null)
    }
  }

  async function syncDns(record: string) {
    setBusyDns(record)
    try {
      const result = await post<{ status?: string; detail?: string }>(
        `/api/v1/dns/records/${encodeURIComponent(record)}/sync`,
        undefined,
        SLOW_TIMEOUT_MS,
      )
      await loadAll()
      const ok = (result?.status ?? '').startsWith('✅')
      toast(
        `${record}：${result?.status ?? '已处理'}${result?.detail && !ok ? `（${result.detail}）` : ''}`,
        ok ? 'success' : 'info',
      )
    } catch (error) {
      toast(error instanceof Error ? error.message : '同步失败', 'error')
    } finally {
      setBusyDns(null)
    }
  }

  async function syncAllDns() {
    setDnsSyncingAll(true)
    try {
      const result = await post<{ items?: { record: string; status: string }[] }>(
        '/api/v1/dns/sync',
        undefined,
        SLOW_TIMEOUT_MS,
      )
      await loadAll()
      const items = result?.items ?? []
      if (items.length === 0) {
        toast('没有需要同步的记录（目标都没在跑，或解析已经是最新的）', 'info')
      } else {
        const failed = items.filter((item) => !item.status.startsWith('✅'))
        toast(
          failed.length === 0
            ? `${items.length} 条记录已同步`
            : `${items.length - failed.length} 条成功，${failed.length} 条失败：${failed
                .map((item) => item.record)
                .join('、')}`,
          failed.length === 0 ? 'success' : 'error',
        )
      }
    } catch (error) {
      toast(error instanceof Error ? error.message : '同步失败', 'error')
    } finally {
      setDnsSyncingAll(false)
    }
  }

  async function addDnsRecord(name: string): Promise<boolean> {
    try {
      await post('/api/v1/dns/records', { record: name })
      await loadAll()
      toast(`已添加 ${name}`, 'success')
      return true
    } catch (error) {
      toast(error instanceof Error ? error.message : '添加失败', 'error')
      return false
    }
  }

  function removeDnsRecord(record: string) {
    setConfirmBox({
      title: '删除记录名',
      message: `确定删除「${record}」？`,
      hint: '只从本机列表里移除，Cloudflare 上的 DNS 记录不会被删；如果它绑了机器，绑定会一并解除。',
      confirmText: '删除记录名',
      failText: '删除失败',
      run: async () => {
        await del(`/api/v1/dns/records/${encodeURIComponent(record)}`)
        await loadAll()
        toast('记录名已删除', 'success')
      },
    })
  }

  async function runConfirm() {
    if (!confirmBox) return
    setConfirmBusy(true)
    try {
      await confirmBox.run()
    } catch (error) {
      toast(error instanceof Error ? error.message : (confirmBox.failText ?? '操作失败'), 'error')
    } finally {
      setConfirmBusy(false)
      setConfirmBox(null)
    }
  }

  function guardSettingsDirty(actionLabel: string, run: () => void) {
    if (view !== 'settings' || !settingsDirty) {
      run()
      return
    }
    setConfirmBox({
      title: '有未保存的修改',
      message: `${actionLabel}会丢掉还没保存的改动。`,
      hint: '想保留的话，先点「保存」再离开。',
      confirmText: '放弃修改并离开',
      run: async () => {
        setSettingsDirty(false)
        run()
      },
    })
  }

  function openAutoMenu() {
    if (autoMenuTimer.current) {
      window.clearTimeout(autoMenuTimer.current)
      autoMenuTimer.current = null
    }
    setAutoMenuOpen(true)
  }

  function closeAutoMenuSoon() {
    if (autoMenuTimer.current) window.clearTimeout(autoMenuTimer.current)
    autoMenuTimer.current = window.setTimeout(() => {
      setAutoMenuOpen(false)
      autoMenuTimer.current = null
    }, 120)
  }

  function goTo(next: View, nextAutoTab?: AutoTab) {
    setAutoMenuOpen(false)
    setMobileAutoOpen(false)
    setMobileToolsOpen(false)
    if (document.activeElement instanceof HTMLElement) {
      document.activeElement.blur()
    }
    if (nextAutoTab) setAutoTab(nextAutoTab)
    if (next === view) {
      window.scrollTo({ top: 0, left: 0, behavior: 'auto' })
      return
    }
    if (next === 'settings') {
      setView(next)
      return
    }
    guardSettingsDirty('离开设置页', () => setView(next))
  }

  async function doLogout() {
    try {
      await post('/api/v1/auth/logout')
    } catch {
      // 后端吊销失败不阻断本地登出
    } finally {
      setPhase('login')
      setOverview(null)
    }
  }

  function logout() {
    guardSettingsDirty('退出登录', () => void doLogout())
  }

  if (phase === 'loading') {
    return (
      <div className="boot">
        <div className="spinner" />
        正在连接…
      </div>
    )
  }

  if (phase === 'fatal') {
    return (
      <div className="boot">
        <AlertTriangle size={22} style={{ color: 'var(--red)' }} />
        <div>{fatal}</div>
        <button className="btn" onClick={() => window.location.reload()}>
          重试
        </button>
      </div>
    )
  }

  if (phase === 'setup' || phase === 'login') {
    return (
      <Auth
        mode={phase}
        brand={meta.brand || 'CDT-Management'}
        onDone={() => {
          setPhase('loading')
          void loadAll().catch(() => setPhase('login'))
        }}
      />
    )
  }

  if (!overview || !settings) {
    return (
      <div className="boot">
        <div className="spinner" />
      </div>
    )
  }

  const keepaliveIds = new Set(overview.keepalives.map((item) => item.server_id))
  const groupedIds = new Set(
    overview.groups.flatMap((group) => group.members.map((member) => member.server_id)),
  )
  const owners = ownerMap(overview)
  const detailServer =
    detailServerId !== null ? overview.servers.find((s) => s.id === detailServerId) ?? null : null

  function goFromDashboard(target: 'servers' | 'keepalive' | 'shift' | 'balance') {
    if (target === 'servers') {
      goTo('servers')
    } else {
      goTo('automation', target)
    }
  }

  return (
    <PrivacyProvider masked={privacyMode}>
    <div className="ab-shell">
      {/* 顶部居中悬浮毛玻璃胶囊导航 */}
      <div className="ab-nav-wrap">
        <header className="ab-pill">
          <button
            type="button"
            className="brand"
            title="回到总览"
            onClick={() => goTo('dashboard')}
          >
            <div className="brand-mark">
              <Repeat size={18} />
            </div>
            <div className="brand-text">
              <strong>{overview.brand}</strong>
            </div>
          </button>

          <nav className="ab-nav" aria-label="主视图">
            {NAV_MAIN.map((item) => {
              const Icon = item.icon
              const count = navCount(item.key, overview)
              if (item.key === 'automation') {
                const autoItems: {
                  key: AutoTab
                  label: string
                  tone: 'keepalive' | 'shift' | 'balance'
                  icon: typeof HeartPulse
                  count: number
                }[] = [
                  {
                    key: 'keepalive',
                    label: '单机保活',
                    tone: 'keepalive',
                    icon: HeartPulse,
                    count: overview.keepalives.length,
                  },
                  {
                    key: 'shift',
                    label: '联合换班',
                    tone: 'shift',
                    icon: Repeat,
                    count: overview.groups.length,
                  },
                  {
                    key: 'balance',
                    label: '流量均衡',
                    tone: 'balance',
                    icon: Scale,
                    count: overview.balances?.length ?? 0,
                  },
                ]
                return (
                  <div
                    key={item.key}
                    className={`ab-nav-dropdown${autoMenuOpen ? ' is-open' : ''}`}
                    onMouseEnter={openAutoMenu}
                    onMouseLeave={closeAutoMenuSoon}
                  >
                    <div
                      role="button"
                      tabIndex={0}
                      className={`ab-nav-item ab-nav-trigger${view === item.key ? ' on' : ''}`}
                      title={item.hint}
                      aria-haspopup="menu"
                      aria-expanded={autoMenuOpen}
                      aria-current={view === item.key ? 'page' : undefined}
                    >
                      <Icon size={14} className={`ab-nav-icon nav-${item.key}`} />
                      <span>{item.label}</span>
                      {count > 0 && <span className="ab-nav-count">{count}</span>}
                      <ChevronDown size={12} className="ab-nav-caret" />
                    </div>
                    <div className="ab-auto-menu" role="menu" aria-label="自动化子模块">
                      {autoItems.map((sub) => {
                        const SubIcon = sub.icon
                        const active = view === 'automation' && autoTab === sub.key
                        return (
                          <button
                            key={sub.key}
                            type="button"
                            role="menuitem"
                            className={`ab-auto-option tone-${sub.tone}${active ? ' on' : ''}`}
                            onClick={() => goTo('automation', sub.key)}
                          >
                            <SubIcon size={14} className="ab-auto-icon" />
                            <span className="ab-auto-label">{sub.label}</span>
                            <span className="ab-auto-count">{sub.count}</span>
                          </button>
                        )
                      })}
                    </div>
                  </div>
                )
              }
              return (
                <button
                  key={item.key}
                  type="button"
                  className={`ab-nav-item${view === item.key ? ' on' : ''}`}
                  title={item.hint}
                  aria-current={view === item.key ? 'page' : undefined}
                  onClick={() => goTo(item.key)}
                >
                  <Icon size={14} className={`ab-nav-icon nav-${item.key}`} />
                  <span>{item.label}</span>
                  {count > 0 && <span className="ab-nav-count">{count}</span>}
                </button>
              )
            })}
          </nav>

          <div className="ab-tools">
            <div className="ab-tools-extra">
              <button
                type="button"
                className="ab-cmd-btn"
                data-tip="搜索实例、域名或快捷操作"
                aria-label="搜索实例、域名或快捷操作 (Ctrl+K)"
                onClick={() => setCmdOpen(true)}
              >
                <Search size={13} />
                <span className="ab-cmd-label">搜索</span>
                <span className="ab-cmd-kbd">⌘K</span>
              </button>

              <button
                type="button"
                className="ab-icon-btn"
                data-tip="立即同步"
                aria-label="立即同步"
                disabled={reconciling}
                onClick={reconcile}
              >
                {reconciling ? <LoaderCircle size={15} className="spin" /> : <RefreshCw size={15} />}
              </button>

              <button
                type="button"
                className="ab-icon-btn"
                data-tip={resolvedDark ? '切换浅色模式' : '切换深色模式'}
                aria-label={resolvedDark ? '切换浅色模式' : '切换深色模式'}
                onClick={() => void toggleQuickTheme()}
              >
                {resolvedDark ? <Sun size={15} /> : <Moon size={15} />}
              </button>

              <button
                type="button"
                className={`ab-icon-btn${privacyMode ? ' on' : ''}`}
                data-tip={privacyMode ? '关闭隐私打码' : '开启隐私打码'}
                aria-label={privacyMode ? '关闭隐私打码' : '开启隐私打码'}
                aria-pressed={privacyMode}
                onClick={() => void togglePrivacyMask()}
              >
                {privacyMode ? <EyeOff size={15} /> : <Eye size={15} />}
              </button>
            </div>

            <div className="ab-mobile-more-wrap" ref={mobileToolsRef}>
              <button
                type="button"
                className={`ab-icon-btn ab-mobile-more-btn${mobileToolsOpen || privacyMode ? ' on' : ''}`}
                title="更多工具"
                aria-haspopup="menu"
                aria-expanded={mobileToolsOpen}
                onClick={() => setMobileToolsOpen((v) => !v)}
              >
                <MoreHorizontal size={16} />
              </button>
              {mobileToolsOpen && (
                <div className="ab-mobile-tools-menu" role="menu" aria-label="快捷工具">
                  <button
                    type="button"
                    role="menuitem"
                    className="ab-auto-option"
                    onClick={() => {
                      setMobileToolsOpen(false)
                      setCmdOpen(true)
                    }}
                  >
                    <Search size={14} className="ab-auto-icon" />
                    <span className="ab-auto-label">搜索</span>
                  </button>
                  <button
                    type="button"
                    role="menuitem"
                    className="ab-auto-option"
                    disabled={reconciling}
                    onClick={() => {
                      setMobileToolsOpen(false)
                      void reconcile()
                    }}
                  >
                    {reconciling ? (
                      <LoaderCircle size={14} className="ab-auto-icon spin" />
                    ) : (
                      <RefreshCw size={14} className="ab-auto-icon" />
                    )}
                    <span className="ab-auto-label">立即同步</span>
                  </button>
                  <button
                    type="button"
                    role="menuitem"
                    className="ab-auto-option"
                    onClick={() => {
                      setMobileToolsOpen(false)
                      void toggleQuickTheme()
                    }}
                  >
                    {resolvedDark ? (
                      <Sun size={14} className="ab-auto-icon" />
                    ) : (
                      <Moon size={14} className="ab-auto-icon" />
                    )}
                    <span className="ab-auto-label">{resolvedDark ? '切换浅色' : '切换深色'}</span>
                  </button>
                  <button
                    type="button"
                    role="menuitem"
                    className={`ab-auto-option${privacyMode ? ' on' : ''}`}
                    onClick={() => {
                      setMobileToolsOpen(false)
                      void togglePrivacyMask()
                    }}
                  >
                    {privacyMode ? (
                      <EyeOff size={14} className="ab-auto-icon" />
                    ) : (
                      <Eye size={14} className="ab-auto-icon" />
                    )}
                    <span className="ab-auto-label">{privacyMode ? '关闭打码' : '隐私打码'}</span>
                  </button>
                </div>
              )}
            </div>

            <button
              type="button"
              className={`ab-icon-btn${view === 'settings' ? ' on' : ''}`}
              data-tip="系统设置"
              aria-label="系统设置"
              onClick={() => goTo('settings')}
            >
              <SettingsIcon size={15} />
            </button>

            <button
              type="button"
              className="ab-icon-btn"
              data-tip="退出登录"
              aria-label="退出登录"
              onClick={logout}
            >
              <LogOut size={15} />
            </button>
          </div>
        </header>
      </div>

      {/* 居中宽画布 */}
      <main className="ab-canvas">
        {view === 'dashboard' && (
          <DashboardView
            overview={overview}
            onNavigate={goFromDashboard}
            onSelectServer={(server) => setDetailServerId(server.id)}
          />
        )}

        {view === 'servers' && (
          <ServersView
            servers={overview.servers}
            owners={owners}
            busyId={busyServer}
            refreshingId={refreshingServer}
            billingId={billingServer}
            onAdd={() => setServerDialog({ open: true, server: null })}
            onEdit={(server) => setServerDialog({ open: true, server })}
            onDelete={deleteServer}
            onRefresh={(server) => refreshServer(server.id)}
            onAction={(server, action) => serverAction(server.id, action)}
            onBilling={serverBilling}
            onReorder={reorderServers}
            onReplaceEip={replaceEip}
            onRollbackEip={rollbackEip}
            onReleaseOldEip={releaseOldEip}
            onAddToKeepalive={(server) => {
              if (keepaliveIds.has(server.id)) {
                toast('这台已经在单机保活里了', 'info')
                return
              }
              openKeepaliveDialog(server)
            }}
          />
        )}

        {view === 'automation' && (
          <>
            {autoTab === 'keepalive' && (
              <KeepaliveView
                keepalives={overview.keepalives}
                servers={overview.servers}
                groupedIds={groupedIds}
                busyId={busyServer}
                refreshingId={refreshingServer}
                togglingId={busyKeepalive}
                onAdd={() => setKeepalivePicker(true)}
                onToggle={toggleKeepalive}
                onEdit={(item) => setKeepaliveDialog({ server: null, item })}
                onRemove={removeKeepalive}
                onAction={serverAction}
                onRefresh={refreshServer}
              />
            )}

            {autoTab === 'shift' && (
              <ShiftView
                groups={overview.groups}
                serverCount={overview.servers.length}
                monthDays={overview.month_days}
                busyId={busyGroup}
                onAdd={() => setGroupDialog({ open: true, group: null })}
                onEdit={(group) => setGroupDialog({ open: true, group })}
                onDelete={deleteGroup}
                onSwitch={switchGroup}
              />
            )}

            {autoTab === 'balance' && (
              <BalanceView
                groups={overview.balances ?? []}
                serverCount={overview.servers.length}
                busyId={busyBalance}
                onAdd={() => setBalanceDialog({ open: true, group: null })}
                onEdit={(group) => setBalanceDialog({ open: true, group })}
                onDelete={deleteBalance}
                onSwitch={switchBalance}
              />
            )}
          </>
        )}

        {view === 'dns' && (
          <DNSView
            dns={overview.dns}
            servers={overview.servers}
            keepalives={overview.keepalives}
            groups={overview.groups}
            balances={overview.balances}
            owners={owners}
            busy={busyDns}
            syncingAll={dnsSyncingAll}
            onBind={bindDns}
            onSync={syncDns}
            onSyncAll={syncAllDns}
            onAddRecord={addDnsRecord}
            onRemoveRecord={removeDnsRecord}
            onReorder={reorderDns}
            onOpenSettings={() => goTo('settings')}
          />
        )}

        {view === 'settings' && settings && (
          <SettingsView
            settings={settings}
            onSaved={refreshAfterSave}
            onDirtyChange={setSettingsDirty}
          />
        )}
      </main>

      {/* 底部极简状态条 */}
      <footer className="ab-foot">
        <div className="ab-foot-status">
          <Badge tone={stale ? 'amber' : 'green'} pulse={!stale}>
            {stale ? '连接异常，数据可能已过期' : '实时轮询中'}
          </Badge>
          {!settings.sdk_ready && <Badge tone="amber">阿里云 SDK 未就绪</Badge>}
          {settings.dry_run && <Badge tone="amber">DRY RUN</Badge>}
        </div>
        <div className="ab-foot-meta">
          <span className="tabular">
            同步间隔 {settings.reconcile_interval}s
            {Number(settings.reconcile_offset) > 0 ? `（第 ${settings.reconcile_offset}s）` : ''} ·{' '}
            {overview.timezone}
          </span>
          <span className="mono ab-foot-ver">
            <Zap size={11} />
            {overview.channel === 'dev' ? 'dev' : `v${overview.version}`}
          </span>
        </div>
      </footer>

      {/* 手机端悬浮毛玻璃胶囊底栏 */}
      {mobileAutoOpen && (
        <div className="ab-mobile-auto-backdrop" onClick={() => setMobileAutoOpen(false)}>
          <div className="ab-mobile-auto-menu" onClick={(e) => e.stopPropagation()}>
            <button
              type="button"
              className={`ab-auto-option tone-keepalive${view === 'automation' && autoTab === 'keepalive' ? ' on' : ''}`}
              onClick={() => goTo('automation', 'keepalive')}
            >
              <HeartPulse size={15} className="ab-auto-icon" />
              <span className="ab-auto-label">单机保活</span>
              <span className="ab-auto-count">{overview.keepalives.length}</span>
            </button>
            <button
              type="button"
              className={`ab-auto-option tone-shift${view === 'automation' && autoTab === 'shift' ? ' on' : ''}`}
              onClick={() => goTo('automation', 'shift')}
            >
              <Repeat size={15} className="ab-auto-icon" />
              <span className="ab-auto-label">联合换班</span>
              <span className="ab-auto-count">{overview.groups.length}</span>
            </button>
            <button
              type="button"
              className={`ab-auto-option tone-balance${view === 'automation' && autoTab === 'balance' ? ' on' : ''}`}
              onClick={() => goTo('automation', 'balance')}
            >
              <Scale size={15} className="ab-auto-icon" />
              <span className="ab-auto-label">流量均衡</span>
              <span className="ab-auto-count">{overview.balances?.length ?? 0}</span>
            </button>
          </div>
        </div>
      )}
      <nav className="ab-tabbar" aria-label="移动端主导航">
        {NAV_MAIN.map((item) => {
          const Icon = item.icon
          const count = navCount(item.key, overview)
          return (
            <button
              key={item.key}
              type="button"
              className={`ab-tab-item${view === item.key ? ' on' : ''}`}
              onClick={() => {
                if (item.key === 'automation') {
                  setMobileAutoOpen((v) => !v)
                } else {
                  goTo(item.key)
                }
              }}
            >
              <Icon size={18} className={`ab-nav-icon nav-${item.key}`} />
              <span>{item.label}</span>
              {count > 0 && <span className="ab-tab-badge">{count}</span>}
            </button>
          )
        })}
      </nav>

      {detailServer && (
        <NodeDetailModal
          server={detailServer}
          owner={owners.get(detailServer.id) ?? detailServer.managed ?? null}
          busy={busyServer === detailServer.id}
          refreshing={refreshingServer === detailServer.id}
          billingBusy={billingServer === detailServer.id}
          onClose={() => setDetailServerId(null)}
          onAction={(action) => void serverAction(detailServer.id, action)}
          onRefresh={() => void refreshServer(detailServer.id)}
          onBilling={() => void serverBilling(detailServer)}
          onEdit={() => {
            setDetailServerId(null)
            setServerDialog({ open: true, server: detailServer })
          }}
          onDelete={() => deleteServer(detailServer)}
          onReplaceEip={() => replaceEip(detailServer)}
          onRollbackEip={() => rollbackEip(detailServer)}
          onReleaseOldEip={() => releaseOldEip(detailServer)}
          onAddToKeepalive={() => {
            setDetailServerId(null)
            if (keepaliveIds.has(detailServer.id)) {
              toast('这台已经在单机保活里了', 'info')
              return
            }
            openKeepaliveDialog(detailServer)
          }}
        />
      )}

      {/* 指令面板 ⌘K */}
      <CommandPalette
        open={cmdOpen}
        overview={overview}
        isDark={resolvedDark}
        onClose={() => setCmdOpen(false)}
        onNavigate={goTo}
        onSelectServer={(s) => setDetailServerId(s.id)}
        onReconcile={() => void reconcile()}
        onToggleTheme={() => void toggleQuickTheme()}
      />

      {serverDialog.open && (
        <ServerDialog
          server={serverDialog.server}
          defaultThresholdPercent={Number(settings.traffic_threshold_pct) || 90}
          onClose={() => setServerDialog({ open: false, server: null })}
          onSaved={(message) => {
            setServerDialog({ open: false, server: null })
            void refreshAfterSave(message)
          }}
          onChanged={() => void loadAll()}
        />
      )}

      {groupDialog.open && (
        <GroupDialog
          group={groupDialog.group}
          servers={overview.servers}
          monthDays={overview.month_days}
          onClose={() => setGroupDialog({ open: false, group: null })}
          onKeepaliveCleared={() => void loadAll()}
          onSaved={(message) => {
            setGroupDialog({ open: false, group: null })
            void refreshAfterSave(message)
          }}
        />
      )}

      {balanceDialog.open && (
        <BalanceDialog
          group={balanceDialog.group}
          servers={overview.servers}
          onClose={() => setBalanceDialog({ open: false, group: null })}
          onSaved={(message) => {
            setBalanceDialog({ open: false, group: null })
            void refreshAfterSave(message)
          }}
        />
      )}

      {keepalivePicker && (
        <Modal
          title="加入单机保活"
          icon={<HeartPulse size={16} style={{ color: 'var(--violet)' }} />}
          onClose={() => setKeepalivePicker(false)}
          footer={
            <>
              <span className="foot-note">已加入单机保活或换班组的机器不可重复选择</span>
              <span className="spacer" />
              <button className="btn" onClick={() => setKeepalivePicker(false)}>
                关闭
              </button>
            </>
          }
        >
          {overview.servers.length === 0 ? (
            <div className="hint">还没有实例，先去「实例」页添加</div>
          ) : (
            <div className="server-pick-list">
              {overview.servers.map((server) => {
                const inKeepalive = keepaliveIds.has(server.id)
                const inGroup = groupedIds.has(server.id)
                const blocked = inKeepalive || inGroup
                const reason = inGroup
                  ? '已加入联合换班组，一台机器只能进一个组'
                  : inKeepalive
                    ? '已加入单机保活，先移出后再添加'
                    : ''
                const display = owners.get(server.id) ?? server.managed ?? null
                return (
                  <button
                    type="button"
                    key={server.id}
                    className={`server-pick-row${blocked ? ' is-disabled' : ''}`}
                    disabled={blocked}
                    title={reason || `选择「${server.label}」`}
                    onClick={() => openKeepaliveDialog(server)}
                  >
                    <span className="server-pick-main">
                      <span className="server-pick-name">{server.label}</span>
                      <code className="server-pick-id">{server.instance_id || '未填实例 ID'}</code>
                    </span>
                    <span
                      className={`owner-tag ${ownerTone(display)}${display && !display.active ? ' paused' : ''}`}
                    >
                      <OwnerIcon kind={ownerIcon(display)} />
                      <span className="owner-tag-text">{ownerLabel(display)}</span>
                    </span>
                  </button>
                )
              })}
            </div>
          )}
        </Modal>
      )}

      {keepaliveDialog && (
        <KeepaliveDialog
          server={keepaliveDialog.server}
          item={keepaliveDialog.item}
          onClose={() => setKeepaliveDialog(null)}
          onSaved={(message) => {
            setKeepaliveDialog(null)
            void loadAll()
            toast(message, 'success')
          }}
        />
      )}

      {eipDialog && (
        <EipDialog
          server={eipDialog.server}
          onClose={() => setEipDialog(null)}
          onDone={(message) => {
            setEipDialog(null)
            void loadAll()
            toast(message, 'success')
          }}
        />
      )}

      {eipAction && (
        <EipActionDialog
          server={eipAction.server}
          action={eipAction.action}
          onClose={() => setEipAction(null)}
          onDone={(message) => {
            setEipAction(null)
            void loadAll()
            toast(message, 'success')
          }}
        />
      )}

      {confirmBox && (
        <ConfirmDialog
          title={confirmBox.title}
          message={confirmBox.message}
          hint={confirmBox.hint}
          confirmText={confirmBox.confirmText}
          notice={confirmBox.notice}
          busy={confirmBusy}
          onCancel={() => setConfirmBox(null)}
          onConfirm={() => void runConfirm()}
        />
      )}

      <div className="toasts">
        {toasts.map((item) => (
          <div className={`toast ${item.tone}`} key={item.id}>
            {item.message}
          </div>
        ))}
      </div>
    </div>
    </PrivacyProvider>
  )
}
