#Requires AutoHotkey v2.0

ProjectRoot() {
    return A_ScriptDir "\..\.."
}

RunPythonModule(fileName) {
    root := ProjectRoot()
    script := root "\Scripts\python\" fileName

    cmd := 'py -3 "' script '"'

    for arg in A_Args
        cmd .= ' "' arg '"'

    return RunWait(
        cmd,
        root
    )
}
