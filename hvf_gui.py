###############################################################################
# hvf_gui.py
#
# Launches the HVF Extraction desktop app (see hvf_extraction_script/gui).
#
#   python hvf_gui.py
###############################################################################

import os
import sys

# Allow running straight from a source checkout without pip-installing first
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


if __name__ == "__main__":
    # Needed for parallel processing if this is ever frozen into a Windows .exe
    import multiprocessing

    multiprocessing.freeze_support()
    try:
        from hvf_extraction_script.gui.hvf_gui import main

        main()
    except Exception:
        # Under pythonw.exe there is no console, so surface startup errors in a dialog
        import traceback
        import tkinter as tk
        from tkinter import messagebox

        r = tk.Tk()
        r.withdraw()
        messagebox.showerror("HVF Extraction - startup error", traceback.format_exc())
        raise
