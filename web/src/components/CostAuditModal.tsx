import { useEffect, useMemo, useState } from 'react'
import {
  AlertTriangle,
  CheckCircle2,
  ExternalLink,
  HardDrive,
  Info,
  LoaderCircle,
  MapPin,
  Radar,
  ShieldAlert,
  ShieldCheck,
  Trash2,
} from 'lucide-react'
import { api, post, SLOW_TIMEOUT_MS } from '../api'
import type { CostAuditItem, CostAuditKind, CostAuditResult } from '../types'
import { useMask } from '../privacy'
import { regionLabel } from '../regions'
import { Badge, Modal, Segmented, type Tone } from './ui'

const CURRENCY_SIGN: Record<string, string> = {
  CNY: '¥',
  USD: '$',
  HKD: 'HK$',
  JPY: 'JP¥',
  EUR: '€',
  GBP: '£',
}

function money(value: number, currency: string, digits = 2): string {
  const sign = CURRENCY_SIGN[currency] ?? `${currency} `
  return `${sign}${value.toFixed(digits)}`
}

function formatTime(ts: number): string {
  if (!ts) return '尚未体检'
  const d = new Date(ts * 1000)
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}

const KIND_META: Record<CostAuditKind, { label: string; tone: Tone }> = {
  idle_eip: { label: '闲置 EIP', tone: 'red' },
  unattached_disk: { label: '未挂载云盘', tone: 'amber' },
  keep_charging: { label: '普通停机扣费', tone: 'red' },
  orphan_snapshot: { label: '非镜像快照', tone: 'gray' },
  oss_billing: { label: 'OSS 对象存储', tone: 'blue' },
  billed_orphan: { label: '账单未纳管项', tone: 'amber' },
}

function consoleLinkOf(item: CostAuditItem): { url: string; label: string } {
  const intl = item.site === 'international'
  const root = intl ? 'alibabacloud.com' : 'aliyun.com'
  const region = encodeURIComponent(item.region_id || 'cn-hongkong')
  switch (item.kind) {
    case 'oss_billing':
      return { url: `https://oss.console.${root}/buckets`, label: '打开 OSS 控制台' }
    case 'billed_orphan':
      return {
        url: intl
          ? 'https://usercenter2-intl.aliyun.com/finance/bill-manage/bill-overview'
          : 'https://usercenter2.aliyun.com/finance/bill-manage/bill-overview',
        label: '查看账单明细',
      }
    case 'idle_eip':
      return { url: `https://vpc.console.${root}/eip/${region}/eips`, label: 'EIP 控制台' }
    case 'unattached_disk':
      return { url: `https://ecs.console.${root}/storage/disks/region/${region}`, label: '云盘控制台' }
    case 'orphan_snapshot':
      return { url: `https://ecs.console.${root}/storage/snapshots/region/${region}`, label: '快照控制台' }
    case 'keep_charging':
      return { url: `https://ecs.console.${root}/server/${region}/detail`, label: 'ECS 控制台' }
    default:
      return { url: `https://home.console.${root}/`, label: '阿里云控制台' }
  }
}

type FilterTab = 'all' | 'paid' | 'free' | 'bill'

export default function CostAuditModal({
  onClose,
  onAuditChange,
}: {
  onClose: () => void
  onAuditChange?: (audit: CostAuditResult | null) => void
}) {
  const mask = useMask()
  const [audit, setAudit] = useState<CostAuditResult | null>(null)
  const [loading, setLoading] = useState(true)
  const [scanning, setScanning] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [filter, setFilter] = useState<FilterTab>('all')

  // 单项清理确认弹窗状态
  const [pendingItem, setPendingItem] = useState<CostAuditItem | null>(null)
  const [confirmInput, setConfirmInput] = useState('')
  const [acting, setActing] = useState(false)

  useEffect(() => {
    let cancelled = false
    api<{ audit: CostAuditResult | null }>('/api/v1/cost/audit')
      .then((res) => {
        if (!cancelled) {
          setAudit(res.audit)
          onAuditChange?.(res.audit)
        }
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : '体检缓存读取失败')
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [])

  async function runScan() {
    if (scanning) return
    setScanning(true)
    setError('')
    setNotice('')
    try {
      const res = await post<{ audit: CostAuditResult }>('/api/v1/cost/audit/scan', {}, SLOW_TIMEOUT_MS)
      setAudit(res.audit)
      onAuditChange?.(res.audit)
      setFilter('all')
    } catch (err) {
      setError(err instanceof Error ? err.message : '费用排雷失败')
    } finally {
      setScanning(false)
    }
  }

  function openConfirm(item: CostAuditItem) {
    setError('')
    setNotice('')
    setConfirmInput('')
    setPendingItem(item)
  }

  async function executeAction() {
    if (!pendingItem || acting) return
    if (pendingItem.require_confirm_id && confirmInput.trim() !== pendingItem.resource_id) {
      setError('输入的资源 ID 不一致，请完整核对后再确认')
      return
    }
    setActing(true)
    setError('')
    try {
      const res = await post<{ ok: boolean; message: string; audit: CostAuditResult | null }>(
        '/api/v1/cost/audit/action',
        {
          action: pendingItem.action,
          account_key: pendingItem.account_key,
          region_id: pendingItem.region_id,
          resource_id: pendingItem.resource_id,
          confirm_id: confirmInput.trim(),
        },
        SLOW_TIMEOUT_MS,
      )
      if (res.audit) {
        setAudit(res.audit)
        onAuditChange?.(res.audit)
      } else if (audit) {
        const nextItems = audit.items.filter(
          (it) =>
            !(
              it.resource_id === pendingItem.resource_id &&
              it.account_key === pendingItem.account_key
            ),
        )
        const nextTotals: Record<string, number> = {}
        for (const it of nextItems) {
          if (it.monthly_loss > 0) {
            const cur = it.currency || 'CNY'
            nextTotals[cur] = Number(((nextTotals[cur] ?? 0) + it.monthly_loss).toFixed(4))
          }
        }
        const nextAudit: CostAuditResult = {
          ...audit,
          items: nextItems,
          total_count: nextItems.length,
          paid_count: nextItems.filter((it) => !(it.free_tier && it.monthly_loss <= 1e-9)).length,
          free_count: nextItems.filter((it) => Boolean(it.free_tier && it.monthly_loss <= 1e-9)).length,
          totals_by_currency: nextTotals,
        }
        setAudit(nextAudit)
        onAuditChange?.(nextAudit)
      }
      const saved =
        pendingItem.monthly_loss > 0 && !pendingItem.free_tier
          ? `（预计每月减少约 ${money(pendingItem.monthly_loss, pendingItem.currency, pendingItem.currency === 'USD' ? 3 : 2)} 扣费）`
          : ''
      setNotice(`${res.message || '操作已完成'}${saved}`)
      setPendingItem(null)
      setConfirmInput('')
    } catch (err) {
      setError(err instanceof Error ? err.message : '清理操作失败')
    } finally {
      setActing(false)
    }
  }

  const items = audit?.items ?? []
  const filteredItems = useMemo(() => {
    if (filter === 'paid') return items.filter((it) => !(it.free_tier && it.monthly_loss <= 1e-9))
    if (filter === 'free') return items.filter((it) => Boolean(it.free_tier && it.monthly_loss <= 1e-9))
    if (filter === 'bill') return items.filter((it) => it.kind === 'oss_billing' || it.kind === 'billed_orphan')
    return items
  }, [items, filter])

  const lossSummary = useMemo(() => {
    const entries = Object.entries(audit?.totals_by_currency ?? {}).filter(([, v]) => v > 0)
    if (entries.length === 0) return '暂无持续扣费'
    return entries.map(([cur, val]) => `${money(val, cur, cur === 'USD' ? 3 : 2)}/月`).join(' + ')
  }, [audit])

  const billCount = useMemo(
    () => items.filter((it) => it.kind === 'oss_billing' || it.kind === 'billed_orphan').length,
    [items],
  )

  return (
    <Modal
      wide
      title="费用排雷"
      icon={<ShieldCheck size={16} style={{ color: 'var(--accent)' }} />}
      onClose={onClose}
      footer={
        <>
          <span className="foot-note">
            快照 5 GiB 免费额度内归入「免费留存」；OSS 等未纳管扣费项点击「控制台」直达清理
          </span>
          <span className="spacer" />
          <button type="button" className="btn primary" onClick={onClose}>
            关闭
          </button>
        </>
      }
    >
      {/* 精简顶栏：估算月损 + 扫描时间 + 重新扫描按钮，首屏直接露出排雷列表 */}
      <div className="audit-head">
        <div className="audit-head-copy">
          <div className="audit-head-title">
            {audit ? (
              audit.paid_count > 0 ? (
                <>
                  检出 <span style={{ color: 'var(--red)' }}>{audit.paid_count} 项</span> 持续扣费 · 估算月损{' '}
                  <span className="mono" style={{ color: 'var(--red)' }}>
                    {lossSummary}
                  </span>
                </>
              ) : (
                <span style={{ color: 'var(--green)' }}>未检出持续扣费隐患</span>
              )
            ) : (
              '全账号只读排雷 · 实时资源 + 日账单核验'
            )}
          </div>
          <div className="audit-head-sub">
            {audit
              ? `上次扫描 ${formatTime(audit.scanned_at)} · ${audit.accounts_scanned} 个账号 / ${audit.regions_scanned} 个地域`
              : '仅在手动点击时扫描，排查闲置 EIP、未挂载云盘、孤儿快照、普通停机与 OSS 残留'}
          </div>
        </div>
        <button
          type="button"
          className="btn primary"
          onClick={() => void runScan()}
          disabled={scanning || loading}
        >
          {scanning ? <LoaderCircle size={14} className="spin" /> : <Radar size={14} />}
          {scanning ? '正在排雷…' : audit ? '重新排雷' : '立即排雷'}
        </button>
      </div>

      {/* 扫描覆盖项提示：清楚列出排查的 5 类隐形扣费来源 */}
      <div className="audit-scope">
        <span className="audit-scope-label">扫描范围</span>
        <div className="audit-scope-tags">
          <span title="未绑定 ECS 的弹性公网 IP（按小时收保有费）">闲置 EIP</span>
          <span title="状态为待挂载的按量云盘（未删仍按容量计费）">未挂载云盘</span>
          <span title="未被自定义镜像引用的独立快照（识别 5 GiB 免费额度）">非镜像快照</span>
          <span title="停机后仍按规格计费的普通停机 ECS（KeepCharging）">普通停机 ECS</span>
          <span title="通过近 30 天 BSS 日账单识别 OSS 及未纳管资源扣费，无需额外 OSS 权限">
            账单残留项（OSS / 未纳管）
          </span>
        </div>
      </div>

      {notice && (
        <div className="audit-banner is-ok audit-banner-between">
          <div className="audit-banner-left">
            <CheckCircle2 size={14} />
            <span>{mask.text(notice)}</span>
          </div>
          <button
            type="button"
            className="btn sm"
            onClick={() => void runScan()}
            disabled={scanning}
          >
            重新核验
          </button>
        </div>
      )}

      {error && (
        <div className="auth-error">
          <AlertTriangle size={14} />
          <span>{error}</span>
        </div>
      )}

      {/* 权限或单地域网络降级告警 */}
      {audit && audit.warnings.length > 0 && (() => {
        const isPerm = (w: { kind?: string; scope: string; message: string }) =>
          w.kind === 'auth' || w.scope.includes('需 Aliyun') || w.message.includes('未获准执行')
        const hasPerm = audit.warnings.some(isPerm)
        const hasOther = audit.warnings.some((w) => !isPerm(w))
        const heading =
          hasPerm && hasOther
            ? '部分检查项权限不足或请求失败已跳过（其余检查仍正常完成）：'
            : hasPerm
              ? '部分检查项权限不足（其余检查仍正常完成）：'
              : '部分检查项网络异常已跳过，可点击「重新排雷」重试（其余检查仍正常完成）：'
        return (
          <div className="audit-banner is-warn">
            <Info size={14} />
            <div className="audit-warn-list">
              <strong>{heading}</strong>
              {audit.warnings.map((w, idx) => (
                <span key={`${w.account_key}-${w.region_id}-${idx}`}>
                  {w.account_label}
                  {w.region_id ? ` · ${regionLabel(w.region_id)}` : ''} · {w.scope}：{w.message}
                </span>
              ))}
            </div>
          </div>
        )
      })()}

      {/* 二次确认面板（原地展开，防止误删云盘/快照） */}
      {pendingItem && (
        <div className="audit-confirm">
          <div className="audit-confirm-head">
            <ShieldAlert size={15} style={{ color: 'var(--red)' }} />
            <strong>确认执行：{pendingItem.action_label}</strong>
          </div>
          <p className="audit-confirm-desc">
            目标资源：<code className="inst-id">{pendingItem.require_confirm_id ? pendingItem.resource_id : mask.id(pendingItem.resource_id)}</code>（{pendingItem.account_label} ·{' '}
            {regionLabel(pendingItem.region_id)}）
          </p>
          {pendingItem.action === 'switch_stop_charging' ? (
            <p className="audit-confirm-note">
              阿里云不支持对已停机实例直接改停机模式，面板将先短暂开机再下发「节省停机（StopCharging）」，全程约 20–60 秒，可能产生极少量开机计算费；若实例规格不支持节省停机将如实提示。
            </p>
          ) : pendingItem.require_confirm_id ? (
            <>
              <p className="audit-confirm-note is-danger">
                此操作不可逆，删除后数据无法恢复！请先确认该{pendingItem.kind === 'unattached_disk' ? '云盘' : '快照'}内没有需要保留的数据，并在下方输入完整资源 ID 确认：
              </p>
              <input
                className="input mono"
                placeholder={`请输入 ${pendingItem.resource_id}`}
                value={confirmInput}
                onChange={(e) => setConfirmInput(e.target.value)}
                disabled={acting}
              />
            </>
          ) : pendingItem.meta?.bw_pkg ? (
            <p className="audit-confirm-note">
              将先自动从共享带宽包 <code className="inst-id">{mask.id(String(pendingItem.meta.bw_pkg))}</code> 移出，随后永久释放该公网 IP（释放后不可找回）；已自动核验该 EIP 不属于面板「换 IP」预留的回退 IP。
            </p>
          ) : (
            <p className="audit-confirm-note">
              释放后该公网 IP 将永久回收且不可找回；已自动核验该 EIP 不属于面板「换 IP」预留的回退 IP。
            </p>
          )}
          <div className="audit-confirm-actions">
            <button
              type="button"
              className="btn"
              onClick={() => {
                setPendingItem(null)
                setConfirmInput('')
              }}
              disabled={acting}
            >
              取消
            </button>
            <button
              type="button"
              className="btn danger"
              onClick={() => void executeAction()}
              disabled={
                acting ||
                (pendingItem.require_confirm_id && confirmInput.trim() !== pendingItem.resource_id)
              }
            >
              {acting ? <LoaderCircle size={13} className="spin" /> : <Trash2 size={13} />}
              {acting ? '执行中…' : `确认${pendingItem.action_label}`}
            </button>
          </div>
        </div>
      )}

      {/* 主体区域 */}
      {loading ? (
        <div className="cost-curve-empty">
          <LoaderCircle size={15} className="spin" /> 正在加载排雷记录…
        </div>
      ) : !audit ? (
        <div className="audit-empty-card">
          <Radar size={22} style={{ color: 'var(--accent)' }} />
          <strong>尚未执行费用排雷</strong>
          <p>
            点击右上角「立即排雷」，排查各账号闲置 EIP、未挂载云盘、孤儿快照、普通停机实例及账单中 OSS 等未纳管扣费项。
          </p>
        </div>
      ) : items.length === 0 ? (
        <div className={`audit-empty-card${audit.warnings.length > 0 ? '' : ' is-clean'}`}>
          {audit.warnings.length > 0 ? (
            <>
              <AlertTriangle size={22} style={{ color: 'var(--amber)' }} />
              <strong>已完成项未发现扣费隐患（部分检查被跳过）</strong>
              <p>
                已扫描 {audit.accounts_scanned} 个账号 / {audit.regions_scanned} 个地域，其中 {audit.warnings.length} 项未完成，结果可能不完整，建议点击右上角「重新排雷」。
              </p>
            </>
          ) : (
            <>
              <CheckCircle2 size={22} style={{ color: 'var(--green)' }} />
              <strong>未发现扣费隐患</strong>
              <p>
                已扫描 {audit.accounts_scanned} 个账号 / {audit.regions_scanned} 个地域，一切干净。
              </p>
            </>
          )}
        </div>
      ) : (
        <>
          <div className="audit-filter-row">
            <Segmented
              value={filter}
              options={[
                { value: 'all', label: `全部 (${items.length})` },
                { value: 'paid', label: `持续扣费 (${audit.paid_count})` },
                { value: 'free', label: `免费留存 (${audit.free_count})` },
                { value: 'bill', label: `账单发现 (${billCount})` },
              ]}
              onChange={(v) => setFilter(v as FilterTab)}
            />
          </div>

          {filteredItems.length === 0 ? (
            <div className="cost-curve-empty">当前筛选分类下没有项目</div>
          ) : (
            <div className="audit-list">
              {filteredItems.map((item) => {
                const meta = KIND_META[item.kind] ?? { label: item.kind, tone: 'gray' as Tone }
                const isFree = Boolean(item.free_tier && item.monthly_loss <= 1e-9)
                const riskClass = isFree
                  ? 'is-free'
                  : item.kind === 'oss_billing' || item.kind === 'billed_orphan'
                    ? 'is-bill'
                    : 'is-paid'
                const lossDigits = item.currency === 'USD' ? 3 : 2
                return (
                  <div className={`audit-card ${riskClass}`} key={item.id}>
                    <div className="audit-card-top">
                      <div className="audit-card-title">
                        <Badge tone={isFree ? 'gray' : meta.tone} dot={false}>
                          {meta.label}
                        </Badge>
                        {isFree && (
                          <Badge tone="green" dot={false}>
                            免费额度内
                          </Badge>
                        )}
                        <strong>{mask.text(item.title)}</strong>
                      </div>
                      <div className="audit-card-cost tabular">
                        {isFree ? (
                          <span className="audit-cost-free">{money(0, item.currency)}/月</span>
                        ) : item.monthly_loss > 0 ? (
                          <>
                            <strong>约 {money(item.monthly_loss, item.currency, lossDigits)}/月</strong>
                            <em>{item.cost_source === 'bill' ? '账单实测' : '参考估算'}</em>
                          </>
                        ) : (
                          <em>{item.action_label === '包年包月' ? '包年包月' : '按量计费中'}</em>
                        )}
                      </div>
                    </div>

                    <div className="audit-card-meta">
                      <code className="cost-instance inst-id">{mask.id(item.subtitle)}</code>
                      <span className={`site-tag${item.site === 'international' ? ' intl' : ''}`}>
                        {item.site === 'international' ? '国际站' : '中国站'}
                      </span>
                      <span className="audit-acct">{item.account_label}</span>
                      {item.region_id && (
                        <span className="cost-region" title={item.region_id}>
                          <MapPin size={11} />
                          {regionLabel(item.region_id)}
                        </span>
                      )}
                      {item.mtd > 0 && (
                        <span className="audit-mtd tabular">
                          本月已实付 {money(item.mtd, item.currency, lossDigits)}
                        </span>
                      )}
                    </div>

                    <div className="audit-card-foot">
                      <p className="audit-card-detail">{mask.text(item.detail)}</p>
                      <div className="audit-card-action">
                        {(() => {
                          const link = consoleLinkOf(item)
                          if (item.action && !item.protected) {
                            return (
                              <>
                                <a
                                  className="audit-console-link"
                                  href={link.url}
                                  target="_blank"
                                  rel="noreferrer"
                                  title={`前往${item.site === 'international' ? '国际站' : '中国站'}${link.label}核对`}
                                >
                                  控制台
                                  <ExternalLink size={11} />
                                </a>
                                <button
                                  type="button"
                                  className={`btn sm${item.kind === 'keep_charging' ? ' primary' : ''}`}
                                  onClick={() => openConfirm(item)}
                                  disabled={acting || scanning}
                                >
                                  {item.action_label}
                                </button>
                              </>
                            )
                          }
                          if (item.kind === 'oss_billing' || item.kind === 'billed_orphan') {
                            return (
                              <a
                                className="btn sm"
                                href={link.url}
                                target="_blank"
                                rel="noreferrer"
                              >
                                {link.label}
                                <ExternalLink size={12} />
                              </a>
                            )
                          }
                          return (
                            <>
                              <a
                                className="audit-console-link"
                                href={link.url}
                                target="_blank"
                                rel="noreferrer"
                              >
                                控制台
                                <ExternalLink size={11} />
                              </a>
                              <span className="audit-readonly-pill">{item.action_label}</span>
                            </>
                          )
                        })()}
                      </div>
                    </div>
                  </div>
                )
              })}
            </div>
          )}
        </>
      )}

      {/* 底部精简口径备注 */}
      <div className="audit-footnote">
        <HardDrive size={13} />
        <span>
          免费额度内快照归入「免费留存」不计月损；OSS 残留通过 BSS 日账单识别，无需额外 OSS 权限。
        </span>
      </div>
    </Modal>
  )
}
