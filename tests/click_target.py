#!/usr/bin/env python3
"""Click/type test target for Screen Bridge acceptance tests.

Usage: python click_target.py <state_file.json>

Writes a JSON state file (atomic replace) with the window's button/entry screen
positions and everything the tests need to verify clicks, typing and Ctrl+A.
"""
from __future__ import annotations

import json
import os
import sys
import tkinter as tk

STATE_PATH = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
    os.environ.get("TEMP", "."), "screen_bridge_click_target_state.json")
TITLE = "Screen Bridge Test Target"


def main() -> int:
    root = tk.Tk()
    root.title(TITLE)
    root.geometry("460x190+90+90")
    root.configure(bg="#14181B")
    root.attributes("-topmost", True)

    state = {
        "title": TITLE,
        "clicks": 0,
        "label": "Click me",
        "last_click": None,
        "text": "",
        "select_all": False,
        "button_center": [0, 0],
        "entry_center": [0, 0],
        "window_rect": [0, 0, 0, 0],
    }

    def write_state() -> None:
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, STATE_PATH)

    label_var = tk.StringVar(value=state["label"])
    text_var = tk.StringVar(value="")

    frame = tk.Frame(root, bg="#14181B", padx=18, pady=16)
    frame.pack(fill="both", expand=True)

    heading = tk.Label(frame, text=TITLE, bg="#14181B", fg="#E6EDF2",
                       font=("Segoe UI", 11, "bold"))
    heading.pack(anchor="w")

    def on_click() -> None:
        state["clicks"] += 1
        state["label"] = f"CLICKED n={state['clicks']}"
        label_var.set(state["label"])
        write_state()

    btn = tk.Button(frame, textvariable=label_var, command=on_click,
                    font=("Segoe UI", 10, "bold"), bg="#2F6F5E", fg="#FFFFFF",
                    activebackground="#3A8673", activeforeground="#FFFFFF",
                    relief="flat", bd=0, padx=18, pady=8, highlightthickness=0)
    btn.pack(anchor="w", pady=(10, 10))

    entry = tk.Entry(frame, textvariable=text_var, font=("Segoe UI", 11),
                     bg="#FFFFFF", fg="#111111", insertbackground="#111111",
                     relief="flat", bd=2, highlightthickness=0)
    entry.pack(fill="x")

    def on_text(*_args) -> None:
        state["text"] = text_var.get()
        write_state()

    def on_ctrl_a(_event):
        entry.select_range(0, "end")
        entry.icursor("end")
        state["select_all"] = True
        write_state()
        return "break"

    text_var.trace_add("write", on_text)
    entry.bind("<Control-a>", on_ctrl_a)
    entry.bind("<Control-A>", on_ctrl_a)

    def on_press(event) -> None:
        state["last_click"] = [int(event.x_root), int(event.y_root)]
        write_state()

    root.bind_all("<ButtonPress-1>", on_press, add="+")

    def refresh_geometry() -> None:
        root.update_idletasks()
        bc = btn.winfo_rootx() + btn.winfo_width() // 2, btn.winfo_rooty() + btn.winfo_height() // 2
        ec = entry.winfo_rootx() + entry.winfo_width() // 2, entry.winfo_rooty() + entry.winfo_height() // 2
        state["button_center"] = [int(bc[0]), int(bc[1])]
        state["entry_center"] = [int(ec[0]), int(ec[1])]
        state["window_rect"] = [int(root.winfo_rootx()), int(root.winfo_rooty()),
                                int(root.winfo_rootx() + root.winfo_width()),
                                int(root.winfo_rooty() + root.winfo_height())]
        write_state()
        root.after(250, refresh_geometry)

    write_state()
    root.after(100, refresh_geometry)
    entry.focus_set()
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
