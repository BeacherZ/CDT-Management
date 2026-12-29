import { useState } from 'react'
import {
  Check,
  Copy,
  Gauge,
  Globe2,
  HeartPulse,
  LoaderCircle,
  MapPin,
  Pencil,
  Play,
  Radar,
  RefreshCw,
  RotateCcw,
  Server as ServerIcon,
  Square,
  StickyNote,
  Trash2,
  Wallet,
} from 'lucide-react'
import type { Managed, Server } from '../types'
import { ownerActionHint, ownerIcon, ownerLabel, ownerManualFree, ownerTone } from '../owners'
import { regionLabel } from '../regions'
import { backendToday, timeAgo } from '../time'
import { useMask } from '../privacy'
import { Badge, Meter, Modal, OwnerIcon, copyToClipboard, gb, money, statusLabel, statusTone } from './ui'

export default function NodeDetailModal({
  server,
  owner,
  busy,
  refreshing,
  billingBusy,
  onClose,
  onAction,
  onRefresh,
  onBilling,
  onEdit,
  onDelete,
  onReplaceEip,
  onRollbackEip,
  onReleaseOldEip,
  onAddToKeepalive,
}: {
  server: Server
  owner: Managed | null
  busy: boolean
  refreshing: boolean
  billingBusy: boolean
  onClose: () => void
  onAction: (action: 'start' | 'stop') => void
  onRefresh: () => void
  onBilling: () => void
  onEdit: () => void
  onDelete: () => void
  onReplaceEip: () => void
  onRollbackEip: () => void
  onReleaseOldEip: () => void
  onAddToKeepalive: () => void
}) {
  const [copied, setCopied] = useState(false)
  const mask = useMask()
  const running = server.instance_status === 'Running'
  const eipPending = Boolean(server.eip?.pending)
  const locked = eipPending || !ownerManualFree(owner)
  const lockHint = eipPending ? '正在更换公网 IP，暂不可启停' : ownerActionHint(owner, running)
  const canKeepalive = !owner
  const probe = server.probe
  const probeEnabled = Boolean(probe?.enabled)
  const probeState = probe?.state ?? 'disabled'
  const probeGb = probe?.probe_gb ?? server.traffic_probe_gb ?? null
  const probeTone =
    probeState === 'active'
      ? 'green'
      : probeState === 'stale'
        ? 'amber'
        : probeState === 'pending'
          ? 'blue'
          : 'gray'
  const probeStateLabel =
    probeState === 'active'
      ? '在线上报'
      : probeState === 'stale'
        ? '上报超时'
        : probeState === 'pending'
          ? '等待上报'
          : '未启用'
  const probeModeLabel =
    probe?.net_mode === 'shared_bw' ? '出入取大' : '出方向'

  const cpuText = server.cpu_cores && server.cpu_cores > 0 ? `${server.cpu_cores} vCPU` : '—'
  const memText =
    server.memory_mb && server.memory_mb > 0
      ? server.memory_mb >= 1024
        ? `${Number((server.memory_mb / 1024).toFixed(1))} GiB`
        : `${server.memory_mb} MiB`
      : '—'
  const diskText = server.disk_gb && server.disk_gb > 0 ? `${server.disk_gb} GiB` : '—'
  const bwTypeLabel =
    server.bandwidth_type === 'shared_bw'
      ? '共享带宽'
      : server.bandwidth_type === 'eip'
        ? '弹性 IP'
        : server.bandwidth_type === 'public_ip'
          ? '固定公网'
          : ''
  const bwText =
    server.bandwidth_mbps && server.bandwidth_mbps > 0
      ? `${server.bandwidth_mbps} Mbps`
      : bwTypeLabel
        ? '已绑定'
        : '—'
  const bwTitle =
    server.bandwidth_type === 'shared_bw'
      ? `公网走共享带宽包${server.bandwidth_package_id ? `（${mask.id(server.bandwidth_package_id)}）` : ''} · 峰值 ${bwText}`
      : server.bandwidth_type === 'eip'
        ? `公网走独立弹性 IP（EIP）· 峰值 ${bwText}`
        : server.bandwidth_type === 'public_ip'
          ? `公网走 ECS 固定公网 IP · 出方向峰值 ${bwText}`
          : '暂无公网带宽信息，点击右上角「刷新」同步'

  const np = server.net_probe
  const npStatus: { text: string; color: string; title: string } = !probeEnabled
    ? { text: '未装探针', color: 'var(--text-muted)', title: '尚未安装 vnstat 流量探针，无法开启反向探针' }
    : !np?.enabled
      ? { text: '未开启', color: 'var(--text-muted)', title: '反向探针全局总开关未开启' }
      : !np.server_enabled
        ? { text: '未开启', color: 'var(--text-muted)', title: '该实例未开启反向探针（可在模块 → 反向探针中开启）' }
        : np.state === 'ok'
          ? {
              text: '连通正常',
              color: 'var(--green)',
              title:
                np.targets.length > 0
                  ? np.targets.map((t) => `${t.label} ${t.ok ? (t.rtt_ms !== null ? `${t.rtt_ms}ms` : '通') : '超时'}`).join(' · ')
                  : '探活节点全部正常',
            }
          : np.state === 'degraded'
            ? {
                text: '部分异常',
                color: 'var(--amber)',
                title:
                  np.targets.length > 0
                    ? np.targets.map((t) => `${t.label} ${t.ok ? (t.rtt_ms !== null ? `${t.rtt_ms}ms` : '通') : '超时'}`).join(' · ')
                    : '部分探活节点探测超时',
              }
            : np.state === 'blocked'
              ? { text: '确认阻断', color: 'var(--red)', title: '全部探活节点连续多轮不可达' }
              : np.state === 'suspected'
                ? {
                    text: `复核中 ${np.fail_streak}/${np.confirm_rounds}`,
                    color: 'var(--amber)',
                    title: '全部探活节点超时，正在逐级复核防误判',
                  }
                : np.state === 'local_down'
                  ? { text: '本机外网异常', color: 'var(--amber)', title: '海外基准节点同时不通，判定为本机网络异常' }
                  : np.state === 'stale'
                    ? { text: '上报超时', color: 'var(--amber)', title: '超过 5 分钟未收到反向探针心跳' }
                    : np.state === 'idle'
                      ? { text: '已停机', color: 'var(--text-muted)', title: '实例已停机，暂停反向探测' }
                      : np.state === 'upgrade_needed' || np.upgrade_needed
                        ? { text: '待重装探针', color: 'var(--amber)', title: '当前为旧版 vnstat 探针，请在「编辑配置 → 流量探针」重跑安装命令即可无损升级' }
                        : { text: '等待上报', color: 'var(--accent)', title: '已开启反向探针，等待下一次心跳上报' }

  const costWaived = Boolean(
    server.billing.waiver_threshold != null &&
      server.billing.projected_payable === 0 &&
      (server.billing.projected_cost ?? 0) > 0,
  )

  const usedGb = server.traffic_used ?? server.traffic_api_gb ?? null
  const thresholdRemain = usedGb !== null ? server.threshold_gb - usedGb : null
  const todayParts = backendToday().split('-').map((n) => Number(n))
  const curYear = todayParts[0] || new Date().getFullYear()
  const curMonth = todayParts[1] || new Date().getMonth() + 1
  const curDay = Math.max(1, todayParts[2] || new Date().getDate())
  const totalMonthDays = Math.max(curDay, new Date(curYear, curMonth, 0).getDate())
  const projectedTrafficGb =
    usedGb !== null ? (usedGb / curDay) * totalMonthDays : null
  const remainTone =
    thresholdRemain === null
      ? undefined
      : thresholdRemain <= 0
        ? 'var(--red)'
        : thresholdRemain < 20
          ? 'var(--amber)'
          : 'var(--green)'

  return (
    <Modal
      wide
      title={server.label}
      titleExtra={
        <div className="nd-head-meta">
          {server.instance_id && (
            <code className="nd-head-id" title={mask.id(server.instance_id)}>
              {mask.id(server.instance_id)}
            </code>
          )}
          <span className={`site-tag${server.site === 'international' ? ' intl' : ''}`}>
            {server.site === 'international' ? '国际站' : '中国站'}
          </span>
          <span className="nd-head-region" title={server.region_id}>
            <MapPin size={11} />
            {regionLabel(server.region_id)}
          </span>
        </div>
      }
      icon={<ServerIcon size={16} style={{ color: 'var(--accent)' }} />}
      onClose={onClose}
      footer={
        <>
          <button type="button" className="btn sm nd-del-btn" onClick={onDelete}>
            <Trash2 size={13} /> 删除实例
          </button>
          <span className="spacer" />
          {canKeepalive && (
            <button type="button" className="btn sm" onClick={onAddToKeepalive}>
              <HeartPulse size={13} /> 加入保活
            </button>
          )}
          <button type="button" className="btn primary sm" onClick={onEdit}>
            <Pencil size={13} /> 编辑配置
          </button>
        </>
      }
    >
      <div className={`nd-hero${running ? ' is-live' : ''}`}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <Badge tone={statusTone(server.instance_status)} pulse={running}>
            {statusLabel(server.instance_status, server.stopped_mode)}
          </Badge>
          <span className={`owner-tag ${ownerTone(owner)}${owner && !owner.active ? ' paused' : ''}`}>
            <OwnerIcon kind={ownerIcon(owner)} />
            <span className="owner-tag-text">{ownerLabel(owner)}</span>
          </span>
        </div>

        <div className="nd-actions">
          <button
            type="button"
            className={`btn sm ${running ? 'power-stop' : 'primary'}`}
            disabled={busy || locked}
            title={lockHint}
            onClick={() => onAction(running ? 'stop' : 'start')}
          >
            {busy ? (
              <LoaderCircle size={13} className="spin" />
            ) : running ? (
              <Square size={12} />
            ) : (
              <Play size={12} />
            )}
            {running ? '停机' : '开机'}
          </button>
          <button type="button" className="btn sm" disabled={refreshing} onClick={onRefresh}>
            <RefreshCw size={12} className={refreshing ? 'spin' : ''} /> 刷新
          </button>
        </div>
      </div>

      <div className="nd-meta-strip is-specs">
        <div className="nd-meta-cell">
          <span className="nd-kv-label">CPU</span>
          <span className="nd-kv-val mono">{cpuText}</span>
        </div>
        <div className="nd-meta-cell">
          <span className="nd-kv-label">内存</span>
          <span className="nd-kv-val mono">{memText}</span>
        </div>
        <div className="nd-meta-cell">
          <span className="nd-kv-label">硬盘</span>
          <span className="nd-kv-val mono">{diskText}</span>
        </div>
        <div className="nd-meta-cell" title={bwTitle}>
          <span className="nd-kv-label">{bwTypeLabel ? `带宽 · ${bwTypeLabel}` : '带宽'}</span>
          <span className="nd-kv-val mono">{bwText}</span>
        </div>
        <div className="nd-meta-cell">
          <span className="nd-kv-label">停机模式</span>
          <span className="nd-kv-val">
            {server.stop_mode === 'StopCharging' ? '节省停机' : '普通停机'}
          </span>
        </div>
        <div className="nd-meta-cell">
          <span className="nd-kv-label">最近同步</span>
          <span className="nd-kv-val mono">
            {server.status_checked_at ? timeAgo(server.status_checked_at) : '未同步'}
          </span>
        </div>
      </div>

      <div className="nd-two-col nd-row-gap">
        <div className="nd-section">
          <div className="nd-section-head">
            <span className="nd-section-title">
              <Gauge size={13} /> 本月流量
            </span>
            <span className="mono" style={{ fontSize: 11.5, color: 'var(--muted)' }}>
              阈值 {server.threshold_gb} / {server.quota_gb} GB
            </span>
          </div>
          <div className="nd-meter-wrap">
            <Meter
              used={usedGb}
              quota={server.quota_gb}
              threshold={server.threshold_gb}
              region={server.region_id}
            />
          </div>
          <div className="nd-grid nd-inner-grid" style={{ marginTop: 10 }}>
            <div className="nd-kv">
              <span className="nd-kv-label">距阈值余量</span>
              <span className="nd-kv-val mono" style={remainTone ? { color: remainTone } : undefined}>
                {thresholdRemain === null
                  ? '—'
                  : thresholdRemain >= 0
                    ? `余 ${gb(thresholdRemain)} GB`
                    : `超 ${gb(-thresholdRemain)} GB`}
              </span>
            </div>
            <div className="nd-kv">
              <span className="nd-kv-label">按当前日均预计</span>
              <span className="nd-kv-val mono">
                {projectedTrafficGb !== null ? `月底 ${gb(projectedTrafficGb, 1)} GB` : '—'}
              </span>
            </div>
          </div>
        </div>

        <div className="nd-section">
          <div className="nd-section-head">
            <span className="nd-section-title">
              <Radar size={13} /> vnstat 探针
            </span>
            <Badge tone={probeTone} pulse={probeState === 'active'}>
              {probeStateLabel}
            </Badge>
          </div>
          <div className="nd-grid nd-inner-grid">
            <div className="nd-kv">
              <span className="nd-kv-label">
                上报流量{probeEnabled ? ` · ${probeModeLabel}` : ''}
              </span>
              <span className="nd-kv-val mono">
                {probeEnabled && probeGb !== null ? `${gb(probeGb)} GB` : '—'}
              </span>
            </div>
            <div className="nd-kv">
              <span className="nd-kv-label">反向探针</span>
              <span
                className="nd-kv-val nd-np-status"
                style={{ color: npStatus.color }}
                title={npStatus.title}
              >
                <span className="nd-np-status-dot" style={{ background: npStatus.color }} />
                {npStatus.text}
              </span>
            </div>
          </div>
          {server.net_probe?.enabled && server.net_probe.server_enabled && server.net_probe.targets.length > 0 && (
            <div className="nd-np-strip">
              <span className="nd-kv-label">探活延迟</span>
              <div className="np-pills is-compact">
                {server.net_probe.targets.map((t) => (
                  <span
                    className={`np-pill ${!t.ok ? 'is-fail' : (t.rtt_ms ?? 0) >= 220 ? 'is-slow' : 'is-ok'} tabular`}
                    key={`${t.host}:${t.port}`}
                    title={`${mask.text(t.host)}:${t.port}`}
                  >
                    <i className="np-dot" />
                    <span>{t.label}</span>
                    <b>{t.ok ? (t.rtt_ms !== null ? `${t.rtt_ms}ms` : '通') : '超时'}</b>
                  </span>
                ))}
              </div>
            </div>
          )}
        </div>
      </div>

      <div className="nd-two-col">
        <div className="nd-section">
          <div className="nd-section-head">
            <span className="nd-section-title">
              <Globe2 size={13} /> 公网 IP 与解析
            </span>
            <button type="button" className="btn sm" disabled={eipPending} onClick={onReplaceEip}>
              <RotateCcw size={12} /> 更换 IP
            </button>
          </div>

          <div className="nd-grid nd-inner-grid">
            <div className="nd-kv">
              <span className="nd-kv-label">公网 IP</span>
              {server.public_ip ? (
                <button
                  type="button"
                  className="nd-kv-copy mono"
                  title="点击复制公网 IP"
                  onClick={() => {
                    void copyToClipboard(server.public_ip).then((ok) => {
                      if (ok) {
                        setCopied(true)
                        window.setTimeout(() => setCopied(false), 1400)
                      }
                    })
                  }}
                >
                  <span>{mask.ip(server.public_ip)}</span>
                  {copied ? (
                    <Check size={11} style={{ color: 'var(--green)', flexShrink: 0 }} />
                  ) : (
                    <Copy size={11} style={{ color: 'var(--muted)', flexShrink: 0 }} />
                  )}
                </button>
              ) : (
                <span className="nd-kv-val" style={{ color: 'var(--muted)' }}>
                  无公网 IP
                </span>
              )}
            </div>
            <div className="nd-kv">
              <span className="nd-kv-label">绑定域名</span>
              <span
                className="nd-kv-val mono"
                title={server.dns_record ? mask.domain(server.dns_record) : undefined}
                style={!server.dns_record ? { color: 'var(--muted)', fontWeight: 450 } : undefined}
              >
                {server.dns_record ? mask.domain(server.dns_record) : '未绑定 DDNS'}
              </span>
            </div>
          </div>

          {server.eip?.old_kept && (
            <div className="eip-kept-row">
              <span className="eip-kept-text">旧 IP：{mask.ip(server.eip.old_ip)}</span>
              <div style={{ display: 'inline-flex', gap: 6 }}>
                <button type="button" className="btn sm" onClick={onRollbackEip}>
                  回退
                </button>
                <button type="button" className="btn danger sm" onClick={onReleaseOldEip}>
                  释放
                </button>
              </div>
            </div>
          )}
        </div>

        <div className="nd-section">
          <div className="nd-section-head">
            <span className="nd-section-title">
              <Wallet size={13} /> 费用快照
            </span>
            <button type="button" className="btn sm" disabled={billingBusy} onClick={onBilling}>
              <RefreshCw size={12} className={billingBusy ? 'spin' : ''} /> 重查
            </button>
          </div>
          <div className="nd-grid nd-inner-grid">
            <div className="nd-kv">
              <span className="nd-kv-label">本月 {server.billing.cycle || ''}</span>
              <span className="nd-kv-val mono nd-kv-cost">
                <span>{money(server.billing.monthly_cost, server.billing.currency)}</span>
                {server.billing.projected_cost != null && (
                  <span
                    className="nd-kv-pred"
                    style={costWaived ? { color: 'var(--green)' } : undefined}
                    title={
                      costWaived
                        ? `按当前托管配置预测的整月折前消费；国际站账号整月消费低于 ${money(server.billing.waiver_threshold ?? null, server.billing.projected_currency || server.billing.currency)} 免单，预计实付 ${money(server.billing.projected_payable ?? null, server.billing.projected_currency || server.billing.currency)}`
                        : '按当前托管配置预测的整月费用（已出含今日账本 + 剩余时段）'
                    }
                  >
                    预测{' '}
                    {money(
                      server.billing.projected_cost,
                      server.billing.projected_currency || server.billing.currency,
                    )}
                    {costWaived ? '（免单）' : ''}
                  </span>
                )}
              </span>
            </div>
            <div className="nd-kv">
              <span className="nd-kv-label">账户余额</span>
              <span className="nd-kv-val mono">
                {money(server.billing.balance, server.billing.currency)}
              </span>
            </div>
          </div>
          {server.billing.error && (
            <div className="hint" style={{ color: 'var(--amber)', fontSize: 11.5 }}>
              {server.billing.error}
            </div>
          )}
        </div>
      </div>

      {server.remark && (
        <div className="nd-remark">
          <StickyNote size={13} style={{ color: 'var(--muted)', flexShrink: 0 }} />
          <span className="nd-remark-label">备注</span>
          <span className="nd-remark-text">{server.remark}</span>
        </div>
      )}
    </Modal>
  )
}
