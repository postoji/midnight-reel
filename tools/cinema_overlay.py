"""Transparent desktop danmaku overlay for cinema companion mode.

The overlay only polls the local Private Rose backend for danmaku text. It does
not inspect, download, or proxy Bilibili media.
"""

from __future__ import annotations

import argparse
import json
import random
import time
import tkinter as tk
from dataclasses import dataclass
from typing import Iterable
from urllib.parse import urlencode
from urllib.request import Request, urlopen


POLL_SEC = 0.8
TRAVEL_SEC = 9.0
LANE_HEIGHT = 24
PLAYHEAD_BACK_SEC = 8.0
RECENT_LIVE_SEC = 180.0
BG = "#010203"
COLORS = {
    "user": "#fff4c7",
    "reply": "#ffb7d5",
    "scene": "#b9f7ff",
    "pregen": "#ffffff",
}


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _float_value(value: object, default: float = 0.0) -> float:
    try:
        return float(value or default)
    except (TypeError, ValueError):
        return default


def due_items(items: Iterable[dict], now_sec: float, seen: set[str], *,
              started_wall: float = 0.0) -> list[dict]:
    out: list[dict] = []
    for item in items:
        item_id = str(item.get("id") or "")
        if not item_id or item_id in seen:
            continue
        t_sec = _float_value(item.get("t_sec"), -1.0)
        if t_sec < 0:
            continue
        if t_sec > now_sec + 0.6:
            continue
        kind = str(item.get("kind") or "")
        created_at = _float_value(item.get("created_at"), 0.0)
        near_playhead = t_sec >= now_sec - PLAYHEAD_BACK_SEC
        fresh_live = kind != "pregen" and created_at >= max(0.0, started_wall - 3.0)
        if near_playhead or fresh_live:
            seen.add(item_id)
            out.append(item)
        elif t_sec < now_sec - PLAYHEAD_BACK_SEC:
            seen.add(item_id)
    return out


def item_color(kind: str) -> str:
    return COLORS.get(str(kind or ""), COLORS["pregen"])


@dataclass
class FlyingText:
    item_id: str
    text_id: int
    shadow_id: int
    start: float
    lane: int
    width: int


class OverlayApp:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.started = time.monotonic()
        self.started_wall = time.time()
        self.offset = max(0.0, float(args.offset or 0.0))
        self.paused = False
        self.pause_started = 0.0
        self.paused_total = 0.0
        self.seen: set[str] = set()
        self.flying: list[FlyingText] = []
        self.drag = (0, 0)
        self.sender_drag = (0, 0)

        self.root = tk.Tk()
        self.root.title("私有玫瑰悬浮弹幕")
        self.root.geometry(f"{args.width}x{args.height}+{args.x}+{args.y}")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg=BG)
        try:
            self.root.wm_attributes("-transparentcolor", BG)
            self.root.wm_attributes("-alpha", float(args.alpha))
        except tk.TclError:
            pass

        self.canvas = tk.Canvas(self.root, bg=BG, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<ButtonPress-1>", self._drag_start)
        self.canvas.bind("<B1-Motion>", self._drag_move)
        self.root.bind("<Escape>", lambda _e: self.root.destroy())
        self.root.bind("<space>", lambda _e: self.toggle_pause())
        self.root.bind("<Left>", lambda _e: self.seek(-10))
        self.root.bind("<Right>", lambda _e: self.seek(10))
        self.sender = self.create_sender_window()
        if args.click_through:
            self.root.after(200, self.enable_click_through)

    @property
    def current_time(self) -> float:
        base = self.pause_started if self.paused else time.monotonic()
        return max(0.0, self.offset + base - self.started - self.paused_total)

    def toggle_pause(self) -> None:
        if self.paused:
            self.paused_total += time.monotonic() - self.pause_started
            self.paused = False
        else:
            self.pause_started = time.monotonic()
            self.paused = True

    def seek(self, delta: float) -> None:
        self.offset = max(0.0, self.offset + delta)
        self.seen.clear()

    def _drag_start(self, event: tk.Event) -> None:
        self.drag = (event.x, event.y)

    def _drag_move(self, event: tk.Event) -> None:
        x = self.root.winfo_x() + event.x - self.drag[0]
        y = self.root.winfo_y() + event.y - self.drag[1]
        self.root.geometry(f"+{x}+{y}")

    def _sender_drag_start(self, event: tk.Event) -> None:
        self.sender_drag = (event.x_root, event.y_root)

    def _sender_drag_move(self, event: tk.Event) -> None:
        win = event.widget.winfo_toplevel()
        dx = event.x_root - self.sender_drag[0]
        dy = event.y_root - self.sender_drag[1]
        self.sender_drag = (event.x_root, event.y_root)
        win.geometry(f"+{win.winfo_x() + dx}+{win.winfo_y() + dy}")

    def enable_click_through(self) -> None:
        try:
            import win32con
            import win32gui

            hwnd = self.root.winfo_id()
            ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
            ex_style |= (
                win32con.WS_EX_LAYERED
                | win32con.WS_EX_TRANSPARENT
                | win32con.WS_EX_TOOLWINDOW
            )
            win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE, ex_style)
        except Exception:
            pass

    def fetch(self) -> list[dict]:
        now = self.current_time
        params = {
            "video_id": self.args.video_id,
            "session_id": self.args.session_id,
            "start": max(0.0, now - RECENT_LIVE_SEC),
            "end": now + 6,
        }
        url = self.args.host.rstrip("/") + "/api/cinema/overlay/danmaku?" + urlencode(params)
        try:
            with urlopen(url, timeout=3) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            return list(payload.get("items") or [])
        except Exception:
            return []

    def post_danmaku(self, text: str) -> bool:
        text = str(text or "").strip()
        if not text:
            return False
        payload = json.dumps({
            "video_id": self.args.video_id,
            "session_id": self.args.session_id,
            "t_sec": self.current_time,
            "text": text,
        }).encode("utf-8")
        url = self.args.host.rstrip("/") + "/api/cinema/overlay/send"
        req = Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            item = data.get("item") or {}
            if item:
                self.seen.add(str(item.get("id") or ""))
                self.add_item(item)
            return bool(data.get("ok"))
        except Exception:
            return False

    def create_sender_window(self) -> tk.Toplevel:
        win = tk.Toplevel(self.root)
        win.title("私有玫瑰发弹幕")
        win.geometry(f"520x76+{max(0, int(self.args.x))}+{max(0, int(self.args.y) + int(self.args.height) + 10)}")
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        try:
            win.wm_attributes("-alpha", 0.96)
        except tk.TclError:
            pass
        win.configure(bg="#4b3141")
        win.resizable(False, False)
        shell = tk.Frame(win, bg="#4b3141", padx=1, pady=1)
        shell.pack(fill="both", expand=True)
        panel = tk.Frame(shell, bg="#120e15", padx=10, pady=8)
        panel.pack(fill="both", expand=True)
        panel.bind("<ButtonPress-1>", self._sender_drag_start)
        panel.bind("<B1-Motion>", self._sender_drag_move)

        head = tk.Frame(panel, bg="#120e15")
        head.pack(fill="x")
        dot = tk.Label(head, text="●", bg="#120e15", fg="#ff7aaa", font=("Segoe UI", 8, "bold"))
        dot.pack(side="left")
        title = tk.Label(
            head, text="私有玫瑰", bg="#120e15", fg="#fff3f8",
            font=("Microsoft YaHei UI", 9, "bold")
        )
        title.pack(side="left", padx=(5, 0))
        status = tk.Label(
            head, text="Enter 发送", bg="#120e15", fg="#9d8a98",
            font=("Microsoft YaHei UI", 8)
        )
        status.pack(side="left", padx=(10, 0))
        close = tk.Label(
            head, text="×", bg="#120e15", fg="#d9c6d1",
            font=("Segoe UI", 13, "bold"), cursor="hand2"
        )
        close.pack(side="right")
        close.bind("<Button-1>", lambda _e: self.root.destroy())
        for node in (head, dot, title, status):
            node.bind("<ButtonPress-1>", self._sender_drag_start)
            node.bind("<B1-Motion>", self._sender_drag_move)

        row = tk.Frame(panel, bg="#120e15")
        row.pack(fill="x", pady=(6, 0))
        input_wrap = tk.Frame(row, bg="#3a2733", padx=1, pady=1)
        input_wrap.pack(side="left", fill="x", expand=True)
        entry = tk.Entry(
            input_wrap,
            bg="#201820",
            fg="#fff7fb",
            insertbackground="#fff7fb",
            relief="flat",
            font=("Microsoft YaHei UI", 10),
        )
        placeholder = "对这一幕说点什么..."
        entry.insert(0, placeholder)
        entry.configure(fg="#7f6d7a")
        entry.pack(side="left", fill="x", expand=True, ipady=6, padx=9)

        def clear_placeholder(_event=None) -> None:
            if entry.get() == placeholder:
                entry.delete(0, "end")
                entry.configure(fg="#fff7fb")

        def typed_text() -> str:
            text = entry.get()
            if text == placeholder:
                return ""
            return text.strip()

        def restore_placeholder(_event=None) -> None:
            if not entry.get().strip():
                entry.delete(0, "end")
                entry.insert(0, placeholder)
                entry.configure(fg="#7f6d7a")

        entry.bind("<FocusIn>", clear_placeholder)
        entry.bind("<KeyPress>", clear_placeholder)
        entry.bind("<FocusOut>", restore_placeholder)

        send_btn = tk.Label(
            row, text="发送", bg="#ff80ab", fg="#220713",
            font=("Microsoft YaHei UI", 9, "bold"), padx=14, pady=7,
            cursor="hand2"
        )
        send_btn.pack(side="left", padx=(8, 0))

        def send() -> None:
            text = typed_text()
            if not text:
                entry.focus_set()
                clear_placeholder()
                return
            if self.post_danmaku(text):
                entry.delete(0, "end")
                status.configure(text="已发送", fg="#9ef0b2")
                input_wrap.configure(bg="#35513d")
                win.after(500, lambda: status.configure(text="Enter 发送", fg="#9d8a98"))
                win.after(260, lambda: input_wrap.configure(bg="#3a2733"))
                restore_placeholder()
            else:
                status.configure(text="没发出去", fg="#ff9ab1")
                input_wrap.configure(bg="#693247")
                win.after(900, lambda: status.configure(text="Enter 发送", fg="#9d8a98"))
                win.after(420, lambda: input_wrap.configure(bg="#3a2733"))

        send_btn.bind("<Button-1>", lambda _e: send())
        entry.bind("<Return>", lambda _e: send())
        win.protocol("WM_DELETE_WINDOW", self.root.destroy)
        return win

    def add_item(self, item: dict) -> None:
        text = str(item.get("text") or "").strip()
        if not text:
            return
        width = self.canvas.winfo_width() or int(self.args.width)
        height = self.canvas.winfo_height() or int(self.args.height)
        lanes = max(1, height // LANE_HEIGHT)
        lane = random.randrange(lanes)
        y = 17 + lane * LANE_HEIGHT
        x = width + random.randint(10, 90)
        font = ("Microsoft YaHei UI", int(self.args.font_size), "bold")
        shadow = self.canvas.create_text(x + 1, y + 1, text=text, fill="#1b0d18", font=font, anchor="w")
        text_id = self.canvas.create_text(
            x, y, text=text, fill=item_color(str(item.get("kind") or "")), font=font, anchor="w"
        )
        bbox = self.canvas.bbox(text_id) or (0, 0, 260, 30)
        item_width = max(80, bbox[2] - bbox[0])
        self.flying.append(FlyingText(str(item.get("id")), text_id, shadow, time.monotonic(), lane, item_width))

    def poll_loop(self) -> None:
        if not self.paused:
            for item in due_items(self.fetch(), self.current_time, self.seen,
                                  started_wall=self.started_wall):
                self.add_item(item)
        self.root.after(int(POLL_SEC * 1000), self.poll_loop)

    def render_loop(self) -> None:
        width = self.canvas.winfo_width() or int(self.args.width)
        next_flying: list[FlyingText] = []
        now = time.monotonic()
        for text in self.flying:
            age = 0.0 if self.paused else now - text.start
            progress = clamp(age / TRAVEL_SEC, 0.0, 1.4)
            x = width - progress * (width + text.width + 80)
            y = 17 + text.lane * LANE_HEIGHT
            self.canvas.coords(text.shadow_id, x + 1, y + 1)
            self.canvas.coords(text.text_id, x, y)
            if x + text.width > -40:
                next_flying.append(text)
            else:
                self.canvas.delete(text.shadow_id)
                self.canvas.delete(text.text_id)
        self.flying = next_flying
        self.root.after(33, self.render_loop)

    def run(self) -> None:
        self.poll_loop()
        self.render_loop()
        self.root.mainloop()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="http://127.0.0.1:8080")
    parser.add_argument("--video-id", required=True)
    parser.add_argument("--session-id", default="")
    parser.add_argument("--offset", type=float, default=0.0)
    parser.add_argument("--x", type=int, default=80)
    parser.add_argument("--y", type=int, default=80)
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=110)
    parser.add_argument("--font-size", type=int, default=18)
    parser.add_argument("--alpha", type=float, default=0.86)
    parser.add_argument("--click-through", action="store_true")
    return parser.parse_args()


if __name__ == "__main__":
    OverlayApp(parse_args()).run()
