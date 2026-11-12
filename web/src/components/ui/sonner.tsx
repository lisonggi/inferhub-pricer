import { Toaster as Sonner } from "sonner"

import { resolveTheme, type Theme } from "@/lib/theme"

type ToasterProps = React.ComponentProps<typeof Sonner>

/** toast 跟随当前主题（白天/黑夜），不要写死成 dark */
export function Toaster({ theme = "system", ...props }: ToasterProps & { theme?: Theme }) {
  return (
    <Sonner
      theme={resolveTheme(theme)}
      position="bottom-right"
      richColors
      closeButton
      toastOptions={{
        classNames: {
          toast: "group border-border bg-card text-card-foreground shadow-lg",
          description: "text-muted-foreground",
          actionButton: "bg-primary text-primary-foreground",
          cancelButton: "bg-muted text-muted-foreground",
        },
      }}
      {...props}
    />
  )
}
