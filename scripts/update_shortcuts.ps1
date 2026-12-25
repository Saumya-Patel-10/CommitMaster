# Creates the single CommitMaster desktop shortcut for a source checkout and
# removes the shortcuts of the retired separate admin and demo apps.
$sh = New-Object -ComObject WScript.Shell
$desktop = [Environment]::GetFolderPath("Desktop")
$pyExe = "$env:LOCALAPPDATA\Programs\Python\Python312\pythonw.exe"
$projectDir = Split-Path -Parent $PSScriptRoot

$desktops = @($desktop)
if (Test-Path "$env:USERPROFILE\OneDrive\Desktop") {
    $desktops += "$env:USERPROFILE\OneDrive\Desktop"
}

foreach ($d in ($desktops | Select-Object -Unique)) {
    foreach ($old in @("CommitMaster Admin.lnk", "CommitMaster Demo.lnk", "CommitMaster User.lnk")) {
        if (Test-Path "$d\$old") { Remove-Item "$d\$old" -Force }
    }
    $sc = $sh.CreateShortcut("$d\CommitMaster.lnk")
    $sc.TargetPath = $pyExe
    $sc.Arguments = "`"$projectDir\app.py`""
    $sc.WorkingDirectory = $projectDir
    $sc.Description = "CommitMaster"
    $sc.IconLocation = "$projectDir\icon_user.ico,0"
    $sc.Save()
}

Write-Output "CommitMaster desktop shortcut created."
