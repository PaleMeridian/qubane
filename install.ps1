# Installs Qubane on Windows, or updates it. In PowerShell:
#
#     irm https://github.com/PaleMeridian/qubane/releases/latest/download/install.ps1 | iex
#
# It brings a small Linux of its own (a WSL distro called Qubane). Your files and other distros aren't touched.
# To remove it: Windows Settings, Apps, Installed apps, Qubane.

& {
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$env:WSL_UTF8 = '1'
$repo = if ($env:QUBANE_REPO) { $env:QUBANE_REPO } else { 'PaleMeridian/qubane' }
$from = if ($env:QUBANE_FROM) { $env:QUBANE_FROM } else { $null }   # a folder with the files of a release, instead of GitHub
$self = "https://github.com/$repo/releases/latest/download/install.ps1"
$doing = 'installed'
$home_ = Join-Path $env:LOCALAPPDATA 'Qubane'
$menu = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Qubane.lnk'
$entry = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\Qubane'

function Say($text) { Write-Host $text }
function Stop-Here($text) { Write-Host ''; Write-Host $text -ForegroundColor Yellow; throw "Qubane was not $doing." }
# Programs like wsl.exe say on their error output what isn't an error for PowerShell. Only the exit code counts.
function Run([string]$program, [string[]]$arguments) {
    if (-not (Get-Command $program -ErrorAction SilentlyContinue)) { return [pscustomobject]@{ Code = 1; Text = "$program is missing."; Answer = '' } }
    $before = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    $letters = [Console]::OutputEncoding   # Linux writes UTF-8. Without this, a user name with an accent would arrive garbled in a path
    try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }   # there is no console in some editors
    $answer = [Collections.ArrayList]::new()   # without what it says on its error output, such as warnings of WSL
    try { $said = & $program @arguments 2>&1 | ForEach-Object { if ($_ -isnot [Management.Automation.ErrorRecord]) { [void]$answer.Add("$_") }; if ("$_" -eq 'System.Management.Automation.RemoteException') { '' } else { "$_" } } }  # that's how an empty line of it arrives
    finally { $ErrorActionPreference = $before; try { [Console]::OutputEncoding = $letters } catch { } }
    [pscustomobject]@{ Code = $LASTEXITCODE; Text = (($said -join "`n") -replace "`0", '').Trim(); Answer = (($answer -join "`n") -replace "`0", '').Trim() }
}
function Get-LinuxPath($path) { (Run $wsl @('-d', 'Qubane', '--exec', 'wslpath', '-u', ($path -replace '\\', '/'))).Answer }
$stopTray = {   # ends the program with the icon next to the clock, and Qubane with it
    function Get-Tray { Get-CimInstance Win32_Process -Filter "Name = 'powershell.exe'" | Where-Object { $_.CommandLine -like '*\Qubane\tray.ps1*' } }
    if (Get-Tray) { Set-Content (Join-Path $home_ 'ask') 'quit' }
    for ($n = 0; $n -lt 60 -and (Get-Tray); $n++) { Start-Sleep -Milliseconds 500 }
    Get-Tray | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}
function Get-Proxy($address) {   # curl doesn't look at the proxy in the settings of Windows. Nothing, when there is none for this address
    if ($env:HTTPS_PROXY -or $env:ALL_PROXY) { return }   # curl knows these
    try { $proxy = [Net.WebRequest]::GetSystemWebProxy().GetProxy([uri]$address) } catch { return }
    if ($proxy -and $proxy.AbsoluteUri -ne ([uri]$address).AbsoluteUri) { '--proxy', $proxy.AbsoluteUri, '--proxy-anyauth', '--proxy-user', ':' }   # with your Windows account, if it asks
}
function Get-Part($name) {
    $to = Join-Path $home_ $name
    if ($from) { Copy-Item (Join-Path $from $name) $to -Force; return $to }
    $address = "https://github.com/$repo/releases/latest/download/$name"
    $r = Run 'curl.exe' (@('--fail', '--location', '--silent', '--show-error', '--retry', '3', '--output', $to) + @(Get-Proxy $address) + $address)
    if ($r.Code) { Stop-Here "$name could not be downloaded. $($r.Text)" }
    $to
}
function Test-Part($path) {
    $name = Split-Path $path -Leaf
    $right = Get-Content (Join-Path $home_ 'SHA256SUMS') | Where-Object { $_ -match "^([0-9a-f]{64})\s+\*?$([regex]::Escape($name))$" } | ForEach-Object { $Matches[1] }
    if (-not $right -or (Get-FileHash $path -Algorithm SHA256).Hash -ne $right) { Remove-Item $path; Stop-Here "$name arrived damaged. Run this again." }
}

if (-not [Environment]::Is64BitOperatingSystem -or $env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { Stop-Here 'Qubane needs a 64-bit Intel or AMD processor.' }

# ---- WSL itself
$wsl = Join-Path $env:SystemRoot 'System32\wsl.exe'
if (-not (Test-Path $wsl) -or (Run $wsl @('--version')).Code) {
    Say 'Qubane needs WSL, the part of Windows that runs Linux. Windows asks for your permission to turn it on.'
    $told = Join-Path $env:TEMP 'qubane-wsl.txt'
    $quoted = $told -replace "'", "''"
    Remove-Item $told -ErrorAction SilentlyContinue
    try { $p = Start-Process -FilePath 'powershell.exe' -Verb RunAs -Wait -PassThru -ArgumentList '-NoProfile', '-Command', "`$env:WSL_UTF8 = '1'; wsl.exe --install --no-distribution 2>&1 | Tee-Object -FilePath '$quoted'; if (`$LASTEXITCODE) { wsl.exe --update 2>&1 | Tee-Object -Append -FilePath '$quoted' }; exit `$LASTEXITCODE" }
    catch { Stop-Here 'Without that permission it does not work. Run this again when you want to.' }
    if ($p.ExitCode -and $p.ExitCode -ne 3010) { Stop-Here "WSL could not be turned on. Is the internet connection working? On a PC of a company or school, it may not be allowed.`n`n$(Get-Content -Raw $told -ErrorAction SilentlyContinue)" }  # 3010: it needs a restart
    if ((Run $wsl @('--status')).Code -or (Run $wsl @('--version')).Code) {
        $once = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\RunOnce'
        if (-not (Test-Path $once)) { New-Item -Path $once -Force | Out-Null }
        if (-not $from) { New-ItemProperty -Path $once -Name 'Qubane' -Force -Value "powershell.exe -NoProfile -NoExit -Command `"irm $self | iex`"" | Out-Null }
        Say ''
        Say "WSL is there now, but Windows has to restart once. After that, $(if ($from) { 'run this again.' } else { 'this goes on by itself.' })"
        return
    }
}

New-Item -ItemType Directory -Force $home_ | Out-Null
$known = (Run $wsl @('--list', '--quiet')).Answer -split "`r?`n" | ForEach-Object { $_.Trim() }
if ($known -contains 'Qubane') {
    $doing = 'updated'
    $r = Run $wsl @('-d', 'Qubane', '--cd', '/', '--exec', 'sh', '-c', '[ -x /usr/local/bin/qubane-update ] || exit 76; [ ! -e ~/qubane/locks/web ] || flock -n -E 75 ~/qubane/locks/web true')
    if ($r.Code -eq 75) { Stop-Here 'Qubane is running. Right-click its icon next to the clock, choose Quit, then run this again.' }
    if ($r.Code -eq 76) { Stop-Here 'An earlier installation was interrupted. Remove what it left with this command, then run this again: wsl --unregister Qubane' }
    if ($r.Code) { Stop-Here "Qubane's Linux doesn't start.`n`n$($r.Text)" }
    & $stopTray   # its icon can still be there when Qubane isn't running
}
Get-Part 'SHA256SUMS' | Out-Null

if ($known -contains 'Qubane') {
    # ---- an update: only the program changes. Chats, sign-ins and downloads stay.
    Say 'Updating Qubane...'
    $file = Get-Part 'qubane.tar.gz'; Test-Part $file
    $r = Run $wsl @('-d', 'Qubane', '--exec', 'qubane-update', (Get-LinuxPath $file))
    Remove-Item $file
    if ($r.Code) { Stop-Here $r.Text }
} else {
    # ---- a first installation
    $free = (Get-PSDrive -Name $env:LOCALAPPDATA.Substring(0, 1)).Free / 1GB
    if ($free -lt 10) { Stop-Here ('Qubane needs at least 10 GB of space, and there are {0:N0} GB left.' -f $free) }
    Say 'Downloading Qubane (about 170 MB)...'
    $file = Get-Part 'qubane.wsl'; Test-Part $file
    Say 'Setting it up...'
    $r = Run $wsl @('--import', 'Qubane', (Join-Path $home_ 'linux'), $file, '--version', '2')
    Remove-Item $file
    if ($r.Code) {
        if ($r.Text -match 'HYPERV|virtual') { Stop-Here "Windows can't start Linux yet. If WSL was only just turned on, restart Windows and run this again. If you did that already, virtualization is turned off on this PC: turn it on in the BIOS (often called VT-x, AMD-V or SVM).`n`n$($r.Text)" }
        Stop-Here $r.Text
    }
}

# ---- the Start menu, and the entry under "Installed apps"
$version = (Run $wsl @('-d', 'Qubane', '--exec', 'qubane', '--version')).Answer -replace '^.*Qubane ', ''
if ($version -notmatch '^\d') { Stop-Here "Qubane's Linux doesn't start. Is WSL up to date? Run this in PowerShell, then try again: wsl --update`n`n$((Run $wsl @('-d', 'Qubane', '--exec', 'qubane', '--version')).Text)" }
$icon = Join-Path $home_ 'qubane.ico'
$there = Get-LinuxPath $home_
foreach ($f in @(@('icon.ico', 'qubane.ico'), @('tray-light.ico', 'tray-light.ico'), @('tray-dark.ico', 'tray-dark.ico'))) {
    Run $wsl @('-d', 'Qubane', '--exec', 'cp', "/usr/local/lib/qubane/qubane/web/$($f[0])", "$there/$($f[1])") | Out-Null
}
$r = Run $wsl @('-d', 'Qubane', '--exec', 'cp', '/usr/local/lib/qubane/tray.ps1', "$there/tray.ps1")
if ($r.Code) { Stop-Here $r.Text }
$s = (New-Object -ComObject WScript.Shell).CreateShortcut($menu)   # conhost: in Windows Terminal, a hidden window would only be a minimized one
$s.TargetPath = Join-Path $env:SystemRoot 'System32\conhost.exe'
$s.Arguments = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$(Join-Path $home_ 'tray.ps1')`""
$s.Description = 'Qubane'; $s.IconLocation = "$icon,0"; $s.WindowStyle = 7
$s.Save()
@'
$env:WSL_UTF8 = '1'
Add-Type -AssemblyName System.Windows.Forms
$sure = [Windows.Forms.MessageBox]::Show("Remove Qubane with all its chats and their files?`n`nFolders you shared with it stay as they are.", 'Qubane', 'YesNo', 'Warning', 'Button2')
if ($sure -ne 'Yes') { exit 1 }
$home_ = Join-Path $env:LOCALAPPDATA 'Qubane'
& {STOP-TRAY}
wsl.exe --terminate Qubane | Out-Null
wsl.exe --unregister Qubane | Out-Null
$names = (wsl.exe --list --quiet) -join "`n"
if ($names -match '(?m)^\s*Qubane\s*$') { [Windows.Forms.MessageBox]::Show('Qubane could not be removed. Restart Windows and try it again.', 'Qubane') | Out-Null; exit 1 }
Remove-Item -Force (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Qubane.lnk'), (Join-Path ([Environment]::GetFolderPath('Startup')) 'Qubane.lnk') -ErrorAction SilentlyContinue
Remove-Item -Force -Recurse 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\Qubane' -ErrorAction SilentlyContinue
Remove-Item -Force -Recurse $home_ -ErrorAction SilentlyContinue
'@.Replace('STOP-TRAY', "$stopTray") | Set-Content -Encoding UTF8 (Join-Path $home_ 'uninstall.ps1')
New-Item -Path $entry -Force | Out-Null
$values = @{ DisplayName = 'Qubane'; DisplayVersion = $version; Publisher = 'Qubane'; DisplayIcon = $icon; InstallLocation = $home_
             UninstallString = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$(Join-Path $home_ 'uninstall.ps1')`"" }
foreach ($name in $values.Keys) { New-ItemProperty -Path $entry -Name $name -Value $values[$name] -Force | Out-Null }
foreach ($name in 'NoModify', 'NoRepair') { New-ItemProperty -Path $entry -Name $name -Value 1 -PropertyType DWord -Force | Out-Null }

Say ''
Say "Qubane $version is ready. You find it in the Start menu, and its icon next to the clock. It opens in your browser now."
Start-Process $menu
}
