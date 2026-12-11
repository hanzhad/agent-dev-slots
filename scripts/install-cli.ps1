<#
.SYNOPSIS
  Installs the `dev-container` command on Windows without WSL.

.DESCRIPTION
  Writes a dev-container.cmd shim into -Dir that runs scripts/dev-container-global
  via Git-for-Windows sh.exe, targeting the engine over unified SSH
  (DEV_CONTAINER_SSH_TARGET, default dev-engine) for all verbs including
  client-local sync-project, put, get, and expose.

  It is safe to run again, needs no administrator rights, and does not change PATH or any
  profile: when -Dir is not on PATH it prints the line that adds it.

.PARAMETER Dir
  Where dev-container.cmd goes. Default: $env:USERPROFILE\bin.

.PARAMETER SshTarget
  Optional SSH target host alias for DEV_CONTAINER_SSH_TARGET (default: dev-engine).

.PARAMETER Uninstall
  Remove dev-container.cmd (only if this script wrote it).
#>
[CmdletBinding()]
param(
    [string]$Dir = (Join-Path $env:USERPROFILE 'bin'),
    [string]$SshTarget = '',
    [switch]$Uninstall
)

$ErrorActionPreference = 'Stop'
$marker = 'rem written by scripts/install-cli.ps1'
$shim = Join-Path $Dir 'dev-container.cmd'

if ($Uninstall) {
    if (Test-Path -LiteralPath $shim) {
        if ((Get-Content -LiteralPath $shim -Raw) -notlike "*$marker*") {
            throw "$shim was not written by this script, so it was left alone."
        }
        Remove-Item -LiteralPath $shim
        Write-Output "removed $shim"
    }
    return
}

function Find-ShExe {
    $cmd = Get-Command sh.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $candidates = @(
        (Join-Path $env:ProgramFiles 'Git\bin\sh.exe'),
        (Join-Path ${env:ProgramFiles(x86)} 'Git\bin\sh.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Git\bin\sh.exe')
    )
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate)) {
            return $candidate
        }
    }
    throw 'Git-for-Windows sh.exe was not found. Install Git for Windows and ensure sh.exe is available.'
}

$shExe = Find-ShExe
$repoClone = Split-Path -Parent $PSScriptRoot
$globalScript = Join-Path $repoClone 'scripts\dev-container-global'
if (-not (Test-Path -LiteralPath $globalScript)) {
    throw "Cannot find $globalScript. Run this script from an agent-dev-slots checkout."
}
$posixScript = $globalScript -replace '\\', '/'
$targetLine = if ($SshTarget) {
    "set `"DEV_CONTAINER_SSH_TARGET=$SshTarget`""
} else {
    'if not defined DEV_CONTAINER_SSH_TARGET set "DEV_CONTAINER_SSH_TARGET=dev-engine"'
}

$lines = @(
    '@echo off',
    $marker,
    'set "DEV_CONTAINER_WINDOWS_CWD=%CD%"',
    $targetLine,
    "`"$shExe`" `"$posixScript`" %*",
    'exit /b %ERRORLEVEL%'
)
$text = ($lines -join "`r`n") + "`r`n"

New-Item -ItemType Directory -Force -Path $Dir | Out-Null
if (Test-Path -LiteralPath $shim) {
    $current = Get-Content -LiteralPath $shim -Raw
    if ($current -eq $text) {
        Write-Output "already installed: $shim"
    } elseif ($current -like "*$marker*") {
        [System.IO.File]::WriteAllText($shim, $text, [System.Text.Encoding]::ASCII)
        Write-Output "updated $shim"
    } else {
        throw "$shim exists and was not written by this script. Look at it, remove it if it is an old launcher, or pass another -Dir. Nothing was changed."
    }
} else {
    [System.IO.File]::WriteAllText($shim, $text, [System.Text.Encoding]::ASCII)
    Write-Output "installed $shim"
}

$onPath = @($env:Path -split ';' | Where-Object { $_.TrimEnd('\') -ieq $Dir.TrimEnd('\') }).Count -gt 0
if (-not $onPath) {
    Write-Output "$Dir is not on your PATH. To add it for your user, run this, then open a new terminal:"
    Write-Output "    [Environment]::SetEnvironmentVariable('Path', '$Dir;' + [Environment]::GetEnvironmentVariable('Path', 'User'), 'User')"
}
Write-Output 'Check it with: dev-container doctor'
