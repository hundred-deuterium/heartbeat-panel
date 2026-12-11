#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在桌面创建指向本目录打包版 exe 的快捷方式（一次性工具）。

不含任何本机绝对路径/用户名；按需修改 exe 名称即可。
"""
import os
import win32com.client

HERE = os.path.dirname(os.path.abspath(__file__))
DESKTOP = os.path.join(os.environ["USERPROFILE"], "Desktop")
LNK = os.path.join(DESKTOP, "GoldbachHeartbeat.lnk")
EXE = os.path.join(HERE, "dist", "GoldbachHeartbeat.exe")  # 绿色版 exe
BAT = os.path.join(HERE, "GoldbachHeartbeat.bat")          # 未打包时的回退目标

shell = win32com.client.Dispatch("WScript.Shell")
shortcut = shell.CreateShortcut(LNK)
shortcut.TargetPath = EXE if os.path.exists(EXE) else BAT
shortcut.WorkingDirectory = HERE
shortcut.IconLocation = shortcut.TargetPath + ",0"
shortcut.WindowStyle = 7
shortcut.Description = "心跳面板（系统托盘）"
shortcut.Save()

check = shell.CreateShortcut(LNK)
print("路径:", LNK)
print("目标:", check.TargetPath)
print("工作目录:", check.WorkingDirectory)
print("图标:", check.IconLocation)
print("存在:", os.path.exists(LNK))
