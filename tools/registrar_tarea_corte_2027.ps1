$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$bat = Join-Path $PSScriptRoot 'corte_produccion_2027.bat'
$taskName = 'ElAlto Corte Produccion 2027'

if (-not (Test-Path $bat)) {
    throw "No se encontro el script $bat"
}

$action = New-ScheduledTaskAction -Execute $bat -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Once -At ([datetime]'2027-01-01T00:00:00')
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null

$task = Get-ScheduledTask -TaskName $taskName
$info = Get-ScheduledTaskInfo -TaskName $taskName
Write-Output ("Tarea: {0}" -f $task.TaskName)
Write-Output ("Estado: {0}" -f $task.State)
Write-Output ("Proxima ejecucion: {0}" -f $info.NextRunTime)
