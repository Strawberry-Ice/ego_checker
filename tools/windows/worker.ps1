$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$Root = 'C:\FsyncBuild'
$Config = Get-Content "$Root\config.json" -Raw | ConvertFrom-Json
$Headers = @{ 'X-Fsync-Token' = $Config.token }
$Base = "http://10.0.2.2:$($Config.port)"
function Send-Status([string]$JobId, [string]$Message) {
    try {
        $Body = @{ message = $Message; os = [Environment]::OSVersion.VersionString } | ConvertTo-Json
        Invoke-RestMethod "$Base/status/$JobId" -Method Post -Headers $Headers -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($Body)) -TimeoutSec 15 | Out-Null
    } catch { }
}
function Write-Json([string]$Path, [object]$Value) {
    $Json = ($Value | ConvertTo-Json).Replace("`r`n", "`n") + "`n"
    [IO.File]::WriteAllText($Path, $Json, (New-Object Text.UTF8Encoding $false))
}
$PendingJob = $null
$Delivered = $false
$LastPollError = $null
$LastErrorLog = [DateTime]::MinValue
while ($true) {
    try {
        if (-not $PendingJob) {
            $PendingJob = Invoke-RestMethod "$Base/job" -Headers $Headers -TimeoutSec 15
            $Delivered = $false
        }
        if ($LastPollError) {
            "$(Get-Date -Format o) Worker connection recovered" | Add-Content "$Root\worker.log"
            $LastPollError = $null
        }
        $Job = $PendingJob
        if (-not $Job.id) { $PendingJob = $null; Start-Sleep -Seconds 5; continue }
        if ($Job.id -notmatch '^[a-f0-9]{32}$' -or ($Job.action -and $Job.action -ne 'maintain-stop')) { throw 'Invalid shared VM job identity/action' }
        $Run = "$Root\runs\$($Job.id)"
        if (-not $Delivered) {
        New-Item -ItemType Directory -Force $Run | Out-Null
        $Checkpoint = "$Run\execution.json"
        if (-not (Test-Path -LiteralPath $Checkpoint)) {
        Send-Status $Job.id 'Windows worker received build job'
        Invoke-WebRequest "$Base/source/$($Job.id)" -Headers $Headers -OutFile "$Run\source.zip" -UseBasicParsing -TimeoutSec 300
        Expand-Archive "$Run\source.zip" "$Run\source" -Force
        New-Item -ItemType File -Path "$Run\stdout.log", "$Run\stderr.log" -Force | Out-Null
        Write-Json $Checkpoint @{state='started'}
        $ExitCode = 1
        try {
            Send-Status $Job.id 'Running the submitted Windows build script'
            $ProcessOptions = @{
                FilePath = 'powershell.exe'
                ArgumentList = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
                    "$Run\source\tools\build\windows.ps1", '-RepositoryRoot', "$Run\source", '-EnvironmentDir', "$Root\venv")
                PassThru = $true
                RedirectStandardOutput = "$Run\stdout.log"
                RedirectStandardError = "$Run\stderr.log"
            }
            $BuildProcess = Start-Process @ProcessOptions
            # Windows PowerShell can lose ExitCode if the handle is opened only
            # after a short-lived process exits. Retain it before polling.
            $null = $BuildProcess.Handle
            while (-not $BuildProcess.HasExited) {
                Start-Sleep -Seconds 15
                $LatestLog = Get-Item "$Run\stdout.log", "$Run\stderr.log" -ErrorAction SilentlyContinue | Sort-Object LastWriteTime | Select-Object -Last 1
                $ProgressLine = if ($LatestLog) { Get-Content $LatestLog.FullName -Tail 1 -ErrorAction SilentlyContinue } else { $null }
                if ($ProgressLine) { Send-Status $Job.id ([string]$ProgressLine) }
            }
            $BuildProcess.WaitForExit()
            $ExitCode = $BuildProcess.ExitCode
            if ($null -eq $ExitCode) { throw 'Build process exit code is unavailable.' }
            $LogLines = @(Get-Content "$Run\stdout.log", "$Run\stderr.log")
            $LogText = [string]::Join("`n", [string[]]$LogLines)
            if ($LogLines.Count) { $LogText += "`n" }
            [IO.File]::WriteAllText("$Run\build.log", $LogText, (New-Object Text.UTF8Encoding $false))
        } catch { $_ | Out-String | Add-Content "$Run\build.log"; throw }
        Write-Json "$Checkpoint.pending" @{state='complete';exit_code=$ExitCode}
        Move-Item -LiteralPath "$Checkpoint.pending" -Destination $Checkpoint -Force
        } else {
            $Execution = Get-Content -LiteralPath $Checkpoint -Raw | ConvertFrom-Json
            if ($Execution.state -ne 'complete' -or $null -eq $Execution.exit_code) { throw 'Previous execution outcome unknown; refusing to run it again' }
            $ExitCode = [int]$Execution.exit_code
        }
        $Output = "$Run\result"
        New-Item -ItemType Directory -Force $Output | Out-Null
        Copy-Item "$Run\build.log" "$Output\build.log"
        Copy-Item "$Run\stdout.log", "$Run\stderr.log" $Output
        # Optional per-product timing is returned even when the build fails.
        if (Test-Path "$Run\source\build\windows\build-timings.json") {
            Copy-Item "$Run\source\build\windows\build-timings.json" "$Output\build-timings.json" -Force
        }
        Write-Json "$Output\result.json" @{ exit_code = $ExitCode; job_id = $Job.id; os = [Environment]::OSVersion.VersionString }
        if ($ExitCode -eq 0) { Copy-Item "$Run\source\dist\windows\*" $Output }
        Compress-Archive "$Output\*" "$Run\result.zip" -Force
        # Retry delivery without running an already completed build again.
        $Acknowledged = $false
        while ($true) {
            try {
                Invoke-RestMethod "$Base/result/$($Job.id)" -Method Post -Headers $Headers -ContentType 'application/zip' -InFile "$Run\result.zip" -TimeoutSec 600 | Out-Null
                $Acknowledged = $true
                break
            } catch {
                if ($_.Exception.Response -and [int]$_.Exception.Response.StatusCode -ge 400 -and [int]$_.Exception.Response.StatusCode -lt 500) { break }
                Start-Sleep -Seconds 5
            }
        }
        if (-not $Acknowledged) {
            "$(Get-Date -Format o) Host rejected job $($Job.id); preserving $Run" | Add-Content "$Root\worker.log"
            $PendingJob = $null
            continue
        }
        $Delivered = $true
        }
        # Host acknowledged the original result and raw stdout/stderr before
        # removing successful scratch data. Failed runs stay available.
        $ReleaseError = $null
        try {
            if ($ExitCode -eq 0 -and (Test-Path -LiteralPath $Run)) { Remove-Item -LiteralPath $Run -Recurse -Force }
        } catch { $ReleaseError = $_.Exception.Message }
        $ReleaseBody = @{ error = $ReleaseError; retained_failure = ($ExitCode -ne 0) } | ConvertTo-Json
        $ReleaseDeadline = (Get-Date).AddSeconds(60)
        while ($true) {
            try {
                Invoke-RestMethod "$Base/released/$($Job.id)" -Method Post -Headers $Headers -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($ReleaseBody)) -TimeoutSec 15 | Out-Null
                break
            } catch {
                if ($_.Exception.Response -and [int]$_.Exception.Response.StatusCode -ge 400 -and [int]$_.Exception.Response.StatusCode -lt 500) {
                    $ReleaseError = 'Host no longer accepts this resource release; no shutdown requested'
                    break
                }
                if ((Get-Date) -ge $ReleaseDeadline) { throw }
                Start-Sleep -Seconds 2
            }
        }
        $PendingJob = $null
        if ($Job.action -eq 'maintain-stop' -and $ExitCode -eq 0 -and -not $ReleaseError) {
            & shutdown.exe /s /t 0
            if ($LASTEXITCODE -ne 0) { throw 'Graceful Windows shutdown request failed' }
            # Do not claim a second job while Windows is shutting down.
            while ($true) { Start-Sleep -Seconds 2 }
        }
    } catch {
        $Message = $_.Exception.Message
        if ($Message -ne $LastPollError -or ((Get-Date) - $LastErrorLog).TotalSeconds -ge 300) {
            "$(Get-Date -Format o) Worker poll/job error: $Message; retry in 10 seconds" | Add-Content "$Root\worker.log"
            $LastErrorLog = Get-Date
        }
        $LastPollError = $Message
        Start-Sleep -Seconds 10
    }
}
