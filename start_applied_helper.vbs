' Starts the helper behind the page's Applied box, with no window. A second copy stops by itself.
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
shell.CurrentDirectory = fso.GetParentFolderName(WScript.ScriptFullName)
shell.Run "venv\Scripts\pythonw.exe -m agent.applied", 0, False
