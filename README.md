# CDT-Management

**Docker 搭建的阿里云 CDT 实例运维与托管面板：流量保护、探针监控、定时换班与流量均衡、多服务商 DDNS、费用分析与多渠道通知。**

[![license](https://img.shields.io/badge/license-MIT-green)](LICENSE)
![python](https://img.shields.io/badge/python-3.13-blue)
![docker](https://img.shields.io/badge/docker-amd64%20%7C%20arm64-2496ed)

## 🖥️ 界面预览

浅色 / 深色自由切换，「经典瓷白 / 动森海岛」双风格（右上角一键切换，点击查看大图）

<p align="center">
  <a href="docs/screenshots/02-dashboard.png"><img src="docs/screenshots/02-dashboard.png" width="48.2%" align="top" alt="总览（经典瓷白）"></a>
  <a href="docs/screenshots/03-dashboard-animal.png"><img src="docs/screenshots/03-dashboard-animal.png" width="48.2%" align="top" alt="总览（动森海岛）"></a>
</p>

<details>
<summary>手机端预览（自适应布局，点击展开）</summary>

<p align="center">
  <a href="docs/screenshots/04-mobile-dashboard.png"><img src="docs/screenshots/04-mobile-dashboard.png" width="23.84%" align="top" alt="手机端总览（经典瓷白）"></a>
  <a href="docs/screenshots/05-mobile-dashboard-animal.png"><img src="docs/screenshots/05-mobile-dashboard-animal.png" width="23.84%" align="top" alt="手机端总览（动森海岛）"></a>
  <a href="docs/screenshots/06-mobile-instances.png"><img src="docs/screenshots/06-mobile-instances.png" width="23.84%" align="top" alt="手机端实例管理（经典瓷白）"></a>
  <a href="docs/screenshots/07-mobile-instances-animal.png"><img src="docs/screenshots/07-mobile-instances-animal.png" width="23.84%" align="top" alt="手机端实例管理（动森海岛）"></a>
</p>

</details>

## ✨ 主要功能

**实例不限计费方式**：流量保护、探针监控与流量均衡只看用量，抢占式、按量付费与包年包月均适用。

### 【流量保护】

**防免费额度用穿产生高额流量费**：最高优先级底线保护，每台实例单独设阈值，超限自动停机；换班组与均衡组优先尝试组内故障转移。

<details>
<summary>详细说明</summary>

> 超限停机后不再拉起。
>
> 流量回落到阈值以下（月初流量包重置或调高阈值）会清掉标记，自动恢复开机。
>
> **故障转移**：换班组、均衡组通用 —— 当班流量到阈值、当班连续 3 次拉不起来，或反向探针确认三网阻断（开启故障转移策略时），就交给组内用量最低的健康成员顶上；接替的成员也拉不起来，继续换下一个；全都超限就全局熔断停机。
>
> **统计口径**：用量取 `cdt:ListCdtInternetTraffic` 池合计；装了 vnstat 的实例，判定值取接口值与探针值中较大者（见「流量探针」）。免费额度按账号分两个池（中国内地 / 非中国内地含中国香港），同池实例共用；实例配额默认取地域池额度，以阿里云控制台为准，可手动改。

</details>

### 【流量探针】（可选）

**弥补官方 API 流量刷新数小时的延迟**：在实例内安装 vnstat 每 60 秒上报本机实时流量，让超限停机更及时、流量保护更可靠。

<details>
<summary>详细说明</summary>

> **怎么装**：实例管理 → 实例卡片右上角「编辑」按钮（铅笔图标）→ 拉到底部的「高级选项 · 流量探针」，生成令牌后复制面板上的安装命令到机器执行。装完 vnstat 每 60 秒上报一次，其数据落盘间隔也会从 5 分钟调到 1 分钟。重装系统后复制同一条命令重跑即可。
>
> **流量修正**：vnstat 从安装那一刻才开始记账，之前用掉的它不知道。首次安装时按回车即可按接口值校准，脚本会自动扣掉已记部分、只存差额；后续若因延迟结算或开关机导致接口值高于探针值，心跳会自动向上补差并同步回写本机账本（只升不降，不改写 vnstat 真实累计）。
>
> **判定规则**：接口值与探针值取大；探针 5 分钟没上报，退回按接口值判定。读数明显失真时直接忽略 —— 超过配额 1.5 倍，或接口值已过配额 20% 而探针是它的 3 倍。判定时仍用接口值，保护不会放松。
>
> **公网计费口径（自动核对）**：弹性公网 IP 只计出方向，共享带宽取出入较大者；探针安装与心跳会自动向阿里云核对实例当前是否加入共享带宽包并同步口径，无需手工反复切换。
>
> **月度重置**：两边都按北京时间自然月，月初不会带上个月的量；安装后打印的「计费 / 出站 / 入站」也是北京时间口径。
>
> **怎么卸**：复制面板上的卸载命令到机器执行，会停定时任务、删掉本机探针数据、清空面板记录并卸载 vnstat（装探针前本来就有的 vnstat 会保留）。
>
> **不装不影响现有功能**：超限、熔断、换班、均衡都照常用，只是没装探针时流量判定仅按官方 API 接口返回的值来。

</details>

### 【反向探针】（可选）

**第一时间发现公网 IP 被阻断或三网线路异常**：复用流量探针每分钟向国内三网发起轻量 TCP 握手探测，连续确认阻断后自动推送告警、组内故障转移或更换弹性 IP。

<details>
<summary>详细说明</summary>

> **探测方式**：默认每 60 秒随流量探针心跳用 `curl` 测国内三网（默认上海电信 / 联通 / 移动 80 端口）TCP 三次握手耗时（`time_connect`），零额外依赖、流量开销极低；全部国内节点失败时，隔 5 秒立刻复核并探测海外基准（默认 `1.1.1.1:443`）区分「被阻断」与「本机断网」。
>
> **开启方式**：总开关默认开启，单台实例默认关闭。在 **模块 → 反向探针** 按需勾选开启对应实例；老版流量探针在面板里会标黄提示「待重装探针」，在机器上重跑一次安装命令即可开始上报。
>
> **处置策略**（在 **模块 → 反向探针 → 参数设置** 配置，默认仅推送告警）：
> - **仅推送告警**：连续阻断达到确认轮数（默认 3 轮）后推送告警，恢复时再通知；
> - **组内故障转移**：实例属于联合换班或流量均衡组时，自动切向组内其他健康备机并推送故障转移报告；
> - **自动更换弹性 IP**：触发一键换 IP 并同步 DDNS（内置每日每机换 IP 熔断上限与冷却期，防止循环换 IP 产生额外保有费）。

</details>

### 【单机保活】

**保住单台实例在线率并兼顾省费**：一台实例单独托管，掉线第一时间自动拉起，可按需设定每日运行窗口或每月运行日期。

<details>
<summary>详细说明</summary>

> 每轮巡检（默认 60 秒，间隔与起始秒可自定义）发现停机就下发开机，直到拉起；启动中不重复下发。
>
> **运行窗口（可选）**：只让实例在指定时段或日期在线，比如每天 `08:00–20:00`，或本月 `1–16` 号；两项都填按交集算。
>
> - 结束早于开始即跨午夜（如 `20:00–次日 06:00`）；全天填 `00:00–24:00`
> - 窗口外自动停机，窗口内自动保活，两端都**不推通知**
> - 编辑窗口时联动「费用分析」实时给出目标上限内的建议时长与月末预估费用

</details>

### 【联合换班】

**以降低成本为宗旨（尤其适合抢占式/按量实例）**：多台实例编成一组轮流当班，同一时刻只留一台运行，其余节省停机只收极低的磁盘费。

<details>
<summary>详细说明</summary>

> **一天一轮**：排一张当天 0–24 点的时刻表，每台填起止时刻（工时由时刻算出来，结束可填 `24:00`），没排到的时段是空档、全组停机；当天最后一班可跨午夜（结束早于开始）。
>
> **一月一轮**：每台填起止日（如 `1–8`、`15–24`），段间空出的日子是空档、全组停机；当班日只在运行窗口内开机（全天 `00:00–24:00`，结束早于开始即跨午夜、月末溢出）。止日超当月天数自动截到月末。想铺满点「平摊天数」。
>
> **排班周期**：喜欢感受换班乐趣选择一天一轮，喜欢静默无感换班选择一月一轮，费用差别不大；编辑排班时联动「费用分析」给出各实例的每日最长开机建议与免单结论。
>
> **交接顺序**：上班准时 —— 到点先把当班实例开机；下班不抢跑 —— 等下一台确认运行中，上一台才停机。

</details>

### 【流量均衡】

**以平摊多台实例免费流量包为宗旨**：组内多台实例跑同一套服务，每到评估整点比对累计用量，当班超出最少成员达到差值阈值即自动切换域名。

<details>
<summary>详细说明</summary>

> **成员前提**：每台都部署同一套服务、同一份配置，域名指过去就能直接接客，不用改客户端。
>
> **评估周期**：1 / 3 / 6 / 12 / 24 小时，只在整点评估（3 小时即 00/03/06…，24 小时是每天 0 点）。
>
> **差值阈值**：当班比最少的那台多出这么多 GB 才值得切；设太小，域名会每个周期抖一次。可选 1 / 5 / 10 / 30 / 50 GB（默认 10 GB）。
>
> **切换顺序**：先把接替的那台拉起并确认在运行 → 再改 DDNS → 最后才处理其余成员。
>
> **其余成员只停不拉**：组员可能三台以上，一次切换只「拉」接替的那台，其余成员一律不下发开机；被换下来的当班和其他待机成员，设了「下班后停机」的按实例设置的停机模式停掉，设了保持运行的不去动它。
>
> **状态到位才出报告**：下发停/开机只是指令，事件会等每台真实到位（读到 Stopped / Running 与真实停机模式）才收尾并推送报告，最长等 10 分钟。
>
> **评估点只比差值**：每轮只读全组用量、比差值，期间不对任何成员做开关机纠正，开关机只发生在换人这一刻。待机成员流量到阈值照样会被停，这是流量保护。
>
> **与换班的区别**：换班看时钟、到点交接停机；均衡看累计流量、不排班，两者不能挂同一台机器。
>
> **统计延迟**：API 获取的流量使用有延迟；对实时性有要求的 CDT 深度用户，可在实例设置里启用 vnstat 探针（见「流量探针」）。

</details>

### 【一键更换 IP】

**出口 IP 质量不佳或需要更换网段时一键换新**：按旧 IP 原配置申请全新弹性公网 IP，自动绑定并同步 DDNS，支持保留旧 IP 随时回退。

<details>
<summary>详细说明</summary>

> **怎么换**：实例管理 → 实例卡片右上角「更换 IP」按钮（网络图标），依次完成四步弹窗：准备 → 核对配置 → 换完怎么处理 → 确认。若选择保留旧 IP，卡片上会出现「回退 / 释放」按钮；旧 IP 保留期间不能再次更换。
>
> **支持范围**：只支持绑定在 ECS 上的普通按量 IP；固定公网 IP、预付费或带宽计费的实例不支持。
>
> **新 IP 完全参照旧 IP**：线路、计费方式、资源组、是否加入共享带宽包，都跟旧 IP 一致，不做「顺便升级」。
>
> **带宽怎么来**：旧 IP 是独立 IP，就按它自己的带宽申请；旧 IP 在共享带宽包里，就按这条 IP 自身的带宽申请完，再加进同一个包 —— 不新建包，也不改包带宽。
>
> **回退**：旧 IP 绑回来、新 IP 解绑释放，DDNS 改回旧 IP，报告按「回退 IP 成功」出。
>
> **权限**：`AliyunEIPFullAccess` 必给；旧 IP 在共享带宽包里时再加 `AliyunCommonBandwidthPackageFullAccess`。

</details>

### 【DDNS】

**换 IP、换班或均衡切换后域名无感跟随**：支持 Cloudflare、阿里云 DNS、DNSPod 与自定义 Webhook，一条记录绑定实例、换班组或均衡组，公网 IP 变动自动同步。

<details>
<summary>详细说明</summary>

> **多服务商与独立绑定**：在 **设置 → DDNS** 配置各家服务商凭据（支持同时配置多家），在 **模块 → DDNS** 登记或导入云端记录并绑定到对应实例 / 换班组 / 均衡组，每条记录可单独指定服务商。
>
> **同步机制**：巡检默认 60 秒一轮，只拿阿里云 API 返回的 IP 比对本地记录，不频繁打云端 DNS；停机或还没拿到公网 IP 的机器直接跳过，不会把域名指向空地址。
>
> 手动开机、保活拉起、换班结算这三个时点会强制查一次真实解析值；一致就不动记录，页面的「上次同步」也不跳。
>
> 只认 A 记录（IPv4），TTL 和代理开关（Cloudflare 小云朵）按设置一起写；支持记录排序与云端同步状态查看。

</details>

### 【费用分析与费用排雷】

**掌控每月真实账单、守住国际站 $0.50 免单线并清查隐形扣费**：已出账单直接对齐阿里云官网月账单汇总，按日账单推算开机/停机小时费与月末预测，内置「费用排雷」一键排查闲置计费项。

<details>
<summary>详细说明</summary>

> **官网对齐与双曲线预测**：常规费用查询间隔同步官网 `QueryBillOverview` 月账单汇总（与阿里云控制台「月账单概览」一分不差，缺权限时自动回退全账号月账单）；每日定时（默认 `06:00`）拉取按天明细（T+1）并同步实时美元汇率，推算各实例当前托管下的月末预测，点击任意实例行可查看本月累计与预测曲线。
>
> **国际站免单与预警**：按阿里云账号整月消费自动判定国际站 `< $0.50` 免单与实付金额；支持站点级/实例级目标上限与低余额预警水位，并直接为单机保活和联合换班提供每日建议开机时长。
>
> **费用排雷**（**模块 → 费用分析 → 费用排雷**）：全账号只读扫描 5 类隐形扣费来源 —— **闲置 EIP 保有费**、**未挂载云盘**、**非镜像快照**（自动识别香港/东京等地域 5 GiB 免费额度）、**普通停机 ECS**（`KeepCharging` 停机仍计费）以及近 30 天日账单中的 **OSS / 未纳管资源扣费**；可释放/删除项支持带资源 ID 二次确认的一键清理。

</details>

### 【多渠道通知】

**不用盯面板也能掌握全局动态**：支持 Telegram、邮件、Webhook、Bark 四类渠道同时开启，重要状态流转与每日汇总自动推送。

<details>
<summary>通知示例（点击查看大图）</summary>

<p align="center">
  <a href="docs/screenshots/25-notify-overview.png"><img src="docs/screenshots/25-notify-overview.png" width="96.8%" alt="12 张通知示例：换班完成、均衡完成、更换 IP、抢占恢复、三网恢复、每日报告、故障转移、换班异常、余额预警、三网阻断、超限停机、全局熔断"></a>
</p>

</details>

<details>
<summary>详细说明</summary>

> 覆盖换班完成、故障转移（流量超限 / 保活超时 / 反向探针阻断）、全局熔断、超限停机、流量均衡切换、抢占恢复、一键换 IP、低余额预警、登录安全告警、运行异常与每日报告；全部事件记录可在 **模块 → 事件报告** 按分类检索与展开过程详情。

</details>

## 🚀 快速开始

三种装法任选。默认数据目录 `/opt/docker/cdt-management`，宿主机端口 `8282` 映射容器 `8080`。

装好后访问 `http://你的地址:8282`，首次会引导创建管理员。

### 方式一：一键脚本（最省事）

```bash
curl -fsSL https://raw.githubusercontent.com/BeacherZ/cdt-management/main/install.sh | bash
```

内部走 `docker run`；没装 Docker 会自动装。换端口或目录加环境变量：

```bash
curl -fsSL https://raw.githubusercontent.com/BeacherZ/cdt-management/main/install.sh | PORT=18282 DIR=/srv/cdt bash
```

**升级**：重跑同一条命令。已是最新就不动容器，有新版本才重建，数据不动。

<details>
<summary>方式二：docker compose</summary>

```yaml
services:
  cdt-management:
    image: ghcr.io/beacherz/cdt-management:latest
    container_name: cdt-management
    restart: unless-stopped
    init: true
    ports:
      - "8282:8080"
    environment:
      TZ: Asia/Shanghai
      CDT_DATA_DIR: /data
    volumes:
      - /opt/docker/cdt-management:/data
```

```bash
mkdir -p /opt/docker/cdt-management
docker compose up -d
docker compose logs -f cdt-management
```

**升级**（两行一起粘，任意目录可跑）：

```bash
D=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' cdt-management)
cd "$D" && docker compose pull && docker compose up -d
```

</details>

<details>
<summary>方式三：docker run</summary>

```bash
mkdir -p /opt/docker/cdt-management

docker run -d --name cdt-management --restart unless-stopped --init \
  -p 8282:8080 \
  -e TZ=Asia/Shanghai \
  -e CDT_DATA_DIR=/data \
  -v /opt/docker/cdt-management:/data \
  ghcr.io/beacherz/cdt-management:latest
```

**升级**：

```bash
docker pull ghcr.io/beacherz/cdt-management:latest
docker rm -f cdt-management

# 再把上面那条 docker run 原样粘一次，挂载目录不动，数据不会丢
```

Windows 挂载路径写成 `-v D:/docker/cdt-management:/data`。

</details>

### 卸载

```bash
# 只删本项目（容器、镜像和数据目录一起删）
curl -fsSL https://raw.githubusercontent.com/BeacherZ/cdt-management/main/install.sh | UNINSTALL=1 bash

# 连 Docker 一起卸（本机所有容器和镜像都会没）
curl -fsSL https://raw.githubusercontent.com/BeacherZ/cdt-management/main/install.sh | UNINSTALL=docker bash
```

两条都会再确认一次 `yes`。

## 🔑 阿里云 RAM 权限

完整使用需给当前用户添加以下 RAM 权限（RAM 访问控制 → 身份管理 → 用户 → 权限管理）：

| RAM 权限 | 用在哪 |
| --- | --- |
| `AliyunECSFullAccess` | 查实例、配置规格、开机、停机（含节省停机）及费用排雷清理云盘/快照 |
| `AliyunCDTReadOnlyAccess` | 读当月 CDT 公网流量（缺了整轮对账失败，必须给） |
| `AliyunBSSReadOnlyAccess` | 账户余额、官网月账单汇总、费用分析预测与费用排雷账单核验（缺了仅影响费用相关功能，启停不受影响） |
| `AliyunEIPFullAccess` | **换 IP 与排雷释放闲置 EIP 必需**：查 IP、分配、绑定、解绑、释放 |
| `AliyunCommonBandwidthPackageFullAccess` | 旧 IP 在共享带宽包里才要：读包、加 IP、移 IP |

- 国内站和国际站的 AK 不通用，一台实例一套凭据
- RAM 控制台：[国内站](https://ram.console.aliyun.com/users) · [国际站](https://ram.console.alibabacloud.com/users)

## 🧭 配置流程

1. **实例** → 添加实例：填别名、Region、AccessKey ID/Secret、实例 ID、配额与超限阈值，按需选停机模式（默认节省停机）；需要实时流量或反向探针时在实例编辑底部启用流量探针
2. **托管**四选一（不同的机器可以各走各的，但**同一台只能进一种流程**）：
   - **托管 → 单机保活**：添加保活并勾选实例，按需设定运行窗口或日期段
   - **托管 → 联合换班**：新建换班组，选排班周期（一天一轮 / 一月一轮），按顺序添加成员
   - **托管 → 流量均衡**：新建均衡组，选评估周期与差值阈值，按顺序添加成员（每台的「下班后」动作单独设）
   - **闲散手动**：什么都不加，留在实例管理里手动开关机
3. **设置 → DDNS** 配置 Cloudflare / 阿里云 DNS / DNSPod / Webhook 凭据，再到 **模块 → DDNS** 添加或导入记录并绑定实例或组
4. **模块 → 费用分析**：按需设置站点目标上限、低余额预警水位，点击「重新分析」与「费用排雷」
5. **模块 → 反向探针**：按需勾选要开启三网探活的实例与处置策略
6. **设置 → 通知**：配置通知渠道（Telegram / 邮件 / Webhook / Bark），点「发送测试」确认能收到
7. 回 **总览** 点右上角刷新按钮查看同步结果

## 💾 数据与备份

**推荐：面板内一键加密备份 / 恢复（设置 → 备份）**

- **导出**：设置口令（至少 8 位）一键下载 `.cdtbackup.json`（AES-256-GCM + PBKDF2 加密），完整包含实例与硬件缓存、AK/SK、保活、换班组（含月排班起止日）、均衡组、多服务商 DDNS 账本、反向探针开关策略、通知配置、近 30 天流量采样与近 35 天费用账单缓存；
- **换宿主机一键无损恢复**：在新机器启动并初始化面板后，上传备份文件并输入口令校验预览即可在线原子覆盖恢复（自动用新机 `master.key` 重加密所有凭据、自动清空内存缓存、**不会覆盖新机管理员密码与 2FA**，无需重启容器）；
- **探针无缝衔接**：实例装过流量探针 / 反向探针的，新宿主机保持相同的对外访问域名 / HTTPS 地址即可无缝继续上报（更换域名则在恢复后重新复制安装命令覆盖一次）。

**宿主机数据目录（也支持停容器后整目录冷备）**

| 路径 | 内容 |
| --- | --- |
| `cdt-management.db` | SQLite 主库：实例、托管策略、DDNS、反向探针、费用缓存、事件与流量采样 |
| `cdt-management.db-wal` / `-shm` | SQLite 运行期文件，随主库自动生成，停容器后自动合并回主库 |
| `master.key` | 加密主密钥，**目录冷备时必须与 db 一起备份**，丢了 AccessKey Secret 无法解密 |
| `logs/` | 运行日志，可不备份 |

## 🔒 公网部署与安全

- 直接暴露到公网并不安全，**建议前面套一层 HTTPS 反向代理**，只对外开放 443；
- 建议在 **设置 → 安全** 开启 **TOTP 二步验证（2FA）**（兼容 Google Authenticator / 1Password / Bitwarden，离线扫码并附带 8 个一次性恢复码）；
- 内置登录失败限流（连续失败 8 次锁定 5 分钟）、异常登录与新 IP 登录告警、会话黑名单与全接口 CSRF 防护。

## ❓ 常见问题

**流量保护**

超限停机后怎么恢复？流量回落到阈值以下（月初重置或调高阈值）会清掉标记，自动恢复开机。

**流量探针**

探针读数和接口值不一致听谁的？判定取两者较大的那个；探针 5 分钟没上报就退回按接口值判定。

**反向探针**

升级后提示「待重装探针」？旧版流量探针不含三网探测代码，复制实例设置里的安装命令在机器上重跑一次即可开始上报（不影响已有流量账本）。

**单机保活**

手动关了又被拉起？保活就是「停了就拉」，不想被拉就加运行窗口或移出保活。

**联合换班**

到点了没换？要等下一台确认 Running 才停上一台，慢一两分钟正常。

**流量均衡**

切换后待机没被拉起？只拉接替的那台，其余只停不拉。

**一键更换 IP**

哪些实例能换？只支持绑定在 ECS 上的普通按量 IP；固定公网 IP、预付费或带宽计费的实例不支持。

**DDNS**

「IP 无效跳过」？实例还没拿到公网 IPv4。

**费用分析**

已出金额为什么和阿里云官网差几分钱？已对齐官网 `QueryBillOverview` 月账单概览；在「模块 → 费用分析」点一次「重新分析」或等常规费用查询刷新后即可与官网完全一致。

**通知**

Bot Token 填了没反应？整串原样粘贴（如 `123456789:AAH…`），冒号前那串数字不能少、前后不要有空格。

## 🛠️ 开源与许可

单机保活、联合换班、流量均衡、多服务商 DDNS、流量探针、反向探针与费用分析等功能为本项目自主研发，引用代码请保留版权与许可（MIT）。

## ⭐ Show your support

如果这个项目对你有帮助，请给它一个 ⭐️！
