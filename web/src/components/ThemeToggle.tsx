import { Monitor, Moon, Sun } from "lucide-react"

import { Button } from "@/components/ui/button"
import type { Theme } from "@/lib/theme"
import { cn } from "@/lib/utils"

interface Props {
  theme: Theme
  onChange: (t: Theme) => void
}

const OPTIONS: { value: Theme; icon: typeof Sun; label: string }[] = [
  { value: "light", icon: Sun, label: "白天" },
  { value: "dark", icon: Moon, label: "黑夜" },
  { value: "system", icon: Monitor, label: "跟随系统" },
]

export function ThemeToggle({ theme, onChange }: Props) {
  return (
    <div className="flex items-center rounded-lg border bg-card/60 p-0.5" role="group" aria-label="主题">
      {OPTIONS.map(({ value, icon: Icon, label }) => (
        <Button
          key={value}
          type="button"
          variant="ghost"
          size="icon"
          aria-label={label}
          aria-pressed={theme === value}
          title={label}
          onClick={() => onChange(value)}
          className={cn(
            "h-7 w-7 rounded-md text-muted-foreground hover:text-foreground",
            theme === value && "bg-accent text-foreground shadow-sm"
          )}
        >
          <Icon className="h-3.5 w-3.5" />
        </Button>
      ))}
    </div>
  )
}
