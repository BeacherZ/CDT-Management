export type SiteType = 'china' | 'international'

/** 停机模式：节省停机（不计规格费）/ 普通停机（照常收规格费） */
export type StopMode = 'StopCharging' | 'Stop'
/** 公网计费口径：弹性公网 IP 只计出方向，共享带宽计出入取大。只影响探针折算 */
export type NetMode = 'eip' | 'shared_bw'

/** 服务器被哪个自动化流程托管；null 表示闲散机器，可随时手动开关机 */
export type Managed = {
  kind: 'keepalive' | 'group' | 'balance'
  name: string
  active: boolean
  /** 换班组或流量均衡组的 id（kind 为 group / balance 时有效） */
  group_id?: number
  keepalive_id?: number
  /** 均衡组里这一台是不是当班；只有 kind=balance 有意义 */
  duty?: boolean
}

/** 费用快照：本月账单 + 账户余额，来自 BSS（慢数据，后台定时刷新） */
export type Billing = {
  /** 本月税前消费；null = 还没查到（刚添加 / 缺 BSS 权限） */
  monthly_cost: number | null
  /** 账户可用额度；null = 还没查到 */
  balance: number | null
  currency: string
  /** 账单所属账期 YYYY-MM */
  cycle: string
  /** true = 这份数字是上个月的，跨月后还没刷新 */
  stale: boolean
  updated_at: number
  error: string
  /** 费用分析按当前托管配置预测的本月费用；没有账单样本时缺省 */
  projected_cost?: number | null
  /** 预测值币种（缺省沿用 billing.currency） */
  projected_currency?: string
  /** 预计实付（国际站账号整月预测 < $0.50 免单时为 0；其余等于 projected_cost） */
  projected_payable?: number | null
  /** 免单门槛（国际站 0.5，国内 null） */
  waiver_threshold?: number | null
}

/** DNS 绑定的目标：一台服务器（含单机保活）、一个换班组或一个均衡组 */
export type DnsTarget = {
  kind: 'server' | 'group' | 'balance'
  id: number
  label: string
  status: string
  running: boolean
  ip: string
  /** 换班组 / 均衡组专用：此刻当班那台叫什么 */
  duty?: string
}

/** DNS 服务商标识：与后端 app/ddns.py 的 PROVIDERS 一致 */
export type DnsProviderId = 'cloudflare' | 'aliyun' | 'dnspod' | 'webhook'

/** 设置接口回显的单家服务商配置（密钥类只回显是否已配置） */
export type DnsProviderConfig = {
  configured: boolean
  ttl?: string
  auth_mode?: string
  token_configured?: boolean
  email?: string
  key_configured?: boolean
  zone_id?: string
  proxied?: boolean
  access_key_id?: string
  secret_configured?: boolean
  secret_id?: string
  secret_key_configured?: boolean
  url?: string
  method?: string
  headers_configured?: boolean
  body?: string
}

/** 一条域名记录 + 它绑给了谁 + 上次同步结果 */
export type DnsRecord = {
  record: string
  /** 这条记录使用的服务商（后端已把空值回落为默认服务商） */
  provider: string
  target: DnsTarget | null
  last_ip: string
  last_status: string
  last_at: number
  /** 目标现在在跑的话，应该解析到的 IP；没跑就是空串 */
  desired_ip: string
  state: 'unbound' | 'idle' | 'pending' | 'synced' | 'error'
  /** 账本：记录来源（手动添加 / 面板自动新建 / 云端已有） */
  source: 'manual' | 'auto' | 'existing'
  created_at: number
  /** 云端 Zone / 记录 ID（面板自动新建或云端已有后回填） */
  zone_id: string
  cloud_record_id: string
  /** 最近一次同步的结果说明（失败原因等） */
  last_detail: string
}

export type DnsState = {
  enabled: boolean
  provider: string
  configured: boolean
  /** 已配置密钥的服务商列表 */
  configured_providers?: string[]
  ttl: string
  proxied: boolean
  records: DnsRecord[]
}

export type Server = {
  id: number
  label: string
  access_key_masked: string
  access_key_id_masked: string
  region_id: string
  site: SiteType
  instance_id: string
  quota_gb: number
  threshold_gb: number
  remark: string
  traffic_used: number | null
  traffic_percent: number | null
  /** 最近一次阿里云 CDT 接口读到的池合计（GB）。探针未启用时为 null */
  traffic_api_gb?: number | null
  /** 最近一次 vnstat 上报折算出的单机用量（GB）。探针未启用时为 null */
  traffic_probe_gb?: number | null
  /** 流量探针状态；disabled 表示这台没启用，卡片不显示第二行 */
  probe?: {
    enabled: boolean
    state: 'disabled' | 'pending' | 'stale' | 'active'
    net_mode: NetMode
    probe_gb: number | null
    last_at: number
  }
  /** 反向探针状态摘要（复用 vnstat 探针心跳） */
  net_probe?: NetProbeServerSummary
  instance_status: string
  /** 实例设置里选的停机模式：StopCharging 节省停机 / Stop 普通停机 */
  stop_mode: StopMode
  /** 阿里云返回的真实停机模式（选了节省停机但规格不支持时会是 KeepCharging） */
  stopped_mode: string
  public_ip: string
  /** ECS 实例硬件规格（DescribeInstances / DescribeDisks 缓存） */
  cpu_cores?: number
  memory_mb?: number
  disk_gb?: number
  /** 公网带宽峰值（Mbps）及走线方式（shared_bw 共享带宽 / eip 弹性 IP / public_ip 固定公网） */
  bandwidth_mbps?: number
  bandwidth_type?: '' | 'shared_bw' | 'eip' | 'public_ip'
  bandwidth_package_id?: string
  traffic_checked_at: number
  status_checked_at: number
  secret_configured: boolean
  managed?: Managed | null
  billing: Billing
  /** 绑定的 DNS 域名；空串 = 没占任何记录 */
  dns_record?: string
  /** 最近一条更换 IP 的任务；没有记录时为 null */
  eip?: EipState | null
}

/** 实例摘要里的 IP 任务状态（与 EipOperation 相比只留卡片要用的几个字段） */
export type EipState = {
  /** 正在执行：卡片禁用启停，避免在切换窗口里动这台实例 */
  pending: boolean
  stage: string
  old_ip: string
  new_ip: string
  /** 旧 IP 还留在账号里：卡片上给「退回旧 IP / 释放旧 IP」两个入口 */
  old_kept: boolean
}

/** 更换 IP 的预览：一次阿里云调用换来的当前配置 + 与这次确认绑定的校验值 */
export type EipPreview = {
  old_ip: string
  fields: Record<string, string>
  /** 确认值；空串表示这次预览没通过（看 problem） */
  confirmation: string
  /** 可读的失败原因。预览接口永远返回 200，失败写在这里 */
  problem: string
  bandwidth_package_id: string
  /** 命中 60 秒缓存：前端据此不必提示「刚查过」 */
  cached: boolean
}

/** 更换 IP 的任务快照 */
export type EipOperation = {
  event: EventItem | null
  old_ip: string
  new_ip: string
  reason: string
  warning: string
  pending: boolean
  dry_run: boolean
  /** 本次选的是「保留旧 IP」还是「换完释放」 */
  keep_old: boolean
  /** 旧 IP 现在还在账号里（保留、且没被退回或释放） */
  old_kept: boolean
  can_rollback: boolean
  can_release_old: boolean
  /** 换 IP 成功后事件正在等待反向探针首次心跳复核新 IP 联通性 */
  awaiting_netprobe?: boolean
  stage: string
}

export type Keepalive = {
  id: number
  server_id: number
  enabled: boolean
  created_at: number
  /** 每天允许运行的时段（HH:MM，不跨零点）；空串 = 全天 */
  start_time: string
  end_time: string
  /** 每月允许运行的日子（1–31，不跨月）；0 = 全月 */
  start_day: number
  end_day: number
  /** 当前是否落在运行窗口内（后端按同一套判定算好）；没设窗口时恒为 true */
  in_window?: boolean
  label: string
  instance_status: string
  stop_mode?: StopMode
  stopped_mode: string
  public_ip: string
  traffic_used: number | null
  quota_gb: number
  threshold_gb: number
  instance_id: string
  region_id: string
  site?: SiteType
  status_checked_at: number
  dns_record?: string
}

export type ShiftMember = {
  id: number
  server_id: number
  position: number
  hours: number
  /** 一月一轮：本月该成员连上多少天（派生值 = 止日 - 起日 + 1） */
  days: number
  /** 一月一轮：本月从几号上到几号（1–31，含首尾）。0 = 没排上 */
  start_day: number
  end_day: number
  /** 这一班怎么写：月模式「1–15 日」、时刻表「08:00–20:00」；空串＝按小时累加 */
  span_label: string
  enabled: boolean
  is_duty: boolean
  /** 班次名称，如「白班」「夜班」 */
  slot_name: string
  /** 固定起止时刻 HH:MM（时刻表模式）；空串 = 走老 hours 累加 */
  start_time: string
  end_time: string
  server: Server | null
}

export type ShiftGroup = {
  id: number
  name: string
  enabled: boolean
  failover_enabled: boolean
  /** 排班周期：day = 一天一轮（按小时 / 固定时刻），month = 一月一轮（按天） */
  cycle: 'day' | 'month'
  /** 一月一轮的换班时刻（HH:MM），一天一轮固定为 00:00；运行窗口上线后废弃，仅兼容老数据 */
  switch_time: string
  /** 一月一轮的组级运行窗口（HH:MM）：每天从 window_start 开机到 window_end 停机。
   *  00:00/00:00 = 全天；终点早于起点 = 跨午夜（09:00–次日 01:00），月末自然溢出次月。 */
  window_start: string
  window_end: string
  ddns_record: string
  anchor_at: number
  cycle_hours: number
  members: ShiftMember[]
  duty_server_id: number
  shift_started_at: number
  next_switch_at: number
  phase: string
  phase_label: string
  /** 空档期：排班表没安排当班，全组停机；此时 next_switch_at 是空档结束时刻 */
  gap?: boolean
  /** 排不满的那一截有多长：时刻表模式是小时（如 8），月模式恒为 0 */
  gap_hours?: number
  /** 一月一轮排不满当月时缺的天数（2 月填到 30 号已被截断，不算空档） */
  gap_days?: number
  /** 实时状态：按「实际状态 vs 排班表」判出来的，界面徽章用它而不是 phase */
  state: string
  state_label: string
  note: string
  updated_at: number
  current_index: number
}

export type BalanceMember = {
  id: number
  server_id: number
  position: number
  /** 下班动作：keep 保持运行 / stop 按实例设置停机 */
  off_action: 'keep' | 'stop'
  enabled: boolean
  is_duty: boolean
  label: string
  instance_id: string
  region_id: string
  site: string
  instance_status: string
  public_ip: string
  traffic_used: number | null
  quota_gb: number
  threshold_gb: number
  over_limit: boolean
}

export type BalanceGroup = {
  id: number
  name: string
  enabled: boolean
  failover_enabled: boolean
  /** 评估周期（分钟）：60/180/360/720/1440 */
  interval_minutes: number
  /** 差值阈值：当班比最少者多这么多 GB 才切 */
  diff_gb: number
  min_duty_minutes: number
  ddns_record: string
  members: BalanceMember[]
  duty_server_id: number
  phase: 'idle' | 'starting' | 'switching' | 'settling' | 'exhausted' | 'error'
  note: string
  last_switch_at: number
  next_eval_at: number
  updated_at: number
}

export type EventItem = {
  id: number
  ts: number
  level: string
  kind: string
  group_id: number
  server_id: number
  title: string
  detail: string
  /** running 进行中 / done 完成 / error 失败 */
  status: string
  /** 完成过程日志 [{ts, text}]：几点几分干了什么 */
  progress: { ts: number; text: string }[]
  /** 完成 / 失败时间戳，0 = 还没结束 */
  finished_at: number
}

export type RegionCatalogOption = {
  value: string
  label: string
  group: string
  sites: SiteType[]
}

export type RegionCatalog = {
  items: RegionCatalogOption[]
  labels: Record<string, string>
  updated_at: number
}

export type Overview = {
  now: string
  now_ts: number
  /** 后端时区下的「YYYY-MM-DD HH:MM」，页面头直接显示，不在前端二次格式化 */
  now_label: string
  /** 后端时区下的今天，YYYY-MM-DD */
  today: string
  /** 今天所在月份的天数：一月一轮的平摊、"本月 N 天" 都读它 */
  month_days: number
  /** 阿里云 CDT 账期本月 1 号 0 点（北京时间 UTC+8）Unix 秒，用于跨月过滤停机实例残留的上月旧流量 */
  bill_month_start_ts?: number
  /** 阿里云动态地域目录与中文翻译表（基线 + DescribeRegions 动态同步） */
  regions?: RegionCatalog
  timezone: string
  version: string
  /** 构建渠道：正式版为空串，dev 镜像为 'dev' */
  channel: string
  brand: string
  repo: string
  servers: Server[]
  keepalives: Keepalive[]
  groups: ShiftGroup[]
  balances: BalanceGroup[]
  dns: DnsState
  notifications: {
    enabled?: boolean
    channels: string[]
    telegram: boolean
    email: boolean
    webhook: boolean
    bark: boolean
  }
  events: EventItem[]
}

/** 外观：存在后端，light / dark 固定，system 才跟随客户端系统主题 */
export type ThemeMode = 'light' | 'dark' | 'system'

/** 界面风格：animal（动森海岛，默认）/ classic（经典瓷白） */
export type SkinMode = 'animal' | 'classic'

export type Settings = {
  admin_username: string
  theme: ThemeMode
  skin?: SkinMode
  privacy_mask?: boolean
  timezone: string
  /** 面板对外的根地址，给流量探针拼一键命令用；留空按当前访问地址自动判断 */
  public_url: string
  traffic_threshold_pct: string
  reconcile_interval: string
  reconcile_offset: string
  billing_enabled: boolean
  billing_interval: string
  daily_report_enabled: boolean
  daily_report_time: string
  notify_enabled?: boolean
  notify_on_shift: boolean
  notify_on_balance: boolean
  notify_on_balance_error: boolean
  notify_on_failover: boolean
  notify_on_recovery: boolean
  notify_on_breaker: boolean
  notify_on_limit_stop: boolean
  notify_on_error: boolean
  notify_on_keepalive: boolean
  notify_on_cost_over?: boolean
  notify_on_login?: boolean
  totp_enabled?: boolean
  totp_recovery_remaining?: number
  last_login_ip?: string
  ddns: {
    enabled: boolean
    provider: string
    providers?: Partial<Record<DnsProviderId, DnsProviderConfig>>
    cf_auth_mode: string
    cf_token_configured: boolean
    cf_email: string
    cf_key_configured: boolean
    zone_id: string
    record: string
    records: string[]
    ttl: string
    proxied: boolean
    last_ip: string
    last_status: string
  }
  telegram: {
    enabled: boolean
    token_configured: boolean
    chat_id: string
    proxy: string
  }
  email: {
    enabled: boolean
    host: string
    port: string
    security: string
    username: string
    password_configured: boolean
    to: string
  }
  webhook: {
    enabled: boolean
    url: string
    method: string
    headers_configured: boolean
    body: string
  }
  bark: {
    enabled: boolean
    url: string
    device_key_configured: boolean
    group: string
    sound: string
    basic_username: string
    basic_password_configured: boolean
  }
  channels: string[]
  sdk_ready: boolean
  dry_run: boolean
  repo?: string
  version?: string
  channel?: string
}

export type InitStatus = {
  initialized: boolean
  brand: string
  version: string
  repo: string
}

export function emptyServer(): Server {
  return {
    id: 0,
    label: '',
    access_key_masked: '',
    access_key_id_masked: '',
    region_id: 'cn-hongkong',
    site: 'china',
    instance_id: '',
    quota_gb: 200,
    threshold_gb: 188,
    remark: '',
    traffic_used: null,
    traffic_percent: null,
    instance_status: 'Unknown',
    stop_mode: 'StopCharging',
    stopped_mode: '',
    public_ip: '',
    traffic_checked_at: 0,
    status_checked_at: 0,
    secret_configured: false,
    billing: {
      monthly_cost: null,
      balance: null,
      currency: 'CNY',
      cycle: '',
      stale: false,
      updated_at: 0,
      error: '',
    },
  }
}

/** 费用分析：单个实例的小时成本画像（读本地日账单缓存，不在请求里打 BSS） */
export type CostItem = {
  server_id: number
  /** 所属账号指纹（目标上限按账号保存） */
  account_key: string
  label: string
  instance_id: string
  region_id: string
  site: SiteType
  currency: string
  secret_configured: boolean
  /** 本月已出账（折后应付，不含抹零行） */
  month_to_date: number | null
  /** 上次费用分析时刻的已出基准（用于与剩余小时数严格对齐，避免 10 分钟轮询引起预测漂移） */
  analysis_month_to_date?: number | null
  /** 预测月账单 = 分析基准已出 + 剩余开机小时 × 开机单价 + 剩余停机小时 × 停机单价（按当前托管配置现算） */
  projected_month: number | null
  /** 官网实时已出已高于上次分析预测、由实时已出托底时为 true */
  projected_floored_by_live?: boolean
  compute_month_to_date: number | null
  fixed_month_to_date: number | null
  /** 正常开机小时费：只取开机日（计算小时 > 0）的计算项实付 ÷ 计费小时，近 N 天加权均值 */
  open_hourly: number | null
  /** 开机日每日单价 P90（仅在计算建议内部留余量，界面不展示） */
  open_hourly_p90: number | null
  /** 停机小时费：只取停机日（计算小时 = 0）的实际总费用 ÷ 24；无停机样本时按非计算项推算 */
  idle_hourly: number | null
  idle_hourly_p90: number | null
  avg_daily_hours: number | null
  /** 每天固定扣费项（近 N 天账单里实际出现的非计算项日均，如 系统盘） */
  fixed_items: { name: string; daily: number }[]
  days_observed: number
  /** 参考窗口天数（近 N 天里实际有账单的天数，新账号可能少于 N 天） */
  price_days_used: number
  /** 近 N 天缺少开机日或停机日样本、回退到完整已拉取账单时置 true */
  price_fallback: boolean
  /** 近 N 天里参与开机单价 / 停机单价计算的真实开机日、停机日天数 */
  open_days_used: number
  idle_days_used: number
  last_day: string
  source: 'measured' | 'prepaid' | 'none'
  /** ECS 付费类型（PrePaid 包年包月 / PostPaid 按量付费） */
  charge_type?: string
  /** 是否识别为包年包月（预付订单不按小时推算） */
  is_prepaid?: boolean
  /** 本月包年包月预付订单已出金额 */
  prepaid_month_to_date?: number
  /** 扣除包年预付后的按量已出 / 按量预测（用于目标上限判定与预算进度条） */
  payg_month_to_date?: number | null
  payg_projected_month?: number | null
  account_prepaid_month_to_date?: number
  account_payg_month_to_date?: number | null
  global_pool_payg_mtd?: number | null
  /** 到月底的剩余小时：按当前托管配置推算（显示口径：开机 / 停机） */
  remaining_open_hours: number | null
  remaining_idle_hours: number | null
  /** 当天账本截至时刻（小时，0–24；今日账单未出时为当前时刻） */
  ledger_cutoff_hours: number | null
  /** 今日账单是否已出（false = 今日尚无账本，剩余从当前时刻起算） */
  today_billed: boolean
  /** 今日已出账计算小时（仅出计算项、固定项未出账时用于防重复） */
  today_compute_hours?: number
  /** 本月晚于最近账单日、早于今天的整天缺失数（>0 提示需重新分析补拉） */
  unbilled_gap_days?: number
  /** 今日账本边界状态 */
  ledger_status?: 'no_data' | 'stale_gap' | 'today_partial' | 'today_complete' | 'today_unbilled' | 'prepaid'
  remaining_days: number
  /** 当前托管方式：单机保活 / 联合换班组 / 均衡组 / 未托管（24h） */
  hosting_mode: 'shift' | 'balance' | 'keepalive' | 'none'
  hosting_window_hours: number
  /** 实例设置里的停机模式 */
  stop_mode: 'StopCharging' | 'Stop'
  /** 阿里云上次返回的实际停机模式 */
  stopped_mode: string
  /** 设置节省停机但实际退化为普通停机 */
  stop_degraded: boolean
  /** 生效目标上限：实例目标优先，其次站点级全局参数；都为空 = 不限制（null） */
  target_line: number | null
  /** 生效目标来源：instance = 实例目标；global = 跟随站点全局（账号级预算）；none = 未设 */
  target_source: 'instance' | 'global' | 'waiver' | 'none'
  /** 实例级目标上限（费用分析表格里单独设置的，未设为 null = 跟随全局） */
  instance_target: number | null
  /** 站点级全局参数目标上限（未设为 null） */
  global_target: number | null
  /** 跟随全局目标时用于对比的账号合计预测（跟随全局的成员 + 账号其他费用）；否则为 null */
  global_pool_projected: number | null
  /** 是否超目标上限：实例目标按本实例预测对比，全局目标按账号合计预测对比；无数据/未设 = null */
  over_target: boolean | null
  /** 所属账号的预测月账单 */
  account_projected_month: number | null
  /** 所属账号的本月已出（对齐阿里云官网月账单汇总） */
  account_month_to_date?: number | null
  /** 同账号下纳管实例数量（1 = 单实例账号，已出/预测直接对齐官网月账单汇总） */
  account_instance_count?: number
  /** 纯 ECS 实例自身的已出与预测（用于单实例账号分解展示其他项费用） */
  instance_month_to_date?: number | null
  instance_projected_month?: number | null
  /** 单实例账号下官网月账单汇总高出纯 ECS 的其他已出费用（如历史 EIP 保有费） */
  account_other_mtd?: number | null
  /** 预计实付（所属国际站账号整月预测 < $0.50 免单时为 0；其余等于 projected_month） */
  projected_payable: number | null
  /** 所属账号的免单门槛（国际站 0.5，国内 null） */
  waiver_threshold: number | null
}

export type CostAccount = {
  key: string
  site: SiteType
  currency: string
  /** 账号级月费目标线：站点级自定义值，留空为 null（不限制） */
  target_line: number | null
  instance_count: number
  month_to_date: number | null
  prepaid_month_to_date?: number
  payg_month_to_date?: number | null
  projected_month: number | null
  waiver_threshold?: number | null
  payg_waived?: boolean
  projected_payable?: number | null
  /** 跟随全局目标的成员 + 账号其他费用 的合计预测（全局目标按账号级判定） */
  global_pool_projected: number | null
  days_observed: number
  last_day: string
  today_billed?: boolean
  unbilled_gap_days?: number
  updated_at: number
  error: string
  error_at: number
}

export type CostDailyCurvePoint = {
  day: number
  date: string
  is_forecast: boolean
  by_currency: Record<string, number>
  /** 扣除国际站免单账号按量部分后的实付累计（按币种） */
  payable_by_currency?: Record<string, number>
}

export type CostSnapshot = {
  now_ts: number
  today: string
  cycle: string
  month_days: number
  today_day?: number
  target_line: number | null
  /** 最近一次成功拉取账单的时间（所有账号里最新的 fetched_at；0 = 从未分析） */
  last_refresh_at: number
  billing_enabled: boolean
  /** 全局参数：目标上限（null = 留空不限制）、每日重新分析时刻、单价参考天数 */
  params: {
    target_intl: number | null
    target_cn: number | null
    balance_alert_intl?: number | null
    balance_alert_cn?: number | null
    refresh_time: string
    price_days: number
  }
  targets: Record<string, number>
  items: CostItem[]
  accounts: CostAccount[]
  daily_curve?: CostDailyCurvePoint[]
  fx_rate?: {
    usd_cny: number
    updated_at: number
    source: string
  }
  has_data: boolean
  refresh?: { accounts: number; fetched_days: number; errors: string[] }
}

export type TrafficSummary = {
  range: '24h' | '7d' | 'month'
  mode?: 'cumulative' | 'delta'
  has_history?: boolean
  period_total_gb?: number
  labels: string[]
  days?: number[]
  today_day?: number
  series: {
    server_id: number
    label: string
    used_gb: number
    values: number[]
  }[]
}

export type CostCurvePoint = {
  /** 1-based day of month */
  day: number
  date: string
  value: number
}

export type CostCurve = {
  server_id: number
  label: string
  instance_id: string
  site: SiteType
  currency: string
  today: string
  today_day: number
  month_days: number
  month_to_date: number
  projected_month: number
  account_scope?: boolean
  instance_month_to_date?: number
  account_other_mtd?: number
  ledger_cutoff_hours: number
  today_billed: boolean
  today_compute_hours?: number
  unbilled_gap_days?: number
  ledger_status?: 'no_data' | 'stale_gap' | 'today_partial' | 'today_complete' | 'today_unbilled' | 'prepaid'
  remaining_open_hours: number | null
  remaining_idle_hours: number | null
  target_line: number | null
  target_source: 'instance' | 'global' | 'none'
  open_hourly: number | null
  idle_hourly: number | null
  charge_type?: string
  is_prepaid?: boolean
  prepaid_month_to_date?: number
  price_days?: number
  /** 已出累计（1 号 → 今天，实线） */
  actual: CostCurvePoint[]
  /** 未出预测累计（今天 → 月末，虚线） */
  forecast: CostCurvePoint[]
}

export type CostAuditKind =
  | 'idle_eip'
  | 'unattached_disk'
  | 'orphan_snapshot'
  | 'keep_charging'
  | 'oss_billing'
  | 'billed_orphan'

export type CostAuditItem = {
  id: string
  kind: CostAuditKind
  account_key: string
  account_label: string
  site: SiteType
  currency: string
  region_id: string
  resource_id: string
  title: string
  subtitle: string
  detail: string
  monthly_loss: number
  cost_source: 'bill' | 'estimate' | 'free_hint' | 'none'
  free_tier?: boolean
  mtd: number
  action: '' | 'release_eip' | 'delete_disk' | 'delete_snapshot' | 'switch_stop_charging'
  action_label: string
  protected: boolean
  require_confirm_id: boolean
  meta?: Record<string, unknown>
}

export type CostAuditWarning = {
  account_key: string
  account_label: string
  region_id: string
  kind?: string
  scope: string
  message: string
}

export type CostAuditResult = {
  scanned_at: number
  accounts_scanned: number
  regions_scanned: number
  total_count: number
  paid_count: number
  free_count: number
  totals_by_currency: Record<string, number>
  items: CostAuditItem[]
  warnings: CostAuditWarning[]
}

export type NetProbeTarget = {
  id: string
  label: string
  host: string
  port: number
}

export type NetProbeResult = NetProbeTarget & {
  ok: boolean
  rtt_ms: number | null
}

export type NetProbeAction = 'alert' | 'failover' | 'replace_eip'

export type NetProbeState =
  | 'disabled'
  | 'no_probe'
  | 'upgrade_needed'
  | 'pending'
  | 'stale'
  | 'idle'
  | 'ok'
  | 'degraded'
  | 'suspected'
  | 'blocked'
  | 'local_down'

export type NetProbeServerSummary = {
  enabled: boolean
  server_enabled: boolean
  state: NetProbeState
  fail_streak: number
  confirm_rounds: number
  intl_ok: boolean
  auto_heal: boolean
  targets: NetProbeResult[]
  checked_at: number
  last_action_at: number
  last_action_note: string
  daily_eip_count: number
  daily_eip_cap: number
  upgrade_needed: boolean
}

export type NetProbeConfig = {
  enabled: boolean
  targets: NetProbeTarget[]
  intl_target: string
  timeout: number
  confirm_rounds: number
  action: NetProbeAction
  cooldown_min: number
  daily_eip_cap: number
  keep_old_eip: boolean
}

export type NetProbeItem = NetProbeServerSummary & {
  server_id: number
  label: string
  instance_id: string
  region_id: string
  site: SiteType
  instance_status: string
  public_ip: string
  probe_enabled: boolean
  probe_state: string
  managed?: Managed | null
}

export type NetProbeSnapshot = {
  now_ts: number
  config: NetProbeConfig
  defaults: {
    targets: NetProbeTarget[]
    intl_target: string
  }
  items: NetProbeItem[]
}

export type CostMemberAdvice = {
  server_id: number
  label: string
  site: SiteType
  currency: string
  stop_mode: 'StopCharging' | 'Stop'
  open_hourly: number | null
  open_hourly_p90: number | null
  idle_hourly: number | null
  idle_hourly_p90: number | null
  avg_daily_hours: number | null
  current_projected_month: number | null
  days_observed: number
  price_days_used: number
  open_days_used: number
  idle_days_used: number
  /** 建议每台每天上班时长（上限 24h，已向下取到 0.1h；null = 无法计算） */
  recommended_hours: number | null
  /** 本月剩余可开机小时 = min(每日最长, 今日剩余) + 每日最长 × 之后整日天数 */
  recommended_month_hours: number | null
  /** 本月已出账单（含今日账本已出部分） */
  month_to_date: number | null
  /** 预估整月费用 = 本月已出 + 剩余时段按建议时长估算 */
  estimated_monthly: number | null
  source: string
  reason: string
  /** 生效目标上限：实例目标优先，其次账号全局目标；都没有 = null */
  target_line: number | null
  target_source: 'instance' | 'global' | 'waiver' | 'none'
}

export type CostAccountAdvice = {
  key: string
  site: SiteType
  currency: string
  target_line: number | null
  /** 国际站整月 < $0.50 免单线；国内站 null */
  waiver_threshold: number | null
  /** 预算口径：global 账号目标上限 / waiver 国际站免单线 / instance 全按实例目标 / none 未设上限（可全天开机） */
  limit_source: 'global' | 'waiver' | 'instance' | 'none'
  /** 组内成员全部使用各自的实例目标上限（账号预算池不参与） */
  instance_targets_only: boolean
  /** true 可行 / false 地板已超线 / null 缺数据或无目标线 */
  feasible: boolean | null
  reason: string
  /** 本月已出账单（含今日账本已出部分） */
  month_to_date: number | null
  /** 到月底剩余保底（从今日账本截至时刻起算：固定项 + 组外实例 + 普通停机计算费，不开机也收） */
  base_monthly: number | null
  /** 剩余可用于开机的预算 = 目标线 − 本月已出 − 到月底保底 */
  budget_monthly: number | null
  /** 今日账本截至时刻（小时） */
  ledger_cutoff_hours: number
  /** 今日剩余小时（账本截至时刻 → 24:00） */
  remaining_today_hours: number
  /** 今天之后到月底的整日天数 */
  future_days: number
  days_observed: number
  price_days: number
  members: CostMemberAdvice[]
}

export type CostRecommendation = {
  month_days: number
  today: string
  target_line: number | null
  price_days: number
  accounts: CostAccountAdvice[]
  members: CostMemberAdvice[]
}

