"""Invoke the desktop folder picker on its own GUI thread."""

import json
import sys
import tkinter as tk
from tkinter import filedialog


def main():
    title, initial = sys.argv[1:3]
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        options = {"parent": root, "title": title, "mustexist": True}
        if initial:
            options["initialdir"] = initial
        selected = filedialog.askdirectory(**options)
        print(json.dumps(selected or None))
    finally:
        root.destroy()


if __name__ == "__main__":
    main()
