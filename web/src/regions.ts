import type { RegionCatalog, SiteType } from './types'

/**
 * 地域候选与中文翻译表：内置基线 + 后端 DescribeRegions 动态同步热更新。
 *
 * sites 决定这个地域在哪个站点下可选：中国大陆地域只有中国站账号能开，
 * 国际站（alibabacloud.com 注册的账号）选不到。
 * 卡片、列表、下拉均只展示中文名，地域代码仅在鼠标悬停（title）时提示。
 */
export type RegionOption = {
  value: string
  label: string
  group: string
  sites: SiteType[]
}

const BASELINE_REGIONS: RegionOption[] = [
  { value: 'cn-hangzhou', label: '华东 1（杭州）', group: '中国大陆', sites: ['china'] },
  { value: 'cn-shanghai', label: '华东 2（上海）', group: '中国大陆', sites: ['china'] },
  { value: 'cn-beijing', label: '华北 2（北京）', group: '中国大陆', sites: ['china'] },
  { value: 'cn-zhangjiakou', label: '华北 3（张家口）', group: '中国大陆', sites: ['china'] },
  { value: 'cn-qingdao', label: '华北 1（青岛）', group: '中国大陆', sites: ['china'] },
  { value: 'cn-huhehaote', label: '华北 5（呼和浩特）', group: '中国大陆', sites: ['china'] },
  { value: 'cn-wulanchabu', label: '华北 6（乌兰察布）', group: '中国大陆', sites: ['china'] },
  { value: 'cn-shenzhen', label: '华南 1（深圳）', group: '中国大陆', sites: ['china'] },
  { value: 'cn-heyuan', label: '华南 2（河源）', group: '中国大陆', sites: ['china'] },
  { value: 'cn-guangzhou', label: '华南 3（广州）', group: '中国大陆', sites: ['china'] },
  { value: 'cn-chengdu', label: '西南 1（成都）', group: '中国大陆', sites: ['china'] },
  { value: 'cn-zhongwei', label: '西北 2（中卫）', group: '中国大陆', sites: ['china'] },
  { value: 'cn-hongkong', label: '中国香港', group: '港澳与海外', sites: ['china', 'international'] },
  { value: 'ap-southeast-1', label: '新加坡', group: '亚太', sites: ['china', 'international'] },
  { value: 'ap-southeast-3', label: '马来西亚（吉隆坡）', group: '亚太', sites: ['china', 'international'] },
  { value: 'ap-southeast-5', label: '印度尼西亚（雅加达）', group: '亚太', sites: ['china', 'international'] },
  { value: 'ap-southeast-6', label: '菲律宾（马尼拉）', group: '亚太', sites: ['china', 'international'] },
  { value: 'ap-southeast-7', label: '泰国（曼谷）', group: '亚太', sites: ['china', 'international'] },
  { value: 'ap-southeast-8', label: '马来西亚（柔佛）', group: '亚太', sites: ['china', 'international'] },
  { value: 'ap-northeast-1', label: '日本（东京）', group: '亚太', sites: ['china', 'international'] },
  { value: 'ap-northeast-2', label: '韩国（首尔）', group: '亚太', sites: ['china', 'international'] },
  { value: 'us-west-1', label: '美国（硅谷）', group: '北美', sites: ['china', 'international'] },
  { value: 'us-east-1', label: '美国（弗吉尼亚）', group: '北美', sites: ['china', 'international'] },
  { value: 'na-south-1', label: '墨西哥', group: '北美', sites: ['china', 'international'] },
  { value: 'sa-east-1', label: '巴西（圣保罗）', group: '南美', sites: ['china', 'international'] },
  { value: 'eu-west-1', label: '英国（伦敦）', group: '欧洲', sites: ['china', 'international'] },
  { value: 'eu-west-2', label: '法国（巴黎）', group: '欧洲', sites: ['china', 'international'] },
  { value: 'eu-west-3', label: '荷兰（阿姆斯特丹）', group: '欧洲', sites: ['china', 'international'] },
  { value: 'eu-central-1', label: '德国（法兰克福）', group: '欧洲', sites: ['china', 'international'] },
  { value: 'me-east-1', label: '阿联酋（迪拜）', group: '中东', sites: ['china', 'international'] },
  { value: 'me-central-1', label: '沙特阿拉伯（利雅得）', group: '中东', sites: ['international'] },
]

const LEGACY_LABELS: Record<string, string> = {
  'cn-nanjing': '华东 5（南京-本地地域）',
  'cn-fuzhou': '华东 6（福州-本地地域）',
  'cn-wuhan-lr': '华中 1（武汉-本地地域）',
  'cn-macau': '中国澳门',
  'ap-southeast-2': '澳大利亚（悉尼）',
  'ap-south-1': '印度（孟买）',
}

export let REGIONS: RegionOption[] = [...BASELINE_REGIONS]

export const GROUP_ORDER = ['中国大陆', '港澳与海外', '亚太', '北美', '南美', '欧洲', '中东', '其他海外']

/**
 * 阿里云 CDT 公网流量的免费额度按账号分两个池：中国内地、非中国内地（含中国香港）。
 *
 * 这里的额度只是**默认值**，用来给新增实例的配额打底；配额本身用户可改，阿里调额度
 * 或账号单独谈过配额都靠那一格，所以不要拿它当校验依据。
 * 判定按地域 ID 前缀（cn- 且不是 cn-hongkong），不看 group —— group 只是下拉框的
 * 分组标题，把中国香港放在「港澳与海外」里纯属菜单排版。
 */
export type TrafficPool = {
  key: 'china' | 'international'
  /** 这个池的月度免费额度，新增实例的默认配额取它 */
  quota: number
}

const CHINA_POOL: TrafficPool = {
  key: 'china',
  quota: 20,
}

const INTERNATIONAL_POOL: TrafficPool = {
  key: 'international',
  quota: 200,
}

export function poolOf(regionId?: string | null): TrafficPool {
  const key = (regionId ?? '').trim()
  // 带可用区后缀的（cn-hongkong-b）也归海外包：宁可放宽也不能把香港判成国内，
  // 判成国内会把配额从 200 砍到 20，机器会远没到额度就被停机。
  return key.startsWith('cn-hongkong')
    ? INTERNATIONAL_POOL
    : key.startsWith('cn-')
      ? CHINA_POOL
      : INTERNATIONAL_POOL
}

export const DEFAULT_REGION = 'cn-hongkong'

/** 流量包的中文名，只给悬浮提示用；配额仍以实例设置里那一格为准 */
export function poolName(regionId?: string | null): string {
  return poolOf(regionId).key === 'china' ? '国内包' : '海外包'
}

let LABELS = new Map<string, string>([
  ...Object.entries(LEGACY_LABELS),
  ...BASELINE_REGIONS.map((region) => [region.value, region.label] as const),
])

/** 同步后端下发的动态地域目录与中文翻译表（随 /api/v1/overview 热更新）。 */
export function syncRegions(catalog?: RegionCatalog | null): void {
  if (!catalog) return
  if (Array.isArray(catalog.items) && catalog.items.length > 0) {
    REGIONS = catalog.items.map((item) => ({
      value: item.value,
      label: item.label,
      group: item.group,
      sites: item.sites,
    }))
  }
  const nextLabels = new Map<string, string>([
    ...Object.entries(LEGACY_LABELS),
    ...BASELINE_REGIONS.map((region) => [region.value, region.label] as const),
  ])
  if (catalog.labels && typeof catalog.labels === 'object') {
    for (const [k, v] of Object.entries(catalog.labels)) {
      if (k && v) nextLabels.set(k, v)
    }
  }
  for (const region of REGIONS) {
    if (region.value && region.label) nextLabels.set(region.value, region.label)
  }
  LABELS = nextLabels
}

/** 地域代码 → 中文名。清单外的代码原样返回，不做猜测。 */
export function regionLabel(regionId?: string | null): string {
  const key = (regionId ?? '').trim()
  if (!key) return '未填地域'
  return LABELS.get(key) ?? key
}

export function regionsFor(site: SiteType): RegionOption[] {
  return REGIONS.filter((region) => region.sites.includes(site))
}
