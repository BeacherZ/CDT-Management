import { useCallback, useEffect, useRef, useState } from 'react'
import { AlertTriangle, Check, Clock3, LoaderCircle, TriangleAlert, MapPin, RefreshCw, Settings2, Wallet } from 'lucide-react'
import { api, post } from '../api'
import type { CostItem, CostSnapshot, EventItem } from '../types'
import { useMask } from '../privacy'
import { regionLabel } from '../regions'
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
  const planTitle =
    `预测本月 ${amount(item.projected_month, item.currency)}\n` +
    `= 本月已出 ${amount(item.month_to_date, item.currency)}（${
      item.today_billed ? `账本截至 ${cutoffClock}` : `今日账单未出，剩余从 ${cutoffClock} 起算`
    }）\n` +
    `+ 剩余正常开机 ${openLeft}h × ${rate(item.open_hourly, item.currency)}\n` +
    `+ 剩余停机 ${idleLeft}h × ${rate(item.idle_hourly, item.currency)}` +
    (waived
      ? `\n国际站整月消费 ${amount(item.account_projected_month, item.currency)} < ${amount(item.waiver_threshold, item.currency)} 免单 → 预计实付 ${amount(item.projected_payable, item.currency)}`
      : '')
  const targetNote =
    item.instance_target !== null ? '自定义' : item.global_target !== null ? '全局' : ''
  const compareValue =
    item.target_source === 'instance'
      ? projected
      : item.target_source === 'global'
        ? item.global_pool_projected
        : null
  const targetTitle =
    item.target_line !== null
      ? `\n目标上限 ${amount(item.target_line, item.currency)}${targetNote ? `（${targetNote}）` : ''}` +
        (compareValue !== null && targetKnown
          ? `\n${item.target_source === 'global' ? '账号合计预测' : '自定义预测'} ${amount(compareValue, item.currency)}（${over ? '超上限' : '目标内'}）`
          : '')
      : '\n未设目标上限'
  const avgOpen = Math.round((item.avg_daily_hours ?? 0) * 10) / 10
  const openTitle =
    item.open_hourly !== null
      ? `到月底剩余正常开机 ${openLeft}h（${hostLabel}）\n` +
        `${rate(item.open_hourly, item.currency)}/小时 · 近 ${days} 天开机日账单平均（日均开机 ${avgOpen}h，含固定扣费）` +
        (item.price_fallback ? `\n近 ${days} 天缺少开机样本，已用更早账单估算` : '')
      : '已拉取的账单里还没有开机记录'
  const idleTitle =
    item.idle_hourly !== null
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
          {item.open_hourly !== null
            ? hostLabel
            : '暂无开机样本'}
        </em>
      </div>
      <div className="cost-cell-num" data-label="停机 / 小时费" title={idleTitle}>
        <b className="tabular">{rate(item.idle_hourly, item.currency)}</b>
        <em className="tabular">
          {item.idle_hourly !== null
            ? stopLabel(item)
            : stopHint(item)}
        </em>
      </div>
      <TargetCell item={item} onSaved={onSaved} />
      <div
        className="cost-cell-source"
        data-label="数据"
        title={item.last_day ? `最近账单日 ${item.last_day}` : undefined}
      >
        <Badge tone="gray" dot={false}>
          {item.days_observed > 0 ? `近 ${days} 天单价` : '暂无数据'}
        </Badge>
        <span>已拉取 {item.days_observed} 天账单</span>
      </div>
      <div className="cost-cell-num cost-cell-proj" data-label="预测本月" title={`${planTitle}${targetTitle}`}>
        <div className="cost-proj-main">
          <b className="tabular">{amount(item.projected_month, item.currency)}</b>
          {targetKnown && (
            <span className={`cost-tag ${over ? 'is-bad' : 'is-ok'}`}>{targetState}</span>
          )}
          {waived && !targetKnown && (
            <span className="cost-tag is-ok" title={`整月消费 ${amount(item.account_projected_month, item.currency)} < ${amount(item.waiver_threshold, item.currency)} 免单线，预计实付 $0.00`}>
              目标内
            </span>
          )}
        </div>
        <div className="cost-proj-foot">
          <em className="tabular">已出 {amount(item.month_to_date, item.currency)}</em>
        </div>
      </div>
    </div>
  )
}

export default function CostView() {
  const [snapshot, setSnapshot] = useState<CostSnapshot | null>(null)
  const [loading, setLoading] = useState(true)
  const [flow, setFlow] = useState<RefreshFlow | null>(null)
  const [error, setError] = useState('')
  const logRef = useRef<HTMLDivElement>(null)
  const followRef = useRef(true)
  const [curveItem, setCurveItem] = useState<{ id: number; label: string } | null>(null)

  // 全局参数设置弹窗
  const [paramOpen, setParamOpen] = useState(false)
  const [paramIntl, setParamIntl] = useState('')
  const [paramCn, setParamCn] = useState('')
  const [paramTime, setParamTime] = useState('06:00')
  const [paramDays, setParamDays] = useState('7')
  const [paramSaving, setParamSaving] = useState(false)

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
    const timer = window.setInterval(() => void load(), 60_000)
    return () => window.clearInterval(timer)
  }, [load])

  function openParams() {
    const params = snapshot?.params
    setParamIntl(params && params.target_intl !== null ? String(params.target_intl) : '')
    setParamCn(params && params.target_cn !== null ? String(params.target_cn) : '')
    setParamTime(params?.refresh_time || '06:00')
    setParamDays(String(params?.price_days || 7))
    setParamOpen(true)
  }

  async function saveParams() {
    if (paramSaving || !snapshot) return
    const intlRaw = paramIntl.trim()
    const cnRaw = paramCn.trim()
    if (intlRaw) {
      const num = Number(intlRaw)
      if (!Number.isFinite(num) || num <= 0) {
        setError('国际站目标上限要填大于 0 的数字')
        return
      }
    }
    if (cnRaw) {
      const num = Number(cnRaw)
      if (!Number.isFinite(num) || num <= 0) {
        setError('国内站目标上限要填大于 0 的数字')
        return
      }
    }
    if (!/^\d{2}:\d{2}$/.test(paramTime)) {
      setError('重新分析时间格式应为 HH:MM')
      return
    }
    setParamSaving(true)
    try {
      const data = await post<CostSnapshot>('/api/v1/cost/settings', {
        target_intl: intlRaw,
        target_cn: cnRaw,
        refresh_time: paramTime,
        price_days: Number(paramDays),
      })
      setSnapshot(data)
      setError('')
      setParamOpen(false)
    } catch (err) {
      setError(err instanceof Error ? err.message : '全局参数保存失败')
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
        if (!data.pending) void load()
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
            按账号拉取日账单（T+1），计算每小时开机、停机费用，预测当前托管下的本月账单；单机保活和联合换班编辑时按目标上限给出费用与免单建议。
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
                  <span className="dns-provider-master-label">实例费用画像</span>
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
                  <span className="dns-provider-chip">单价参考 近 {snapshot.params.price_days} 天</span>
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
                  className="btn primary cost-refresh-btn"
                  onClick={() => void refresh()}
                  disabled={refreshBusy}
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
              已在设置里关闭费用查询，费用分析不会拉取账单。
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

      {flow && (
        <Modal
          title="重新分析"
          icon={<RefreshCw size={15} style={{ color: 'var(--green)' }} />}
          onClose={() => setFlow(null)}
          footer={
            <>
              <span className="foot-note">
                {flow.pending ? '拉取与分步会在后台继续，可先关闭弹窗' : '步骤已同步到「最近事件」'}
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
                title="每日拉取全套账单重新分析时间"
                ariaLabel="每日重新分析时间"
              />
              <div className="hint">每天到点自动重新分析（默认 06:00）。</div>
            </div>
          </div>
        </Modal>
      )}
    </>
  )
}
