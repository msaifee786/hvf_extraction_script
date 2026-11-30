###############################################################################
# hvf_gui.py
#
# Description:
#   Desktop (Tkinter) front end for hvf_extraction_script. Wraps the same
#   workflows as hvf_bulk_processing.py in a point-and-click window, and adds a
#   single-report preview so extraction results can be checked by eye.
#
#   Launch with any of:
#       python hvf_gui.py                         (from the repo root)
#       python -m hvf_extraction_script.gui       (once the package is installed)
#       hvf-gui                                   (console entry point from pip)
#       windows\Launch_HVF_Extraction.bat         (Windows double-click launcher)
###############################################################################

import csv
import io
import os
import queue
import sys
import threading
import traceback
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

APP_TITLE = "HVF Extraction"

IMAGE_EXTS = [".bmp", ".jpg", ".jpeg", ".png", ".tif", ".tiff"]
TEXT_EXTS = [".txt"]
DICOM_EXTS = [".dcm"]

# Processing modes: key -> (label, description, input kind, output kind)
#   input kind: "dir" (folder) or "tsv" (single spreadsheet file)
#   output kind: "sheet" (spreadsheet file) or "dir" (folder of JSON .txt files)
MODES = {
    "img_to_sheet": (
        "Report images  →  spreadsheet",
        "Extract every HVF report image in a folder and write one spreadsheet row per report.",
        "dir",
        "sheet",
    ),
    "img_to_json": (
        "Report images  →  JSON text files",
        "Extract every HVF report image in a folder and save each as a JSON .txt file.",
        "dir",
        "dir",
    ),
    "dcm_to_json": (
        "DICOM files  →  JSON text files",
        "Read every HVF DICOM (.dcm) file in a folder and save each as a JSON .txt file.",
        "dir",
        "dir",
    ),
    "json_to_sheet": (
        "JSON text files  →  spreadsheet",
        "Combine a folder of previously saved JSON .txt files into one spreadsheet.",
        "dir",
        "sheet",
    ),
    "sheet_to_json": (
        "Spreadsheet  →  JSON text files",
        "Split a previously exported .tsv spreadsheet back into individual JSON .txt files.",
        "tsv",
        "dir",
    ),
}


###############################################################################
# Helpers that don't depend on Tk
###############################################################################


class CancelledError(Exception):
    pass


def list_files(directory, exts):
    """Non-recursive, case-insensitive listing of files with the given extensions."""
    files = []
    for name in sorted(os.listdir(directory)):
        full = os.path.join(directory, name)
        if os.path.isfile(full) and not name.startswith(".") and os.path.splitext(name)[1].lower() in exts:
            files.append(full)
    return files


def read_image(path):
    """Reads an image with OpenCV; works with non-ASCII Windows paths (cv2.imread does not)."""
    import cv2
    import numpy as np

    data = np.fromfile(path, dtype=np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("Could not read image (unsupported or corrupt file)")
    return img


def write_text(path, text):
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)


def read_text(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def write_spreadsheet(path, tsv_string):
    """Writes TSV as-is, or converts to CSV if the chosen file ends in .csv (opens directly in Excel)."""
    if path.lower().endswith(".csv"):
        rows = [line.split("\t") for line in tsv_string.splitlines()]
        # utf-8-sig so Excel detects the encoding correctly
        with open(path, "w", encoding="utf-8-sig", newline="") as fh:
            csv.writer(fh).writerows(rows)
    else:
        write_text(path, tsv_string)


def check_dependencies():
    """Returns (missing_core, tesseract_ok, tesseract_msg)."""
    missing = []
    for mod, pip_name in [
        ("cv2", "opencv-python"),
        ("numpy", "numpy"),
        ("pydicom", "pydicom"),
        ("PIL", "pillow"),
        ("regex", "regex"),
        ("fuzzywuzzy", "fuzzywuzzy"),
        ("fuzzysearch", "fuzzysearch"),
        ("boto3", "boto3"),
    ]:
        try:
            __import__(mod)
        except Exception:
            missing.append(pip_name)

    try:
        from tesserocr import PyTessBaseAPI
    except Exception as e:
        return missing, False, f"Tesseract OCR not installed ({e.__class__.__name__})"
    try:
        # Initialising the API verifies the English language data (tessdata) can be found
        api = PyTessBaseAPI()
        api.End()
        return missing, True, "Tesseract OCR available"
    except Exception:
        return missing, False, "Tesseract is installed but its language data (tessdata) was not found"


class QueueWriter(io.TextIOBase):
    """File-like object that forwards writes to a queue (used to capture library print/log output)."""

    def __init__(self, q):
        self.q = q

    def write(self, s):
        if s:
            self.q.put(("log", s))
        return len(s)

    def flush(self):
        pass


###############################################################################
# Parallel workers (run in separate processes - the extraction library keeps
# global state, so threads can't be used). Must be module-level so they can be
# pickled and started on Windows.
###############################################################################


def default_worker_count():
    cpus = os.cpu_count() or 1
    # Leave a core free for the UI; each worker can use a few hundred MB of RAM
    return max(1, min(cpus - 1, 4))


def _worker_init():
    from hvf_extraction_script.utilities.logger import Logger

    Logger.set_logger_level(Logger.DEBUG_FLAG_ERROR)
    if sys.stdout is None:  # pythonw.exe child processes
        sys.stdout = sys.stderr = open(os.devnull, "w")


def _worker_extract(path, rekognition, json_out_path=None):
    """Extracts one report image. Returns the Hvf_Object, or writes it to json_out_path."""
    from hvf_extraction_script.hvf_data.hvf_object import Hvf_Object

    obj = Hvf_Object.get_hvf_object_from_image(read_image(path), rekognition=rekognition)
    obj.release_saved_image()
    if json_out_path:
        write_text(json_out_path, obj.serialize_to_json())
        return None
    return obj


###############################################################################
# Worker: runs a processing job in a background thread
###############################################################################


class Job:
    def __init__(self, mode, input_path, output_path, rekognition, msg_queue, workers=1):
        self.mode = mode
        self.workers = max(1, int(workers))
        self.input_path = input_path
        self.output_path = output_path
        self.rekognition = rekognition
        self.q = msg_queue
        self.cancel_event = threading.Event()
        self.successes = 0
        self.failures = []

    # --- messaging ---
    def log(self, msg):
        self.q.put(("log", msg + "\n"))

    def progress(self, done, total, label=""):
        self.q.put(("progress", (done, total, label)))

    def check_cancel(self):
        if self.cancel_event.is_set():
            raise CancelledError()

    # --- per-item loop shared by all modes ---
    def _process_each(self, items, name_of, func):
        total = len(items)
        self.progress(0, total)
        for i, item in enumerate(items):
            self.check_cancel()
            name = name_of(item)
            self.progress(i, total, name)
            self.log(f"[{i + 1}/{total}] {name}")
            try:
                func(item)
                self.successes += 1
            except Exception as e:
                self.failures.append((name, str(e)))
                self.log(f"    FAILED: {e.__class__.__name__}: {e}")
        self.progress(total, total)

    # --- parallel version for image extraction (the slow, CPU-bound part) ---
    def _process_images(self, files, json_out_for=None):
        """Extracts files (in parallel if workers > 1). Returns {basename: Hvf_Object}
        in input order (empty if json_out_for is given - results go straight to disk)."""
        total = len(files)
        results = {}

        if self.workers == 1 or total == 1:

            def do(path):
                obj = _worker_extract(path, self.rekognition, json_out_for(path) if json_out_for else None)
                if obj is not None:
                    results[os.path.basename(path)] = obj

            self._process_each(files, os.path.basename, do)
            return results

        from concurrent.futures import ProcessPoolExecutor, as_completed

        n = min(self.workers, total)
        self.log(f"Processing with {n} parallel workers")
        self.progress(0, total)
        done = 0
        executor = ProcessPoolExecutor(max_workers=n, initializer=_worker_init)
        try:
            futures = {
                executor.submit(_worker_extract, p, self.rekognition, json_out_for(p) if json_out_for else None): p
                for p in files
            }
            for fut in as_completed(futures):
                name = os.path.basename(futures[fut])
                done += 1
                try:
                    obj = fut.result()
                    if obj is not None:
                        results[name] = obj
                    self.successes += 1
                    self.log(f"[{done}/{total}] {name}")
                except Exception as e:
                    self.failures.append((name, str(e)))
                    self.log(f"[{done}/{total}] {name}\n    FAILED: {e.__class__.__name__}: {e}")
                self.progress(done, total, name)
                if self.cancel_event.is_set():
                    break
        finally:
            # On cancel: drop queued files; files already being processed finish first
            executor.shutdown(wait=True, cancel_futures=True)

        self.check_cancel()
        order = [os.path.basename(p) for p in files]
        return {k: results[k] for k in order if k in results}

    # --- entry point ---
    def run(self):
        from hvf_extraction_script.utilities.logger import Logger

        # Only surface errors from the library; the GUI does its own progress logging
        Logger.set_logger_level(Logger.DEBUG_FLAG_ERROR)

        try:
            getattr(self, "_run_" + self.mode)()
            if self.cancel_event.is_set():
                raise CancelledError()
            self.q.put(("done", None))
        except CancelledError:
            self.q.put(("cancelled", None))
        except Exception as e:
            self.log(traceback.format_exc())
            self.q.put(("error", f"{e.__class__.__name__}: {e}"))

    # --- extraction helpers ---
    def _json_name(self, src_path):
        return os.path.join(self.output_path, os.path.basename(src_path) + ".txt")

    # --- modes ---
    def _run_img_to_sheet(self):
        from hvf_extraction_script.hvf_manager.hvf_export import Hvf_Export

        files = list_files(self.input_path, IMAGE_EXTS)
        if not files:
            raise ValueError("No image files (.png/.jpg/.bmp/.tif) found in the selected folder")
        results = self._process_images(files)
        self._write_sheet(Hvf_Export, results)

    def _run_json_to_sheet(self):
        from hvf_extraction_script.hvf_data.hvf_object import Hvf_Object
        from hvf_extraction_script.hvf_manager.hvf_export import Hvf_Export

        files = list_files(self.input_path, TEXT_EXTS)
        if not files:
            raise ValueError("No .txt files found in the selected folder")
        results = {}

        def do(path):
            results[os.path.basename(path)] = Hvf_Object.get_hvf_object_from_text(read_text(path))

        self._process_each(files, os.path.basename, do)
        self._write_sheet(Hvf_Export, results)

    def _write_sheet(self, Hvf_Export, results):
        if not results:
            self.log("Nothing extracted successfully - no spreadsheet written.")
            return
        self.check_cancel()
        self.log(f"Writing spreadsheet: {self.output_path}")
        write_spreadsheet(self.output_path, Hvf_Export.export_hvf_list_to_spreadsheet(results))

    def _run_img_to_json(self):
        files = list_files(self.input_path, IMAGE_EXTS)
        if not files:
            raise ValueError("No image files (.png/.jpg/.bmp/.tif) found in the selected folder")
        os.makedirs(self.output_path, exist_ok=True)
        self._process_images(files, json_out_for=self._json_name)

    def _run_dcm_to_json(self):
        import pydicom

        from hvf_extraction_script.hvf_data.hvf_object import Hvf_Object

        files = list_files(self.input_path, DICOM_EXTS)
        if not files:
            raise ValueError("No .dcm files found in the selected folder")
        os.makedirs(self.output_path, exist_ok=True)

        def do(path):
            obj = Hvf_Object.get_hvf_object_from_dicom(pydicom.dcmread(path))
            write_text(self._json_name(path), obj.serialize_to_json())

        self._process_each(files, os.path.basename, do)

    def _run_sheet_to_json(self):
        from hvf_extraction_script.hvf_manager.hvf_export import Hvf_Export

        os.makedirs(self.output_path, exist_ok=True)
        self.log(f"Reading spreadsheet: {self.input_path}")
        objs = Hvf_Export.import_hvf_list_from_spreadsheet(read_text(self.input_path))

        def do(name):
            out_name = name if name.lower().endswith(".txt") else name + ".txt"
            write_text(os.path.join(self.output_path, out_name), objs[name].serialize_to_json())

        self._process_each(list(objs.keys()), str, do)


###############################################################################
# GUI
###############################################################################


class HvfApp(tk.Tk):
    POLL_MS = 100

    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("880x680")
        self.minsize(720, 560)

        self.q = queue.Queue()
        self.job = None
        self.worker = None

        # Capture library print()/Logger output into the log pane.
        # (Also needed under pythonw.exe on Windows, where sys.stdout is None.)
        self._orig_stdout, self._orig_stderr = sys.stdout, sys.stderr
        sys.stdout = QueueWriter(self.q)
        sys.stderr = QueueWriter(self.q)

        self._setup_style()
        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(self.POLL_MS, self._poll_queue)
        self.after(200, self._startup_checks)

    # ------------------------------------------------------------------ layout
    def _setup_style(self):
        style = ttk.Style(self)
        if "vista" in style.theme_names():  # native look on Windows
            style.theme_use("vista")
        elif "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("Header.TLabel", font=("Segoe UI", 14, "bold"))
        style.configure("Muted.TLabel", foreground="#555555")
        style.configure("Accent.TButton", font=("Segoe UI", 10, "bold"))

    def _build_ui(self):
        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=8, pady=8)

        batch = ttk.Frame(nb, padding=12)
        preview = ttk.Frame(nb, padding=12)
        nb.add(batch, text="  Batch processing  ")
        nb.add(preview, text="  Preview single report  ")

        self._build_batch_tab(batch)
        self._build_preview_tab(preview)

        self.status_var = tk.StringVar(value="Ready")
        ttk.Label(self, textvariable=self.status_var, relief="sunken", anchor="w", padding=(6, 2)).pack(
            fill="x", side="bottom"
        )

    def _build_batch_tab(self, root):
        ttk.Label(root, text="HVF report extraction", style="Header.TLabel").grid(
            row=0, column=0, columnspan=3, sticky="w"
        )

        # --- Mode ---
        mode_box = ttk.LabelFrame(root, text="1. What do you want to do?", padding=8)
        mode_box.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(10, 6))
        self.mode_var = tk.StringVar(value="img_to_sheet")
        for i, (key, (label, _desc, _i, _o)) in enumerate(MODES.items()):
            ttk.Radiobutton(
                mode_box, text=label, value=key, variable=self.mode_var, command=self._on_mode_change
            ).grid(row=i // 2, column=i % 2, sticky="w", padx=(0, 24), pady=2)
        self.mode_desc = ttk.Label(mode_box, style="Muted.TLabel", wraplength=780)
        self.mode_desc.grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))

        # --- Input / output ---
        io_box = ttk.LabelFrame(root, text="2. Choose input and output", padding=8)
        io_box.grid(row=2, column=0, columnspan=3, sticky="ew", pady=6)
        io_box.columnconfigure(1, weight=1)

        self.in_label = ttk.Label(io_box, width=18)
        self.in_label.grid(row=0, column=0, sticky="w")
        self.in_var = tk.StringVar()
        ttk.Entry(io_box, textvariable=self.in_var).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(io_box, text="Browse…", command=self._browse_input).grid(row=0, column=2)

        self.out_label = ttk.Label(io_box, width=18)
        self.out_label.grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.out_var = tk.StringVar()
        ttk.Entry(io_box, textvariable=self.out_var).grid(row=1, column=1, sticky="ew", padx=6, pady=(6, 0))
        ttk.Button(io_box, text="Browse…", command=self._browse_output).grid(row=1, column=2, pady=(6, 0))

        # --- OCR engine ---
        self.ocr_box = ttk.LabelFrame(root, text="3. OCR engine and speed (image modes only)", padding=8)
        self.ocr_box.grid(row=3, column=0, columnspan=3, sticky="ew", pady=6)
        self.ocr_var = tk.StringVar(value="tesseract")
        self.rb_tess = ttk.Radiobutton(
            self.ocr_box, text="Tesseract (local, offline)", value="tesseract", variable=self.ocr_var
        )
        self.rb_tess.grid(row=0, column=0, sticky="w", padx=(0, 24))
        self.rb_aws = ttk.Radiobutton(
            self.ocr_box,
            text="AWS Rekognition (cloud - uploads images; needs AWS credentials)",
            value="rekognition",
            variable=self.ocr_var,
        )
        self.rb_aws.grid(row=0, column=1, sticky="w")
        self.ocr_status = ttk.Label(self.ocr_box, style="Muted.TLabel")
        self.ocr_status.grid(row=1, column=0, columnspan=2, sticky="w", pady=(4, 0))

        wf = ttk.Frame(self.ocr_box)
        wf.grid(row=2, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Label(wf, text="Reports processed at once:").pack(side="left")
        self.workers_var = tk.IntVar(value=default_worker_count())
        self.workers_spin = ttk.Spinbox(wf, from_=1, to=max(1, os.cpu_count() or 1), width=4, textvariable=self.workers_var)
        self.workers_spin.pack(side="left", padx=6)
        ttk.Label(
            wf, text=f"(this PC has {os.cpu_count() or 1} CPU cores; lower this if the PC runs low on memory)",
            style="Muted.TLabel",
        ).pack(side="left")

        # --- Run controls ---
        ctl = ttk.Frame(root)
        ctl.grid(row=4, column=0, columnspan=3, sticky="ew", pady=(8, 4))
        ctl.columnconfigure(2, weight=1)
        self.run_btn = ttk.Button(ctl, text="▶  Run", style="Accent.TButton", command=self._start_job)
        self.run_btn.grid(row=0, column=0)
        self.cancel_btn = ttk.Button(ctl, text="Cancel", command=self._cancel_job, state="disabled")
        self.cancel_btn.grid(row=0, column=1, padx=6)
        self.progress = ttk.Progressbar(ctl, mode="determinate")
        self.progress.grid(row=0, column=2, sticky="ew", padx=6)
        self.open_btn = ttk.Button(ctl, text="Open output", command=self._open_output, state="disabled")
        self.open_btn.grid(row=0, column=3)

        # --- Log ---
        log_box = ttk.LabelFrame(root, text="Log", padding=4)
        log_box.grid(row=5, column=0, columnspan=3, sticky="nsew", pady=(6, 0))
        log_box.rowconfigure(0, weight=1)
        log_box.columnconfigure(0, weight=1)
        self.log_text = tk.Text(log_box, height=10, wrap="word", font=("Consolas", 9), state="disabled")
        self.log_text.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(log_box, command=self.log_text.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=sb.set)

        root.columnconfigure(0, weight=1)
        root.rowconfigure(5, weight=1)
        self._on_mode_change()

    def _build_preview_tab(self, root):
        root.columnconfigure(0, weight=1)
        root.rowconfigure(2, weight=1)

        ttk.Label(
            root,
            text="Extract one report and view the result, to spot-check OCR accuracy before a large batch.",
            style="Muted.TLabel",
        ).grid(row=0, column=0, sticky="w")

        bar = ttk.Frame(root)
        bar.grid(row=1, column=0, sticky="ew", pady=8)
        bar.columnconfigure(0, weight=1)
        self.preview_var = tk.StringVar()
        ttk.Entry(bar, textvariable=self.preview_var).grid(row=0, column=0, sticky="ew")
        ttk.Button(bar, text="Browse…", command=self._browse_preview).grid(row=0, column=1, padx=6)
        self.preview_btn = ttk.Button(bar, text="Extract", style="Accent.TButton", command=self._start_preview)
        self.preview_btn.grid(row=0, column=2)
        self.save_json_btn = ttk.Button(bar, text="Save JSON…", command=self._save_preview_json, state="disabled")
        self.save_json_btn.grid(row=0, column=3, padx=(6, 0))

        out = ttk.Frame(root)
        out.grid(row=2, column=0, sticky="nsew")
        out.rowconfigure(0, weight=1)
        out.columnconfigure(0, weight=1)
        self.preview_text = tk.Text(out, wrap="none", font=("Consolas", 10), state="disabled")
        self.preview_text.grid(row=0, column=0, sticky="nsew")
        ys = ttk.Scrollbar(out, command=self.preview_text.yview)
        ys.grid(row=0, column=1, sticky="ns")
        xs = ttk.Scrollbar(out, orient="horizontal", command=self.preview_text.xview)
        xs.grid(row=1, column=0, sticky="ew")
        self.preview_text.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        self.preview_obj = None

    # ------------------------------------------------------------- behaviour
    def _startup_checks(self):
        missing, tess_ok, tess_msg = check_dependencies()
        self.tess_ok = tess_ok
        if tess_ok:
            self.ocr_status.configure(text="✓ " + tess_msg)
        else:
            self.ocr_status.configure(
                text="⚠ " + tess_msg + " - image modes need Tesseract or AWS Rekognition. "
                "Run windows\\setup_windows.bat to install it."
            )
            self.ocr_var.set("rekognition")
            self.rb_tess.configure(state="disabled")
        if missing:
            messagebox.showwarning(
                APP_TITLE,
                "Some required Python packages are missing:\n\n  "
                + "\n  ".join(missing)
                + "\n\nRun windows\\setup_windows.bat (or pip install them) and restart.",
            )
        self._append_log(f"Ready. {tess_msg}.\n")

    def _on_mode_change(self):
        mode = self.mode_var.get()
        _label, desc, in_kind, out_kind = MODES[mode]
        self.mode_desc.configure(text=desc)
        self.in_label.configure(text="Input spreadsheet:" if in_kind == "tsv" else "Input folder:")
        self.out_label.configure(text="Output spreadsheet:" if out_kind == "sheet" else "Output folder:")
        self._suggest_output()
        state = "normal" if mode in ("img_to_sheet", "img_to_json") else "disabled"
        for w in (self.rb_aws,) + ((self.rb_tess,) if getattr(self, "tess_ok", True) else ()):
            w.configure(state=state)
        if hasattr(self, "workers_spin"):
            self.workers_spin.configure(state=state)

    def _suggest_output(self):
        """Fills in a sensible default output location next to the input."""
        src = self.in_var.get().strip()
        if not src:
            return
        _l, _d, in_kind, out_kind = MODES[self.mode_var.get()]
        base = os.path.dirname(src) if in_kind == "tsv" else src
        if out_kind == "sheet":
            self.out_var.set(os.path.join(base, "hvf_output.csv"))
        else:
            self.out_var.set(os.path.join(base, "serialized_hvfs"))

    def _browse_input(self):
        _l, _d, in_kind, _o = MODES[self.mode_var.get()]
        if in_kind == "tsv":
            path = filedialog.askopenfilename(
                title="Select exported spreadsheet",
                filetypes=[("Tab-separated spreadsheet", "*.tsv *.txt"), ("All files", "*.*")],
            )
        else:
            path = filedialog.askdirectory(title="Select input folder")
        if path:
            self.in_var.set(os.path.normpath(path))
            self._suggest_output()

    def _browse_output(self):
        _l, _d, _i, out_kind = MODES[self.mode_var.get()]
        if out_kind == "sheet":
            path = filedialog.asksaveasfilename(
                title="Save spreadsheet as",
                defaultextension=".csv",
                initialfile="hvf_output.csv",
                filetypes=[
                    ("CSV - opens in Excel", "*.csv"),
                    ("Tab-separated (re-importable)", "*.tsv"),
                ],
            )
        else:
            path = filedialog.askdirectory(title="Select output folder")
        if path:
            self.out_var.set(os.path.normpath(path))

    def _set_running(self, running):
        state = "disabled" if running else "normal"
        self.run_btn.configure(state=state)
        self.preview_btn.configure(state=state)
        self.cancel_btn.configure(state="normal" if running else "disabled")

    def _start_job(self):
        mode = self.mode_var.get()
        _l, _d, in_kind, out_kind = MODES[mode]
        src, dst = self.in_var.get().strip(), self.out_var.get().strip()

        if in_kind == "dir" and not os.path.isdir(src):
            return messagebox.showerror(APP_TITLE, "Please choose an existing input folder.")
        if in_kind == "tsv" and not os.path.isfile(src):
            return messagebox.showerror(APP_TITLE, "Please choose an existing spreadsheet file.")
        if not dst:
            return messagebox.showerror(APP_TITLE, "Please choose an output location.")
        if out_kind == "sheet" and os.path.isdir(dst):
            return messagebox.showerror(APP_TITLE, "The output should be a file name, not a folder.")
        if out_kind == "sheet" and os.path.exists(dst):
            if not messagebox.askyesno(APP_TITLE, f"{os.path.basename(dst)} already exists. Overwrite it?"):
                return

        rekognition = mode in ("img_to_sheet", "img_to_json") and self.ocr_var.get() == "rekognition"
        if mode in ("img_to_sheet", "img_to_json") and not rekognition and not self.tess_ok:
            return messagebox.showerror(APP_TITLE, "Tesseract OCR is not installed. Choose AWS Rekognition.")

        self._clear_log()
        self._append_log(f"=== {MODES[mode][0]} ===\nInput:  {src}\nOutput: {dst}\n")
        if rekognition:
            self._append_log("OCR: AWS Rekognition\n")
        self.progress.configure(value=0, maximum=1)
        self.open_btn.configure(state="disabled")
        self._set_running(True)
        self.status_var.set("Working…")

        try:
            workers = max(1, int(self.workers_var.get()))
        except (tk.TclError, ValueError):
            workers = 1
        self.job = Job(mode, src, dst, rekognition, self.q, workers=workers)
        self.worker = threading.Thread(target=self.job.run, daemon=True)
        self.worker.start()

    def _cancel_job(self):
        if self.job:
            self.job.cancel_event.set()
            self.status_var.set("Cancelling after the current file…")
            self.cancel_btn.configure(state="disabled")

    def _finish_job(self, kind, payload):
        job = self.job
        self._set_running(False)
        if job is None:  # preview job
            return
        summary = f"{job.successes} succeeded, {len(job.failures)} failed"
        if kind == "done":
            self._append_log(f"\nFinished: {summary}.\n")
            if job.failures:
                self._append_log("Failed files:\n" + "".join(f"  - {n}: {e}\n" for n, e in job.failures))
            self.status_var.set("Done - " + summary)
            if os.path.exists(job.output_path):
                self.open_btn.configure(state="normal")
            messagebox.showinfo(APP_TITLE, f"Finished.\n\n{summary}.")
        elif kind == "cancelled":
            self._append_log(f"\nCancelled ({summary} before stopping).\n")
            self.status_var.set("Cancelled")
        else:
            self._append_log(f"\nERROR: {payload}\n")
            self.status_var.set("Error")
            messagebox.showerror(APP_TITLE, payload)
        self.last_output = job.output_path
        self.job = None

    def _open_output(self):
        path = getattr(self, "last_output", None)
        if not path or not os.path.exists(path):
            return
        try:
            if sys.platform.startswith("win"):
                os.startfile(path)  # noqa: S606 - opens in Explorer / Excel
            elif sys.platform == "darwin":
                import subprocess

                subprocess.Popen(["open", path])
            else:
                import subprocess

                subprocess.Popen(["xdg-open", path])
        except Exception as e:
            messagebox.showerror(APP_TITLE, f"Could not open {path}:\n{e}")

    # --------------------------------------------------------------- preview
    def _browse_preview(self):
        path = filedialog.askopenfilename(
            title="Select an HVF report",
            filetypes=[
                ("HVF reports", " ".join("*" + e for e in IMAGE_EXTS + DICOM_EXTS + TEXT_EXTS)),
                ("All files", "*.*"),
            ],
        )
        if path:
            self.preview_var.set(os.path.normpath(path))

    def _start_preview(self):
        path = self.preview_var.get().strip()
        if not os.path.isfile(path):
            return messagebox.showerror(APP_TITLE, "Please choose a report file.")
        ext = os.path.splitext(path)[1].lower()
        rekognition = self.ocr_var.get() == "rekognition"
        if ext in IMAGE_EXTS and not rekognition and not self.tess_ok:
            return messagebox.showerror(APP_TITLE, "Tesseract OCR is not installed. Choose AWS Rekognition.")

        self._set_preview_text("Extracting… (this can take several seconds)")
        self.save_json_btn.configure(state="disabled")
        self._set_running(True)
        self.cancel_btn.configure(state="disabled")
        self.status_var.set("Extracting " + os.path.basename(path) + "…")

        def work():
            try:
                from hvf_extraction_script.hvf_data.hvf_object import Hvf_Object
                from hvf_extraction_script.utilities.logger import Logger

                Logger.set_logger_level(Logger.DEBUG_FLAG_ERROR)
                if ext in DICOM_EXTS:
                    import pydicom

                    obj = Hvf_Object.get_hvf_object_from_dicom(pydicom.dcmread(path))
                elif ext in TEXT_EXTS:
                    obj = Hvf_Object.get_hvf_object_from_text(read_text(path))
                else:
                    obj = Hvf_Object.get_hvf_object_from_image(read_image(path), rekognition=rekognition)
                    obj.release_saved_image()
                self.q.put(("preview", obj))
            except Exception as e:
                self.q.put(("preview_error", f"{e.__class__.__name__}: {e}\n\n{traceback.format_exc()}"))

        threading.Thread(target=work, daemon=True).start()

    def _show_preview(self, obj):
        from hvf_extraction_script.hvf_data.hvf_object import Hvf_Object

        self.preview_obj = obj
        lines = ["METADATA", "=" * 60]
        for key in Hvf_Object.METADATA_KEY_LIST:
            lines.append(f"{key:<22} {obj.metadata.get(key, '')}")
        lines.append("")
        for getter in (
            obj.get_display_raw_val_plot_string,
            obj.get_display_abs_val_plot_string,
            obj.get_display_pat_val_plot_string,
            obj.get_display_abs_perc_plot_string,
            obj.get_display_pat_perc_plot_string,
        ):
            try:
                lines.append(getter())
            except Exception as e:
                lines.append(f"(could not display plot: {e})")
            lines.append("")
        self._set_preview_text("\n".join(lines))
        self.save_json_btn.configure(state="normal")

    def _save_preview_json(self):
        if not self.preview_obj:
            return
        src = os.path.basename(self.preview_var.get().strip())
        path = filedialog.asksaveasfilename(
            title="Save JSON", defaultextension=".txt", initialfile=src + ".txt", filetypes=[("Text", "*.txt")]
        )
        if path:
            write_text(path, self.preview_obj.serialize_to_json())
            self.status_var.set("Saved " + path)

    def _set_preview_text(self, text):
        self.preview_text.configure(state="normal")
        self.preview_text.delete("1.0", "end")
        self.preview_text.insert("1.0", text)
        self.preview_text.configure(state="disabled")

    # ------------------------------------------------------------- plumbing
    def _append_log(self, text):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _clear_log(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def _poll_queue(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self._append_log(payload)
                elif kind == "progress":
                    done, total, label = payload
                    self.progress.configure(maximum=max(total, 1), value=done)
                    self.status_var.set(f"Processing {done + 1 if done < total else done} of {total}  {label}")
                elif kind in ("done", "cancelled", "error"):
                    self._finish_job(kind, payload)
                elif kind == "preview":
                    self._set_running(False)
                    self.status_var.set("Preview ready")
                    self._show_preview(payload)
                elif kind == "preview_error":
                    self._set_running(False)
                    self.status_var.set("Preview failed")
                    self._set_preview_text("Extraction failed:\n\n" + payload)
        except queue.Empty:
            pass
        self.after(self.POLL_MS, self._poll_queue)

    def _on_close(self):
        if self.job and self.worker and self.worker.is_alive():
            if not messagebox.askyesno(APP_TITLE, "A job is still running. Quit anyway?"):
                return
        sys.stdout, sys.stderr = self._orig_stdout, self._orig_stderr
        self.destroy()


def main():
    # Crisp text on high-DPI Windows displays
    if sys.platform.startswith("win"):
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    app = HvfApp()
    app.mainloop()


if __name__ == "__main__":
    main()
