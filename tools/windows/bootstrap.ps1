$ErrorActionPreference = 'Stop'
$Seed = $PSScriptRoot
$Root = 'C:\FsyncBuild'
New-Item -ItemType Directory -Force $Root | Out-Null
Start-Transcript -Path "$Root\bootstrap.log" -Append
try {
    # Make QMP system_powerdown perform a guest shutdown, including when locked.
    foreach ($PowerSource in @('/setacvalueindex', '/setdcvalueindex')) {
        & powercfg.exe $PowerSource SCHEME_CURRENT SUB_BUTTONS PBUTTONACTION 3
        if ($LASTEXITCODE -ne 0) { throw "Cannot configure VM shutdown policy ($PowerSource)." }
    }
    & powercfg.exe /setactive SCHEME_CURRENT
    if ($LASTEXITCODE -ne 0) { throw 'Cannot activate VM shutdown policy.' }
    Write-Output 'VM ACPI power button policy configured: Shut down'
    Copy-Item "$Seed\vm_worker.ps1" "$Root\worker.ps1" -Force
    Copy-Item "$Seed\guest-config.json" "$Root\config.json" -Force
    $Installer = Join-Path $Seed 'python-installer.exe'
    if (-not (Test-Path "$Root\Python\python.exe")) {
        if ((Get-AuthenticodeSignature $Installer).Status -ne 'Valid') {
            throw 'Python installer signature is not valid.'
        }
        $InstallProcess = Start-Process -FilePath $Installer -Wait -PassThru -ArgumentList @(
            '/quiet', 'InstallAllUsers=1', 'TargetDir=C:\FsyncBuild\Python',
            'Include_test=0', 'Include_launcher=0', 'PrependPath=0', 'Include_pip=1')
        if ($InstallProcess.ExitCode -notin @(0, 3010)) { throw "Python installer failed: $($InstallProcess.ExitCode)" }
    }
    $Action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '-NoProfile -ExecutionPolicy Bypass -File C:\FsyncBuild\worker.ps1'
    $Trigger = New-ScheduledTaskTrigger -AtStartup
    $Principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    $Settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 20 -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName 'FsyncBuildWorker' -Action $Action -Trigger $Trigger -Principal $Principal -Settings $Settings -Force | Out-Null
    Start-ScheduledTask -TaskName 'FsyncBuildWorker'
} finally { Stop-Transcript }
