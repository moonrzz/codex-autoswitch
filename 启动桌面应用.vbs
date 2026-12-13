Option Explicit

Dim shell, fso, scriptDir, pythonExe, cmd, candidates, candidate

Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = scriptDir

pythonExe = "pythonw.exe"
candidates = Array( _
    shell.ExpandEnvironmentStrings("%CONDA_PREFIX%\pythonw.exe"), _
    shell.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe"), _
    shell.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe"), _
    shell.ExpandEnvironmentStrings("%LOCALAPPDATA%\Programs\Python\Python311\pythonw.exe"), _
    shell.ExpandEnvironmentStrings("%USERPROFILE%\anaconda3\pythonw.exe"), _
    shell.ExpandEnvironmentStrings("%USERPROFILE%\miniconda3\pythonw.exe"), _
    "C:\ProgramData\anaconda3\pythonw.exe" _
)

On Error Resume Next
cmd = "pythonw.exe -m codex_autoswitch gui"
shell.Run cmd, 0, False
If Err.Number <> 0 Then
    Err.Clear
    pythonExe = ""
    For Each candidate In candidates
        If fso.FileExists(candidate) Then
            pythonExe = candidate
            Exit For
        End If
    Next
    If pythonExe <> "" Then
        shell.Run """" & pythonExe & """ -m codex_autoswitch gui", 0, False
    Else
        shell.Run "python.exe -m codex_autoswitch gui", 0, False
    End If
End If
On Error GoTo 0
