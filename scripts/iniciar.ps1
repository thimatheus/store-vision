# Sobe em segundo plano (usa a tarefa agendada, se existir).
$raiz = Split-Path $PSScriptRoot -Parent
if (Get-ScheduledTask -TaskName "store-vision" -ErrorAction SilentlyContinue) {
    Start-ScheduledTask -TaskName "store-vision"
} else {
    Start-Process -FilePath (Join-Path $raiz ".venv\Scripts\pythonw.exe") `
        -ArgumentList "`"$raiz\scripts\supervisor.py`"" -WorkingDirectory $raiz
}
Write-Host "Iniciado. Painel: http://127.0.0.1:8080"
