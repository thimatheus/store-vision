# Inicia o store-vision quando o usuário do caixa entrar no Windows.
# Rodar como Administrador, logado no usuário do caixa.
#Requires -RunAsAdministrator
$ErrorActionPreference = "Stop"
$raiz = Split-Path $PSScriptRoot -Parent
$python = Join-Path $raiz ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $python)) { Write-Host "Rode antes scripts\instalar.ps1"; exit 1 }

$usuario = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$acao = New-ScheduledTaskAction -Execute $python -Argument "`"$raiz\scripts\supervisor.py`"" -WorkingDirectory $raiz
$gatilho = New-ScheduledTaskTrigger -AtLogOn -User $usuario
$opcoes = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew
$conta = New-ScheduledTaskPrincipal -UserId $usuario -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName "store-vision" -Action $acao -Trigger $gatilho -Settings $opcoes `
    -Principal $conta -Force | Out-Null

# Libera o painel somente para a rede local (perfil Particular/Domínio).
if (-not (Get-NetFirewallRule -DisplayName "store-vision painel" -ErrorAction SilentlyContinue)) {
    New-NetFirewallRule -DisplayName "store-vision painel" -Direction Inbound -Action Allow `
        -Protocol TCP -LocalPort 8080 -Profile Private,Domain -RemoteAddress LocalSubnet | Out-Null
}
Start-ScheduledTask -TaskName "store-vision"
Write-Host "Pronto. O store-vision está rodando e iniciará junto com o Windows ($usuario)."
