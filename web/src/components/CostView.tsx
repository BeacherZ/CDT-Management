import { useCallback, useEffect, useRef, useState } from 'react'
import { AlertTriangle, Check, Clock3, LoaderCircle, TriangleAlert, MapPin, RefreshCw, Settings2, ShieldCheck, Wallet } from 'lucide-react'
import { api, post } from '../api'
import type { CostAuditResult, CostItem, CostSnapshot, EventItem } from '../types'
import { useMask } from '../privacy'
import { regionLabel } from '../regions'
import CostAuditModal from './CostAuditModal'
import CostCurveDrawer from './CostCurveDrawer'
import TimeField from './TimeField'
import { Badge, Empty, Modal, Segmented } from './ui'

const CURRENCY_SIGN: Record<string, string> = {
  CNY: '¥',
  USD: '$',
  HKD: 'HK$',
  JPY: 'JP¥',
  EUR: '€',
  GBP: '£',
}

function signOf(currency: string): string {
  return CURRENCY_SIGN[currency] ?? `${currency} `
}

/** 小时费要看到小数点后 5 位：$0.00068 这种数按两位小数会全变成 0.00 */
function rate(value: number | null, currency: string): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—'
  return `${signOf(currency)}${value.toFixed(5)}`
}

function amount(value: number | null | undefined, currency: string, digits = 2): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—'
  return `${signOf(currency)}${value.toFixed(digits)}`
}

function monthDay(ts: number): string {
  if (!ts) return ''
  const d = new Date(ts * 1000)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

function stopHint(item: CostItem): string {
  if (item.stop_mode === 'Stop') return '普通停机 · 照收规格费'
  if (item.stop_degraded) return '节省停机 · 上次实际普通停机'
  return '节省停机 · 只收固定项'
}

function clockText(hours: number | null): string {
  if (hours === null || !Number.isFinite(hours)) return '--:--'
  const total = Math.round(Math.max(0, Math.min(24, hours)) * 60)
  const h = Math.floor(total / 60)
  const m = total % 60
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}`
}

function stopLabel(item: CostItem): string {
  return item.stop_mode === 'Stop' ? '普通停机' : '节省停机'
}

function hostingLabel(item: CostItem): string {
  switch (item.hosting_mode) {
    case 'shift':
      return '换班组排班'
    case 'balance':
      return '均衡组排班'
    case 'keepalive':
      return '单机保活'
    default:
      return '未托管 24h'
  }
}

function ledgerSubLabel(item: CostItem): { text: string; warn?: boolean } {
  if (item.ledger_status === 'prepaid') return { text: '预付不按小时推算' }
  if (item.days_observed <= 0) return { text: '尚未拉取账单' }
  if (item.unbilled_gap_days && item.unbilled_gap_days > 0) {
    return { text: `缺 ${item.unbilled_gap_days} 天待补拉`, warn: true }
  }
  if (item.today_billed) {
    if (item.ledger_cutoff_hours && item.ledger_cutoff_hours > 0) {
      return { text: `今日截至 ${clockText(item.ledger_cutoff_hours)}` }
    }
    return { text: `今日已出 ${(item.today_compute_hours ?? 0).toFixed(1)}h` }
  }
  return { text: '今日待出账' }
}

type RefreshFlow = { event: EventItem | null; pending: boolean; error?: string }

function TargetCell({ item, onSaved }: { item: CostItem; onSaved: (data: CostSnapshot) => void }) {
  const [draft, setDraft] = useState(item.instance_target !== null ? String(item.instance_target) : '')
  const [busy, setBusy] = useState(false)
  const [bad, setBad] = useState(false)

  useEffect(() => {
    setDraft(item.instance_target !== null ? String(item.instance_target) : '')
  }, [item.instance_target])

  const placeholder =
    item.global_target !== null
      ? `跟随全局 ${amount(item.global_target, item.currency)}`
      : '不限制'

  async function commit() {
    if (busy) return
    const raw = draft.trim()
    const current = item.instance_target !== null ? String(item.instance_target) : ''
    if (raw === current) {
      setBad(false)
      return
    }
    if (raw) {
      const num = Number(raw)
      if (!Number.isFinite(num) || num <= 0) {
        setBad(true)
        return
      }
    }
    setBad(false)
    setBusy(true)
    try {
      const data = await post<CostSnapshot>('/api/v1/cost/instance-targets', {
        targets: { [String(item.server_id)]: raw },
      })
      onSaved(data)
    } catch {
      setBad(true)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="cost-cell-target" data-label="目标上限">
      <input
        className={`input mono cost-target-input${bad ? ' is-bad' : ''}`}
        inputMode="decimal"
        placeholder={placeholder}
        value={draft}
        title={
          bad
            ? '目标上限要填大于 0 的数字；留空 = 跟随全局 / 不限制'
            : item.instance_target !== null
              ? `自定义目标上限（优先于全局${item.global_target !== null ? ` ${amount(item.global_target, item.currency)}` : ''}）`
              : item.global_target !== null
                ? `留空 = 跟随全局目标上限 ${amount(item.global_target, item.currency)}（账号级预算）`
                : '留空 = 跟随全局目标上限（未设 = 不限制）'
        }
        aria-invalid={bad}
        disabled={busy}
        onChange={(event) => {
          setDraft(event.target.value)
          if (bad) setBad(false)
        }}
        onBlur={() => void commit()}
        onKeyDown={(event) => {
          if (event.key === 'Enter') (event.target as HTMLInputElement).blur()
          if (event.key === 'Escape') {
            setDraft(item.instance_target !== null ? String(item.instance_target) : '')
            setBad(false)
            ;(event.target as HTMLInputElement).blur()
          }
        }}
      />
    </div>
  )
}

function ItemRow({
  item,
  onSaved,
  onCurve,
}: {
  item: CostItem
  onSaved: (data: CostSnapshot) => void
  onCurve: (serverId: number, label: string) => void
}) {
  const mask = useMask()
  const projected = item.projected_month
  const targetKnown = item.over_target !== null
  const over = item.over_target === true
  const targetState = targetKnown ? (over ? '超上限' : '目标内') : ''
  const days = item.price_days_used || item.days_observed || 0
  const waived =
    item.waiver_threshold !== null &&
    item.projected_payable === 0 &&
    item.projected_month !== null &&
    item.projected_month > 0
  const hostLabel = hostingLabel(item)
  const openLeft = item.remaining_open_hours ?? 0
  const idleLeft = item.remaining_idle_hours ?? 0
  const cutoffClock = clockText(item.ledger_cutoff_hours)
  const isPrepaid = Boolean(item.is_prepaid)
  const isPurePrepaid = isPrepaid && item.ledger_status === 'prepaid'
  const boundaryNote = isPurePrepaid
    ? '包年包月一次性预付，不再按小时推算'
    : item.unbilled_gap_days && item.unbilled_gap_days > 0
      ? `含 ${item.unbilled_gap_days} 天未拉取断档补算`
      : item.today_billed
        ? item.ledger_cutoff_hours && item.ledger_cutoff_hours > 0
          ? `账本截至 ${cutoffClock}`
          : `今日已出 ${(item.today_compute_hours ?? 0).toFixed(1)}h 计算，固定项待出账`
        : '今日账单未出，按全天推算'
  const otherMtd = item.account_other_mtd ?? 0
  const mtdBreak =
    otherMtd >= 0.005 && item.instance_month_to_date != null
      ? `本实例 ${amount(item.instance_month_to_date, item.currency)} + 账号其他 ${amount(otherMtd, item.currency)}，`
      : ''
  const baseMtd = item.analysis_month_to_date ?? item.month_to_date
  const liveMtd = item.month_to_date
  const hasLiveDelta =
    baseMtd !== null &&
    baseMtd !== undefined &&
    liveMtd !== null &&
    liveMtd !== undefined &&
    Math.abs(liveMtd - baseMtd) >= 0.005
  const prepaidMtd = item.prepaid_month_to_date ?? 0
  const hasPrepaidOrder = prepaidMtd > 1e-4
  const paygMtd =
    item.payg_month_to_date ??
    (item.month_to_date !== null ? Math.max(0, item.month_to_date - prepaidMtd) : null)
  const paygProjected =
    item.payg_projected_month ??
    (projected !== null ? Math.max(0, projected - prepaidMtd) : null)
  const remLines =
    item.open_hourly !== null
      ? `+ 剩余正常开机 ${openLeft}h × ${rate(item.open_hourly, item.currency)}\n` +
        `+ 剩余停机 ${idleLeft}h × ${rate(item.idle_hourly, item.currency)}`
      : `+ 剩余 ${(openLeft + idleLeft).toFixed(1)}h × ${rate(item.idle_hourly, item.currency)}`
  const planTitle = isPurePrepaid
    ? `预测本月 ${amount(item.projected_month, item.currency)}（${boundaryNote}）\n` +
      `= 包年预付 ${amount(prepaidMtd, item.currency)} + 额外按量已出 ${amount(paygMtd, item.currency)}` +
      (mtdBreak ? `\n（${mtdBreak.slice(0, -1)}）` : '')
    : `预测本月 ${amount(item.projected_month, item.currency)}${item.projected_floored_by_live ? '（已按当前最新已出兜底）' : ''}\n` +
      `= ${hasLiveDelta ? '上次分析已出' : '本月已出'} ${amount(baseMtd, item.currency)}（${mtdBreak}${hasPrepaidOrder ? `含包年预付 ${amount(prepaidMtd, item.currency)} + 按量已出 ${amount(paygMtd, item.currency)}，` : ''}${boundaryNote}）\n` +
      remLines +
      (hasLiveDelta
        ? `\n当前最新已出 ${amount(liveMtd, item.currency)}（${
            item.projected_floored_by_live
              ? '已超过上次预测，点「重新分析」后重算'
              : '下次定时或点「重新分析」后更新预测'
          }）`
        : '')
  const targetNote =
    item.instance_target !== null ? '自定义' : item.global_target !== null ? '全局' : ''
  const compareValue =
    item.target_source === 'instance'
      ? paygProjected
      : item.target_source === 'global'
        ? item.global_pool_projected
        : null
  const refLine = item.target_line ?? item.waiver_threshold
  const actualCompare =
    item.target_source === 'instance'
      ? paygMtd
      : (item.global_pool_payg_mtd ?? item.account_payg_month_to_date ?? paygMtd)
  const usagePct =
    refLine !== null && refLine > 0 && actualCompare !== null && Number.isFinite(actualCompare)
      ? Math.max(0, Math.min(100, (actualCompare / refLine) * 100))
      : null
  const usageTone =
    refLine !== null && actualCompare !== null && actualCompare > refLine
      ? 'is-bad'
      : usagePct !== null && usagePct >= 85
        ? 'is-warn'
        : 'is-ok'
  const ledgerSub = ledgerSubLabel(item)
  const prepaidCompareHint =
    hasPrepaidOrder || (item.account_prepaid_month_to_date ?? 0) > 1e-4
      ? '（已扣包年预付）'
      : ''
  const targetTitle =
    item.target_line !== null
      ? `\n目标上限 ${amount(item.target_line, item.currency)}${targetNote ? `（${targetNote}）` : ''}${prepaidCompareHint}` +
        (compareValue !== null && targetKnown
          ? `\n${item.target_source === 'global' ? '账号按量合计预测' : '额外按量预测'} ${amount(compareValue, item.currency)}（${over ? '超上限' : '目标内'}）`
          : '')
      : '\n未设目标上限'
  const avgOpen = Math.round((item.avg_daily_hours ?? 0) * 10) / 10
  const openTitle = isPrepaid && item.open_hourly === null
    ? '包年包月预付实例，不按开机小时计费'
    : item.open_hourly !== null
      ? `到月底剩余正常开机 ${openLeft}h（${hostLabel}）\n` +
        `${rate(item.open_hourly, item.currency)}/小时 · 近 ${days} 天开机日账单平均（日均开机 ${avgOpen}h，含固定扣费）` +
        (item.price_fallback ? `\n近 ${days} 天缺少开机样本，已用更早账单估算` : '')
      : '已拉取的账单里还没有开机记录'
  const hasPaygIdle = (item.idle_hourly ?? 0) > 1e-9
  const idleTitle = isPrepaid
    ? hasPaygIdle
      ? `包年包月实例下的按量附加项（如额外按量盘/流量等）：${rate(item.idle_hourly, item.currency)}/小时`
      : '包年包月预付实例，停机不额外按小时计费'
    : item.idle_hourly !== null
      ? `到月底剩余停机 ${idleLeft}h（${hostLabel}）\n` +
        `${rate(item.idle_hourly, item.currency)}/小时 · ` +
        (item.stop_mode === 'Stop'
          ? '普通停机照收规格费'
          : '节省停机只摊每天固定扣费')
      : stopHint(item)
  return (
    <div
      className="cost-line is-clickable"
      title="点击查看费用曲线"
      onClick={(event) => {
        const target = event.target as HTMLElement
        if (target.closest('input, button, a, select, textarea')) return
        onCurve(item.server_id, item.label)
      }}
    >
      <div className="cost-cell-main">
        <strong title={item.label}>{item.label || '未命名'}</strong>
        <div className="cost-meta">
          <code className="cost-instance inst-id" title={mask.id(item.instance_id)}>{mask.id(item.instance_id) || '未填实例 ID'}</code>
        </div>
      </div>
      <div className="cost-cell-site" data-label="站点地域">
        <span className={`site-tag${item.site === 'international' ? ' intl' : ''}`}>
          {item.site === 'international' ? '国际站' : '中国站'}
        </span>
        <span className="cost-region" title={item.region_id}>
          <MapPin size={11} />
          {regionLabel(item.region_id)}
        </span>
      </div>
      <div className="cost-cell-num" data-label="正常开机 / 小时费" title={openTitle}>
        <b className="tabular">{rate(item.open_hourly, item.currency)}</b>
        <em className="tabular">
          {isPrepaid && item.open_hourly === null
            ? '包年预付'
            : item.open_hourly !== null
              ? hostLabel
              : '暂无开机样本'}
        </em>
      </div>
      <div className="cost-cell-num" data-label="停机 / 小时费" title={idleTitle}>
        <b className="tabular">
          {isPrepaid && !hasPaygIdle ? '—' : rate(item.idle_hourly, item.currency)}
        </b>
        <em className={`tabular${item.stop_degraded ? ' cost-warn-text' : ''}`}>
          {isPrepaid
            ? hasPaygIdle
              ? '按量附加项'
              : '包年包月'
            : item.stop_degraded
              ? '节省停机退化!'
              : item.idle_hourly !== null
                ? stopLabel(item)
                : stopHint(item)}
        </em>
      </div>
      <TargetCell item={item} onSaved={onSaved} />
      <div
        className="cost-cell-source"
        data-label="数据"
        title={
          item.last_day
            ? `已拉取 ${item.days_observed} 天账单 · 最近账单日 ${item.last_day} · ${boundaryNote}`
            : isPurePrepaid
              ? boundaryNote
              : undefined
        }
      >
        <Badge tone={isPurePrepaid ? 'green' : ledgerSub.warn ? 'amber' : 'gray'} dot={false}>
          {isPurePrepaid ? '包年包月' : item.days_observed > 0 ? `近 ${days} 天单价` : '暂无数据'}
        </Badge>
        <span className={ledgerSub.warn ? 'cost-warn-text' : undefined}>{ledgerSub.text}</span>
      </div>
      <div className="cost-cell-num cost-cell-proj" data-label="预测本月" title={`${planTitle}${targetTitle}`}>
        <div className="cost-proj-main">
          <b className="tabular">{amount(item.projected_month, item.currency)}</b>
          {targetKnown && (
            <span className={`cost-tag ${over ? 'is-bad' : 'is-ok'}`}>{targetState}</span>
          )}
          {waived && !targetKnown && (
            <span className="cost-tag is-ok" title={`整月消费 ${amount(item.account_projected_month, item.currency)} < ${amount(item.waiver_threshold, item.currency)} 免单线，预计实付 $0.00`}>
              免单 · $0
            </span>
          )}
        </div>
        <div className="cost-proj-foot">
          <em className="tabular">
            已出 {amount(item.month_to_date, item.currency)}
            {waived && targetKnown ? ' · 实付 $0' : ''}
            {(item.account_instance_count ?? 1) > 1 &&
            item.target_source === 'global' &&
            item.global_pool_projected !== null &&
            paygProjected !== null &&
            Math.abs(item.global_pool_projected - paygProjected) >= 0.01
              ? ` · 账号按量 ${amount(item.global_pool_projected, item.currency)}`
              : ''}
          </em>
        </div>
        {usagePct !== null && (
          <div className="cost-budget-bar" aria-hidden="true">
            <span className={usageTone} style={{ width: `${usagePct.toFixed(1)}%` }} />
          </div>
        )}
      </div>
    </div>
  )
}

export default function CostView({ onChanged }: { onChanged?: () => void } = {}) {
  const [snapshot, setSnapshot] = useState<CostSnapshot | null>(null)
  const [loading, setLoading] = useState(true)
  const [flow, setFlow] = useState<RefreshFlow | null>(null)
  const [error, setError] = useState('')
  const logRef = useRef<HTMLDivElement>(null)
  const followRef = useRef(true)
  const [curveItem, setCurveItem] = useState<{ id: number; label: string } | null>(null)
  const [auditOpen, setAuditOpen] = useState(false)
  const [auditCache, setAuditCache] = useState<CostAuditResult | null>(null)
  const [toggleBusy, setToggleBusy] = useState(false)

  // 全局参数设置弹窗
  const [paramOpen, setParamOpen] = useState(false)
  const [paramIntl, setParamIntl] = useState('')
  const [paramCn, setParamCn] = useState('')
  const [paramBalIntl, setParamBalIntl] = useState('')
  const [paramBalCn, setParamBalCn] = useState('')
  const [paramTime, setParamTime] = useState('06:00')
  const [paramDays, setParamDays] = useState('7')
  const [paramSaving, setParamSaving] = useState(false)
  const [paramError, setParamError] = useState('')

  const load = useCallback(async () => {
    try {
      const data = await api<CostSnapshot>('/api/v1/cost')
      setSnapshot(data)
      setError('')
    } catch (err) {
      setError(err instanceof Error ? err.message : '费用数据读取失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
    api<{ audit: CostAuditResult | null }>('/api/v1/cost/audit')
      .then((res) => setAuditCache(res.audit))
      .catch(() => {})
    const timer = window.setInterval(() => void load(), 60_000)
    return () => window.clearInterval(timer)
  }, [load])

  function openParams() {
    const params = snapshot?.params
    setParamIntl(params && params.target_intl !== null ? String(params.target_intl) : '')
    setParamCn(params && params.target_cn !== null ? String(params.target_cn) : '')
    setParamBalIntl(params && params.balance_alert_intl != null ? String(params.balance_alert_intl) : '')
    setParamBalCn(params && params.balance_alert_cn != null ? String(params.balance_alert_cn) : '')
    setParamTime(params?.refresh_time || '06:00')
    setParamDays(String(params?.price_days || 7))
    setParamError('')
    setParamOpen(true)
  }

  async function saveParams() {
    if (paramSaving || !snapshot) return
    const intlRaw = paramIntl.trim()
    const cnRaw = paramCn.trim()
    const balIntlRaw = paramBalIntl.trim()
    const balCnRaw = paramBalCn.trim()
    for (const [val, label] of [
      [intlRaw, '国际站目标上限'],
      [cnRaw, '国内站目标上限'],
      [balIntlRaw, '国际站低余额预警水位'],
      [balCnRaw, '国内站低余额预警水位'],
    ] as const) {
      if (val) {
        const num = Number(val)
        if (!Number.isFinite(num) || num <= 0) {
          setParamError(`${label}要填大于 0 的数字`)
          return
        }
      }
    }
    const normalizedTime = paramTime === '24:00' ? '00:00' : paramTime
    if (!/^\d{2}:\d{2}$/.test(normalizedTime)) {
      setParamError('重新分析时间格式应为 HH:MM')
      return
    }
    setParamSaving(true)
    setParamError('')
    try {
      const data = await post<CostSnapshot>('/api/v1/cost/settings', {
        target_intl: intlRaw,
        target_cn: cnRaw,
        balance_alert_intl: balIntlRaw,
        balance_alert_cn: balCnRaw,
        refresh_time: normalizedTime,
        price_days: Number(paramDays),
      })
      setSnapshot(data)
      try {
        window.sessionStorage.setItem('cdt:dash:cost', JSON.stringify(data))
      } catch {
        /* ignore */
      }
      onChanged?.()
      setParamError('')
      setParamOpen(false)
    } catch (err) {
      setParamError(err instanceof Error ? err.message : '全局参数保存失败')
    } finally {
      setParamSaving(false)
    }
  }

  // 重新分析进度轮询：后台线程在跑时每秒读一次事件步骤，结束后刷新快照
  useEffect(() => {
    if (!flow?.pending) return
    let cancelled = false
    const tick = async () => {
      try {
        const data = await api<{ pending: boolean; event: EventItem | null }>(
          '/api/v1/cost/refresh/status',
        )
        if (cancelled) return
        setFlow((cur) => (cur ? { ...cur, event: data.event ?? cur.event, pending: data.pending } : cur))
        if (!data.pending) {
          void load().then(() => onChanged?.())
        }
      } catch {
        /* 轮询失败不打断流程，下一轮再来 */
      }
    }
    void tick()
    const timer = window.setInterval(() => void tick(), 1000)
    return () => {
      cancelled = true
      window.clearInterval(timer)
    }
  }, [flow?.pending, load])

  // 新步骤进来贴到底部；用户上翻查看历史时不再抢滚动
  const logCount = flow?.event?.progress?.length ?? 0
  useEffect(() => {
    const el = logRef.current
    if (el && followRef.current) el.scrollTop = el.scrollHeight
  }, [logCount, flow?.pending])

  async function toggleBillingEnabled(next: boolean) {
    if (toggleBusy || !snapshot) return
    setToggleBusy(true)
    setError('')
    try {
      const data = await post<CostSnapshot>('/api/v1/cost/settings', {
        billing_enabled: next,
      })
      setSnapshot(data)
      try {
        window.sessionStorage.setItem('cdt:dash:cost', JSON.stringify(data))
      } catch {
        /* ignore */
      }
      onChanged?.()
    } catch (err) {
      setError(err instanceof Error ? err.message : '切换费用分析总开关失败')
    } finally {
      setToggleBusy(false)
    }
  }

  async function refresh() {
    if (flow?.pending) return
    setError('')
    try {
      await post<{ pending: boolean; event_id: number }>('/api/v1/cost/refresh')
      setFlow({ event: null, pending: true })
    } catch (err) {
      setFlow({
        event: null,
        pending: false,
        error: err instanceof Error ? err.message : '重新分析失败',
      })
    }
  }

  const items = snapshot?.items ?? []

  const refreshBusy = Boolean(flow?.pending)
  const refreshFailed = Boolean(flow && !flow.pending && (flow.error || flow.event?.status === 'error'))
  const refreshDone = Boolean(flow && !flow.pending && !refreshFailed)
  const refreshIcon = refreshBusy ? (
    <LoaderCircle size={14} className="spin" />
  ) : refreshFailed ? (
    <AlertTriangle size={14} />
  ) : refreshDone ? (
    <Check size={14} />
  ) : (
    <RefreshCw size={14} />
  )
  const refreshLabel = refreshBusy
    ? '分析中…'
    : refreshFailed
      ? '分析失败'
      : refreshDone
        ? '已更新'
        : '重新分析'

  return (
    <>
      <div className="page-head">
        <div>
          <h1>费用分析</h1>
          <p>
            已出账单对齐阿里云官网月账单汇总，按日账单推算开机/停机小时费，以实例目前的托管状态进行月末预测，并内置「费用排雷」一键排查隐形扣费。
          </p>
        </div>
      </div>

      {loading && !snapshot ? (
        <div className="card card-pad cost-loading">
          <LoaderCircle size={16} className="spin" /> 正在读取费用画像…
        </div>
      ) : error && !snapshot ? (
        <div className="card card-pad cost-loading is-error">
          <AlertTriangle size={15} /> {error}
        </div>
      ) : (
        <>
          {snapshot && (
            <div className="card dns-provider-bar cost-topbar">
              <div className="dns-provider-bar-main">
                <div className="dns-provider-master">
                  <button
                    type="button"
                    role="switch"
                    aria-checked={snapshot.billing_enabled}
                    aria-label="费用分析总开关"
                    className={`switch${snapshot.billing_enabled ? ' on' : ''}`}
                    disabled={toggleBusy}
                    onClick={() => void toggleBillingEnabled(!snapshot.billing_enabled)}
                  />
                  <span className="dns-provider-master-label">
                    {snapshot.billing_enabled ? '费用分析已开启' : '费用分析未开启'}
                  </span>
                </div>
              </div>
              <div className="dns-provider-bar-right">
                <div className="dns-provider-chips">
                  <span className="dns-provider-chip">
                    <Clock3 size={11} />
                    {snapshot.last_refresh_at
                      ? `最新分析 ${monthDay(snapshot.last_refresh_at)}`
                      : '尚未分析'}
                  </span>
                  <span className="dns-provider-chip">每日 {snapshot.params.refresh_time} 自动分析</span>
                </div>
                <button
                  type="button"
                  className="btn"
                  onClick={openParams}
                  disabled={!snapshot}
                >
                  <Settings2 size={14} />
                  全局参数
                </button>
                <button
                  type="button"
                  className="btn"
                  onClick={() => setAuditOpen(true)}
                  disabled={!snapshot}
                >
                  <ShieldCheck size={14} />
                  费用排雷
                  {auditCache && auditCache.paid_count > 0 && (() => {
                    const paid = (auditCache.items ?? []).filter(
                      (it) => !(it.free_tier && it.monthly_loss <= 1e-9),
                    )
                    const hasRed = paid.some(
                      (it) => it.kind === 'idle_eip' || it.kind === 'keep_charging',
                    )
                    const hasAmber = paid.some(
                      (it) => it.kind === 'unattached_disk' || it.kind === 'billed_orphan',
                    )
                    const hasBlue = paid.some((it) => it.kind === 'oss_billing')
                    const tone = hasRed ? 'is-red' : hasAmber ? 'is-amber' : hasBlue ? 'is-blue' : 'is-gray'
                    return <span className={`cost-audit-dot ${tone} tabular`}>{auditCache.paid_count}</span>
                  })()}
                </button>
                <button
                  type="button"
                  className="btn primary cost-refresh-btn"
                  onClick={() => void refresh()}
                  disabled={refreshBusy || !snapshot.billing_enabled}
                  title={!snapshot.billing_enabled ? '费用分析已关闭，请先开启总开关' : undefined}
                >
                  {refreshIcon}
                  {refreshLabel}
                </button>
              </div>
            </div>
          )}
          {error && (
            <div className="auth-error">
              <AlertTriangle size={14} />
              {error}
            </div>
          )}

          {snapshot && !snapshot.billing_enabled && (
            <div className="auth-error">
              <AlertTriangle size={14} />
              费用分析已关闭，后台暂停拉取日账单与费用余额；打开上方总开关即可恢复。
            </div>
          )}

          {snapshot && snapshot.accounts.some((a) => a.error) && (
            <div className="auth-error">
              <AlertTriangle size={14} />
              部分账号拉取账单失败：
              {snapshot.accounts
                .filter((a) => a.error)
                .map((a) => `${a.site === 'international' ? '国际站' : '中国站'}（${a.error}）`)
                .join('；')}
            </div>
          )}

          <div className="card cost-table-card">
            {items.length === 0 ? (
              <Empty icon={<Wallet size={20} />} title="还没有实例">
                先在「实例」页添加实例，后台会自动按账号拉取日账单。
              </Empty>
            ) : (
              <div className="cost-table-list">
                <div className="cost-line cost-line-head" aria-hidden="true">
                  <span>实例</span>
                  <span>站点地域</span>
                  <span>正常开机 / 小时费</span>
                  <span>停机 / 小时费</span>
                  <span>目标上限</span>
                  <span>数据</span>
                  <span>预测本月</span>
                </div>
                {items.map((item) => (
                  <ItemRow key={item.server_id} item={item} onSaved={setSnapshot} onCurve={(id, label) => setCurveItem({ id, label })} />
                ))}
              </div>
            )}
          </div>

          {snapshot && (
            <div className="cost-empty-hint">
              账单按日缓存（T+1）{snapshot.accounts.some((a) => a.last_day)
                ? ` · 数据截至 ${snapshot.accounts.reduce((max, a) => (a.last_day && a.last_day > max ? a.last_day : max), '')}`
                : ''}
              {!snapshot.has_data && snapshot.billing_enabled && items.length > 0
                ? '。还没有日账单数据：点右上角「重新分析」立即回填近 30 天。'
                : ''}
            </div>
          )}
        </>
      )}

      {curveItem && (
        <CostCurveDrawer
          serverId={curveItem.id}
          label={curveItem.label}
          onClose={() => setCurveItem(null)}
        />
      )}

      {auditOpen && (
        <CostAuditModal
          onClose={() => setAuditOpen(false)}
          onAuditChange={(res) => setAuditCache(res)}
        />
      )}

      {flow && (
        <Modal
          title="重新分析"
          icon={<RefreshCw size={15} style={{ color: 'var(--green)' }} />}
          onClose={() => setFlow(null)}
          footer={
            <>
              <span className="foot-note">
                {flow.pending ? '拉取与分步会在后台继续，可先关闭弹窗' : '分析已完成，费用画像已更新'}
              </span>
              <span className="spacer" />
              {flow.pending ? (
                <button className="btn" onClick={() => setFlow(null)}>
                  后台继续
                </button>
              ) : (
                <button className="btn primary" onClick={() => setFlow(null)}>
                  完成
                </button>
              )}
            </>
          }
        >
          <div className="eip-progress-head">
            {flow.pending ? (
              <LoaderCircle size={16} className="spin" />
            ) : refreshFailed ? (
              <TriangleAlert size={16} style={{ color: 'var(--red)' }} />
            ) : (
              <Check size={16} style={{ color: 'var(--green)' }} />
            )}
            <strong>
              {flow.event?.title || (flow.pending ? '费用重新分析中' : refreshFailed ? '重新分析失败' : '重新分析完成')}
            </strong>
          </div>
          {flow.event?.detail && !flow.pending && <div className="hint">{flow.event.detail}</div>}
          <div
            className="eip-log"
            ref={logRef}
            onScroll={() => {
              const el = logRef.current
              if (el) followRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 48
            }}
          >
            {(flow.event?.progress ?? []).map((item, index) => (
              <div className="eip-log-row" key={`${item.ts}-${index}`}>
                <span className="eip-log-time">
                  {new Date(item.ts * 1000).toLocaleTimeString('zh-CN', { hour12: false })}
                </span>
                <span>{item.text}</span>
              </div>
            ))}
            {flow.error && <div className="eip-log-row">{flow.error}</div>}
            {!flow.error && !flow.event?.progress?.length && (
              <div className="eip-log-row">等待执行…</div>
            )}
          </div>
        </Modal>
      )}

      {paramOpen && (
        <Modal
          title="全局参数"
          icon={<Settings2 size={15} style={{ color: 'var(--accent)' }} />}
          onClose={() => setParamOpen(false)}
          footer={
            <div className="dns-modal-foot">
              <div className="dns-modal-foot-left" />
              <div className="dns-modal-foot-right">
                <button
                  type="button"
                  className="btn"
                  onClick={() => setParamOpen(false)}
                  disabled={paramSaving}
                >
                  取消
                </button>
                <button
                  type="button"
                  className="btn primary"
                  onClick={() => void saveParams()}
                  disabled={paramSaving}
                >
                  {paramSaving ? <LoaderCircle size={13} className="spin" /> : null} 保存
                </button>
              </div>
            </div>
          }
        >
          <div className="cost-param-form">
            {paramError && (
              <div className="auth-error">
                <AlertTriangle size={14} />
                {paramError}
              </div>
            )}
            <div className="field">
              <label htmlFor="costTargetIntl">国际站目标上限（USD）</label>
              <input
                id="costTargetIntl"
                className="input mono"
                inputMode="decimal"
                placeholder="不限制"
                value={paramIntl}
                onChange={(event) => setParamIntl(event.target.value)}
              />
              <div className="hint">留空 = 不限制；按账号合计费用判断是否超限。</div>
            </div>
            <div className="field">
              <label htmlFor="costTargetCn">国内站目标上限（CNY）</label>
              <input
                id="costTargetCn"
                className="input mono"
                inputMode="decimal"
                placeholder="不限制"
                value={paramCn}
                onChange={(event) => setParamCn(event.target.value)}
              />
              <div className="hint">留空 = 不限制；按账号合计费用判断是否超限。</div>
            </div>
            <div className="grid-2">
              <div className="field">
                <label htmlFor="costBalCn">国内站低余额预警（CNY）</label>
                <input
                  id="costBalCn"
                  className="input mono"
                  inputMode="decimal"
                  placeholder="不提醒"
                  value={paramBalCn}
                  onChange={(event) => setParamBalCn(event.target.value)}
                />
                <div className="hint">预付费账号余额低于此值推送一次提醒，充值后自动恢复。</div>
              </div>
              <div className="field">
                <label htmlFor="costBalIntl">国际站低余额预警（USD）</label>
                <input
                  id="costBalIntl"
                  className="input mono"
                  inputMode="decimal"
                  placeholder="不提醒"
                  value={paramBalIntl}
                  onChange={(event) => setParamBalIntl(event.target.value)}
                />
                <div className="hint">后付费账号余额恒为 $0，仅建议代理预付费账号填写。</div>
              </div>
            </div>
            <div className="field">
              <label>单价参考天数</label>
              <Segmented
                value={paramDays}
                options={[
                  { value: '3', label: '近 3 天' },
                  { value: '7', label: '近 7 天' },
                  { value: '14', label: '近 14 天' },
                  { value: '30', label: '近 30 天' },
                ]}
                onChange={setParamDays}
              />
              <div className="hint">
                用最近 N 天账单算单价；天数越多越平稳，越少越贴近最近价格。
              </div>
            </div>
            <div className="field">
              <label>每日重新分析时间</label>
              <TimeField
                value={paramTime}
                onChange={setParamTime}
                title="每日增量拉取昨日/今日账单并重新分析"
                ariaLabel="每日重新分析时间"
              />
              <div className="hint">每天到点增量拉取昨日（T+1 修正）与今日最新账单并刷新预测，历史已缓存自动复用（默认 06:00）。</div>
            </div>
          </div>
        </Modal>
      )}
    </>
  )
}
