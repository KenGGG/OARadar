Option Explicit
Dim sh, fs, command, i, arg
Set sh = CreateObject("WScript.Shell")
Set fs = CreateObject("Scripting.FileSystemObject")
If WScript.Arguments.Count = 0 Then WScript.Quit 2
sh.CurrentDirectory = fs.GetParentFolderName(fs.GetParentFolderName(WScript.ScriptFullName))
command = Chr(34) & sh.ExpandEnvironmentStrings("%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe") & Chr(34) & " -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File"
For i = 0 To WScript.Arguments.Count - 1
    arg = WScript.Arguments(i)
    If InStr(arg, Chr(34)) > 0 Then WScript.Quit 2
    command = command & " " & Chr(34) & arg & Chr(34)
Next
' Wait so Task Scheduler retains duplicate prevention and the child exit status.
WScript.Quit sh.Run(command, 0, True)
