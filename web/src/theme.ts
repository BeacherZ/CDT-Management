/**
 * 外观主题与界面风格：存在后端设置里（theme: light / dark / system；skin: animal / classic）。
 *
 * 样式表通过 `:root[data-theme='dark']` 与 `:root[data-skin='animal']` 切换整套变量与组件细节，
 * 切换时短暂冻结一帧过渡，避免带 transition 的卡片边框与内嵌小卡片滞后闪变。
 */
import type { SkinMode, ThemeMode } from './types'

export type ResolvedTheme = 'light' | 'dark'

const THEME_COLOR: Record<SkinMode, Record<ResolvedTheme, string>> = {
  animal: { light: '#FFFAF0', dark: '#1D272C' },
  classic: { light: '#ECEFF4', dark: '#121214' },
}

const FAVICON_CLASSIC =
  "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Cdefs%3E%3ClinearGradient id='g' x1='0' y1='0' x2='1' y2='1'%3E%3Cstop offset='0' stop-color='%232563EB'/%3E%3Cstop offset='1' stop-color='%230EA5E9'/%3E%3C/linearGradient%3E%3C/defs%3E%3Crect width='32' height='32' rx='10' fill='url(%23g)'/%3E%3Cg transform='translate(4 4)' fill='none' stroke='white' stroke-width='2.4' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='m17 2 4 4-4 4'/%3E%3Cpath d='M3 11v-1a4 4 0 0 1 4-4h14'/%3E%3Cpath d='m7 22-4-4 4-4'/%3E%3Cpath d='M21 13v1a4 4 0 0 1-4 4H3'/%3E%3C/g%3E%3C/svg%3E"

const FAVICON_ANIMAL =
  "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='10' fill='%23FFFAF0'/%3E%3Cellipse cx='16' cy='25.5' rx='8.5' ry='3.2' fill='%237c563a'/%3E%3Cpath d='M16 24.5V14.5' stroke='%234d8f44' stroke-width='2.6' stroke-linecap='round'/%3E%3Cpath d='M16 16.5C16 10.8 10.2 8 7 10.4C6 14.2 10.8 17.5 16 16.5Z' fill='%236cc764' stroke='%234b8f44' stroke-width='1.4'/%3E%3Cpath d='M16 15.5C16 9.4 22.2 6.6 25.5 9.4C26.5 13.5 21.2 16.8 16 15.5Z' fill='%2382dc74' stroke='%234b8f44' stroke-width='1.4'/%3E%3C/svg%3E"

const MQ = '(prefers-color-scheme: dark)'

function systemTheme(): ResolvedTheme {
  return window.matchMedia?.(MQ).matches ? 'dark' : 'light'
}

export function resolveTheme(mode: ThemeMode | undefined): ResolvedTheme {
  if (mode === 'dark') return 'dark'
  if (mode === 'light') return 'light'
  return systemTheme()
}

export function resolveSkin(mode: SkinMode | undefined): SkinMode {
  return mode === 'animal' ? 'animal' : 'classic'
}

function syncMeta(skin: SkinMode, theme: ResolvedTheme): void {
  document
    .querySelector('meta[name="color-scheme"]')
    ?.setAttribute('content', theme)
  document
    .querySelector('meta[name="theme-color"]')
    ?.setAttribute('content', THEME_COLOR[skin][theme])
  const nextHref = skin === 'animal' ? FAVICON_ANIMAL : FAVICON_CLASSIC
  const prev = document.querySelector<HTMLLinkElement>('link[rel="icon"]')
  if (prev && prev.getAttribute('href') === nextHref) return
  if (prev) prev.remove()
  const next = document.createElement('link')
  next.id = 'app-favicon'
  next.rel = 'icon'
  next.type = 'image/svg+xml'
  next.href = nextHref
  document.head.appendChild(next)
}

function freezeOneFrame(): void {
  const root = document.documentElement
  root.classList.add('theme-switching')
  void root.offsetWidth
  window.requestAnimationFrame(() => {
    root.classList.remove('theme-switching')
  })
}

/** 把深浅模式落到 DOM */
export function applyTheme(mode: ThemeMode | undefined): ResolvedTheme {
  const resolved = resolveTheme(mode)
  const root = document.documentElement
  const prevDark = root.dataset.theme === 'dark'
  const changed = prevDark !== (resolved === 'dark')
  if (changed) freezeOneFrame()
  if (resolved === 'dark') {
    root.dataset.theme = 'dark'
  } else {
    delete root.dataset.theme
  }
  const skin: SkinMode = root.dataset.skin === 'animal' ? 'animal' : 'classic'
  syncMeta(skin, resolved)
  try {
    localStorage.setItem('cdt_theme', resolved)
  } catch {
    /* 隐私模式下忽略 */
  }
  return resolved
}

/** 把界面风格（animal / classic）落到 DOM */
export function applySkin(mode: SkinMode | undefined): SkinMode {
  const resolved = resolveSkin(mode)
  const root = document.documentElement
  const changed = root.dataset.skin !== resolved
  if (changed) freezeOneFrame()
  root.dataset.skin = resolved
  const theme: ResolvedTheme = root.dataset.theme === 'dark' ? 'dark' : 'light'
  syncMeta(resolved, theme)
  try {
    localStorage.setItem('cdt_skin', resolved)
  } catch {
    /* 隐私模式下忽略 */
  }
  return resolved
}

/** 订阅系统深浅变化；返回取消订阅函数 */
export function watchSystemTheme(handler: (theme: ResolvedTheme) => void): () => void {
  const mq = window.matchMedia?.(MQ)
  if (!mq) return () => {}
  const listener = (event: MediaQueryListEvent) => handler(event.matches ? 'dark' : 'light')
  mq.addEventListener('change', listener)
  return () => mq.removeEventListener('change', listener)
}
