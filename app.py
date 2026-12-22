"""LinkClip: paste a link, press Enter, get an MP4 in Downloads.

The yt-dlp, ffmpeg, ffprobe and deno programs travel inside the app as
tools.zip. On first launch they are unpacked into the user's app-data folder,
so yt-dlp can update itself there without rebuilding the app.
"""
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

APP_NAME = "LinkClip"
WINDOWS = sys.platform == "win32"
MAC = sys.platform == "darwin"
EXE = ".exe" if WINDOWS else ""
UPDATE_EVERY = 24 * 60 * 60  # seconds between yt-dlp update checks

# Video: H.264 (which QuickTime can play), as close to 720p as possible without
# going over. "res" is the shorter side, so vertical videos work too. These are
# preferences: if a site only offers something else, that is used instead.
VIDEO_FORMAT = "bestvideo*+bestaudio/best"
VIDEO_SORT = "vcodec:h264,lang,res:720,fps,hdr:12,acodec:aac"

# Audio only: AAC is kept as is where offered; anything else is converted.
AUDIO_FORMAT = "bestaudio/best"
AUDIO_SORT = "lang,acodec:aac"
AUDIO_TYPE = "m4a"  # or "mp3"


# ---------- folders ----------

def downloads_dir():
    if WINDOWS:
        try:
            import winreg
            key = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
                value, _ = winreg.QueryValueEx(k, "{374DE290-123F-4565-9164-39C4925E467B}")
            return Path(os.path.expandvars(value))
        except OSError:
            pass
    return Path.home() / "Downloads"


def data_dir():
    if WINDOWS:
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
    elif MAC:
        base = Path.home() / "Library/Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    return base / APP_NAME


def tool(name):
    return data_dir() / "tools" / (name + EXE)


# ---------- running the bundled programs ----------

def child_env():
    """The app is a PyInstaller bundle; don't leak its library paths to children."""
    env = dict(os.environ)
    for var in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"):
        original = env.pop(var + "_ORIG", None)
        if original is not None:
            env[var] = original
        elif getattr(sys, "frozen", False):
            env.pop(var, None)
    return env


def start(args):
    options = {}
    if WINDOWS:
        options["creationflags"] = subprocess.CREATE_NO_WINDOW
    else:
        options["start_new_session"] = True
    return subprocess.Popen(
        [str(a) for a in args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
        env=child_env(), **options)


def stop(process):
    if process is None or process.poll() is not None:
        return
    if WINDOWS:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)],
                       creationflags=subprocess.CREATE_NO_WINDOW, capture_output=True)
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


def install_tools():
    """Unpack tools.zip if this version of it isn't unpacked yet."""
    here = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    bundle = here / "tools.zip"
    if not bundle.exists():
        raise RuntimeError("tools.zip is missing. Run fetch_tools.py first.")
    with zipfile.ZipFile(bundle) as z:
        build_id = z.read("BUILD_ID").decode()
        target = data_dir() / "tools"
        marker = target / "BUILD_ID"
        if marker.exists() and marker.read_text() == build_id:
            return
        fresh = data_dir() / "tools.new"
        shutil.rmtree(fresh, ignore_errors=True)
        fresh.mkdir(parents=True)
        z.extractall(fresh)
    for item in fresh.iterdir():
        if item.name != "BUILD_ID":
            item.chmod(0o755)
    if target.exists():
        shutil.rmtree(target)
    fresh.rename(target)


def update_ytdlp():
    """Best effort: being offline must not stop the app from opening."""
    stamp = data_dir() / "tools" / "last_update"
    if stamp.exists() and time.time() - stamp.stat().st_mtime < UPDATE_EVERY:
        return
    process = start([tool("yt-dlp"), "--ignore-config", "-U"])
    try:
        process.communicate(timeout=120)
    except subprocess.TimeoutExpired:
        stop(process)
        return
    if process.returncode == 0:
        stamp.touch()


def download_args(url, outdir, audio_only=False):
    if audio_only:
        # The separate name matters: some sites only offer a full video, which is
        # downloaded, converted and deleted. It must never be a video you saved.
        name = "%(title)s (audio).%(ext)s"
        choice = ["-f", AUDIO_FORMAT, "-S", AUDIO_SORT,
                  "--extract-audio", "--audio-format", AUDIO_TYPE]
    else:
        name = "%(title)s.%(ext)s"
        choice = ["-f", VIDEO_FORMAT, "-S", VIDEO_SORT,
                  "--merge-output-format", "mp4"]
    return [
        tool("yt-dlp"), "--ignore-config", "--encoding", "utf-8",
        "--ffmpeg-location", tool("ffmpeg").parent,
        "--js-runtimes", f"deno:{tool('deno')}",
        *choice,
        "-o", str(outdir).replace("%", "%%") + "/" + name,
        "--no-playlist",
        "--newline", "--progress-template",
        "download:@PROGRESS %(progress._percent_str)s",
        "--no-quiet", "--print", "after_move:@SAVED %(filepath)s",
        "--", url,
    ]


# ---------- window ----------

def run_gui():
    import tkinter as tk
    from tkinter import scrolledtext, ttk

    class App:
        def __init__(self, root):
            self.root = root
            self.messages = queue.Queue()
            self.process = None
            self.closing = False
            self.ready = False

            root.title(APP_NAME)
            root.minsize(520, 300)
            frame = ttk.Frame(root, padding=16)
            frame.pack(fill="both", expand=True)
            frame.columnconfigure(0, weight=1)
            frame.rowconfigure(4, weight=1)

            ttk.Label(frame, text="Video URL").grid(row=0, column=0, sticky="w")
            self.url = ttk.Entry(frame, width=60)
            self.url.grid(row=1, column=0, sticky="ew", pady=(4, 0))
            self.audio_only = tk.BooleanVar(value=False)
            self.toggle = ttk.Checkbutton(frame, text="Audio only",
                                          variable=self.audio_only)
            self.toggle.grid(row=1, column=1, padx=(10, 2), pady=(4, 0))
            self.button = ttk.Button(frame, text="Enter", command=self.submit)
            self.button.grid(row=1, column=2, padx=(8, 0), pady=(4, 0))
            self.bar = ttk.Progressbar(frame, maximum=100)
            self.bar.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(14, 4))
            self.status = ttk.Label(frame, wraplength=560)
            self.status.grid(row=3, column=0, columnspan=3, sticky="w")
            self.log = scrolledtext.ScrolledText(frame, height=9, width=70,
                                                 state="disabled", wrap="word")
            self.log.grid(row=4, column=0, columnspan=3, sticky="nsew", pady=(8, 0))

            self.url.bind("<Return>", lambda _e: self.submit())
            self.url.bind("<KP_Enter>", lambda _e: self.submit())
            self.url.focus_set()
            root.protocol("WM_DELETE_WINDOW", self.close)

            self.busy(True)
            self.status["text"] = "Getting ready (the first launch takes a little longer)..."
            threading.Thread(target=self.prepare, daemon=True).start()
            self.poll()

        def busy(self, on):
            for widget in (self.button, self.toggle):
                widget.state(["disabled" if on else "!disabled"])

        # Worker threads only put messages on the queue; Tk is touched in poll().
        def prepare(self):
            try:
                install_tools()
                update_ytdlp()
                self.messages.put(("ready", None))
            except Exception as error:
                self.messages.put(("broken", f"Setup failed: {error}"))

        def submit(self):
            if self.button.instate(["disabled"]):
                return
            url = self.url.get().strip()
            if not url.lower().startswith(("http://", "https://")):
                self.status["text"] = "Paste a full link starting with https://"
                return
            self.busy(True)
            self.bar["value"] = 0
            self.log["state"] = "normal"
            self.log.delete("1.0", "end")
            self.log["state"] = "disabled"
            self.status["text"] = "Starting..."
            threading.Thread(target=self.download,
                             args=(url, self.audio_only.get()), daemon=True).start()

        def download(self, url, audio_only):
            saved, last_error = None, None
            try:
                outdir = downloads_dir()
                outdir.mkdir(parents=True, exist_ok=True)
                self.process = start(download_args(url, outdir, audio_only))
                if self.closing:
                    stop(self.process)
                for line in self.process.stdout:
                    line = line.strip()
                    if line.startswith("@PROGRESS"):
                        self.messages.put(("progress", line[9:].strip()))
                    elif line.startswith("@SAVED"):
                        saved = line[6:].strip()
                    elif line:
                        if line.startswith("ERROR:"):
                            last_error = line
                        self.messages.put(("log", line))
                code = self.process.wait()
                if code == 0:
                    text = f"Done. Saved to {saved}" if saved else "Done."
                    self.messages.put(("done", text))
                else:
                    self.messages.put(("failed", last_error or f"Failed (code {code})."))
            except Exception as error:
                self.messages.put(("failed", f"Failed: {error}"))

        def poll(self):
            while not self.messages.empty():
                kind, value = self.messages.get()
                if kind == "progress":
                    try:
                        self.bar["value"] = float(value.rstrip("%"))
                        self.status["text"] = f"Downloading... {value}"
                    except ValueError:
                        self.status["text"] = "Downloading..."
                elif kind == "log":
                    self.log["state"] = "normal"
                    self.log.insert("end", value + "\n")
                    self.log.see("end")
                    self.log["state"] = "disabled"
                elif kind == "ready":
                    self.status["text"] = f"Ready. Files are saved to {downloads_dir()}"
                    self.busy(False)
                elif kind == "broken":
                    self.status["text"] = value
                else:
                    self.status["text"] = value
                    self.bar["value"] = 100 if kind == "done" else 0
                    self.busy(False)
            self.root.after(100, self.poll)

        def close(self):
            self.closing = True
            stop(self.process)
            self.root.destroy()

    root = tk.Tk()
    App(root)
    root.mainloop()


def self_test(report):
    """Used by the build: prove the packed app can unpack and run every tool."""
    lines, ok = [], True
    try:
        import tkinter
        lines.append(f"Tk {tkinter.TkVersion}")
        install_tools()
        for name, flag in (("yt-dlp", "--version"), ("ffmpeg", "-version"),
                           ("ffprobe", "-version"), ("deno", "--version")):
            process = start([tool(name), flag])
            output, _ = process.communicate(timeout=180)
            ok = ok and process.returncode == 0
            lines.append(f"{name}: exit {process.returncode}: {output.splitlines()[:1]}")
    except Exception as error:
        ok = False
        lines.append(f"FAILED: {error!r}")
    Path(report).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    if WINDOWS and getattr(sys, "frozen", False):
        import ctypes
        ctypes.windll.kernel32.SetDllDirectoryW(None)
    if len(sys.argv) == 3 and sys.argv[1] == "--self-test":
        sys.exit(self_test(sys.argv[2]))
    run_gui()
