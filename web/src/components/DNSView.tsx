import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import {
  ArrowRight,
  Check,
  ChevronDown,
  Globe2,
  GripVertical,
  KeyRound,
  LoaderCircle,
  Plus,
  RefreshCw,
  Send,
  Trash2,
} from 'lucide-react'
import type {
  BalanceGroup,
  DnsProviderConfig,
  DnsProviderId,
  DnsRecord,
  DnsState,
  Keepalive,
  Managed,
  Server,
  ShiftGroup,
} from '../types'
import {
  DNS_PROVIDERS,
  dnsProviderLabel,
  dnsProviderTitle,
  isDnsProvider,
} from '../dnsProviders'
import { timeAgo } from '../time'
import { ownerIcon, type OwnerKind } from '../owners'
import { useMask } from '../privacy'
import { Badge, Empty, Modal, OwnerIcon, Segmented, Switch, type Tone } from './ui'

type ProviderTestResult = { ok: boolean; status?: string; detail?: string }
type ProviderFields = Record<string, string | boolean>

type Props = {
  dns: DnsState
  /** 各家服务商配置（来自 /api/v1/settings 的 ddns.providers） */
  providers?: Partial<Record<DnsProviderId, DnsProviderConfig>>
  servers: Server[]
  keepalives: Keepalive[]
  groups: ShiftGroup[]
  balances: BalanceGroup[]
  /** 全量归属表：DNS 卡里那颗图标要跟实例管理说同一件事（闲散的显示手掌） */
  owners: Map<number, Managed>
  busy: string | null
  syncingAll: boolean
  onBind: (record: string, kind: string, id: number) => void
  onSync: (record: string) => void
  onSyncAll: () => void
  onAddRecord: (name: string, provider?: string) => Promise<boolean>
  onRemoveRecord: (record: string) => void
  onReorder: (ordered: string[]) => void
  onSetProvider: (record: string, provider: string) => Promise<boolean>
  onToggleEnabled: (enabled: boolean) => Promise<void>
  onSaveProvider: (provider: string, fields: Record<string, unknown>) => Promise<boolean>
  onTestProvider: (provider: string, fields: Record<string, unknown>) => Promise<ProviderTestResult>
}

const STATE_META: Record<DnsRecord['state'], { tone: Tone; text: string }> = {
  unbound: { tone: 'gray', text: '未绑定' },
  idle: { tone: 'amber', text: '目标未运行' },
  pending: { tone: 'blue', text: '待同步' },
  synced: { tone: 'green', text: '已同步' },
  error: { tone: 'red', text: '同步失败' },
}

const DEFAULT_WEBHOOK_BODY = '{"domain":"{domain}","ip":"{ip}","old_ip":"{old_ip}","ttl":{ttl}}'

/** select 的值编码成 kind:id，空值表示解绑 */
function encode(record: DnsRecord): string {
  if (!record.target) return ''
  return `${record.target.kind}:${record.target.id}`
}

function decode(value: string): { kind: string; id: number } {
  if (!value) return { kind: '', id: 0 }
  const [kind, id] = value.split(':')
  return { kind, id: Number(id) }
}

/** 上次同步时间：文案「还没有同步过」是本页特有的，时间基准仍走后端时钟 */
function lastSyncText(ts: number): string {
  if (!ts) return '还没有同步过'
  return timeAgo(ts)
}

/** 某家服务商弹窗里的初始表单：敏感字段一律留空（留空 = 不修改已保存的值） */
function makeProviderFields(provider: DnsProviderId, cfg?: DnsProviderConfig): ProviderFields {
  if (provider === 'cloudflare') {
    return {
      auth_mode: cfg?.auth_mode || 'token',
      token: '',
      email: cfg?.email || '',
      key: '',
      zone_id: cfg?.zone_id || '',
      ttl: cfg?.ttl || '60',
      proxied: Boolean(cfg?.proxied),
    }
  }
  if (provider === 'aliyun') {
    return {
      access_key_id: cfg?.access_key_id || '',
      access_key_secret: '',
      ttl: cfg?.ttl || '600',
    }
  }
  if (provider === 'dnspod') {
    return {
      secret_id: cfg?.secret_id || '',
      secret_key: '',
      ttl: cfg?.ttl || '600',
    }
  }
  return {
    url: cfg?.url || '',
    method: cfg?.method || 'POST',
    headers: '',
    body: cfg?.body || DEFAULT_WEBHOOK_BODY,
    ttl: cfg?.ttl || '600',
  }
}

/* ------------------------------------------------------------ 绑定下拉 */

type BindItem = { value: string; label: string }
type BindSection = { label: string; kind?: OwnerKind; items: BindItem[] }

const UNBOUND: BindItem = { value: '', label: '不绑定（这条记录不会被动）' }

/**
 * 「绑定目标」下拉。
 *
 * 为什么不用原生 <select>：分组标题要带语义色小图标（闲散灰手掌 / 保活紫心脉 /
 * 换班绿循环 / 均衡蓝天平），而 <option> 里只能放纯文本，连颜色都只在大体上
 * 生效、各家浏览器还不一致。于是自绘一个：收起状态长得和原来的 .select 一模一样，
 * 点开才多出图标和一列分组标题。
 *
 * 交互按原生下拉的习惯做：点空白处收起、Esc 收起、再点一次触发器也收起；
 * 选项是 button，键盘 Tab / Enter 都能走完。
 */
function BindPicker({
  id,
  value,
  sections,
  disabled,
  iconFor,
  tip,
  onPick,
}: {
  id: string
  value: string
  sections: BindSection[]
  disabled: boolean
  iconFor?: (value: string) => OwnerKind | undefined
  /** 悬停触发按钮时的提示，例如「当班实例：香港-备用」 */
  tip?: string
  onPick: (value: string) => void
}) {
  const [open, setOpen] = useState(false)
  // 朝上还是朝下：卡片贴着视口底部时菜单必须往上翻，否则最后几项永远在屏外
  const [flip, setFlip] = useState(false)
  const boxRef = useRef<HTMLDivElement>(null)
  const menuRef = useRef<HTMLDivElement>(null)
  const activeRef = useRef<HTMLButtonElement>(null)

  useEffect(() => {
    if (!open) return
    function onPointerDown(event: PointerEvent) {
      if (!boxRef.current?.contains(event.target as Node)) setOpen(false)
    }
    function onKeyDown(event: KeyboardEvent) {
      if (event.key === 'Escape') setOpen(false)
    }
    document.addEventListener('pointerdown', onPointerDown)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('pointerdown', onPointerDown)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [open])

  /**
   * 打开时一次定好三件事，用 useLayoutEffect 是为了在绘制前完成，避免看见跳动：
   *
   * 1. 朝下还是朝上——手机上最后一张卡的菜单有 264px，视口底部根本放不下，
   *    以前会伸到屏外，底部那几项（均衡组）既点不到也滚不出来；
   * 2. 菜单最高多少——按「实际可用空间」和「内容高度」取小，两个方向都不溢出；
   * 3. 把当前选中项滚到可视区中间——分组一多，选中项常在首屏之外。
   */
  useLayoutEffect(() => {
    if (!open) return
    const box = boxRef.current
    const menu = menuRef.current
    if (!box || !menu) return
    const rect = box.getBoundingClientRect()
    const gap = 8
    const navBottom = document.querySelector('.ab-nav-wrap')?.getBoundingClientRect().bottom ?? 0
    const tabRect = document.querySelector('.ab-tabbar')?.getBoundingClientRect()
    const bottomLimit = tabRect && tabRect.height > 0 ? tabRect.top : window.innerHeight
    const below = bottomLimit - rect.bottom - gap
    const above = rect.top - navBottom - gap
    // 上限跟 CSS 对齐：手机 264、桌面 400（见 styles.css 的 .bind-menu）
    const cap = window.innerWidth <= 700 ? 264 : 400
    const need = Math.min(menu.scrollHeight, cap)
    const up = below < need && above > below
    setFlip(up)
    menu.style.maxHeight = `${Math.round(Math.max(120, Math.min(need, up ? above : below)))}px`
    const active = activeRef.current
    if (active) {
      menu.scrollTop = Math.max(0, active.offsetTop - menu.clientHeight / 2 + active.offsetHeight / 2)
    }
  }, [open])

  const current =
    sections.flatMap((section) => section.items).find((item) => item.value === value) ?? null

  // 触发按钮按统一口径展示：组带前缀「换班组「X」/ 均衡组「X」」，单机只写实例名
  let currentText = '不绑定'
  if (value && current) {
    const kind = decode(value).kind
    if (kind === 'group') currentText = `换班组「${current.label}」`
    else if (kind === 'balance') currentText = `均衡组「${current.label}」`
    else currentText = current.label
  }
  const currentIcon = value ? iconFor?.(value) : undefined

  function pick(next: string) {
    setOpen(false)
    if (next !== value) onPick(next)
  }

  return (
    <div className={`bind-picker${open ? ' is-open' : ''}${flip ? ' is-flip' : ''}`} ref={boxRef}>
      <button
        type="button"
        id={id}
        className="select bind-trigger"
        disabled={disabled}
        title={tip}
        aria-haspopup="listbox"
        aria-expanded={open}
        onClick={() => setOpen((prev) => !prev)}
      >
        {currentIcon && <OwnerIcon kind={currentIcon} size={12} />}
        <span className="bind-trigger-text">{currentText}</span>
        <ChevronDown size={14} className="bind-caret" aria-hidden />
      </button>
      {open && (
        <div
          className="bind-menu"
          role="listbox"
          aria-labelledby={id}
          ref={menuRef}
          /* 菜单在 draggable 的卡片里：不拦住的话，按住菜单上下拖会变成拖整张卡。
             preventDefault 掐掉这次拖拽，stopPropagation 挡住卡片那层 onDragStart ——
             否则卡片照样进入「正在排序」状态，而拖拽已被取消、dragend 不会来，
             这张卡会一直挂着 dragging 的高亮。 */
          onDragStart={(event) => {
            event.preventDefault()
            event.stopPropagation()
          }}
        >
          <button
            type="button"
            role="option"
            aria-selected={value === ''}
            ref={value === '' ? activeRef : null}
            className={`bind-option${value === '' ? ' is-active' : ''}`}
            onClick={() => pick('')}
          >
            <span className="bind-option-text">{UNBOUND.label}</span>
            {value === '' && <Check size={13} aria-hidden />}
          </button>
          {sections.map((section) => (
            <div className="bind-section" key={section.label} role="group" aria-label={section.label}>
              <div className="bind-section-label">
                {section.kind && <OwnerIcon kind={section.kind} size={12} />}
                {section.label}
              </div>
              {section.items.map((item) => (
                <button
                  type="button"
                  role="option"
                  aria-selected={item.value === value}
                  key={`${section.label}-${item.value}`}
                  ref={item.value === value ? activeRef : null}
                  className={`bind-option${item.value === value ? ' is-active' : ''}`}
                  onClick={() => pick(item.value)}
                >
                  <span className="bind-option-text">{item.label}</span>
                  {item.value === value && <Check size={13} aria-hidden />}
                </button>
              ))}
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

/* ------------------------------------------------------------ 服务商下拉 */

/**
 * 第 2 列的紧凑服务商下拉：已配置的带绿点，未配置的灰字标「去配置…」。
 * 未配置项点了也不报错 —— 由父组件弹配置弹窗，保存后自动把这条记录切过去。
 */
function ProviderPicker({
  id,
  value,
  configured,
  disabled,
  onPick,
}: {
  id: string
  value: string
  configured: Set<string>
  disabled: boolean
  onPick: (provider: string) => void
}) {
  const [open, setOpen] = useState(false)
  const [flip, setFlip] = useState(false)
  const boxRef = useRef<HTMLDivElement>(null)
  const menuRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!open) return
    function onPointerDown(event: PointerEvent) {
      if (!boxRef.current?.contains(event.target as Node)) setOpen(false)
    }
    function onKeyDown(event: KeyboardEvent) {
      if (event.key === 'Escape') setOpen(false)
    }
    document.addEventListener('pointerdown', onPointerDown)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('pointerdown', onPointerDown)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [open])

  // 视图底部放不下就向上翻，避免最后几行的菜单伸到屏外
  useLayoutEffect(() => {
    if (!open) return
    const box = boxRef.current
    const menu = menuRef.current
    if (!box || !menu) return
    const rect = box.getBoundingClientRect()
    const need = Math.min(menu.scrollHeight, 220)
    const below = window.innerHeight - rect.bottom - 8
    const above = rect.top - 8
    setFlip(below < need && above > below)
  }, [open])

  const isCfg = configured.has(value)

  function pick(next: string) {
    setOpen(false)
    if (next !== value) onPick(next)
  }

  return (
    <div
      className={`provider-picker${open ? ' is-open' : ''}${flip ? ' is-flip' : ''}`}
      ref={boxRef}
      /* 下拉区域不参与整行拖拽，否则按住胶囊一拖就变成排序 */
      onDragStart={(event) => {
        event.preventDefault()
        event.stopPropagation()
      }}
    >
      <button
        type="button"
        id={id}
        className="select provider-trigger"
        disabled={disabled}
        aria-haspopup="listbox"
        aria-expanded={open}
        onClick={() => setOpen((prev) => !prev)}
      >
        <span className="provider-trigger-text">
          <span className="provider-trigger-label">{dnsProviderLabel(value)}</span>
          {!isCfg && <span className="provider-trigger-hint">去配置…</span>}
        </span>
        <ChevronDown size={12} className="bind-caret" aria-hidden />
      </button>
      {open && (
        <div
          className="provider-menu"
          role="listbox"
          aria-labelledby={id}
          ref={menuRef}
          onDragStart={(event) => {
            event.preventDefault()
            event.stopPropagation()
          }}
        >
          {DNS_PROVIDERS.map((provider) => {
            const configuredItem = configured.has(provider)
            const active = provider === value
            return (
              <button
                type="button"
                role="option"
                aria-selected={active}
                key={provider}
                className={`bind-option provider-option${active ? ' is-active' : ''}${
                  configuredItem ? '' : ' is-unconfigured'
                }`}
                onClick={() => pick(provider)}
              >
                <span className="provider-option-main">
                  <i className={`provider-dot${configuredItem ? ' on' : ''}`} aria-hidden />
                  {dnsProviderLabel(provider)}
                </span>
                {configuredItem ? (
                  active ? (
                    <Check size={13} aria-hidden />
                  ) : null
                ) : (
                  <span className="provider-option-hint">去配置…</span>
                )}
              </button>
            )
          })}
        </div>
      )}
    </div>
  )
}

/* ------------------------------------------------------------ 主组件 */

export default function DNSView({
  dns,
  providers,
  servers,
  keepalives,
  groups,
  balances,
  owners,
  busy,
  syncingAll,
  onBind,
  onSync,
  onSyncAll,
  onAddRecord,
  onRemoveRecord,
  onReorder,
  onSetProvider,
  onToggleEnabled,
  onSaveProvider,
  onTestProvider,
}: Props) {
  const [adding, setAdding] = useState(false)
  const mask = useMask()
  const [draft, setDraft] = useState('')
  const [addProvider, setAddProvider] = useState<string>('cloudflare')
  const [saving, setSaving] = useState(false)
  // 拖拽排序：记录当前被拖的记录名与悬停目标，用于视觉反馈与松手换位
  const [dragRecord, setDragRecord] = useState<string | null>(null)
  const [overRecord, setOverRecord] = useState<string | null>(null)
  // 服务商密钥配置弹窗
  const [modal, setModal] = useState<{
    provider: DnsProviderId
    afterSave?: { provider: DnsProviderId; run: () => void | Promise<void> }
  } | null>(null)
  const [fieldDrafts, setFieldDrafts] = useState<Record<string, ProviderFields>>({})
  const [testResult, setTestResult] = useState('')
  const [providerTesting, setProviderTesting] = useState(false)
  const [providerSaving, setProviderSaving] = useState(false)

  const configuredSet = new Set<string>(dns.configured_providers ?? [])
  for (const provider of DNS_PROVIDERS) {
    if (providers?.[provider]?.configured) configuredSet.add(provider)
  }
  const configuredOrder = DNS_PROVIDERS.filter((provider) => configuredSet.has(provider))
  const isConfigured = (provider: string) => configuredSet.has(provider)

  function fieldsOf(provider: DnsProviderId): ProviderFields {
    return fieldDrafts[provider] ?? makeProviderFields(provider, providers?.[provider])
  }

  function setField(key: string, value: string | boolean) {
    if (!modal) return
    const provider = modal.provider
    setFieldDrafts((prev) => ({
      ...prev,
      [provider]: {
        ...(prev[provider] ?? makeProviderFields(provider, providers?.[provider])),
        [key]: value,
      },
    }))
  }

  function openProviderModal(
    provider?: DnsProviderId,
    afterSave?: { provider: DnsProviderId; run: () => void | Promise<void> },
  ) {
    const target =
      provider ?? DNS_PROVIDERS.find((item) => !configuredSet.has(item)) ?? 'cloudflare'
    setFieldDrafts({ [target]: makeProviderFields(target, providers?.[target]) })
    setTestResult('')
    setModal({ provider: target, afterSave })
  }

  function switchProviderTab(provider: DnsProviderId) {
    if (!modal || modal.provider === provider) return
    setModal({ ...modal, provider })
    setTestResult('')
    setFieldDrafts((prev) =>
      prev[provider]
        ? prev
        : { ...prev, [provider]: makeProviderFields(provider, providers?.[provider]) },
    )
  }

  function draftHasCreds(provider: DnsProviderId, fields: ProviderFields): boolean {
    const saved = providers?.[provider]
    if (provider === 'cloudflare') {
      const mode = String(fields.auth_mode || saved?.auth_mode || 'token').toLowerCase()
      if (mode === 'global_key') {
        const email = String(fields.email ?? '').trim()
        const key = String(fields.key ?? '').trim() || (saved?.key_configured ? 'saved' : '')
        return Boolean(email && key)
      }
      return Boolean(String(fields.token ?? '').trim() || saved?.token_configured)
    }
    if (provider === 'aliyun') {
      const ak = String(fields.access_key_id ?? '').trim()
      const sk = String(fields.access_key_secret ?? '').trim() || (saved?.secret_configured ? 'saved' : '')
      return Boolean(ak && sk)
    }
    if (provider === 'dnspod') {
      const sid = String(fields.secret_id ?? '').trim()
      const sk = String(fields.secret_key ?? '').trim() || (saved?.secret_key_configured ? 'saved' : '')
      return Boolean(sid && sk)
    }
    if (provider === 'webhook') {
      return Boolean(String(fields.url ?? '').trim())
    }
    return false
  }

  async function saveProvider() {
    if (!modal || providerSaving) return
    const provider = modal.provider
    const fields = fieldsOf(provider)
    setProviderSaving(true)
    const ok = await onSaveProvider(provider, fields)
    setProviderSaving(false)
    if (!ok) return
    const after = modal.afterSave
    setModal(null)
    if (after && after.provider === provider && draftHasCreds(provider, fields)) {
      await after.run()
    }
  }

  async function testProvider() {
    if (!modal || providerTesting) return
    const provider = modal.provider
    setProviderTesting(true)
    setTestResult('')
    try {
      const result = await onTestProvider(provider, fieldsOf(provider))
      const status = result.status || ''
      const detail = result.detail && result.detail !== status ? `：${result.detail}` : ''
      setTestResult(
        status
          ? `${status}${detail}`
          : `${result.ok ? '✅' : '❌'} ${result.detail || '测试完成'}`,
      )
    } catch (error) {
      setTestResult(`❌ ${error instanceof Error ? error.message : '测试失败'}`)
    } finally {
      setProviderTesting(false)
    }
  }

  function handlePickProvider(record: string, provider: string) {
    if (!isDnsProvider(provider)) return
    if (isConfigured(provider)) {
      void onSetProvider(record, provider)
      return
    }
    // 防呆：选了未配置的服务商不报错，先弹密钥配置弹窗，保存成功后自动把该记录切过去
    openProviderModal(provider, {
      provider,
      run: async () => {
        await onSetProvider(record, provider)
      },
    })
  }

  function toggleAdd() {
    if (!adding) {
      setAddProvider(DNS_PROVIDERS.find((item) => isConfigured(item)) ?? 'cloudflare')
    }
    setAdding((value) => !value)
  }

  function handleDrop(target: string) {
    if (!dragRecord || dragRecord === target) {
      setDragRecord(null)
      setOverRecord(null)
      return
    }
    const next = dns.records.map((item) => item.record)
    const from = next.indexOf(dragRecord)
    const to = next.indexOf(target)
    if (from < 0 || to < 0) {
      setDragRecord(null)
      setOverRecord(null)
      return
    }
    const [moved] = next.splice(from, 1)
    // splice(from, 1) 后，插入到索引 to 即准确落到原目标所在位置（拖到末尾也能落到最后）
    next.splice(to, 0, moved)
    setDragRecord(null)
    setOverRecord(null)
    onReorder(next)
  }

  const keepaliveIds = new Set(keepalives.map((item) => item.server_id))
  // 第一项是「所有实例」全量清单，下面几个大项只是同一批机器的不同视角（快捷入口）：
  // 换班组 / 均衡组会接管机器，所以这些机器不再重复出现在「单机保活」里。
  const groupedIds = new Set([
    ...groups.flatMap((group) => group.members.map((member) => member.server_id)),
    ...balances.flatMap((group) => group.members.map((member) => member.server_id)),
  ])
  const keepaliveServers = servers.filter(
    (server) => keepaliveIds.has(server.id) && !groupedIds.has(server.id),
  )
  // 闲散手动：没被任何流程接管的机器。这里查 owners（后端全量口径，含已停用的组），
  // 不看 server.managed —— 后端 managed_map 只标启用中的组员，停用的组员会被漏成闲散。
  const idleServers = servers.filter((server) => !owners.has(server.id))

  // 下拉分组：所有实例 → 闲散手动 → 单机保活 → 换班组 → 均衡组。
  // 后四项是同一批机器的不同视角（快捷入口），有内容才出现，空的整组不占位。
  // 四个归属组的标题都带语义色图标，和实例管理、DNS 卡片下方那行是同一套映射。
  const bindSections: BindSection[] = []
  if (servers.length > 0) {
    bindSections.push({
      label: '所有实例',
      items: servers.map((server) => ({ value: `server:${server.id}`, label: server.label })),
    })
  }
  if (idleServers.length > 0) {
    bindSections.push({
      label: '闲散手动',
      kind: 'free',
      items: idleServers.map((server) => ({ value: `server:${server.id}`, label: server.label })),
    })
  }
  if (keepaliveServers.length > 0) {
    bindSections.push({
      label: '单机保活',
      kind: 'keepalive',
      items: keepaliveServers.map((server) => ({ value: `server:${server.id}`, label: server.label })),
    })
  }
  if (groups.length > 0) {
    bindSections.push({
      label: '换班组',
      kind: 'shift',
      items: groups.map((group) => ({ value: `group:${group.id}`, label: group.name })),
    })
  }
  if (balances.length > 0) {
    bindSections.push({
      label: '均衡组',
      kind: 'balance',
      items: balances.map((group) => ({ value: `balance:${group.id}`, label: group.name })),
    })
  }

  // 第 4 列下拉左侧的归属图标：单机按真实归属（保活紫心 / 闲散手掌），组按组类型
  function bindIcon(value: string): OwnerKind | undefined {
    if (!value) return undefined
    const { kind, id } = decode(value)
    if (kind === 'group') return 'shift'
    if (kind === 'balance') return 'balance'
    return ownerIcon(owners.get(id))
  }

  async function submit() {
    const name = draft.trim()
    if (!name) return
    setSaving(true)
    const ok = await onAddRecord(name, addProvider)
    setSaving(false)
    if (ok) {
      setDraft('')
      setAdding(false)
    }
  }

  const modalFields = modal ? fieldsOf(modal.provider) : null

  return (
    <>
      <div className="page-head">
        <div>
          <h1>DDNS</h1>
          <p>
            支持 Cloudflare、阿里云 DNS、DNSPod 与自定义 Webhook，一条记录绑定实例、换班组或均衡组，换 IP、换班或均衡切换后公网 IP 变动自动无感同步。
          </p>
        </div>
        <div className="page-actions">
          <button
            className="btn"
            onClick={onSyncAll}
            disabled={!dns.enabled || syncingAll || dns.records.length === 0}
          >
            {syncingAll ? <LoaderCircle size={14} className="spin" /> : <RefreshCw size={14} />}
            全部同步
          </button>
          <button className="btn primary" onClick={toggleAdd}>
            <Plus size={14} /> 添加记录名
          </button>
        </div>
      </div>

      <div className="card dns-provider-bar">
        <div className="dns-provider-bar-main">
          <div className="dns-provider-master">
            <button
              type="button"
              role="switch"
              aria-checked={dns.enabled}
              aria-label="DDNS 自动同步"
              className={`switch${dns.enabled ? ' on' : ''}`}
              onClick={() => void onToggleEnabled(!dns.enabled)}
            />
            <span className="dns-provider-master-label">DDNS 自动同步</span>
          </div>
          {!dns.enabled && (
            <span className="dns-provider-warn">总开关已关闭，解析不会自动更新</span>
          )}
        </div>
        <div className="dns-provider-bar-right">
          <div className="dns-provider-chips">
            {configuredOrder.length > 0 ? (
              configuredOrder.map((provider) => (
                <span className="dns-provider-chip" key={provider}>
                  <i className="provider-dot on" aria-hidden />
                  {dnsProviderLabel(provider)}
                </span>
              ))
            ) : (
              <span className="dns-provider-empty">
                还没有配置服务商密钥，首次保存会自动开启总开关
              </span>
            )}
          </div>
          <button
            type="button"
            className="btn primary"
            onClick={() => openProviderModal()}
          >
            <KeyRound size={14} /> 服务商密钥配置
          </button>
        </div>
      </div>

      {adding && (
        <div className="card card-pad dns-add">
          <div className="field" style={{ flex: 1 }}>
            <label htmlFor="newRecord">新记录名</label>
            <input
              id="newRecord"
              className="input"
              value={draft}
              autoFocus
              onChange={(event) => setDraft(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === 'Enter') void submit()
                if (event.key === 'Escape') setAdding(false)
              }}
              placeholder="cdt-b.example.com"
            />
            <div className="hint">
              域名需已托管在对应服务商；云端没有这条 A 记录时，首次同步会自动创建，根域按记录名自动识别。
            </div>
          </div>
          <div className="field dns-add-provider">
            <label htmlFor="newRecordProvider">服务商</label>
            <select
              id="newRecordProvider"
              className="select"
              value={addProvider}
              onChange={(event) => setAddProvider(event.target.value)}
            >
              {DNS_PROVIDERS.map((provider) => (
                <option key={provider} value={provider}>
                  {dnsProviderLabel(provider)}
                  {isConfigured(provider) ? '' : '（未配置）'}
                </option>
              ))}
            </select>
          </div>
          <div className="dns-add-actions">
            <button className="btn" onClick={() => setAdding(false)} disabled={saving}>
              取消
            </button>
            <button
              className="btn primary"
              onClick={() => void submit()}
              disabled={saving || !draft.trim()}
            >
              {saving ? <LoaderCircle size={13} className="spin" /> : null} 添加
            </button>
          </div>
        </div>
      )}

      {dns.records.length === 0 ? (
        <div className="card">
          <Empty icon={<Globe2 size={20} />} title="还没有域名记录">
            先添加一条记录名，再把它绑到某台机器或某个换班组上。点右上角「服务商密钥配置」填好任意一家 DNS
            服务商的密钥，首次同步时会自动在云端创建 A 记录。
          </Empty>
        </div>
      ) : (
        <div className="dns-list dns-table-list">
          <div className="dns-list-head" aria-hidden="true">
            <span>域名</span>
            <span>服务商</span>
            <span>状态</span>
            <span>绑定目标</span>
            <span>解析 IP</span>
            <span>最近同步</span>
            <span style={{ textAlign: 'right' }}>操作</span>
          </div>
          {dns.records.map((record) => {
            const meta = STATE_META[record.state]
            const working = busy === record.record
            const target = record.target
            // 只有目标此刻真在跑才铺渐变：绑在已停机实例/组上的记录保持素卡，
            // 否则绿底配着「目标未运行」的黄标，两种信号打架。
            const live = Boolean(target?.running)
            const provider = record.provider || dns.provider || 'cloudflare'
            // 不再单独占一列：悬停在「绑定目标」胶囊上时显示当班实例
            const dutyName = target
              ? target.kind === 'server'
                ? target.label
                : target.duty || ''
              : ''
            const bindTip = target
              ? dutyName
                ? `当班实例：${dutyName}`
                : '暂无当班实例'
              : '未绑定'
            return (
              <div
                className={`card dns-row${live ? ' is-live' : ''}${
                  !target ? ' is-unbound' : ''
                }${
                  dragRecord === record.record ? ' dragging' : ''
                }${overRecord === record.record ? ' drag-over' : ''}`}
                key={record.record}
                draggable
                onDragStart={(event) => {
                  setDragRecord(record.record)
                  event.dataTransfer.effectAllowed = 'move'
                  // Firefox 需要设置 data 才会真正启动拖拽
                  event.dataTransfer.setData('text/plain', record.record)
                }}
                onDragOver={(event) => {
                  event.preventDefault()
                  event.dataTransfer.dropEffect = 'move'
                  if (overRecord !== record.record) setOverRecord(record.record)
                }}
                onDragLeave={() => {
                  if (overRecord === record.record) setOverRecord(null)
                }}
                onDrop={(event) => {
                  event.preventDefault()
                  handleDrop(record.record)
                }}
                onDragEnd={() => {
                  setDragRecord(null)
                  setOverRecord(null)
                }}
              >
                <div className="dns-col-domain">
                  <GripVertical size={13} className="drag-handle" aria-hidden />
                  <Globe2
                    size={15}
                    style={{ color: target ? 'var(--accent)' : 'var(--text-muted)', flex: 'none' }}
                  />
                  <code className="dns-name" title={mask.domain(record.record)}>
                    {mask.domain(record.record)}
                  </code>
                  {dns.proxied && provider === 'cloudflare' && <span className="dns-tag">CDN</span>}
                </div>

                <div className="dns-col-provider">
                  <ProviderPicker
                    id={`provider-${record.record}`}
                    value={provider}
                    configured={configuredSet}
                    disabled={working}
                    onPick={(next) => handlePickProvider(record.record, next)}
                  />
                </div>

                <div className="dns-col-status" title={record.last_detail ? mask.text(record.last_detail) : undefined}>
                  <Badge tone={meta.tone} dot pulse={record.state === 'synced' && dns.enabled}>
                    {meta.text}
                  </Badge>
                </div>

                <div className="dns-bind dns-col-bind">
                  <BindPicker
                    id={`bind-${record.record}`}
                    value={encode(record)}
                    sections={bindSections}
                    disabled={working}
                    iconFor={bindIcon}
                    tip={bindTip}
                    onPick={(value) => {
                      const { kind, id } = decode(value)
                      onBind(record.record, kind, id)
                    }}
                  />
                </div>

                <div className="dns-ip">
                  <code>{record.last_ip ? mask.ip(record.last_ip) : '—'}</code>
                  {record.desired_ip && record.desired_ip !== record.last_ip && (
                    <>
                      <ArrowRight size={11} />
                      <code className="want">{mask.ip(record.desired_ip)}</code>
                    </>
                  )}
                </div>

                <div className="dns-time">{lastSyncText(record.last_at)}</div>

                <div className="dns-row-actions">
                  <button
                    className="btn ghost icon sm"
                    title="立即同步这条记录"
                    disabled={!dns.enabled || working || !target}
                    onClick={() => onSync(record.record)}
                  >
                    {working ? <LoaderCircle size={13} className="spin" /> : <RefreshCw size={13} />}
                  </button>
                  <button
                    className="btn ghost icon sm"
                    title="删除记录（同时删除云端解析记录）"
                    disabled={working}
                    onClick={() => onRemoveRecord(record.record)}
                  >
                    <Trash2 size={13} style={{ color: 'var(--red)' }} />
                  </button>
                </div>

                {record.state === 'error' && (record.last_detail || record.last_status) && (
                  <div className="dns-error" title={mask.text(record.last_detail || record.last_status)}>
                    {mask.text(record.last_detail || record.last_status)}
                  </div>
                )}
              </div>
            )
          })}
        </div>
      )}

      {modal && modalFields && (
        <Modal
          title="服务商密钥配置"
          icon={<KeyRound size={15} style={{ color: 'var(--accent)' }} />}
          onClose={() => setModal(null)}
          footer={
            <div className="dns-modal-foot">
              <div className="dns-modal-foot-left">
                <button
                  type="button"
                  className="btn sm"
                  onClick={() => void testProvider()}
                  disabled={providerTesting}
                >
                  {providerTesting ? (
                    <LoaderCircle size={13} className="spin" />
                  ) : (
                    <Send size={13} />
                  )}
                  测试连接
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
                  onClick={() => setModal(null)}
                  disabled={providerSaving}
                >
                  取消
                </button>
                <button
                  type="button"
                  className="btn primary"
                  onClick={() => void saveProvider()}
                  disabled={providerSaving}
                >
                  {providerSaving ? <LoaderCircle size={13} className="spin" /> : null} 保存
                </button>
              </div>
            </div>
          }
        >
          <div className="dns-provider-tabs" role="tablist" aria-label="DNS 服务商">
            {DNS_PROVIDERS.map((provider) => (
              <button
                key={provider}
                type="button"
                role="tab"
                aria-selected={provider === modal.provider}
                className={`dns-provider-tab${provider === modal.provider ? ' on' : ''}`}
                onClick={() => switchProviderTab(provider)}
              >
                <i className={`provider-dot${isConfigured(provider) ? ' on' : ''}`} aria-hidden />
                {dnsProviderLabel(provider)}
              </button>
            ))}
          </div>
          <div className="dns-provider-current">
            当前配置：{dnsProviderTitle(modal.provider)}
            {isConfigured(modal.provider) ? ' · 已配置' : ' · 未配置'}
          </div>

          {modal.provider === 'cloudflare' && (
            <>
              <div className="field">
                <label>认证方式</label>
                <Segmented
                  value={String(modalFields.auth_mode || 'token')}
                  options={[
                    { value: 'token', label: 'API Token' },
                    { value: 'global_key', label: 'Global Key' },
                  ]}
                  onChange={(value) => setField('auth_mode', value)}
                />
                <div className="hint">
                  {modalFields.auth_mode === 'global_key'
                    ? 'Global API Key 权限过大，泄露等于整个 Cloudflare 账号失守，能用 Token 就别用这个。'
                    : '推荐：Cloudflare 后台创建 Token，权限选 Zone:Read + Zone.DNS:Edit，范围限定单个/多个域名；只给 Zone.DNS:Edit 时请手填 Zone ID。'}
                </div>
              </div>

              {modalFields.auth_mode === 'global_key' ? (
                <div className="grid-2">
                  <div className="field">
                    <label htmlFor="prov-cf-email">注册邮箱</label>
                    <input
                      id="prov-cf-email"
                      className="input"
                      value={String(modalFields.email ?? '')}
                      onChange={(event) => setField('email', event.target.value)}
                      placeholder="noreply@example.com"
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="prov-cf-key">Global API Key</label>
                    <input
                      id="prov-cf-key"
                      className="input"
                      type="password"
                      autoComplete="new-password"
                      value={String(modalFields.key ?? '')}
                      onChange={(event) => setField('key', event.target.value)}
                      placeholder={
                        providers?.cloudflare?.key_configured ? '已配置，留空不修改' : ''
                      }
                    />
                  </div>
                </div>
              ) : (
                <div className="field">
                  <label htmlFor="prov-cf-token">API Token</label>
                  <input
                    id="prov-cf-token"
                    className="input"
                    type="password"
                    autoComplete="new-password"
                    value={String(modalFields.token ?? '')}
                    onChange={(event) => setField('token', event.target.value)}
                    placeholder={
                      providers?.cloudflare?.token_configured ? '已配置，留空不修改' : '粘贴 Token'
                    }
                  />
                </div>
              )}

              <div className="field">
                <label htmlFor="prov-cf-zone">Zone ID（可留空，自动识别）</label>
                <input
                  id="prov-cf-zone"
                  className="input"
                  value={String(modalFields.zone_id ?? '')}
                  onChange={(event) => setField('zone_id', event.target.value)}
                  placeholder="留空则自动匹配 Token 可见的域名"
                />
                <div className="hint">
                  域名需已托管在 Cloudflare；自动识别需要 Token 带 Zone:Read 权限，只给 Zone.DNS:Edit 时请手填 Zone ID。
                </div>
              </div>

              <div className="field">
                <label htmlFor="prov-cf-ttl">TTL（秒）</label>
                <input
                  id="prov-cf-ttl"
                  className="input"
                  type="number"
                  min={1}
                  max={86400}
                  value={String(modalFields.ttl ?? '')}
                  onChange={(event) => setField('ttl', event.target.value)}
                />
              </div>

              <Switch
                label="走 Cloudflare 代理（小云朵）"
                hint="开启后源站 IP 不会暴露，但非标端口与部分协议不可用；换班场景通常关闭"
                checked={Boolean(modalFields.proxied)}
                onChange={(value) => setField('proxied', value)}
              />
            </>
          )}

          {modal.provider === 'aliyun' && (
            <>
              <div className="field">
                <label htmlFor="prov-ali-id">AccessKey ID</label>
                <input
                  id="prov-ali-id"
                  className="input"
                  autoComplete="off"
                  value={String(modalFields.access_key_id ?? '')}
                  onChange={(event) => setField('access_key_id', event.target.value)}
                  placeholder="LTAI…"
                />
              </div>
              <div className="field">
                <label htmlFor="prov-ali-secret">AccessKey Secret</label>
                <input
                  id="prov-ali-secret"
                  className="input"
                  type="password"
                  autoComplete="new-password"
                  value={String(modalFields.access_key_secret ?? '')}
                  onChange={(event) => setField('access_key_secret', event.target.value)}
                  placeholder={
                    providers?.aliyun?.secret_configured
                      ? '已配置，留空不修改'
                      : '粘贴 AccessKey Secret'
                  }
                />
              </div>
              <div className="field">
                <label htmlFor="prov-ali-ttl">TTL（秒）</label>
                <input
                  id="prov-ali-ttl"
                  className="input"
                  type="number"
                  min={1}
                  max={86400}
                  value={String(modalFields.ttl ?? '')}
                  onChange={(event) => setField('ttl', event.target.value)}
                />
                <div className="hint">
                  RAM 用户需授予 AliDNS 权限（如 AliyunDNSFullAccess）；云端没有 A 记录时首次同步会自动创建。
                </div>
              </div>
            </>
          )}

          {modal.provider === 'dnspod' && (
            <>
              <div className="field">
                <label htmlFor="prov-dp-id">SecretId</label>
                <input
                  id="prov-dp-id"
                  className="input"
                  autoComplete="off"
                  value={String(modalFields.secret_id ?? '')}
                  onChange={(event) => setField('secret_id', event.target.value)}
                  placeholder="AKID…"
                />
              </div>
              <div className="field">
                <label htmlFor="prov-dp-key">SecretKey</label>
                <input
                  id="prov-dp-key"
                  className="input"
                  type="password"
                  autoComplete="new-password"
                  value={String(modalFields.secret_key ?? '')}
                  onChange={(event) => setField('secret_key', event.target.value)}
                  placeholder={
                    providers?.dnspod?.secret_key_configured
                      ? '已配置，留空不修改'
                      : '粘贴 SecretKey'
                  }
                />
              </div>
              <div className="field">
                <label htmlFor="prov-dp-ttl">TTL（秒）</label>
                <input
                  id="prov-dp-ttl"
                  className="input"
                  type="number"
                  min={1}
                  max={86400}
                  value={String(modalFields.ttl ?? '')}
                  onChange={(event) => setField('ttl', event.target.value)}
                />
                <div className="hint">
                  腾讯云 API 密钥（建议使用仅授权 DNSPod 的子账号）；云端没有 A 记录时首次同步会自动创建。
                </div>
              </div>
            </>
          )}

          {modal.provider === 'webhook' && (
            <>
              <div className="field">
                <label htmlFor="prov-wh-url">请求地址</label>
                <input
                  id="prov-wh-url"
                  className="input"
                  value={String(modalFields.url ?? '')}
                  onChange={(event) => setField('url', event.target.value)}
                  placeholder="https://example.com/ddns"
                />
              </div>
              <div className="field">
                <label>请求方法</label>
                <Segmented
                  value={String(modalFields.method || 'POST')}
                  options={[
                    { value: 'GET', label: 'GET' },
                    { value: 'POST', label: 'POST' },
                    { value: 'PUT', label: 'PUT' },
                  ]}
                  onChange={(value) => setField('method', value)}
                />
              </div>
              <div className="field">
                <label htmlFor="prov-wh-headers">自定义请求头</label>
                <textarea
                  id="prov-wh-headers"
                  className="textarea"
                  rows={2}
                  value={String(modalFields.headers ?? '')}
                  onChange={(event) => setField('headers', event.target.value)}
                  placeholder={
                    providers?.webhook?.headers_configured
                      ? '已配置，留空不修改；一行一个 Key: Value'
                      : '一行一个 Key: Value，或直接写 JSON'
                  }
                />
              </div>
              <div className="field">
                <label htmlFor="prov-wh-body">请求体（POST / PUT）</label>
                <textarea
                  id="prov-wh-body"
                  className="textarea"
                  rows={3}
                  value={String(modalFields.body ?? '')}
                  onChange={(event) => setField('body', event.target.value)}
                  placeholder={DEFAULT_WEBHOOK_BODY}
                />
                <div className="hint">
                  占位符 {'{domain}'}、{'{ip}'}、{'{old_ip}'}、{'{ttl}'}；返回 2xx 视为成功。
                </div>
              </div>
              <div className="field">
                <label htmlFor="prov-wh-ttl">TTL（秒）</label>
                <input
                  id="prov-wh-ttl"
                  className="input"
                  type="number"
                  min={1}
                  max={86400}
                  value={String(modalFields.ttl ?? '')}
                  onChange={(event) => setField('ttl', event.target.value)}
                />
              </div>
            </>
          )}
        </Modal>
      )}
    </>
  )
}
