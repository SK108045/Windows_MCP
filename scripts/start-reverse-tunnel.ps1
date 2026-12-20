<#
.SYNOPSIS
Maintains an outbound reverse SSH tunnel from this Windows PC to your VPS
so Nginx on the VPS can proxy https://win-mcp.<domain> -> 127.0.0.1:<Port>.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$RemoteHost,
    [string]$RemoteUser = "root",
    [int]$RemotePort = 5002,
    [int]$LocalPort = 5002,
    [int]$SshPort = 22,
    [string]$IdentityFile = ""
)

$ErrorActionPreference = "Stop"

$sshArgs = @(
    "-N",
    "-p", "$SshPort",
    "-o", "ExitOnForwardFailure=yes",
    "-o", "ServerAliveInterval=30",
    "-o", "ServerAliveCountMax=3",
    "-R", "127.0.0.1:${RemotePort}:127.0.0.1:${LocalPort}"
)
if ($IdentityFile) {
    $sshArgs += @("-i", $IdentityFile)
}
$sshArgs += "${RemoteUser}@${RemoteHost}"

Write-Host "Opening reverse SSH tunnel: ${RemoteHost}:${RemotePort} -> 127.0.0.1:${LocalPort}" -ForegroundColor Cyan
Write-Host "Press Ctrl+C to stop and immediately take the Windows MCP endpoint offline." -ForegroundColor Yellow

while ($true) {
    & ssh @sshArgs
    Write-Host "Tunnel disconnected (exit $LASTEXITCODE). Reconnecting in 5 seconds..." -ForegroundColor Yellow
    Start-Sleep -Seconds 5
}
