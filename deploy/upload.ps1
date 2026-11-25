# Загрузка проекта с Windows на сервер. Запуск из папки проекта:
#   powershell -ExecutionPolicy Bypass -File deploy\upload.ps1 -Server root@1.2.3.4
#   добавьте -Update, если сервер уже настроен и нужно только обновить код
param(
    [Parameter(Mandatory = $true)][string]$Server,
    [switch]$Update
)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

# Все модули .py из корня проекта (раньше список был ручным, и новые модули на сервер не попадали)
$files = @(Get-ChildItem -Path . -Filter *.py -File | ForEach-Object { $_.Name })
$files += @("requirements.txt", "README.md", "DEPLOY.md", "tests", "deploy")
if (-not $Update) {
    # При первой установке везём также настройки, базу и сессию Telegram
    foreach ($f in @(".env", "refit.db", "refit_session.session")) {
        if (Test-Path $f) { $files += $f }
    }
}

Write-Host "==> Упаковываю проект"
if (Test-Path refit_deploy.tgz) { Remove-Item refit_deploy.tgz }
tar -czf refit_deploy.tgz --exclude=__pycache__ @files

Write-Host "==> Отправляю на $Server"
scp refit_deploy.tgz "${Server}:/tmp/refit_deploy.tgz"

$script = if ($Update) { "update_server.sh" } else { "setup_server.sh" }
Write-Host "==> Запускаю $script на сервере"
ssh -t $Server "rm -rf /tmp/refit && mkdir -p /tmp/refit && tar -xzf /tmp/refit_deploy.tgz -C /tmp/refit && bash /tmp/refit/deploy/$script"

Remove-Item refit_deploy.tgz
Write-Host "==> Готово"
