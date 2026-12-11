# Tunnelni yoqadi, ochiq https manzilni topib .env dagi SITE_URL ga o'zi yozadi.
# Ishlatish: .\tunnel.ps1   (oynani yopmang!)
$log = Join-Path $env:TEMP "cf_tunnel.log"
Remove-Item $log -ErrorAction SilentlyContinue
Start-Process cloudflared -ArgumentList "tunnel --url http://localhost:8000" -RedirectStandardError $log -NoNewWindow

$url = $null
for ($i = 0; $i -lt 40 -and -not $url; $i++) {
    Start-Sleep -Seconds 1
    if (Test-Path $log) {
        $m = Select-String -Path $log -Pattern 'https://[a-z0-9-]+\.trycloudflare\.com' | Select-Object -First 1
        if ($m) { $url = $m.Matches[0].Value }
    }
}
if (-not $url) { Write-Host "Manzil topilmadi. Internetni tekshirib qayta urinib ko'ring." -ForegroundColor Red; exit }

$envPath = Join-Path $PSScriptRoot ".env"
if (-not (Test-Path $envPath)) { Copy-Item (Join-Path $PSScriptRoot ".env.example") $envPath }
$lines = Get-Content $envPath
if ($lines -match '^SITE_URL=') { $lines = $lines -replace '^SITE_URL=.*', "SITE_URL=$url" } else { $lines += "SITE_URL=$url" }
Set-Content $envPath $lines

Write-Host ""
Write-Host "Sayt manzili: $url" -ForegroundColor Green
Write-Host ".env ga yozildi. Endi botni (qayta) ishga tushiring: python manage.py runbot"
Write-Host "Bu oyna ochiq tursin. To'xtatish: Ctrl+C"
Wait-Process -Name cloudflared
