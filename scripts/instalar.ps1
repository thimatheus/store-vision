# Instala o store-vision no Windows. Requer Python 3.11, 3.12 ou 3.13 (64 bits).
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

$versao = $null
foreach ($v in "3.13", "3.12", "3.11") {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        cmd /c "py -$v -c ""pass"" >nul 2>&1"
        if ($LASTEXITCODE -eq 0) { $versao = $v; break }
    }
}
if (-not $versao) {
    Write-Host "Instale o Python 3.13 (64 bits) de https://www.python.org/downloads/windows/ e rode de novo."
    exit 1
}

function Conferir { if ($LASTEXITCODE -ne 0) { Write-Host "A instalação falhou (veja acima)."; exit 1 } }

if (-not (Test-Path .venv)) { py -$versao -m venv .venv; Conferir }
.\.venv\Scripts\python.exe -m pip install --upgrade pip; Conferir
.\.venv\Scripts\python.exe -m pip install -r requirements.txt; Conferir

if (-not (Test-Path config\config.yaml)) {
    Copy-Item config\config.example.yaml config\config.yaml
    Write-Host "Criado config\config.yaml - edite com os IPs e senhas das câmeras."
}
Write-Host "Instalação concluída."
