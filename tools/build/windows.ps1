param(
    [string]$RepositoryRoot = (Split-Path (Split-Path $PSScriptRoot -Parent) -Parent),
    [string]$Python = 'C:\FsyncBuild\Python\python.exe',
    [string]$EnvironmentDir = '',
    [string]$IndexUrl = 'https://pypi.tuna.tsinghua.edu.cn/simple',
    [string]$BuildRunId = ''
)
$ErrorActionPreference = 'Stop'
if ([IntPtr]::Size -ne 8) { throw 'Windows build requires x64' }
if (-not $EnvironmentDir) { $EnvironmentDir = Join-Path $RepositoryRoot '.venv-windows' }
$env:PYTHONPATH = "$RepositoryRoot\src;$RepositoryRoot"
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Set-Location $RepositoryRoot
if (-not $BuildRunId) {
    if (Test-Path "$RepositoryRoot\build-job-id.txt") {
        $BuildRunId = (Get-Content "$RepositoryRoot\build-job-id.txt" -Raw).Trim()
    } else { $BuildRunId = [Guid]::NewGuid().ToString('N') }
}
$BuildTimer = [System.Diagnostics.Stopwatch]::StartNew()
$BuildStatus = 1
$StageRecords = [System.Collections.Generic.List[object]]::new()
$TestModulesStarted = $false
$IsVmJob = Test-Path (Join-Path $RepositoryRoot 'build-job-id.txt')
$PackageOutput = Join-Path $RepositoryRoot 'build\windows\package'
$env:FSYNC_BUILD_RUN_ID = $BuildRunId
$TestModuleReport = Join-Path $RepositoryRoot 'build\windows\test-modules.json'
try {
if (Test-Path 'C:\FsyncBuild\config.json') {
    $EnvironmentDir = 'C:\FsyncBuild\venv-ego-checker'
}
function Invoke-Native([string]$Program, [string[]]$Arguments, [string]$Category = 'build') {
    $Timer = [System.Diagnostics.Stopwatch]::StartNew()
    $Status = 1
    try {
        & $Program @Arguments
        $Status = $LASTEXITCODE
        if ($Status -ne 0) { throw "$Program exited with $Status" }
    } finally {
        $Timer.Stop()
        $StageRecords.Add([ordered]@{name = ($Arguments -join ' '); category = $Category;
                                    seconds = $Timer.Elapsed.TotalSeconds; exit_code = $Status})
    }
}
if (-not (Test-Path $Python)) { throw "Windows Python not found: $Python" }
Remove-Item Env:TOOLBOX_BUILD_IDENTITY -ErrorAction SilentlyContinue
$env:TOOLBOX_BUILD_IDENTITY = (& $Python -B tools/build/identity.py | Out-String).Trim()
if ($LASTEXITCODE -ne 0) { throw 'Cannot capture build identity' }
Invoke-Native $Python @('-B', 'tools/build/metrics.py', 'clean-delivery')
if (-not (Test-Path "$EnvironmentDir\Scripts\python.exe")) {
    Invoke-Native $Python @('-m', 'venv', $EnvironmentDir)
}
$Python = "$EnvironmentDir\Scripts\python.exe"
Invoke-Native $Python @('-m', 'pip', 'install', '--index-url', $IndexUrl, '-r', 'requirements/windows.txt')
Invoke-Native $Python @('-m', 'pip', 'check')
$env:PYTHONPATH = "$RepositoryRoot\src;$RepositoryRoot"
New-Item -ItemType Directory -Force -Path 'build\windows' | Out-Null
'{}' | Set-Content -Encoding UTF8 $TestModuleReport
$TestModulesStarted = $true
Invoke-Native $Python @('-B', 'tools/build/metrics.py', 'tests', '--jobs', '1', '--report', $TestModuleReport) 'test'
Invoke-Native $Python @('tests\smoke\smoke_gui.py') 'test'
Invoke-Native $Python @('-B', 'setup.py', '--prepare-resources') 'setup'
if (-not (Test-Path 'ffmpeg.exe')) { throw 'ffmpeg.exe must be supplied by the VM build host.' }
# BLE 配网依赖与 VC++ 运行库随包携带：目标电脑未安装 EGOViewer 也要能扫描。
$BleLibraries = @('EgoLowBle.dll', 'msvcp140.dll', 'vcruntime140.dll', 'vcruntime140_1.dll')
$BleArguments = @()
foreach ($Library in $BleLibraries) {
    $LibraryPath = Join-Path $RepositoryRoot "lib\$Library"
    if (-not (Test-Path -LiteralPath $LibraryPath)) { throw "Required bundled library is missing: $LibraryPath" }
    $BleArguments += @('--add-data', "${LibraryPath}:lib")
}
if (Test-Path $PackageOutput) { Remove-Item -Recurse -Force $PackageOutput }
New-Item -ItemType Directory -Force -Path $PackageOutput | Out-Null
$BuildArguments = @('-m', 'PyInstaller', '--noconfirm', '--clean', '--onefile', '--windowed',
    '--name', 'EGOChecker', '--paths', "$RepositoryRoot\src", '--distpath', $PackageOutput,
    '--workpath', 'build\windows\work', '--specpath', 'build\windows',
    '--icon', "$RepositoryRoot\src\ego_checker\resources\app_icon.ico",
    '--add-data', "$RepositoryRoot\src\ego_checker\resources\version.toml:ego_checker/resources",
    '--add-data', "$RepositoryRoot\src\ego_checker\resources\app_icon.png:ego_checker/resources") +
    $BleArguments +
    @('--add-binary', "$RepositoryRoot\ffmpeg.exe:.",
    '--exclude-module', 'pandas', '--hidden-import', 'mcap.reader',
    '--hidden-import', 'mcap.writer', '--hidden-import', 'lz4.frame',
    '--hidden-import', 'zstandard', 'main.py')
Invoke-Native $Python $BuildArguments 'package'
$Executable = Join-Path $PackageOutput 'EGOChecker.exe'
Invoke-Native $Python @('tests\smoke\smoke_windows_exe.py', $Executable) 'test'
# 在构建机（未安装 EGOViewer）上确认 onefile 内的 DLL 能定位并加载。
$BleCheckFile = Join-Path $PackageOutput 'ble-dll-check.json'
$BleCheckProcess = Start-Process -FilePath $Executable -ArgumentList @('--ble-dll-check', "`"$BleCheckFile`"") -PassThru -WindowStyle Hidden
$null = $BleCheckProcess.Handle
if (-not $BleCheckProcess.WaitForExit(60000)) {
    & "$env:SystemRoot\System32\taskkill.exe" /PID $BleCheckProcess.Id /T /F | Out-Null
    throw 'Bundled BLE DLL check timed out'
}
$BleCheckProcess.WaitForExit()
$BleCheckOutput = if (Test-Path -LiteralPath $BleCheckFile) { Get-Content -LiteralPath $BleCheckFile -Raw } else { '' }
if ($BleCheckProcess.ExitCode -ne 0 -or -not $BleCheckOutput) {
    throw "Bundled BLE DLL check failed (exit $($BleCheckProcess.ExitCode)): $BleCheckOutput"
}
$BleCheckResult = $BleCheckOutput | ConvertFrom-Json
if (-not $BleCheckResult.loaded -or -not $BleCheckResult.found) {
    throw "Bundled BLE DLL did not load: $BleCheckOutput"
}
Remove-Item -LiteralPath $BleCheckFile -Force
$env:QT_QPA_PLATFORM = 'offscreen'
$PackagedGuiTimer = [System.Diagnostics.Stopwatch]::StartNew()
$PackagedGuiStatus = 1
$GuiProcess = Start-Process -FilePath $Executable -PassThru -WindowStyle Hidden
try {
    Start-Sleep -Seconds 8
    if ($GuiProcess.HasExited) { throw "Packaged GUI exited early: $($GuiProcess.ExitCode)" }
    $PackagedGuiStatus = 0
} finally {
    if (-not $GuiProcess.HasExited) {
        & "$env:SystemRoot\System32\taskkill.exe" /PID $GuiProcess.Id /T /F | Out-Null
    }
    Remove-Item Env:QT_QPA_PLATFORM -ErrorAction SilentlyContinue
    $StageRecords.Add([ordered]@{name = 'packaged GUI offscreen'; category = 'test';
                                seconds = $PackagedGuiTimer.Elapsed.TotalSeconds; exit_code = $PackagedGuiStatus})
}
Invoke-Native '.\ffmpeg.exe' @('-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i',
    'color=c=black:s=64x64:d=0.1', '-frames:v', '1', '-update', '1', '-y', 'build\windows\ffmpeg-smoke.png') 'test'
Invoke-Native $Python @('-c', 'from ego_checker.media.video import ffmpeg_available; assert ffmpeg_available()') 'test'
$PythonW = Join-Path (Split-Path $Python) 'pythonw.exe'
$FfmpegTimer = [System.Diagnostics.Stopwatch]::StartNew()
try {
$FfmpegSmoke = Start-Process -FilePath $PythonW -ArgumentList 'tests\smoke\smoke_windows_ffmpeg.py' -PassThru
$null = $FfmpegSmoke.Handle
if (-not $FfmpegSmoke.WaitForExit(90000)) {
    & "$env:SystemRoot\System32\taskkill.exe" /PID $FfmpegSmoke.Id /T /F | Out-Null
    throw 'Windowed Python ffmpeg smoke test timed out'
}
$FfmpegSmoke.WaitForExit()
if ($FfmpegSmoke.ExitCode -ne 0) { throw "Windowed ffmpeg test failed: $(Get-Content 'build\windows\ffmpeg-windowed.json' -Raw)" }
} finally {
    $StageRecords.Add([ordered]@{name = 'ffmpeg under pythonw'; category = 'test';
                                seconds = $FfmpegTimer.Elapsed.TotalSeconds})
}
Write-Output (Get-Content 'build\windows\ffmpeg-windowed.json' -Raw)
Invoke-Native $Python @('-m', 'pip', 'freeze')
$Version = Get-Content config/version.toml -Raw
$Manifest = [ordered]@{
    os = [Environment]::OSVersion.VersionString
    architecture = 'x64'
    python = (& $Python --version | Out-String).Trim()
    application_version = $Version.Trim()
    release = ($env:TOOLBOX_BUILD_IDENTITY | ConvertFrom-Json)
    subsystem = 'Windows GUI (no console)'
    sha256 = (Get-FileHash $Executable -Algorithm SHA256).Hash.ToLower()
    validation = @('unittest', 'source GUI offscreen', 'PE GUI subsystem', 'packaged CLI',
        'packaged GUI offscreen', 'bundled BLE DLL load', 'ffmpeg PNG',
        'ffmpeg under console-free pythonw')
}
$Manifest | ConvertTo-Json -Depth 4 | Set-Content -Encoding UTF8 (Join-Path $PackageOutput 'build-manifest.json')
Copy-Item FFmpeg-LICENSE.txt (Join-Path $PackageOutput 'FFmpeg-LICENSE.txt')
Invoke-Native $Python @('-B', 'tools/build/identity.py', 'verify') 'setup'
if (-not $IsVmJob) {
    Invoke-Native $Python @('-B', 'tools/build/metrics.py', 'publish-delivery', 'windows', $PackageOutput) 'publish'
}
Write-Output "Build and validation completed: $Executable"
$BuildStatus = 0
} finally {
    $BuildTimer.Stop()
    $Modules = $null
    if ($TestModulesStarted -and (Test-Path $TestModuleReport)) {
        $Modules = Get-Content $TestModuleReport -Raw -Encoding UTF8 | ConvertFrom-Json
    }
    $TestStages = @($StageRecords | Where-Object { $_.category -eq 'test' })
    $TestSeconds = $null
    if ($TestStages.Count -gt 0) {
        $TestSeconds = ($TestStages | ForEach-Object { [double]$_.seconds } |
            Measure-Object -Sum).Sum
    }
    $Timing = [ordered]@{platform = 'windows'; run_id = $BuildRunId; exit_code = $BuildStatus;
        total_seconds = $BuildTimer.Elapsed.TotalSeconds; test_seconds = $TestSeconds;
        test_modules = $Modules; stages = @($StageRecords.ToArray())}
    New-Item -ItemType Directory -Force -Path 'build\windows' | Out-Null
    $Timing | ConvertTo-Json -Depth 8 | Set-Content -Encoding UTF8 'build\windows\build-timings.json'
    if ($BuildStatus -eq 0) {
        Copy-Item 'build\windows\build-timings.json' (Join-Path $PackageOutput 'build-timings.json') -Force
    }
    $TestText = if ($null -eq $TestSeconds) { '未取得/未验证' } else { '{0:F3} 秒' -f $TestSeconds }
    Write-Output ('[构建时长] Windows: 总耗时={0:F3} 秒；测试耗时={1}；退出码={2}' -f
        $BuildTimer.Elapsed.TotalSeconds, $TestText, $BuildStatus)
}

if ($BuildStatus -eq 0) {
    if ($IsVmJob) {
        # The worker transports a flat payload; the host validates and publishes
        # EGOChecker and EGOChecker.zip into the actual delivery tree.
        New-Item -ItemType Directory -Force -Path 'dist\windows' | Out-Null
        Copy-Item "$PackageOutput\*" 'dist\windows' -Force
    }
}
