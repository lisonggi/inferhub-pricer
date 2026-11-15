# deploy/local/ —— 本机（Windows）那几样不在仓库里的东西

重装系统后，这些要**拷回本机**才有用。不属于项目代码，只是备份。

| 文件 | 拷到哪里 | 作用 |
|---|---|---|
| `cmdwrap.ps1` | `C:\Users\<你>\.config\opencode\bin\cmdwrap.ps1` | 本机铁律「所有命令一律走 cmdwrap」用的包装器。**不装它，长命令会把 AI 会话卡死**（输出完但管道不 EOF） |
| `cmdwrap-profile.ps1` | 同上（可选） | PowerShell profile 里的便捷函数（装不装都能用） |

## 重装后怎么恢复

```powershell
mkdir "$HOME\.config\opencode\bin" -Force
copy deploy\local\cmdwrap.ps1 "$HOME\.config\opencode\bin\"
# 然后在 ~/.config/opencode/AGENTS.md（全局规则）里加回这一段：
#   所有使用 bash 工具执行的命令一律经 cmdwrap 执行：
#   & powershell.exe -NoProfile -ExecutionPolicy Bypass -File "<上面那个路径>" -Action submit -Command "<命令>"
```

验证：

```powershell
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$HOME\.config\opencode\bin\cmdwrap.ps1" -Action submit -Command "echo ok"
# 应该打印 ok，并给出一行 [cmdwrap] job=... finished exit=0
```

## 为什么放在仓库里

这不是项目代码，但它是**这个项目在本机反复用到的操作前提**（每次改价、部署、验收都靠它）。
放在这里是为了重装后不用凭记忆重写一遍；它只依赖 PowerShell 5+，没有任何外部依赖。
