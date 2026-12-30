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
  cost_over: Wallet,
  cost_audit: ShieldCheck,
  billing: Wallet,
  dns: Globe2,
  eip: Repeat,
  eip_replace: Repeat,
  netprobe: Radio,
  warning: AlertTriangle,
}

export type EventCategory =
  | 'all'
  | 'shift'
  | 'balance'
  | 'limit'
  | 'instance'
  | 'dns'
  | 'system'

export const EVENT_CATEGORIES: { key: EventCategory; label: string }[] = [
  { key: 'all', label: '全部' },
  { key: 'shift', label: '换班' },
  { key: 'balance', label: '均衡' },
  { key: 'limit', label: '超限' },
  { key: 'instance', label: '运维' },
  { key: 'dns', label: 'DDNS' },
  { key: 'system', label: '系统' },
]

export function classifyEvent(event: EventItem): Exclude<EventCategory, 'all'> {
  const k = (event.kind || '').toLowerCase()
  const title = event.title || ''
  // 1. 超限与熔断（流量超限 / 全局熔断 / 费用目标超限）
  if (
    k === 'breaker' ||
    k === 'limit_stop' ||
    k === 'balance_limit' ||
    k === 'balance_breaker' ||
    k === 'cost_over' ||
    /超限|熔断/.test(title)
  ) {
    return 'limit'
  }
  // 2. 联合换班（含换班组级异常/超时/成员启停失败）
  if (
    k.startsWith('shift') ||
    k.startsWith('group') ||
    k === 'failover' ||
    (k === 'manual' && event.group_id > 0)
  ) {
    return 'shift'
  }
  // 3. 流量均衡
  if (k.startsWith('balance')) {
    return 'balance'
  }
  // 4. DDNS 解析（增删改绑同步及解析失败）
  if (k === 'dns') {
    return 'dns'
  }
  // 5. 费用与账单合并进系统（自动分析 / 排雷 / 余额预警 / 站点纠正）
  if (k === 'cost' || k === 'cost_audit' || k === 'billing') {
    return 'system'
  }
  // 6. 实例运维（单机保活 / 启停 / 换 IP / 反向探针）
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
  // 7. 通用 warning / error 按真实业务来源细归位
  if (k === 'warning' || k === 'error') {
    if (/DNS|解析|域名|同步失败/.test(title) && !/换班/.test(title)) {
      return 'dns'
    }
    if (/费用|账单|余额|排雷|站点/.test(title)) {
      return 'system'
    }
    if (/均衡/.test(title)) {
      return 'balance'
    }
    if (/换班|当班|非当班/.test(title) || event.group_id > 0) {
      return 'shift'
    }
    if (/保活|巡检|流量|探针|实例|开机|停机/.test(title) || event.server_id > 0) {
      return 'instance'
    }
    return 'system'
  }
  if (k === 'system' || k === 'daily_report') {
    return 'system'
  }
  if (/DNS|解析/.test(title)) return 'dns'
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
