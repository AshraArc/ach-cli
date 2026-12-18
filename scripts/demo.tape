Output docs/demo.gif

Set Shell "powershell"
Set Width 1100
Set Height 640
Set FontSize 14
Set Padding 18
Set Theme "Catppuccin Mocha"
Set TypingSpeed 40ms

Hide
Type 'function ach { & $env:ACH_PYTHON $env:ACH_SCRIPT @args }; function ach-h { & $env:ACH_PYTHON $env:ACH_SCRIPT --list @args }; function ach-m { & $env:ACH_PYTHON $env:ACH_SCRIPT --menu @args }; Clear-Host'
Enter
Sleep 1s
Show

# Scene 1: Sync & Quick History (ach-h)
Type "ach sync --cli all"
Enter
Sleep 1.4s
Type "ach-h"
Enter
Sleep 2s

# Scene 2: Live Split-Pane Fuzzy TUI (ach)
Hide
Type "Clear-Host"
Enter
Sleep 0.3s
Show
Type "ach"
Enter
Sleep 1.2s
Type "stripe"
Sleep 2s
Escape
Sleep 0.5s

# Scene 3: Deep Interactive Menu (ach-m)
Hide
Type "Clear-Host"
Enter
Sleep 0.3s
Show
Type "ach-m"
Enter
Sleep 1.8s
Type "1"
Enter
Sleep 1.8s
Type "b"
Enter
Sleep 0.6s
Type "3"
Enter
Sleep 1.8s
Type "b"
Enter
Sleep 0.6s
Type "4"
Enter
Sleep 2s
Type "b"
Enter
Sleep 0.5s
Type "q"
Enter
Sleep 0.5s

# Scene 4: Bulk Grouping + Workspace Migration + Undo
Hide
Type "Clear-Host"
Enter
Sleep 0.3s
Show
Type 'ach --group-ids backend 2 4 --dir "$env:ACH_DEMO_REPO"'
Enter
Sleep 1.4s
Type "ach --groups-cli"
Enter
Sleep 1.4s
Type "ach-h"
Enter
Sleep 2s
Type "ach undo"
Enter
Sleep 1.6s

# Scene 5: Secret-Safe, Git-Drift-Aware Context Handoff
Hide
Type "Clear-Host"
Enter
Sleep 0.3s
Show
Type "ach context 1 --max-tokens 250"
Enter
Sleep 3.5s
