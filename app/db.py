"""SQLite 存储层：建表、迁移、每线程独立连接（WAL）。"""

from __future__ import annotations

import sqlite3
import threading
import time
from typing import Any, Iterable

from . import settings

_local = threading.local()
_init_lock = threading.Lock()
_initialized = False

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

-- 服务器：一个阿里云账号 + 一个 ECS 实例
CREATE TABLE IF NOT EXISTS servers (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    label               TEXT    NOT NULL,
    access_key_id       TEXT    NOT NULL,
    access_key_secret   TEXT    NOT NULL,
    region_id           TEXT    NOT NULL,
    -- 站点：china（中国站 aliyun.com）/ international（国际站 alibabacloud.com）。
    -- ECS 与 CDT 的 endpoint 两个站完全相同，只有 BSS（费用/余额）不同，
    -- 具体解析在 aliyun.py 的 _endpoints()。先存着，将来接账单接口不用再迁库。
    site                TEXT    NOT NULL DEFAULT 'china',
    instance_id         TEXT    NOT NULL,
    quota_gb            REAL    NOT NULL DEFAULT 200,
    threshold_gb        REAL    NOT NULL DEFAULT 188,
    remark              TEXT    NOT NULL DEFAULT '',
    traffic_used        REAL,
    instance_status     TEXT    NOT NULL DEFAULT '',
    -- 用户希望的停机模式：StopCharging（节省停机）/ Stop（普通停机）。
    -- 各模块下发停机指令时都读这个值，不再各自写死「节省停机」。
    stop_mode           TEXT    NOT NULL DEFAULT 'StopCharging',
    -- 上一次阿里云返回的**真实**停机模式（StopCharging / KeepCharging / Not-applicable）。
    -- 与上面那个偏好分开存：选了节省停机但规格不支持时，这里会是 KeepCharging，
    -- 事件与通知里的「已节省停机 / 已普通停机」必须按它写，否则账单照扣还在说省钱。
    stopped_mode        TEXT    NOT NULL DEFAULT '',
    public_ip           TEXT    NOT NULL DEFAULT '',
    traffic_checked_at  INTEGER NOT NULL DEFAULT 0,
    status_checked_at   INTEGER NOT NULL DEFAULT 0,
    -- 费用快照（BSS 2017-12-14）：本月账单 / 账户余额。
    -- 都是慢数据，抓一次存下来，界面直接读库，不在请求路径上打阿里云。
    monthly_cost        REAL,
    balance_amount      REAL,
    billing_currency    TEXT    NOT NULL DEFAULT '',
    -- 账单所属账期（YYYY-MM）：跨月后旧数字要能识别出来，不能当本月费用显示
    billing_cycle       TEXT    NOT NULL DEFAULT '',
    billing_updated_at  INTEGER NOT NULL DEFAULT 0,
    billing_error       TEXT    NOT NULL DEFAULT '',
    cpu_cores           INTEGER NOT NULL DEFAULT 0,
    memory_mb           INTEGER NOT NULL DEFAULT 0,
    disk_gb             INTEGER NOT NULL DEFAULT 0,
    bandwidth_mbps      INTEGER NOT NULL DEFAULT 0,
    bandwidth_type      TEXT    NOT NULL DEFAULT '',
    bandwidth_package_id TEXT   NOT NULL DEFAULT '',
    -- ECS 实例付费类型（DescribeInstances.InstanceChargeType：PrePaid 包年包月 / PostPaid 按量付费）
    charge_type         TEXT    NOT NULL DEFAULT '',
    created_at          INTEGER NOT NULL DEFAULT 0,
    -- 服务器在「服务器」页的手动排序权重，小的排前面；等于 id 时按添加顺序
    sort_order          INTEGER NOT NULL DEFAULT 0
);

-- 单机保活：负责「停了就拉起来」，可限定运行时段与日期
CREATE TABLE IF NOT EXISTS keepalives (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id  INTEGER NOT NULL UNIQUE,
    enabled    INTEGER NOT NULL DEFAULT 1,
    -- 每天允许运行的时段（24 小时循环）：end > start 当天内；end < start 跨天到次日；
    -- end == start 等于全天；end 填 00:00 且 start 非零表示到 24:00。两项都空 = 全天。
    start_time TEXT    NOT NULL DEFAULT '',
    end_time   TEXT    NOT NULL DEFAULT '',
    -- 每月允许运行的日子：start_day ≤ day ≤ end_day，必须同一个月内（不跨月）。
    -- 0 = 不限（两项都 0 才是全月，只有一项为 0 视为无效配置）。
    start_day  INTEGER NOT NULL DEFAULT 0,
    end_day    INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL DEFAULT 0
);

-- 联合换班组
CREATE TABLE IF NOT EXISTS shift_groups (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT    NOT NULL,
    enabled           INTEGER NOT NULL DEFAULT 1,
    failover_enabled  INTEGER NOT NULL DEFAULT 1,
    ddns_record       TEXT    NOT NULL DEFAULT '',
    anchor_at         INTEGER NOT NULL DEFAULT 0,
    created_at        INTEGER NOT NULL DEFAULT 0,
    -- 排班周期：day = 一天一轮（按小时 / 固定时刻表），month = 一月一轮（按天）
    cycle             TEXT    NOT NULL DEFAULT 'day',
    -- 一月一轮的换班时刻（本地时区 HH:MM）：每段在结束那天到这个点才交接。
    -- 默认 00:00，等价于老行为「换班日 0 点交接」。运行窗口上线后废弃，仅兼容老库。
    switch_time       TEXT    NOT NULL DEFAULT '00:00',
    -- 一月一轮的组级运行窗口（本地时区 HH:MM）：每天从 window_start 开机到 window_end
    -- 停机。00:00/00:00 表示全天；终点早于起点表示跨午夜（20:00–次日 02:00），
    -- 月末最后一天自然溢出到次月凌晨。
    window_start      TEXT    NOT NULL DEFAULT '00:00',
    window_end        TEXT    NOT NULL DEFAULT '00:00'
);

-- 组成员：按 position 顺序轮换。老字段 hours 仍保留（兼容老组），
-- 新版用「班次名称 + 固定起止时刻」：每天按真实时钟判定谁当班。
-- cycle=month 的组用 days：本月该成员连上多少天，从 1 号 0 点依次铺开。
CREATE TABLE IF NOT EXISTS shift_members (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id   INTEGER NOT NULL,
    server_id  INTEGER NOT NULL,
    position   INTEGER NOT NULL DEFAULT 0,
    hours      REAL    NOT NULL DEFAULT 12,
    enabled    INTEGER NOT NULL DEFAULT 1,
    slot_name  TEXT    NOT NULL DEFAULT '',
    start_time TEXT    NOT NULL DEFAULT '',
    end_time   TEXT    NOT NULL DEFAULT '',
    days       INTEGER NOT NULL DEFAULT 0,
    UNIQUE(group_id, position)
);
CREATE INDEX IF NOT EXISTS idx_members_group ON shift_members(group_id, position);

-- 每一次「某人当班」的运行状态
CREATE TABLE IF NOT EXISTS shift_runs (
    group_id            INTEGER NOT NULL,
    slot                TEXT    NOT NULL,
    phase               TEXT    NOT NULL DEFAULT 'pending',
    -- 换班细粒度阶段：'' / starting_duty（已启动当班等 Running）/
    -- stopping_standby（已停非当班等 Stopped）；就绪后清空
    stage               TEXT    NOT NULL DEFAULT '',
    -- 进行中的换班事件 ID，用于跨轮次追加完成过程、最终打完成标志
    event_id            INTEGER NOT NULL DEFAULT 0,
    duty_server_id      INTEGER NOT NULL DEFAULT 0,
    standby_server_ids  TEXT    NOT NULL DEFAULT '',
    failover            INTEGER NOT NULL DEFAULT 0,
    -- 故障转移的原因：'traffic'（当班流量超限）/ 'stall'（当班起不来，保活超时）。
    -- 两者共用同一套状态机，只是事件与通知里的说法不同。
    failover_reason     TEXT    NOT NULL DEFAULT '',
    -- 被接管的那台（原当班）的 server_id。结算通知里「被接管账号」那一块靠它取，
    -- 不能再靠「谁超限」反推 —— 保活超时的原当班根本没超限。
    failover_from       INTEGER NOT NULL DEFAULT 0,
    -- 这次「起不来代班」是哪一天生效的（组时区 YYYY-MM-DD）。
    -- 一月一轮的段长可达整月，代班者一顶就是一整段，把别人的天全吃掉；
    -- 引擎据此在隔天 0 点把代班清掉、重新请原当班上线（一天一轮不用这个）。
    duty_day            TEXT    NOT NULL DEFAULT '',
    -- 手动换班标记：1 表示这次当班切换是用户手动触发的，不是流量超限故障转移。
    -- 手动换班界面已反馈，不应再发「流量超限临时换班」的误导通知。
    manual              INTEGER NOT NULL DEFAULT 0,
    -- 本班次的由来：'' 按时刻表正常轮换 / 'new_group' 新建换班组后的首次对齐。
    -- 新建组那一次的事件标题要固定成「组名：新建换班组」，结算时不能改叫「换班完成」。
    origin              TEXT    NOT NULL DEFAULT '',
    -- 换班开始时各条域名记录指向的 IP（JSON：{记录名: IP}）。
    -- 换完班把域名指到新当班机之后，事件里的「DDNS：…」那一步要写清楚
    -- 「旧 IP → 新 IP」；靠这里存的开班前快照算，否则中途巡检先同步掉就丢了旧值。
    dns_before          TEXT    NOT NULL DEFAULT '',
    attempts            INTEGER NOT NULL DEFAULT 0,
    started_at          INTEGER NOT NULL DEFAULT 0,
    updated_at          INTEGER NOT NULL DEFAULT 0,
    note                TEXT    NOT NULL DEFAULT '',
    PRIMARY KEY (group_id, slot)
);

-- DNS 记录登记表：一条域名 = 一个显式绑定的目标 + 一份同步状态。
-- 不再有「默认记录」兜底：谁都可能被绑上，多台机器抢同一个域名就是这么来的。
CREATE TABLE IF NOT EXISTS dns_records (
    record      TEXT    PRIMARY KEY,
    -- '' 未绑定 / 'server' 服务器（含单机保活）/ 'group' 换班组
    target_kind TEXT    NOT NULL DEFAULT '',
    target_id   INTEGER NOT NULL DEFAULT 0,
    -- 上一次成功同步到的 IP，用来判断「IP 变了没有」，也是界面上的当前解析
    last_ip     TEXT    NOT NULL DEFAULT '',
    last_status TEXT    NOT NULL DEFAULT '',
    last_at     INTEGER NOT NULL DEFAULT 0,
    updated_at  INTEGER NOT NULL DEFAULT 0,
    -- 手动排序：0 表示没拖过，按登记顺序排在后面；拖动后从 1 开始递增
    sort_order  INTEGER NOT NULL DEFAULT 0,
    -- 这条记录用哪家 DNS 服务商（cloudflare / aliyun / dnspod / webhook）；
    -- 空串表示沿用默认服务商 ddns_provider（老库升级后全为空，行为不变）
    provider    TEXT    NOT NULL DEFAULT '',
    -- 以下为「面板经手的记录账本」字段：所有经本面板添加的记录都留在表里，
    -- 只有面板里手动删除时才移除（同时删除云端 A 记录）。
    -- 云上所在 Zone / 记录 ID（同步成功后回填，删云端记录时用）
    zone_id         TEXT    NOT NULL DEFAULT '',
    cloud_record_id TEXT    NOT NULL DEFAULT '',
    -- manual 手动添加 / auto 面板自动新建 / existing 云端已有
    source          TEXT    NOT NULL DEFAULT 'manual',
    created_at      INTEGER NOT NULL DEFAULT 0,
    -- 最近一次同步的结果说明（失败原因等，界面悬停展示）
    last_detail     TEXT    NOT NULL DEFAULT ''
);
-- 一个目标可以挂多条记录（一台机器挂 www、api 多个域名），所以这里只是查询索引，
-- 不能带 UNIQUE。老库里那个 idx_dns_target 是唯一索引，由 _migrate() 删掉。
CREATE INDEX IF NOT EXISTS idx_dns_target_lookup
    ON dns_records(target_kind, target_id) WHERE target_kind <> '';

-- 流量均衡组：不看时钟，看流量。每到一个评估点，把域名指给累计用得最少的那台。
-- 与联合换班的区别：成员可以一直在线（包年包月停机不省钱），切换只动 DNS。
CREATE TABLE IF NOT EXISTS balance_groups (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    name              TEXT    NOT NULL,
    enabled           INTEGER NOT NULL DEFAULT 1,
    -- 当班流量到阈值、或被抢占后起不来，自动换流量最少的顶班
    failover_enabled  INTEGER NOT NULL DEFAULT 1,
    -- 评估周期（分钟），取值 60/180/360/720/1440
    interval_minutes  INTEGER NOT NULL DEFAULT 60,
    -- 差值阈值（GB）：当班比最少的那台多这么多才值得切，避免无意义抖动
    diff_gb           REAL    NOT NULL DEFAULT 10,
    -- 最短当班（分钟）：刚切过去不许马上再切走
    min_duty_minutes  INTEGER NOT NULL DEFAULT 30,
    created_at        INTEGER NOT NULL DEFAULT 0
);

-- 均衡组成员。position 只决定「流量相同时谁优先」，不参与轮换顺序计算。
CREATE TABLE IF NOT EXISTS balance_members (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id   INTEGER NOT NULL,
    server_id  INTEGER NOT NULL,
    position   INTEGER NOT NULL DEFAULT 0,
    -- 下班动作：keep 保持运行 / stop 按实例的停机模式停掉
    off_action TEXT    NOT NULL DEFAULT 'keep',
    enabled    INTEGER NOT NULL DEFAULT 1,
    UNIQUE(group_id, position)
);
CREATE INDEX IF NOT EXISTS idx_balance_members_group ON balance_members(group_id, position);

-- 组的运行状态：当班是谁、下次评估什么时候、这一档从多少 GB 起算
CREATE TABLE IF NOT EXISTS balance_state (
    group_id       INTEGER PRIMARY KEY,
    duty_server_id INTEGER NOT NULL DEFAULT 0,
    -- 切换前的当班：DNS 切过去之后，按它的下班动作决定停不停
    prev_duty_id   INTEGER NOT NULL DEFAULT 0,
    -- idle / starting（新当班开机中）/ switching（切 DNS + 处理旧当班）/
    -- exhausted（全员到阈值）/ error
    phase          TEXT    NOT NULL DEFAULT 'idle',
    stage          TEXT    NOT NULL DEFAULT '',
    -- 切换那一刻当班的累计流量，用来算「这一档用了多少」
    slot_base_gb   REAL    NOT NULL DEFAULT 0,
    -- 账期键 YYYY-MM：跨月后流量归零，档位计数要跟着清
    cycle_key      TEXT    NOT NULL DEFAULT '',
    event_id       INTEGER NOT NULL DEFAULT 0,
    last_switch_at INTEGER NOT NULL DEFAULT 0,
    next_eval_at   INTEGER NOT NULL DEFAULT 0,
    -- 当班连续开机尝试次数，判「被抢占起不来」用
    attempts       INTEGER NOT NULL DEFAULT 0,
    note           TEXT    NOT NULL DEFAULT '',
    -- 已结算但成员状态还没到位：JSON，记在等哪几台、事件 id、截止时间。
    -- 空串表示没有在等 —— 收尾（结束事件 + 发报告）在这一步之后才做。
    settle         TEXT    NOT NULL DEFAULT '',
    updated_at     INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         INTEGER NOT NULL DEFAULT 0,
    level      TEXT    NOT NULL DEFAULT 'info',
    kind       TEXT    NOT NULL DEFAULT '',
    group_id   INTEGER NOT NULL DEFAULT 0,
    server_id  INTEGER NOT NULL DEFAULT 0,
    title      TEXT    NOT NULL DEFAULT '',
    detail     TEXT    NOT NULL DEFAULT '',
    -- 事件动态化：running 进行中 / done 完成 / error 失败
    status     TEXT    NOT NULL DEFAULT 'done',
    -- 完成过程日志（JSON 数组）：[{ts, text}]，记录「几点几分干了什么」
    progress   TEXT    NOT NULL DEFAULT '',
    -- 完成 / 失败时间戳，0 表示还没结束
    finished_at INTEGER NOT NULL DEFAULT 0,
    -- 异步事件待确认的目标状态：如 Stopped / Running。空串表示无需轮询确认
    pending_status TEXT    NOT NULL DEFAULT '',
    -- 异步事件类型：manual（手动开关机）/ keepalive（保活拉起）。确认器据此
    -- 决定到位后是否补发通知（保活到位要发「抢占恢复」）
    pending_kind   TEXT    NOT NULL DEFAULT '',
    -- 开始等待「当前」目标状态的时刻。超时按它算，不能用 ts：一条保活事件可能
    -- 已经转了几小时（机器一直起不来），窗口到点被改挂「等停机」后 ts 还是老的，
    -- 按 ts 算会立刻判成「超时未确认」，事件收尾变成假失败。
    pending_ts     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts DESC);

-- 更换 IP 的任务记录：一行一个任务，stage 驱动状态机，data 存快照与断点。
CREATE TABLE IF NOT EXISTS eip_replacements (
    event_id    INTEGER PRIMARY KEY,
    request_id  TEXT    NOT NULL UNIQUE,
    server_id   INTEGER NOT NULL,
    stage       TEXT    NOT NULL DEFAULT 'queued',
    retry_at    INTEGER NOT NULL DEFAULT 0,
    data        TEXT    NOT NULL DEFAULT '{}'
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_eip_replacements_active
    ON eip_replacements(server_id) WHERE stage <> 'finished';
CREATE INDEX IF NOT EXISTS idx_eip_replacements_server
    ON eip_replacements(server_id, event_id DESC);

-- DRY_RUN 下的 IP 模拟资源，重启后仍能接着演
CREATE TABLE IF NOT EXISTS mock_eip_resources (
    instance_key TEXT PRIMARY KEY,
    resources    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS flags (
    key        TEXT PRIMARY KEY,
    created_at INTEGER NOT NULL DEFAULT 0,
    -- 一次性标记的附带数值。目前只有保活重试用它记「这是第几次尝试」：
    -- 一台机器躺一整天，事件只有一条，界面上那句「已重试 N 次」就靠它累加。
    value      INTEGER NOT NULL DEFAULT 0
);

-- 已注销的会话票据（只存票据签名的 SHA-256 前 16 字节，不存票据本身）。
-- 会话是无状态的，光删 cookie 并不吊销票据：票据 14 天内仍然能用。
CREATE TABLE IF NOT EXISTS revoked_sessions (
    token_id   TEXT PRIMARY KEY,
    expires_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_revoked_exp ON revoked_sessions(expires_at);

CREATE TABLE IF NOT EXISTS traffic_samples (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id  INTEGER NOT NULL,
    ts         INTEGER NOT NULL DEFAULT 0,
    used       REAL    NOT NULL DEFAULT 0,
    status     TEXT    NOT NULL DEFAULT '',
    -- 这条读数来自哪：api（阿里云 CDT 池值）/ probe（vnstat 探针）。
    -- 两者口径不同（池合计 vs 单机），画在同一根线上会出现假断崖，图里要分开画。
    source     TEXT    NOT NULL DEFAULT 'api'
);
CREATE INDEX IF NOT EXISTS idx_samples_server_ts ON traffic_samples(server_id, ts DESC);

-- 费用分析：BSS 日账单明细缓存（账号级，按 日期 + 实例 + 计费项 聚合）。
-- 已剔除 Item=WipeZero 的抹零行；pretax_amount 是折后应付、pretax_gross_amount 是目录价。
CREATE TABLE IF NOT EXISTS bill_daily (
    account_key         TEXT NOT NULL,
    billing_date        TEXT NOT NULL,
    instance_id         TEXT NOT NULL DEFAULT '',
    billing_item        TEXT NOT NULL DEFAULT '',
    billing_item_code   TEXT NOT NULL DEFAULT '',
    product_code        TEXT NOT NULL DEFAULT '',
    product_name        TEXT NOT NULL DEFAULT '',
    item_name           TEXT NOT NULL DEFAULT '',
    service_seconds     REAL NOT NULL DEFAULT 0,
    usage               REAL NOT NULL DEFAULT 0,
    usage_unit          TEXT NOT NULL DEFAULT '',
    pretax_amount       REAL NOT NULL DEFAULT 0,
    pretax_gross_amount REAL NOT NULL DEFAULT 0,
    currency            TEXT NOT NULL DEFAULT '',
    subscription_type   TEXT NOT NULL DEFAULT '',
    fetched_at          INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (account_key, billing_date, instance_id, billing_item, item_name)
);
CREATE INDEX IF NOT EXISTS idx_bill_daily_instance
    ON bill_daily(account_key, instance_id, billing_date);

-- 某账号某天已经拉过日账单（即使当天无消费也记一笔，避免重复打接口）。
CREATE TABLE IF NOT EXISTS cost_days (
    account_key TEXT NOT NULL,
    day         TEXT NOT NULL,
    fetched_at  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (account_key, day)
);

-- 每个账号的费用分析刷新状态：站点/币种探测结果、最近一次拉取与错误。
CREATE TABLE IF NOT EXISTS cost_accounts (
    account_key TEXT PRIMARY KEY,
    site        TEXT NOT NULL DEFAULT '',
    currency    TEXT NOT NULL DEFAULT '',
    fetched_at  INTEGER NOT NULL DEFAULT 0,
    last_day    TEXT NOT NULL DEFAULT '',
    error       TEXT NOT NULL DEFAULT '',
    error_at    INTEGER NOT NULL DEFAULT 0,
    owner_id    TEXT NOT NULL DEFAULT '',
    overview_mtd REAL,
    overview_cycle TEXT NOT NULL DEFAULT '',
    analysis_overview_mtd REAL,
    analysis_cycle TEXT NOT NULL DEFAULT ''
);

-- 反向探针：每台实例的独立开关（默认关闭）、实时延迟、逐级阻断确认计数与自动处置熔断记录。
CREATE TABLE IF NOT EXISTS net_probe_state (
    server_id        INTEGER PRIMARY KEY,
    enabled          INTEGER NOT NULL DEFAULT 0,
    auto_heal        INTEGER NOT NULL DEFAULT 1,
    state            TEXT    NOT NULL DEFAULT 'idle',
    fail_streak      INTEGER NOT NULL DEFAULT 0,
    first_fail_at    INTEGER NOT NULL DEFAULT 0,
    intl_ok          INTEGER NOT NULL DEFAULT 1,
    results_json     TEXT    NOT NULL DEFAULT '[]',
    checked_at       INTEGER NOT NULL DEFAULT 0,
    last_alert_at    INTEGER NOT NULL DEFAULT 0,
    last_action_at   INTEGER NOT NULL DEFAULT 0,
    last_action_note TEXT    NOT NULL DEFAULT '',
    daily_eip_day    TEXT    NOT NULL DEFAULT '',
    daily_eip_count  INTEGER NOT NULL DEFAULT 0,
    script_cap       INTEGER NOT NULL DEFAULT 0,
    updated_at       INTEGER NOT NULL DEFAULT 0
);
"""

DEFAULTS: dict[str, str] = {
    "admin_username": "",
    "admin_password": "",
    "initialized": "0",
    # 改密码时递增，用来让所有已发出的会话票据失效
    "session_epoch": "0",
    "timezone": "Asia/Shanghai",
    "traffic_threshold_pct": "90",
    "reconcile_interval": str(settings.RECONCILE_INTERVAL),
    # 每轮巡检对齐到「每 N 秒网格」里的第几秒触发（0–59）。
    # 大量保活脚本默认都在第 0 秒打阿里云接口，错开几秒能少挤一点；
    # 默认 0，与加上这个设置项之前的行为完全一致。
    "reconcile_offset": "0",
    # 面板对外的根地址（如 https://cdt.example.com 或 https://example.com/cdt）。
    # 流量探针的一键命令和上报地址都按它拼。留空时按反代传来的 Host 兜底，
    # 但反代挂在子路径上时必须在设置里填，否则拼出来的地址会少一段前缀。
    "public_url": "",
    # 费用/余额查询：需要 RAM 具备 BSS 只读权限，缺权限时关掉即可不显示
    "billing_enabled": "1",
    # 余额、本月账单、费用分析共有这一个间隔（秒）；费用分析按它定时补拉 BSS 日账单
    "billing_interval": "600",
    # 费用分析里按账号设置的目标上限（旧版，保留兼容；新版本改用下面的全局参数）
    "cost_targets": "{}",
    # 费用分析全局参数：国际站 / 国内站目标上限（国内站留空 = 不设；国际站默认 $0.50 免单线）
    "cost_target_intl": "",
    "cost_target_cn": "",
    # 预付费账户低余额预警水位（留空 = 不提醒；低于水位按账号提醒一次，充值回升后重置）
    "cost_balance_alert_intl": "",
    "cost_balance_alert_cn": "",
    # 每日自动拉取全套账单重新分析的时刻（HH:MM）
    "cost_refresh_time": "06:00",
    # 单价参考天数（3/7/14/30）：预测与建议按最近 N 天账单算开机 / 停机小时费
    "cost_price_days": "7",
    # 内部记录：上一次自动重新分析的本地日期（YYYY-MM-DD），保证每天只跑一次
    "cost_last_auto_day": "",
    # 阿里云动态地域对照表缓存（跟随费用分析定时与手动刷新自动更新）
    "region_catalog_json": "",
    # 反向探针：总开关默认开启（单台实例默认关闭，按需勾选），默认 3 个 Zstatic CDN 探活节点（支持自定义），默认仅告警不自动换 IP
    "netprobe_enabled": "1",
    "netprobe_targets": (
        '[{"id":"sh-ct","label":"上海电信","host":"sh-ct-v4.ip.zstaticcdn.com","port":80},'
        '{"id":"sh-cu","label":"上海联通","host":"sh-cu-v4.ip.zstaticcdn.com","port":80},'
        '{"id":"sh-cm","label":"上海移动","host":"sh-cm-v4.ip.zstaticcdn.com","port":80}]'
    ),
    "netprobe_intl_target": "1.1.1.1:443",
    "netprobe_timeout": "3",
    "netprobe_confirm_rounds": "3",
    "netprobe_action": "alert",
    "netprobe_cooldown_min": "60",
    "netprobe_daily_eip_cap": "1",
    "netprobe_keep_old_eip": "0",
    "daily_report_enabled": "1",
    "daily_report_time": "23:58",
    # 事件报告模块总开关：默认开启；关闭后暂停一切渠道推送（事件仍正常落库）
    "notify_enabled": "1",
    "notify_on_shift": "1",
    "notify_on_failover": "1",
    "notify_on_balance": "1",
    "notify_on_balance_error": "1",
    "notify_on_recovery": "1",
    "notify_on_breaker": "1",
    "notify_on_limit_stop": "1",
    "notify_on_error": "1",
    "notify_on_keepalive": "1",
    "notify_on_cost_over": "1",
    "notify_on_login": "1",
    # 登录二步验证（TOTP）与最近登录 IP
    "totp_enabled": "0",
    "totp_secret": "",
    "totp_recovery_codes": "[]",
    "last_login_ip": "",
    # DDNS（总开关默认开启；未配置服务商凭据或未绑定记录时零外发请求）
    "ddns_enabled": "1",
    "ddns_provider": "cloudflare",
    "ddns_cf_auth_mode": "token",
    "ddns_cf_token": "",
    "ddns_cf_email": "",
    "ddns_cf_key": "",
    "ddns_zone_id": "",
    # 多条记录存 JSON 数组，第一条是默认记录（单机保活用它）
    "ddns_records": "[]",
    "ddns_record": "",
    "ddns_ttl": "60",
    "ddns_proxied": "0",
    "ddns_last_ip": "",
    "ddns_last_status": "",
    "ddns_last_at": "0",
    # 多服务商：各家凭据独立存，空 provider 的记录回落 ddns_provider（默认 cloudflare）
    "ddns_ali_access_key_id": "",
    "ddns_ali_access_key_secret": "",
    "ddns_ali_ttl": "600",
    "ddns_dnspod_secret_id": "",
    "ddns_dnspod_secret_key": "",
    "ddns_dnspod_ttl": "600",
    "ddns_webhook_url": "",
    "ddns_webhook_method": "POST",
    "ddns_webhook_headers": "",
    "ddns_webhook_body": "",
    "ddns_webhook_ttl": "600",
    # Telegram
    "notify_tg_enabled": "0",
    "notify_tg_token": "",
    "notify_tg_chat_id": "",
    "notify_tg_proxy": "",
    # 邮件
    "notify_mail_enabled": "0",
    "notify_mail_host": "",
    "notify_mail_port": "465",
    "notify_mail_security": "ssl",
    "notify_mail_username": "",
    "notify_mail_password": "",
    "notify_mail_to": "",
    # Webhook
    "notify_wh_enabled": "0",
    "notify_wh_url": "",
    "notify_wh_method": "POST",
    "notify_wh_headers": "",
    "notify_wh_body": "",
}


def connect() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    if conn is not None:
        return conn
    settings.ensure_dirs()
    conn = sqlite3.connect(str(settings.DB_PATH), timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=15000")
    _local.conn = conn
    return conn


def close() -> None:
    """关闭并清理当前线程持有的 SQLite 连接（供优雅停机或测试清理使用）。"""
    conn = getattr(_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
        _local.conn = None


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _migrate(conn: sqlite3.Connection) -> None:
    """补齐老库缺的列。CREATE TABLE IF NOT EXISTS 不会给已存在的表加字段。"""
    additions = {
        "servers": {
            "site": "TEXT NOT NULL DEFAULT 'china'",
            "monthly_cost": "REAL",
            "balance_amount": "REAL",
            "billing_currency": "TEXT NOT NULL DEFAULT ''",
            "billing_cycle": "TEXT NOT NULL DEFAULT ''",
            "billing_updated_at": "INTEGER NOT NULL DEFAULT 0",
            "billing_error": "TEXT NOT NULL DEFAULT ''",
            "sort_order": "INTEGER NOT NULL DEFAULT 0",
            "stop_mode": "TEXT NOT NULL DEFAULT 'StopCharging'",
            # 流量探针（vnstat）。全部默认中性值：不生成令牌就等于没启用，
            # 老库升级上来行为与升级前逐字节一致。
            "net_mode": "TEXT NOT NULL DEFAULT 'eip'",
            "probe_token_hash": "TEXT NOT NULL DEFAULT ''",
            # 令牌明文：只用来在实例设置里重新显示安装命令（用户重装系统后要能再复制一次）。
            # 权限只有「给这一台实例上报读数」，比 AccessKey 低得多，且读取需要管理员登录态。
            "probe_token": "TEXT NOT NULL DEFAULT ''",
            "probe_last_at": "INTEGER NOT NULL DEFAULT 0",
            "traffic_api_gb": "REAL",
            "traffic_probe_gb": "REAL",
            "cpu_cores": "INTEGER NOT NULL DEFAULT 0",
            "memory_mb": "INTEGER NOT NULL DEFAULT 0",
            "disk_gb": "INTEGER NOT NULL DEFAULT 0",
            "bandwidth_mbps": "INTEGER NOT NULL DEFAULT 0",
            "bandwidth_type": "TEXT NOT NULL DEFAULT ''",
            "bandwidth_package_id": "TEXT NOT NULL DEFAULT ''",
            "charge_type": "TEXT NOT NULL DEFAULT ''",
        },
        "shift_members": {
            "slot_name": "TEXT NOT NULL DEFAULT ''",
            "start_time": "TEXT NOT NULL DEFAULT ''",
            "end_time": "TEXT NOT NULL DEFAULT ''",
            "days": "INTEGER NOT NULL DEFAULT 0",
            # 一月一轮的起止日（1–31，含首尾）：有了它，每段位置才是用户填出来的，
            # 不再由「上一个的结束日 + 1」推出来 —— 这样月中也能留空档。
            # 0 表示没填（一天一轮的成员、或迁移前的老月表）。
            "start_day": "INTEGER NOT NULL DEFAULT 0",
            "end_day": "INTEGER NOT NULL DEFAULT 0",
        },
        "balance_state": {
            "settle": "TEXT NOT NULL DEFAULT ''",
        },
        "shift_groups": {
            "cycle": "TEXT NOT NULL DEFAULT 'day'",
            "switch_time": "TEXT NOT NULL DEFAULT '00:00'",
            "window_start": "TEXT NOT NULL DEFAULT '00:00'",
            "window_end": "TEXT NOT NULL DEFAULT '00:00'",
        },
        "events": {
            "status": "TEXT NOT NULL DEFAULT 'done'",
            "progress": "TEXT NOT NULL DEFAULT ''",
            "finished_at": "INTEGER NOT NULL DEFAULT 0",
            "pending_status": "TEXT NOT NULL DEFAULT ''",
            "pending_kind": "TEXT NOT NULL DEFAULT ''",
            "pending_ts": "INTEGER NOT NULL DEFAULT 0",
        },
        "keepalives": {
            "start_time": "TEXT NOT NULL DEFAULT ''",
            "end_time": "TEXT NOT NULL DEFAULT ''",
            "start_day": "INTEGER NOT NULL DEFAULT 0",
            "end_day": "INTEGER NOT NULL DEFAULT 0",
        },
        "shift_runs": {
            "stage": "TEXT NOT NULL DEFAULT ''",
            "event_id": "INTEGER NOT NULL DEFAULT 0",
            "manual": "INTEGER NOT NULL DEFAULT 0",
            "origin": "TEXT NOT NULL DEFAULT ''",
            "dns_before": "TEXT NOT NULL DEFAULT ''",
            "failover_reason": "TEXT NOT NULL DEFAULT ''",
            "failover_from": "INTEGER NOT NULL DEFAULT 0",
            "duty_day": "TEXT NOT NULL DEFAULT ''",
        },
        "dns_records": {
            "sort_order": "INTEGER NOT NULL DEFAULT 0",
            "provider": "TEXT NOT NULL DEFAULT ''",
            "zone_id": "TEXT NOT NULL DEFAULT ''",
            "cloud_record_id": "TEXT NOT NULL DEFAULT ''",
            "source": "TEXT NOT NULL DEFAULT 'manual'",
            "created_at": "INTEGER NOT NULL DEFAULT 0",
            "last_detail": "TEXT NOT NULL DEFAULT ''",
        },
        "flags": {
            "value": "INTEGER NOT NULL DEFAULT 0",
        },
        "cost_accounts": {
            # 账单里的 OwnerID：同一阿里云账号用不同 RAM 子账号（不同 AK）接入时按它归并
            "owner_id": "TEXT NOT NULL DEFAULT ''",
            # 阿里云 Billing → 月账单汇总（QueryBillOverview）权威已出金额与对应账期
            "overview_mtd": "REAL",
            "overview_cycle": "TEXT NOT NULL DEFAULT ''",
            # 上次费用分析（定时 / 手动重新分析）那一刻的官网已出基线与账期，与 10 分钟轮询解耦防预测漂移
            "analysis_overview_mtd": "REAL",
            "analysis_cycle": "TEXT NOT NULL DEFAULT ''",
        },
        "bill_daily": {
            # 计费项稳定标识（BillingItemCode），不受账单语言影响；老数据补空串由名称兜底
            "billing_item_code": "TEXT NOT NULL DEFAULT ''",
            # 产品代码与产品名（ecs / eip / snapshot / oss / cdt 等），供扣费体检识别 OSS 等隐形扣费产品
            "product_code": "TEXT NOT NULL DEFAULT ''",
            "product_name": "TEXT NOT NULL DEFAULT ''",
        },
        "traffic_samples": {
            "source": "TEXT NOT NULL DEFAULT 'api'",
        },
        "net_probe_state": {
            "enabled": "INTEGER NOT NULL DEFAULT 0",
            "script_cap": "INTEGER NOT NULL DEFAULT 0",
        },
    }
    for table, columns in additions.items():
        existing = _columns(conn, table)
        for name, ddl in columns.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

    # 老库升级上来的 dns_records 行没有 source 列，ALTER 默认填 'manual'（列表可见）。
    # 不能把旧记录整体标成 legacy 藏起来 —— 老用户那些已经绑到服务器/换班组、正在同步的
    # CF 记录都是从旧面板里真实添加的，升级后必须照常出现在 DNS 列表里（provider 为空时
    # 回落默认服务商 Cloudflare，后台同步/绑定关系原样保留）。

    # DNS 账本：老库里的记录补上入账时间（老库的 updated_at 就是登记时间）
    conn.execute(
        "UPDATE dns_records SET created_at = CASE WHEN updated_at > 0 THEN updated_at "
        "ELSE CAST(strftime('%s','now') AS INTEGER) END WHERE created_at = 0"
    )

    # 老库上 idx_dns_target 是「一个目标只能占一条记录」的 UNIQUE 索引，
    # 现在一个目标可以挂多条域名，必须把它拆掉，否则第二条绑不上。
    conn.execute("DROP INDEX IF EXISTS idx_dns_target")

    # 探针上报要按令牌反查实例：不建索引就是全表扫，虽然实例数不多，
    # 但这是每 5 分钟一次、每台一次的高频路径，顺手加上。
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_servers_probe_token "
        "ON servers(probe_token_hash)"
    )

    # 老库里还在转的事件没有 pending_ts（新列默认 0）：补成创建时刻，等价于
    # 升级前的行为（超时按 ts 算），不会因为升级把在跑的事件一次性判超时。
    conn.execute("UPDATE events SET pending_ts=ts WHERE pending_ts=0 AND status='running'")

    # 配额现在是用户可改的普通字段（默认值按地域取 20 / 200 GB），迁移**不能**再把它
    # 拉回流量包额度：阿里以后调免费额度、或者账号单独谈过配额，重启一次就被改回去
    # 等于这个字段白给。这里只保证数据自洽：老库里配额 <= 0 的（早期手填写坏）补齐。
    conn.execute(
        "UPDATE servers SET quota_gb = CASE WHEN region_id LIKE 'cn-%' "
        "AND region_id NOT LIKE 'cn-hongkong%' THEN 20 ELSE 200 END "
        "WHERE quota_gb IS NULL OR quota_gb <= 0"
    )
    # 阈值不能超过配额。**只在超配额（非法值）时**按「新建实例默认阈值（% 配额）」重算，
    # 不能按「超过 pct% 就压」：阈值在 (pct%, 配额] 之间是用户主动填的合法值
    # （比如海外机填满 200 GB），每次启动都压到 90% 等于悄悄把保护提前、还改不回来。
    # 用 pct 而不是直接压到 100%：国内机老阈值 180 该变成 18，而不是 20，
    # 否则等于把流量保护放宽到烧穿整个包。
    # 阈值为 0 / 负数是坏数据（任何用量都判超限，机器一启动就被停），一并补默认值。
    row = conn.execute(
        "SELECT value FROM settings WHERE key='traffic_threshold_pct'"
    ).fetchone()
    try:
        pct = float(row[0]) if row else 0.0
    except (TypeError, ValueError):
        pct = 0.0
    if not 0 < pct <= 100:
        pct = 90.0
    conn.execute(
        "UPDATE servers SET threshold_gb = ROUND(quota_gb * ? / 100.0) "
        "WHERE threshold_gb <= 0 OR threshold_gb > quota_gb",
        (pct,),
    )

    _migrate_day_slots(conn)
    _migrate_month_days(conn)


def _migrate_day_slots(conn: sqlite3.Connection) -> None:
    """一天一轮的组：把「只填了小时数」的成员补成起止时刻。

    以前一天一轮还有一套「按小时数首尾相接一直循环」的算法，周期会跨天漂移
    （5 小时 + 2 小时 → 每 7 小时一轮，每天的交班点往前挪 3 小时）。现在一天一轮
    只有「当天 0–24 点的一张排班表」，时刻是唯一的数据来源，工时是派生值。

    老组只存了 hours、没有时刻，这里按各自小时数的比例铺满一整天
    （5 小时 + 2 小时 → 17:09 + 06:51）。**不能照字面从 0 点排**：那样 5+2 只剩
    7 小时有人当班，升级后每天多出 17 小时空档、实例整天停着，等于悄悄把用户
    的运行时长砍掉一大半。按比例铺满才和升级前「一直有人在班」的行为一致。
    已经是时刻表的组一个字节都不动。
    """
    groups = conn.execute(
        "SELECT id FROM shift_groups WHERE COALESCE(cycle, 'day') <> 'month'"
    ).fetchall()
    for (group_id,) in groups:
        rows = conn.execute(
            "SELECT id, hours, start_time, end_time FROM shift_members "
            "WHERE group_id=? AND enabled=1 ORDER BY position",
            (group_id,),
        ).fetchall()
        if not rows:
            continue
        # 只要还有一台填了时刻，就当这张表已经迁过（混填是非法配置，不在这里修）
        if any((row["start_time"] or "") and (row["end_time"] or "") for row in rows):
            continue
        weights = [float(row["hours"] or 0) for row in rows]
        if sum(weights) <= 0:
            weights = [1.0] * len(rows)
        total = sum(weights)
        cursor = 0
        for index, (row, weight) in enumerate(zip(rows, weights)):
            # 最后一位兜到 24:00，除不尽的余数全给他，保证正好铺满一天
            end = 1440 if index == len(rows) - 1 else cursor + max(1, round(weight / total * 1440))
            conn.execute(
                "UPDATE shift_members SET start_time=?, end_time=?, hours=? WHERE id=?",
                (
                    f"{(cursor % 1440) // 60:02d}:{(cursor % 1440) % 60:02d}",
                    f"{(end % 1440) // 60:02d}:{(end % 1440) % 60:02d}",
                    round((end - cursor) / 60, 2),
                    row["id"],
                ),
            )
            cursor = end
        # 排班表整张换了，轮换起点也得跟着重置，否则旧 run 的 slot 键对不上
        conn.execute("UPDATE shift_groups SET anchor_at=? WHERE id=?", (int(time.time()), group_id))


def _migrate_month_days(conn: sqlite3.Connection) -> None:
    """一月一轮的组：把「只填了天数」的成员补成起止日。

    以前月表只存 days，位置是从 1 号起按顺序累加推出来的，所以只能末尾留空档。
    现在起止日是唯一的数据来源（days 退化成派生值 = 止日 - 起日 + 1），月中也能留空。
    老组没有起止日，这里按原来的顺序铺一遍写进去 —— 和升级前引擎排出来的表完全一致，
    升级后不会突然多出几天空档。

    已经有起止日的组一个字节都不动；停用的成员不占日子（引擎会过滤），保持 0。
    """
    groups = conn.execute(
        "SELECT id FROM shift_groups WHERE COALESCE(cycle, 'day') = 'month'"
    ).fetchall()
    for (group_id,) in groups:
        rows = conn.execute(
            "SELECT id, days, start_day, end_day FROM shift_members "
            "WHERE group_id=? AND enabled=1 ORDER BY position",
            (group_id,),
        ).fetchall()
        if not rows:
            continue
        # 每台都有起止日 = 已经迁过，整组跳过
        if all(int(row["start_day"] or 0) > 0 and int(row["end_day"] or 0) > 0 for row in rows):
            continue
        # 只补「没有起止日」的行，已有段原样保留。
        # 以前这里是「只要有一行缺就整组按 days 重铺」—— 用户特意留的月中空档
        # （1–8 当班、9–14 停机、15–24 再当班）会被悄悄改成首尾相接的 1–8 / 9–18，
        # 每天跑错机器还看不出来。补的位置接在已有段之后，不覆盖、不重叠。
        pending = [
            (int(row["id"]), max(0, int(row["days"] or 0)))
            for row in rows
            if not (int(row["start_day"] or 0) > 0 and int(row["end_day"] or 0) > 0)
        ]
        if pending and all(days <= 0 for _id, days in pending):
            # 天数全空：按 31 天平摊（除不尽的余数给最后一位），和 repo 那条兜底一致。
            # 不能一台给一天 —— 那等于升级后把老组整月砍成两天有人。
            base = max(1, 31 // len(pending))
            pending = [
                (row_id, base if index < len(pending) - 1 else max(1, 31 - base * (len(pending) - 1)))
                for index, (row_id, _days) in enumerate(pending)
            ]
        cursor = max((int(row["end_day"] or 0) for row in rows), default=0) + 1
        for row_id, days in pending:
            # 严格按自己的天数铺，铺不满 31 天剩下的就是空档 —— 和升级前
            # 「_month_layout 用 days 顺序铺」的结果逐日一致，不多不少
            start = cursor
            end = min(start + max(1, days) - 1, 31)
            end = max(end, start)
            conn.execute(
                "UPDATE shift_members SET start_day=?, end_day=?, days=? WHERE id=?",
                (start, end, end - start + 1, row_id),
            )
            cursor = end + 1
        # 排班表从「顺序推」变成「填出来的」，轮换起点跟着重置，避免旧 run 的 slot 对不上
        conn.execute("UPDATE shift_groups SET anchor_at=? WHERE id=?", (int(time.time()), group_id))


def init_db() -> None:
    global _initialized
    with _init_lock:
        if _initialized:
            return
        conn = connect()
        conn.executescript(SCHEMA)
        conn.execute("BEGIN IMMEDIATE")
        try:
            _migrate(conn)
            for key, value in DEFAULTS.items():
                conn.execute(
                    "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO NOTHING",
                    (key, value),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        _initialized = True


def query(sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
    return connect().execute(sql, tuple(params)).fetchall()


def query_one(sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
    return connect().execute(sql, tuple(params)).fetchone()


def execute(sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
    return connect().execute(sql, tuple(params))


def insert(sql: str, params: Iterable[Any] = ()) -> int:
    cur = connect().execute(sql, tuple(params))
    return int(cur.lastrowid or 0)
