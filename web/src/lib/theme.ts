/**
 * 主题：light / dark / system
 * - 用 localStorage 记住选择
 * - 首屏由 index.html 里的内联脚本抢先设置，避免闪白
 * - system 模式跟随操作系统
 */
export type Theme = "light" | "dark" | "system"

const KEY = "ih_theme"

export function getTheme(): Theme {
  const v = localStorage.getItem(KEY)
  return v === "light" || v === "dark" || v === "system" ? v : "system"
}

export function resolveTheme(t: Theme): "light" | "dark" {
  if (t === "system") {
    return window.matchMedia?.("(prefers-color-scheme: light)").matches ? "light" : "dark"
  }
  return t
}

export function applyTheme(t: Theme) {
  const resolved = resolveTheme(t)
  document.documentElement.classList.toggle("dark", resolved === "dark")
  document.documentElement.style.colorScheme = resolved
  localStorage.setItem(KEY, t)
}

export function watchSystemTheme(onChange: () => void) {
  const mq = window.matchMedia?.("(prefers-color-scheme: light)")
  if (!mq) return () => {}
  const handler = () => {
    if (getTheme() === "system") onChange()
  }
  mq.addEventListener("change", handler)
  return () => mq.removeEventListener("change", handler)
}
