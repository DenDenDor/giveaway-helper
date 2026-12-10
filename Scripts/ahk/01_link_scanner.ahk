#Requires AutoHotkey v2.0
#SingleInstance Force
#NoTrayIcon
#Include "_common.ahk"

ExitApp(
    RunPythonModule(
        "01_link_scanner.py"
    )
)
