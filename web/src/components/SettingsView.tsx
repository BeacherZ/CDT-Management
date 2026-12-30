import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  BellRing,
  ChevronDown,
  ChevronUp,
  Download,
  FileKey2,
  Github,
  Globe2,
  Info,
  KeyRound,
  Link2,
  LoaderCircle,
  Palette,
  RefreshCw,
  Save,
  Send,
  ShieldCheck,
  SlidersHorizontal,
  TriangleAlert,
  UserRound,
} from 'lucide-react'
import { SLOW_TIMEOUT_MS, api, fetchLatestRelease, post } from '../api'
import type { EventItem, Settings } from '../types'
import EventRow, { EVENT_CATEGORIES, classifyEvent, type EventCategory } from './EventRow'
import SecurityBackupPanel from './SecurityBackupPanel'
import { Modal, Segmented, Switch } from './ui'

const REPORT_EVENT_PAGE = 10
const REPORT_EVENT_LIMIT = 50

type Props = {
  settings: Settings
  onSaved: (message: string) => void
  /** 有没有未保存的改动：父层据此在切页 / 退出登录前拦一下，别让草稿静默丢掉 */
  onDirtyChange?: (dirty: boolean) => void
  /** 作为独立模块页渲染（模块 → 事件报告）：固定到该分类，不显示设置页头和分类侧栏 */
  standaloneTab?: Tab
}

type Tab = 'general' | 'notify' | 'security' | 'backup' | 'about'
type SettingsDraft = Settings & {
  bark: Settings['bark'] & { device_key?: string; basic_password?: string }
}

type ChannelKey = 'telegram' | 'email' | 'webhook' | 'bark'

const CHANNELS: { key: ChannelKey; label: string }[] = [
  { key: 'telegram', label: 'Telegram' },
  { key: 'email', label: '邮件（SMTP）' },
  { key: 'webhook', label: 'Webhook' },
  { key: 'bark', label: 'Bark' },
]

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
  // 1.2.6 及以前没有这个字段，补 0 让输入框保持受控
  if (!draft.reconcile_offset) draft.reconcile_offset = '0'
  // 老后端 / 老配置没有 theme / skin：默认跟随系统 + 经典瓷白
  if (draft.theme !== 'dark' && draft.theme !== 'light') draft.theme = 'system'
  if (draft.skin !== 'classic' && draft.skin !== 'animal') draft.skin = 'classic'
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

function NotifyRow({
  label,
  hint,
  checked,
  onChange,
}: {
  label: string
  hint: string
  checked: boolean
  onChange: (value: boolean) => void
}) {
  return (
    <div className="notify-row">
      <strong className="notify-name" title={label}>
        {label}
      </strong>
      <span className="notify-hint">{hint}</span>
      <button
        type="button"
        role="switch"
        aria-checked={checked}
        aria-label={label}
        className={`switch${checked ? ' on' : ''}`}
        onClick={() => onChange(!checked)}
      />
    </div>
  )
}

export default function SettingsView({ settings, onSaved, onDirtyChange, standaloneTab }: Props) {
  const standalone = Boolean(standaloneTab)
  const [tab, setTab] = useState<Tab>(standaloneTab ?? 'general')
  const [channelModal, setChannelModal] = useState<ChannelKey | null>(null)
  const [channelSaving, setChannelSaving] = useState(false)
  const channelDraft = useRef<SettingsDraft | null>(null)
  const [eventModal, setEventModal] = useState(false)
  const [eventSaving, setEventSaving] = useState(false)
  const eventDraft = useRef<SettingsDraft | null>(null)
  const [events, setEvents] = useState<EventItem[]>([])
  const [eventsLoading, setEventsLoading] = useState(false)
  const [eventCategory, setEventCategory] = useState<EventCategory>('all')
  const [eventVisible, setEventVisible] = useState(REPORT_EVENT_PAGE)
  const [form, setForm] = useState(() => makeDraft(settings))
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [testing, setTesting] = useState('')
  const [testResult, setTestResult] = useState('')
  const [newUsername, setNewUsername] = useState(settings.admin_username ?? '')
  const [newPassword, setNewPassword] = useState('')
  const [currentPassword, setCurrentPassword] = useState('')

  // 判断「改过没有」的基线：后端最近一次返回的设置 / 用户名
  const baseline = useRef<string | null>(null)
  const baselineUser = useRef(settings.admin_username ?? '')
  const prevSettingsRef = useRef<Settings | null>(null)
  // 回调每轮渲染都是新的内联函数，放进依赖会让 effect 反复触发，用 ref 兜住
  const dirtyNotify = useRef(onDirtyChange)
  dirtyNotify.current = onDirtyChange

  useEffect(() => {
    if (standaloneTab) setTab(standaloneTab)
  }, [standaloneTab])

  // 切换 Tab 时清理上一页残留的错误与测试提示条
  useEffect(() => {
    setError('')
    setTestResult('')
  }, [tab])

  // 设置被后台刷新（如保存后重新拉取）时，草稿跟着走，避免显示过期值；
  // 若仅仅是顶栏快捷切换了主题/风格/隐私打码，只同步外观字段，绝不清空用户正在编辑的表单。
  useEffect(() => {
    const prev = prevSettingsRef.current
    prevSettingsRef.current = settings
    const draft = makeDraft(settings)
    if (prev) {
      const stripUi = (s: Settings) =>
        JSON.stringify({ ...s, theme: '', skin: '', privacy_mask: false })
      if (stripUi(prev) === stripUi(settings)) {
        baseline.current = fingerprint(draft)
        setForm((cur) => ({ ...cur, theme: draft.theme, skin: draft.skin }))
        return
      }
    }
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

  async function save(): Promise<boolean> {
    setError('')
    const changingAccount =
      (newUsername.trim() !== '' && newUsername.trim() !== (settings.admin_username ?? '')) ||
      newPassword !== ''
    if (changingAccount && !currentPassword) {
      setError('修改管理员用户名或密码前，请先输入当前登录密码')
      return false
    }
    setBusy(true)
    try {
      await post('/api/v1/settings', {
        theme: form.theme,
        skin: form.skin ?? 'classic',
        timezone: form.timezone,
        public_url: form.public_url,
        traffic_threshold_pct: Number(form.traffic_threshold_pct),
        reconcile_interval: Number(form.reconcile_interval),
        reconcile_offset: Number(form.reconcile_offset),
        billing_enabled: form.billing_enabled,
        billing_interval: Number(form.billing_interval),
        daily_report_enabled: form.daily_report_enabled,
        daily_report_time: form.daily_report_time,
        notify_enabled: form.notify_enabled ?? true,
        notify_on_shift: form.notify_on_shift,
        notify_on_balance: form.notify_on_balance,
        notify_on_balance_error: form.notify_on_balance_error,
        notify_on_failover: form.notify_on_failover,
        notify_on_recovery: form.notify_on_recovery,
        notify_on_breaker: form.notify_on_breaker,
        notify_on_limit_stop: form.notify_on_limit_stop,
        notify_on_error: form.notify_on_error,
        notify_on_keepalive: form.notify_on_keepalive,
        notify_on_cost_over: form.notify_on_cost_over ?? true,
        notify_on_login: form.notify_on_login ?? true,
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
        current_password: changingAccount ? currentPassword : undefined,
      })
      // 密码不回显：保存成功后清空，否则密码框一直是「有输入」状态，
      // 明明已经保存完了，切页还会被判成有未保存的改动
      setNewPassword('')
      setCurrentPassword('')
      onSaved('设置已保存')
      return true
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存失败')
      return false
    } finally {
      setBusy(false)
    }
  }

  function channelEnabled(key: ChannelKey): boolean {
    if (key === 'telegram') return form.telegram.enabled
    if (key === 'email') return form.email.enabled
    if (key === 'webhook') return form.webhook.enabled
    return form.bark.enabled
  }

  const loadEvents = useCallback(async () => {
    setEventsLoading(true)
    try {
      const data = await api<{ items: EventItem[] }>(`/api/v1/events?limit=${REPORT_EVENT_LIMIT}`)
      setEvents(data.items ?? [])
    } catch {
      /* 拉取失败保持已有列表 */
    } finally {
      setEventsLoading(false)
    }
  }, [])

  useEffect(() => {
    if (tab !== 'notify') return
    void loadEvents()
    const timer = window.setInterval(() => void loadEvents(), 30_000)
    return () => window.clearInterval(timer)
  }, [tab, loadEvents])

  const eventCounts = useMemo(() => {
    const counts: Record<EventCategory, number> = {
      all: events.length,
      shift: 0,
      balance: 0,
      limit: 0,
      instance: 0,
      dns: 0,
      system: 0,
    }
    for (const ev of events) {
      counts[classifyEvent(ev)] += 1
    }
    return counts
  }, [events])

  const filteredEvents = useMemo(
    () => (eventCategory === 'all' ? events : events.filter((ev) => classifyEvent(ev) === eventCategory)),
    [events, eventCategory],
  )
  const shownEvents = filteredEvents.slice(0, eventVisible)
  const hiddenEvents = Math.max(0, filteredEvents.length - shownEvents.length)

  async function toggleNotifyEnabled(next: boolean) {
    if (busy) return
    setBusy(true)
    setError('')
    try {
      await post('/api/v1/settings', { notify_enabled: next })
      patch((draft) => {
        draft.notify_enabled = next
      })
      onSaved(next ? '事件推送已开启' : '事件推送已关闭')
    } catch (err) {
      setError(err instanceof Error ? err.message : '切换事件推送总开关失败')
    } finally {
      setBusy(false)
    }
  }

  function openEventModal() {
    eventDraft.current = structuredClone(form)
    setError('')
    setEventModal(true)
  }

  function closeEventModal() {
    if (eventDraft.current) setForm(eventDraft.current)
    eventDraft.current = null
    setEventModal(false)
  }

  async function saveEventModal() {
    setEventSaving(true)
    const ok = await save()
    setEventSaving(false)
    if (ok) {
      eventDraft.current = null
      setEventModal(false)
    }
  }

  function openChannelModal(key: ChannelKey) {
    channelDraft.current = structuredClone(form)
    setTestResult('')
    setChannelModal(key)
  }

  function closeChannelModal() {
    if (channelDraft.current) setForm(channelDraft.current)
    channelDraft.current = null
    setTestResult('')
    setChannelModal(null)
  }

  async function saveChannelModal() {
    setChannelSaving(true)
    const ok = await save()
    setChannelSaving(false)
    if (ok) {
      channelDraft.current = null
      setTestResult('')
      setChannelModal(null)
    }
  }

  const enabledChannels = CHANNELS.filter((channel) => channelEnabled(channel.key))

  async function test(channel: string) {
    setTesting(channel)
    setTestResult('')
    try {
      // 把当前表单草稿一起发过去，测的是「此刻填的值」而不是已保存的旧配置；
      // 留空的敏感字段（token / 密码）后端会回退到已保存值。
      const result = await post<{ ok: boolean; detail: string; status?: string }>(
        `/api/v1/settings/test/${channel}`,
        form,
        // 测试连接要真连 Telegram / SMTP / 推送地址等服务
        SLOW_TIMEOUT_MS,
      )
      // 设置接口返回的 status 已带 emoji（如「✅ 连接正常」），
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
  const mailPassword = (form.email as unknown as { password?: string }).password || ''

  const notifyMasterOn = form.notify_enabled ?? true

  const notifyChannelBar = (
    <div className="card dns-provider-bar">
      <div className="dns-provider-bar-main">
        <div className="dns-provider-master">
          <button
            type="button"
            role="switch"
            aria-checked={notifyMasterOn}
            aria-label="事件报告总开关"
            className={`switch${notifyMasterOn ? ' on' : ''}`}
            disabled={busy}
            onClick={() => void toggleNotifyEnabled(!notifyMasterOn)}
          />
          <span className="dns-provider-master-label">
            {notifyMasterOn ? '事件报告已开启' : '事件报告未开启'}
          </span>
        </div>
        {notifyMasterOn && enabledChannels.length === 0 && (
          <span className="dns-provider-warn">还没有启用通知渠道，通知不会发出</span>
        )}
      </div>
      <div className="dns-provider-bar-right">
        <div className="dns-provider-chips">
          {enabledChannels.length > 0 ? (
            enabledChannels.map((channel) => (
              <span className="dns-provider-chip" key={channel.key}>
                <i className="provider-dot on" aria-hidden />
                {channel.label}
              </span>
            ))
          ) : (
            <span className="dns-provider-empty">
              启用任意渠道后，换班、均衡、异常等通知都会按这里发送
            </span>
          )}
        </div>
        <button
          type="button"
          className="btn"
          onClick={openEventModal}
        >
          <BellRing size={14} /> 事件配置
        </button>
        <button
          type="button"
          className="btn primary"
          onClick={() => openChannelModal('telegram')}
        >
          <KeyRound size={14} /> 渠道配置
        </button>
      </div>
    </div>
  )

  return (
    <>
      {standalone ? (
        <div className="page-head">
          <div>
            <h1>事件报告</h1>
            <p>
              支持 Telegram、邮件、Webhook、Bark 多渠道同时开启，自动推送换班、均衡、超限、阻断、余额预警与每日汇总，并按类型检索近期全部系统事件（保留最新 {REPORT_EVENT_LIMIT} 条）。
            </p>
          </div>
        </div>
      ) : (
        <div className="page-head">
          <div>
            <h1>设置</h1>
            <p>
              账号、巡检节奏与安全备份都在这里配置。DDNS 解析在顶部「模块 → DDNS」里设置。
              切换左侧菜单即可，改完点底部「保存」生效。
            </p>
          </div>
        </div>
      )}

      {standalone && tab === 'notify' && notifyChannelBar}

      <div className={standalone ? 'settings-standalone' : 'settings-layout'}>
        {!standalone && (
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
        )}
        <div className="settings-main">
          <div className="settings-body">
            {tab === 'general' && (
              <>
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
                      每轮巡检从这一秒开始，默认 0；多台实例串行查询，设一次即可。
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
                  <label>界面风格</label>
                  <Segmented
                    value={form.skin ?? 'classic'}
                    options={[
                      { value: 'classic', label: '经典瓷白' },
                      { value: 'animal', label: '动森海岛' },
                    ]}
                    onChange={(value) => patch((draft) => (draft.skin = value))}
                  />
                  <div className="hint">
                    默认「经典瓷白」。配置保存在后端，换浏览器、换设备都保持一致（顶栏也可一键切换）。
                  </div>
                </div>
                <div className="field" style={{ marginTop: 12 }}>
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
                    默认跟随系统。选「浅色 / 深色」会保存在后端，换浏览器、换设备都保持一致（顶栏也可一键切换）；仅「跟随系统」随客户端系统切换。
                  </div>
                </div>
              </>
            )}

            {tab === 'notify' && (
              <>
                {!standalone && notifyChannelBar}

                <div className="events-center">
                  <div className="events-toolbar">
                    <div className="events-filters" role="tablist" aria-label="事件类型筛选">
                      {EVENT_CATEGORIES.map((cat) => (
                        <button
                          key={cat.key}
                          type="button"
                          role="tab"
                          aria-selected={eventCategory === cat.key}
                          className={`events-filter-pill${eventCategory === cat.key ? ' on' : ''}`}
                          onClick={() => {
                            setEventCategory(cat.key)
                            setEventVisible(REPORT_EVENT_PAGE)
                          }}
                        >
                          <span>{cat.label}</span>
                          {eventCounts[cat.key] > 0 && (
                            <em className="tabular">{eventCounts[cat.key]}</em>
                          )}
                        </button>
                      ))}
                    </div>
                    <div className="events-toolbar-right">
                      <span className="events-toolbar-meta tabular">
                        共 {filteredEvents.length} 条
                      </span>
                      <button
                        type="button"
                        className="btn ghost sm"
                        onClick={() => void loadEvents()}
                        disabled={eventsLoading}
                        title="刷新事件列表"
                      >
                        <RefreshCw size={13} className={eventsLoading ? 'spin' : undefined} />
                        刷新
                      </button>
                    </div>
                  </div>

                  {eventsLoading && events.length === 0 ? (
                    <div className="cost-curve-empty">
                      <LoaderCircle size={15} className="spin" /> 正在加载事件记录…
                    </div>
                  ) : shownEvents.length === 0 ? (
                    <div className="empty">
                      <div className="empty-icon">
                        <Info size={20} />
                      </div>
                      <strong>{eventCategory === 'all' ? '暂无事件' : '当前分类暂无事件'}</strong>
                      <p>
                        {eventCategory === 'all'
                          ? '系统运行后，换班、均衡、超限、API 查询与系统变更都会记录在这里。'
                          : '切换其他事件分类查看，或等待新事件产生。'}
                      </p>
                    </div>
                  ) : (
                    <>
                      <div className="events">
                        {shownEvents.map((event) => (
                          <EventRow key={event.id} event={event} />
                        ))}
                      </div>
                      {(hiddenEvents > 0 || (eventVisible > REPORT_EVENT_PAGE && filteredEvents.length > REPORT_EVENT_PAGE)) && (
                        <div className="events-pager">
                          {hiddenEvents > 0 && (
                            <button
                              type="button"
                              className="btn ghost events-more"
                              onClick={() => setEventVisible((cur) => cur + REPORT_EVENT_PAGE)}
                            >
                              <ChevronDown size={14} />
                              显示更多事件（还有 {hiddenEvents} 条）
                            </button>
                          )}
                          {eventVisible > REPORT_EVENT_PAGE && filteredEvents.length > REPORT_EVENT_PAGE && (
                            <button
                              type="button"
                              className="btn ghost events-fold"
                              onClick={() => setEventVisible(REPORT_EVENT_PAGE)}
                            >
                              <ChevronUp size={14} />
                              收起
                            </button>
                          )}
                        </div>
                      )}
                    </>
                  )}
                </div>

                {eventModal && (
                  <Modal
                    wide
                    title="事件配置"
                    icon={<BellRing size={15} style={{ color: 'var(--accent)' }} />}
                    onClose={() => closeEventModal()}
                    footer={
                      <div className="dns-modal-foot">
                        <div className="dns-modal-foot-left">
                          <span className="foot-note">勾选后，对应事件会通过已启用的通知渠道推送</span>
                        </div>
                        <div className="dns-modal-foot-right">
                          <button
                            type="button"
                            className="btn"
                            onClick={() => closeEventModal()}
                            disabled={eventSaving}
                          >
                            取消
                          </button>
                          <button
                            type="button"
                            className="btn primary"
                            onClick={() => void saveEventModal()}
                            disabled={eventSaving}
                          >
                            {eventSaving ? <LoaderCircle size={13} className="spin" /> : null} 保存
                          </button>
                        </div>
                      </div>
                    }
                  >
                    <div className="notify-list">
                      <div className="notify-group">
                        <div className="notify-group-title">流程完成</div>
                        <NotifyRow
                          label="联合换班完成"
                          hint="按排班表把域名和运行权交给下一位成员后提醒"
                          checked={form.notify_on_shift}
                          onChange={(value) => patch((draft) => (draft.notify_on_shift = value))}
                        />
                        <NotifyRow
                          label="流量均衡完成"
                          hint="域名切到当前累计用得最少的成员后提醒"
                          checked={form.notify_on_balance}
                          onChange={(value) => patch((draft) => (draft.notify_on_balance = value))}
                        />
                      </div>

                      <div className="notify-group">
                        <div className="notify-group-title">流程异常</div>
                        <NotifyRow
                          label="联合换班异常"
                          hint="准点换班超过 10 分钟仍未就绪时提醒"
                          checked={form.notify_on_error}
                          onChange={(value) => patch((draft) => (draft.notify_on_error = value))}
                        />
                        <NotifyRow
                          label="流量均衡异常"
                          hint="切换超过 10 分钟仍未就绪时提醒，同一组一小时内只提醒一次"
                          checked={form.notify_on_balance_error}
                          onChange={(value) => patch((draft) => (draft.notify_on_balance_error = value))}
                        />
                      </div>

                      <div className="notify-group">
                        <div className="notify-group-title">实例与保护</div>
                        <NotifyRow
                          label="故障转移"
                          hint="当班流量超限、被抢占后多次拉不起来，或保活超时，自动交给备用实例 / 用量最少的成员接替时提醒"
                          checked={form.notify_on_failover}
                          onChange={(value) => patch((draft) => (draft.notify_on_failover = value))}
                        />
                        <NotifyRow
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
                        <NotifyRow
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
                        <NotifyRow
                          label="费用目标超限"
                          hint="按量预测或本月已出费用超出设定的目标上限时推送提醒"
                          checked={form.notify_on_cost_over ?? true}
                          onChange={(value) =>
                            patch((draft) => (draft.notify_on_cost_over = value))
                          }
                        />
                      </div>

                      <div className="notify-group">
                        <div className="notify-group-title">安全</div>
                        <NotifyRow
                          label="异常登录通知"
                          hint="新 IP 登录、连续输错 3 次密码或使用恢复码登录时，通过已启用的通知渠道推送提醒"
                          checked={form.notify_on_login ?? true}
                          onChange={(value) => patch((draft) => (draft.notify_on_login = value))}
                        />
                      </div>
                    </div>
                  </Modal>
                )}

                {channelModal && (
                  <Modal
                    title="通知渠道配置"
                    icon={<KeyRound size={15} style={{ color: 'var(--accent)' }} />}
                    onClose={() => closeChannelModal()}
                    footer={
                      <div className="dns-modal-foot">
                        <div className="dns-modal-foot-left">
                          <button
                            type="button"
                            className="btn sm"
                            onClick={() => void test(channelModal)}
                            disabled={testing !== ''}
                          >
                            {testing === channelModal ? (
                              <LoaderCircle size={13} className="spin" />
                            ) : (
                              <Send size={13} />
                            )}
                            发送测试
                          </button>
                          {testResult && (
                            <span className="dns-test-result" title={testResult}>
                              {testResult}
                            </span>
                          )}
                        </div>
                        <div className="dns-modal-foot-right">
                          <button
                            type="button"
                            className="btn"
                            onClick={() => closeChannelModal()}
                            disabled={channelSaving}
                          >
                            取消
                          </button>
                          <button
                            type="button"
                            className="btn primary"
                            onClick={() => void saveChannelModal()}
                            disabled={channelSaving}
                          >
                            {channelSaving ? <LoaderCircle size={13} className="spin" /> : null} 保存
                          </button>
                        </div>
                      </div>
                    }
                  >
                    <div className="dns-provider-tabs" role="tablist" aria-label="通知渠道">
                      {CHANNELS.map((channel) => (
                        <button
                          key={channel.key}
                          type="button"
                          role="tab"
                          aria-selected={channelModal === channel.key}
                          className={`dns-provider-tab${channelModal === channel.key ? ' on' : ''}`}
                          onClick={() => {
                            setChannelModal(channel.key)
                            setTestResult('')
                            setError('')
                          }}
                        >
                          <i
                            className={`provider-dot${channelEnabled(channel.key) ? ' on' : ''}`}
                            aria-hidden
                          />
                          {channel.label}
                        </button>
                      ))}
                    </div>
                    <div className="dns-provider-current">
                      当前配置：{CHANNELS.find((channel) => channel.key === channelModal)?.label}
                      {channelEnabled(channelModal) ? ' · 已启用' : ' · 未启用'}
                    </div>
                    {channelModal === 'telegram' && (
                      <>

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
                      </>
                    )}
                    {channelModal === 'email' && (
                      <>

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
                      </>
                    )}
                    {channelModal === 'webhook' && (
                      <>

                        <Switch
                          label="启用 Webhook"
                          checked={form.webhook.enabled}
                          onChange={(value) => patch((draft) => (draft.webhook.enabled = value))}
                        />
                        <div className="field">
                          <label>国内群机器人一键预设（自动填充官方 JSON 模板）</label>
                          <div className="dns-provider-tabs">
                            {(
                              [
                                {
                                  key: 'feishu',
                                  label: '飞书机器人',
                                  body: '{"msg_type":"text","content":{"text":"{title}\\n{text}"}}',
                                },
                                {
                                  key: 'dingtalk',
                                  label: '钉钉机器人',
                                  body: '{"msgtype":"text","text":{"content":"{title}\\n{text}"}}',
                                },
                                {
                                  key: 'wecom',
                                  label: '企业微信机器人',
                                  body: '{"msgtype":"text","text":{"content":"{title}\\n{text}"}}',
                                },
                                {
                                  key: 'custom',
                                  label: '自定义 / 默认',
                                  body: '',
                                },
                              ] as const
                            ).map((preset) => (
                              <button
                                key={preset.key}
                                type="button"
                                className={`dns-provider-tab${form.webhook.body === preset.body ? ' on' : ''}`}
                                onClick={() =>
                                  patch((draft) => {
                                    draft.webhook.method = 'POST'
                                    draft.webhook.body = preset.body
                                  })
                                }
                              >
                                {preset.label}
                              </button>
                            ))}
                          </div>
                          <div className="hint">
                            钉钉/飞书自定义机器人如开启「关键词安全校验」，可将关键词设为 <code>CDT</code>。
                          </div>
                        </div>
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
                              placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/..."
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
                      </>
                    )}
                    {channelModal === 'bark' && (
                      <>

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
                      </>
                    )}
                    {error && (
                      <div className="auth-error" style={{ marginTop: 10 }}>
                        {error}
                      </div>
                    )}
                  </Modal>
                )}
              </>
            )}

            {tab === 'security' && (
              <>
                <div className="section-head">
                  <h2>
                    <KeyRound size={14} /> 账号
                  </h2>
                  <span className="section-sub">登录面板用的账号与密码</span>
                </div>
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
                    <label htmlFor="newpw">新登录密码</label>
                    <input
                      id="newpw"
                      className="input"
                      type="password"
                      value={newPassword}
                      onChange={(event) => setNewPassword(event.target.value)}
                      placeholder="留空表示不修改，至少 8 个字符"
                      autoComplete="new-password"
                    />
                  </div>
                </div>
                {(newUsername.trim() !== (settings.admin_username ?? '') || newPassword !== '') && (
                  <div className="field" style={{ marginTop: 10 }}>
                    <label htmlFor="curpw">当前登录密码（安全校验）</label>
                    <input
                      id="curpw"
                      className="input"
                      type="password"
                      value={currentPassword}
                      onChange={(event) => setCurrentPassword(event.target.value)}
                      placeholder="修改用户名或密码时需输入当前登录密码"
                      autoComplete="current-password"
                    />
                  </div>
                )}
                <div className="hint account-hint">
                  改用户名或密码需验证当前登录密码；保存后其它已登录的浏览器会立即退出。
                </div>
              </>
            )}

            {(tab === 'security' || tab === 'backup') && (
              <SecurityBackupPanel
                section={tab}
                settings={settings}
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

            {!channelModal && testResult && (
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

            {!channelModal && error && (
              <div className="auth-error">
                <TriangleAlert size={14} />
                {error}
              </div>
            )}
          </div>

          {tab !== 'about' && tab !== 'backup' && tab !== 'notify' && (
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
