# Qubane's icon next to the clock in Windows. It starts Qubane without a window. When this ends, Qubane ends as well.
# The Start menu and the Startup folder start this file, which install.ps1 puts into %LOCALAPPDATA%\Qubane.
# It's for Windows PowerShell 5.1, and has only plain ASCII letters. How the two talk is in qubane/desktop.py.
param([switch]$Quiet)   # started with Windows: the page stays closed

$here = $PSScriptRoot
$ask = Join-Path $here 'ask'           # what another program wants from this one: open or quit
$known = Join-Path $here 'address'     # of the page, for a second start. Only there while Qubane runs
$startup = Join-Path ([Environment]::GetFolderPath('Startup')) 'Qubane.lnk'
$switches = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\StartupFolder'   # Windows' own list of what is off
$colors = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize'

# ---- only one at a time
$mutex = New-Object Threading.Mutex $false, 'Local\Qubane'
$first = $true
try { $first = $mutex.WaitOne(0) } catch { }   # the one before was killed, and then it's free too
if (-not $first) {
    if ($Quiet) { exit }
    $address = Get-Content $known -ErrorAction SilentlyContinue
    if ($address) { Start-Process $address } else { Set-Content $ask 'open' }
    exit
}
Remove-Item $ask, $known -ErrorAction SilentlyContinue
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
$env:WSL_UTF8 = '1'

# Show: open the page as soon as there is one. Quit: Qubane is closing, and this ends after it. Go: where a click on the notice leads.
$q = @{ Server = $null; Out = $null; Err = $null; Address = ''; Show = -not $Quiet; Quit = $false; Until = $null; Go = ''; Why = ''; Said = @(); Look = '' }

# ---- Qubane itself
function Start-Qubane {
    $i = New-Object Diagnostics.ProcessStartInfo (Join-Path $env:SystemRoot 'System32\wsl.exe'), '-d Qubane --cd ~ --exec qubane web --tray'
    $i.UseShellExecute = $false; $i.CreateNoWindow = $true
    $i.RedirectStandardInput = $true; $i.RedirectStandardOutput = $true; $i.RedirectStandardError = $true
    $i.StandardOutputEncoding = [Text.Encoding]::UTF8; $i.StandardErrorEncoding = [Text.Encoding]::UTF8
    $q.Address = ''; $q.Quit = $false; $q.Why = ''; $q.Said = @()
    try { $q.Server = [Diagnostics.Process]::Start($i) } catch { $q.Why = $_.Exception.Message; Complete-Qubane; return }
    $q.Out = $q.Server.StandardOutput.ReadLineAsync(); $q.Err = $q.Server.StandardError.ReadLineAsync()
    Show-State
}
function Send-Word($text) { try { $q.Server.StandardInput.WriteLine($text); $q.Server.StandardInput.Flush() } catch { } }
function Read-Line($which, $from) {   # the next line that is there, without waiting for one
    if (-not $q[$which] -or -not $q[$which].IsCompleted) { return $null }
    $line = $null
    if (-not $q[$which].IsFaulted) { $line = $q[$which].Result }
    if ($null -eq $line) { $q[$which] = $null } else { $q[$which] = $from.ReadLineAsync() }
    $line
}
function Receive-Line($line) {
    $said = $null
    $line = $line -replace "`0", ''   # older versions of WSL
    if ($line.StartsWith('{')) { try { $said = $line | ConvertFrom-Json } catch { } }
    if (-not $said) { if ($line.Trim()) { $q.Said = @(@($q.Said) + $line.Trim() | Select-Object -Last 3) }; return }   # such as an error of WSL
    if ($said.type -eq 'ready') {
        $q.Address = $said.address; $q.Said = @()
        Set-Content $known $said.address
        Show-State
        if ($q.Show) { Open-Page }
    }
    if ($said.type -eq 'elsewhere') {   # it runs in a terminal, so there is nothing to do here
        if ($q.Show) { Start-Process $said.address }
        $q.Show = $false; $q.Quit = $true
    }
    if ($said.type -eq 'tell') { $q.Go = $said.address; Show-Notice $said.title $said.text }
    if ($said.type -eq 'autostart') {
        if ($null -ne $said.on) { Set-Autostart $said.on }
        if (Test-Autostart) { Send-Word 'autostart on' } else { Send-Word 'autostart off' }
    }
    if ($said.type -eq 'failed') { $q.Why = $said.why }
}
function Complete-Qubane {   # it ended
    $title = 'Qubane could not start'
    if ($q.Address) { $title = 'Qubane ended by itself' }
    $why = $q.Why
    if (-not $why) { $why = $q.Said -join "`n" }
    if (-not $why) { $why = 'It gave no reason.' }
    if ($q.Server) { $q.Server.Dispose() }
    $q.Server = $null; $q.Address = ''
    Remove-Item $known -ErrorAction SilentlyContinue
    if ($q.Quit -and -not $q.Show) { $icon.Visible = $false; [Windows.Forms.Application]::Exit(); return }
    if ($q.Quit) { Start-Qubane; return }   # it was opened again while it was closing
    Show-State
    if (-not $q.Show) { $q.Go = ''; Show-Notice $title $why; return }
    $q.Show = $false
    $front = New-Object Windows.Forms.Form; $front.TopMost = $true   # else the message could open behind other windows
    [void][Windows.Forms.MessageBox]::Show($front, "$title.`n`n$why", 'Qubane')
    $front.Dispose()
}
function Stop-Qubane {
    $q.Show = $false
    if (-not $q.Server) { $icon.Visible = $false; [Windows.Forms.Application]::Exit(); return }
    if ($q.Quit) { return }
    $q.Quit = $true; $q.Until = (Get-Date).AddSeconds(60)   # to stop its chats
    Remove-Item $known -ErrorAction SilentlyContinue
    Send-Word 'quit'
    try { $q.Server.StandardInput.Close() } catch { }
    Show-State
}

# ---- what you see
function Open-Page {
    if ($q.Address -and -not $q.Quit) { $q.Show = $false; Start-Process $q.Address; return }
    $q.Show = $true
    if (-not $q.Server) { Start-Qubane }
}
function Show-Notice($title, $text) {
    if ($text.Length -gt 250) { $text = $text.Substring(0, 250) }   # Windows takes no more
    $icon.ShowBalloonTip(10000, $title, $text, 'None')
}
function Show-State {
    $icon.Text = 'Qubane'; $open.Text = 'Open Qubane'
    if (-not $q.Server) { $icon.Text = 'Qubane is not running'; $open.Text = 'Start Qubane' } elseif ($q.Quit) { $icon.Text = 'Qubane is closing' }
}

# ---- starting with Windows. What counts is the shortcut, and whether Windows' own settings turned it off.
function Test-Autostart {
    if (-not (Test-Path $startup)) { return $false }
    $off = (Get-ItemProperty $switches -Name 'Qubane.lnk' -ErrorAction SilentlyContinue).'Qubane.lnk'
    -not ($off -and ($off[0] -band 1))
}
function Set-Autostart($on) {
    if (-not $on) { Remove-Item $startup -ErrorAction SilentlyContinue; return }
    $s = (New-Object -ComObject WScript.Shell).CreateShortcut($startup)
    $s.TargetPath = Join-Path $env:SystemRoot 'System32\conhost.exe'
    $s.Arguments = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$(Join-Path $here 'tray.ps1')`" -Quiet"
    $s.Description = 'Qubane'; $s.IconLocation = "$(Join-Path $here 'qubane.ico'),0"; $s.WindowStyle = 7
    $s.Save()
    Remove-ItemProperty $switches -Name 'Qubane.lnk' -ErrorAction SilentlyContinue
}

# ---- the icon and its menu
function Show-Icon {   # black on a light taskbar, white on a dark one
    $look = 'tray-dark.ico'
    if ((Get-ItemProperty $colors -Name 'SystemUsesLightTheme' -ErrorAction SilentlyContinue).SystemUsesLightTheme -eq 1) { $look = 'tray-light.ico' }
    if ($look -eq $q.Look) { return }
    $q.Look = $look
    try { $icon.Icon = New-Object Drawing.Icon (Join-Path $here $look), ([Windows.Forms.SystemInformation]::SmallIconSize) } catch { $icon.Icon = [Drawing.SystemIcons]::Application }
}
$icon = New-Object Windows.Forms.NotifyIcon
Show-Icon
$menu = New-Object Windows.Forms.ContextMenuStrip
$open = $menu.Items.Add('Open Qubane')
$auto = $menu.Items.Add('Start with Windows')
$end = $menu.Items.Add('Quit')
$open.add_Click({ Open-Page })
$auto.add_Click({ Set-Autostart (-not (Test-Autostart)) })
$end.add_Click({ Stop-Qubane })
$menu.add_Opening({ $auto.Checked = Test-Autostart })   # the page and Windows can change it too
$icon.ContextMenuStrip = $menu
$icon.add_MouseClick({ if ($_.Button -eq 'Left') { Open-Page } })
$icon.add_BalloonTipClicked({ if ($q.Go -and $q.Address) { Start-Process $q.Go } else { Open-Page } })
$icon.Visible = $true

$timer = New-Object Windows.Forms.Timer
$timer.Interval = 300
$timer.add_Tick({
    Show-Icon   # the taskbar's color can change at any time
    if (Test-Path $ask) {
        $what = Get-Content $ask -ErrorAction SilentlyContinue
        if ($what) { Remove-Item $ask -ErrorAction SilentlyContinue }   # else it's still being written
        if ($what -eq 'quit') { Stop-Qubane } elseif ($what) { Open-Page }
    }
    if (-not $q.Server) { return }
    while ($null -ne ($line = Read-Line 'Err' $q.Server.StandardError)) { Receive-Line $line }
    while ($null -ne ($line = Read-Line 'Out' $q.Server.StandardOutput)) { Receive-Line $line }
    if ($q.Quit -and $q.Until -and (Get-Date) -gt $q.Until -and -not $q.Server.HasExited) { $q.Until = $null; $q.Server.Kill() }
    if ($q.Server.HasExited -and -not $q.Out -and -not $q.Err) { Complete-Qubane }
})
Start-Qubane
$timer.Start()
[Windows.Forms.Application]::Run()
$timer.Stop(); $icon.Dispose()
$mutex.ReleaseMutex()
