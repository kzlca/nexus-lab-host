param(
    [Parameter(Mandatory = $true)]
    [string]$InstallRoot
)

$ErrorActionPreference = 'Stop'
$InstallRoot = [System.IO.Path]::GetFullPath($InstallRoot)
$AppBinary = Join-Path $InstallRoot 'runtime\gui\nexus-host-app\nexus-host-app.exe'
$EngineBinary = Join-Path $InstallRoot 'runtime\engine\nexus-host-runtime\nexus-host-runtime.exe'
if (-not (Test-Path -LiteralPath $AppBinary -PathType Leaf)) {
    throw "NEXUS LAB Host application binary was not found: $AppBinary"
}
if (-not (Test-Path -LiteralPath $EngineBinary -PathType Leaf)) {
    throw "NEXUS LAB Host service runtime was not found: $EngineBinary"
}

$StartMenu = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs'
New-Item -ItemType Directory -Force -Path $StartMenu | Out-Null
$ShortcutPath = Join-Path $StartMenu 'NEXUS LAB Host.lnk'
$Shell = New-Object -ComObject WScript.Shell
$Shortcut = $Shell.CreateShortcut($ShortcutPath)
$Shortcut.TargetPath = $AppBinary
$Shortcut.WorkingDirectory = $InstallRoot
$Shortcut.Description = 'Start a NEXUS LAB room on your local network'
$Shortcut.Save()

Write-Host 'Installed standalone NEXUS LAB Host. Open it from the Windows Start Menu.'
Write-Host "Files: $InstallRoot"
Write-Host 'No system Python, pip, Tcl/Tk or OpenSSL installation is required.'
