# -*- coding: utf-8 -*-
"""打包钩子：如果前端已经构建好（web/dist 存在），就把它一起塞进 wheel。

这样两种场景都成立：
  · 有 web/dist（CI / 打了个 npm run build）→ `pip install` 完直接有界面
  · 没有 web/dist（只想装引擎 / 命令行）→ wheel 仍然能构建，只是没静态页
"""
from __future__ import annotations

from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class WebDistHook(BuildHookInterface):
    PLUGIN_NAME = "custom"

    def initialize(self, version: str, build_data: dict) -> None:
        if self.target_name != "wheel":
            return
        dist = Path(self.root) / "web" / "dist"
        index = dist / "index.html"
        if index.is_file():
            build_data.setdefault("force_include", {})[str(dist)] = "inferhub_pricer/web_dist"
            self.app.display_info(f"包含前端产物: {dist} -> inferhub_pricer/web_dist")
        else:
            self.app.display_warning(
                "未找到 web/dist：本次 wheel 不含前端界面。"
                "需要界面请先在 web/ 下执行 npm ci && npm run build"
            )
