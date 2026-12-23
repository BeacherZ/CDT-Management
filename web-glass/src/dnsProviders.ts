import type { DnsProviderId } from './types'

/** 服务商展示顺序与文案：解析页状态条、行内下拉、密钥配置弹窗共用一份 */
export const DNS_PROVIDERS: DnsProviderId[] = ['cloudflare', 'aliyun', 'dnspod', 'webhook']

export const DNS_PROVIDER_LABELS: Record<DnsProviderId, string> = {
  cloudflare: 'Cloudflare',
  aliyun: '阿里云',
  dnspod: 'DNSPod',
  webhook: 'Webhook',
}

export const DNS_PROVIDER_TITLES: Record<DnsProviderId, string> = {
  cloudflare: 'Cloudflare',
  aliyun: '阿里云 AliDNS',
  dnspod: '腾讯云 DNSPod',
  webhook: '通用 Webhook',
}

export function dnsProviderLabel(provider: string): string {
  return DNS_PROVIDER_LABELS[provider as DnsProviderId] ?? provider
}

export function dnsProviderTitle(provider: string): string {
  return DNS_PROVIDER_TITLES[provider as DnsProviderId] ?? provider
}

export function isDnsProvider(provider: string): provider is DnsProviderId {
  return (DNS_PROVIDERS as string[]).includes(provider)
}
