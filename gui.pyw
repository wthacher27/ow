#!/usr/bin/env pythonw
"""OW Tracker - one-click GUI with a screen-scan button."""
import asyncio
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

from database import init_db, get_players, save_game_log, get_recent_games, update_game_log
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

STAT_OPTIONS = {
    "Overview": disp.show_overview,
    "Top Heroes": disp.show_heroes,
    "Rank History": disp.show_ranks,
    "Map Stats": disp.show_map_stats,
    "Recent Games": disp.show_recent_games,
}

# Blizzard's page only exposes lifetime cumulative stats for both modes - there's
# no true per-season breakdown - so "Current Season" is computed as a delta against
# an earlier snapshot (see display.show_heroes_season). Only "Top Heroes" uses this
# dropdown (see _show_stat).
MODE_CHOICES = ["Competitive (Current Season)", "Competitive (Lifetime)", "Quick Play (Career)"]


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
        root.geometry("1320x520")
        root.configure(bg="#1e1e1e")

        style = ttk.Style()
        style.theme_use("clam")
        style.configure("TNotebook", background="#1e1e1e", borderwidth=0)
        style.configure(
            "TNotebook.Tab", background="#2a2a2a", foreground="white",
            padding=(16, 6), borderwidth=0,
        )
        style.map("TNotebook.Tab", background=[("selected", "#111111")])

        self.notebook = ttk.Notebook(root)
        self.notebook.pack(fill="both", expand=True)
        self.notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)

        tracker_tab = tk.Frame(self.notebook, bg="#1e1e1e")
        self.stats_tab = tk.Frame(self.notebook, bg="#1e1e1e")
        self.notebook.add(tracker_tab, text="Tracker")
        self.notebook.add(self.stats_tab, text="Stats")

        frame = tk.Frame(tracker_tab, padx=12, pady=12, bg="#1e1e1e")
        frame.pack(fill="both", expand=True)

        tk.Label(frame, text="Player (BattleTag):", bg="#1e1e1e", fg="white").grid(row=0, column=0, sticky="w")
        self.player_var = tk.StringVar(value=DEFAULT_PLAYER)
        tk.Entry(frame, textvariable=self.player_var, width=28).grid(row=0, column=1, sticky="w", padx=(6, 0))

        self.scan_btn = tk.Button(
            frame, text="Scan Screen", width=14, command=self.toggle_scan,
            bg="#f39c12", fg="black", activebackground="#e67e22",
        )
        self.scan_btn.grid(row=0, column=2, padx=(10, 0))

        self.history_btn = tk.Button(
            frame, text="Scan History", width=14, command=self.scan_history_now,
            bg="#8e44ad", fg="white", activebackground="#9b59b6",
        )
        self.history_btn.grid(row=0, column=3, padx=(6, 0))

        self.snapshot_btn = tk.Button(
            frame, text="Retake Snapshot", width=16, command=self.retake_snapshot,
            bg="#27ae60", fg="white", activebackground="#2ecc71",
        )
        self.snapshot_btn.grid(row=0, column=4, padx=(6, 0))

        self.region_btn = tk.Button(
            frame, text="Set Scan Box", width=14, command=self.set_scan_region,
            bg="#16a085", fg="white", activebackground="#1abc9c",
        )
        self.region_btn.grid(row=0, column=5, padx=(6, 0))

        self.edit_btn = tk.Button(
            frame, text="Edit Games", width=14, command=self.edit_games_dialog,
            bg="#d35400", fg="white", activebackground="#e67e22",
        )
        self.edit_btn.grid(row=0, column=6, padx=(6, 0))

        self.status_var = tk.StringVar(value="Idle")
        tk.Label(frame, textvariable=self.status_var, bg="#1e1e1e", fg="#aaaaaa").grid(
            row=1, column=0, columnspan=7, sticky="w", pady=(8, 0)
        )

        self.log = scrolledtext.ScrolledText(
            frame, height=22, state="disabled", bg="#111111", fg="#33dd33",
            font=("Consolas", 9), wrap="none",
        )
        self.log.grid(row=2, column=0, columnspan=7, sticky="nsew", pady=(10, 0))
        h_scroll = tk.Scrollbar(frame, orient="horizontal", command=self.log.xview)
        h_scroll.grid(row=3, column=0, columnspan=7, sticky="ew")
        self.log.configure(xscrollcommand=h_scroll.set)
        frame.rowconfigure(2, weight=1)
        frame.columnconfigure(1, weight=1)

        self._build_stats_tab(self.stats_tab)

        self.q = queue.Queue()
        self.stats_q = queue.Queue()
        self.scanning = False
        self.stop_event = None
        self.thread = None
        self._orig_stdout = sys.stdout
        self._stdout_lock = threading.Lock()
        self._stats_players_loaded = False

        self.root.after(150, self._drain_queue)
        self.root.after(150, self._drain_stats_queue)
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
        frame = tk.Frame(tab, padx=12, pady=12, bg="#1e1e1e")
        frame.pack(fill="both", expand=True)

        tk.Label(frame, text="Player:", bg="#1e1e1e", fg="white").grid(row=0, column=0, sticky="w")
        self.stats_player_var = tk.StringVar()
        self.stats_player_combo = ttk.Combobox(
            frame, textvariable=self.stats_player_var, state="readonly", width=26,
        )
        self.stats_player_combo.grid(row=0, column=1, sticky="w", padx=(6, 0))

        tk.Label(frame, text="Stat:", bg="#1e1e1e", fg="white").grid(row=0, column=2, sticky="w", padx=(12, 0))
        self.stats_stat_var = tk.StringVar(value=list(STAT_OPTIONS.keys())[0])
        ttk.Combobox(
            frame, textvariable=self.stats_stat_var, values=list(STAT_OPTIONS.keys()),
            state="readonly", width=20,
        ).grid(row=0, column=3, sticky="w", padx=(6, 0))

        tk.Label(frame, text="Mode:", bg="#1e1e1e", fg="white").grid(row=0, column=4, sticky="w", padx=(12, 0))
        self.stats_mode_var = tk.StringVar(value=MODE_CHOICES[0])
        ttk.Combobox(
            frame, textvariable=self.stats_mode_var, values=MODE_CHOICES,
            state="readonly", width=24,
        ).grid(row=0, column=5, sticky="w", padx=(6, 0))

        self.stats_show_btn = tk.Button(
            frame, text="Show", width=12, command=self.show_stat_tab,
            bg="#2980b9", fg="white", activebackground="#3498db",
        )
        self.stats_show_btn.grid(row=0, column=6, padx=(12, 0))

        self.stats_output = scrolledtext.ScrolledText(
            frame, height=24, state="disabled", bg="#111111", fg="#33dd33",
            font=("Consolas", 9), wrap="none",
        )
        self.stats_output.grid(row=1, column=0, columnspan=7, sticky="nsew", pady=(10, 0))
        h_scroll = tk.Scrollbar(frame, orient="horizontal", command=self.stats_output.xview)
        h_scroll.grid(row=2, column=0, columnspan=7, sticky="ew")
        self.stats_output.configure(xscrollcommand=h_scroll.set)
        frame.rowconfigure(1, weight=1)
        frame.columnconfigure(1, weight=1)

    def _on_tab_changed(self, _event):
        if self.notebook.select() == str(self.stats_tab):
            self._refresh_stats_players()

    def _refresh_stats_players(self):
        try:
            players = asyncio.run(get_players())
        except Exception as e:
            self.stats_q.put(f"[ERROR] Could not load players: {e}")
            return
        tags = [p["battletag"] for p in players]
        current = self.stats_player_var.get()
        self.stats_player_combo.configure(values=tags)
        if current in tags:
            self.stats_player_var.set(current)
        elif tags:
            self.stats_player_var.set(tags[0])
        self._stats_players_loaded = True

    def _log_stats(self, text):
        self.stats_output.configure(state="normal")
        self.stats_output.insert("end", text.rstrip("\n") + "\n")
        self.stats_output.see("end")
        self.stats_output.configure(state="disabled")

    def _clear_stats_output(self):
        self.stats_output.configure(state="normal")
        self.stats_output.delete("1.0", "end")
        self.stats_output.configure(state="disabled")

    def _drain_stats_queue(self):
        try:
            while True:
                self._log_stats(self.stats_q.get_nowait())
        except queue.Empty:
            pass
        self.root.after(150, self._drain_stats_queue)

    def show_stat_tab(self):
        battletag = self.stats_player_var.get().strip()
        if not battletag:
            messagebox.showwarning("OW Tracker", "No player selected. Use the CLI 'add' command first.")
            return
        stat_label = self.stats_stat_var.get()
        mode_label = self.stats_mode_var.get()
        if mode_label == "Competitive (Current Season)":
            mode = "competitive_season"
        elif mode_label == "Competitive (Lifetime)":
            mode = "competitive"
        else:
            mode = "quickplay"
        self._clear_stats_output()
        self._log_stats(f">>> {stat_label} — {battletag}")
        threading.Thread(target=self._run_stat, args=(battletag, stat_label, mode), daemon=True).start()

    def toggle_scan(self):
        self.stop_scan() if self.scanning else self.start_scan()

    def start_scan(self):
        player = self.player_var.get().strip()
        if not player:
            messagebox.showwarning("OW Tracker", "Enter a BattleTag first.")
            return
        self.scanning = True
        self.scan_btn.configure(text="Stop Scan", bg="#c0392b", fg="white")
        self.status_var.set(f"Scanning for {player}...")
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run_scan, args=(player, self.stop_event), daemon=True)
        self.thread.start()

    def stop_scan(self):
        if self.stop_event:
            self.stop_event.set()
        self.scanning = False
        self.scan_btn.configure(text="Scan Screen", bg="#f39c12", fg="black")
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
        dialog.configure(bg="#1e1e1e")
        dialog.resizable(False, True)
        dialog.transient(self.root)
        dialog.grab_set()

        tk.Label(
            dialog, text=f"Found {len(rows)} match(es) for {player}. Uncheck any already logged, then Log Selected.",
            bg="#1e1e1e", fg="white", wraplength=420, justify="left",
        ).pack(padx=10, pady=(10, 4), anchor="w")

        mode_row = tk.Frame(dialog, bg="#1e1e1e")
        mode_row.pack(fill="x", padx=10, pady=(0, 6))
        tk.Label(mode_row, text="Mode for all selected:", bg="#1e1e1e", fg="white").pack(side="left")
        mode_var = tk.StringVar(value="competitive")
        ttk.Combobox(
            mode_row, textvariable=mode_var, values=["competitive", "quickplay"],
            state="readonly", width=14,
        ).pack(side="left", padx=(6, 0))

        list_frame = tk.Frame(dialog, bg="#1e1e1e")
        list_frame.pack(fill="both", expand=True, padx=10)
        canvas = tk.Canvas(list_frame, bg="#111111", height=260, width=420, highlightthickness=0)
        v_scroll = tk.Scrollbar(list_frame, orient="vertical", command=canvas.yview)
        rows_frame = tk.Frame(canvas, bg="#111111")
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
                rows_frame, text=label, variable=var, anchor="w", bg="#111111", fg="#33dd33",
                selectcolor="#222222", activebackground="#111111", activeforeground="#33dd33",
            ).pack(fill="x")

        btn_row = tk.Frame(dialog, bg="#1e1e1e")
        btn_row.pack(fill="x", padx=10, pady=10)

        def on_log_selected():
            selected = [r for r, v in zip(rows, check_vars) if v.get()]
            if not selected:
                messagebox.showwarning("OW Tracker", "No rows selected.")
                return
            mode = mode_var.get()
            dialog.destroy()
            self._log(f">>> Logging {len(selected)} match(es) from history for {player} ({mode})")
            threading.Thread(target=self._run_log_history, args=(player, mode, selected), daemon=True).start()

        tk.Button(btn_row, text="Log Selected", command=on_log_selected, bg="#8e44ad", fg="white").pack(side="left")
        tk.Button(btn_row, text="Cancel", command=dialog.destroy).pack(side="left", padx=(8, 0))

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
        dialog.configure(bg="#1e1e1e")
        dialog.resizable(False, True)
        dialog.transient(self.root)
        dialog.grab_set()

        tk.Label(
            dialog, text=f"Games for {player}, most recent first. Edit map/result, then Save.",
            bg="#1e1e1e", fg="white",
        ).pack(padx=10, pady=(10, 4), anchor="w")

        list_frame = tk.Frame(dialog, bg="#1e1e1e")
        list_frame.pack(fill="both", expand=True, padx=10)
        canvas = tk.Canvas(list_frame, bg="#111111", height=380, width=620, highlightthickness=0)
        v_scroll = tk.Scrollbar(list_frame, orient="vertical", command=canvas.yview)
        rows_frame = tk.Frame(canvas, bg="#111111")
        rows_frame.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=rows_frame, anchor="nw")
        canvas.configure(yscrollcommand=v_scroll.set)
        canvas.pack(side="left", fill="both", expand=True)
        v_scroll.pack(side="right", fill="y")

        edits = []
        for r in rows:
            row_frame = tk.Frame(rows_frame, bg="#111111")
            row_frame.pack(fill="x", pady=2)
            tk.Label(
                row_frame, text=r["timestamp"], bg="#111111", fg="#888888", width=20, anchor="w",
            ).pack(side="left")
            map_var = tk.StringVar(value=r["map"])
            ttk.Combobox(row_frame, textvariable=map_var, values=MAP_CHOICES, width=24).pack(
                side="left", padx=(4, 4)
            )
            result_var = tk.StringVar(value=r["result"])
            ttk.Combobox(
                row_frame, textvariable=result_var, values=["win", "loss", "draw"],
                state="readonly", width=8,
            ).pack(side="left")
            edits.append((r["id"], r["map"], r["result"], map_var, result_var))

        btn_row = tk.Frame(dialog, bg="#1e1e1e")
        btn_row.pack(fill="x", padx=10, pady=10)

        def on_save():
            changed = [
                (gid, map_var.get().strip(), result_var.get())
                for gid, orig_map, orig_result, map_var, result_var in edits
                if map_var.get().strip() != orig_map or result_var.get() != orig_result
            ]
            dialog.destroy()
            if not changed:
                return
            self._log(f">>> Saving {len(changed)} edited game(s) for {player}")
            threading.Thread(target=self._run_save_edits, args=(player, changed), daemon=True).start()

        tk.Button(btn_row, text="Save Changes", command=on_save, bg="#2980b9", fg="white").pack(side="left")
        tk.Button(btn_row, text="Cancel", command=dialog.destroy).pack(side="left", padx=(8, 0))

    def _run_save_edits(self, player, changed):
        try:
            count = asyncio.run(self._apply_edits(changed))
        except Exception as e:
            self.q.put(f"[ERROR] {e}")
            return
        self.q.put(f"[edit] Updated {count} game(s) for {player}.")

    async def _apply_edits(self, changed):
        await init_db()
        for game_id, map_name, result in changed:
            await update_game_log(game_id, map_name, result)
        return len(changed)

    def _run_stat(self, battletag, stat_label, mode):
        with self._stdout_lock:
            sys.stdout = QueueWriter(self.stats_q)
            try:
                asyncio.run(self._show_stat(battletag, stat_label, mode))
            except Exception as e:
                self.stats_q.put(f"[ERROR] {e}")
            finally:
                sys.stdout = self._orig_stdout

    async def _show_stat(self, battletag, stat_label, mode):
        await init_db()
        if stat_label == "Top Heroes":
            if mode == "competitive_season":
                await disp.show_heroes_season(battletag, mode="competitive")
            else:
                await disp.show_heroes(battletag, mode=mode)
        else:
            await STAT_OPTIONS[stat_label](battletag)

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
