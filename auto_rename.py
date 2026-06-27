import os
import re
import shutil
import time
import tkinter as tk
import zipfile
from tkinter import filedialog
import queue
from threading import Thread, Lock

# ================= CONFIG =================
DEFAULT_FOLDER = r"D:\in"
ALBUM_PREFIX = "telegram@rauhong"

MEDIA_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff",
    ".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v", ".3gp",
}

# ================= COLORS =================
BG_MAIN = "#0d1117"
BG_PANEL = "#161b22"
BG_LOG = "#0a0e14"
BG_BTN = "#21262d"
BG_RUN = "#238636"
ACCENT = "#58a6ff"
SUCCESS = "#3fb950"
ERROR = "#f85149"
WARN = "#d29922"
DIM = "#8b949e"
FG = "#e6edf3"
BORDER = "#30363d"

# ================= GLOBAL =================
def _default_browse_folder():
    for folder in [
        DEFAULT_FOLDER,
        os.path.join(os.path.expanduser("~"), "Downloads"),
        os.path.expanduser("~"),
    ]:
        if os.path.isdir(folder):
            return folder
    return os.getcwd()


browse_folder = _default_browse_folder()
watch_folder = ""
album_counter = 0
is_running = False

pending_albums = []
log_queue = queue.Queue()

album_lock = Lock()
rename_lock = Lock()
run_lock = Lock()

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


def get_next_album_id(folder):
    max_id = 0
    try:
        for name in os.listdir(folder):
            match = re.match(r"^(\d{5})-5-", name)
            if match:
                max_id = max(max_id, int(match.group(1)))
    except Exception:
        pass
    return max_id


# ================= SCAN =================
def scan_album_items(folder):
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


def queue_albums(items):
    global album_counter
    if not items:
        return 0

    added = 0
    with album_lock:
        for item in items:
            album_counter += 1
            pending_albums.append(
                {
                    "id": album_counter,
                    "basename": item["basename"],
                    "folder": item.get("folder"),
                    "zip": item.get("zip"),
                }
            )
            added += 1
            log(f"📸  Album {album_counter:05}  [{item['basename']}]", "queue")
    return added


# ================= PROCESS =================
def resolve_work_folder(album, root_folder):
    basename = album["basename"]
    folder_path = album.get("folder")
    zip_path = album.get("zip")

    if zip_path and os.path.isfile(zip_path):
        target_folder = folder_path or os.path.join(root_folder, basename)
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


def process_album(album, root_folder):
    album_id = album["id"]
    basename = album["basename"]
    folder_path = album.get("folder")
    zip_path = album.get("zip")

    work_folder = resolve_work_folder(album, root_folder)
    if not work_folder:
        log(f"❌  Không tìm thấy folder cho album  {basename}", "error")
        return

    media_files = collect_media_files(work_folder)
    if not media_files:
        log(f"⚠  Album {basename}: không có media", "warn")
    else:
        prefix = f"{album_id:05}-5-run-{ALBUM_PREFIX}"
        for idx, src in enumerate(media_files, 1):
            wait_until_unlocked(src)
            ext = os.path.splitext(src)[1]
            dst = os.path.join(root_folder, f"{prefix}_{idx}{ext}")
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


def album_worker():
    global is_running
    while True:
        album = None
        root_folder = None
        with album_lock:
            if pending_albums:
                album = pending_albums.pop(0)
                root_folder = watch_folder
        if album and root_folder:
            process_album(album, root_folder)
        else:
            with run_lock:
                with album_lock:
                    if not pending_albums:
                        is_running = False
        time.sleep(0.1)


def start_run():
    global watch_folder, album_counter, is_running, browse_folder

    if not watch_folder or not os.path.isdir(watch_folder):
        log("ℹ  Chọn thư mục trước khi chạy", "warn")
        return

    with run_lock:
        if is_running:
            log("ℹ  Đang xử lý, vui lòng chờ...", "warn")
            return
        is_running = True

    items = scan_album_items(watch_folder)
    if not items:
        with run_lock:
            is_running = False
        log("ℹ  Không có folder/zip nào để xử lý", "info")
        return

    album_counter = get_next_album_id(watch_folder)
    browse_folder = watch_folder
    log(f"▶  Bắt đầu  {len(items)} album  →  {watch_folder}", "info")
    queue_albums(items)


# ================= GUI =================
def run_gui():
    global watch_folder, browse_folder

    root = tk.Tk()
    root.title("FOLDER RENAME — Album Tool")
    root.geometry("960x620")
    root.configure(bg=BG_MAIN)
    root.minsize(700, 420)

    ui = {"run_btn": None, "folder_var": None}

    def pick_folder(_event=None):
        global watch_folder, browse_folder
        chosen = filedialog.askdirectory(
            title="Chọn thư mục làm việc",
            initialdir=watch_folder or browse_folder,
        )
        if not chosen:
            return
        watch_folder = os.path.normpath(chosen)
        browse_folder = watch_folder
        ui["folder_var"].set(watch_folder)
        log(f"📂  Thư mục →  {watch_folder}", "info")

    hdr = tk.Frame(root, bg=BG_PANEL, height=54)
    hdr.pack(fill="x")
    hdr.pack_propagate(False)

    tk.Label(
        hdr,
        text="⚡ FOLDER RENAME",
        font=("Segoe UI", 16, "bold"),
        fg=ACCENT,
        bg=BG_PANEL,
        padx=16,
    ).pack(side="left", pady=10)

    folder_var = tk.StringVar(value="Chưa chọn thư mục...")
    ui["folder_var"] = folder_var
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
        text="📂  Chọn thư mục",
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

    run_btn = tk.Button(
        bar,
        text="▶  RUN",
        font=("Segoe UI", 11, "bold"),
        bg=BG_RUN,
        fg="white",
        relief="flat",
        padx=24,
        pady=6,
        cursor="hand2",
        command=start_run,
    )
    run_btn.pack(side="left", padx=(0, 8))
    ui["run_btn"] = run_btn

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
    sb = tk.Scrollbar(
        lf, orient="vertical", command=listbox.yview, bg=BG_PANEL, troughcolor=BG_LOG, width=10
    )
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

    status_var = tk.StringVar(value="● Sẵn sàng")
    tk.Label(
        sbar,
        textvariable=status_var,
        font=("Segoe UI", 9, "bold"),
        fg=DIM,
        bg=BG_PANEL,
        padx=10,
    ).pack(side="left")

    tk.Label(
        sbar,
        text="O = chọn thư mục   |   Enter / R = RUN   |   1 folder/zip = 1 album",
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

        if is_running:
            status_var.set("● Đang xử lý...")
            run_btn.config(state="disabled", bg=BG_BTN)
        else:
            status_var.set("● Sẵn sàng")
            run_btn.config(state="normal", bg=BG_RUN)

        root.after(80, pump)

    pump()

    root.bind("<Return>", lambda _e: start_run())
    root.bind("<r>", lambda _e: start_run())
    root.bind("<R>", lambda _e: start_run())
    root.bind("<o>", pick_folder)
    root.bind("<O>", pick_folder)

    Thread(target=album_worker, daemon=True).start()

    log("📌  Chọn thư mục → bấm RUN để xử lý", "info")
    log("📌  Giải nén zip → rename media → cut ra thư mục gốc → xóa folder/zip", "info")

    root.mainloop()


if __name__ == "__main__":
    run_gui()
