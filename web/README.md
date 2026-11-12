# 前端（Web 控制台）

React 19 + Vite + TypeScript + Tailwind + 手写 shadcn/ui 组件。

```bash
npm install
npm run dev      # http://127.0.0.1:5273（已把 /api 代理到 8787）
npm run build    # 产物 web/dist，由 inferhub_pricer/webapp.py 托管
```

- 主题：src/lib/theme.ts + ThemeToggle（白天 / 黑夜 / 跟随系统，首屏内联脚本防闪白）
- 参数面板：src/components/ParamsPanel.tsx，完全由后端 /api/schema 驱动
- 表格以**折扣百分比**为主视角，价格作辅助
