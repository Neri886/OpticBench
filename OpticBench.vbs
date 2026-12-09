Option Explicit

Dim fso, shell, baseDir, pyExe, targetScript

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = baseDir
targetScript = baseDir & "\launch_opticbench.pyw"

Function PreferPythonw(ByVal candidate)
    Dim cleanPath, altPath
    PreferPythonw = ""
    cleanPath = Trim(Replace(candidate, """", ""))
    If cleanPath = "" Then Exit Function
    If fso.FolderExists(cleanPath) Then
        If fso.FileExists(fso.BuildPath(cleanPath, "pythonw.exe")) Then
            PreferPythonw = fso.BuildPath(cleanPath, "pythonw.exe")
            Exit Function
        ElseIf fso.FileExists(fso.BuildPath(cleanPath, "python.exe")) Then
            PreferPythonw = fso.BuildPath(cleanPath, "python.exe")
            Exit Function
        End If
    End If
    If LCase(Right(cleanPath, 10)) = "python.exe" Then
        altPath = Left(cleanPath, Len(cleanPath) - 10) & "pythonw.exe"
        If fso.FileExists(altPath) Then
            PreferPythonw = altPath
            Exit Function
        End If
    End If
    If fso.FileExists(cleanPath) Then
        PreferPythonw = cleanPath
    End If
End Function

Function FindPython()
    Dim envPy, pathStr, dirs, d, cand, localApp, userProf, progData, progFiles, vers, v

    ' 1. Explicit override via OPTICBENCH_PYTHON (file or folder)
    envPy = shell.ExpandEnvironmentStrings("%OPTICBENCH_PYTHON%")
    If envPy <> "%OPTICBENCH_PYTHON%" And Trim(envPy) <> "" Then
        cand = PreferPythonw(envPy)
        If cand <> "" Then
            FindPython = cand
            Exit Function
        End If
    End If

    ' 2. Project-local virtual environments
    Dim localDirs
    localDirs = Array(baseDir & "\.venv\Scripts", baseDir & "\venv\Scripts", baseDir & "\python")
    For Each d In localDirs
        cand = PreferPythonw(d)
        If cand <> "" Then
            FindPython = cand
            Exit Function
        End If
    Next

    ' 3. Scan PATH (skip Microsoft Store WindowsApps stub)
    pathStr = shell.ExpandEnvironmentStrings("%PATH%")
    If pathStr <> "%PATH%" And pathStr <> "" Then
        dirs = Split(pathStr, ";")
        For Each d In dirs
            d = Trim(Replace(d, """", ""))
            If d <> "" And InStr(1, d, "WindowsApps", vbTextCompare) = 0 Then
                If fso.FileExists(fso.BuildPath(d, "pythonw.exe")) Then
                    FindPython = fso.BuildPath(d, "pythonw.exe")
                    Exit Function
                End If
            End If
        Next
    End If

    ' 4. Common Python 3.10-3.12 and Conda install locations
    localApp = shell.ExpandEnvironmentStrings("%LOCALAPPDATA%")
    userProf = shell.ExpandEnvironmentStrings("%USERPROFILE%")
    progData = shell.ExpandEnvironmentStrings("%ProgramData%")
    progFiles = shell.ExpandEnvironmentStrings("%ProgramFiles%")
    vers = Array("Python312", "Python311", "Python310")
    For Each v In vers
        For Each d In Array(localApp & "\Programs\Python\" & v, progFiles & "\" & v, "C:\" & v, "D:\" & v)
            cand = PreferPythonw(d)
            If cand <> "" Then
                FindPython = cand
                Exit Function
            End If
        Next
    Next

    For Each d In Array(userProf & "\miniconda3", userProf & "\anaconda3", progData & "\miniconda3", progData & "\anaconda3", "C:\miniconda3", "C:\anaconda3", "D:\miniconda3", "D:\anaconda3")
        cand = PreferPythonw(d)
        If cand <> "" Then
            FindPython = cand
            Exit Function
        End If
    Next

    FindPython = ""
End Function

pyExe = FindPython()
If pyExe = "" Then
    MsgBox "Python 3.10+ (pythonw.exe) was not found." & vbCrLf & vbCrLf & _
           "Solutions:" & vbCrLf & _
           "1. Install Python 3.10 - 3.12 (check 'Add python.exe to PATH'), OR" & vbCrLf & _
           "2. If Python is already installed in a custom/Conda folder, run:" & vbCrLf & _
           "   setx OPTICBENCH_PYTHON ""C:\path\to\pythonw.exe""" & vbCrLf & _
           "   then double-click OpticBench.vbs again.", _
           vbCritical, "OpticBench Launcher - Python Not Found"
    WScript.Quit 1
End If

If LCase(Right(pyExe, 11)) = "pythonw.exe" Then
    shell.Run """" & pyExe & """ """ & targetScript & """", 1, False
Else
    shell.Run """" & pyExe & """ """ & targetScript & """", 0, False
End If
