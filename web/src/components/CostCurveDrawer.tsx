import { useEffect, useState } from 'react'
import { LoaderCircle, TrendingUp, TriangleAlert } from 'lucide-react'
import { api } from '../api'
import type { CostCurve } from '../types'
import { Modal } from './ui'

const CURRENCY_SIGN: Record<string, string> = {
  CNY: '¥',
  USD: '$',
  HKD: 'HK$',
  JPY: 'JP¥',
  EUR: '€',
  GBP: '£',
}

function clockText(hours: number): string {
  if (!Number.isFinite(hours)) return '--:--'
  const total = Math.round(Math.max(0, Math.min(24, hours)) * 60)
  const h = Math.floor(total / 60)
  const m = total % 60
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}`
}

/** 横坐标日期、纵坐标累计费用的本月曲线：已出实线，未出预测虚线 */
function CurveChart({ curve }: { curve: CostCurve }) {
  const W = 660
  const H = 280
  const M = { top: 44, right: 20, bottom: 34, left: 54 }
  const plotW = W - M.left - M.right
  const plotH = H - M.top - M.bottom
  const sig = CURRENCY_SIGN[curve.currency] ?? `${curve.currency} `
  const prepaidMtd = curve.prepaid_month_to_date ?? 0
  const hasPrepaidOrder = prepaidMtd > 1e-4
  const effectiveTarget =
    curve.target_line !== null
      ? (hasPrepaidOrder ? prepaidMtd + curve.target_line : curve.target_line)
      : null
  const maxV = Math.max(curve.projected_month, curve.month_to_date, effectiveTarget ?? 0, 0.0001)
  // 纵轴直接按真实最大值定标，不额外留白，曲线斜率与真实费用一致
  const yMax = maxV
  const digits = yMax < 0.1 ? 3 : 2
  const fmt = (value: number) => `${sig}${value.toFixed(digits)}`
  const fmtLabel = (value: number) => `${sig}${value.toFixed(2)}`
  const xOf = (day: number) =>
    M.left + (curve.month_days > 1 ? ((day - 1) / (curve.month_days - 1)) * plotW : plotW / 2)
  const yOf = (value: number) =>
    M.top + plotH - (Math.max(0, value) / yMax) * plotH

  const yTicks = [0, 0.25, 0.5, 0.75, 1]
  // 每 5 天一个分段刻度（1、5、10、15、20、25、月末）；横坐标不单独插播非 5 倍数的当日日期
  const segmentDays = [...new Set<number>([1, 5, 10, 15, 20, 25, curve.month_days])]
    .filter((day) => day >= 1 && day <= curve.month_days)
    .sort((a, b) => a - b)
  const xTicks = segmentDays
  // 当天及以前取已出累计，之后取预测累计；同时算当天费用
  const ordered = [
    ...curve.actual.map((p) => ({ day: p.day, date: p.date, value: p.value, kind: 'actual' as const })),
    ...curve.forecast
      .filter((p) => p.day > curve.today_day)
      .map((p) => ({ day: p.day, date: p.date, value: p.value, kind: 'forecast' as const })),
  ]
  const pointAt = (day: number) => {
    const hit = ordered.find((p) => p.day === day)
    if (!hit) return null
    const idx = ordered.findIndex((p) => p.day === day)
    const prev = idx > 0 ? ordered[idx - 1].value : 0
    const WEEKDAYS = ['周日', '周一', '周二', '周三', '周四', '周五', '周六']
    const wd = WEEKDAYS[new Date(`${hit.date}T00:00:00`).getDay()] ?? ''
    const dayLabel =
      hit.day === curve.today_day + 1
        ? `今日剩余 + 明日预估 ${fmtLabel(hit.value - prev)}`
        : `当日费用 ${fmtLabel(hit.value - prev)}`
    const lines = [
      `${hit.date} ${wd}`,
      dayLabel,
      `${hit.kind === 'actual' ? '已出累计' : '预测累计'} ${fmtLabel(hit.value)}`,
    ]
    if (curve.target_line !== null) {
      const compareV = hasPrepaidOrder ? Math.max(0, hit.value - prepaidMtd) : hit.value
      const left = curve.target_line - compareV
      lines.push(
        left >= 0
          ? `距${hasPrepaidOrder ? '按量' : ''}目标上限 ${fmtLabel(curve.target_line)} 还剩 ${fmtLabel(left)}`
          : `已超${hasPrepaidOrder ? '按量' : ''}目标上限 ${fmtLabel(curve.target_line)} 共 ${fmtLabel(-left)}`,
      )
    }
    return { ...hit, tip: lines.join('\n') }
  }
  const segmentPts = segmentDays
    .map(pointAt)
    .filter((p): p is NonNullable<typeof p> => p !== null)

  const todayPt = { x: xOf(curve.today_day), y: yOf(curve.month_to_date) }
  const endPt = { x: xOf(curve.month_days), y: yOf(curve.projected_month) }
  const isLastDay = curve.today_day >= curve.month_days
  // 两点之间画直线：严格沿每 5 天断点、今日已出点与月末预测点连线，避免点间折弯
  const breakDays = [...new Set([...segmentDays, curve.today_day])].sort((a, b) => a - b)
  const chain = breakDays
    .map((day) =>
      day === curve.today_day
        ? { day, date: curve.today, value: curve.month_to_date, kind: 'actual' as const }
        : pointAt(day),
    )
    .filter((p): p is NonNullable<typeof p> => p !== null)
  const actualChain = chain.filter((p) => p.day <= curve.today_day)
  const forecastChain = isLastDay
    ? curve.projected_month > curve.month_to_date + 1e-6
      ? [
          { day: curve.today_day, date: curve.today, value: curve.month_to_date, kind: 'actual' as const },
          { day: curve.month_days, date: curve.today, value: curve.projected_month, kind: 'forecast' as const },
        ]
      : []
    : chain.filter((p) => p.day >= curve.today_day)
  const actualPath = actualChain
    .map((p) => `${xOf(p.day).toFixed(1)},${yOf(p.value).toFixed(1)}`)
    .join(' ')
  const forecastPath = forecastChain
    .map((p) => `${xOf(p.day).toFixed(1)},${yOf(p.value).toFixed(1)}`)
    .join(' ')
  // 已出标签放左上角（曲线向右上走，左上最空），离左边界太近时改放点下方；
  // 月末临近预测标签（或月末最后一天）时，做二维边界碰撞检测，自动下移至曲线下方空白处防叠字
  const estW = (s: string) =>
    Array.from(s).reduce((w, ch) => w + (ch.charCodeAt(0) > 127 ? 12.5 : 7.5), 0)
  const todayText = `${curve.today_day}日 已出 ${fmtLabel(curve.month_to_date)}`
  const endText = `预测 ${fmtLabel(curve.projected_month)}`
  const todayW = estW(todayText)
  const endW = estW(endText)
  const todayTooLeft = todayPt.x - 9 - todayW < M.left
  const todayAnchor = todayTooLeft ? 'start' : 'end'
  const todayDX = todayTooLeft ? 8 : -9
  const endLabelX = endPt.x + 10
  const endLabelY = endPt.y - 15 < 12 ? endPt.y + 18 : endPt.y - 15
  let todayLabelY = isLastDay
    ? Math.max(todayPt.y + 18, endLabelY + 18)
    : todayTooLeft
      ? todayPt.y + 20
      : todayPt.y - 11 < 12
        ? todayPt.y + 18
        : todayPt.y - 11
  const todayLeft = todayAnchor === 'end' ? todayPt.x + todayDX - todayW : todayPt.x + todayDX
  const todayRight = todayAnchor === 'end' ? todayPt.x + todayDX : todayPt.x + todayDX + todayW
  const endLeft = endLabelX - endW
  const endRight = endLabelX
  if (
    !isLastDay &&
    todayLeft < endRight + 10 &&
    todayRight > endLeft - 10 &&
    Math.abs(todayLabelY - endLabelY) < 18
  ) {
    todayLabelY = Math.min(M.top + plotH - 8, Math.max(todayPt.y + 18, endLabelY + 18))
  }

  return (
    <div className="cost-curve-chart">
      <svg viewBox={`0 0 ${W} ${H}`} role="img" aria-label="本月费用累计曲线">
        {/* 横向网格与纵轴刻度 */}
        {yTicks.map((ratio) => {
          const value = yMax * ratio
          const y = yOf(value)
          return (
            <g key={ratio}>
              <line
                x1={M.left}
                x2={W - M.right}
                y1={y}
                y2={y}
                stroke="var(--line)"
                strokeWidth={1}
                strokeDasharray={ratio === 0 ? undefined : '3 4'}
              />
              <text
                x={M.left - 8}
                y={y + 3.5}
                textAnchor="end"
                className="cost-curve-axis-label"
              >
                {ratio === 0 ? `${sig}0` : fmt(value)}
              </text>
            </g>
          )
        })}
        {/* 横轴日期刻度（固定按 5 的倍数取样，不额外插入非 5 倍数的当日刻度） */}
        {xTicks.map((day) => (
          <text
            key={day}
            x={xOf(day)}
            y={H - M.bottom + 18}
            textAnchor="middle"
            className="cost-curve-axis-label"
          >
            {day}日
          </text>
        ))}
        {/* 目标上限参考线（当月含包年预付时，在预付基线上方按额外按量上限绘制） */}
        {effectiveTarget !== null && curve.target_line !== null && (
          <g>
            <line
              x1={M.left}
              x2={W - M.right}
              y1={yOf(effectiveTarget)}
              y2={yOf(effectiveTarget)}
              stroke="var(--amber)"
              strokeWidth={1.2}
              strokeDasharray="2 4"
            />
            <text
              x={M.left + 4}
              y={yOf(effectiveTarget) - 5}
              className="cost-curve-target-label"
            >
              {hasPrepaidOrder
                ? `额外按量上限 (+${fmtLabel(curve.target_line)})`
                : `目标上限 ${fmtLabel(curve.target_line)}`}
            </text>
          </g>
        )}
        {/* 今日竖线（实线/虚线交叉处） */}
        <line
          x1={todayPt.x}
          x2={todayPt.x}
          y1={todayPt.y}
          y2={M.top + plotH}
          stroke="var(--line-strong)"
          strokeWidth={1}
          strokeDasharray="2 3"
        />
        {/* 已出：实线 */}
        {actualChain.length > 1 && (
          <polyline
            points={actualPath}
            fill="none"
            stroke="var(--accent)"
            strokeWidth={2}
            strokeLinejoin="round"
            strokeLinecap="round"
          />
        )}
        {/* 未出：虚线 */}
        {forecastChain.length > 1 && (
          <polyline
            points={forecastPath}
            fill="none"
            stroke="var(--accent)"
            strokeWidth={1.8}
            strokeDasharray="6 5"
            strokeLinejoin="round"
            strokeLinecap="round"
            opacity={0.78}
          />
        )}
        {/* 每 5 天分段小点（悬停显示该日累计费用） */}
        {segmentPts.map((p) => (
          <g key={`seg-${p.day}`}>
            {p.day !== curve.today_day && (
              <circle
                cx={xOf(p.day)}
                cy={yOf(p.value)}
                r={2.6}
                fill="var(--accent)"
                stroke="var(--panel-solid)"
                strokeWidth={1.2}
              />
            )}
            <circle cx={xOf(p.day)} cy={yOf(p.value)} r={8} fill="transparent">
              <title>{p.tip}</title>
            </circle>
          </g>
        ))}
        {/* 交叉点：当天已出费用 */}
        <circle cx={todayPt.x} cy={todayPt.y} r={4.5} fill="var(--accent)" stroke="var(--panel-solid)" strokeWidth={2} />
        <text
          x={todayPt.x + todayDX}
          y={todayLabelY}
          textAnchor={todayAnchor}
          className="cost-curve-point-label"
        >
          {todayText}
        </text>
        {/* 月末点：预测费用 */}
        <circle cx={endPt.x} cy={endPt.y} r={4.5} fill="var(--accent)" stroke="var(--panel-solid)" strokeWidth={2} />
        <text
          x={endLabelX}
          y={endLabelY}
          textAnchor="end"
          className="cost-curve-point-label"
        >
          {endText}
        </text>
      </svg>
    </div>
  )
}

export default function CostCurveDrawer({
  serverId,
  label,
  onClose,
}: {
  serverId: number
  label: string
  onClose: () => void
}) {
  const [curve, setCurve] = useState<CostCurve | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')

  useEffect(() => {
    let cancelled = false
    setLoading(true)
    setError('')
    setCurve(null)
    api<CostCurve>(`/api/v1/cost/item-curve?server_id=${serverId}`)
      .then((data) => {
        if (!cancelled) setCurve(data)
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : '费用曲线读取失败')
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [serverId])

  const sig = curve ? (CURRENCY_SIGN[curve.currency] ?? `${curve.currency} `) : ''
  const money2 = (value: number) => `${sig}${value.toFixed(2)}`

  return (
    <Modal
      wide
      title={`${curve?.label || label} · 费用曲线`}
      icon={<TrendingUp size={16} style={{ color: 'var(--accent)' }} />}
      onClose={onClose}
      footer={
        <>
          <span className="foot-note">
            横轴日期、纵轴累计费用；实线为已出账单，虚线为按当前托管配置的预测
          </span>
          <span className="spacer" />
          <button type="button" className="btn primary" onClick={onClose}>
            关闭
          </button>
        </>
      }
    >
      {loading ? (
        <div className="cost-curve-empty">
          <LoaderCircle size={15} className="spin" /> 正在计算费用曲线…
        </div>
      ) : error ? (
        <div className="cost-curve-empty is-error">
          <TriangleAlert size={15} /> {error}
        </div>
      ) : !curve ? (
        <div className="cost-curve-empty">暂无费用曲线数据</div>
      ) : (
        <>
          <div className="cost-curve-stats">
            <div className="cost-curve-stat">
              <span>本月已出</span>
              <strong className="tabular">{money2(curve.month_to_date)}</strong>
              <em>
                {curve.ledger_status === 'prepaid'
                  ? '包年包月一次性预付'
                  : curve.unbilled_gap_days && curve.unbilled_gap_days > 0
                    ? `含 ${curve.unbilled_gap_days} 天未拉取断档补算`
                    : curve.today_billed
                      ? curve.ledger_cutoff_hours > 0
                        ? `账本截至 ${clockText(curve.ledger_cutoff_hours)}`
                        : `今日已出 ${(curve.today_compute_hours ?? 0).toFixed(1)}h 计算`
                      : '今日账单未出，按全天推算'}
              </em>
            </div>
            <div className="cost-curve-stat">
              <span>月末预测</span>
              <strong className="tabular">{money2(curve.projected_month)}</strong>
              <em>
                {curve.ledger_status === 'prepaid'
                  ? '预付订单不再按小时推算'
                  : '按当前托管配置推算至月末'}
              </em>
            </div>
            <div className="cost-curve-stat">
              <span>目标上限</span>
              <strong className="tabular">
                {curve.target_line !== null ? money2(curve.target_line) : '未设'}
              </strong>
              <em>
                {curve.target_line === null
                  ? '不限制'
                  : (curve.prepaid_month_to_date ?? 0) > 1e-4
                    ? `${curve.target_source === 'instance' ? '实例' : '全局'}目标 · 仅控额外按量`
                    : curve.target_source === 'instance'
                      ? '实例目标'
                      : '账号全局目标'}
              </em>
            </div>
          </div>
          <div className="cost-curve-legend">
            <span className="cost-curve-legend-item">
              <i className="cost-curve-swatch is-solid" />
              已出累计
            </span>
            <span className="cost-curve-legend-item">
              <i className="cost-curve-swatch is-dashed" />
              未出预测
            </span>
            {curve.target_line !== null && (
              <span className="cost-curve-legend-item">
                <i className="cost-curve-swatch is-target" />
                目标上限
              </span>
            )}
          </div>
          <CurveChart curve={curve} />
          {(() => {
            const sig = CURRENCY_SIGN[curve.currency] ?? `${curve.currency} `
            const money = (v: number) => `${sig}${v.toFixed(2)}`
            const rateOf = (v: number | null) => (v === null ? '—' : `${sig}${v.toFixed(5)}`)
            const openH = curve.remaining_open_hours
            const idleH = curve.remaining_idle_hours
            const otherMtd = curve.account_other_mtd ?? 0
            const mtdPart =
              curve.account_scope && otherMtd >= 0.005
                ? `已出 ${money(curve.month_to_date)}（含账号其他 ${money(otherMtd)}）`
                : `已出 ${money(curve.month_to_date)}`
            const isPurePrepaid = curve.ledger_status === 'prepaid'
            if (isPurePrepaid) {
              return (
                <div className="cost-curve-formula" title="包年包月预付订单已一次性入账，不再按剩余小时推算">
                  <span>预测 {money(curve.projected_month)}</span>
                  <span>=</span>
                  <span>{mtdPart}（包年包月一次性预付，无按小时续费）</span>
                </div>
              )
            }
            const parts = [mtdPart]
            if (curve.open_hourly !== null && openH !== null) {
              parts.push(`剩余开机 ${Number(openH).toFixed(1)}h × ${rateOf(curve.open_hourly)}/h`)
            }
            if (idleH !== null) {
              parts.push(
                curve.open_hourly !== null
                  ? `剩余停机 ${Number(idleH).toFixed(1)}h × ${rateOf(curve.idle_hourly)}/h`
                  : `剩余 ${(Number(openH ?? 0) + Number(idleH)).toFixed(1)}h × ${rateOf(curve.idle_hourly)}/h`,
              )
            }
            return (
              <div className="cost-curve-formula" title={`按当前托管配置计算剩余开机/停机小时，乘以近 ${curve.price_days ?? 7} 天平均单价`}>
                <span>预测 {money(curve.projected_month)}</span>
                <span>=</span>
                <span>{parts.join(' + ')}</span>
              </div>
            )
          })()}
        </>
      )}
    </Modal>
  )
}
