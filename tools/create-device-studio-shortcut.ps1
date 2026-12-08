$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root 'local\.venv\Scripts\pythonw.exe'
$gui = Join-Path $PSScriptRoot 'device-studio-gui.py'
$icon = Join-Path $PSScriptRoot 'device-studio.ico'
foreach ($file in @($python, $gui, $icon)) {
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
        throw "Missing $file. See README.md for setup."
    }
}
$desktop = [Environment]::GetFolderPath('DesktopDirectory')
if (-not $desktop) { throw 'Desktop folder could not be found.' }
$linkPath = Join-Path $desktop 'muOS Device Studio.lnk'
$shell = New-Object -ComObject WScript.Shell
$tempLink = Join-Path ([IO.Path]::GetTempPath()) ("muos-studio-" + [guid]::NewGuid() + '.lnk')
try {
    if (Test-Path -LiteralPath $linkPath) {
        Copy-Item -LiteralPath $linkPath -Destination $tempLink
        $existing = $shell.CreateShortcut($tempLink)
        $oldLauncher = Join-Path $PSScriptRoot 'launch-device-studio.cmd'
        $isStudioLink = ($existing.TargetPath -eq $python -and $existing.Arguments.Contains($gui))
        if (-not $isStudioLink -and $existing.TargetPath -ne $oldLauncher) {
            throw "A different shortcut already uses $linkPath."
        }
    }
    $link = $shell.CreateShortcut($tempLink)
    $link.TargetPath = $python
    $link.Arguments = '-X utf8 "' + $gui + '" --mode device --operate-usb'
    $link.WorkingDirectory = $root
    $link.IconLocation = "$icon,0"
    $link.Description = 'muOS Device Studio'
    $link.Save()
    Copy-Item -LiteralPath $tempLink -Destination $linkPath
}
finally {
    if (Test-Path -LiteralPath $tempLink) { Remove-Item -LiteralPath $tempLink }
}
Write-Output $linkPath
