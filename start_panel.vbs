Option Explicit
' 从 PATH 里找 pythonw，避免写死用户名/绝对路径；找不到时可改成你自己的解释器路径。
Dim sh, here, pyw
Set sh = CreateObject("WScript.Shell")
here = Left(WScript.ScriptFullName, InStrRev(WScript.ScriptFullName, "\"))
pyw = "pythonw"
sh.Run """" & pyw & """ """ & here & "heartbeat_panel.py""", 0, False
Set sh = Nothing
