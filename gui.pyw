#!/usr/bin/env pythonw
"""OW Tracker - one-click GUI with a screen-scan button."""
import asyncio
import json
import os
import queue
import re
import sys
import threading
import tkinter as tk
from tkinter import scrolledtext, messagebox, ttk
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_DIR))
os.environ.setdefault("OW_DB_PATH", str(PROJECT_DIR / "data" / "ow_stats.db"))

from api import extract_hero_stats
from database import (
    init_db, get_players, save_game_log, get_recent_games, update_game_log, delete_game_log,
    get_snapshots, get_rank_history, get_map_stats,
)
import display as disp
import screen_reader as sr
import tracker
from tracker import track_all_players

# Rich can't detect a real terminal size behind the QueueWriter redirect below
# and falls back to ~80 columns, which mangles wide tables (truncated hero
# names, elided damage/healing numbers). This process is GUI-only - it never
# prints to a real terminal - so a fixed wide console width is always safe.
disp.console.width = 200
tracker.console.width = 200

DEFAULT_PLAYER = "CptEnfuego-1359"
MAP_CHOICES = sorted({sr._normalize_map(m) for m in sr.KNOWN_MAPS})


def select_region_gui(root):
    """Full-screen drag-to-select overlay. Returns an absolute-pixel
    {left, top, width, height} dict for the box the user drags out, or
    None if they cancel (Esc) or draw nothing."""
    overlay = tk.Toplevel(root)
    overlay.attributes("-fullscreen", True)
    overlay.attributes("-alpha", 0.35)
    overlay.attributes("-topmost", True)
    overlay.configure(bg="black")
    overlay.config(cursor="cross")

    canvas = tk.Canvas(overlay, bg="black", highlightthickness=0)
    canvas.pack(fill="both", expand=True)
    canvas.create_text(
        canvas.winfo_screenwidth() // 2, 30,
        text="Drag a box around the loading/result banner area  •  Esc to cancel",
        fill="white", font=("Consolas", 12),
    )

    start = {}
    rect_id = {"id": None}
    result = {}

    def on_press(e):
        start["x"], start["y"] = e.x, e.y
        rect_id["id"] = canvas.create_rectangle(e.x, e.y, e.x, e.y, outline="#f39c12", width=2)

    def on_drag(e):
        if rect_id["id"] is not None:
            canvas.coords(rect_id["id"], start["x"], start["y"], e.x, e.y)

    def on_release(e):
        x0, y0 = start.get("x", e.x), start.get("y", e.y)
        left, top = min(x0, e.x), min(y0, e.y)
        width, height = abs(e.x - x0), abs(e.y - y0)
        if width > 5 and height > 5:
            result.update(left=left, top=top, width=width, height=height)
        overlay.destroy()

    def on_escape(_e):
        overlay.destroy()

    canvas.bind("<ButtonPress-1>", on_press)
    canvas.bind("<B1-Motion>", on_drag)
    canvas.bind("<ButtonRelease-1>", on_release)
    overlay.bind("<Escape>", on_escape)

    overlay.grab_set()
    overlay.wait_window()
    return result or None

# The Stats tab renders each of these with real ttk widgets (see
# _fetch_stat/_render_stat) rather than dumping Rich console text.
STAT_NAMES = ["Overview", "Top Heroes", "Rank History", "Map Stats", "Recent Games"]

# Blizzard's career page only ever shows the *current competitive season's*
# stats for competitive - there's no lifetime/all-time competitive view to
# scrape (confirmed via the page's own data-latestHeroStatRankSeasonOW2 tag
# and its own "all-heroes" aggregate total). Quickplay has no season concept
# and is genuinely career-cumulative. Only "Top Heroes" uses this dropdown
# (see _fetch_stat).
MODE_CHOICES = ["Competitive (Current Season)", "Quick Play (Career)"]

# --- Visual style: flat, dark "web app" look ---
BG = "#1a1d23"         # window background
CARD_BG = "#242832"    # panel background
SURFACE = "#2c313c"    # inputs, secondary buttons, table headers
SURFACE_HOVER = "#383e4b"
BORDER = "#383e4b"
TEXT = "#e5e7eb"
MUTED = "#8b93a3"
LOG_BG = "#15171c"     # output panel background
LOG_TEXT = "#d3d7de"

ACCENT = "#3b82f6"
ACCENT_HOVER = "#2563eb"
SUCCESS = "#22c55e"
SUCCESS_HOVER = "#16a34a"
DANGER = "#ef4444"
DANGER_HOVER = "#dc2626"
WARNING = "#f59e0b"
WARNING_HOVER = "#d97706"
PURPLE = "#a78bfa"
PURPLE_HOVER = "#8b5cf6"
TEAL = "#2dd4bf"
TEAL_HOVER = "#14b8a6"

FONT = ("Segoe UI", 10)
FONT_BOLD = ("Segoe UI", 10, "bold")
MONO_FONT = ("Consolas", 9)

BUTTON_COLORS = {
    "Accent": (ACCENT, ACCENT_HOVER),
    "Success": (SUCCESS, SUCCESS_HOVER),
    "Danger": (DANGER, DANGER_HOVER),
    "Warning": (WARNING, WARNING_HOVER),
    "Purple": (PURPLE, PURPLE_HOVER),
    "Teal": (TEAL, TEAL_HOVER),
}


def _init_styles(style: ttk.Style):
    """Flat ttk styles (buttons, tabs, entries, combos) for a dark web-app
    look - replaces the OS-native chrome."""
    style.theme_use("clam")

    for name, (color, hover) in BUTTON_COLORS.items():
        style.configure(
            f"{name}.TButton", background=color, foreground="#0e1014",
            font=FONT_BOLD, padding=(14, 8), borderwidth=0, focuscolor="",
        )
        style.map(
            f"{name}.TButton",
            background=[("active", hover), ("disabled", SURFACE)],
            foreground=[("disabled", MUTED)],
        )

    style.configure(
        "Secondary.TButton", background=SURFACE, foreground=TEXT,
        font=FONT, padding=(14, 8), borderwidth=0, focuscolor="",
    )
    style.map("Secondary.TButton", background=[("active", SURFACE_HOVER)])

    style.configure("TNotebook", background=BG, borderwidth=0)
    style.configure(
        "TNotebook.Tab", background=SURFACE, foreground=MUTED,
        font=FONT_BOLD, padding=(20, 10), borderwidth=0,
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", CARD_BG)],
        foreground=[("selected", TEXT)],
    )

    style.configure(
        "TEntry", fieldbackground=SURFACE, foreground=TEXT, insertcolor=TEXT,
        bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER, padding=6,
    )
    style.configure(
        "TCombobox", fieldbackground=SURFACE, foreground=TEXT,
        background=SURFACE, bordercolor=BORDER, arrowcolor=MUTED, padding=5,
    )
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", SURFACE), ("disabled", BG)],
        foreground=[("readonly", TEXT)],
        selectbackground=[("readonly", SURFACE)],
        selectforeground=[("readonly", TEXT)],
    )
    style.configure(
        "TCombobox", selectbackground=SURFACE, selectforeground=TEXT,
    )

    style.configure(
        "Treeview", background=CARD_BG, fieldbackground=CARD_BG, foreground=TEXT,
        rowheight=26, borderwidth=0, font=FONT,
    )
    style.configure(
        "Treeview.Heading", background=SURFACE, foreground=TEXT,
        font=FONT_BOLD, relief="flat", padding=(6, 6),
    )
    style.map(
        "Treeview.Heading", background=[("active", SURFACE_HOVER)],
    )
    style.map(
        "Treeview", background=[("selected", ACCENT)], foreground=[("selected", "white")],
    )
    style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])

    style.configure(
        "Vertical.TScrollbar", background=SURFACE, troughcolor=BG,
        bordercolor=BG, arrowcolor=MUTED, relief="flat",
    )
    style.map("Vertical.TScrollbar", background=[("active", SURFACE_HOVER)])
    style.configure(
        "Horizontal.TScrollbar", background=SURFACE, troughcolor=BG,
        bordercolor=BG, arrowcolor=MUTED, relief="flat",
    )
    style.map("Horizontal.TScrollbar", background=[("active", SURFACE_HOVER)])


def _card(parent, **kw):
    """A raised panel with a subtle border - stands in for a webapp 'card'."""
    kw.setdefault("bg", CARD_BG)
    kw.setdefault("highlightbackground", BORDER)
    kw.setdefault("highlightthickness", 1)
    return tk.Frame(parent, **kw)


def _label(parent, bg=CARD_BG, fg=TEXT, bold=False, font=None, **kw):
    return tk.Label(parent, bg=bg, fg=fg, font=font or (FONT_BOLD if bold else FONT), **kw)


def _played_heroes(heroes):
    """Drop heroes with no recorded playtime, same filter display.py uses."""
    return [h for h in heroes if h["time_played_seconds"] > 0 or h.get("games_played", 0) > 0]


RANK_HEX_COLORS = {
    "bronze": "#b06a3a", "silver": "#8a94a3", "gold": "#c99a1e",
    "platinum": "#189aa6", "diamond": "#3f8fd1", "master": "#d4a72c",
    "grandmaster": "#c9821f", "champion": "#a34fd1",
}


def _rank_hex(division: str | None) -> str:
    if not division:
        return MUTED
    return RANK_HEX_COLORS.get(division.lower(), TEXT)


def _treeview(parent, columns, height=10):
    """columns: list of (key, heading, width, anchor). Returns (frame, tree)
    with the tree already gridded alongside its own scrollbar."""
    frame = tk.Frame(parent, bg=CARD_BG)
    tree = ttk.Treeview(
        frame, columns=[c[0] for c in columns], show="headings", height=height,
    )
    for key, heading, width, anchor in columns:
        tree.heading(key, text=heading)
        tree.column(key, width=width, anchor=anchor, stretch=True)
    vsb = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=vsb.set)
    tree.grid(row=0, column=0, sticky="nsew")
    vsb.grid(row=0, column=1, sticky="ns")
    frame.rowconfigure(0, weight=1)
    frame.columnconfigure(0, weight=1)
    tree.tag_configure("win", foreground=SUCCESS)
    tree.tag_configure("loss", foreground=DANGER)
    tree.tag_configure("draw", foreground=WARNING)
    tree.tag_configure("good", foreground=SUCCESS)
    tree.tag_configure("bad", foreground=DANGER)
    tree.tag_configure("mid", foreground=WARNING)
    for div, color in RANK_HEX_COLORS.items():
        tree.tag_configure(f"rank_{div}", foreground=color)
    return frame, tree


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


class QueueWriter:
    """Redirect target for sys.stdout while a background task runs.

    Rich's Console caches color-system detection from the process's real
    stdout at import time, and that caching outlives redirecting stdout to
    this object - so plain console.print() markup calls (tracker.py,
    watcher.py, some display.py warnings) can still bake in literal ANSI
    codes here even though this isn't a real terminal. Strip them so the
    Tkinter log shows plain text instead of raw escape sequences.
    """

    def __init__(self, q):
        self.q = q

    def write(self, text):
        text = _ANSI_ESCAPE_RE.sub("", text)
        if text.strip():
            self.q.put(text)

    def flush(self):
        pass

    def isatty(self):
        return False


async def _resolve(reader, battletag):
    players = await get_players()
    row = next((p for p in players if p["battletag"] == battletag), None)
    if not row:
        raise RuntimeError(f"Player {battletag!r} not found. Add them first with the 'add' command.")
    reader.player_id = row["id"]
    print(f"[OK] Watching for {battletag} (id={reader.player_id})")


class App:
    def __init__(self, root):
        self.root = root
        root.title("OW Tracker")
        root.geometry("1320x560")
        root.configure(bg=BG)

        style = ttk.Style()
        _init_styles(style)

        self.notebook = ttk.Notebook(root)
        self.notebook.pack(fill="both", expand=True)
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)

        tracker_tab = tk.Frame(self.notebook, bg=BG)
        self.stats_tab = tk.Frame(self.notebook, bg=BG)
        self.notebook.add(tracker_tab, text="Tracker")
        self.notebook.add(self.stats_tab, text="Stats")

        frame = tk.Frame(tracker_tab, padx=16, pady=16, bg=BG)
        frame.pack(fill="both", expand=True)

        toolbar = _card(frame, padx=14, pady=12)
        toolbar.grid(row=0, column=0, columnspan=7, sticky="ew")

        _label(toolbar, text="Player (BattleTag)", bold=True).grid(row=0, column=0, sticky="w")
        self.player_var = tk.StringVar(value=DEFAULT_PLAYER)
        ttk.Entry(toolbar, textvariable=self.player_var, width=26).grid(
            row=1, column=0, sticky="w", pady=(4, 0)
        )

        self.scan_btn = ttk.Button(
            toolbar, text="Scan Screen", command=self.toggle_scan, style="Warning.TButton",
        )
        self.scan_btn.grid(row=1, column=1, padx=(10, 0))

        self.history_btn = ttk.Button(
            toolbar, text="Scan History", command=self.scan_history_now, style="Purple.TButton",
        )
        self.history_btn.grid(row=1, column=2, padx=(8, 0))

        self.snapshot_btn = ttk.Button(
            toolbar, text="Retake Snapshot", command=self.retake_snapshot, style="Success.TButton",
        )
        self.snapshot_btn.grid(row=1, column=3, padx=(8, 0))

        self.region_btn = ttk.Button(
            toolbar, text="Set Scan Box", command=self.set_scan_region, style="Teal.TButton",
        )
        self.region_btn.grid(row=1, column=4, padx=(8, 0))

        self.edit_btn = ttk.Button(
            toolbar, text="Edit Games", command=self.edit_games_dialog, style="Accent.TButton",
        )
        self.edit_btn.grid(row=1, column=5, padx=(8, 0))

        self.status_var = tk.StringVar(value="Idle")
        _label(frame, textvariable=self.status_var, bg=BG, fg=MUTED).grid(
            row=1, column=0, columnspan=7, sticky="w", pady=(10, 6)
        )

        log_card = _card(frame)
        log_card.grid(row=2, column=0, columnspan=7, sticky="nsew")
        log_card.rowconfigure(0, weight=1)
        log_card.columnconfigure(0, weight=1)

        self.log = scrolledtext.ScrolledText(
            log_card, height=22, state="disabled", bg=LOG_BG, fg=LOG_TEXT,
            font=MONO_FONT, wrap="none", bd=0, highlightthickness=0,
        )
        self.log.grid(row=0, column=0, sticky="nsew", padx=1, pady=1)
        h_scroll = tk.Scrollbar(
            log_card, orient="horizontal", command=self.log.xview,
            bg=SURFACE, troughcolor=BG, activebackground=SURFACE_HOVER,
            highlightthickness=0, bd=0,
        )
        h_scroll.grid(row=1, column=0, sticky="ew")
        self.log.configure(xscrollcommand=h_scroll.set)
        frame.rowconfigure(2, weight=1)
        frame.columnconfigure(0, weight=1)

        self._build_stats_tab(self.stats_tab)

        self.q = queue.Queue()
        self.scanning = False
        self.stop_event = None
        self.thread = None
        self._orig_stdout = sys.stdout
        self._stdout_lock = threading.Lock()
        self._stats_players_loaded = False

        self.root.after(150, self._drain_queue)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def _log(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text.rstrip("\n") + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _drain_queue(self):
        try:
            while True:
                self._log(self.q.get_nowait())
        except queue.Empty:
            pass
        self.root.after(150, self._drain_queue)

    def _build_stats_tab(self, tab):
        frame = tk.Frame(tab, padx=16, pady=16, bg=BG)
        frame.pack(fill="both", expand=True)

        toolbar = _card(frame, padx=14, pady=12)
        toolbar.grid(row=0, column=0, sticky="ew")

        _label(toolbar, text="Player", bold=True).grid(row=0, column=0, sticky="w")
        self.stats_player_var = tk.StringVar()
        self.stats_player_combo = ttk.Combobox(
            toolbar, textvariable=self.stats_player_var, state="readonly", width=24,
        )
        self.stats_player_combo.grid(row=1, column=0, sticky="w", pady=(4, 0))

        _label(toolbar, text="Stat", bold=True).grid(row=0, column=1, sticky="w", padx=(14, 0))
        self.stats_stat_var = tk.StringVar(value=STAT_NAMES[0])
        ttk.Combobox(
            toolbar, textvariable=self.stats_stat_var, values=STAT_NAMES,
            state="readonly", width=18,
        ).grid(row=1, column=1, sticky="w", padx=(14, 0), pady=(4, 0))

        _label(toolbar, text="Mode", bold=True).grid(row=0, column=2, sticky="w", padx=(14, 0))
        self.stats_mode_var = tk.StringVar(value=MODE_CHOICES[0])
        ttk.Combobox(
            toolbar, textvariable=self.stats_mode_var, values=MODE_CHOICES,
            state="readonly", width=22,
        ).grid(row=1, column=2, sticky="w", padx=(14, 0), pady=(4, 0))

        self.stats_show_btn = ttk.Button(
            toolbar, text="Show", command=self.show_stat_tab, style="Accent.TButton",
        )
        self.stats_show_btn.grid(row=1, column=3, padx=(14, 0), pady=(4, 0))

        # Scrollable card of real widgets (labels + Treeviews) that gets
        # cleared and rebuilt per stat, instead of a monospace text dump.
        output_card = _card(frame)
        output_card.grid(row=1, column=0, sticky="nsew", pady=(12, 0))
        output_card.rowconfigure(0, weight=1)
        output_card.columnconfigure(0, weight=1)

        canvas = tk.Canvas(output_card, bg=CARD_BG, highlightthickness=0)
        vsb = ttk.Scrollbar(output_card, orient="vertical", command=canvas.yview)
        self.stats_inner = tk.Frame(canvas, bg=CARD_BG)
        self.stats_inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas_window = canvas.create_window((0, 0), window=self.stats_inner, anchor="nw")
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(canvas_window, width=e.width))
        canvas.configure(yscrollcommand=vsb.set)
        canvas.grid(row=0, column=0, sticky="nsew", padx=1, pady=1)
        vsb.grid(row=0, column=1, sticky="ns")

        frame.rowconfigure(1, weight=1)
        frame.columnconfigure(0, weight=1)

        self._stats_set_placeholder("Pick a player and stat, then click Show.")

    def _clear_stats_container(self):
        for w in self.stats_inner.winfo_children():
            w.destroy()

    def _stats_set_placeholder(self, text, fg=MUTED):
        self._clear_stats_container()
        _label(self.stats_inner, text=text, fg=fg).pack(anchor="w", padx=14, pady=20)

    def _stats_section(self, text):
        _label(self.stats_inner, text=text, bold=True).pack(anchor="w", padx=14, pady=(16, 6))

    def _on_tab_changed(self, _event):
        if self.notebook.select() == str(self.stats_tab):
            self._refresh_stats_players()

    def _refresh_stats_players(self):
        try:
            players = asyncio.run(get_players())
        except Exception as e:
            self._stats_set_placeholder(f"Could not load players: {e}", fg=DANGER)
            return
        tags = [p["battletag"] for p in players]
        current = self.stats_player_var.get()
        self.stats_player_combo.configure(values=tags)
        if current in tags:
            self.stats_player_var.set(current)
        elif tags:
            self.stats_player_var.set(tags[0])
        self._stats_players_loaded = True

    def show_stat_tab(self):
        battletag = self.stats_player_var.get().strip()
        if not battletag:
            messagebox.showwarning("OW Tracker", "No player selected. Use the CLI 'add' command first.")
            return
        stat_label = self.stats_stat_var.get()
        mode_label = self.stats_mode_var.get()
        mode = "competitive" if mode_label == "Competitive (Current Season)" else "quickplay"
        self._stats_set_placeholder(f"Loading {stat_label} for {battletag}...")
        threading.Thread(target=self._run_stat, args=(battletag, stat_label, mode), daemon=True).start()

    def toggle_scan(self):
        self.stop_scan() if self.scanning else self.start_scan()

    def start_scan(self):
        player = self.player_var.get().strip()
        if not player:
            messagebox.showwarning("OW Tracker", "Enter a BattleTag first.")
            return
        self.scanning = True
        self.scan_btn.configure(text="Stop Scan", style="Danger.TButton")
        self.status_var.set(f"Scanning for {player}...")
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run_scan, args=(player, self.stop_event), daemon=True)
        self.thread.start()

    def stop_scan(self):
        if self.stop_event:
            self.stop_event.set()
        self.scanning = False
        self.scan_btn.configure(text="Scan Screen", style="Warning.TButton")
        self.status_var.set("Stopped")

    def _run_scan(self, player, stop_event):
        with self._stdout_lock:
            sys.stdout = QueueWriter(self.q)
            try:
                asyncio.run(self._scan_loop(player, stop_event))
            except Exception as e:
                self.q.put(f"[ERROR] {e}")
            finally:
                sys.stdout = self._orig_stdout
        self.root.after(0, self._on_scan_ended)

    async def _scan_loop(self, player, stop_event):
        await init_db()
        reader = sr.ScreenReader(player)
        await _resolve(reader, player)
        print(f"[screen_reader] Watching screen every {sr.POLL_INTERVAL}s. Click 'Stop Scan' to stop.")
        prev_map, prev_result, prev_logged = None, None, reader._last_logged
        while not stop_event.is_set():
            try:
                await reader.tick()

                if reader._map_candidate and reader._map_candidate != prev_map:
                    print(f"[scan] map detected: {reader._map_candidate}")
                prev_map = reader._map_candidate

                if reader._result_candidate and reader._result_candidate != prev_result:
                    print(f"[scan] result detected: {reader._result_candidate.upper()}")
                prev_result = reader._result_candidate

                if reader._last_logged != prev_logged:
                    prev_logged = reader._last_logged
                    self._notify("Match logged", f"{player}: match saved to game log.")
            except Exception as e:
                print(f"[WARN] tick error: {e}")
            await asyncio.sleep(sr.POLL_INTERVAL)
        print("[screen_reader] Stopped.")

    def _notify(self, title, message):
        self.root.after(0, lambda: messagebox.showinfo(title, message))

    def _on_scan_ended(self):
        if self.scanning:
            self.stop_scan()

    def scan_history_now(self):
        player = self.player_var.get().strip()
        if not player:
            messagebox.showwarning("OW Tracker", "Enter a BattleTag first.")
            return
        self.history_btn.configure(state="disabled")
        self.status_var.set("Scanning History/Replays screen...")
        self._log(f">>> Scan History — {player}")
        # Hide our own window first - it's on top of the game to be clickable,
        # and would otherwise occlude the very rows we're trying to capture.
        self.root.withdraw()
        self.root.after(200, self._start_history_scan, player)

    def _start_history_scan(self, player):
        threading.Thread(target=self._run_history_scan, args=(player,), daemon=True).start()

    def _run_history_scan(self, player):
        rows = None
        try:
            rows = asyncio.run(self._do_history_scan(player))
        except Exception as e:
            self.q.put(f"[ERROR] {e}")
        self.root.after(0, self._on_history_scanned, player, rows)

    async def _do_history_scan(self, player):
        await init_db()
        return await sr.scan_history_screen(player)

    def _on_history_scanned(self, player, rows):
        self.root.deiconify()
        self.history_btn.configure(state="normal")
        self.status_var.set("Idle")
        if rows is None:
            return
        if not rows:
            messagebox.showinfo(
                "OW Tracker",
                "No matches recognized on screen.\n"
                "Make sure the game's History / Replays list is visible and try again.",
            )
            return
        self._log(f"[history] Found {len(rows)} match row(s) on screen.")
        self._open_history_review(player, rows)

    def _open_history_review(self, player, rows):
        dialog = tk.Toplevel(self.root)
        dialog.title("Scan History Results")
        dialog.configure(bg=BG)
        dialog.resizable(False, True)
        dialog.transient(self.root)
        dialog.grab_set()

        _label(
            dialog, bg=BG,
            text=f"Found {len(rows)} match(es) for {player}. Uncheck any already logged, then Log Selected.",
            wraplength=420, justify="left",
        ).pack(padx=14, pady=(14, 6), anchor="w")

        mode_row = tk.Frame(dialog, bg=BG)
        mode_row.pack(fill="x", padx=14, pady=(0, 8))
        _label(mode_row, bg=BG, text="Mode for all selected:").pack(side="left")
        mode_var = tk.StringVar(value="competitive")
        ttk.Combobox(
            mode_row, textvariable=mode_var, values=["competitive", "quickplay"],
            state="readonly", width=14,
        ).pack(side="left", padx=(6, 0))

        list_card = _card(dialog)
        list_card.pack(fill="both", expand=True, padx=14)
        canvas = tk.Canvas(list_card, bg=CARD_BG, height=260, width=420, highlightthickness=0)
        v_scroll = tk.Scrollbar(
            list_card, orient="vertical", command=canvas.yview,
            bg=SURFACE, troughcolor=BG, activebackground=SURFACE_HOVER,
            highlightthickness=0, bd=0,
        )
        rows_frame = tk.Frame(canvas, bg=CARD_BG)
        rows_frame.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=rows_frame, anchor="nw")
        canvas.configure(yscrollcommand=v_scroll.set)
        canvas.pack(side="left", fill="both", expand=True)
        v_scroll.pack(side="right", fill="y")

        check_vars = []
        for row in rows:
            var = tk.BooleanVar(value=not row.get("likely_duplicate"))
            check_vars.append(var)
            label = f"{row['map']} — {row['result'].upper()}"
            if row.get("likely_duplicate"):
                label += "  (looks already logged)"
            tk.Checkbutton(
                rows_frame, text=label, variable=var, anchor="w", bg=CARD_BG, fg=TEXT, font=FONT,
                selectcolor=SURFACE, activebackground=CARD_BG, activeforeground=TEXT,
                highlightthickness=0,
            ).pack(fill="x", padx=4)

        btn_row = tk.Frame(dialog, bg=BG)
        btn_row.pack(fill="x", padx=14, pady=14)

        def on_log_selected():
            selected = [r for r, v in zip(rows, check_vars) if v.get()]
            if not selected:
                messagebox.showwarning("OW Tracker", "No rows selected.")
                return
            mode = mode_var.get()
            dialog.destroy()
            self._log(f">>> Logging {len(selected)} match(es) from history for {player} ({mode})")
            threading.Thread(target=self._run_log_history, args=(player, mode, selected), daemon=True).start()

        ttk.Button(
            btn_row, text="Log Selected", command=on_log_selected, style="Purple.TButton",
        ).pack(side="left")
        ttk.Button(
            btn_row, text="Cancel", command=dialog.destroy, style="Secondary.TButton",
        ).pack(side="left", padx=(8, 0))

    def _run_log_history(self, player, mode, selected):
        try:
            count = asyncio.run(self._log_history_rows(player, mode, selected))
        except Exception as e:
            self.q.put(f"[ERROR] {e}")
            return
        self.q.put(f"[history] Logged {count} match(es) for {player}.")
        self._notify("OW Tracker", f"Logged {count} match(es) from history for {player}.")

    async def _log_history_rows(self, player, mode, selected):
        await init_db()
        players = await get_players()
        match = next((p for p in players if p["battletag"] == player), None)
        if not match:
            raise RuntimeError(f"Player {player!r} not found.")
        count = 0
        for row in selected:
            await save_game_log(match["id"], row["map"], row["result"], None, mode, [], None)
            count += 1
        return count

    def retake_snapshot(self):
        player = self.player_var.get().strip()
        if not player:
            messagebox.showwarning("OW Tracker", "Enter a BattleTag first.")
            return
        self.snapshot_btn.configure(state="disabled")
        self.status_var.set(f"Taking snapshot for {player}...")
        self._log(f">>> Retake Snapshot — {player}")
        threading.Thread(target=self._run_snapshot, args=(player,), daemon=True).start()

    def _run_snapshot(self, player):
        with self._stdout_lock:
            sys.stdout = QueueWriter(self.q)
            try:
                asyncio.run(self._do_snapshot(player))
            except Exception as e:
                self.q.put(f"[ERROR] {e}")
            finally:
                sys.stdout = self._orig_stdout
        self.root.after(0, self._on_snapshot_ended)

    async def _do_snapshot(self, player):
        await init_db()
        await track_all_players([player])

    def _on_snapshot_ended(self):
        self.snapshot_btn.configure(state="normal")
        self.status_var.set("Idle")

    def set_scan_region(self):
        self.region_btn.configure(state="disabled")
        self.status_var.set("Draw a box around the loading/result banner area...")
        # Hide our own window first so it isn't part of what gets boxed.
        self.root.withdraw()
        self.root.after(200, self._do_set_scan_region)

    def _do_set_scan_region(self):
        region = select_region_gui(self.root)
        self.root.deiconify()
        self.region_btn.configure(state="normal")
        if region:
            sr.save_scan_region(region)
            self._log(f"[scan-box] Saved: {region}")
            self.status_var.set("Scan box saved.")
        else:
            self.status_var.set("Scan box unchanged (cancelled).")

    def edit_games_dialog(self):
        player = self.player_var.get().strip()
        if not player:
            messagebox.showwarning("OW Tracker", "Enter a BattleTag first.")
            return
        try:
            rows = asyncio.run(self._load_recent_games(player))
        except Exception as e:
            messagebox.showerror("OW Tracker", f"Could not load games: {e}")
            return
        if not rows:
            messagebox.showinfo("OW Tracker", "No game logs yet for this player.")
            return
        self._open_edit_games(player, rows)

    async def _load_recent_games(self, player):
        await init_db()
        return await get_recent_games(player, limit=50)

    def _open_edit_games(self, player, rows):
        dialog = tk.Toplevel(self.root)
        dialog.title("Edit Game Results")
        dialog.configure(bg=BG)
        dialog.resizable(False, True)
        dialog.transient(self.root)
        dialog.grab_set()

        _label(
            dialog, bg=BG,
            text=f"Games for {player}, most recent first. Edit map/result, then Save.",
        ).pack(padx=14, pady=(14, 8), anchor="w")

        list_card = _card(dialog)
        list_card.pack(fill="both", expand=True, padx=14)
        canvas = tk.Canvas(list_card, bg=CARD_BG, height=380, width=640, highlightthickness=0)
        v_scroll = tk.Scrollbar(
            list_card, orient="vertical", command=canvas.yview,
            bg=SURFACE, troughcolor=BG, activebackground=SURFACE_HOVER,
            highlightthickness=0, bd=0,
        )
        rows_frame = tk.Frame(canvas, bg=CARD_BG)
        rows_frame.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=rows_frame, anchor="nw")
        canvas.configure(yscrollcommand=v_scroll.set)
        canvas.pack(side="left", fill="both", expand=True)
        v_scroll.pack(side="right", fill="y")

        edits = []
        deleted_ids = set()
        for r in rows:
            row_frame = tk.Frame(rows_frame, bg=CARD_BG)
            row_frame.pack(fill="x", pady=4, padx=4)
            _label(
                row_frame, text=r["timestamp"], bg=CARD_BG, fg=MUTED, width=20, anchor="w",
            ).pack(side="left")
            map_var = tk.StringVar(value=r["map"])
            map_box = ttk.Combobox(row_frame, textvariable=map_var, values=MAP_CHOICES, width=24)
            map_box.pack(side="left", padx=(4, 4))
            result_var = tk.StringVar(value=r["result"])
            result_box = ttk.Combobox(
                row_frame, textvariable=result_var, values=["win", "loss", "draw"],
                state="readonly", width=8,
            )
            result_box.pack(side="left")

            def on_delete(gid=r["id"], row_frame=row_frame, map_box=map_box, result_box=result_box):
                deleted_ids.add(gid)
                map_box.configure(state="disabled")
                result_box.configure(state="disabled")
                del_btn.configure(state="disabled", text="Deleted")

            del_btn = ttk.Button(row_frame, text="Delete", command=on_delete, style="Danger.TButton")
            del_btn.pack(side="left", padx=(8, 0))
            edits.append((r["id"], r["map"], r["result"], map_var, result_var))

        btn_row = tk.Frame(dialog, bg=BG)
        btn_row.pack(fill="x", padx=14, pady=14)

        def on_save():
            changed = [
                (gid, map_var.get().strip(), result_var.get())
                for gid, orig_map, orig_result, map_var, result_var in edits
                if gid not in deleted_ids and (map_var.get().strip() != orig_map or result_var.get() != orig_result)
            ]
            removed = list(deleted_ids)
            dialog.destroy()
            if not changed and not removed:
                return
            self._log(f">>> Saving {len(changed)} edited and deleting {len(removed)} game(s) for {player}")
            threading.Thread(
                target=self._run_save_edits, args=(player, changed, removed), daemon=True
            ).start()

        ttk.Button(btn_row, text="Save Changes", command=on_save, style="Accent.TButton").pack(side="left")
        ttk.Button(btn_row, text="Cancel", command=dialog.destroy, style="Secondary.TButton").pack(
            side="left", padx=(8, 0)
        )

    def _run_save_edits(self, player, changed, removed):
        try:
            count, removed_count = asyncio.run(self._apply_edits(changed, removed))
        except Exception as e:
            self.q.put(f"[ERROR] {e}")
            return
        self.q.put(f"[edit] Updated {count} game(s) and deleted {removed_count} game(s) for {player}.")

    async def _apply_edits(self, changed, removed):
        await init_db()
        for game_id, map_name, result in changed:
            await update_game_log(game_id, map_name, result)
        for game_id in removed:
            await delete_game_log(game_id)
        return len(changed), len(removed)

    def _run_stat(self, battletag, stat_label, mode):
        try:
            data = asyncio.run(self._fetch_stat(battletag, stat_label, mode))
        except Exception as e:
            self.root.after(0, self._stats_set_placeholder, f"Error loading {stat_label}: {e}", DANGER)
            return
        self.root.after(0, self._render_stat, stat_label, battletag, mode, data)

    async def _fetch_stat(self, battletag, stat_label, mode):
        await init_db()
        if stat_label == "Overview":
            return await self._fetch_overview(battletag)
        if stat_label == "Top Heroes":
            return await self._fetch_top_heroes(battletag, mode)
        if stat_label == "Rank History":
            return await get_rank_history(battletag, limit=30)
        if stat_label == "Map Stats":
            return await get_map_stats(battletag)
        return await get_recent_games(battletag, limit=20)

    async def _fetch_overview(self, battletag):
        snapshots = await get_snapshots(battletag, limit=1)
        if not snapshots:
            return None
        snap = snapshots[0]
        summary = json.loads(snap["summary_json"]) if snap["summary_json"] else {}
        comp_stats = json.loads(snap["competitive_json"]) if snap.get("competitive_json") else {}

        competitive = summary.get("competitive") or {}
        platform_data = competitive.get("pc") or competitive.get("console") or {}
        ranks = [
            (role, platform_data[role]) for role in ("tank", "damage", "support") if platform_data.get(role)
        ]

        heroes = _played_heroes(extract_hero_stats(comp_stats)) if comp_stats else []
        heroes.sort(key=lambda h: h["time_played_seconds"], reverse=True)

        return {
            "username": summary.get("username", battletag),
            "title": summary.get("title", ""),
            "endorsement": summary.get("endorsement", {}).get("level"),
            "snapshot_ts": snap["timestamp"],
            "ranks": ranks,
            "top_heroes": heroes[:10],
        }

    async def _fetch_top_heroes(self, battletag, mode):
        snapshots = await get_snapshots(battletag, limit=1)
        if not snapshots:
            return None
        snap = snapshots[0]
        key = f"{mode}_json"
        stats = json.loads(snap[key]) if snap.get(key) else {}
        heroes = _played_heroes(extract_hero_stats(stats))
        heroes.sort(key=lambda h: h["time_played_seconds"], reverse=True)
        return heroes[:10]

    def _render_stat(self, stat_label, battletag, mode, data):
        if data is None or (isinstance(data, list) and not data):
            reasons = {
                "Overview": "Click 'Retake Snapshot' first.",
                "Top Heroes": f"No {mode} hero stats yet - retake a snapshot after playing.",
                "Rank History": "No rank history yet - retake a snapshot first.",
                "Map Stats": "Log some games first (Edit Games / Scan History).",
                "Recent Games": "Log some games first (Edit Games / Scan History).",
            }
            self._stats_set_placeholder(f"No {stat_label.lower()} data for {battletag}. {reasons[stat_label]}")
            return
        self._clear_stats_container()
        if stat_label == "Overview":
            self._render_overview(data)
        elif stat_label == "Top Heroes":
            self._render_top_heroes(data)
        elif stat_label == "Rank History":
            self._render_rank_history(data)
        elif stat_label == "Map Stats":
            self._render_map_stats(data)
        else:
            self._render_recent_games(data)

    def _render_overview(self, data):
        header = tk.Frame(self.stats_inner, bg=CARD_BG)
        header.pack(anchor="w", fill="x", padx=14, pady=(16, 4))
        _label(header, text=data["username"], font=("Segoe UI", 15, "bold")).pack(anchor="w")
        if data["title"]:
            _label(header, text=data["title"], fg=MUTED).pack(anchor="w", pady=(2, 0))
        if data["endorsement"] is not None:
            level = data["endorsement"]
            stars = "★" * int(level) if str(level).isdigit() else str(level)
            _label(header, text=f"Endorsement: {stars}", fg=WARNING).pack(anchor="w", pady=(2, 0))
        _label(header, text=f"Snapshot: {data['snapshot_ts']}", fg=MUTED, font=("Segoe UI", 8)).pack(
            anchor="w", pady=(4, 0)
        )

        if data["ranks"]:
            self._stats_section("Current Competitive Ranks")
            tree_frame, tree = _treeview(
                self.stats_inner, [("role", "Role", 100, "w"), ("rank", "Rank", 140, "w")],
                height=len(data["ranks"]),
            )
            tree_frame.pack(fill="x", padx=14)
            for role, rd in data["ranks"]:
                div = (rd.get("division") or "")
                tier = rd.get("tier", "")
                tree.insert(
                    "", "end", values=(role.capitalize(), f"{div} {tier}".strip()),
                    tags=(f"rank_{div.lower()}",),
                )

        if data["top_heroes"]:
            self._stats_section("Most Played (Competitive)")
            tree_frame, tree = _treeview(
                self.stats_inner,
                [("hero", "Hero", 160, "w"), ("time", "Time", 90, "e"), ("wl", "W/L", 90, "e")],
                height=len(data["top_heroes"]),
            )
            tree_frame.pack(fill="x", padx=14, pady=(0, 16))
            for h in data["top_heroes"]:
                hrs = h["time_played_seconds"] // 3600
                mins = (h["time_played_seconds"] % 3600) // 60
                time_str = f"{hrs}h {mins}m" if hrs else f"{mins}m"
                wl = f"{h['games_won']}/{h.get('games_played', 0) - h['games_won']}"
                tree.insert("", "end", values=(h["hero"].replace("-", " ").title(), time_str, wl))
        else:
            tk.Frame(self.stats_inner, bg=CARD_BG, height=16).pack()

    def _render_top_heroes(self, heroes):
        columns = [
            ("hero", "Hero", 130, "w"), ("time", "Time", 80, "e"), ("games", "Games", 60, "e"),
            ("wins", "Wins", 60, "e"), ("elims", "Elims", 60, "e"), ("deaths", "Deaths", 60, "e"),
            ("kd", "K/D", 60, "e"), ("acc", "Acc%", 60, "e"), ("damage", "Damage", 90, "e"),
            ("healing", "Healing", 90, "e"),
        ]
        tree_frame, tree = _treeview(self.stats_inner, columns, height=min(12, max(6, len(heroes))))
        tree_frame.pack(fill="both", expand=True, padx=14, pady=(16, 8))

        total_elims = total_deaths = 0
        for h in heroes:
            hours = h["time_played_seconds"] // 3600
            minutes = (h["time_played_seconds"] % 3600) // 60
            time_str = f"{hours}h {minutes}m" if hours else f"{minutes}m"
            kd = f"{h['eliminations'] / h['deaths']:.2f}" if h["deaths"] > 0 else "∞"
            acc = f"{h['accuracy']}%" if h.get("accuracy") is not None else "—"
            total_elims += h["eliminations"]
            total_deaths += h["deaths"]
            tree.insert("", "end", values=(
                h["hero"].replace("-", " ").title(), time_str, h.get("games_played", 0), h["games_won"],
                h["eliminations"], h["deaths"], kd, acc, f"{h['damage']:,}", f"{h['healing']:,}",
            ))

        if len(heroes) > 1:
            avg_kd = f"{total_elims / total_deaths:.2f}" if total_deaths > 0 else "∞"
            _label(self.stats_inner, text=f"Avg K/D: {avg_kd}", bold=True, fg=ACCENT).pack(
                anchor="w", padx=14, pady=(0, 16)
            )

    def _render_rank_history(self, rows):
        columns = [("time", "Time", 160, "w"), ("role", "Role", 100, "w"), ("rank", "Rank", 140, "w")]
        tree_frame, tree = _treeview(self.stats_inner, columns, height=min(20, max(6, len(rows))))
        tree_frame.pack(fill="both", expand=True, padx=14, pady=16)
        for r in rows:
            rank_str = r["rank_text"] or "Unranked"
            div = (r["division"] or "").lower()
            tree.insert("", "end", values=(r["timestamp"], r["role"].capitalize(), rank_str), tags=(f"rank_{div}",))

    def _render_map_stats(self, rows):
        columns = [
            ("map", "Map", 180, "w"), ("games", "Games", 70, "e"), ("w", "W", 50, "e"),
            ("l", "L", 50, "e"), ("d", "D", 50, "e"), ("winrate", "Win%", 80, "e"),
        ]
        tree_frame, tree = _treeview(self.stats_inner, columns, height=min(20, max(6, len(rows))))
        tree_frame.pack(fill="both", expand=True, padx=14, pady=16)
        for r in rows:
            wr = r["winrate"] if r["winrate"] is not None else 0
            tag = "good" if wr >= 55 else "bad" if wr <= 45 else "mid"
            tree.insert(
                "", "end",
                values=(r["map"], r["games"], r["wins"], r["losses"], r["draws"], f"{wr:.1f}%"),
                tags=(tag,),
            )

    def _render_recent_games(self, rows):
        columns = [
            ("time", "Time", 150, "w"), ("map", "Map", 140, "w"), ("result", "Result", 70, "w"),
            ("hero", "Hero", 110, "w"), ("mode", "Mode", 100, "w"), ("teammates", "Teammates", 160, "w"),
        ]
        tree_frame, tree = _treeview(self.stats_inner, columns, height=min(20, max(6, len(rows))))
        tree_frame.pack(fill="both", expand=True, padx=14, pady=16)
        for r in rows:
            result = r["result"]
            tree.insert(
                "", "end",
                values=(
                    r["timestamp"], r["map"] or "—", result.upper(),
                    r["hero"].replace("-", " ").title() if r["hero"] else "—",
                    r["mode"] or "—", r["teammates"] or "—",
                ),
                tags=(result,),
            )

    def on_close(self):
        if self.scanning:
            self.stop_scan()
        self.root.after(300, self.root.destroy)


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
