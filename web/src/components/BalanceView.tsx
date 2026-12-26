import { useEffect, useState } from 'react'
import {
  ArrowRight,
  Clock3,
  Globe2,
  LoaderCircle,
  Pencil,
  Plus,
  Scale,
  Trash2,
  Zap,
} from 'lucide-react'
import type { BalanceGroup } from '../types'
import { currentTs } from '../time'
import { useMask } from '../privacy'
import { Badge, Empty, Meter, statusLabel, statusTone } from './ui'

type Props = {
  groups: BalanceGroup[]
  serverCount: number
  busyId: number | null
  onAdd: () => void
  onEdit: (group: BalanceGroup) => void
  onDelete: (group: BalanceGroup) => void
  onSwitch: (group: BalanceGroup) => void
}

function countdown(target: number, now: number): string {
  const diff = Math.max(0, target - now)
  const hours = Math.floor(diff / 3600)
  const minutes = Math.floor((diff % 3600) / 60)
  const seconds = diff % 60
  if (hours > 24) return `${Math.floor(hours / 24)} 天 ${hours % 24} 小时`
  return `${String(hours).padStart(2, '0')}:${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`
}

function intervalLabel(minutes: number): string {
  if (minutes >= 1440) return `${Math.round(minutes / 1440)} 天`
  return `${Math.round(minutes / 60)} 小时`
}

/** 组状态：只看自己的 phase，"当班是否在跑"由成员行自己表达 */
function phaseBadge(group: BalanceGroup): { text: string; tone: 'blue' | 'green' | 'red' | 'gray'; pulse: boolean } {
  if (!group.enabled) return { text: '已停用', tone: 'gray', pulse: false }
  if (group.phase === 'starting' || group.phase === 'switching')
    return { text: '均衡中', tone: 'blue', pulse: true }
  if (group.phase === 'settling')
    // 域名已经切完，正在等成员停机到位：这段时间不发报告，界面上说清楚在等什么
    return { text: '等待到位', tone: 'blue', pulse: true }
  if (group.phase === 'exhausted')
    // 熔断有两种来路：全员到阈值（停了整组），或关着故障转移时只停了当班。
    // 一律写「全员到阈值」会和下面那行原因自相矛盾，按开关分开说。
    return group.failover_enabled
      ? { text: '全员到阈值', tone: 'red', pulse: false }
      : { text: '当班超限已停机', tone: 'red', pulse: false }
  if (group.phase === 'error') return { text: '切换异常', tone: 'red', pulse: false }
  if (!group.duty_server_id) return { text: '待指派', tone: 'gray', pulse: false }
  return { text: '平稳运行', tone: 'green', pulse: true }
}

export default function BalanceView({
  groups,
  serverCount,
  busyId,
  onAdd,
  onEdit,
  onDelete,
  onSwitch,
}: Props) {
  const [, setTick] = useState(0)
  const mask = useMask()
  useEffect(() => {
    const timer = window.setInterval(() => setTick((value) => value + 1), 1000)
    return () => window.clearInterval(timer)
  }, [])
  const nowTs = currentTs()

  return (
    <>
      <div className="page-head">
        <div>
          <h1>流量均衡</h1>
          <p>
            多台实例编成一组平摊免费流量包，每到评估整点比对累计用量，当班超出最低成员达差值阈值时自动切换并同步 DDNS；成员可分别设下班停机或保持运行。
          </p>
        </div>
        <div className="page-actions">
          <button className="btn primary" onClick={onAdd} disabled={serverCount < 2}>
            <Plus size={14} /> 新建均衡组
          </button>
        </div>
      </div>

      {groups.length === 0 ? (
        <div className="card">
          <Empty icon={<Scale size={20} />} title="还没有均衡组">
            至少添加两台实例后，把它们编成一组。建议一个账号只放一台 ——
            同一个账号下的实例共享同一份 CDT 额度，放两台会读到同一个数字。
          </Empty>
        </div>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
          {groups.map((group) => {
            const badge = phaseBadge(group)
            const countdownOf = (place: 'head' | 'meta') =>
              group.next_eval_at > 0 && group.enabled ? (
                <span
                  className={`group-countdown in-${place}`}
                  title={`距下次评估还有 ${countdown(group.next_eval_at, nowTs)}`}
                >
                  <Clock3 size={11} />
                  <span className="group-countdown-label">距下次评估</span>
                  <b>{countdown(group.next_eval_at, nowTs)}</b>
                </span>
              ) : null
            return (
              <div className="card group-deck" key={group.id}>
                <div className="group-deck-top">
                  <div className="group-head">
                    <div className="group-head-main">
                      <Scale size={16} style={{ color: 'var(--blue)', flexShrink: 0 }} />
                      <h3>{group.name}</h3>
                      <Badge tone={badge.tone} pulse={badge.pulse}>
                        {badge.text}
                      </Badge>
                    </div>
                    {countdownOf('head')}
                    {!group.failover_enabled && <Badge tone="gray">故障转移关闭</Badge>}
                    <div className="group-actions">
                      <button
                        className="btn sm switch-btn"
                        title="立即交给当前累计用得最少的成员，不等评估点"
                        disabled={busyId === group.id}
                        onClick={() => onSwitch(group)}
                      >
                        {busyId === group.id ? (
                          <LoaderCircle size={13} className="spin" />
                        ) : (
                          <Zap size={13} />
                        )}
                        立即均衡
                      </button>
                      <button className="btn ghost icon sm" title="编辑" onClick={() => onEdit(group)}>
                        <Pencil size={14} />
                      </button>
                      <button
                        className="btn ghost icon sm"
                        title="解散均衡组"
                        onClick={() => onDelete(group)}
                      >
                        <Trash2 size={14} style={{ color: 'var(--red)' }} />
                      </button>
                    </div>
                  </div>

                  <div className="group-meta-bar">
                    <span>
                      <Clock3 size={11} style={{ verticalAlign: -1 }} /> 每 {intervalLabel(group.interval_minutes)} 整点评估一次，差值 {group.diff_gb} GB 才切
                    </span>
                    <span>共 {group.members.filter((member) => member.enabled).length} 台参与</span>
                    {group.ddns_record && (
                      <span className="ddns-item" title="DDNS 记录始终指向当班实例">
                        DDNS
                        <span className="dns-chip">
                          <Globe2 size={10} />
                          <span className="dns-chip-text">{mask.domain(group.ddns_record)}</span>
                        </span>
                      </span>
                    )}
                    {countdownOf('meta')}
                  </div>

                  {group.note && <div className="group-deck-note">{group.note}</div>}
                </div>

                {/* 嵌入式成员列表：去套框、去中段灰横幅，整张卡浑然一体 */}
                <div className="group-member-list">
                  {group.members.map((member) => (
                    <div
                      key={member.id}
                      className={`group-member-row is-bal${member.is_duty ? ' is-duty' : ''}${
                        member.enabled ? '' : ' is-off'
                      }`}
                    >
                      <div className="gm-slot">
                        <div className="gm-slot-top">
                          <span className="gm-slot-rank">第 {member.position + 1} 位</span>
                          {!member.enabled && <Badge tone="gray">已禁用</Badge>}
                          {member.over_limit && <Badge tone="amber">到阈值</Badge>}
                        </div>
                        <span className="gm-slot-sub">
                          {member.off_action === 'stop' ? '下班停机' : '下班保持运行'}
                        </span>
                      </div>

                      <div className="gm-inst">
                        <div className="gm-inst-name">
                          <strong title={member.label || `#${member.server_id}`}>
                            {member.label || `#${member.server_id}`}
                          </strong>
                          {member.is_duty && <span className="duty-tag duty-tag-balance">当班</span>}
                        </div>
                        <code className="gm-inst-id">
                          {member.instance_id ? mask.id(member.instance_id) : '未填实例'}
                        </code>
                      </div>

                      <div className="gm-status">
                        <Badge
                          tone={statusTone(member.instance_status)}
                          pulse={member.instance_status === 'Running'}
                        >
                          {statusLabel(member.instance_status, '')}
                        </Badge>
                      </div>

                      <div className="gm-ip">
                        <span className="addr-chip" title="公网 IP">
                          {member.public_ip ? mask.ip(member.public_ip) : '无公网 IP'}
                        </span>
                      </div>

                      <div className="gm-meter">
                        <Meter
                          used={member.traffic_used}
                          quota={member.quota_gb}
                          threshold={member.threshold_gb}
                          region={member.region_id}
                        />
                      </div>
                    </div>
                  ))}
                </div>

                <div className="group-deck-foot rotate-order">
                  <ArrowRight size={11} style={{ flexShrink: 0, marginTop: 2 }} />
                  <span style={{ minWidth: 0 }}>
                    下班动作：{' '}
                    {group.members
                      .filter((member) => member.enabled)
                      .map(
                        (member) =>
                          `${member.label || '?'}(${member.off_action === 'stop' ? '停机' : '保持运行'})`,
                      )
                      .join('、')}
                  </span>
                </div>
              </div>
            )
          })}
        </div>
      )}
    </>
  )
}
