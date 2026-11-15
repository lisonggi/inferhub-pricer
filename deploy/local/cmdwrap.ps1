param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet('submit', 'status', 'fetch', 'cancel', 'list')]
    [string]$Action,
    [string]$Id,
    [string]$Command,
    [int]$Wait = 3,
    [string]$Dir = '',
    [string]$Name = ''
)

$ErrorActionPreference = 'Stop'
$base = Join-Path $env:TEMP 'cmdwrap'
if (-not (Test-Path $base)) { New-Item -ItemType Directory -Path $base | Out-Null }

Add-Type @"
using System;
using System.Runtime.InteropServices;
public static class Win32Handle {
    [DllImport("kernel32.dll", SetLastError=true)]
    public static extern IntPtr GetStdHandle(int nStdHandle);
    [DllImport("kernel32.dll", SetLastError=true)]
    public static extern bool SetHandleInformation(IntPtr hObject, uint dwMask, uint dwFlags);
}
"@
# 清除当前进程 stdin/stdout/stderr 句柄的「可继承」标志（HANDLE_FLAG_INHERIT=1 -> 0）。
# 否则 Start-Process 后台 runner 会继承工具的 stdout 管道写端，工具等 EOF 等到死（本机卡死根因）。
foreach ($std in @(-10, -11, -12)) {
    try {
        $h = [Win32Handle]::GetStdHandle($std)
        $invalid = [IntPtr](-1)
        if ($h -ne [IntPtr]::Zero -and $h -ne $invalid) {
            [Win32Handle]::SetHandleInformation($h, 1, 0) | Out-Null
        }
    } catch {}
}

function New-JobId {
    return '{0}-{1}' -f (Get-Date -Format 'yyyyMMddHHmmss'), ([System.IO.Path]::GetRandomFileName() -replace '\.', '')
}

function Read-State($jobDir) {
    $f = Join-Path $jobDir 'state.json'
    if (-not (Test-Path $f)) { return $null }
    try { return Get-Content -Raw $f | ConvertFrom-Json } catch { return $null }
}

function Get-ExitCode($jobDir) {
    $f = Join-Path $jobDir 'exitcode.txt'
    if (-not (Test-Path $f)) { return $null }
    $txt = [System.IO.File]::ReadAllText($f).Trim()
    $code = 0
    if ([int]::TryParse($txt, [ref]$code)) { return $code }
    return -1
}

function Is-Alive($procId) {
    return [bool](Get-Process -Id $procId -ErrorAction SilentlyContinue)
}

function Get-Elapsed($state) {
    try {
        $t = [datetime]::Parse($state.start)
        return [math]::Round(((Get-Date) - $t).TotalSeconds, 0)
    } catch { return -1 }
}

function Get-OutputText($jobDir) {
    $o = Join-Path $jobDir 'stdout.txt'
    $e = Join-Path $jobDir 'stderr.txt'
    $enc = New-Object System.Text.UTF8Encoding($false)
    if (Test-Path $o) { $out += [System.IO.File]::ReadAllText($o, $enc) }
    if (Test-Path $e) {
        $err = [System.IO.File]::ReadAllText($e, $enc)
        if ($err.Trim() -ne '') { if ($out -ne '') { $out += "`n" }; $out += "[stderr]`n" + $err }
    }
    return $out
}

function Remove-Job($jobDir) {
    if (Test-Path $jobDir) { Remove-Item -LiteralPath $jobDir -Recurse -Force }
}

function Kill-Tree($procId) {
    & taskkill.exe /PID $procId /T /F 2>$null | Out-Null
}

switch ($Action) {
    'submit' {
        if ([string]::IsNullOrWhiteSpace($Command)) { Write-Error 'submit requires -Command'; exit 2 }
        $jobId = New-JobId
        $jobDir = Join-Path $base $jobId
        New-Item -ItemType Directory -Path $jobDir | Out-Null
        $workDir = if ($Dir -ne '') { $Dir } else { (Get-Location).Path }

        $raw = $Command -replace "`r`n", "`n"
        $b64 = [Convert]::ToBase64String([System.Text.Encoding]::UTF8.GetBytes($raw))
        $runner = @"
`$ErrorActionPreference = 'Continue'
`$OutputEncoding = [System.Text.Encoding]::UTF8
try {
    `$cmdFile = Join-Path `$PSScriptRoot 'command.ps1'
    [System.IO.File]::WriteAllText(`$cmdFile, [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('$b64')), (New-Object System.Text.UTF8Encoding(`$false)))
    & `$cmdFile
    if (`$LASTEXITCODE -eq `$null) { `$code = 0 } else { `$code = `$LASTEXITCODE }
} catch {
    `$code = 1
    Write-Output "`$(`$_.Exception.Message)"
}
[System.IO.File]::WriteAllText('$(Join-Path $jobDir 'exitcode.txt')', "`$code", [System.Text.Encoding]::UTF8)
"@
        $runnerFile = Join-Path $jobDir 'runner.ps1'
        [System.IO.File]::WriteAllText($runnerFile, $runner, (New-Object System.Text.UTF8Encoding($false)))

        $stdoutFile = Join-Path $jobDir 'stdout.txt'
        $stderrFile = Join-Path $jobDir 'stderr.txt'
        # launcher：子进程在自身内部把输出重定向到日志文件。
        # spawn 一律不重定向（PS5.1 Start-Process 带重定向会 bInheritHandles=TRUE，把工具管道写端泄漏给子进程 → 工具等 EOF 挂死）。
        $logRunner = Join-Path $jobDir 'launcher.ps1'
        $launcher = "& '$runnerFile' *> '$stdoutFile' 2> '$stderrFile'"
        [System.IO.File]::WriteAllText($logRunner, $launcher, (New-Object System.Text.UTF8Encoding($false)))

        $p = Start-Process -FilePath 'powershell.exe' `
            -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden', '-File', "`"$logRunner`"") `
            -WorkingDirectory $workDir -WindowStyle Hidden `
            -PassThru

        $state = @{ id = $jobId; pid = $p.Id; cmd = $raw; start = (Get-Date).ToString('o'); status = 'running'; name = $Name }
        [System.IO.File]::WriteAllText((Join-Path $jobDir 'state.json'), ($state | ConvertTo-Json), (New-Object System.Text.UTF8Encoding($false)))

        $exitCode = $null
        if ($Wait -gt 0) {
            $ok = $p.WaitForExit([int]($Wait * 1000))
            if ($ok) {
                # 进程退出与 exitcode.txt 落盘之间存在微小竞态：补读数次
                $code = Get-ExitCode $jobDir
                $tries = 0
                while ($code -eq $null -and $tries -lt 20) {
                    Start-Sleep -Milliseconds 50
                    $code = Get-ExitCode $jobDir
                    $tries++
                }
                if ($code -eq $null) {
                    if (-not (Is-Alive $p.Id)) { $code = -1 }
                }
                if ($code -ne $null) { $exitCode = $code }
            }
        }

        if ($exitCode -ne $null) {
            $text = Get-OutputText $jobDir
            if ($text.Trim() -ne '') { Write-Output $text.TrimEnd() }
            Write-Output ''
            Write-Output "[cmdwrap] job=$jobId finished exit=$exitCode (within ${Wait}s)"
            Remove-Job $jobDir
        } else {
            Write-Output "[cmdwrap] job=$jobId now-background pid=$($p.Id) running=${Wait}s wait-exceeded"
            Write-Output "[cmdwrap] followup: status $jobId | fetch $jobId -Wait <sec> | cancel $jobId"
        }
    }

    'status' {
        $jobDir = Join-Path $base $Id
        if (-not (Test-Path $jobDir)) { Write-Output "[cmdwrap] job=$Id not-found (already fetched/removed?)"; exit 0 }
        $state = Read-State $jobDir
        $code = Get-ExitCode $jobDir
        $alive = $state -and (Is-Alive $state.pid)
        if ($code -ne $null) {
            Write-Output "[cmdwrap] job=$Id finished exit=$code"
        } elseif ($alive) {
            Write-Output "[cmdwrap] job=$Id running pid=$($state.pid) elapsed=$(Get-Elapsed $state)s"
        } else {
            Write-Output "[cmdwrap] job=$Id dead-no-exitcode (runner crashed, use fetch/cancel to cleanup)"
        }
    }

    'fetch' {
        $jobDir = Join-Path $base $Id
        if (-not (Test-Path $jobDir)) { Write-Output "[cmdwrap] job=$Id not-found (already fetched/removed?)"; exit 0 }
        $state = Read-State $jobDir
        if (-not $state) { Write-Output "[cmdwrap] job=$Id state-corrupt, run cancel"; exit 0 }

        # fetch 不长时间同步等待：cmdwrap 进程活着时工具会等到超时。
        # 只在 Wait 秒内做「短轮询」，Wait 默认 3、模型自估，必须 < 工具超时。
        $deadline = (Get-Date).AddSeconds($Wait)
        $code = Get-ExitCode $jobDir
        while (($code -eq $null) -and ((Get-Date) -lt $deadline)) {
            Start-Sleep -Milliseconds 300
            $code = Get-ExitCode $jobDir
        }

        if ($code -ne $null) {
            $text = Get-OutputText $jobDir
            if ($text.Trim() -ne '') { Write-Output $text.TrimEnd() }
            Write-Output ''
            Write-Output "[cmdwrap] job=$Id finished exit=$code"
            Remove-Job $jobDir
        } else {
            if (Is-Alive $state.pid) {
                Write-Output "[cmdwrap] job=$Id still-running pid=$($state.pid) elapsed=$(Get-Elapsed $state)s waited=${Wait}s"
                Write-Output "[cmdwrap] retry: fetch $Id -Wait <sec> | cancel $Id"
            } else {
                Write-Output "[cmdwrap] job=$Id dead-no-exitcode (runner crashed)"
                Remove-Job $jobDir
            }
        }
    }

    'cancel' {
        $jobDir = Join-Path $base $Id
        if (-not (Test-Path $jobDir)) { Write-Output "[cmdwrap] job=$Id not-found"; exit 0 }
        $state = Read-State $jobDir
        if ($state -and (Is-Alive $state.pid)) {
            Kill-Tree $state.pid
        }
        Remove-Job $jobDir
        Write-Output "[cmdwrap] job=$Id cancelled & cleaned"
    }

    'list' {
        $jobs = Get-ChildItem $base -Directory -ErrorAction SilentlyContinue
        if (-not $jobs) { Write-Output '[cmdwrap] no active jobs'; exit 0 }
        foreach ($j in $jobs) {
            $state = Read-State $j.FullName
            if (-not $state) { continue }
            $code = Get-ExitCode $j.FullName
            $alive = Is-Alive $state.pid
            if ($code -ne $null) { $s = "finished($code)" } elseif ($alive) { $s = 'running' } else { $s = 'dead' }
            $namePart = if ($state.name) { " name=$($state.name)" } else { '' }
            Write-Output "[cmdwrap] $($state.id) $s pid=$($state.pid) $(Get-Elapsed $state)s$namePart"
        }
    }
}
