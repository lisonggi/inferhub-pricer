function global:cmdwrap {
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
    $ps1 = Join-Path $PSScriptRoot 'cmdwrap.ps1'
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $ps1 -Action $Action @args
}
