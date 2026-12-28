# Pede para o sistema encerrar (grava o que estiver em aberto).
$raiz = Split-Path $PSScriptRoot -Parent
New-Item -ItemType Directory -Force (Join-Path $raiz "data") | Out-Null
New-Item -ItemType File -Force (Join-Path $raiz "data\stop.flag") | Out-Null
Write-Host "Parada solicitada; encerra em poucos segundos."
