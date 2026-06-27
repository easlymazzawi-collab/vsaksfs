import os
import re
import shutil
import time
import tkinter as tk
import zipfile
from tkinter import filedialog
import queue
from threading import Thread, Lock
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

# ================= CONFIG =================
DOWNLOAD_FOLDER = r"D:\in"
ALBUM_PREFIX = "telegram@rauhong"
BUFFER_WINDOW = 0.8
SCAN_INTERVAL = 1.5

MEDIA_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff",
    ".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v", ".3gp",
}

# ================= COLORS =================
BG_MAIN = "#0d1117"
BG_PANEL = "#161b22"
BG_LOG = "#0a0e14"
BG_BTN = "#21262d"
BG_AUTO = "#238636"
BG_MANU = "#1f6feb"
ACCENT = "#58a6ff"
SUCCESS = "#3fb950"
ERROR = "#f85149"
WARN = "#d29922"
DIM = "#8b949e"
FG = "#e6edf3"
BORDER = "#30363d"

# ================= GLOBAL =================
def _resolve_start_folder():
    """Trả về DOWNLOAD_FOLDER nếu tạo được, không thì fallback về Desktop/Downloads."""
    for folder in [
        DOWNLOAD_FOLDER,
        os.path.join(os.path.expanduser("~"), "Downloads"),
        os.path.expanduser("~"),
    ]:
        try:
            os.makedirs(folder, exist_ok=True)
            return folder
        except Exception:
            continue
    return os.getcwd()


watch_folder = _resolve_start_folder()
auto_mode = True

pending_albums = []
album_counter = 0
log_queue = queue.Queue()

album_lock = Lock()
rename_lock = Lock()
scan_lock = Lock()

detected_items = {}
buffer_lock = Lock()

# ================= UTIL =================
def log(msg, tag="info"):
    log_queue.put((msg, tag))


def natural_sort_key(name):
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", name)]


def is_processed_name(name):
    return bool(re.match(r"^\d{5}-5-", name))


def is_temp_name(name):
    lower = name.lower()
    return lower.endswith((".crdownload", ".tmp", ".part", ".download"))


def is_media_file(name):
    return os.path.splitext(name)[1].lower() in MEDIA_EXTENSIONS


def wait_until_unlocked(path):
    while True:
        try:
            with open(path, "rb"):
                return
        except Exception:
            time.sleep(0.3)


def safe_move(src, dst):
    base, ext = os.path.splitext(dst)
    counter = 1
    while True:
        try:
            with rename_lock:
                if not os.path.exists(dst):
                    shutil.move(src, dst)
                    return dst
                dst = f"{base}_{counter}{ext}"
                counter += 1
        except PermissionError:
            time.sleep(0.3)
        except Exception:
            return None


def safe_remove(path):
    try:
        if os.path.isdir(path):
            shutil.rmtree(path)
        elif os.path.isfile(path):
            os.remove(path)
        return True
    except Exception:
        return False


def collect_media_files(folder):
    media = []
    for root, _dirs, files in os.walk(folder):
        for name in files:
            if is_media_file(name):
                media.append(os.path.join(root, name))
    media.sort(key=lambda p: natural_sort_key(os.path.basename(p)))
    return media


def extract_zip(zip_path, dest_folder):
    wait_until_unlocked(zip_path)
    os.makedirs(dest_folder, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as archive:
        archive.extractall(dest_folder)


# ================= SCAN =================
def scan_album_items(folder=None):
    """Quét thư mục gốc: mỗi folder hoặc zip (theo basename) = 1 album."""
    folder = folder or watch_folder
    items = {}

    try:
        names = os.listdir(folder)
    except Exception:
        return []

    for name in names:
        if name.startswith("."):
            continue
        if is_processed_name(name) or is_temp_name(name):
            continue

        path = os.path.join(folder, name)
        if os.path.isdir(path):
            items.setdefault(name, {})["folder"] = path
        elif name.lower().endswith(".zip") and os.path.isfile(path):
            base = os.path.splitext(name)[0]
            if is_processed_name(base):
                continue
            items.setdefault(base, {})["zip"] = path

    result = []
    for basename, parts in sorted(items.items(), key=lambda x: natural_sort_key(x[0])):
        if parts.get("folder") or parts.get("zip"):
            result.append(
                {
                    "basename": basename,
                    "folder": parts.get("folder"),
                    "zip": parts.get("zip"),
                }
            )
    return result


def merge_detected_items():
    with buffer_lock:
        snapshot = dict(detected_items)
        detected_items.clear()
    return snapshot


def queue_albums(items, source):
    global album_counter
    if not items:
        return 0

    added = 0
    with album_lock:
        queued = {album["basename"] for album in pending_albums}
        for item in items:
            if item["basename"] in queued:
                continue
            album_counter += 1
            pending_albums.append(
                {
                    "id": album_counter,
                    "basename": item["basename"],
                    "folder": item.get("folder"),
                    "zip": item.get("zip"),
                    "source": source,
                }
            )
            queued.add(item["basename"])
            added += 1
            log(
                f"📸  Album {album_counter:05}  [{item['basename']}]  ({source})",
                "queue",
            )
    return added


# ================= PROCESS =================
def resolve_work_folder(album):
    basename = album["basename"]
    folder_path = album.get("folder")
    zip_path = album.get("zip")

    if zip_path and os.path.isfile(zip_path):
        target_folder = folder_path or os.path.join(watch_folder, basename)
        try:
            log(f"📦  Giải nén  {os.path.basename(zip_path)}", "info")
            extract_zip(zip_path, target_folder)
            folder_path = target_folder
        except Exception as exc:
            log(f"❌  Giải nén lỗi  {basename}: {exc}", "error")
            return None

    if folder_path and os.path.isdir(folder_path):
        return folder_path

    return None


def process_album(album):
    global watch_folder

    album_id = album["id"]
    basename = album["basename"]
    source = album.get("source", "auto")
    folder_path = album.get("folder")
    zip_path = album.get("zip")

    work_folder = resolve_work_folder(album)
    if not work_folder:
        log(f"❌  Không tìm thấy folder cho album  {basename}", "error")
        return

    media_files = collect_media_files(work_folder)
    if not media_files:
        log(f"⚠  Album {basename}: không có media", "warn")
    else:
        prefix = f"{album_id:05}-5-{source}-{ALBUM_PREFIX}"
        for idx, src in enumerate(media_files, 1):
            wait_until_unlocked(src)
            ext = os.path.splitext(src)[1]
            dst = os.path.join(watch_folder, f"{prefix}_{idx}{ext}")
            rel = os.path.relpath(src, work_folder)
            new_path = safe_move(src, dst)
            if new_path:
                log(f"✅  [{album_id:05}]  {rel}", "ok")
            else:
                log(f"❌  Di chuyển lỗi: {rel}", "error")

    cleanup_paths = []
    seen = set()
    for path in (folder_path, work_folder, zip_path):
        if not path or path in seen or not os.path.exists(path):
            continue
        cleanup_paths.append(path)
        seen.add(path)

    for path in cleanup_paths:
        if path in (folder_path, work_folder) and os.path.isdir(path):
            label = f"{basename}/"
        else:
            label = os.path.basename(path)
        if safe_remove(path):
            log(f"🗑  Xóa  {label}", "info")
        else:
            log(f"⚠  Không xóa được: {label}", "warn")

    log(f"🎉  Album {album_id:05}  ({basename})  xong", "done")


# ================= WORKER =================
def album_worker():
    while True:
        album = None
        with album_lock:
            if pending_albums:
                album = pending_albums.pop(0)
        if album:
            process_album(album)
        time.sleep(0.1)


def folder_scanner():
    while True:
        time.sleep(SCAN_INTERVAL)
        if not auto_mode:
            continue

        merged = merge_detected_items()
        scanned = scan_album_items()

        if merged:
            merged_items = []
            for basename in sorted(merged.keys(), key=natural_sort_key):
                entry = merged[basename]
                scanned_match = next((x for x in scanned if x["basename"] == basename), None)
                merged_items.append(
                    {
                        "basename": basename,
                        "folder": entry.get("folder") or (scanned_match or {}).get("folder"),
                        "zip": entry.get("zip") or (scanned_match or {}).get("zip"),
                    }
                )
            queue_albums(merged_items, "auto")
        elif scanned:
            queue_albums(scanned, "auto")


def buffer_flush():
    while True:
        time.sleep(BUFFER_WINDOW)
        if not auto_mode:
            continue
        merged = merge_detected_items()
        if not merged:
            continue
        items = []
        for basename in sorted(merged.keys(), key=natural_sort_key):
            entry = merged[basename]
            items.append(
                {
                    "basename": basename,
                    "folder": entry.get("folder"),
                    "zip": entry.get("zip"),
                }
            )
        queue_albums(items, "auto")


# ================= WATCHDOG =================
class WatchHandler(FileSystemEventHandler):
    def _register(self, path, kind):
        if os.path.dirname(path) != watch_folder:
            return
        name = os.path.basename(path)
        if name.startswith(".") or is_processed_name(name) or is_temp_name(name):
            return

        if kind == "zip":
            basename = os.path.splitext(name)[0]
        else:
            basename = name

        with buffer_lock:
            entry = detected_items.setdefault(basename, {})
            if kind == "zip":
                entry["zip"] = path
            else:
                entry["folder"] = path

    def on_created(self, event):
        path = event.src_path
        if event.is_directory:
            self._register(path, "folder")
        elif path.lower().endswith(".zip"):
            self._register(path, "zip")

    def on_moved(self, event):
        path = event.dest_path
        if event.is_directory:
            self._register(path, "folder")
        elif path.lower().endswith(".zip"):
            self._register(path, "zip")


# ================= MANUAL =================
def manual_process():
    items = scan_album_items()
    if not items:
        log("ℹ  Không có folder/zip nào để xử lý", "info")
        return
    queue_albums([items[0]], "manu")


def process_all_now():
    items = scan_album_items()
    if not items:
        log("ℹ  Không có folder/zip nào để xử lý", "info")
        return
    queue_albums(items, "manu")


# ================= GUI =================
def run_gui():
    global auto_mode, watch_folder

    root = tk.Tk()
    root.title("AUTO RENAME — Folder / ZIP Album")
    root.geometry("960x620")
    root.configure(bg=BG_MAIN)
    root.minsize(700, 420)

    observer_ref = {"obs": None}

    def start_observer(folder):
        if observer_ref["obs"]:
            try:
                observer_ref["obs"].stop()
                observer_ref["obs"].join(timeout=2)
            except Exception:
                pass
        obs = Observer()
        obs.schedule(WatchHandler(), folder, recursive=False)
        obs.start()
        observer_ref["obs"] = obs

    def pick_folder(_event=None):
        global watch_folder
        chosen = filedialog.askdirectory(title="Chọn thư mục theo dõi", initialdir=watch_folder)
        if not chosen:
            return
        watch_folder = os.path.normpath(chosen)
        os.makedirs(watch_folder, exist_ok=True)
        with buffer_lock:
            detected_items.clear()
        folder_var.set(watch_folder)
        start_observer(watch_folder)
        log(f"📂  Thư mục →  {watch_folder}", "info")

    hdr = tk.Frame(root, bg=BG_PANEL, height=54)
    hdr.pack(fill="x")
    hdr.pack_propagate(False)

    tk.Label(
        hdr,
        text="⚡ AUTO RENAME",
        font=("Segoe UI", 16, "bold"),
        fg=ACCENT,
        bg=BG_PANEL,
        padx=16,
    ).pack(side="left", pady=10)

    folder_var = tk.StringVar(value=watch_folder)
    fl = tk.Label(
        hdr,
        textvariable=folder_var,
        font=("Consolas", 9),
        fg=DIM,
        bg=BG_PANEL,
        cursor="hand2",
    )
    fl.pack(side="left", pady=10)
    fl.bind("<Button-1>", pick_folder)

    tk.Button(
        hdr,
        text="📂  Đổi thư mục",
        font=("Segoe UI", 9),
        bg=BG_BTN,
        fg=FG,
        relief="flat",
        padx=10,
        pady=4,
        cursor="hand2",
        command=pick_folder,
    ).pack(side="right", padx=14, pady=10)

    bar = tk.Frame(root, bg=BG_MAIN, pady=6)
    bar.pack(fill="x", padx=12)

    mode_var = tk.StringVar(value="◉  AUTO  ON")

    def toggle_auto(_event=None):
        global auto_mode
        auto_mode = not auto_mode
        if auto_mode:
            mode_var.set("◉  AUTO  ON")
            mode_btn.config(bg=BG_AUTO, fg="white")
            status_mode.config(text="● AUTO", fg=SUCCESS)
            log("🟢  AUTO on", "info")
        else:
            mode_var.set("◎  AUTO  OFF")
            mode_btn.config(bg=BG_BTN, fg=DIM)
            status_mode.config(text="○ MANUAL", fg=WARN)
            log("🟡  MANUAL on", "info")

    mode_btn = tk.Button(
        bar,
        textvariable=mode_var,
        font=("Segoe UI", 10, "bold"),
        bg=BG_AUTO,
        fg="white",
        relief="flat",
        padx=14,
        pady=4,
        cursor="hand2",
        command=toggle_auto,
    )
    mode_btn.pack(side="left", padx=(0, 8))

    tk.Button(
        bar,
        text="✦  Album kế tiếp  [R / Z]",
        font=("Segoe UI", 10, "bold"),
        bg=BG_MANU,
        fg="white",
        relief="flat",
        padx=14,
        pady=4,
        cursor="hand2",
        command=manual_process,
    ).pack(side="left", padx=(0, 8))

    tk.Button(
        bar,
        text="⏩  Xử lý tất cả",
        font=("Segoe UI", 10),
        bg=BG_BTN,
        fg=FG,
        relief="flat",
        padx=12,
        pady=4,
        cursor="hand2",
        command=process_all_now,
    ).pack(side="left", padx=(0, 8))

    tk.Button(
        bar,
        text="🗑  Xoá log",
        font=("Segoe UI", 10),
        bg=BG_BTN,
        fg=DIM,
        relief="flat",
        padx=12,
        pady=4,
        cursor="hand2",
        command=lambda: listbox.delete(0, tk.END),
    ).pack(side="left")

    q_var = tk.StringVar(value="Hàng đợi: 0")
    tk.Label(bar, textvariable=q_var, font=("Segoe UI", 9), fg=DIM, bg=BG_MAIN).pack(
        side="right", padx=4
    )

    lf = tk.Frame(root, bg=BORDER, padx=1, pady=1)
    lf.pack(fill="both", expand=True, padx=12, pady=(0, 0))

    listbox = tk.Listbox(
        lf,
        font=("Consolas", 11),
        bg=BG_LOG,
        fg=FG,
        selectbackground="#1c2a3a",
        borderwidth=0,
        highlightthickness=0,
        activestyle="none",
    )
    sb = tk.Scrollbar(lf, orient="vertical", command=listbox.yview, bg=BG_PANEL, troughcolor=BG_LOG, width=10)
    listbox.config(yscrollcommand=sb.set)
    sb.pack(side="right", fill="y")
    listbox.pack(fill="both", expand=True)

    TAG_FG = {
        "ok": SUCCESS,
        "error": ERROR,
        "warn": WARN,
        "done": ACCENT,
        "queue": FG,
        "info": DIM,
    }

    sbar = tk.Frame(root, bg=BG_PANEL, height=26)
    sbar.pack(fill="x", side="bottom")
    sbar.pack_propagate(False)

    status_mode = tk.Label(
        sbar, text="● AUTO", font=("Segoe UI", 9, "bold"), fg=SUCCESS, bg=BG_PANEL, padx=10
    )
    status_mode.pack(side="left")

    tk.Label(
        sbar,
        text="R/Z = album kế tiếp   |   A = auto   |   O = đổi thư mục   |   1 folder/zip = 1 album",
        font=("Segoe UI", 8),
        fg=DIM,
        bg=BG_PANEL,
    ).pack(side="left", padx=4)

    cnt_var = tk.StringVar(value="Album: 0")
    tk.Label(sbar, textvariable=cnt_var, font=("Segoe UI", 8), fg=DIM, bg=BG_PANEL, padx=10).pack(
        side="right"
    )

    def pump():
        changed = False
        while not log_queue.empty():
            msg, tag = log_queue.get()
            ts = time.strftime("%H:%M:%S")
            listbox.insert(tk.END, f"  {ts}  {msg}")
            listbox.itemconfig(tk.END, fg=TAG_FG.get(tag, FG))
            changed = True
        if changed:
            listbox.yview_moveto(1)
        with album_lock:
            q_var.set(f"Hàng đợi: {len(pending_albums)}")
        cnt_var.set(f"Album: {album_counter}")
        root.after(80, pump)

    pump()

    root.bind("<r>", lambda _e: manual_process())
    root.bind("<R>", lambda _e: manual_process())
    root.bind("<z>", lambda _e: manual_process())
    root.bind("<Z>", lambda _e: manual_process())
    root.bind("<a>", toggle_auto)
    root.bind("<A>", toggle_auto)
    root.bind("<o>", pick_folder)
    root.bind("<O>", pick_folder)

    Thread(target=album_worker, daemon=True).start()
    Thread(target=buffer_flush, daemon=True).start()
    Thread(target=folder_scanner, daemon=True).start()

    try:
        os.makedirs(watch_folder, exist_ok=True)
    except Exception:
        watch_folder = os.getcwd()
        folder_var.set(watch_folder)
    start_observer(watch_folder)
    log(f"👁  Theo dõi: {watch_folder}", "info")
    log("📌  Mỗi folder hoặc zip = 1 album — giải nén → rename → cut ra thư mục gốc", "info")

    root.mainloop()
    if observer_ref["obs"]:
        observer_ref["obs"].stop()
        observer_ref["obs"].join()


if __name__ == "__main__":
    run_gui()
