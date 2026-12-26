' Win+R "start-scraper": starts a run, or resumes one paused for a game.
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
shell.CurrentDirectory = fso.GetParentFolderName(WScript.ScriptFullName)
shell.Run "venv\Scripts\pythonw.exe start_now.py", 1, False
