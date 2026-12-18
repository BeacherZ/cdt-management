import { useEffect, useMemo, useRef, useState } from 'react'
import {
  Gauge,
  Globe2,
  HeartPulse,
  Moon,
  RefreshCw,
  Repeat,
  Scale,
  Search,
  Server as ServerIcon,
  Settings as SettingsIcon,
  Sun,
} from 'lucide-react'
import type { Overview, Server } from '../types'
import { useMask } from '../privacy'

type CmdItem = {
  id: string
  group: string
  label: string
  sub?: string
  icon: typeof Search
  run: () => void
}

export default function CommandPalette({
  open,
  overview,
  isDark,
  onClose,
  onNavigate,
  onSelectServer,
  onReconcile,
  onToggleTheme,
}: {
  open: boolean
  overview: Overview
  isDark: boolean
  onClose: () => void
  onNavigate: (view: 'dashboard' | 'servers' | 'automation' | 'dns' | 'settings', autoTab?: 'shift' | 'balance' | 'keepalive') => void
  onSelectServer: (server: Server) => void
  onReconcile: () => void
  onToggleTheme: () => void
}) {
  const [query, setQuery] = useState('')
  const [active, setActive] = useState(0)
  const mask = useMask()
  const inputRef = useRef<HTMLInputElement>(null)

  useEffect(() => {
    if (!open) return
    setQuery('')
    setActive(0)
    window.setTimeout(() => inputRef.current?.focus(), 20)
  }, [open])

  const items = useMemo<CmdItem[]>(() => {
    const list: CmdItem[] = [
      { id: 'nav-dashboard', group: '导航', label: '运行总览', sub: '总览态势与事件', icon: Gauge, run: () => onNavigate('dashboard') },
      { id: 'nav-servers', group: '导航', label: '实例管理', sub: `${overview.servers.length} 台实例`, icon: ServerIcon, run: () => onNavigate('servers') },
      { id: 'nav-keepalive', group: '导航', label: '自动化 · 单机保活', sub: `${overview.keepalives.length} 台`, icon: HeartPulse, run: () => onNavigate('automation', 'keepalive') },
      { id: 'nav-shift', group: '导航', label: '自动化 · 联合换班', sub: `${overview.groups.length} 组`, icon: Repeat, run: () => onNavigate('automation', 'shift') },
      { id: 'nav-balance', group: '导航', label: '自动化 · 流量均衡', sub: `${overview.balances.length} 组`, icon: Scale, run: () => onNavigate('automation', 'balance') },
      { id: 'nav-dns', group: '导航', label: 'DNS 解析', sub: `${overview.dns.records.length} 条记录`, icon: Globe2, run: () => onNavigate('dns') },
      { id: 'nav-settings', group: '导航', label: '系统设置', sub: '常规 / DDNS / 通知', icon: SettingsIcon, run: () => onNavigate('settings') },
      { id: 'act-sync', group: '快捷操作', label: '立即触发一轮同步', sub: 'Reconcile', icon: RefreshCw, run: onReconcile },
      {
        id: 'act-theme',
        group: '快捷操作',
        label: isDark ? '切换为浅色模式' : '切换为深色模式',
        sub: isDark ? 'Light' : 'Dark',
        icon: isDark ? Sun : Moon,
        run: onToggleTheme,
      },
    ]

    for (const s of overview.servers) {
      list.push({
        id: `srv-${s.id}`,
        group: '节点',
        label: s.label,
        sub: `${s.public_ip ? mask.ip(s.public_ip) : '无公网IP'} · ${s.instance_status === 'Running' ? '运行中' : '已停机'}`,
        icon: ServerIcon,
        run: () => onSelectServer(s),
      })
    }

    for (const r of overview.dns.records) {
      list.push({
        id: `dns-${r.record}`,
        group: 'DNS 记录',
        label: mask.domain(r.record),
        sub: r.last_ip ? mask.ip(r.last_ip) : '未同步',
        icon: Globe2,
        run: () => onNavigate('dns'),
      })
    }

    const q = query.trim().toLowerCase()
    if (!q) return list
    return list.filter(
      (item) =>
        item.label.toLowerCase().includes(q) ||
        (item.sub && item.sub.toLowerCase().includes(q)) ||
        item.group.toLowerCase().includes(q),
    )
  }, [overview, isDark, query, mask, onNavigate, onSelectServer, onReconcile, onToggleTheme])

  useEffect(() => {
    setActive(0)
  }, [query])

  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        onClose()
      } else if (e.key === 'ArrowDown') {
        e.preventDefault()
        setActive((v) => (items.length ? (v + 1) % items.length : 0))
      } else if (e.key === 'ArrowUp') {
        e.preventDefault()
        setActive((v) => (items.length ? (v - 1 + items.length) % items.length : 0))
      } else if (e.key === 'Enter' && items[active]) {
        e.preventDefault()
        items[active].run()
        onClose()
      }
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [open, items, active, onClose])

  if (!open) return null

  let lastGroup = ''
  return (
    <div className="overlay is-center" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <div className="cmd-dialog" role="dialog" aria-modal="true" aria-label="快捷指令面板">
        <div className="cmd-input-row">
          <Search size={16} className="muted" />
          <input
            ref={inputRef}
            className="cmd-input"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="搜索节点、域名、页面或快捷操作…"
          />
          <span className="ct-cmd-kbd">ESC</span>
        </div>

        <div className="cmd-list">
          {items.length === 0 ? (
            <div className="empty" style={{ padding: '28px 16px' }}>
              <strong>没有匹配项</strong>
              <p>试试输入节点名、IP 或域名关键字</p>
            </div>
          ) : (
            items.map((item, idx) => {
              const Icon = item.icon
              const showGroup = item.group !== lastGroup
              lastGroup = item.group
              return (
                <div key={item.id}>
                  {showGroup && <div className="cmd-group-label">{item.group}</div>}
                  <button
                    type="button"
                    className={`cmd-item${idx === active ? ' active' : ''}`}
                    onMouseEnter={() => setActive(idx)}
                    onClick={() => {
                      item.run()
                      onClose()
                    }}
                  >
                    <Icon size={14} />
                    <span>{item.label}</span>
                    {item.sub && <span className="cmd-item-sub">{item.sub}</span>}
                  </button>
                </div>
              )
            })
          )}
        </div>

        <div className="cmd-foot">
          <span>↑↓ 选择 · Enter 执行</span>
          <span>⌘K / Ctrl+K 随时呼出</span>
        </div>
      </div>
    </div>
  )
}
