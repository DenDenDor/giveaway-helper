#Requires AutoHotkey v2.0
#SingleInstance Force

; One visible, named tray icon throughout the Python scanner run.
A_IconTip := "Giveaway Helper | Esc to stop"
A_TrayMenu.Add("Stop Giveaway Helper", (*) => ExitApp(130))

helperChildPid := 0
OnExit(StopHelperChild)

root := A_ScriptDir
launcher := root "\Scripts\ahk\01_link_scanner.ahk"
if !FileExist(launcher) {
    MsgBox "Missing scanner launcher: " launcher, "Giveaway Helper"
    ExitApp 2
}

code := RunWait('"' A_AhkPath '" /ErrorStdOut "' launcher '"', root, , &helperChildPid)
helperChildPid := 0
ExitApp code

; Python's existing physical-Esc watcher handles normal cancellation (130).
; As a fallback this AHK hotkey closes the tree if the watcher gets stuck.
~Esc:: {
    SetTimer(() => ExitApp(130), -1200)
}

StopHelperChild(exitReason, exitCode) {
    global helperChildPid
    if helperChildPid && ProcessExist(helperChildPid) {
        ; Stop only the process tree started by this Helper, never AyuGram.
        cmd := '"' A_ComSpec '" /D /C taskkill /PID ' helperChildPid ' /T /F >NUL 2>&1'
        try RunWait(cmd, , "Hide")
    }
}
