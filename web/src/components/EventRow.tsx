import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  Cloud,
  CloudOff,
  Gauge,
  Globe2,
  HeartPulse,
  Info,
  Loader2,
  Radio,
  Repeat,
  Scale,
  ShieldAlert,
  ShieldCheck,
  UserMinus,
  UserPlus,
  Wallet,
  XCircle,
  Zap,
} from 'lucide-react'
import { useState } from 'react'
import { useMask } from '../privacy'
import type { EventItem } from '../types'
import { clockText, timeAgo } from '../time'

export const EVENT_ICON: Record<string, typeof Info> = {
  shift_done: Zap,
  shift_gap: CloudOff,
  shift_failover: AlertTriangle,
  failover: AlertTriangle,
  manual: Repeat,
  group_new: UserPlus,
  group_dissolve: UserMinus,
  breaker: ShieldAlert,
  limit_stop: ShieldAlert,
  recovery: Activity,
  keepalive: HeartPulse,
  error: AlertTriangle,
  daily_report: Gauge,
  stop: CloudOff,
  start: Cloud,
  balance_switch: Scale,
  balance_done: Scale,
  balance_manual: Scale,
  balance_new: UserPlus,
  balance_recover: Activity,
  balance_limit: ShieldAlert,
  balance_failover: AlertTriangle,
  balance_error: AlertTriangle,
  balance_breaker: ShieldAlert,
  balance_dissolve: UserMinus,
  keepalive_pause: CloudOff,
  keepalive_resume: Cloud,
  keepalive_quiet: Cloud,
  keepalive_rest_error: AlertTriangle,
  cost: Wallet,
  cost_audit: ShieldCheck,
  billing: Wallet,
  dns: Globe2,
  eip: Repeat,
  eip_replace: Repeat,
  netprobe: Radio,
  warning: AlertTriangle,
}

export type EventCategory = 'all' | 'shift' | 'balance' | 'limit' | 'instance' | 'api' | 'system'

export const EVENT_CATEGORIES: { key: EventCategory; label: string }[] = [
  { key: 'all', label: '全部' },
  { key: 'shift', label: '换班' },
  { key: 'balance', label: '均衡' },
  { key: 'limit', label: '超限' },
  { key: 'instance', label: '保活实例' },
  { key: 'api', label: 'API 查询' },
  { key: 'system', label: '系统' },
]

export function classifyEvent(event: EventItem): Exclude<EventCategory, 'all'> {
  const k = (event.kind || '').toLowerCase()
  if (k === 'breaker' || k === 'limit_stop' || k === 'balance_limit' || k === 'balance_breaker') {
    return 'limit'
  }
  if (k.startsWith('shift') || k.startsWith('group') || k === 'failover' || (k === 'manual' && event.group_id > 0)) {
    return 'shift'
  }
  if (k.startsWith('balance')) {
    return 'balance'
  }
  if (
    k.startsWith('keepalive') ||
    k === 'recovery' ||
    k === 'start' ||
    k === 'stop' ||
    k === 'manual' ||
    k.startsWith('eip') ||
    k === 'netprobe'
  ) {
    return 'instance'
  }
  if (
    k === 'cost' ||
    k === 'cost_audit' ||
    k === 'billing' ||
    k === 'dns' ||
    k === 'warning' ||
    k === 'error'
  ) {
    return 'api'
  }
  if (k === 'system' || k === 'daily_report') {
    return 'system'
  }
  const title = event.title || ''
  if (/账单|余额|费用|API|查询|解析|DNS|体检/.test(title)) {
    return 'api'
  }
  return 'system'
}

export default function EventRow({ event }: { event: EventItem }) {
  const mask = useMask()
  const [open, setOpen] = useState(false)
  const Icon = EVENT_ICON[event.kind] ?? Info
  const level = event.level === 'error' ? 'error' : event.level === 'warning' ? 'warning' : 'info'
  const running = event.status === 'running'
  const failed = event.status === 'error'
  const steps = event.progress ?? []
  const hasProgress = steps.length > 0
  const finishedAt = event.finished_at || 0

  return (
    <div className={`event ${open ? 'is-open' : ''}`}>
      <button type="button" className="event-main" onClick={() => setOpen((v) => !v)}>
        <div className={`event-icon ${level} ${running ? 'spinning' : ''}`}>
          {running ? (
            <Loader2 size={13} className="spin" />
          ) : failed ? (
            <XCircle size={13} />
          ) : (
            <Icon size={13} />
          )}
        </div>
        <div className="event-body">
          <div className="event-title-line">
            <strong>{mask.text(event.title)}</strong>
            {running ? (
              <span className="event-status running">
                <Loader2 size={10} className="spin" /> 进行中
              </span>
            ) : failed ? (
              <span className="event-status failed">
                <XCircle size={10} /> 失败
              </span>
            ) : (
              <span className="event-status done">
                <CheckCircle2 size={10} /> 完成
              </span>
            )}
          </div>
          {event.detail && !open && <p>{mask.text(event.detail)}</p>}
        </div>
        <span className="event-time">{timeAgo(event.ts)}</span>
        <ChevronDown size={14} className={`event-chevron ${open ? 'open' : ''}`} />
      </button>

      {open && (
        <div className="event-detail">
          {event.detail && <p className="event-detail-summary">{mask.text(event.detail)}</p>}

          {hasProgress && (
            <ol className="event-progress">
              {steps.map((step, index) => (
                <li key={index}>
                  <span className="event-progress-time">{clockText(step.ts)}</span>
                  <span className="event-progress-dot" />
                  <span className="event-progress-text">{mask.text(step.text)}</span>
                </li>
              ))}
            </ol>
          )}

          {!running && finishedAt > 0 && (
            <div className="event-finished">
              {failed ? '失败于' : '完成于'} {clockText(finishedAt)} · 全程{' '}
              {Math.max(0, finishedAt - event.ts) >= 60
                ? `${Math.round((finishedAt - event.ts) / 60)} 分钟`
                : `${Math.max(0, finishedAt - event.ts)} 秒`}
            </div>
          )}

          {running && (
            <div className="event-finished running-hint">
              <Loader2 size={11} className="spin" /> 等待确认状态中，完成后自动更新
            </div>
          )}
        </div>
      )}
    </div>
  )
}
