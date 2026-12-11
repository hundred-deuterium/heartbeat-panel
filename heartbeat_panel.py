#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Goldbach 心跳面板（系统托盘版，单实例、无黑窗）。

运行后只在系统托盘显示图标，不占屏幕、不弹控制台：
  - 双击托盘图标 / 菜单第一项 : 显示或隐藏面板窗口
  - 菜单含 : 立即续期 / 重建租约 / 启动-停止自动 / 刷新 / 退出
  - 窗口右上角关闭按钮 = 收起到托盘（不退出），退出请用托盘菜单

关键实现点：
  - 每次续期都用全新的 python.exe 子进程（实测 rc=0 稳定；长驻进程调 gh 会持续 rc=5）
  - 子进程带 CREATE_NO_WINDOW，续期时不会闪黑窗
  - 窗口位置按当前屏幕尺寸动态计算，保证完整可见
  - msvcrt 文件锁保证单实例
  - 托盘回调全部经队列交给 Tk 主线程执行，且异常不外泄（pystray 消息循环一旦收到异常
    会隐藏托盘图标并退出，表现为「进程还在、图标没了」）
  - 托盘看门狗：每轮检查托盘线程，意外退出自动重建；定期 NIM_ADD 防图标被资源管理器刷新掉
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import traceback
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, scrolledtext

# ===== 配置区（本项目原来写死本机路径/用户名，这里已脱敏，按你自己的环境调整）=====
# 项目根目录：默认取"本脚本所在目录的上一层"，可用环境变量 HEARTBEAT_BASE 覆盖。
BASE = Path(os.environ.get("HEARTBEAT_BASE", str(Path(__file__).resolve().parent.parent)))
REPO = BASE / "repo"                        # 含 tools/goldbach.py 的仓库目录
STATE = BASE / "报备续期" / "lease_id.txt"   # 租约号/任务ID 状态文件
STATUS = BASE / "心跳状态.txt"               # 状态速览文件
LOG = BASE / "报备续期" / "heartbeat_daemon.log"
LOCK = BASE / "报备续期" / "heartbeat_panel.lock"
# 备用任务 ID：正常从 lease_id.txt 动态读取，这里只是读不到时的回退占位，请替换成你自己的。
GAP = os.environ.get("HEARTBEAT_GAP", "YOUR_TASK_ID")
# 平台问题类别：改成你自己的（下面所有命令的 --problem 都用它）。
PROBLEM = os.environ.get("HEARTBEAT_PROBLEM", "goldbach")
# Python 解释器：优先环境变量，其次在 PATH 里找；不写死本机绝对路径。
PY = os.environ.get("HEARTBEAT_PY") or shutil.which("python.exe") or shutil.which("python") or "python"
INTERVAL = 60
WIN_W, WIN_H = 640, 460

_lock_fd = None
_auto_on = False
_busy = False
_lease_invalid = False
_auto_gen = 0
_tray_icon = None
_tray_thread: threading.Thread | None = None
_tray_ready = threading.Event()
_tray_stop = False
_tray_title = "Goldbach 心跳面板"
# 托盘回调只往队列投递命令，由 Tk 主线程消费；绝不在托盘线程碰 Tk 控件
_CMD_QUEUE: queue.Queue[str] = queue.Queue()
# 跨线程消息：工作线程把 (action, rc, out, err) 放进队列，主线程用 after 轮询消费，
# 避免在工作线程里直接操作 Tk 控件（Tk 非线程安全）。
_UI_QUEUE: queue.Queue[tuple[str, int, str, str]] = queue.Queue()
REFRESH_MS = 300
# 启动自愈：静默探活/重建失败后的重试间隔(ms)与上限；全程不弹窗
# 上限压到 3 次：永久性错误(如 task_closed)会直接停手，不进入重试
BOOT_RETRY_MS = 60000
BOOT_RETRY_MAX = 3

HELP_TEXT = """Goldbach 心跳面板 · 使用说明（2026-12-07 版）
================================================================

【这是什么 / 怎么打开】
给 Goldbach 任务做「每小时报备续期」，维持展示层活跃度并累计奖励点。
启动后不弹窗口、不弹黑窗，只在右下角系统托盘有一个绿色图标。
双击绿色图标（或右键→显示/隐藏面板）才打开面板窗口。
窗口右上角 × 只是收回托盘，程序仍在跑；真正退出请右键托盘→退出。

----------------------------------------------------------------
【状态栏五个字段分别是什么意思】
----------------------------------------------------------------
· 运行状态：最近一次动作的 RESULT，不是开关。
  它只告诉你「刚才那次续期/重建发生了什么」，不代表现在是否在自动。
  是否在自动，看下方的「自动续期」字段。
· 租约 ID：当前展示层租约号；'-' 表示还没读到租约文件。
· 累计秒数：当前租约已经连续续期多少秒，满 3600 秒给 1 点奖励。
  '-' 表示日志里还没读到成功记录。
· 奖励点：累计拿到的心跳积分；'-' 表示尚未读到。
· 自动续期：这是开关本身。
   开启 = 面板内部每 60 秒自动续一次，你不用管；
   关闭 = 不会自动续，只有你点「立即续期」才续一次。
  注意：刚打开面板时是「关闭」+ 运行状态「待机（未开始续期）」，
  这时并没有在任何续期。要点一次「启动自动」才会开始。

----------------------------------------------------------------
【运行状态栏会出现的所有文字 / 该怎么办】
----------------------------------------------------------------
1) 待机（未开始续期）
   → 面板刚打开，自动没开，什么都没做。想开始就点「启动自动」。
2) 正在续期... / 正在重建租约...
   → 动作进行中的瞬时提示，等几秒即可，不必点任何按钮。
3) 成功: lease=xxxx elapsed=123s hours=0 bonus=4
   → 续期成功，累计 123 秒，奖励点 4。什么都不用做。
4) 成功(未解析): ...
   → 命令成功但返回格式没识别出来。一般无害，可看日志确认。
5) 自动成功: ...
   → 自动续期成功（前缀「自动」只是说明来源是定时器，含义同上）。
6) 租约失效 (rc=410): ... → 请点【重建租约】
   （也可能写作 inactive / not found）
   → 租约过期了。点「重建租约」拿新的；累计秒数归零，奖励点保留。
7) 自动租约失效 ... → 请点【重建租约】
   → 同上，是自动续期时发现的失效，同样需要你手动重建。
8) 失败 (rc=5): ... / 自动失败 (rc=5): ...
   → 偶发网络/认证抖动，租约还在。等下一轮自动重试即可，
     不要点「重建租约」（那会清掉累计时间）。
9) 没有租约，请先重建 / 自动续期: 无租约，请点【重建租约】
   → 本地租约文件没有数字。点「重建租约」。
10) 自动续期已启动（每 60 秒）
   → 你点了「启动自动」，定时器已开。下方「自动续期」会变成「开启」。
11) 自动续期已停止
   → 你点了「停止自动」，不会再自动续；下方「自动续期」变「关闭」。
12) 已写入 lease_id.txt / 写回失败: ...
   → 重建租约时新号写回本地文件的结果。写回失败才需要处理（看日志）。
13) 托盘已启动（双击图标显示面板）
   → 只出现在状态文件里，意思是程序活着、等待你打开面板。

【按钮变灰是什么意思】
按钮灰掉 = 现在点了没意义或有风险，程序主动禁用，不是坏了：
· 「启动自动」灰：已经在自动续期了，不用再启动。
· 「停止自动」灰：当前没在自动，没有可停的。
· 「重建租约」灰：当前租约看起来正常，别乱点（会把累计时长清零）。
  只有续期报「租约失效」或租约文件为空时才会变亮。
· 「立即续期 / 刷新」灰：正在执行上一个操作，等几秒就好。
· 「帮助 / 打开日志文件」永远可点。

【会自动弹出的窗口 / 该怎么点】
· 「有操作正在进行中」→ 上一个续期还没结束，稍等再点，不用改任何设置。
· 「确认重建...继续？」→ 重建会清空累计时长。只有上面第 6/7/9 种情况才点「是」。
· 「面板已经在运行」→ 你重复双击了桌面快捷方式；托盘里那个才是唯一实例。
· 「错误 ...」（打开日志文件失败）→ 看日志路径是否被移动或删掉。

----------------------------------------------------------------
【每个按钮干什么 / 什么时候点】
----------------------------------------------------------------
1) 立即续期
   作用：对当前租约续一次期（renew-report），累计 60 秒活跃时长。
   什么时候点：自动没开时想补一次；或想立刻确认服务还活着。
   注意：租约失效时点它会失败，要先「重建租约」。
2) 重建租约
   作用：向服务端申请新租约（report），写回 lease_id.txt。
   什么时候点：只有看到上面第 6/7/9 种提示才点。
   后果：累计秒数归零重算，奖励点保留。别没事点它。
3) 启动自动 / 停止自动
   作用：开关 60 秒一轮的自动续期。日常打开后点一次「启动自动」即可，
   之后把窗口收回托盘也继续跑。任务告一段落再点「停止自动」。
4) 刷新
   作用：重读租约号/累计/奖励并更新状态文件。
   什么时候点：数字看着很久没变、或你刚在别处改过租约文件时。
5) 帮助 / 使用说明 → 打开本窗口。
6) 打开日志文件 → 用记事本打开完整日志。
7) 退出（托盘右键菜单）→ 彻底关闭面板并停止自动续期。

----------------------------------------------------------------
【日志怎么看】
----------------------------------------------------------------
面板中间的「操作记录」只显示本次打开后的操作，关窗口就没了。
完整日志： <项目目录>/报备续期/heartbeat_daemon.log
点「打开日志文件」直接用记事本打开。看最新几行即可：
  [panel] 成功: lease=xxxx elapsed=123s hours=0 bonus=4  → 续期成功
  [panel] 自动成功: ...                                   → 自动续期成功
  [panel] 租约失效 (rc=410): ...                          → 需重建租约
  [panel] 失败 (rc=5): ...                                → 抖动，等重试
  renew FAIL rc=5 retry 1/3  ← 早期后台守护的旧记录，已弃用，可忽略
快速状态文件： <项目目录>/心跳状态.txt（租约/累计/奖励/面板状态）

----------------------------------------------------------------
【机制速记（别踩坑）】
----------------------------------------------------------------
· 展示层租约寿命约 3 分钟，必须每 60 秒对同一个租约续期，
  连续满 3600 秒得 1 点奖励。
· 千万不要随手点「重建租约」——会新建租约、清空累计时长。
· 真正的任务锁（claim）是永久的，心跳只影响展示活跃度和积分，
  不影响任务持有，偶尔断一会儿不会丢任务。
· 每次续期都用全新 Python 子进程调用，规避长驻进程的认证异常。
· 想不依赖 pythonw 进程：双击本目录的 打包exe.bat
  生成 dist\\GoldbachHeartbeat.exe（托盘面板的独立可执行版）。
"""


def acquire_single_instance() -> bool:
    global _lock_fd
    try:
        import msvcrt
        LOCK.parent.mkdir(parents=True, exist_ok=True)
        fd = open(LOCK, "a+")
        fd.seek(0)
        msvcrt.locking(fd.fileno(), msvcrt.LK_NBLCK, 1)
        _lock_fd = fd
        return True
    except (OSError, IOError, ImportError):
        return False


def run_goldbach(args: list[str]) -> tuple[int, str, str]:
    """用全新 python.exe 子进程调用（隐藏窗口，实测稳定 rc=0）。"""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    try:
        p = subprocess.run(
            [PY, "tools/goldbach.py"] + args,
            cwd=REPO, capture_output=True, text=True, timeout=90,
            encoding="utf-8", errors="replace",  # 避免 Windows 默认 GBK 解码非 GBK 字节时崩溃
            creationflags=flags,
        )
        return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()
    except Exception as e:  # noqa: BLE001
        return -1, "", f"{type(e).__name__}: {e}"


def read_gap() -> str:
    """从 lease_id.txt 读取当前领取的任务 ID；缺失时回退到内置 GAP。

    任务会轮换（旧任务结算后换新任务），不能用写死的 GAP：
    写死旧任务会导致重建租约时报 409 task_closed，面板一直连不上。
    """
    try:
        for line in STATE.read_text(encoding="utf-8").splitlines():
            if line.startswith("gap="):
                gap = line.split("=", 1)[1].strip()
                if gap:
                    return gap
    except OSError:
        pass
    return GAP


def read_lease() -> int | None:
    try:
        for line in STATE.read_text(encoding="utf-8").splitlines():
            if line.startswith("lease_id="):
                return int(line.split("=", 1)[1].strip())
    except (OSError, ValueError):
        pass
    return None


def write_lease(lease_id: int) -> None:
    STATE.write_text(
        f"lease_id={lease_id}\n"
        f"gap={read_gap()}\n"
        f"reported_at={time.strftime('%Y-%m-%dT%H:%M:%S%z')}\n",
        encoding="utf-8",
    )


def append_log(msg: str) -> None:
    try:
        with LOG.open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now().strftime('%Y-%m-%dT%H:%M:%S%z')} [panel] {msg}\n")
    except OSError:
        pass


def log_exception(tag: str, exc: BaseException) -> None:
    """把所有线程异常写进自己的日志，避免 pythonw 无控制台时静默消失。"""
    append_log(f"{tag}: {type(exc).__name__}: {exc}")
    try:
        append_log("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).strip()[:800])
    except Exception:  # noqa: BLE001
        pass


def _thread_excepthook(args: threading.ExceptHookArgs) -> None:
    log_exception(f"线程异常 {args.thread.name}", args.exc_value)


def _sys_excepthook(exc_type, exc_value, tb) -> None:  # noqa: ANN001
    log_exception("主线程异常", exc_value)
    sys.__excepthook__(exc_type, exc_value, tb)


threading.excepthook = _thread_excepthook
sys.excepthook = _sys_excepthook


def write_status(note: str, elapsed="-", bonus="-") -> None:
    try:
        STATUS.write_text(
            f"Goldbach 心跳面板（系统托盘）\n"
            f"状态: {note}\n"
            f"更新: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"租约: {read_lease() or '-'}\n"
            f"累计秒数: {elapsed}\n"
            f"奖励点: {bonus}\n"
            f"入口: 双击托盘图标显示面板 / 右键托盘退出\n",
            encoding="utf-8",
        )
    except OSError:
        pass


def parse_result(rc: int, out: str, err: str) -> tuple[bool, str]:
    if rc == 0:
        try:
            j = json.loads(out)
            return True, (
                f"成功: lease={j.get('lease_id')} elapsed={j.get('elapsed_seconds')}s "
                f"hours={j.get('credited_hours')} bonus={j.get('heartbeat_bonus_points')}"
            )
        except (ValueError, TypeError):
            return True, f"成功(未解析): {out[:120]}"
    low = err.lower()
    if "inactive" in low or "410" in err or "not found" in low:
        return False, f"租约失效 (rc={rc}): {err[:140]} → 请点【重建租约】"
    return False, f"失败 (rc={rc}): {err[:140] or out[:140]}"


def is_permanent_failure(msg: str) -> bool:
    """判断是否终态错误——重试永远不会有结果，必须立即停手。

    task_closed / 401 / 403 / banned 都是服务端明确拒绝，重试只会刷屏甚至触发风控；
    与 502/504/timeout 这类可重试抖动区分开。
    """
    low = msg.lower()
    for token in ("task_closed", "task closed", "task_released", "not_found_lease",
                  "401", "403", "banned", "invalid_auth", "unauthorized", "forbidden"):
        if token in low:
            return True
    return False


def lease_invalid_hint() -> bool:
    """从最近的面板日志推断租约是否失效，使启动时就能亮起「重建租约」。"""
    try:
        lines = LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]
    except OSError:
        return False
    for line in reversed(lines):
        if "[panel]" not in line:
            continue
        if "租约失效" in line or "无租约" in line or "没有租约" in line:
            return True
        if "成功" in line:
            return False
    return False


def place_window(root: tk.Tk) -> None:
    """按当前屏幕（含 DPI 缩放后的逻辑像素）计算位置，保证窗口完整可见。"""
    try:
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        x = max(0, sw - WIN_W - 20)
        y = max(0, min(100, sh - WIN_H - 60))
        root.geometry(f"{WIN_W}x{WIN_H}+{x}+{y}")
    except tk.TclError:
        root.geometry(f"{WIN_W}x{WIN_H}+100+100")


def make_tray_image():
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (32, 32, 32, 255))
    d = ImageDraw.Draw(img)
    d.ellipse((8, 8, 56, 56), fill=(46, 204, 113, 255))
    d.ellipse((22, 22, 42, 42), fill=(250, 250, 250, 255))
    return img


class Panel:
    def __init__(self, root: tk.Tk) -> None:
        global _lease_invalid
        self.root = root
        _lease_invalid = lease_invalid_hint()
        root.title("Goldbach 心跳面板")
        place_window(root)
        root.resizable(False, False)

        # 初始状态必须说清「自动没开」：就绪≠正在续期
        self.var_status = tk.StringVar(value="待机（未开始续期）")
        self.var_lease = tk.StringVar(value="-")
        self.var_elapsed = tk.StringVar(value="-")
        self.var_bonus = tk.StringVar(value="-")
        self.var_auto = tk.StringVar(value="关闭")

        info = tk.LabelFrame(root, text="当前状态", padx=10, pady=8)
        info.pack(fill="x", padx=12, pady=8)
        rows = [
            ("运行状态", self.var_status),
            ("租约 ID", self.var_lease),
            ("累计秒数", self.var_elapsed),
            ("奖励点", self.var_bonus),
            ("自动续期", self.var_auto),
        ]
        for i, (label, var) in enumerate(rows):
            tk.Label(info, text=label + ":", width=12, anchor="w").grid(row=i, column=0, sticky="w")
            tk.Label(info, textvariable=var, anchor="w", fg="blue").grid(row=i, column=1, sticky="w")

        btn = tk.Frame(root)
        btn.pack(fill="x", padx=12, pady=4)
        self.btn_renew = tk.Button(btn, text="立即续期", width=12, command=self.on_renew)
        self.btn_rebuild = tk.Button(btn, text="重建租约", width=12, command=self.on_rebuild)
        self.btn_auto_start = tk.Button(btn, text="启动自动", width=12, command=self.on_auto_start)
        self.btn_auto_stop = tk.Button(btn, text="停止自动", width=12, command=self.on_auto_stop)
        self.btn_refresh = tk.Button(btn, text="刷新", width=10, command=self.refresh)
        for b in (self.btn_renew, self.btn_rebuild, self.btn_auto_start,
                  self.btn_auto_stop, self.btn_refresh):
            b.pack(side="left", padx=4)

        tk.Label(root, text="操作记录:", anchor="w").pack(fill="x", padx=12, pady=(8, 2))
        self.log_box = scrolledtext.ScrolledText(root, height=14, state="disabled", wrap="word")
        self.log_box.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        bottom = tk.Frame(root)
        bottom.pack(pady=(0, 8))
        tk.Button(bottom, text="帮助 / 使用说明", width=16, command=self.show_help).pack(side="left", padx=4)
        tk.Button(bottom, text="打开日志文件", width=16, command=self.open_log).pack(side="left", padx=4)

        self.refresh()
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.withdraw()  # 启动后只留托盘，不占屏幕
        self._drain_queue()  # 启动主线程结果轮询（界面不会因续期卡住）
        self._drain_commands()  # 托盘命令也统一回到主线程执行

    def toggle_window(self) -> None:
        if self.root.state() == "withdrawn":
            self.root.deiconify()
            self.root.lift()
            self.root.attributes("-topmost", True)
            self.root.after(250, lambda: self.root.attributes("-topmost", False))
        else:
            self.root.withdraw()

    def print_log(self, line: str) -> None:
        self.log_box.configure(state="normal")
        self.log_box.insert("end", f"[{datetime.now().strftime('%H:%M:%S')}] {line}\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _update_buttons(self) -> None:
        """按当前状态灰化无效按钮，避免误点。"""
        global _busy
        try:
            lease = read_lease()
            need_rebuild = _lease_invalid or lease is None
            self.btn_renew.configure(state=("disabled" if _busy or need_rebuild else "normal"))
            self.btn_rebuild.configure(state=("disabled" if _busy or not need_rebuild else "normal"))
            self.btn_auto_start.configure(state=("disabled" if _busy or _auto_on else "normal"))
            self.btn_auto_stop.configure(state=("normal" if _auto_on else "disabled"))
            self.btn_refresh.configure(state=("disabled" if _busy else "normal"))
        except (tk.TclError, AttributeError):
            pass

    def refresh(self) -> None:
        self.var_lease.set(str(read_lease() or "-"))
        self.var_auto.set("开启" if _auto_on else "关闭")
        elapsed = bonus = "-"
        try:
            for line in reversed(LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-40:]):
                if "renew ok" in line or "成功" in line:
                    if "elapsed=" in line:
                        elapsed = line.split("elapsed=", 1)[1].split()[0]
                    if "bonus=" in line:
                        bonus = line.split("bonus=", 1)[1].split()[0]
                    break
        except OSError:
            pass
        self.var_elapsed.set(elapsed)
        self.var_bonus.set(bonus)
        write_status(self.var_status.get(), elapsed, bonus)
        self._update_buttons()

    def set_status(self, text: str) -> None:
        global _tray_title
        self.var_status.set(text)
        self.print_log(text)
        append_log(text)
        write_status(text, self.var_elapsed.get(), self.var_bonus.get())
        # 不在 Tk 线程直接改 pystray 对象；只更新字符串，由托盘看门狗在其线程应用
        _tray_title = "Goldbach 心跳 - " + text[:36]
        self._update_buttons()

    def _start_action(self, kind: str, args: list[str], label: str) -> None:
        """后台线程执行 goldbach 命令，结果入队，由主线程消费（不阻塞界面）。"""
        global _busy
        if _busy:
            messagebox.showinfo("请稍候", "有操作正在进行中")
            return
        _busy = True
        self.set_status(label)

        def worker() -> None:
            try:
                rc, out, err = run_goldbach(args)
                _UI_QUEUE.put((kind, rc, out, err))
            except Exception as e:  # noqa: BLE001
                log_exception("续期线程", e)
                _UI_QUEUE.put((kind, -1, "", f"{type(e).__name__}: {e}"))

        try:
            threading.Thread(target=worker, daemon=True, name=f"hb-{kind}").start()
        except Exception as e:  # noqa: BLE001
            log_exception("启动续期线程", e)
            _busy = False
            self.set_status(f"启动失败: {e}")

    def _drain_queue(self) -> None:
        """主线程轮询队列，统一处理续期/重建结果并复位忙碌标志。"""
        global _busy, _lease_invalid
        while True:
            try:
                kind, rc, out, err = _UI_QUEUE.get_nowait()
            except queue.Empty:
                break
            try:
                ok, msg = parse_result(rc, out, err)
                if kind in ("rebuild", "boot_rebuild") and ok:
                    try:
                        new_lease = int(json.loads(out)["lease_id"])
                        write_lease(new_lease)
                        msg += " → 已写入 lease_id.txt"
                    except (ValueError, TypeError, KeyError) as e:
                        msg += f" → 写回失败: {e}"
                if kind == "auto":
                    msg = "自动" + msg
                if ok:
                    _lease_invalid = False
                elif "租约失效" in msg or "无租约" in msg or "没有租约" in msg:
                    _lease_invalid = True
                self.set_status(msg)
                self.refresh()
                # 启动自愈：把探活/重建结果交给状态机推进。
                # 用 after(0) 延后到下一事件循环，确保本轮 finally 已复位 _busy，
                # 否则 _boot_after_result 里启动的下一步动作会被 finally 清掉。
                if kind in ("boot_probe", "boot_rebuild"):
                    try:
                        self.root.after(0, self._boot_after_result, kind, ok, msg)
                    except tk.TclError:
                        pass
                # 自动续期一旦发现租约失效，立即停掉定时器，避免继续拿失效租约
                # 每 60 秒空转刷 410（本次故障就是连刷 10+ 次）。
                if kind == "auto" and _lease_invalid and _auto_on:
                    self.on_auto_stop("自动续期已停止：租约失效，请点【重建租约】")
            except Exception as e:  # noqa: BLE001
                log_exception("处理结果", e)
                self.set_status(f"处理结果异常: {e}")
            finally:
                _busy = False
                self._update_buttons()
        try:
            self.root.after(REFRESH_MS, self._drain_queue)
        except tk.TclError:
            pass

    def on_renew(self) -> None:
        global _lease_invalid
        lease = read_lease()
        if lease is None:
            _lease_invalid = True
            self.set_status("没有租约，请先重建")
            return
        self._start_action("renew", ["renew-report", str(lease), "--problem", PROBLEM], "正在续期...")

    def on_rebuild(self) -> None:
        if not messagebox.askyesno("确认重建", "重建会新建租约、累计时长归零（奖励点保留）。仅在租约失效时执行。继续？"):
            return
        self._start_action("rebuild", ["report", read_gap(), "--problem", PROBLEM], "正在重建租约...")

    def on_auto_start(self) -> None:
        global _auto_on, _auto_gen
        if _auto_on:
            return  # 按钮已灰化；托盘菜单若触发也静默忽略，不再弹窗
        _auto_on = True
        _auto_gen += 1
        self.var_auto.set("开启")
        self.set_status("自动续期已启动（每 60 秒）")
        self._auto_tick(_auto_gen)

    def boot_recover(self) -> None:
        """启动自愈：探活租约→失效则静默重建→成功后自动开续期。

        全程在后台线程+主线程队列里完成，不弹任何窗口、不抢焦点：
          - 租约有效    → 直接开启自动续期
          - 租约失效    → 自动重建租约，成功后写回并开启自动续期
          - 网络/服务抖动 → 退避重试，最多 BOOT_RETRY_MAX 次后停下等人工
          - 终态错误(task_closed/401/403) → 立即停止，绝不重试
        """
        self._boot_failures = 0
        self._start_action("boot_probe", ["renew-report", str(read_lease() or 0), "--problem", PROBLEM],
                           "启动自检: 正在探活租约...")

    def _boot_after_result(self, kind: str, ok: bool, msg: str) -> None:
        """处理自愈探活/重建结果，由 _drain_queue 调用（运行在主线程）。"""
        if ok:
            self._boot_failures = 0  # 一旦成功，清零退避计数
            self.set_status("启动自检: 租约有效，自动续期已开启" if kind == "boot_probe"
                            else "启动自检: 租约重建成功，自动续期已开启")
            self.on_auto_start()
            return
        # 终态错误（task_closed / 401 / 403 等）：重试永远无效，立即停止自愈
        if is_permanent_failure(msg):
            self.set_status("启动自检: 任务已关闭/无权续期，已停止自愈（重试无效）")
            append_log(f"启动自愈终止（终态错误）: {msg[:160]}")
            return
        if kind == "boot_probe":
            # 探活失败一律转重建，不再重试探活：
            # 失效租约的 renew 在服务端时而回 410、时而回 502，若把 502 当"临时抖动"
            # 去重试探活，就会一直拿同一个失效租约空转，永远走不到重建分支。
            # （本次"启动两次仍失败"正是此因：3 次重试全是 renew 同一失效租约。）
            self.set_status("启动自检: 租约不可用，正在自动重建")
            append_log(f"启动探活失败，转重建: {msg[:120]}")
            self._start_action("boot_rebuild", ["report", read_gap(), "--problem", PROBLEM],
                               "启动自检: 正在重建租约...")
            return
        if kind == "boot_rebuild":
            self._boot_retry("boot_rebuild", msg)

    def _boot_retry(self, kind: str, msg: str) -> None:
        """自愈失败后退避重试，超过上限则停止，留待人工处理。"""
        self._boot_failures = getattr(self, "_boot_failures", 0) + 1
        if self._boot_failures > BOOT_RETRY_MAX:
            self.set_status(f"启动自检: 连续 {self._boot_failures} 次失败，已暂停自动恢复: {msg[:60]}")
            append_log(f"启动自愈放弃: {msg[:120]}")
            return
        self.set_status(f"启动自检: 第 {self._boot_failures} 次失败，稍后重试: {msg[:50]}")
        args = (["renew-report", str(read_lease() or 0), "--problem", PROBLEM]
                if kind == "boot_probe" else ["report", read_gap(), "--problem", PROBLEM])
        delay = min(BOOT_RETRY_MS, 15000 * self._boot_failures)  # 15s→30s→45s，上限 60s

        def retry() -> None:
            self._start_action(kind, args, f"启动自检: 重试({self._boot_failures}/{BOOT_RETRY_MAX})...")

        try:
            self.root.after(delay, retry)
        except tk.TclError:
            pass

    def on_auto_stop(self, note: str = "自动续期已停止") -> None:
        global _auto_on, _auto_gen
        _auto_on = False
        _auto_gen += 1  # 作废上一代定时器，防止停止后残留timer重复续期
        self.var_auto.set("关闭")
        self.set_status(note)

    def _auto_tick(self, gen: int) -> None:
        """在主线程用 Tk 定时器调度；代际号防止启停切换后堆叠多个定时器。"""
        if not _auto_on or gen != _auto_gen:
            return
        if _lease_invalid:
            # 租约已失效：立刻停掉自动续期，避免每 60 秒拿失效租约空转刷 410。
            # 正确恢复动作是重建租约（会清零累计时长），交给用户确认后再做。
            self.on_auto_stop("租约已失效，自动续期已停止 → 请点【重建租约】")
            return
        try:
            self.root.after(INTERVAL * 1000, lambda: self._auto_tick(gen))
        except tk.TclError:
            return
        if _busy:  # 上一轮还没结束，跳过这一轮，避免并发请求
            return
        lease = read_lease()
        if lease is None:
            self.set_status("自动续期: 无租约，请点【重建租约】")
            return
        self._start_action("auto", ["renew-report", str(lease), "--problem", PROBLEM], "正在续期（自动）...")

    def _drain_commands(self) -> None:
        """消费托盘菜单投递的命令；任何异常都拦在这里，绝不让托盘线程崩掉。"""
        global _tray_stop
        while True:
            try:
                cmd = _CMD_QUEUE.get_nowait()
            except queue.Empty:
                break
            try:
                if cmd == "toggle":
                    self.toggle_window()
                elif cmd == "renew":
                    self.on_renew()
                elif cmd == "rebuild":
                    self.on_rebuild()
                elif cmd == "auto_start":
                    self.on_auto_start()
                elif cmd == "auto_stop":
                    self.on_auto_stop()
                elif cmd == "refresh":
                    self.refresh()
                elif cmd == "help":
                    self.show_help()
                elif cmd == "log":
                    self.open_log()
                elif cmd == "exit":
                    _tray_stop = True
                    if _tray_icon is not None:
                        try:
                            _tray_icon.stop()
                        except Exception as e:  # noqa: BLE001
                            log_exception("停止托盘", e)
                    append_log("面板退出（托盘菜单）")
                    self.root.destroy()
                    return
            except Exception as e:  # noqa: BLE001
                log_exception(f"托盘命令 {cmd}", e)
        try:
            self.root.after(200, self._drain_commands)
        except tk.TclError:
            pass

    def open_log(self) -> None:
        try:
            os.startfile(str(LOG))  # noqa: S606
        except OSError as e:
            messagebox.showerror("错误", str(e))

    def show_help(self) -> None:
        """使用说明窗口：每个按钮的作用、何时点、日志怎么看。"""
        if getattr(self, "_help_win", None) is not None:
            try:
                self._help_win.lift()
                return
            except tk.TclError:
                self._help_win = None
        win = tk.Toplevel(self.root)
        self._help_win = win
        win.title("帮助 / 使用说明")
        win.geometry("720x620+380+80")
        win.resizable(False, False)
        text = scrolledtext.ScrolledText(win, wrap="word", font=("Microsoft YaHei", 10))
        text.pack(fill="both", expand=True, padx=12, pady=12)
        text.insert("1.0", HELP_TEXT)
        text.configure(state="disabled")
        tk.Button(win, text="关闭", width=12, command=win.destroy).pack(pady=(0, 12))
        # 主窗口常驻隐藏（托盘模式），不能把它设为 transient master，否则帮助窗口也被隐藏
        win.attributes("-topmost", True)
        win.after(300, lambda: win.attributes("-topmost", False))
        win.protocol("WM_DELETE_WINDOW", lambda: (setattr(self, "_help_win", None), win.destroy()))
        win.deiconify()
        win.lift()

    def on_close(self) -> None:
        self.root.withdraw()
        append_log("面板收起到托盘（未退出）")


def _post_cmd(cmd: str) -> None:
    """托盘线程只投递命令，实际操作由 Tk 主线程完成。"""
    try:
        _CMD_QUEUE.put_nowait(cmd)
    except Exception as e:  # noqa: BLE001
        log_exception("投递托盘命令", e)


def _tray_setup(icon) -> None:  # noqa: ANN001
    icon.visible = True
    _tray_ready.set()


def _tray_run(icon) -> None:  # noqa: ANN001
    """托盘消息循环：异常必须拦住，否则 pystray 会隐藏图标并退出循环。"""
    try:
        icon.run(setup=_tray_setup)
    except Exception as e:  # noqa: BLE001
        log_exception("托盘消息循环", e)
    finally:
        _tray_ready.clear()
        append_log("托盘消息循环已退出")


def _make_tray_menu():  # noqa: ANN201
    import pystray
    return pystray.Menu(
        pystray.MenuItem("显示/隐藏面板", lambda: _post_cmd("toggle"), default=True),
        pystray.MenuItem("立即续期", lambda: _post_cmd("renew")),
        pystray.MenuItem("重建租约", lambda: _post_cmd("rebuild")),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("启动自动续期", lambda: _post_cmd("auto_start")),
        pystray.MenuItem("停止自动续期", lambda: _post_cmd("auto_stop")),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("帮助 / 使用说明", lambda: _post_cmd("help")),
        pystray.MenuItem("打开日志文件", lambda: _post_cmd("log")),
        pystray.MenuItem("退出", lambda: _post_cmd("exit")),
    )


def _start_tray() -> None:
    global _tray_icon, _tray_thread
    import pystray
    icon = pystray.Icon("GoldbachHeartbeat", make_tray_image(), _tray_title, _make_tray_menu())
    _tray_icon = icon
    _tray_thread = threading.Thread(target=_tray_run, args=(icon,), daemon=True, name="hb-tray")
    _tray_thread.start()


def _tray_watchdog() -> None:
    """托盘看门狗：线程意外退出则重建；定期重新注册图标防消失。"""
    global _tray_title
    while not _tray_stop:
        time.sleep(60)
        if _tray_stop:
            break
        try:
            if _tray_thread is None or not _tray_thread.is_alive():
                append_log("托盘线程意外退出，自动重建托盘图标")
                _start_tray()
                continue
            if not _tray_ready.wait(15):
                append_log("托盘未就绪，下一轮再检查")
                continue
            icon = _tray_icon
            if icon is not None:
                if icon.title != _tray_title:
                    icon.title = _tray_title
                # NIM_ADD 幂等：资源管理器刷新导致图标消失时重新注册
                icon._show()  # noqa: SLF001
        except Exception as e:  # noqa: BLE001
            log_exception("托盘看门狗", e)


def main() -> None:
    global _tray_stop, _lock_fd
    if not acquire_single_instance():
        r = tk.Tk()
        r.withdraw()
        messagebox.showinfo("Goldbach 心跳面板", "面板已经在运行（在系统托盘），请勿重复打开。")
        r.destroy()
        return

    root = tk.Tk()
    panel = Panel(root)
    _start_tray()
    threading.Thread(target=_tray_watchdog, daemon=True, name="hb-watchdog").start()
    write_status("托盘已启动（双击图标显示面板）")
    # 启动自愈：延后到事件循环开始后执行，静默探活→失效重建→自动续期
    try:
        root.after(1000, panel.boot_recover)
    except tk.TclError:
        pass
    try:
        root.mainloop()
    finally:
        _tray_stop = True
        if _tray_icon is not None:
            try:
                _tray_icon.stop()
            except Exception as e:  # noqa: BLE001
                log_exception("退出时停止托盘", e)
        if _lock_fd is not None:
            try:
                _lock_fd.close()
            except OSError:
                pass
            _lock_fd = None


if __name__ == "__main__":
    main()
