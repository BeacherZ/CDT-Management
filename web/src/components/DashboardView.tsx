import {
  Activity,
  ArrowRight,
  Banknote,
  BellRing,
  Globe2,
  HeartPulse,
  Info,
  MapPin,
  Repeat,
  Scale,
  Server as ServerIcon,
} from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'
import { api } from '../api'
import type { CostSnapshot, Overview, TrafficSummary } from '../types'
import { poolOf, regionLabel } from '../regions'
import { dateTimeText } from '../time'
import { ownerBase, ownerIcon, ownerLabel } from '../owners'
import { useMask } from '../privacy'
import EventRow from './EventRow'
import { Badge, Empty, Meter, OwnerIcon, money, statusLabel, statusTone } from './ui'

const RECENT_EVENT_LIMIT = 8
const FALLBACK_USD_TO_CNY = 6.68
const TOP_COLORS_LIGHT = ['#3B82F6', '#F43F5E', '#F59E0B', '#10B981']
const TOP_COLORS_DARK = ['#60A5FA', '#FB7185', '#FBBF24', '#34D399']
const TOP_COLORS_ANIMAL_LIGHT = ['#56B850', '#F59E0B', '#4A9BE8', '#2BB8A8']
const TOP_COLORS_ANIMAL_DARK = ['#76D46C', '#FFCA63', '#7AC1FF', '#56D4C4']

function smoothPath(pts: [number, number][]): string {
  if (pts.length < 2) return ''
  let d = `M${pts[0][0].toFixed(1)},${pts[0][1].toFixed(1)}`
  for (let i = 0; i < pts.length - 1; i++) {
    const p0 = pts[i === 0 ? 0 : i - 1]
    const p1 = pts[i]
    const p2 = pts[i + 1]
    const p3 = pts[i + 2 < pts.length ? i + 2 : pts.length - 1]
    // 单调限幅：控制点 Y 严格夹在相邻两点之间，彻底避免平段接陡升时曲线掉到 0 线下方或顶部过冲
    const minY = Math.min(p1[1], p2[1])
    const maxY = Math.max(p1[1], p2[1])
    const clampY = (y: number) => Math.max(minY, Math.min(maxY, y))
    const cp1x = p1[0] + (p2[0] - p0[0]) / 6
    const cp1y = clampY(p1[1] + (p2[1] - p0[1]) / 6)
    const cp2x = p2[0] - (p3[0] - p1[0]) / 6
    const cp2y = clampY(p2[1] - (p3[1] - p1[1]) / 6)
    d += ` C${cp1x.toFixed(1)},${cp1y.toFixed(1)} ${cp2x.toFixed(1)},${cp2y.toFixed(1)} ${p2[0].toFixed(1)},${p2[1].toFixed(1)}`
  }
  return d
}

function clockText(hours: number | null | undefined): string {
  if (hours === null || hours === undefined || !Number.isFinite(hours)) return '--:--'
  const total = Math.round(Math.max(0, Math.min(24, hours)) * 60)
  const h = Math.floor(total / 60)
  const m = total % 60
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}`
}

function niceAxisStep(rawMax: number, intervals = 3, headroom = 1.15): number {
  if (!Number.isFinite(rawMax) || rawMax <= 0) return 1
  const target = (rawMax * headroom) / intervals
  if (target < 1) {
    for (const s of [0.1, 0.2, 0.5, 1]) {
      if (s >= target - 1e-9) return s
    }
    return 1
  }
  const exp = Math.floor(Math.log10(target))
  const mag = 10 ** exp
  const candidates = exp === 0 ? [1, 2, 3, 4, 5, 6, 8, 10] : [1, 1.5, 2, 2.5, 3, 4, 5, 7.5, 10]
  for (const c of candidates) {
    const step = c * mag
    if (step >= target - 1e-9) return step
  }
  return 10 * mag
}

function fmtAxisTick(val: number): string {
  if (Math.abs(val) < 1e-9) return '0'
  if (Math.abs(val - Math.round(val)) < 1e-6) return String(Math.round(val))
  return Number(val.toFixed(1)).toString()
}

const SS_TRAFFIC_PREFIX = 'cdt:dash:traffic:'
const SS_COST_KEY = 'cdt:dash:cost'

function readSessionJson<T>(key: string): T | null {
  try {
    const raw = window.sessionStorage.getItem(key)
    return raw ? (JSON.parse(raw) as T) : null
  } catch {
    return null
  }
}

function writeSessionJson(key: string, value: unknown): void {
  try {
    window.sessionStorage.setItem(key, JSON.stringify(value))
  } catch {
    /* 隐私模式或配额受限时静默忽略 */
  }
}

export default function DashboardView({
  overview,
  onNavigate,
  onSelectServer,
}: {
  overview: Overview
  onNavigate: (
    view: 'servers' | 'keepalive' | 'shift' | 'balance' | 'dns' | 'notify' | 'cost',
  ) => void
  onSelectServer: (server: Overview['servers'][number]) => void
}) {
  const [chartRange, setChartRange] = useState<'24h' | '7d' | 'month'>('month')
  const [trafficByRange, setTrafficByRange] = useState<
    Record<'24h' | '7d' | 'month', TrafficSummary | null>
  >(() => ({
    '24h': readSessionJson<TrafficSummary>(`${SS_TRAFFIC_PREFIX}24h`),
    '7d': readSessionJson<TrafficSummary>(`${SS_TRAFFIC_PREFIX}7d`),
    month: readSessionJson<TrafficSummary>(`${SS_TRAFFIC_PREFIX}month`),
  }))
  const [costSnap, setCostSnap] = useState<CostSnapshot | null>(() =>
    readSessionJson<CostSnapshot>(SS_COST_KEY),
  )
  const [trafficFailed, setTrafficFailed] = useState(false)
  const [costReady, setCostReady] = useState<boolean>(
    () => readSessionJson<CostSnapshot>(SS_COST_KEY) !== null,
  )
  const [convertUSD, setConvertUSD] = useState(false)
  const [trafficHover, setTrafficHover] = useState<{ idx: number; svgX: number } | null>(null)
  const [costHover, setCostHover] = useState<{ idx: number; svgX: number } | null>(null)
  const trafficStageRef = useRef<HTMLDivElement>(null)
  const costStageRef = useRef<HTMLDivElement>(null)
  const mask = useMask()

  const isDark =
    typeof document !== 'undefined' && document.documentElement.dataset.theme === 'dark'
  const isAnimal =
    typeof document !== 'undefined' && document.documentElement.dataset.skin === 'animal'

  // 并行预取 24H / 7天 / 本月 三个时间刻度并写入 sessionStorage：
  // 刷新主页、子界面切回总览、以及切换三个刻度均零等待、零跳动
  useEffect(() => {
    let cancelled = false
    const ranges: ('month' | '7d' | '24h')[] = ['month', '7d', '24h']
    Promise.allSettled(
      ranges.map((r) =>
        api<TrafficSummary>(`/api/v1/traffic/summary?range=${r}`).then((res) => {
          writeSessionJson(`${SS_TRAFFIC_PREFIX}${r}`, res)
          return { r, res }
        }),
      ),
    ).then((results) => {
      if (cancelled) return
      let anyOk = false
      const patch: Partial<Record<'24h' | '7d' | 'month', TrafficSummary>> = {}
      for (const item of results) {
        if (item.status === 'fulfilled') {
          anyOk = true
          patch[item.value.r] = item.value.res
        }
      }
      if (anyOk) {
        setTrafficByRange((prev) => ({ ...prev, ...patch }))
        setTrafficFailed(false)
      } else {
        setTrafficFailed(true)
      }
    })
    return () => {
      cancelled = true
    }
  }, [overview.now_ts])

  const trafficSummary = trafficByRange[chartRange]
  const trafficReady = trafficSummary !== null || trafficFailed

  useEffect(() => {
    let cancelled = false
    api<CostSnapshot>('/api/v1/cost')
      .then((res) => {
        if (cancelled) return
        setCostSnap(res)
        setCostReady(true)
        writeSessionJson(SS_COST_KEY, res)
      })
      .catch(() => {
        if (!cancelled) setCostReady(true)
      })
    return () => {
      cancelled = true
    }
  }, [overview.now_ts])

  const servers = overview.servers
  const running = servers.filter((s) => s.instance_status === 'Running').length
  const balanceGroups = overview.balances ?? []
  const activeBalances = balanceGroups.filter((g) => g.enabled)
  const activeShifts = overview.groups.filter((g) => g.enabled).length
  const activeKeepalives = overview.keepalives.filter((k) => k.enabled).length
  const recentEvents = overview.events.slice(0, RECENT_EVENT_LIMIT)

  // ---- 流量全景数据（跨月过滤停机实例上月旧值 + 同账号同 CDT 池去重汇总额度/已用） ----
  const billMonthStart = overview.bill_month_start_ts ?? 0
  const effectiveTraffic = (srv: Overview['servers'][number]): number => {
    if (srv.traffic_used === null || srv.traffic_used === undefined) return 0
    if (billMonthStart > 0 && srv.traffic_checked_at > 0 && srv.traffic_checked_at < billMonthStart) {
      return 0
    }
    return srv.traffic_used
  }

  const { totalTraffic, totalQuota } = useMemo(() => {
    const pools = new Map<string, { quota: number; used: number }>()
    for (const srv of servers) {
      const poolKey = `${srv.site || 'china'}:${srv.access_key_id_masked || srv.id}:${poolOf(srv.region_id).key}`
      const q = srv.quota_gb || poolOf(srv.region_id).quota
      const u = effectiveTraffic(srv)
      const cur = pools.get(poolKey)
      if (!cur) {
        pools.set(poolKey, { quota: q, used: u })
      } else {
        cur.quota = Math.max(cur.quota, q)
        cur.used = Math.max(cur.used, u)
      }
    }
    let used = 0
    let quota = 0
    for (const p of pools.values()) {
      // 按与实例卡片 gb() 相同的 2 位舍入后再相加，避免各台展示值之和与顶部大数字差 0.01 GB
      used += Math.round(p.used * 100) / 100
      quota += p.quota
    }
    return { totalTraffic: Math.round(used * 100) / 100, totalQuota: quota }
  }, [servers, billMonthStart])

  const totalPctNum = totalQuota > 0 ? (totalTraffic / totalQuota) * 100 : 0
  const totalPct = totalPctNum.toFixed(1)
  const trafficNumColor =
    totalPctNum > 80 ? 'var(--red)' : totalPctNum >= 60 ? 'var(--amber)' : 'var(--green)'

  const peakServer = useMemo(() => {
    if (servers.length === 0) return null
    return [...servers].sort((a, b) => effectiveTraffic(b) - effectiveTraffic(a))[0]
  }, [servers, billMonthStart])

  const peakUsed = peakServer ? effectiveTraffic(peakServer) : 0
  const peakThreshold = peakServer?.threshold_gb || 188
  const peakBuffer = peakThreshold - peakUsed
  const peakTone = peakBuffer <= 0 ? 'var(--red)' : peakBuffer < 20 ? 'var(--amber)' : 'var(--green)'

  const usdToCny =
    costSnap?.fx_rate?.usd_cny && costSnap.fx_rate.usd_cny >= 4 && costSnap.fx_rate.usd_cny <= 12
      ? costSnap.fx_rate.usd_cny
      : FALLBACK_USD_TO_CNY
  const fxTitle = costSnap?.fx_rate?.updated_at
    ? `实时汇率 1 USD = ¥${usdToCny.toFixed(4)}（来源 ${costSnap.fx_rate.source}，更新于 ${dateTimeText(costSnap.fx_rate.updated_at)}）\n更新方式：① 每日随费用分析定时自动同步；② 在费用分析页点击「重新分析」手动刷新`
    : `参考汇率 1 USD ≈ ¥${usdToCny.toFixed(2)}\n更新方式：① 每日随费用分析定时自动同步；② 在费用分析页点击「重新分析」手动刷新`

  const trafficChart = useMemo(() => {
    const pal = isAnimal
      ? isDark
        ? TOP_COLORS_ANIMAL_DARK
        : TOP_COLORS_ANIMAL_LIGHT
      : isDark
        ? TOP_COLORS_DARK
        : TOP_COLORS_LIGHT
    const restColor = isAnimal ? (isDark ? '#8EA3AC' : '#A99680') : isDark ? '#71717A' : '#94A3B8'
    const nowDt = overview.now_ts ? new Date(overview.now_ts * 1000) : new Date()
    const [srvY, srvM, srvD] = (overview.today || '').split('-').map((v) => parseInt(v, 10))
    const refDay = Number.isFinite(srvD) && srvD >= 1 ? srvD : nowDt.getDate()
    const refYear = Number.isFinite(srvY) && srvY >= 2000 ? srvY : nowDt.getFullYear()
    const refMonth = Number.isFinite(srvM) && srvM >= 1 ? srvM : nowDt.getMonth() + 1
    const pad2 = (v: number) => String(v).padStart(2, '0')
    const fallbackLabels =
      chartRange === '24h'
        ? Array.from({ length: 8 }, (_, i) => {
            const t = new Date(nowDt.getTime() - (7 - i) * 3 * 3600 * 1000)
            return `${pad2(t.getHours())}:${pad2(t.getMinutes())}`
          })
        : chartRange === '7d'
          ? Array.from({ length: 7 }, (_, i) => {
              if (i === 6) return '今日'
              const t = new Date(refYear, refMonth - 1, refDay - (6 - i))
              return `${pad2(t.getMonth() + 1)}-${pad2(t.getDate())}`
            })
          : (() => {
              const span = Math.max(1, refDay)
              if (span === 1) return ['00:00', '今日']
              const days =
                span <= 5
                  ? Array.from({ length: span }, (_, i) => i + 1)
                  : Array.from(
                      new Set([1, span, ...Array.from({ length: Math.floor((span - 1) / 5) }, (_, i) => (i + 1) * 5)]),
                    ).sort((a, b) => a - b)
              return days.map((d) => (d === span ? '今日' : `${d}日`))
            })()
    const matchedSummary = trafficSummary?.range === chartRange ? trafficSummary : null
    const labels = matchedSummary?.labels?.length ? matchedSummary.labels : fallbackLabels
    const n = labels.length
    const isDelta = matchedSummary?.mode === 'delta' || chartRange !== 'month'
    const rawDays =
      !isDelta && matchedSummary?.days?.length === n
        ? matchedSummary.days
        : !isDelta
          ? labels.map((lb, idx) => {
              if (lb === '00:00') return 0
              if (lb === '今日') return Math.max(1, matchedSummary?.today_day ?? nowDt.getDate())
              const parsed = parseInt(lb, 10)
              return Number.isFinite(parsed) ? parsed : idx + 1
            })
          : []
    const todayDayNum =
      matchedSummary?.today_day ?? (rawDays.length ? rawDays[rawDays.length - 1] : nowDt.getDate())
    // 本月横坐标刻度：保留 1 日与 5 日断点，当天若非 5 的倍数且紧贴最近断点（< 3 天），不打印「今日」刻度以防重叠，但曲线照常画到今日点
    const showTick = labels.map((lb, idx) => {
      if (isDelta || rawDays.length !== n) return true
      if (todayDayNum <= 5) return true
      const d = rawDays[idx]
      if (idx === n - 1 && lb === '今日') {
        const last5 = Math.floor((todayDayNum - 1) / 5) * 5
        return todayDayNum % 5 === 0 || todayDayNum - last5 >= 3
      }
      return d === 1 || d % 5 === 0
    })
    const rawSeries =
      matchedSummary?.series?.length
        ? matchedSummary.series
        : servers.map((s) => {
            const eff = effectiveTraffic(s)
            return {
              server_id: s.id,
              label: s.label,
              used_gb: eff,
              values: Array.from({ length: n }, (_, i) =>
                !isDelta && i === n - 1 ? Number(eff.toFixed(3)) : 0,
              ),
            }
          })
    const sorted = [...rawSeries].sort((a, b) => {
      if (isDelta) {
        const sumA = a.values.reduce((acc, v) => acc + v, 0)
        const sumB = b.values.reduce((acc, v) => acc + v, 0)
        return sumB - sumA || b.used_gb - a.used_gb
      }
      return b.used_gb - a.used_gb
    })
    const layers: { name: string; color: string; data: number[] }[] = []
    if (sorted.length === 0) {
      layers.push({ name: '暂无实例', color: restColor, data: new Array(n).fill(0) })
    } else if (sorted.length <= 4) {
      sorted.forEach((s, idx) =>
        layers.push({ name: s.label, color: pal[idx % pal.length], data: s.values.slice(0, n) }),
      )
    } else {
      sorted.slice(0, 4).forEach((s, idx) =>
        layers.push({ name: s.label, color: pal[idx], data: s.values.slice(0, n) }),
      )
      const rest = sorted.slice(4)
      const restData = new Array(n).fill(0)
      rest.forEach((s) =>
        s.values.slice(0, n).forEach((v, i) => {
          restData[i] = Math.round((restData[i] + Math.round(v * 100) / 100) * 100) / 100
        }),
      )
      layers.push({ name: `其余 ${rest.length} 台汇总`, color: restColor, data: restData })
    }
    let rawMax = 0
    for (let i = 0; i < n; i++) {
      const sum = layers.reduce((acc, l) => acc + (l.data[i] ?? 0), 0)
      if (sum > rawMax) rawMax = sum
    }
    const yStep = niceAxisStep(rawMax, 3, 1.15)
    const maxVal = yStep * 3
    const periodTotal =
      matchedSummary?.period_total_gb !== undefined
        ? matchedSummary.period_total_gb
        : layers.reduce((acc, l) => acc + l.data.reduce((s, v) => s + v, 0), 0)
    const hasHistory = matchedSummary ? matchedSummary.has_history !== false : true
    return {
      labels,
      days: rawDays,
      showTick,
      n,
      layers,
      maxVal,
      aggregated: sorted.length > 4,
      isDelta,
      periodTotal,
      hasHistory,
    }
  }, [trafficSummary, servers, chartRange, isDark, isAnimal, billMonthStart, overview.now_ts, overview.today])

  // ---- 费用全景数据（严格遵循国际站 < $0.50 账号级免单逻辑） ----
  const costData = useMemo(() => {
    const accounts = costSnap?.accounts ?? []
    const items = costSnap?.items ?? []
    const hasCost = Boolean(costSnap?.has_data && accounts.length > 0)

    let cnyActual = 0
    let cnyPred = 0
    let cnyPrepaid = 0
    let usdActual = 0
    let usdPred = 0
    let usdPrepaid = 0
    let usdPayable = 0
    let waivedAccounts = 0
    let waivedUsdSaved = 0
    let hasCNY = false
    let hasUSD = false

    if (hasCost) {
      for (const acc of accounts) {
        const cur = acc.currency || 'CNY'
        const act = acc.month_to_date ?? 0
        const pred = acc.projected_month ?? act
        const prepaid = acc.prepaid_month_to_date ?? 0
        if (cur === 'USD') {
          hasUSD = true
          usdActual += act
          usdPred += pred
          usdPrepaid += prepaid
          const waived =
            acc.waiver_threshold !== null &&
            acc.waiver_threshold !== undefined &&
            (acc.projected_payable === 0 || Boolean(acc.payg_waived))
          if (waived && (acc.projected_payable === 0 || prepaid <= 1e-4)) {
            waivedAccounts += 1
            waivedUsdSaved += pred
          } else if (waived) {
            // 含包年预付 + 按量部分免单：实付仅计预付部分
            waivedAccounts += 1
            waivedUsdSaved += Math.max(0, pred - prepaid)
            usdPayable += acc.projected_payable ?? prepaid
          } else {
            usdPayable += acc.projected_payable ?? pred
          }
        } else {
          hasCNY = true
          cnyActual += act
          cnyPred += pred
          cnyPrepaid += prepaid
        }
      }
    } else {
      // 未做首次费用分析前按账号去重汇总，避免同账号多台 ECS 重复叠加账单金额
      const seenAcct = new Set<string>()
      for (const s of servers) {
        const acctKey = `${s.site || 'china'}:${s.access_key_id_masked || s.id}`
        if (seenAcct.has(acctKey)) continue
        seenAcct.add(acctKey)
        const m = s.billing.stale ? 0 : (s.billing.monthly_cost ?? 0)
        const isUsd =
          s.billing.currency === 'USD' || (!s.billing.currency && s.site === 'international')
        if (isUsd) {
          hasUSD = true
          usdActual += m
          usdPred += m
          if (m < 0.5) {
            waivedAccounts += 1
            waivedUsdSaved += m
          } else {
            usdPayable += m
          }
        } else {
          hasCNY = true
          cnyActual += m
          cnyPred += m
        }
      }
    }

    const cnCount = servers.filter((s) => s.site !== 'international').length
    const intlCount = servers.filter((s) => s.site === 'international').length
    const todayBilledItems = items.filter((it) => it.today_billed)
    const maxCutoff = todayBilledItems.reduce((m, it) => Math.max(m, it.ledger_cutoff_hours ?? 0), 0)
    const billingOff = costSnap?.billing_enabled === false
    const cutoffBadge = billingOff
      ? '费用分析已关闭'
      : todayBilledItems.length > 0 && maxCutoff > 0
        ? `今日截至 ${clockText(maxCutoff)}`
        : hasCost
          ? 'T+1 账单预测'
          : '待分析账单'

    const totalPayableCNY = cnyPred + usdPayable * usdToCny
    const nowFallback = new Date()
    const [ovY, ovM, ovD] = (overview.today || '').split('-').map((v) => parseInt(v, 10))
    const fallbackYear = Number.isFinite(ovY) && ovY >= 2000 ? ovY : nowFallback.getFullYear()
    const fallbackMonth = Number.isFinite(ovM) && ovM >= 1 ? ovM : nowFallback.getMonth() + 1
    const fallbackDay = Math.max(1, Number.isFinite(ovD) && ovD >= 1 ? ovD : nowFallback.getDate())
    const monthDays =
      costSnap?.month_days ??
      overview.month_days ??
      new Date(fallbackYear, fallbackMonth, 0).getDate()
    const rawCurve = costSnap?.daily_curve ?? []
    const todayDay =
      costSnap?.today_day ??
      (rawCurve.filter((p) => !p.is_forecast).slice(-1)[0]?.day || fallbackDay)
    const remainDays = Math.max(0, monthDays - todayDay)
    const monthPrefix =
      rawCurve[0]?.date?.slice(0, 8) ||
      `${fallbackYear}-${String(fallbackMonth).padStart(2, '0')}-`
    const fmtDayLabel = (d: number) => `${monthPrefix.slice(5)}${String(d).padStart(2, '0')}`
    // 横坐标刻度：1 号 + 5 的倍数（距月末 < 3 天时不重复挤月末）+ 月末（不额外印今日日期防重叠）
    const axisTickDays = new Set<number>([1, monthDays])
    for (let d = 5; d < monthDays; d += 5) {
      if (monthDays - d >= 3) axisTickDays.add(d)
    }

    // 曲线与账单副行统一展示原账单走势（已出 + 月末预测），左上角大数字独立展示「预测本月实付」（扣除国际站免单）
    const useUsdAxis = !hasCNY && hasUSD && !convertUSD
    const axisPrefix = useUsdAxis ? '$' : '¥'
    const pointVal = (cn: number, usGross: number) => (useUsdAxis ? usGross : cn + usGross * usdToCny)

    type CurvePt = {
      day: number
      label: string
      cn: number
      us: number
      totalVal: number
      isForecast: boolean
      showTick: boolean
    }
    let points: CurvePt[] = []
    if (rawCurve.length >= 2) {
      // 保留 1 日 + 5 日断点 + 当天（若非断点）+ 月末；月末 31 日若有额外预测终点一并保留
      const sampleDays = new Set<number>(axisTickDays)
      sampleDays.add(todayDay)
      for (let d = 5; d <= monthDays; d += 5) sampleDays.add(d)
      const actualByDay = new Map<number, (typeof rawCurve)[number]>()
      const forecastByDay = new Map<number, (typeof rawCurve)[number]>()
      for (const p of rawCurve) {
        if (p.is_forecast) forecastByDay.set(p.day, p)
        else actualByDay.set(p.day, p)
      }
      const picked: (typeof rawCurve)[number][] = []
      const sortedDays = Array.from(sampleDays).sort((a, b) => a - b)
      for (const d of sortedDays) {
        const actPt = actualByDay.get(d)
        const fcPt = forecastByDay.get(d)
        if (actPt) picked.push(actPt)
        if (fcPt && (!actPt || d === monthDays)) picked.push(fcPt)
      }
      const list = picked.length >= 2 ? picked : rawCurve
      const shownTickDays = new Set<number>()
      points = list.map((p) => {
        const cn = p.by_currency.CNY ?? 0
        const us = p.by_currency.USD ?? 0
        const tick = axisTickDays.has(p.day) && !shownTickDays.has(p.day)
        if (tick) shownTickDays.add(p.day)
        return {
          day: p.day,
          label: p.date.slice(5),
          cn,
          us,
          totalVal: pointVal(cn, us),
          isForecast: p.is_forecast,
          showTick: tick,
        }
      })
    } else {
      const fallbackDays = Array.from(new Set<number>([...axisTickDays, todayDay])).sort((a, b) => a - b)
      points = fallbackDays.map((d) => {
        const isForecast = d > todayDay
        const ratio = isForecast
          ? (d - todayDay) / Math.max(1, monthDays - todayDay)
          : d / Math.max(1, todayDay)
        const cn = isForecast ? cnyActual + (cnyPred - cnyActual) * ratio : cnyActual * ratio
        const us = isForecast ? usdActual + (usdPred - usdActual) * ratio : usdActual * ratio
        return {
          day: d,
          label: fmtDayLabel(d),
          cn,
          us,
          totalVal: pointVal(cn, us),
          isForecast,
          showTick: axisTickDays.has(d),
        }
      })
    }
    const splitIdx = Math.max(
      0,
      points.reduce((last, p, i) => (!p.isForecast ? i : last), 0),
    )
    const rawCostMax = Math.max(...points.map((p) => p.totalVal), 0)
    const costStep = niceAxisStep(rawCostMax, 3, 1.25)
    const maxCurve = costStep * 3

    return {
      hasCost,
      hasCNY,
      hasUSD,
      axisPrefix,
      cnyActual,
      cnyPred,
      cnyPrepaid,
      usdActual,
      usdPred,
      usdPrepaid,
      usdPayable,
      waivedAccounts,
      waivedUsdSaved,
      cnCount,
      intlCount,
      cutoffBadge,
      totalPayableCNY,
      remainDays,
      monthDays,
      points,
      splitIdx,
      maxCurve,
    }
  }, [costSnap, servers, overview.month_days, overview.today, usdToCny, convertUSD])

  const formatCostMix = (cn: number, us: number) => {
    if (convertUSD) return `¥${(cn + us * usdToCny).toFixed(2)}`
    if (costData.hasCNY && costData.hasUSD) return `¥${cn.toFixed(2)} + $${us.toFixed(2)}`
    if (costData.hasUSD) return `$${us.toFixed(2)}`
    return `¥${cn.toFixed(2)}`
  }
  const formatUsdCell = (usd: number) =>
    convertUSD ? `¥${(usd * usdToCny).toFixed(2)}` : `$${usd.toFixed(2)}`

  // ---- 渲染左侧流量堆叠图 SVG ----
  const renderTrafficSvg = () => {
    const { labels, days, showTick, n, layers, maxVal, isDelta } = trafficChart
    const W = 680
    const H = 122
    const padL = 38
    const padR = 18
    const padT = 10
    const padB = 20
    const plotW = W - padL - padR
    const plotH = H - padT - padB
    const hasDayScale = !isDelta && days.length === n && n >= 2 && days[n - 1] > days[0]
    const minDay = hasDayScale ? days[0] : 0
    const maxDay = hasDayScale ? days[n - 1] : Math.max(1, n - 1)
    const xPos = (i: number) => {
      if (n <= 1) return padL + plotW / 2
      if (hasDayScale) return padL + ((days[i] - minDay) / Math.max(1, maxDay - minDay)) * plotW
      return padL + (i / (n - 1)) * plotW
    }
    const yPos = (v: number) => padT + plotH - (v / maxVal) * plotH

    // 从下往上堆叠：把排在后面的汇总/低用量层放底层，Top 1 放最顶层；
    // 这样曲线从上到下的颜色顺序与悬停提示框从上到下的圆点顺序完全一一对应。
    const cumulative = new Array(n).fill(0)
    const builtLayers = [...layers].reverse().map((l) => {
      const prev = [...cumulative]
      const topPts: [number, number][] = []
      const botPts: [number, number][] = []
      for (let i = 0; i < n; i++) {
        cumulative[i] += l.data[i] ?? 0
        topPts.push([xPos(i), yPos(cumulative[i])])
        botPts.push([xPos(i), yPos(prev[i])])
      }
      return { ...l, topPts, botPts }
    })

    return (
      <svg className="chart-svg" viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none">
        <defs>
          {builtLayers.map((l, idx) => (
            <linearGradient key={idx} id={`tr-grad-${idx}`} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor={l.color} stopOpacity="0.12" />
              <stop offset="100%" stopColor={l.color} stopOpacity="0.01" />
            </linearGradient>
          ))}
        </defs>
        {[0, 1, 2, 3].map((t) => {
          const val = (maxVal / 3) * t
          const y = yPos(val)
          return (
            <g key={t}>
              <line
                x1={padL}
                y1={y}
                x2={W - padR}
                y2={y}
                stroke="var(--border-hairline)"
                strokeDasharray={t === 0 ? undefined : '3 4'}
                strokeWidth={1}
              />
              <text
                x={padL - 7}
                y={y + 3.5}
                textAnchor="end"
                fill="var(--text-muted)"
                fontSize={10.5}
                className="mono"
              >
                {fmtAxisTick(val)}
              </text>
            </g>
          )
        })}
        {trafficReady && builtLayers.map((layer, idx) => {
          const topD = smoothPath(layer.topPts)
          const botD = smoothPath([...layer.botPts].reverse()).replace(/^M/, 'L')
          return (
            <g key={idx}>
              <path d={`${topD} ${botD} Z`} fill={`url(#tr-grad-${idx})`} />
              <path
                d={topD}
                fill="none"
                stroke={layer.color}
                strokeWidth={2}
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            </g>
          )
        })}
        {labels.map((lb, idx) =>
          showTick[idx] ? (
            <text
              key={idx}
              x={xPos(idx)}
              y={H - 4}
              textAnchor="middle"
              fill="var(--text-muted)"
              fontSize={10.5}
              className="mono"
            >
              {lb}
            </text>
          ) : null,
        )}
        {trafficHover && trafficHover.idx < n && (
          <g pointerEvents="none">
            <line
              x1={trafficHover.svgX}
              y1={padT}
              x2={trafficHover.svgX}
              y2={padT + plotH}
              stroke="var(--accent)"
              strokeWidth={1.2}
              strokeDasharray="3 3"
            />
            {builtLayers.map((layer, idx) => {
              const pt = layer.topPts[trafficHover.idx]
              if (!pt) return null
              return (
                <circle
                  key={idx}
                  cx={pt[0]}
                  cy={pt[1]}
                  r={3.5}
                  fill={layer.color}
                  stroke="var(--bg-surface)"
                  strokeWidth={1.6}
                />
              )
            })}
          </g>
        )}
        {labels.map((_, idx) => {
          const cx = xPos(idx)
          const left = idx === 0 ? padL : (xPos(idx - 1) + cx) / 2
          const right = idx === n - 1 ? W - padR : (cx + xPos(idx + 1)) / 2
          return (
            <rect
              key={idx}
              x={left}
              y={padT}
              width={Math.max(right - left, 6)}
              height={plotH}
              fill="transparent"
              onMouseEnter={() => setTrafficHover({ idx, svgX: cx })}
              onMouseLeave={() => setTrafficHover(null)}
            />
          )
        })}
      </svg>
    )
  }

  // ---- 渲染右侧费用预测图 SVG ----
  const renderCostSvg = () => {
    const { points, splitIdx, maxCurve, monthDays, axisPrefix } = costData
    const n = points.length
    if (n < 2) return null
    const W = 520
    const H = 122
    const padL = 42
    const padR = 14
    const padT = 10
    const padB = 20
    const plotW = W - padL - padR
    const plotH = H - padT - padB
    const xPos = (i: number) =>
      padL + ((points[i].day - 1) / Math.max(1, monthDays - 1)) * plotW
    const yPos = (v: number) => padT + plotH - (v / maxCurve) * plotH
    const roseCol = isDark ? '#FDA4AF' : isAnimal ? '#E05A5A' : '#F43F5E'
    const amberCol = isAnimal
      ? isDark
        ? '#FFCA63'
        : '#F7A640'
      : isDark
        ? '#FBBF24'
        : '#F59E0B'

    const actualPts: [number, number][] = points
      .slice(0, splitIdx + 1)
      .map((p, i) => [xPos(i), yPos(p.totalVal)])
    const forecastPts: [number, number][] = points
      .slice(splitIdx)
      .map((p, i) => [xPos(splitIdx + i), yPos(p.totalVal)])

    const actualLine = smoothPath(actualPts)
    const actualArea =
      actualPts.length >= 2
        ? `${actualLine} L${actualPts[actualPts.length - 1][0].toFixed(1)},${(padT + plotH).toFixed(1)} L${actualPts[0][0].toFixed(1)},${(padT + plotH).toFixed(1)} Z`
        : ''
    const forecastLine = smoothPath(forecastPts)
    const forecastArea =
      forecastPts.length >= 2
        ? `${forecastLine} L${forecastPts[forecastPts.length - 1][0].toFixed(1)},${(padT + plotH).toFixed(1)} L${forecastPts[0][0].toFixed(1)},${(padT + plotH).toFixed(1)} Z`
        : ''

    const splitX = xPos(splitIdx)
    const splitY = yPos(points[splitIdx].totalVal)
    const endX = xPos(n - 1)
    const endY = yPos(points[n - 1].totalVal)
    const hasEndLabel = n - 1 > splitIdx
    // 月末最后一天（如 31 日当天仍有剩余小时未出账）：已出点与月末预测点落在同一横坐标，
    // 不把红黄两个圆点叠在一起，只留一枚精致的琥珀终点光晕，避免重影和悬停死区。
    const sameEndX = hasEndLabel && Math.abs(endX - splitX) < 1

    return (
      <svg className="chart-svg" viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none">
        <defs>
          <linearGradient id="dash-cost-act" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor={roseCol} stopOpacity="0.12" />
            <stop offset="100%" stopColor={roseCol} stopOpacity="0.01" />
          </linearGradient>
          <linearGradient id="dash-cost-pred" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor={amberCol} stopOpacity="0.11" />
            <stop offset="100%" stopColor={amberCol} stopOpacity="0.01" />
          </linearGradient>
        </defs>
        {[0, 1, 2, 3].map((t) => {
          const val = (maxCurve / 3) * t
          const y = yPos(val)
          return (
            <g key={t}>
              <line
                x1={padL}
                y1={y}
                x2={W - padR}
                y2={y}
                stroke="var(--border-hairline)"
                strokeDasharray={t === 0 ? undefined : '3 4'}
                strokeWidth={1}
              />
              <text
                x={padL - 7}
                y={y + 3.5}
                textAnchor="end"
                fill="var(--text-muted)"
                fontSize={10.5}
                className="mono"
              >
                {axisPrefix}{fmtAxisTick(val)}
              </text>
            </g>
          )
        })}
        {costReady && (
          <>
            {actualArea && <path d={actualArea} fill="url(#dash-cost-act)" />}
            {forecastArea && <path d={forecastArea} fill="url(#dash-cost-pred)" />}
            {actualLine && (
              <path d={actualLine} fill="none" stroke={roseCol} strokeWidth={2.2} strokeLinecap="round" />
            )}
            {forecastLine && (
              <path
                d={forecastLine}
                fill="none"
                stroke={amberCol}
                strokeWidth={2.2}
                strokeDasharray="5 4"
                strokeLinecap="round"
              />
            )}
            <line
              x1={splitX}
              y1={Math.min(padT + plotH, (sameEndX ? endY : splitY) + 3.5)}
              x2={splitX}
              y2={padT + plotH}
              stroke="var(--border-strong)"
              strokeDasharray="3 3"
              strokeWidth={1.1}
            />
            {!sameEndX && (
              <circle cx={splitX} cy={splitY} r={2.8} fill="var(--bg-surface)" stroke={roseCol} strokeWidth={1.8} />
            )}
            {hasEndLabel && (
              <>
                <circle cx={endX} cy={endY} r={6.5} fill={amberCol} fillOpacity={0.18} />
                <circle cx={endX} cy={endY} r={3.6} fill={amberCol} stroke="var(--bg-surface)" strokeWidth={1.8} />
              </>
            )}
          </>
        )}
        {points.map((p, idx) =>
          p.showTick ? (
            <text
              key={`${p.day}-${p.isForecast ? 'fc' : 'act'}`}
              x={xPos(idx)}
              y={H - 4}
              textAnchor="middle"
              fill={p.day === monthDays ? roseCol : 'var(--text-muted)'}
              fontSize={10}
              fontWeight={p.day === monthDays ? 600 : 400}
              className="mono"
            >
              {p.day}日
            </text>
          ) : null,
        )}
        {costHover && costHover.idx < n && (
          <line
            x1={costHover.svgX}
            y1={padT}
            x2={costHover.svgX}
            y2={padT + plotH}
            stroke={roseCol}
            strokeWidth={1.2}
            strokeDasharray="3 3"
          />
        )}
        {points.map((p, idx) => {
          if (sameEndX && idx === splitIdx) return null
          const cx = xPos(idx)
          const prevIdx = sameEndX && idx === n - 1 ? splitIdx - 1 : idx - 1
          const left = prevIdx < 0 ? padL : (xPos(prevIdx) + cx) / 2
          const right = idx === n - 1 ? W - padR : (cx + xPos(idx + 1)) / 2
          return (
            <rect
              key={`${p.day}-${p.isForecast ? 'fc' : 'act'}`}
              x={left}
              y={padT}
              width={Math.max(right - left, 4)}
              height={plotH}
              fill="transparent"
              onMouseEnter={() => setCostHover({ idx, svgX: cx })}
              onMouseLeave={() => setCostHover(null)}
            />
          )
        })}
      </svg>
    )
  }

  return (
    <>
      <div className="page-head dash-page-head">
        <div className="dash-head-inline">
          <h1>总览</h1>
          <span className="dash-head-time mono">
            当前 {overview.timezone} · {overview.now_label}
          </span>
        </div>
        <div className="page-actions">
          <button
            type="button"
            className={`unified-pill${
              !overview.dns.enabled
                ? ' is-muted'
                : overview.dns.records.some((r) => r.state === 'error')
                  ? ' is-warn'
                  : ''
            }`}
            onClick={() => onNavigate('dns')}
            title="前往 DDNS 解析管理"
          >
            <Globe2 size={13} />
            <span>
              {overview.dns.enabled ? `DNS ${overview.dns.records.length} 条记录` : 'DNS 关闭'}
            </span>
          </button>
          <button
            type="button"
            className={`unified-pill${overview.notifications.enabled === false ? ' is-muted' : ''}`}
            onClick={() => onNavigate('notify')}
            title="前往事件报告与通知渠道"
          >
            <BellRing size={13} />
            <span>
              {overview.notifications.enabled === false
                ? '通知关闭'
                : overview.notifications.channels.length > 0
                  ? `${overview.notifications.channels.join(' / ')} 在线`
                  : '未配置通知'}
            </span>
          </button>
        </div>
      </div>

      {/* 手机端（≤768px）精简 A1 双列对称卡片：点击流量跳实例管理，点击费用跳费用分析 */}
      {(() => {
        const mobileCostText =
          costData.hasCNY && costData.usdPayable > 0
            ? `¥${costData.cnyPred.toFixed(2)}+$${costData.usdPayable.toFixed(2)}`
            : costData.hasCNY
              ? `¥${costData.cnyPred.toFixed(2)}`
              : costData.hasUSD
                ? `$${costData.usdPayable.toFixed(2)}`
                : '¥0.00'
        const mobileCostCompact = mobileCostText.length > 9
        const costBadge =
          costSnap?.billing_enabled === false
            ? { cls: 'is-gray', text: '已关闭' }
            : costData.hasUSD && costData.waivedAccounts > 0 && costData.usdPayable === 0
              ? { cls: 'is-green', text: '$ 全免' }
              : costData.hasUSD && costData.waivedAccounts > 0 && costData.usdPayable > 0
                ? { cls: 'is-amber', text: '$ 减免' }
                : costData.hasUSD && costData.usdPayable > 0
                  ? { cls: 'is-red', text: '$ 实付' }
                  : { cls: 'is-gray', text: `余 ${costData.remainDays} 天` }
        const mobileActualMix =
          costData.hasCNY && costData.hasUSD
            ? `¥${costData.cnyActual.toFixed(2)}+$${costData.usdActual.toFixed(2)}`
            : costData.hasUSD
              ? `$${costData.usdActual.toFixed(2)}`
              : `¥${costData.cnyActual.toFixed(2)}`
        return (
          <section className="mobile-kpi-grid" aria-label="移动端总览摘要">
            <button
              type="button"
              className="card mobile-kpi-card"
              onClick={() => onNavigate('servers')}
              title="前往实例管理"
            >
              <div className="mobile-kpi-head">
                <span className="mobile-kpi-title">本月流量</span>
                <span className="mobile-kpi-badge is-blue mono">{totalPct}%</span>
              </div>
              <div className="mobile-kpi-val mono" style={{ color: trafficNumColor }}>
                {totalTraffic.toFixed(2)}
                <span className="mobile-kpi-unit">GB</span>
              </div>
              <div className="mobile-kpi-foot mono">
                <span>/ {totalQuota} GB</span>
                <span>
                  {running}/{servers.length} 运行
                </span>
              </div>
            </button>

            <button
              type="button"
              className="card mobile-kpi-card"
              onClick={() => onNavigate('cost')}
              title="前往费用分析"
            >
              <div className="mobile-kpi-head">
                <span className="mobile-kpi-title">费用预测</span>
                <span className={`mobile-kpi-badge ${costBadge.cls}`}>{costBadge.text}</span>
              </div>
              <div
                className={`mobile-kpi-val is-rose mono${mobileCostCompact ? ' is-compact' : ''}`}
              >
                {mobileCostText}
              </div>
              <div className="mobile-kpi-foot mono">
                <span className="mobile-kpi-ellipsis">已出 {mobileActualMix}</span>
              </div>
            </button>
          </section>
        )
      })()}

      {/* 7:5 流量全景 & 费用分析（含免单说明）大卡片 */}
      <section className="telemetry-grid">
        <div className="card deck-card has-animal-ribbon">
          <div className="animal-ribbon skin-animal-only" aria-hidden="true">
            <Activity size={14} strokeWidth={2.4} />
            <span>流量全景</span>
          </div>
          <div className="deck-top">
            <div>
              <div className="deck-title-row skin-classic-only">
                <span className="deck-title">流量全景</span>
                <span className="chip-subtle mono">{totalPct}% 已用</span>
                {trafficChart.isDelta ? (
                  <span className="chip-subtle mono hide-mobile">
                    {trafficChart.hasHistory
                      ? `${chartRange === '24h' ? '24H' : '近7天'} +${trafficChart.periodTotal.toFixed(2)}G`
                      : '采样积累中'}
                  </span>
                ) : (
                  trafficChart.aggregated && (
                    <span className="hide-mobile" style={{ fontSize: 11, color: 'var(--text-muted)' }}>
                      Top 4 + 其余聚合
                    </span>
                  )
                )}
              </div>
              <div className="hero-metric-line">
                <span className="hero-num mono" style={{ color: trafficNumColor }}>
                  {totalTraffic.toFixed(2)}
                  <span className="hero-unit">GB</span>
                </span>
                <span className="chip-subtle mono skin-animal-only">{totalPct}% 已用</span>
                <span className="hero-quota mono skin-classic-only">
                  / {totalQuota} GB<span className="hide-xs"> 总额度（{servers.length} 台实例）</span>
                </span>
              </div>
              <div className="hero-sub-lines mono skin-animal-only">
                <span>
                  / {totalQuota} GB<span className="hide-xs"> 总额度（{servers.length} 台实例）</span>
                  {trafficChart.isDelta
                    ? trafficChart.hasHistory
                      ? ` · ${chartRange === '24h' ? '24H' : '近7天'} +${trafficChart.periodTotal.toFixed(2)}G`
                      : ' · 采样积累中'
                    : trafficChart.aggregated
                      ? ' · Top 4 + 其余聚合'
                      : ''}
                </span>
              </div>
            </div>
            <div className="deck-controls">
              <div className="deck-seg" role="tablist" aria-label="流量时间跨度">
                {(
                  [
                    ['24h', '24H'],
                    ['7d', '7天'],
                    ['month', '本月'],
                  ] as const
                ).map(([k, label]) => (
                  <button
                    key={k}
                    type="button"
                    role="tab"
                    aria-selected={chartRange === k}
                    className={`deck-seg-btn${chartRange === k ? ' active' : ''}`}
                    onClick={() => {
                      setTrafficHover(null)
                      setChartRange(k)
                    }}
                  >
                    {label}
                  </button>
                ))}
              </div>
            </div>
          </div>

          <div className="chart-stage" ref={trafficStageRef}>
            {peakServer && (
              <div className="chart-safety-tag mono">
                <span className="chart-dot" style={{ background: peakTone }} />
                <span>
                  单台最高 {peakServer.label} {peakUsed.toFixed(1)}G ·{' '}
                  {peakBuffer >= 0
                    ? `距 ${peakThreshold}G 余 ${peakBuffer.toFixed(1)}G`
                    : `已超阈值 ${(-peakBuffer).toFixed(1)}G`}
                </span>
              </div>
            )}
            {renderTrafficSvg()}
            {trafficHover && trafficHover.idx < trafficChart.n && (() => {
              const stageW = trafficStageRef.current?.clientWidth ?? 560
              const rawLeft =
                trafficHover.svgX / 680 > 0.56
                  ? (trafficHover.svgX / 680) * stageW - 216
                  : (trafficHover.svgX / 680) * stageW + 12
              const clampedLeft = Math.min(Math.max(8, rawLeft), Math.max(8, stageW - 224))
              const rows = trafficChart.layers.map((l) => ({
                name: l.name,
                color: l.color,
                val: Math.round((l.data[trafficHover.idx] ?? 0) * 100) / 100,
              }))
              const sumVal = Math.round(rows.reduce((s, r) => s + r.val, 0) * 100) / 100
              return (
              <div
                className="chart-tooltip"
                style={{ top: 10, left: clampedLeft }}
              >
                <div className="tooltip-time">
                  <span>
                    {trafficChart.labels[trafficHover.idx]}
                    {trafficChart.isDelta ? ' · 区间增量' : ' · 月度累计'}
                  </span>
                  <span className="mono" style={{ color: 'var(--accent)' }}>
                    {trafficChart.isDelta ? '+' : '合计 '}
                    {sumVal.toFixed(2)} GB
                  </span>
                </div>
                {rows.map((r, idx) => (
                  <div className="tooltip-row" key={idx}>
                    <span className="tooltip-name">
                      <span className="chart-dot" style={{ background: r.color }} />
                      {r.name}
                    </span>
                    <span className="mono" style={{ fontWeight: 600, color: 'var(--text-primary)' }}>
                      {r.val.toFixed(2)} GB
                    </span>
                  </div>
                ))}
              </div>
              )
            })()}
          </div>

          <div className="tray-wrapper">
            <div className="host-mini-grid">
              <button
                type="button"
                className="host-mini-card"
                style={{ '--hc-color': 'var(--accent)' } as React.CSSProperties}
                title="前往实例管理"
                onClick={() => onNavigate('servers')}
              >
                <div className="host-mini-top">
                  <span className="host-mini-label">所有实例</span>
                  <span className="host-mini-ico">
                    <ServerIcon size={13} />
                  </span>
                </div>
                <div className="host-mini-bottom">
                  <span className="host-mini-val mono">
                    {servers.length}
                    <span className="host-mini-unit">台</span>
                  </span>
                  <span className="host-mini-sub">
                    {running} 运行 · {servers.length - running} 停机
                  </span>
                </div>
              </button>
              <button
                type="button"
                className="host-mini-card"
                style={{ '--hc-color': 'var(--violet)' } as React.CSSProperties}
                title="前往单机保活"
                onClick={() => onNavigate('keepalive')}
              >
                <div className="host-mini-top">
                  <span className="host-mini-label">单机保活</span>
                  <span className="host-mini-ico">
                    <HeartPulse size={13} />
                  </span>
                </div>
                <div className="host-mini-bottom">
                  <span className="host-mini-val mono">
                    {overview.keepalives.length}
                    <span className="host-mini-unit">台</span>
                  </span>
                  <span className="host-mini-sub">
                    {overview.keepalives.length ? `${activeKeepalives} 个运行中` : '未配置'}
                  </span>
                </div>
              </button>
              <button
                type="button"
                className="host-mini-card"
                style={{ '--hc-color': 'var(--green)' } as React.CSSProperties}
                title="前往联合换班"
                onClick={() => onNavigate('shift')}
              >
                <div className="host-mini-top">
                  <span className="host-mini-label">联合换班</span>
                  <span className="host-mini-ico">
                    <Repeat size={13} />
                  </span>
                </div>
                <div className="host-mini-bottom">
                  <span className="host-mini-val mono">
                    {overview.groups.length}
                    <span className="host-mini-unit">组</span>
                  </span>
                  <span className="host-mini-sub">
                    {overview.groups.length ? `${activeShifts} 组启用` : '未配置'}
                  </span>
                </div>
              </button>
              <button
                type="button"
                className="host-mini-card"
                style={{ '--hc-color': 'var(--blue)' } as React.CSSProperties}
                title="前往流量均衡"
                onClick={() => onNavigate('balance')}
              >
                <div className="host-mini-top">
                  <span className="host-mini-label">流量均衡</span>
                  <span className="host-mini-ico">
                    <Scale size={13} />
                  </span>
                </div>
                <div className="host-mini-bottom">
                  <span className="host-mini-val mono">
                    {balanceGroups.length}
                    <span className="host-mini-unit">组</span>
                  </span>
                  <span className="host-mini-sub">
                    {balanceGroups.length ? `${activeBalances.length} 组启用` : '未配置'}
                  </span>
                </div>
              </button>
            </div>
          </div>
        </div>

        <div className="card deck-card has-animal-ribbon">
          <div className="animal-ribbon is-honey skin-animal-only" aria-hidden="true">
            <Banknote size={14} strokeWidth={2.3} />
            <span>费用预测</span>
          </div>
          <div className="deck-top">
            <div>
              <div className="deck-title-row skin-classic-only">
                <span className="deck-title">费用预测</span>
                <span className="chip-subtle mono">{costData.cutoffBadge}</span>
              </div>
              <div className="hero-metric-line">
                <span className="hero-num is-rose mono">
                  {convertUSD
                    ? `¥${costData.totalPayableCNY.toFixed(2)}`
                    : costData.hasCNY && costData.usdPayable > 0
                      ? `¥${costData.cnyPred.toFixed(2)} + $${costData.usdPayable.toFixed(2)}`
                      : costData.hasCNY
                        ? `¥${costData.cnyPred.toFixed(2)}`
                        : costData.hasUSD
                          ? `$${costData.usdPayable.toFixed(2)}`
                          : '¥0.00'}
                </span>
                <span className="chip-subtle mono skin-animal-only">{costData.cutoffBadge}</span>
                <span className="hero-quota skin-classic-only">（预测本月实付）</span>
              </div>
              <div className="hero-sub-lines mono">
                <span>
                  <span className="skin-animal-only">（预测本月实付） · </span>
                  {costData.points[costData.splitIdx]
                    ? `${costData.points[costData.splitIdx].day}日 `
                    : ''}
                  已出 {formatCostMix(costData.cnyActual, costData.usdActual)}
                  <span className="hide-xs"> · 余 {costData.remainDays} 天</span>
                </span>
              </div>
            </div>
            <div className="deck-controls">
              {costData.hasUSD ? (
                <>
                  <span className="deck-fx-tag mono" title={fxTitle}>
                    1$ = ¥{usdToCny.toFixed(2)}
                  </span>
                  <button
                    type="button"
                    className={`deck-toggle-btn${convertUSD ? ' active' : ''}`}
                    onClick={() => setConvertUSD((v) => !v)}
                    title={fxTitle}
                  >
                    {convertUSD ? '✓ 折合 ¥' : '折合 ¥'}
                  </button>
                </>
              ) : (
                <button
                  type="button"
                  className="deck-toggle-btn"
                  onClick={() => onNavigate('cost')}
                >
                  详情 ↗
                </button>
              )}
            </div>
          </div>

          <div className="chart-stage" ref={costStageRef}>
            {costReady && costData.points.length - 1 > costData.splitIdx && (() => {
              const endPt = costData.points[costData.points.length - 1]
              const endY = 10 + 92 - (endPt.totalVal / costData.maxCurve) * 92
              const bottomPx = Math.min(98, Math.max(28, Math.round(122 - endY + 10)))
              return (
                <div className="cost-end-label" style={{ bottom: bottomPx }}>
                  预测 <span className="mono">{formatCostMix(endPt.cn, endPt.us)}</span>
                </div>
              )
            })()}
            {renderCostSvg()}
            {costHover && costData.points[costHover.idx] && (() => {
              const pt = costData.points[costHover.idx]
              const stageW = costStageRef.current?.clientWidth ?? 420
              const rawLeft =
                costHover.svgX / 520 > 0.52
                  ? (costHover.svgX / 520) * stageW - 216
                  : (costHover.svgX / 520) * stageW + 12
              const clampedLeft = Math.min(Math.max(8, rawLeft), Math.max(8, stageW - 224))
              return (
              <div
                className="chart-tooltip"
                style={{ top: 10, left: clampedLeft }}
              >
                <div className="tooltip-time">
                  <span>
                    {pt.label} · {pt.isForecast ? '月末预测' : '账单已出'}
                  </span>
                  <span className="mono" style={{ color: 'var(--craft-rose)' }}>
                    {formatCostMix(pt.cn, pt.us)}
                  </span>
                </div>
                {costData.hasCNY && (
                  <div className="tooltip-row">
                    <span className="tooltip-name">
                      <span className="chart-dot" style={{ background: 'var(--green)' }} />
                      中国站（{costData.cnCount} 台）
                    </span>
                    <span className="mono" style={{ fontWeight: 600, color: 'var(--text-primary)' }}>
                      ¥{costData.points[costHover.idx].cn.toFixed(2)}
                    </span>
                  </div>
                )}
                {costData.hasUSD && (
                  <div className="tooltip-row">
                    <span className="tooltip-name">
                      <span className="chart-dot" style={{ background: 'var(--craft-sky)' }} />
                      <span>
                        国际站（{costData.intlCount} 台 ·{' '}
                        {costData.waivedAccounts > 0 && costData.usdPayable === 0 ? (
                          <span style={{ color: 'var(--green)', fontWeight: 550 }}>全部免单</span>
                        ) : costData.waivedAccounts > 0 && costData.usdPayable > 0 ? (
                          <span style={{ color: 'var(--amber)', fontWeight: 550 }}>部分免单</span>
                        ) : costData.usdPayable > 0 ? (
                          <span style={{ color: 'var(--red)', fontWeight: 550 }}>按量实付</span>
                        ) : (
                          '按量实付'
                        )}
                        ）
                      </span>
                    </span>
                    <span className="mono" style={{ fontWeight: 600, color: 'var(--text-primary)' }}>
                      {convertUSD
                        ? `¥${(costData.points[costHover.idx].us * usdToCny).toFixed(2)} ($${costData.points[costHover.idx].us.toFixed(2)})`
                        : `$${costData.points[costHover.idx].us.toFixed(2)}`}
                    </span>
                  </div>
                )}
              </div>
              )
            })()}
          </div>

          <div className="tray-wrapper">
            <div className="cost-strip-tray">
              <button
                type="button"
                className="cost-strip"
                onClick={() => onNavigate('cost')}
                title="点击进入费用分析详情"
              >
                <div className="cost-strip-top">
                  <span className="cost-strip-name">
                    <span className="chart-dot" style={{ background: 'var(--green)' }} />
                    <span>中国站<span className="hide-xs"> (CNY)</span></span>
                  </span>
                  <span className="cost-strip-act mono">
                    {costData.hasCNY ? `已出 ¥${costData.cnyActual.toFixed(2)}` : '无实例'}
                  </span>
                </div>
                <div className="cost-strip-nums mono">
                  <span className="cost-strip-pred">
                    {costData.hasCNY ? `预测 ¥${costData.cnyPred.toFixed(2)}` : '—'}
                  </span>
                  <span
                    className="cost-strip-act"
                    title={
                      costData.cnyPrepaid > 1e-4
                        ? `本月含包年包月一次性预付 ¥${costData.cnyPrepaid.toFixed(2)}，按量部分预测 ¥${Math.max(0, costData.cnyPred - costData.cnyPrepaid).toFixed(2)}`
                        : undefined
                    }
                  >
                    {!costData.hasCNY
                      ? '未接入'
                      : costData.cnyPrepaid > 1e-4
                        ? `含预付 ¥${costData.cnyPrepaid.toFixed(2)}`
                        : '按量实付'}
                  </span>
                </div>
              </button>
              <button
                type="button"
                className="cost-strip"
                onClick={() => onNavigate('cost')}
                title="国际站单账号整月账单 < $0.50 免收，点击查看详情"
              >
                <div className="cost-strip-top">
                  <span className="cost-strip-name">
                    <span className="chart-dot" style={{ background: 'var(--craft-sky)' }} />
                    <span>国际站<span className="hide-xs"> ({convertUSD ? 'CNY' : 'USD'})</span></span>
                  </span>
                  <span className="cost-strip-act mono">
                    {costData.hasUSD ? `已出 ${formatUsdCell(costData.usdActual)}` : '无实例'}
                  </span>
                </div>
                <div className="cost-strip-nums mono">
                  <span className="cost-strip-pred">
                    {costData.hasUSD ? `预测 ${formatUsdCell(costData.usdPred)}` : '—'}
                  </span>
                  {costData.hasUSD && costData.waivedAccounts > 0 && costData.usdPayable === 0 ? (
                    <span
                      className="cost-strip-act is-waiver"
                      title="国际站全部账号整月预测低于 $0.50 免收"
                    >
                      全部免单
                    </span>
                  ) : costData.hasUSD && costData.waivedAccounts > 0 && costData.usdPayable > 0 ? (
                    <span
                      className="cost-strip-act is-partial"
                      title={`部分国际站账号超过 $0.50 免单线，预测实付 ${formatUsdCell(costData.usdPayable)}（另 ${costData.waivedAccounts} 个账号免单）`}
                    >
                      部分免单
                    </span>
                  ) : costData.hasUSD && costData.usdPrepaid > 1e-4 ? (
                    <span
                      className="cost-strip-act"
                      title={`本月含包年包月一次性预付 ${formatUsdCell(costData.usdPrepaid)}`}
                    >
                      含预付 {formatUsdCell(costData.usdPrepaid)}
                    </span>
                  ) : costData.hasUSD && costData.usdPayable > 0 ? (
                    <span
                      className="cost-strip-act is-over"
                      title="国际站账号整月预测已超过 $0.50 免单线，需按量实付"
                    >
                      按量实付
                    </span>
                  ) : costData.hasUSD ? (
                    <span className="cost-strip-act">按量实付</span>
                  ) : (
                    <span className="cost-strip-act">未接入</span>
                  )}
                </div>
              </button>
            </div>
          </div>
        </div>
      </section>

      {/* 实例状态表格 */}
      <div className="section">
        <div className="dash-section-head">
          <div className="dash-section-left">
            <span className="dash-section-dot is-instances" />
            <span className="dash-section-title">实例状态</span>
            <span className="dash-section-desc">
              全部 {servers.length} 台实例的在线状态、归属、费用与流量（点击查看详情）
            </span>
          </div>
          <button
            type="button"
            className="dash-section-link"
            title="前往实例管理"
            onClick={() => onNavigate('servers')}
          >
            <span>实例管理</span>
            <ArrowRight size={13} />
          </button>
        </div>

        {servers.length === 0 ? (
          <div className="card">
            <Empty icon={<ServerIcon size={20} />} title="还没有实例">
              去「实例管理」添加阿里云账号与 ECS 实例后，这里会展示每台的状态。
            </Empty>
          </div>
        ) : (
          <div className="card inst-list">
            <table className="inst-table">
              <colgroup>
                <col style={{ width: '12%' }} />
                <col style={{ width: '15%' }} />
                <col style={{ width: '13%' }} />
                <col style={{ width: '15%' }} />
                <col style={{ width: '19%' }} />
                <col style={{ width: '12%' }} />
                <col style={{ width: '14%' }} />
              </colgroup>
              <thead>
                <tr>
                  <th>状态</th>
                  <th>实例</th>
                  <th>地域</th>
                  <th>IP</th>
                  <th>归属</th>
                  <th>费用</th>
                  <th>流量</th>
                </tr>
              </thead>
              <tbody>
                {servers.map((server) => {
                  const isRun = server.instance_status === 'Running'
                  const owner = server.managed ?? null
                  const dutyOf = overview.groups.find((g) => g.duty_server_id === server.id)
                  const dutyBalance = balanceGroups.find((g) => g.duty_server_id === server.id)
                  return (
                    <tr
                      key={server.id}
                      className={`is-clickable${isRun ? ' is-live' : ''}`}
                      onClick={() => onSelectServer(server)}
                    >
                      <td data-label="状态">
                        <Badge tone={statusTone(server.instance_status)} pulse={isRun}>
                          {statusLabel(server.instance_status)}
                        </Badge>
                      </td>
                      <td data-label="实例">
                        <div className="inst-main">
                          <div className="inst-name-line">
                            <span className="inst-name" title={server.label}>
                              {server.label}
                            </span>
                          </div>
                          <span className="inst-id" title={`实例 ID：${mask.id(server.instance_id)}`}>
                            {mask.id(server.instance_id)}
                          </span>
                        </div>
                      </td>
                      <td data-label="地域">
                        <span className="inst-region" title={server.region_id}>
                          <MapPin size={11} />
                          <span className="inst-region-text">{regionLabel(server.region_id)}</span>
                        </span>
                      </td>
                      <td data-label="IP">
                        <span className="addr-chip">
                          {server.public_ip ? mask.ip(server.public_ip) : '无公网 IP'}
                        </span>
                      </td>
                      <td data-label="归属">
                        <div className="inst-owner-line">
                          <span
                            className={`inst-owner${owner ? '' : ' is-idle'}`}
                            title={ownerLabel(owner)}
                          >
                            <OwnerIcon kind={ownerIcon(owner)} size={12} />
                            <span className="inst-owner-text">
                              {owner ? ownerBase(owner) : ownerLabel(null)}
                              {owner && !owner.active && <i> · 已暂停</i>}
                            </span>
                          </span>
                          {dutyOf && <span className="duty-tag">当班</span>}
                          {dutyBalance && <span className="duty-tag duty-tag-balance">当班</span>}
                        </div>
                      </td>
                      <td data-label="费用">
                        <div className="inst-cost">
                          <span title="本月消费">
                            <em>本月</em>
                            {money(server.billing.monthly_cost, server.billing.currency)}
                          </span>
                          <span title="账户余额">
                            <em>余额</em>
                            {money(server.billing.balance, server.billing.currency)}
                          </span>
                        </div>
                      </td>
                      <td data-label="流量">
                        <div className="inst-flow">
                          <Meter
                            used={server.traffic_used}
                            quota={server.quota_gb}
                            threshold={server.threshold_gb}
                            region={server.region_id}
                            compact
                          />
                        </div>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* 最近事件 */}
      <div className="section">
        <div className="dash-section-head">
          <div className="dash-section-left">
            <span className="dash-section-dot is-events" />
            <span className="dash-section-title">最近事件</span>
            <span className="dash-section-desc">换班、故障转移、熔断、保活与手动操作（点击查看详情）</span>
          </div>
          <button
            type="button"
            className="dash-section-link"
            title="前往事件报告"
            onClick={() => onNavigate('notify')}
          >
            <span>全部事件</span>
            <ArrowRight size={13} />
          </button>
        </div>
        <div className="card card-pad">
          {recentEvents.length === 0 ? (
            <div className="empty">
              <div className="empty-icon">
                <Info size={20} />
              </div>
              <strong>暂无事件</strong>
              <p>第一轮同步完成后，这里会出现换班与状态变化的记录。</p>
            </div>
          ) : (
            <div className="events">
              {recentEvents.map((event) => (
                <EventRow key={event.id} event={event} />
              ))}
            </div>
          )}
        </div>
      </div>
    </>
  )
}
