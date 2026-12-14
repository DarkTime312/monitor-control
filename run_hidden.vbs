Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = "C:\Users\rozes\vscode_projects\monitor-control"
sh.Run """C:\Users\rozes\vscode_projects\monitor-control\.venv\Scripts\pythonw.exe"" ""C:\Users\rozes\vscode_projects\monitor-control\monitor_control.py"" --hidden", 0, False