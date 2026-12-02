# One-click helper: creates an OpticBench shortcut on your Windows Desktop
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$desktop = [Environment]::GetFolderPath("Desktop")
$lnkPath = Join-Path $desktop "OpticBench.lnk"

$wsh = New-Object -ComObject WScript.Shell
$sc = $wsh.CreateShortcut($lnkPath)
$sc.TargetPath = "wscript.exe"
$sc.Arguments = "`"$root\OpticBench.vbs`""
$sc.WorkingDirectory = $root
$sc.Description = "OpticBench — 实验室可视化光路搭台与自动化仿真"
$sc.IconLocation = "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe,0"
$sc.Save()

Write-Host "已创建桌面快捷方式: $lnkPath" -ForegroundColor Green
