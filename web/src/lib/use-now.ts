import { useEffect, useState } from "react"

/**
 * 每秒走一次的时钟（毫秒）。
 *
 * 倒计时、以及"这件事多久以前"都要用它：不要在 render 里直接读 Date.now()，
 * 那样数据变了界面也不会跟着动。
 */
export function useNow(intervalMs = 1000): number {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), intervalMs)
    return () => clearInterval(timer)
  }, [intervalMs])
  return now
}
