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
  const maxV = Math.max(curve.projected_month, curve.month_to_date, curve.target_line ?? 0, 0.0001)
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
  // 每 5 天一个分段刻度（1、5、10、15、20、25、月末）
  const segmentDays = [...new Set<number>([1, 5, 10, 15, 20, 25, curve.month_days])]
    .filter((day) => day >= 1 && day <= curve.month_days)
    .sort((a, b) => a - b)
  const todayOnTick = segmentDays.includes(curve.today_day)
  const xTicks = segmentDays
  // 当天日期与其他刻度同一行，仅加粗
  const todayTickY = H - M.bottom + 18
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
    const lines = [
      `${hit.date} ${wd}`,
      `当日费用 ${fmtLabel(hit.value - prev)}`,
      `${hit.kind === 'actual' ? '已出累计' : '预测累计'} ${fmtLabel(hit.value)}`,
    ]
    if (curve.target_line !== null) {
      const left = curve.target_line - hit.value
      lines.push(
        left >= 0
          ? `距目标上限 ${fmtLabel(curve.target_line)} 还剩 ${fmtLabel(left)}`
          : `已超目标上限 ${fmtLabel(curve.target_line)} 共 ${fmtLabel(-left)}`,
      )
    }
    return { ...hit, tip: lines.join('\n') }
  }
  const segmentPts = segmentDays
    .map(pointAt)
    .filter((p): p is NonNullable<typeof p> => p !== null)
  const dailyPts = ordered
    .map((p) => pointAt(p.day))
    .filter((p): p is NonNullable<typeof p> => p !== null)


  const todayPt = { x: xOf(curve.today_day), y: yOf(curve.month_to_date) }
  const endPt = { x: xOf(curve.month_days), y: yOf(curve.projected_month) }
  // 曲线经过 5 天断点日的真实值（当天及以前）与预测值（当天以后），保证与小点位置一致
  const breakDays = [...new Set([...segmentDays, curve.today_day])].sort((a, b) => a - b)
  const chain = breakDays
    .map((day) =>
      day === curve.today_day
        ? { day, date: curve.today, value: curve.month_to_date, kind: 'actual' as const }
        : pointAt(day),
    )
    .filter((p): p is NonNullable<typeof p> => p !== null)
  const actualChain = chain.filter((p) => p.day <= curve.today_day)
  const forecastChain = chain.filter((p) => p.day >= curve.today_day)
  const actualPath = actualChain
    .map((p) => `${xOf(p.day).toFixed(1)},${yOf(p.value).toFixed(1)}`)
    .join(' ')
  const forecastPath = forecastChain
    .map((p) => `${xOf(p.day).toFixed(1)},${yOf(p.value).toFixed(1)}`)
    .join(' ')
  // 已出标签放左上角（曲线向右上走，左上最空），离左边界太近时改放点下方
  const todayTooLeft = curve.today_day < curve.month_days * 0.16
  const todayAnchor = todayTooLeft ? 'start' : 'end'
  const todayDX = todayTooLeft ? 8 : -9
  const todayLabelY = todayTooLeft
    ? todayPt.y + 20
    : todayPt.y - 11 < 12
      ? todayPt.y + 18
      : todayPt.y - 11
  // 预测标签置于月末点左上方，高出曲线，避免压线
  const endLabelY = endPt.y - 15 < 12 ? endPt.y + 18 : endPt.y - 15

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
        {/* 横轴日期刻度（当天正好是 5 日断点时直接加粗该刻度） */}
        {!todayOnTick && (
          <text
            x={todayPt.x}
            y={todayTickY}
            textAnchor="middle"
            className="cost-curve-axis-label is-today"
          >
            {curve.today_day}日
          </text>
        )}
        {xTicks.map((day) => {
          // 当天不在断点上且与某个断点挨着时，断点文字向外侧微移，避免叠字
          const nudge =
            !todayOnTick && Math.abs(day - curve.today_day) === 1
              ? day > curve.today_day
                ? 7
                : -7
              : 0
          return (
            <text
              key={day}
              x={xOf(day) + nudge}
              y={H - M.bottom + 18}
              textAnchor="middle"
              className={`cost-curve-axis-label${day === curve.today_day ? ' is-today' : ''}`}
            >
              {day}日
            </text>
          )
        })}
        {/* 目标上限参考线 */}
        {curve.target_line !== null && (
          <g>
            <line
              x1={M.left}
              x2={W - M.right}
              y1={yOf(curve.target_line)}
              y2={yOf(curve.target_line)}
              stroke="var(--amber)"
              strokeWidth={1.2}
              strokeDasharray="2 4"
            />
            <text
              x={M.left + 4}
              y={yOf(curve.target_line) - 5}
              className="cost-curve-target-label"
            >
              目标上限 {fmtLabel(curve.target_line)}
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
        {/* 逐日悬停提示（透明热区） */}
        {dailyPts.map((p) => (
          <circle key={`d-${p.day}`} cx={xOf(p.day)} cy={yOf(p.value)} r={7} fill="transparent">
            <title>{p.tip}</title>
          </circle>
        ))}
        {/* 交叉点：当天已出费用 */}
        <circle cx={todayPt.x} cy={todayPt.y} r={4.5} fill="var(--accent)" stroke="var(--panel-solid)" strokeWidth={2} />
        <text
          x={todayPt.x + todayDX}
          y={todayLabelY}
          textAnchor={todayAnchor}
          className="cost-curve-point-label"
        >
          已出 {fmtLabel(curve.month_to_date)}
        </text>
        {/* 月末点：预测费用 */}
        <circle cx={endPt.x} cy={endPt.y} r={4.5} fill="var(--accent)" stroke="var(--panel-solid)" strokeWidth={2} />
        <text
          x={endPt.x + 10}
          y={endLabelY}
          textAnchor="end"
          className="cost-curve-point-label"
        >
          预测 {fmtLabel(curve.projected_month)}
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
                {curve.today_billed
                  ? `账本截至 ${clockText(curve.ledger_cutoff_hours)}`
                  : `今日账单未出，从 ${clockText(curve.ledger_cutoff_hours)} 起算`}
              </em>
            </div>
            <div className="cost-curve-stat">
              <span>月末预测</span>
              <strong className="tabular">{money2(curve.projected_month)}</strong>
              <em>按当前托管配置推算至月末</em>
            </div>
            <div className="cost-curve-stat">
              <span>目标上限</span>
              <strong className="tabular">
                {curve.target_line !== null ? money2(curve.target_line) : '未设'}
              </strong>
              <em>
                {curve.target_line === null
                  ? '不限制'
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
            const parts = [`已出 ${money(curve.month_to_date)}`]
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
              <div className="cost-curve-formula" title="按当前托管配置计算剩余开机/停机小时，乘以近 7 天平均单价">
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
