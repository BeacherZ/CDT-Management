import { useEffect, useState } from 'react'
import type { ReactNode } from 'react'
import { HeartPulse, TriangleAlert, Wallet } from 'lucide-react'
import { post } from '../api'
import { useMask } from '../privacy'
import type { CostAccountAdvice, CostMemberAdvice, CostRecommendation, Keepalive, Server } from '../types'
import { Modal, Segmented, Switch, money } from './ui'
import TimeField from './TimeField'

type Props = {
  /** 新建时必传：从实例卡片「加入保活」或选机器之后进来 */
  server?: Server | null
  /** 编辑时必传 */
  item?: Keepalive | null
  onClose: () => void
  onSaved: (message: string) => void
  /** 跳到「模块 → 费用分析」调整目标上限 */
  onOpenCost?: () => void
}

const MODE_OPTIONS: { value: 'all' | 'custom'; label: string }[] = [
  { value: 'all', label: '不限' },
  { value: 'custom', label: '指定' },
]

/** 结束时刻的显示值：库里存 00:00 表示午夜，界面上写 24:00（和联合换班一致）。 */
function endDisplay(start: string, end: string): string {
  if (end === '00:00' && start) return '24:00'
  return end
}

function clockText(hours: number | null | undefined): string {
  if (hours === null || hours === undefined || !Number.isFinite(hours)) return '--:--'
  const total = Math.round(Math.max(0, Math.min(24, hours)) * 60)
  const h = Math.floor(total / 60)
  const m = total % 60
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}`
}

/**
 * 单机保活设置页：开关 + 可选运行窗口 / 运行日期。
 *
 * 版式套用联合换班设置页（.field / .hint / .segmented），两个维度各用一个
 * 「不限 / 指定」切换：没设过窗口的人看到的是两个「不限」，不会被空输入框
 * 误导成「必须填」。
 */
export default function KeepaliveDialog({ server, item, onClose, onSaved, onOpenCost }: Props) {
  const mask = useMask()
  const editing = Boolean(item?.id)
  const target = (item ?? server) as { label?: string; instance_id?: string } | null
  const [enabled, setEnabled] = useState(item ? item.enabled : true)

  const [timeMode, setTimeMode] = useState<'all' | 'custom'>(
    item?.start_time && item?.end_time ? 'custom' : 'all',
  )
  const [startTime, setStartTime] = useState(item?.start_time ?? '')
  const [endTime, setEndTime] = useState(item?.end_time ?? '')

  const [dayMode, setDayMode] = useState<'all' | 'custom'>(
    item?.start_day && item?.end_day ? 'custom' : 'all',
  )
  const [startDay, setStartDay] = useState(item?.start_day ? String(item.start_day) : '')
  const [endDay, setEndDay] = useState(item?.end_day ? String(item.end_day) : '')

  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  // 费用建议：和「模块 → 费用分析」共用同一份画像与目标上限；按当前运行窗口 + 运行日期给建议/结论
  const serverId = item?.server_id ?? server?.id ?? 0
  const [advice, setAdvice] = useState<CostRecommendation | null>(null)
  const [adviceLoading, setAdviceLoading] = useState(Boolean(serverId))
  const [adviceError, setAdviceError] = useState('')
  useEffect(() => {
    if (!serverId) {
      setAdvice(null)
      setAdviceLoading(false)
      return
    }
    let cancelled = false
    setAdviceLoading(true)
    post<CostRecommendation>('/api/v1/cost/recommend', { server_ids: [serverId] })
      .then((result) => {
        if (cancelled) return
        setAdvice(result)
        setAdviceError('')
      })
      .catch((err) => {
        if (cancelled) return
        setAdvice(null)
        setAdviceError(err instanceof Error ? err.message : '费用建议读取失败')
      })
      .finally(() => {
        if (!cancelled) setAdviceLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [serverId])

  function hhmmMinutes(value: string): number {
    const [hour, minute] = value.split(':').map(Number)
    return Number.isFinite(hour) && Number.isFinite(minute) ? hour * 60 + minute : -1
  }

  type Verdict = {
    phase: 'advice' | 'result'
    tone: 'ok' | 'over' | 'muted' | 'plain'
    main: ReactNode
    sub: string
    tag: string | null
    tagTone: 'ok' | 'bad' | 'muted' | 'plain'
  }

  function hoursNum(value: number): string {
    const rounded = Math.round(value * 10) / 10
    return Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(1)
  }

  /** 运行窗口在一天里的分钟区间（跨午夜拆两段；起止相同 = 全天） */
  function windowRanges(): Array<[number, number]> | null {
    if (timeMode !== 'custom') return [[0, 1440]]
    if (!startTime || !endTime) return null
    const s = hhmmMinutes(startTime)
    const e = hhmmMinutes(endTime)
    if (s < 0 || e < 0) return null
    if (s === e) return [[0, 1440]]
    if (e === 0) return [[s, 1440]]
    if (e > s) return [[s, e]]
    return [
      [s, 1440],
      [0, e],
    ]
  }

  const ranges = windowRanges()
  const dailyHours = ranges ? ranges.reduce((sum, [lo, hi]) => sum + (hi - lo), 0) / 60 : 0
  const monthDaysTotal = advice?.month_days ?? 31
  const runSpan = (() => {
    if (dayMode === 'all') {
      return { from: 1, to: monthDaysTotal, days: monthDaysTotal, fullMonth: true }
    }
    if (!startDay || !endDay) return null
    const from = Number(startDay)
    const to = Number(endDay)
    if (!Number.isInteger(from) || !Number.isInteger(to) || from < 1 || to < 1 || to < from) return null
    const lo = Math.min(from, monthDaysTotal)
    const hi = Math.min(to, monthDaysTotal)
    if (lo > hi) return null
    return { from: lo, to: hi, days: hi - lo + 1, fullMonth: lo <= 1 && hi >= monthDaysTotal }
  })()

  const pair = (() => {
    if (!advice) return null
    for (const acct of advice.accounts) {
      const member = acct.members.find((entry) => entry.server_id === serverId)
      if (member) return { member, acct }
    }
    return null
  })()

  const verdict: Verdict | null = (() => {
    if (!advice || !pair) return null
    const { member, acct } = pair as { member: CostMemberAdvice; acct: CostAccountAdvice }
    const cur = acct.currency
    const mtd = member.month_to_date
    const rec = member.recommended_hours
    const line = member.target_line
    const hasLine = line !== null
    const waiver = member.target_source === 'waiver'
    const limit =
      line === null
        ? '未设月费用上限'
        : `${member.target_source === 'instance' ? '实例目标上限' : member.target_source === 'waiver' ? '免单线' : '月目标上限'} ${money(line, cur)}`
    const mtdText = mtd !== null ? `本月已出 ${money(mtd, cur)}` : ''
    const waiveNote = (est: number | null) =>
      waiver && line !== null && est !== null
        ? est < line
          ? ` · 免单线 ${money(line, cur)}（实付 ${money(0, cur)}）`
          : ` · 免单线 ${money(line, cur)}`
        : ''
    if (rec === null) {
      return {
        phase: 'advice',
        tone: 'muted',
        main: member.reason || '暂不可算',
        sub: line !== null ? limit : '',
        tag: '暂不可算',
        tagTone: 'muted',
      }
    }
    const planReady = Boolean(ranges && dailyHours > 0 && runSpan)
    // 动态估算：填到一半时（只填了窗口或只填了日期）也按当前设置实时算，
    // 缺的一维先按「全天窗口 / 整月日期」兜底，保证“预测本月”跟着输入变化。
    const effRanges = ranges ?? ([[0, 1440]] as Array<[number, number]>)
    const effDaily = ranges ? dailyHours : 24
    const effSpan = runSpan ?? { from: 1, to: monthDaysTotal, days: monthDaysTotal, fullMonth: true }
    const todayDay = Number(advice.today.slice(8, 10)) || new Date().getDate()
    const cutoffMin = acct.ledger_cutoff_hours * 60
    let openHours = 0
    for (let day = todayDay; day <= monthDaysTotal; day += 1) {
      if (day < effSpan.from || day > effSpan.to) continue
      if (day === todayDay) {
        let minutes = 0
        for (const [lo, hi] of effRanges) {
          const from = Math.max(lo, cutoffMin)
          if (hi > from) minutes += hi - from
        }
        openHours += minutes / 60
      } else {
        openHours += effDaily
      }
    }
    const totalRem = acct.remaining_today_hours + 24 * acct.future_days
    const idleRem = Math.max(0, totalRem - openHours)
    const dynEst =
      member.open_hourly !== null && mtd !== null
        ? mtd + openHours * member.open_hourly + idleRem * (member.idle_hourly ?? 0)
        : null
    if (!planReady) {
      const est = dynEst ?? member.estimated_monthly
      const parts: string[] = []
      if (mtdText) parts.push(mtdText)
      if (est !== null) parts.push(`按当前设置整月约 ${money(est, cur)}/月`)
      const hint =
        (ranges ? '' : ' · 填完运行窗口后给出结论') +
        (runSpan ? '' : ' · 填完运行日期后给出结论')
      const sub = (parts.length ? `（${parts.join(' · ')}${waiveNote(est)}）` : '') + hint
      if (rec === 0) {
        return {
          phase: 'advice',
          tone: 'over',
          main: '上限内开不了机',
          sub: member.reason || sub,
          tag: hasLine ? '超出目标' : null,
          tagTone: hasLine ? 'bad' : 'plain',
        }
      }
      if (ranges && dailyHours > rec + 0.05) {
        return {
          phase: 'advice',
          tone: 'over',
          main: (
            <>
              当前运行窗口每天 {hoursNum(dailyHours)} 小时，超过上限（最多{' '}
              {hoursNum(rec)} 小时/天）
            </>
          ),
          sub: `建议把运行窗口缩到 ${hoursNum(rec)} 小时以内 · ${sub}`,
          tag: hasLine ? '超出目标' : null,
          tagTone: hasLine ? 'bad' : 'plain',
        }
      }
      if (rec >= 24 && !(timeMode === 'custom' && ranges && dailyHours > 0)) {
        return {
          phase: 'advice',
          tone: 'plain',
          main:
            member.target_source === 'none'
              ? '未设上限，可全天 24 小时开机'
              : `在${limit} 内，可全天 24 小时开机`,
          sub,
          tag: hasLine ? '目标内' : null,
          tagTone: hasLine ? 'ok' : 'plain',
        }
      }
      return {
        phase: 'advice',
        tone: 'plain',
        main: ranges ? (
          <>
            当前运行窗口每天 {hoursNum(dailyHours)} 小时，在上限内（最多{' '}
            {hoursNum(rec)} 小时/天）
          </>
        ) : (
          <>
            在{limit} 内，每天最多可开 {hoursNum(rec)} 小时
          </>
        ),
        sub,
        tag: hasLine ? '目标内' : null,
        tagTone: hasLine ? 'ok' : 'plain',
      }
    }
    const span = effSpan
    const est = dynEst
    const isInstanceTarget = member.target_source === 'instance'
    const over = isInstanceTarget
      ? est !== null && line !== null
        ? est > line + 0.0005
        : member.recommended_month_hours !== null
          ? openHours > member.recommended_month_hours + 0.5
          : false
      : line !== null
        ? acct.feasible === false ||
          (member.recommended_month_hours !== null &&
            openHours > member.recommended_month_hours + 0.5) ||
          (est !== null && est > line + 0.0005)
        : false
    const parts: string[] = []
    if (mtdText) parts.push(mtdText)
    if (est !== null) parts.push(`按此排班整月约 ${money(est, cur)}/月`)
    const sub = parts.length ? `（${parts.join(' · ')}${waiveNote(est)}）` : ''
    const spanLabel = span.fullMonth
      ? `整月（1–${monthDaysTotal} 日）`
      : `${span.from}–${span.to} 日（${span.days} 天）`
    const main = (
      <>
        已排 {spanLabel}，运行窗口每天 {hoursNum(dailyHours)} 小时
        {hasLine ? (over ? `，超出${limit}` : `，未超${limit}`) : '，未设月费用上限'}
      </>
    )
    return {
      phase: 'result',
      tone: over ? 'over' : 'ok',
      main,
      sub,
      tag: hasLine ? (over ? '超出目标' : '目标内') : null,
      tagTone: hasLine ? (over ? 'bad' : 'ok') : 'plain',
    }
  })()

  const overWarning = verdict?.tone === 'over'
  const firstCutoff =
    advice?.accounts.find((acct) => acct.month_to_date !== null)?.ledger_cutoff_hours ?? null

  async function save() {
    setError('')
    let start_time = ''
    let end_time = ''
    if (timeMode === 'custom') {
      if (!startTime || !endTime) {
        setError('运行窗口要填完整的起止时刻，或者切回「不限」')
        return
      }
      // 24:00 是「到午夜」的自然写法，库里和接口只认 00:00；00:00–24:00 覆盖全天等价于「不限」
      start_time = startTime === '24:00' ? '00:00' : startTime
      end_time = endTime === '24:00' ? '00:00' : endTime
      if (start_time === '00:00' && end_time === '00:00') {
        start_time = ''
        end_time = ''
      }
    }

    let start_day = 0
    let end_day = 0
    if (dayMode === 'custom') {
      const from = Number(startDay)
      const to = Number(endDay)
      if (![from, to].every((value) => Number.isInteger(value) && value >= 1 && value <= 31)) {
        setError('运行日期要填 1–31 的数字（2 月等小月会自动截到月末）')
        return
      }
      if (to < from) {
        setError('结束日不能早于开始日（不支持跨月）')
        return
      }
      start_day = from
      end_day = to
    }

    setBusy(true)
    try {
      if (editing) {
        await post(`/api/v1/keepalives/${item!.id}`, {
          enabled,
          start_time,
          end_time,
          start_day,
          end_day,
        })
        onSaved('单机保活已更新')
      } else {
        await post('/api/v1/keepalives', {
          server_id: server!.id,
          enabled,
          start_time,
          end_time,
          start_day,
          end_day,
        })
        onSaved('已加入单机保活')
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : '保存失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <Modal
      title={editing ? '编辑单机保活' : '单机保活设置'}
      icon={<HeartPulse size={16} style={{ color: 'var(--green)' }} />}
      onClose={onClose}
      footer={
        <>
          <span style={{ fontSize: 12, color: overWarning ? 'var(--amber)' : 'var(--muted)' }}>
            {overWarning
              ? '当前运行窗口超出目标上限，详见上方费用建议'
              : '窗口外自动停机、窗口内自动拉起，两端都不推通知，只在事件里留痕'}
          </span>
          <span className="spacer" />
          <button className="btn" onClick={onClose}>
            取消
          </button>
          <button className="btn primary" onClick={save} disabled={busy}>
            保存
          </button>
        </>
      }
    >
      <div className="field">
        <label>实例</label>
        <div className="meta-line" style={{ marginTop: 0 }}>
          <strong style={{ fontSize: 13 }}>{target?.label || '未知实例'}</strong>
          <code style={{ marginLeft: 8 }}>
            {target?.instance_id ? mask.id(target.instance_id) : '未填实例 ID'}
          </code>
        </div>
        <div className="hint">机器固定不可改；要换机器就移出保活后重新添加。</div>
      </div>

      <Switch
        checked={enabled}
        onChange={setEnabled}
        label="启用保活"
        hint="关掉后不再自动拉起，实例状态保持不变"
      />

      <div className="field">
        <label>运行窗口</label>
        <Segmented value={timeMode} options={MODE_OPTIONS} onChange={setTimeMode} />
        {timeMode === 'custom' && (
          <div className="member-times" style={{ marginTop: 6 }}>
            <TimeField
              value={startTime}
              onChange={setStartTime}
              title="开始时刻：可直接输入，也可点右侧时钟选择"
              ariaLabel="运行窗口起点"
            />
            <span className="member-time-sep">–</span>
            <TimeField
              value={endTime}
              display={endDisplay(startTime, endTime)}
              onChange={setEndTime}
              title="结束时刻：可填 24:00 或 2400 表示到午夜，也可点右侧时钟选择"
              ariaLabel="运行窗口终点"
            />
          </div>
        )}
        {timeMode === 'custom' && startTime === '00:00' && (endTime === '00:00' || endTime === '24:00') && (
          <div className="auth-error">
            <TriangleAlert size={14} />
            起止覆盖全天（00:00–24:00），与「不限」没有区别
          </div>
        )}
        <div className="hint">结束早于开始即跨午夜，00:00–24:00 为全天。</div>
      </div>

      <div className="field">
        <label>运行日期</label>
        <Segmented value={dayMode} options={MODE_OPTIONS} onChange={setDayMode} />
        {dayMode === 'custom' && (
          <div className="member-days" style={{ marginTop: 6 }}>
            <input
              className="input"
              type="text"
              inputMode="numeric"
              value={startDay}
              placeholder="1"
              onChange={(event) => setStartDay(event.target.value.replace(/[^0-9]/g, '').slice(0, 2))}
              title="起始日"
            />
            <span className="member-time-sep">–</span>
            <input
              className="input"
              type="text"
              inputMode="numeric"
              value={endDay}
              placeholder="31"
              onChange={(event) => setEndDay(event.target.value.replace(/[^0-9]/g, '').slice(0, 2))}
              title="结束日"
            />
            <span>日</span>
          </div>
        )}
        <div className="hint">每月这个日期段内运行（1 号到月末，不跨月）；超过当月天数按月末截断。</div>
      </div>

      <div className="cost-advice">
        <div className="cost-advice-head">
          <Wallet size={13} />
          <strong>费用建议</strong>
          {adviceLoading && <span className="cost-advice-sub">读取费用画像…</span>}
          {onOpenCost && (
            <button type="button" className="cost-advice-link" onClick={onOpenCost}>
              去费用分析
            </button>
          )}
        </div>
        <div className="cost-advice-note">
          按费用分析模块最新数据分析
          {firstCutoff !== null
            ? firstCutoff > 0
              ? ` · 今日账本截至 ${clockText(firstCutoff)}`
              : ' · 今日账单未出，按全天推算'
            : ''}
          ，按当前运行窗口与运行日期给出建议或结论。
        </div>
        {adviceError ? (
          <div className="cost-advice-empty is-error">{adviceError}</div>
        ) : adviceLoading && !verdict ? (
          <div className="cost-advice-empty">读取费用画像…</div>
        ) : !verdict ? (
          <div className="cost-advice-empty">这台实例暂无账单明细，先到费用分析重新分析。</div>
        ) : (
          <div className="cost-advice-accounts">
            <div className="cost-advice-row">
              <div className="cost-advice-row-head">
                <span className="cost-advice-name" title={target?.label || ''}>
                  {target?.label || '当前实例'}
                </span>
                {pair?.member.stop_mode === 'Stop' && <span className="cost-tag">普通停机</span>}
                <span className="cost-advice-limit">
                  {pair?.member.site === 'international' ? '国际站' : '中国站'} ·{' '}
                  {pair?.acct.currency || ''}
                  {pair && (
                    <>
                      {' '}
                      ·{' '}
                      {pair.member.target_line === null
                        ? '目标上限未设置'
                        : `目标上限 ${money(pair.member.target_line, pair.acct.currency)}`}
                    </>
                  )}
                </span>
                <div className="cost-advice-side">
                  {verdict.tag && (
                    <span
                      className={`cost-tag${
                        verdict.tagTone === 'ok'
                          ? ' is-ok'
                          : verdict.tagTone === 'bad'
                            ? ' is-bad'
                            : verdict.tagTone === 'muted'
                              ? ' is-muted'
                              : ''
                      }`}
                    >
                      {verdict.tag}
                    </span>
                  )}
                </div>
              </div>
              <div
                className={`cost-advice-say${
                  verdict.tone === 'over' ? ' is-over' : verdict.tone === 'muted' ? ' is-muted' : ''
                }`}
              >
                <div className="cost-advice-rec">
                  <span
                    className={`cost-advice-phase${
                      verdict.phase === 'result'
                        ? verdict.tone === 'over'
                          ? ' is-warn'
                          : ' is-done'
                        : ' is-plan'
                    }`}
                  >
                    {verdict.phase === 'advice' ? '建议' : '结论'}
                  </span>
                  {verdict.main}
                </div>
                {verdict.sub && <span className="cost-advice-detail">{verdict.sub}</span>}
              </div>
              {pair?.acct.reason && <div className="cost-advice-warn">{pair.acct.reason}</div>}
            </div>
          </div>
        )}
      </div>

      {error && (
        <div className="auth-error">
          <TriangleAlert size={14} />
          {error}
        </div>
      )}
    </Modal>
  )
}
