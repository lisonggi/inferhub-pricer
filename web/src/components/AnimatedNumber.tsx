/**
 * 数字变化时**从旧值平滑滚到新值**（700ms，先快后慢）。
 *
 * 为什么不用 CSS transition：文本内容没法 transition —— 要么整段闪一下，要么自己插值。
 * 余额每 6 秒变一次、收入速率每 6 秒重算一次，直接换字会像"跳变"；滚一下才看得出
 * "钱在进账"。
 *
 * 细节：
 *  · 第一次渲染就直接显示（不从 0 滚上来，那会误导成"刚赚了一整笔"）；
 *  · 动画进行中又来新值 -> 从**当前显示值**接着滚，不会倒回去；
 *  · 系统开了「减少动效」（prefers-reduced-motion）就立刻到位。
 */
import { useEffect, useRef, useState } from "react"

const DURATION = 700

export function AnimatedNumber({
  value,
  format,
  className,
  title,
}: {
  value: number | null | undefined
  /** 只负责把一个数变成字符串（`fmtUsd` / `fmtRate` 之类） */
  format: (n: number) => string
  className?: string
  title?: string
}) {
  const target = typeof value === "number" && Number.isFinite(value) ? value : null
  const [shown, setShown] = useState<number | null>(target)
  const shownRef = useRef<number | null>(target)
  const rafRef = useRef(0)

  useEffect(() => {
    if (target === null) {
      shownRef.current = null
      setShown(null)
      return
    }
    const from = shownRef.current
    if (from === null || from === target) {
      shownRef.current = target
      setShown(target)
      return
    }
    const reduced = typeof window !== "undefined"
      && !!window.matchMedia?.("(prefers-reduced-motion: reduce)").matches
    const start = performance.now()
    const step = (now: number) => {
      const k = reduced ? 1 : Math.min(1, (now - start) / DURATION)
      const eased = 1 - Math.pow(1 - k, 3)        // easeOutCubic
      const v = from + (target - from) * eased
      shownRef.current = k < 1 ? v : target
      setShown(shownRef.current)
      if (k < 1) rafRef.current = requestAnimationFrame(step)
    }
    cancelAnimationFrame(rafRef.current)
    rafRef.current = requestAnimationFrame(step)
    return () => cancelAnimationFrame(rafRef.current)
  }, [target])

  return (
    <span className={className} title={title}>
      {shown === null ? "—" : format(shown)}
    </span>
  )
}
