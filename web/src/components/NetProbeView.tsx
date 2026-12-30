import { useCallback, useEffect, useState } from 'react'
import {
  AlertTriangle,
  ExternalLink,
  LoaderCircle,
  MapPin,
  Plus,
  Radio,
  RefreshCw,
  RotateCcw,
  Settings2,
  ShieldAlert,
  Trash2,
} from 'lucide-react'
import { api, post } from '../api'
import type { NetProbeAction, NetProbeItem, NetProbeSnapshot, NetProbeState, NetProbeTarget } from '../types'
import { useMask } from '../privacy'
import { regionLabel } from '../regions'
import { timeAgo } from '../time'
import { Badge, Empty, Modal, Segmented, type Tone } from './ui'

const ACTION_LABELS: Record<NetProbeAction, string> = {
  alert: '仅推送告警',
  failover: '组内故障转移',
  replace_eip: '自动更换 EIP',
}

const ACTION_HINTS: Record<NetProbeAction, string> = {
  alert: '确认全部探活节点不可达且海外基准正常时，仅推送告警通知并记录事件，不做任何自动变更。',
  failover: '若该实例为联合换班组或均衡组当前当班机，自动切换至组内其他健康成员并同步 DDNS；单机保活或无可用备机时降级为仅告警。',
  replace_eip: '满足全部安全护栏后自动执行 4 步无损换 EIP 并同步 DDNS（受每日熔断上限与冷却时间保护）；预检未通过时降级为仅告警。',
}

function stateBadge(item: NetProbeItem): { tone: Tone; text: string; pulse?: boolean } {
  if (!item.probe_enabled) {
    return { tone: 'gray', text: '未装探针' }
  }
  if (!item.enabled || !item.server_enabled) {
    return { tone: 'gray', text: '未开启' }
  }
  const map: Record<NetProbeState, { tone: Tone; text: string; pulse?: boolean }> = {
    disabled: { tone: 'gray', text: '未开启' },
    no_probe: { tone: 'gray', text: '未装探针' },
    upgrade_needed: { tone: 'amber', text: '待重装探针' },
    pending: { tone: 'blue', text: '等待上报' },
    stale: { tone: 'amber', text: '上报超时' },
    idle: { tone: 'gray', text: '已停机' },
    ok: { tone: 'green', text: '连通正常', pulse: true },
    degraded: { tone: 'amber', text: '部分异常' },
    suspected: {
      tone: 'amber',
      text: `复核中 ${item.fail_streak}/${item.confirm_rounds}`,
      pulse: true,
    },
    blocked: { tone: 'red', text: '确认阻断', pulse: true },
    local_down: { tone: 'amber', text: '本机外网异常' },
  }
  return map[item.state] ?? { tone: 'gray', text: item.state }
}

function rttClass(rtt: number | null, ok: boolean): string {
  if (!ok) return 'is-fail'
  if (rtt === null) return 'is-ok'
  if (rtt >= 220) return 'is-slow'
  return 'is-ok'
}

export default function NetProbeView({ onChanged }: { onChanged?: () => void } = {}) {
  const mask = useMask()
  const [snap, setSnap] = useState<NetProbeSnapshot | null>(null)
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [cfgError, setCfgError] = useState('')

  // 配置弹窗草稿
  const [cfgOpen, setCfgOpen] = useState(false)
  const [saving, setSaving] = useState(false)
  const [draftTargets, setDraftTargets] = useState<NetProbeTarget[]>([])
  const [draftIntl, setDraftIntl] = useState('1.1.1.1:443')
  const [draftTimeout, setDraftTimeout] = useState('3')
  const [draftRounds, setDraftRounds] = useState('3')
  const [draftAction, setDraftAction] = useState<NetProbeAction>('alert')
  const [draftCooldown, setDraftCooldown] = useState('60')
  const [draftCap, setDraftCap] = useState('1')
  const [draftKeepOld, setDraftKeepOld] = useState(false)
  const [newLabel, setNewLabel] = useState('')
  const [newHostPort, setNewHostPort] = useState('')

  const load = useCallback(async (manual = false) => {
    if (manual) setRefreshing(true)
    try {
      const data = await api<NetProbeSnapshot>('/api/v1/netprobe')
      setSnap(data)
      if (manual) setError('')
    } catch (err) {
      setError(err instanceof Error ? err.message : '反向探针数据读取失败')
    } finally {
      setLoading(false)
      if (manual) setRefreshing(false)
    }
  }, [])

  useEffect(() => {
    void load()
    const timer = window.setInterval(() => void load(), 15_000)
    return () => window.clearInterval(timer)
  }, [load])

  function openConfig() {
    if (!snap) return
    const c = snap.config
    setDraftTargets(c.targets.map((t) => ({ ...t })))
    setDraftIntl(c.intl_target)
    setDraftTimeout(String(c.timeout))
    setDraftRounds(String(c.confirm_rounds))
    setDraftAction(c.action)
    setDraftCooldown(String(c.cooldown_min))
    setDraftCap(String(c.daily_eip_cap))
    setDraftKeepOld(Boolean(c.keep_old_eip))
    setNewLabel('')
    setNewHostPort('')
    setCfgError('')
    setCfgOpen(true)
  }

  async function toggleEnabled(next: boolean) {
    if (busy) return
    setBusy(true)
    setError('')
    try {
      const data = await post<NetProbeSnapshot>('/api/v1/netprobe/settings', { enabled: next })
      setSnap(data)
      onChanged?.()
    } catch (err) {
      setError(err instanceof Error ? err.message : '切换总开关失败')
    } finally {
      setBusy(false)
    }
  }

  const [busyServers, setBusyServers] = useState<Set<number>>(() => new Set())

  async function withServerBusy(serverId: number, fn: () => Promise<void>) {
    if (busyServers.has(serverId)) return
    setBusyServers((cur) => new Set(cur).add(serverId))
    try {
      await fn()
    } finally {
      setBusyServers((cur) => {
        const next = new Set(cur)
        next.delete(serverId)
        return next
      })
    }
  }

  async function toggleServerEnabled(serverId: number, next: boolean) {
    await withServerBusy(serverId, async () => {
      setError('')
      try {
        const data = await post<NetProbeSnapshot>(`/api/v1/netprobe/servers/${serverId}/enabled`, {
          enabled: next,
        })
        setSnap(data)
        onChanged?.()
      } catch (err) {
        setError(err instanceof Error ? err.message : '切换该实例反向探针失败')
      }
    })
  }

  async function toggleAutoHeal(serverId: number, next: boolean) {
    await withServerBusy(serverId, async () => {
      setError('')
      try {
        const data = await post<NetProbeSnapshot>(`/api/v1/netprobe/servers/${serverId}/auto-heal`, {
          auto_heal: next,
        })
        setSnap(data)
      } catch (err) {
        setError(err instanceof Error ? err.message : '更新本机处置开关失败')
      }
    })
  }

  async function resetServer(serverId: number) {
    await withServerBusy(serverId, async () => {
      setError('')
      try {
        const data = await post<NetProbeSnapshot>(`/api/v1/netprobe/servers/${serverId}/reset`, {})
        setSnap(data)
      } catch (err) {
        setError(err instanceof Error ? err.message : '重置失败')
      }
    })
  }

  function addDraftTarget() {
    const raw = newHostPort.trim()
    if (!raw) return
    let host = raw
    let port = 80
    if (raw.startsWith('[')) {
      const closeIdx = raw.indexOf(']')
      if (closeIdx < 2) {
        setCfgError('IPv6 格式应为 [2400:3200::1] 或 [2400:3200::1]:80')
        return
      }
      host = raw.slice(1, closeIdx).trim()
      const tail = raw.slice(closeIdx + 1).trim()
      if (tail) {
        if (!tail.startsWith(':')) {
          setCfgError('IPv6 端口格式应为 [ipv6]:端口')
          return
        }
        const parsed = Number(tail.slice(1).trim())
        if (!Number.isInteger(parsed) || parsed < 1 || parsed > 65535) {
          setCfgError('端口应为 1–65535 的整数')
          return
        }
        port = parsed
      }
    } else if (raw.includes(':')) {
      const firstColon = raw.indexOf(':')
      const lastColon = raw.lastIndexOf(':')
      if (firstColon === lastColon) {
        host = raw.slice(0, lastColon).trim()
        const parsed = Number(raw.slice(lastColon + 1).trim())
        if (!Number.isInteger(parsed) || parsed < 1 || parsed > 65535) {
          setCfgError('端口应为 1–65535 的整数，例如 sh-ct-v4.ip.zstaticcdn.com:80')
          return
        }
        port = parsed
      } else {
        // 裸 IPv6 地址（多个冒号）：不拆末尾段，按默认 80 端口处理
        host = raw
        port = 80
      }
    }
    if (!host || /\s/.test(host)) {
      setCfgError('请填写合法的域名或 IP（可带 :端口，默认 80）')
      return
    }
    if (draftTargets.length >= 8) {
      setCfgError('最多支持 8 个国内探活节点')
      return
    }
    const label = newLabel.trim() || `节点 ${draftTargets.length + 1}`
    setDraftTargets((cur) => [
      ...cur,
      { id: `custom-${Date.now().toString(36).slice(-4)}`, label, host, port },
    ])
    setNewLabel('')
    setNewHostPort('')
    setCfgError('')
  }

  async function saveConfig() {
    if (saving || !snap) return
    if (draftTargets.length === 0) {
      setCfgError('至少保留 1 个国内探活节点')
      return
    }
    setSaving(true)
    setCfgError('')
    try {
      const data = await post<NetProbeSnapshot>('/api/v1/netprobe/settings', {
        targets: draftTargets,
        intl_target: draftIntl.trim(),
        timeout: Number(draftTimeout),
        confirm_rounds: Number(draftRounds),
        action: draftAction,
        cooldown_min: Number(draftCooldown),
        daily_eip_cap: Number(draftCap),
        keep_old_eip: draftKeepOld,
      })
      setSnap(data)
      setCfgOpen(false)
    } catch (err) {
      setCfgError(err instanceof Error ? err.message : '保存探活配置失败')
    } finally {
      setSaving(false)
    }
  }

  const cfg = snap?.config
  const items = snap?.items ?? []

  return (
    <>
      <div className="page-head">
        <div>
          <h1>反向探针</h1>
          <p>
            复用流量探针每分钟向指定探活节点发起轻量 TCP 握手探测，第一时间发现公网 IP 阻断或线路异常；连续确认阻断且海外基准正常时，自动推送告警、故障转移或更换 EIP。
          </p>
        </div>
      </div>

      {loading && !snap ? (
        <div className="card card-pad cost-loading">
          <LoaderCircle size={16} className="spin" /> 正在读取反向探针状态…
        </div>
      ) : (
        <>
          {cfg && (
            <div className="card dns-provider-bar cost-topbar">
              <div className="dns-provider-bar-main">
                <div className="dns-provider-master">
                  <button
                    type="button"
                    role="switch"
                    aria-checked={cfg.enabled}
                    aria-label="反向探针总开关"
                    className={`switch${cfg.enabled ? ' on' : ''}`}
                    disabled={busy}
                    onClick={() => void toggleEnabled(!cfg.enabled)}
                  />
                  <span className="dns-provider-master-label">
                    {cfg.enabled ? '反向探针已开启' : '反向探针未开启'}
                  </span>
                </div>
              </div>
              <div className="dns-provider-bar-right">
                <div className="dns-provider-chips">
                  <span className="dns-provider-chip">{cfg.targets.length} 个探活节点</span>
                  <span className="dns-provider-chip">连续 {cfg.confirm_rounds} 轮确认</span>
                  <span className="dns-provider-chip">策略：{ACTION_LABELS[cfg.action]}</span>
                </div>
                <button type="button" className="btn" onClick={openConfig}>
                  <Settings2 size={14} />
                  探针配置
                </button>
                <button
                  type="button"
                  className="btn primary"
                  title="刷新面板已收到的最新探针心跳"
                  onClick={() => void load(true)}
                  disabled={loading || refreshing}
                >
                  <RefreshCw size={14} className={refreshing ? 'spin' : ''} />
                  刷新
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

          <div className="card cost-table-card">
            {items.length === 0 ? (
              <Empty icon={<Radio size={20} />} title="还没有实例">
                先在「实例管理」页添加实例并启用 vnstat 流量探针，再在此逐台开启反向探针。
              </Empty>
            ) : (
              <div className="np-table">
                <div className="np-line np-line-head" aria-hidden="true">
                  <span>实例</span>
                  <span>站点地域</span>
                  <span>状态</span>
                  <span>探活节点延迟</span>
                  <span>处置策略</span>
                  <span>反向探针</span>
                </div>
                {items.map((item) => {
                  const badge = stateBadge(item)
                  const active = Boolean(cfg?.enabled && item.server_enabled)
                  return (
                    <div className={`np-line is-${item.state}`} key={item.server_id}>
                      <div className="cost-cell-main">
                        <strong title={item.label}>{item.label || '未命名'}</strong>
                        <div className="cost-meta">
                          <code className="cost-instance inst-id">
                            {item.public_ip ? mask.ip(item.public_ip) : '无公网 IP'}
                          </code>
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

                      <div className="np-cell-status" data-label="状态">
                        <Badge tone={badge.tone} pulse={badge.pulse}>
                          {badge.text}
                        </Badge>
                        <span className="np-meta-time">
                          {!item.probe_enabled
                            ? '需装流量探针'
                            : !cfg?.enabled
                              ? '总开关已关'
                              : !item.server_enabled
                                ? '默认关闭'
                                : item.checked_at
                                  ? timeAgo(item.checked_at)
                                  : '尚未上报'}
                        </span>
                      </div>

                      <div className="np-cell-targets" data-label="探活节点延迟">
                        <div className="np-pills">
                          {active && item.state !== 'idle' && item.targets.length > 0 ? (
                            item.targets.map((t) => (
                              <span
                                className={`np-pill ${rttClass(t.rtt_ms, t.ok)} tabular`}
                                key={`${t.host}:${t.port}`}
                                title={`${t.host}:${t.port}`}
                              >
                                <i className="np-dot" />
                                <span>{t.label}</span>
                                <b>{t.ok ? (t.rtt_ms !== null ? `${t.rtt_ms}ms` : '通') : '超时'}</b>
                              </span>
                            ))
                          ) : (
                            <span className="np-empty-hint">
                              {!item.probe_enabled
                                ? '需先在实例设置中启用 vnstat 探针'
                                : !cfg?.enabled
                                  ? '打开上方总开关后下发'
                                  : !item.server_enabled
                                    ? '打开右侧开关后将在下次心跳开始探测'
                                    : item.upgrade_needed
                                      ? '旧版探针运行中，重跑安装命令即可上报'
                                      : item.state === 'idle'
                                        ? '实例已停机，暂停反向探测'
                                        : '等待下一次 60 秒心跳上报延迟…'}
                            </span>
                          )}
                        </div>
                        {active && item.last_action_note && (
                          <div className="np-inline-note">{item.last_action_note}</div>
                        )}
                      </div>

                      <div className="np-cell-actions" data-label="处置策略">
                        {cfg && cfg.action !== 'alert' && active && item.probe_enabled ? (
                          <label
                            className="np-auto-toggle"
                            title="关闭后即使确认阻断也仅发告警，不对此实例自动切班或换 IP"
                          >
                            <span>自动</span>
                            <button
                              type="button"
                              role="switch"
                              aria-checked={item.auto_heal}
                              aria-label={`${item.label} 自动处置`}
                              className={`switch${item.auto_heal ? ' on' : ''}`}
                              onClick={() => void toggleAutoHeal(item.server_id, !item.auto_heal)}
                            />
                          </label>
                        ) : (
                          <span className="np-meta-time">
                            {active ? ACTION_LABELS[cfg?.action ?? 'alert'] : '—'}
                          </span>
                        )}
                        {active && cfg?.action === 'replace_eip' && (
                          <span className="np-meta-cap tabular">
                            换IP {item.daily_eip_count}/{item.daily_eip_cap}
                          </span>
                        )}
                        {(item.fail_streak > 0 || item.last_action_at > 0) && (
                          <button
                            type="button"
                            className="btn ghost sm"
                            title="清零连续阻断计数与冷却计时"
                            onClick={() => void resetServer(item.server_id)}
                          >
                            <RotateCcw size={12} />
                            重置
                          </button>
                        )}
                      </div>

                      <div className="np-cell-switch" data-label="反向探针">
                        <button
                          type="button"
                          role="switch"
                          aria-checked={item.server_enabled}
                          aria-label={`${item.label} 开启反向探针`}
                          className={`switch${item.server_enabled ? ' on' : ''}`}
                          disabled={!item.probe_enabled}
                          title={
                            !item.probe_enabled
                              ? '需先在「实例管理」设置中启用 vnstat 流量探针'
                              : item.server_enabled
                                ? '点击关闭此实例的反向探针'
                                : '默认关闭，点击为此实例开启反向探针'
                          }
                          onClick={() => void toggleServerEnabled(item.server_id, !item.server_enabled)}
                        />
                      </div>
                    </div>
                  )
                })}
              </div>
            )}
          </div>
        </>
      )}

      {cfgOpen && snap && (
        <Modal
          wide
          title="反向探针配置"
          icon={<Settings2 size={15} style={{ color: 'var(--accent)' }} />}
          onClose={() => setCfgOpen(false)}
          footer={
            <div className="dns-modal-foot">
              <div className="dns-modal-foot-left">
                <button
                  type="button"
                  className="btn sm"
                  onClick={() => {
                    setDraftTargets(snap.defaults.targets.map((t) => ({ ...t })))
                    setDraftIntl(snap.defaults.intl_target)
                  }}
                >
                  <RotateCcw size={13} />
                  恢复上海三网默认
                </button>
              </div>
              <div className="dns-modal-foot-right">
                <button
                  type="button"
                  className="btn"
                  onClick={() => setCfgOpen(false)}
                  disabled={saving}
                >
                  取消
                </button>
                <button
                  type="button"
                  className="btn primary"
                  onClick={() => void saveConfig()}
                  disabled={saving}
                >
                  {saving ? <LoaderCircle size={13} className="spin" /> : null} 保存并热下发
                </button>
              </div>
            </div>
          }
        >
          <div className="np-cfg-form">
            {cfgError && (
              <div className="auth-error">
                <AlertTriangle size={14} />
                {cfgError}
              </div>
            )}
            <div className="field">
              <div className="np-cfg-label-row">
                <label>TCP 探活目标（默认上海电信 / 联通 / 移动，支持自定义）</label>
                <a
                  href="https://www.zstaticcdn.com/"
                  target="_blank"
                  rel="noreferrer"
                  className="np-ext-link"
                >
                  Zstatic 节点目录 <ExternalLink size={11} />
                </a>
              </div>
              <div className="np-target-list">
                {draftTargets.map((t, idx) => (
                  <div className="np-target-item" key={`${t.host}-${t.port}-${idx}`}>
                    <span className="np-target-label">{t.label}</span>
                    <code className="np-target-addr mono">
                      {t.host}:{t.port}
                    </code>
                    <button
                      type="button"
                      className="btn ghost sm"
                      aria-label="删除目标"
                      disabled={draftTargets.length <= 1}
                      onClick={() =>
                        setDraftTargets((cur) => cur.filter((_, i) => i !== idx))
                      }
                    >
                      <Trash2 size={12} />
                    </button>
                  </div>
                ))}
              </div>
              <div className="np-target-add">
                <input
                  className="input"
                  placeholder="节点名称（如 广州电信）"
                  value={newLabel}
                  onChange={(e) => setNewLabel(e.target.value)}
                />
                <input
                  className="input mono"
                  placeholder="域名或 IP:端口（如 gz-ct-v4.ip.zstaticcdn.com:80）"
                  value={newHostPort}
                  onChange={(e) => setNewHostPort(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') {
                      e.preventDefault()
                      addDraftTarget()
                    }
                  }}
                />
                <button type="button" className="btn" onClick={addDraftTarget}>
                  <Plus size={13} /> 添加
                </button>
              </div>
              <div className="hint">
                每次上报并发探测全部节点；只要任意 1 个通即清零失败计数。保存后 60 秒内自动同步到所有已装探针，无需重装。
              </div>
            </div>

            <div className="np-cfg-grid">
              <div className="field">
                <label htmlFor="npRounds">逐级确认轮数（防误判）</label>
                <input
                  id="npRounds"
                  className="input mono"
                  inputMode="numeric"
                  value={draftRounds}
                  onChange={(e) => setDraftRounds(e.target.value)}
                />
                <div className="hint">2–10 轮（默认 3 轮 ≈ 3 分钟；每轮全断时探针还会等 5 秒二次复核）。</div>
              </div>
              <div className="field">
                <label htmlFor="npTimeout">单次 TCP 超时（秒）</label>
                <input
                  id="npTimeout"
                  className="input mono"
                  inputMode="numeric"
                  value={draftTimeout}
                  onChange={(e) => setDraftTimeout(e.target.value)}
                />
                <div className="hint">2–8 秒（默认 3 秒）。</div>
              </div>
              <div className="field">
                <label htmlFor="npIntl">海外基准验证节点</label>
                <input
                  id="npIntl"
                  className="input mono"
                  value={draftIntl}
                  onChange={(e) => setDraftIntl(e.target.value)}
                />
                <div className="hint">国内全断时顺手验证海外连通性，排除 VPS 自身断网误判。</div>
              </div>
            </div>

            <div className="field">
              <label>确认阻断后的处置策略</label>
              <Segmented
                value={draftAction}
                options={[
                  { value: 'alert', label: '仅告警（推荐）' },
                  { value: 'failover', label: '组内故障转移' },
                  { value: 'replace_eip', label: '自动换 EIP + DDNS' },
                ]}
                onChange={(v) => setDraftAction(v as NetProbeAction)}
              />
              <div className="hint">{ACTION_HINTS[draftAction]}</div>
            </div>

            {draftAction === 'replace_eip' && (
              <div className="audit-confirm">
                <div className="audit-confirm-head">
                  <ShieldAlert size={15} style={{ color: 'var(--amber)' }} />
                  <strong>自动更换 EIP 已内置 5 道防误换硬护栏（不推荐）</strong>
                </div>
                <p className="audit-confirm-note">
                  仅在同时满足「配置 ≥ 2 个国内节点 + 单轮 5 秒二次复核全断 + 连续 {draftRounds || 3} 轮全断 + 海外基准正常 + 单机开关开启 + 未超冷却与每日熔断上限」时才会入队执行无损换 IP；任意条件不满足均自动降级为仅告警。
                </p>
              </div>
            )}

            <div className="np-cfg-grid">
              <div className="field">
                <label htmlFor="npCooldown">处置冷却时间（分钟）</label>
                <input
                  id="npCooldown"
                  className="input mono"
                  inputMode="numeric"
                  value={draftCooldown}
                  onChange={(e) => setDraftCooldown(e.target.value)}
                />
                <div className="hint">15–1440 分钟（默认 60 分钟），同机冷却内不重复触发。</div>
              </div>
              {draftAction === 'replace_eip' && (
                <>
                  <div className="field">
                    <label htmlFor="npCap">单机每日换 IP 熔断上限</label>
                    <input
                      id="npCap"
                      className="input mono"
                      inputMode="numeric"
                      value={draftCap}
                      onChange={(e) => setDraftCap(e.target.value)}
                    />
                    <div className="hint">1–3 次/天（默认 1 次），达上限当天强制降级为仅告警。</div>
                  </div>
                  <div className="field">
                    <label>自动换 IP 后保留旧 IP</label>
                    <div style={{ paddingTop: 6 }}>
                      <button
                        type="button"
                        role="switch"
                        aria-checked={draftKeepOld}
                        aria-label="自动换 IP 后保留旧 IP"
                        className={`switch${draftKeepOld ? ' on' : ''}`}
                        onClick={() => setDraftKeepOld((v) => !v)}
                      />
                    </div>
                    <div className="hint">默认关闭（换完释放旧 IP 避免保有费）。</div>
                  </div>
                </>
              )}
            </div>
          </div>
        </Modal>
      )}
    </>
  )
}
