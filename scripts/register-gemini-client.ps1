<#
.SYNOPSIS
Registers an OAuth 2.0 client for Gemini Enterprise via POST /register.
Uses token_endpoint_auth_method="client_secret_post" (required by mcp SDK 2.x).
#>
[CmdletBinding()]
param(
    [string]$PublicUrl = "https://win-mcp.pawatax.co.ke",
    [string]$ClientName = "Gemini Enterprise Windows PC"
)

$ErrorActionPreference = "Stop"
$base = $PublicUrl.TrimEnd("/")

Write-Host "==> Checking $base/health..." -ForegroundColor Cyan
$health = Invoke-RestMethod -Method Get -Uri "$base/health"
Write-Host "    Health: $($health | ConvertTo-Json -Compress)" -ForegroundColor Green

Write-Host "==> Registering Gemini Enterprise OAuth client at $base/register..." -ForegroundColor Cyan
$payload = @{
    client_name                = $ClientName
    redirect_uris              = @("https://vertexaisearch.cloud.google.com/oauth-redirect")
    grant_types                = @("authorization_code", "refresh_token")
    response_types             = @("code")
    token_endpoint_auth_method = "client_secret_post"
} | ConvertTo-Json

$result = Invoke-RestMethod `
    -Method Post `
    -Uri "$base/register" `
    -ContentType "application/json" `
    -Body $payload

Write-Host ""
Write-Host "OAuth client registered! Paste these into Gemini Admin Console -> Add MCP server:" -ForegroundColor Green
Write-Host "  Endpoint URL:                   $base/mcp"
Write-Host "  Client ID:                      $($result.client_id)"
Write-Host "  Client secret:                  $($result.client_secret)"
Write-Host "  Use HTTP basic authentication:  OFF (unchecked)" -ForegroundColor Yellow
Write-Host "  Approval page passphrase:       OAUTH_OWNER_PASSWORD from your .env file" -ForegroundColor Yellow
