"""LinkClip: paste a link, press Enter, get an MP4 in Downloads.

The yt-dlp, ffmpeg, ffprobe and deno programs travel inside the app as
tools.zip. On first launch they are unpacked into the user's app-data folder,
so yt-dlp can update itself there without rebuilding the app.
"""
import json
import os
import queue
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
import zipfile
from array import array
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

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

SEARCH_RESULTS = 20  # how many videos a YouTube search lists
QUEUE_LIMIT = 10  # unfinished downloads, counting the one in progress
YOUTUBE_PAUSE = (5, 10)  # seconds to wait between YouTube downloads, at random

# Browsers whose YouTube sign-in can be used, by the name yt-dlp knows them by.
BROWSERS = {"Firefox": "firefox", "Chrome": "chrome", "Edge": "edge", "Brave": "brave"}
if MAC:
    BROWSERS["Safari"] = "safari"

# Shown in a small window each time the app opens.
SIGNIN_NOTICE = (
    ("Why it's used",
     "YouTube sometimes refuses a download until you sign in, to check that you're not "
     "a bot. Using your sign-in lets LinkClip download as you."),
    ("How it's used",
     "It's optional, and off unless you choose a browser on the Settings tab. LinkClip "
     "then reads the sign-in that browser has already saved on this computer, each time "
     "it downloads from YouTube. It isn't used for other sites."),
    ("What's saved",
     "Only the name of the browser you chose. LinkClip never sees your password, doesn't "
     "keep a copy of your sign-in, and sends nothing to LinkClip's developer."),
    ("Good to know",
     "YouTube may suspend an account that is used for downloading, temporarily or for "
     "good. Consider using a separate account. You can turn this off at any time on the "
     "Settings tab."),
)

# What the Player tab lists, and the names yt-dlp gives to unfinished pieces.
MEDIA_TYPES = {".mp4", ".m4v", ".mov", ".mkv", ".webm", ".m4a", ".mp3", ".aac",
               ".opus", ".ogg", ".flac", ".wav"}
UNFINISHED = re.compile(r"\.(f\d[\w-]*|temp)\.\w+$")
MAX_PICTURE = 960 * 540  # pixels; bigger pictures are too slow for Tk to draw
SOUND_RATE = 48000
SOUND_DELAY = 0.1  # seconds of sound the speakers hold before playing it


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


# ---------- settings ----------

def load_browser():
    """The browser whose YouTube sign-in to use, or None."""
    try:
        text = (data_dir() / "settings.json").read_text(encoding="utf-8")
        name = json.loads(text).get("browser")
    except (OSError, ValueError, AttributeError):
        return None
    return name if name in BROWSERS else None


def save_browser(name):
    """Only the browser's name is kept: never a password or a cookie."""
    data_dir().mkdir(parents=True, exist_ok=True)
    (data_dir() / "settings.json").write_text(json.dumps({"browser": name}),
                                              encoding="utf-8")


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


def start(args, raw=False):
    """Run a program. raw: its output is binary data, not lines of text."""
    options = {}
    if WINDOWS:
        options["creationflags"] = subprocess.CREATE_NO_WINDOW
    else:
        options["start_new_session"] = True
    return subprocess.Popen(
        [str(a) for a in args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL if raw else subprocess.STDOUT,
        encoding=None if raw else "utf-8", errors=None if raw else "replace",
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


def is_youtube(url):
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return host == "youtu.be" or ("." + host).endswith((".youtube.com",
                                                        ".youtube-nocookie.com"))


def explain_block(error, browser):
    """Plain words for errors that would hit every YouTube download, else None."""
    text = (error or "").lower().replace("\u2019", "'")
    # Errors about one video (its age limit, say) mention cookies too; skip those.
    if browser and re.search(r"cookies? database|failed to load cookies|dpapi", text):
        hint = ("Close it and try again, or use Firefox." if browser != "Firefox" else
                "Check that you have signed in to YouTube with it.")
        return f"LinkClip couldn't read your YouTube sign-in from {browser}. {hint}"
    if "not a bot" in text:
        if browser:
            return ("YouTube is still asking for a sign-in. Check that you're signed in to "
                    f"YouTube in {browser}, or wait a while and try again.")
        return ("YouTube wants a sign-in to check you're not a bot. Wait a while and try "
                "again, or choose your browser on the Settings tab.")
    if "try again later" in text or "http error 429" in text:
        return "YouTube says there were too many downloads. Wait an hour or so."
    return None


def download_args(url, outdir, audio_only=False, browser=None):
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
    signin = []
    if browser and is_youtube(url):  # sign-ins to other sites are left alone
        signin = ["--cookies-from-browser", BROWSERS[browser]]
    return [
        tool("yt-dlp"), "--ignore-config", "--encoding", "utf-8", *signin,
        "--ffmpeg-location", tool("ffmpeg").parent,
        "--js-runtimes", f"deno:{tool('deno')}",
        *choice,
        "-o", str(outdir).replace("%", "%%") + "/" + name,
        "--no-playlist",
        "--newline", "--progress-template",
        "download:@PROGRESS %(progress._percent_str)s",
        "--no-quiet", "--print", "before_dl:@TITLE %(title)s",
        "--print", "after_move:@SAVED %(filepath)s",
        "--", url,
    ]


# ---------- searching YouTube ----------

def search_args(query):
    return [
        tool("yt-dlp"), "--ignore-config", "--encoding", "utf-8",
        "--flat-playlist",  # list the results without opening every video
        "--print", "@RESULT %(.{id,title,channel,duration,view_count,live_status})j",
        "--", f"ytsearch{SEARCH_RESULTS}:{query}",
    ]


def parse_result(line):
    """Turn one @RESULT line into a video, or None if it can't be downloaded yet."""
    video = json.loads(line[len("@RESULT"):])
    # A live stream has no end, so downloading it would never finish.
    if not video.get("id") or video.get("live_status") in ("is_live", "is_upcoming"):
        return None
    return video


def video_url(video):
    return "https://www.youtube.com/watch?v=" + video["id"]


def length_text(seconds):
    if seconds is None:
        return ""
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def fetch_thumbnail(video_id, folder):
    """Return the picture as PNG data (Tk can't read JPEG), or None."""
    path = Path(folder) / f"{video_id}.png"
    process = start([
        tool("ffmpeg"), "-loglevel", "error", "-y", "-rw_timeout", "10000000",
        "-i", f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg",
        "-vf", "scale=112:63", "-frames:v", "1", path])
    try:
        process.communicate(timeout=20)
    except subprocess.TimeoutExpired:
        stop(process)
    return path.read_bytes() if process.returncode == 0 and path.exists() else None


def open_in_browser(url):
    if WINDOWS or MAC:
        webbrowser.open(url)
    else:
        start(["xdg-open", url])  # start() keeps our library paths away from it


# ---------- playing files ----------

def media_files():
    """Finished media in Downloads, newest first."""
    found = []
    try:
        for path in downloads_dir().iterdir():
            if (path.suffix.lower() in MEDIA_TYPES and not path.name.startswith(".")
                    and not UNFINISHED.search(path.name)):
                try:
                    found.append((path.stat().st_mtime, path))
                except OSError:
                    pass  # it was just moved or deleted
    except OSError:
        pass
    return [path for _, path in sorted(found, reverse=True)]


def ratio(text, sign):
    """Read a fraction such as 30000/1001 or 16:9. Unknown ones give 0."""
    top, _, bottom = (text or "").partition(sign)
    try:
        return float(top) / float(bottom or 1)
    except (ValueError, ZeroDivisionError):
        return 0


def probe(path):
    process = start([
        tool("ffprobe"), "-v", "error", "-show_entries",
        "format=duration:stream=codec_type,avg_frame_rate,width,height,sample_aspect_ratio"
        ":stream_disposition=attached_pic:stream_side_data=rotation",
        "-of", "json", path])
    output, _ = process.communicate(timeout=60)
    if process.returncode:
        raise RuntimeError("this file can't be read")
    data = json.loads(output[output.index("{"):])
    info = {"duration": float(data.get("format", {}).get("duration") or 0),
            "fps": None, "shape": None, "sound": False}
    for stream in data.get("streams", []):
        if stream.get("codec_type") == "audio":
            info["sound"] = True
        elif (stream.get("codec_type") == "video" and info["fps"] is None
                and not stream.get("disposition", {}).get("attached_pic")):  # cover art
            rate = ratio(stream.get("avg_frame_rate"), "/")
            info["fps"] = min(rate, 30) if rate > 0 else 25
            shape = stream["width"] / stream["height"]
            shape *= ratio(stream.get("sample_aspect_ratio"), ":") or 1
            for extra in stream.get("side_data_list", []):
                if int(extra.get("rotation", 0)) % 180:  # filmed sideways
                    shape = 1 / shape
            info["shape"] = shape  # width over height, as shown
    if info["fps"] is None and not info["sound"]:
        raise RuntimeError("there is nothing to play in this file")
    return info


class Playback:
    """One run of a file from a given position; seeking starts a new one.

    ffmpeg decodes pictures and sound into two short queues. The sound that has
    been played is the clock, and pictures are shown (or skipped) to match it.
    Without sound, the computer's clock is used.
    """
    def __init__(self, path, position, info, size, use_sound, volume):
        self.begin = self.base = position
        self.mark = None  # when self.base was true; None while standing still
        self.fps, self.size, self.volume = info["fps"], size, volume
        self.paused = True
        self.stopped = False
        self.primed = self.fps is None  # sound waits for the first picture
        self.count = 0  # pictures taken from the queue
        self.waiting = None  # the next picture, not due yet
        self.played, self.left = 0, b""
        self.picture_end = None if self.fps else 0.0
        self.sound_end = None if use_sound else 0.0
        self.use_sound = use_sound
        self.pictures, self.sound = queue.Queue(8), queue.Queue(24)
        self.processes = []
        source = [tool("ffmpeg"), "-v", "error", "-ss", f"{position:.3f}", "-i", path]
        if self.fps:
            w, h = size
            shape = (f"fps={self.fps:.4f}:start_time=0,scale=iw*sar:ih,"
                     f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
                     f"format=rgb24,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1")
            self.run([*source, "-map", "0:V:0", "-vf", shape, "-f", "rawvideo", "pipe:1"],
                     w * h * 3, self.pictures)
        if use_sound:
            self.run([*source, "-map", "0:a:0", "-af", "aresample=async=1:first_pts=0",
                      "-f", "s16le", "-ac", "2", "-ar", str(SOUND_RATE), "pipe:1"],
                     16384, self.sound)

    def run(self, args, size, into):
        process = start(args, raw=True)
        self.processes.append(process)
        threading.Thread(target=self.pump, args=(process, size, into), daemon=True).start()

    def pump(self, process, size, into):
        data = True
        while data and not self.stopped:
            data = process.stdout.read(size)
            while not self.stopped:
                try:
                    into.put(data, timeout=0.2)  # empty data marks the end
                    break
                except queue.Full:
                    pass
        process.stdout.close()
        process.wait()

    def position(self):
        base, mark = self.base, self.mark
        if mark is None:
            return base
        passed = time.monotonic() - mark
        # Between two requests for sound the clock runs on, but not for long.
        return max(self.begin, base + (min(passed, 0.15) if self.use_sound else passed))

    def pause(self, on):
        self.base = self.position()
        self.paused = on
        self.mark = None
        if not on and self.primed and not self.use_sound:
            self.mark = time.monotonic()

    def picture(self):
        """The picture to show now, or None if the last one still holds."""
        due = None
        while self.picture_end is None:
            if self.waiting is None:
                try:
                    self.waiting = self.pictures.get_nowait()
                except queue.Empty:
                    break
                if len(self.waiting) < self.size[0] * self.size[1] * 3:
                    self.picture_end = time.monotonic()
                    break
            if self.begin + self.count / self.fps > self.position():
                break
            due, self.waiting = self.waiting, None
            self.count += 1
        if not self.primed and (self.count or self.picture_end is not None):
            self.primed = True
            self.pause(self.paused)  # starts the clock if there is no sound
        return due

    def take_sound(self, frames):
        """Called by the sound library, on its own thread."""
        wanted = frames * 4  # two channels of two bytes
        if self.paused or self.stopped or not self.primed:
            return bytes(wanted)
        data = self.left
        while len(data) < wanted and self.sound_end is None:
            try:
                chunk = self.sound.get_nowait()
            except queue.Empty:
                break
            if not chunk:
                self.sound_end = time.monotonic()
            data += chunk
        data, self.left = data[:wanted], data[wanted:]
        # Silence after the end still counts: the pictures may go on longer.
        self.played += frames if self.sound_end is not None else len(data) // 4
        self.base = self.begin + self.played / SOUND_RATE - SOUND_DELAY
        self.mark = time.monotonic()
        if self.volume < 1:
            samples = array("h", data[:len(data) // 2 * 2])
            data = array("h", [int(s * self.volume) for s in samples]).tobytes()
        return data + bytes(wanted - len(data))

    def ended(self):
        if self.picture_end is None or self.sound_end is None or self.left:
            return False
        return time.monotonic() - max(self.picture_end, self.sound_end) > 2 * SOUND_DELAY

    def stop(self):
        self.stopped = True
        for process in self.processes:
            if process.poll() is None:
                process.kill()


class Speaker:
    def __init__(self):
        import miniaudio
        self.device = miniaudio.PlaybackDevice(
            output_format=miniaudio.SampleFormat.SIGNED16, nchannels=2,
            sample_rate=SOUND_RATE, buffersize_msec=int(SOUND_DELAY * 1000))

    def play(self, playback):
        def feed():
            frames = yield b""
            while True:
                frames = yield playback.take_sound(frames)
        self.device.stop()
        feeder = feed()
        next(feeder)
        self.device.start(feeder)

    def stop(self):
        self.device.stop()

    def close(self):
        self.device.close()


# ---------- windows ----------

def run_gui():
    import tkinter as tk
    from tkinter import font as tkfont
    from tkinter import scrolledtext, ttk

    class Search:
        """The Search tab."""
        def __init__(self, app, parent):
            self.app = app
            self.messages = queue.Queue()
            self.process = None
            self.search_id = 0  # results from an older search are ignored
            self.videos = {}
            self.images = {}  # Tk forgets pictures that nothing refers to

            self.frame = frame = ttk.Frame(parent, padding=16)
            frame.columnconfigure(0, weight=1)
            frame.rowconfigure(2, weight=1)

            ttk.Label(frame, text="Search YouTube").grid(row=0, column=0, sticky="w")
            self.query = ttk.Entry(frame)
            self.query.grid(row=1, column=0, sticky="ew", pady=(4, 0))
            self.search_button = ttk.Button(frame, text="Search", command=self.search)
            self.search_button.grid(row=1, column=1, columnspan=2, sticky="e",
                                    padx=(8, 0), pady=(4, 0))
            self.search_button.state(["disabled"])  # until the tools are unpacked

            ttk.Style(frame).configure("Search.Treeview", rowheight=69)
            self.list = ttk.Treeview(frame, style="Search.Treeview", height=5,
                                     selectmode="extended",
                                     columns=("channel", "length", "views"))
            for column, text, width, anchor in (
                    ("#0", "Video", 400, "w"), ("channel", "Channel", 150, "w"),
                    ("length", "Length", 70, "e"), ("views", "Views", 110, "e")):
                self.list.heading(column, text=text, anchor=anchor)
                self.list.column(column, width=width, anchor=anchor,
                                 stretch=column in ("#0", "channel"))
            self.list.grid(row=2, column=0, columnspan=2, sticky="nsew", pady=(10, 8))
            scroll = ttk.Scrollbar(frame, command=self.list.yview)
            scroll.grid(row=2, column=2, sticky="ns", pady=(10, 8))
            self.list["yscrollcommand"] = scroll.set

            bottom = ttk.Frame(frame)
            bottom.grid(row=3, column=0, columnspan=3, sticky="ew")
            bottom.columnconfigure(0, weight=1)
            self.status = ttk.Label(bottom, text="Type what you're looking for.")
            self.status.grid(row=0, column=0, sticky="w")
            self.watch_button = ttk.Button(bottom, text="Watch in browser",
                                           command=self.watch)
            self.watch_button.grid(row=0, column=2, padx=(8, 0))
            # The same setting as on the Download tab: ticking one ticks both.
            self.toggle = ttk.Checkbutton(bottom, text="Audio only",
                                          variable=app.audio_only)
            self.toggle.grid(row=0, column=1, padx=(8, 0))
            self.download_button = ttk.Button(bottom, text="Add to queue",
                                              command=self.download)
            self.download_button.grid(row=0, column=3, padx=(8, 0))

            self.query.bind("<Return>", lambda _e: self.search())
            self.query.bind("<KP_Enter>", lambda _e: self.search())
            self.list.bind("<Return>", lambda _e: self.download())
            self.list.bind("<Double-1>", self.double_click)
            self.poll()

        def selected(self):
            return [self.videos[video_id] for video_id in self.list.selection()]

        def search(self):
            query = self.query.get().strip()
            if not query or self.search_button.instate(["disabled"]):
                return
            stop(self.process)
            self.process = None
            self.search_id += 1
            self.list.delete(*self.list.get_children())
            self.videos.clear()
            self.images.clear()
            self.status["text"] = "Searching..."
            threading.Thread(target=self.run_search, args=(self.search_id, query),
                             daemon=True).start()

        # Like App, worker threads only put messages on the queue.
        def run_search(self, search_id, query):
            videos, last_error = [], None
            try:
                process = start(search_args(query))
                self.process = process
                if search_id != self.search_id:
                    stop(process)
                for line in process.stdout:
                    line = line.strip()
                    if line.startswith("@RESULT"):
                        video = parse_result(line)
                        if video:
                            videos.append(video)
                            self.messages.put((search_id, "video", video))
                    elif line.startswith("ERROR:"):
                        last_error = line
                code = process.wait()
                if videos:
                    text = f"{len(videos)} videos found."
                elif code:
                    text = "Search failed. " + (last_error or f"(code {code})")
                else:
                    text = "Nothing found."
                self.messages.put((search_id, "status", text))
                self.load_thumbnails(search_id, videos)
            except Exception as error:
                self.messages.put((search_id, "status", f"Search failed: {error}"))

        def load_thumbnails(self, search_id, videos):
            """Pictures are a bonus: a missing one just leaves a gap."""
            def load(video):
                if search_id == self.search_id:
                    data = fetch_thumbnail(video["id"], folder)
                    if data:
                        self.messages.put((search_id, "image", (video["id"], data)))
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
                with ThreadPoolExecutor(4) as pool:
                    list(pool.map(load, videos))

        def poll(self):
            while not self.messages.empty():
                search_id, kind, value = self.messages.get()
                if search_id != self.search_id:
                    continue
                if kind == "video":
                    if value["id"] in self.videos:
                        continue
                    self.videos[value["id"]] = value
                    views = value.get("view_count")
                    self.list.insert("", "end", iid=value["id"],
                                     text=" " + (value.get("title") or "(no title)"),
                                     values=(value.get("channel") or "",
                                             length_text(value.get("duration")),
                                             "" if views is None else f"{views:,}"))
                elif kind == "image":
                    video_id, data = value
                    try:
                        self.images[video_id] = tk.PhotoImage(master=self.frame, data=data)
                        self.list.item(video_id, image=self.images[video_id])
                    except tk.TclError:
                        pass
                else:
                    self.status["text"] = value if len(value) < 90 else value[:87] + "..."
            chosen = len(self.selected())
            self.watch_button.state(["!disabled" if chosen == 1 else "disabled"])
            self.download_button.state(["!disabled" if chosen else "disabled"])
            self.timer = self.frame.after(100, self.poll)

        def double_click(self, event):
            if self.list.identify_row(event.y):  # not the headings
                self.download()

        def download(self):
            videos = self.selected()
            if not videos:
                return
            added, problem = 0, None
            for video in videos:
                refused = self.app.enqueue(video_url(video), video.get("title"))
                if refused:
                    problem = refused
                else:
                    added += 1
            text = f"Added {added} of {len(videos)}. {problem}" if problem else (
                f"Added {added} to the queue.")
            self.status["text"] = problem if problem and len(videos) == 1 else text

        def watch(self):
            videos = self.selected()
            if len(videos) != 1:
                return
            try:
                open_in_browser(video_url(videos[0]))
            except Exception as error:
                self.status["text"] = f"Couldn't open the browser: {error}"

        def close(self):
            self.search_id += 1
            stop(self.process)
            self.frame.after_cancel(self.timer)

    class Player:
        """The Player tab."""
        def __init__(self, parent):
            self.messages = queue.Queue()
            self.files = {}  # list row -> path
            self.path = self.info = self.playback = None
            self.open_id = 0  # a file that is still opening is ignored if replaced
            self.speaker = None
            self.speaker_problem = None
            self.dragging = False
            self.image = self.resize_timer = None

            self.frame = frame = ttk.Frame(parent, padding=16)
            frame.columnconfigure(0, weight=1)
            frame.rowconfigure(0, weight=1)
            panes = ttk.PanedWindow(frame, orient="horizontal")
            panes.grid(row=0, column=0, sticky="nsew")

            side = ttk.Frame(panes)
            side.columnconfigure(0, weight=1)
            side.rowconfigure(0, weight=1)
            self.list = ttk.Treeview(side, selectmode="browse", height=8)
            self.list.heading("#0", text="In your Downloads folder", anchor="w")
            self.list.column("#0", width=230)
            self.list.grid(row=0, column=0, sticky="nsew")
            scroll = ttk.Scrollbar(side, command=self.list.yview)
            scroll.grid(row=0, column=1, sticky="ns")
            self.list["yscrollcommand"] = scroll.set
            panes.add(side, weight=1)

            self.screen = tk.Canvas(panes, width=440, height=250, background="black",
                                    highlightthickness=0)
            panes.add(self.screen, weight=3)

            controls = ttk.Frame(frame)
            controls.grid(row=1, column=0, sticky="ew", pady=(10, 0))
            controls.columnconfigure(1, weight=1)
            self.play_button = ttk.Button(controls, text="Play", width=7,
                                          command=self.toggle)
            self.play_button.grid(row=0, column=0, padx=(0, 10))
            self.seek_bar = ttk.Scale(controls, from_=0, to=1)
            self.seek_bar.grid(row=0, column=1, sticky="ew")
            self.clock = ttk.Label(controls, text="0:00 / 0:00", width=17, anchor="center")
            self.clock.grid(row=0, column=2, padx=6)
            ttk.Label(controls, text="Volume").grid(row=0, column=3, padx=(4, 6))
            self.volume = ttk.Scale(controls, from_=0, to=1, value=1, length=80,
                                    command=self.set_volume)
            self.volume.grid(row=0, column=4)
            self.status = ttk.Label(frame, text="Double-click a file to play it.")
            self.status.grid(row=2, column=0, sticky="w", pady=(8, 0))

            self.list.bind("<Double-1>", self.double_click)
            self.list.bind("<Return>", lambda _e: self.open_selected())
            self.screen.bind("<Button-1>", self.click_screen)
            self.screen.bind("<Configure>", self.resized)
            for widget in (self.list, self.screen):
                widget.bind("<space>", self.press_space)
            self.screen.bind("<Left>", lambda _e: self.skip(-5))
            self.screen.bind("<Right>", lambda _e: self.skip(5))
            for event in ("<Button-1>", "<B1-Motion>", "<ButtonRelease-1>"):
                self.seek_bar.bind(event, self.drag)
            self.tick()

        def refresh(self):
            chosen = self.selected()
            self.list.delete(*self.list.get_children())
            self.files.clear()
            for path in media_files():
                row = self.list.insert("", "end", text=path.name)
                self.files[row] = path
                if path == chosen:
                    self.list.selection_set(row)
            if not self.files:
                self.list.insert("", "end", text="Nothing here yet")

        def selected(self):
            rows = self.list.selection()
            return self.files.get(rows[0]) if rows else None

        def double_click(self, event):
            if self.list.identify_row(event.y):
                self.open_selected()

        def click_screen(self, _event):
            self.screen.focus_set()  # so that the keys work
            self.toggle()

        def press_space(self, _event):
            self.toggle()
            return "break"

        def open_selected(self):
            path = self.selected()
            if path is None:
                return
            self.unload()
            self.open_id += 1
            self.status["text"] = f"Opening {path.name}..."
            threading.Thread(target=self.load, args=(self.open_id, path),
                             daemon=True).start()

        def load(self, open_id, path):
            try:
                self.messages.put((open_id, path, probe(path), None))
            except Exception as error:
                self.messages.put((open_id, path, None, f"Can't play {path.name}: {error}"))

        def loaded(self, path, info):
            if info["sound"] and self.speaker is None:
                try:
                    self.speaker = Speaker()
                    self.speaker_problem = None
                except ImportError:
                    self.speaker_problem = "no sound: run pip install miniaudio"
                except Exception:
                    self.speaker_problem = "no sound: no speakers were found"
            silent = info["sound"] and self.speaker is None
            if silent and not info["fps"]:
                self.status["text"] = f"Can't play {path.name} ({self.speaker_problem})"
                return
            self.path, self.info = path, info
            self.seek_bar["to"] = max(info["duration"], 0.1)
            self.status["text"] = path.name + (
                f" ({self.speaker_problem})" if silent else "")
            if not info["fps"]:
                self.show_note()
            self.play_from(0)

        def show_note(self):
            """There is no picture to show for a sound file."""
            self.screen.delete("all")
            self.screen.create_text(
                self.screen.winfo_width() // 2, self.screen.winfo_height() // 2,
                text="\u266a\n" + self.path.stem, fill="white", justify="center",
                width=max(self.screen.winfo_width() - 40, 100))

        def picture_size(self):
            """The largest size with the video's shape that fits the screen area."""
            if not self.info["fps"]:
                return None
            shape = self.info["shape"]
            h = min(self.screen.winfo_height(), self.screen.winfo_width() / shape,
                    (MAX_PICTURE / shape) ** 0.5)
            return max(round(h * shape) // 2 * 2, 16), max(round(h) // 2 * 2, 16)

        def play_from(self, position, paused=False):
            self.halt()
            try:
                self.playback = Playback(
                    self.path, position, self.info, self.picture_size(),
                    self.info["sound"] and self.speaker is not None,
                    self.volume.get() ** 2)
                self.set_paused(paused)
            except Exception as error:
                self.halt()
                self.status["text"] = f"Can't play {self.path.name}: {error}"

        def set_paused(self, on):
            if self.playback.use_sound:
                if on:
                    self.speaker.stop()
                else:
                    self.speaker.play(self.playback)
            self.playback.pause(on)
            self.play_button["text"] = "Play" if on else "Pause"

        def halt(self):
            if self.playback is not None:
                self.playback.stop()
                if self.playback.use_sound:
                    self.speaker.stop()
                self.playback = None
            self.play_button["text"] = "Play"

        def unload(self):
            self.halt()
            self.path = self.info = None
            self.screen.delete("all")
            self.image = None
            self.show_time(0, 0)

        def toggle(self):
            if self.playback is not None and not self.playback.paused:
                self.set_paused(True)
            elif self.path is None or self.selected() not in (None, self.path):
                self.open_selected()
            elif self.playback is not None:
                self.set_paused(False)
            else:
                self.play_from(0)  # it had finished

        def seek(self, position):
            if self.path is not None:
                position = max(0, min(position, self.info["duration"]))
                self.play_from(position, self.playback is not None and self.playback.paused)

        def skip(self, seconds):
            if self.playback is not None:
                self.seek(self.playback.position() + seconds)

        def drag(self, event):
            """Go where the bar is clicked; ttk would only creep towards it."""
            if self.path is not None:
                self.dragging = event.type != tk.EventType.ButtonRelease
                value = min(max(event.x / max(self.seek_bar.winfo_width(), 1), 0), 1)
                value *= self.info["duration"]
                self.show_time(value, self.info["duration"])
                if not self.dragging:
                    self.seek(value)
            return "break"

        def set_volume(self, _value):
            if self.playback is not None:
                self.playback.volume = self.volume.get() ** 2  # closer to how we hear

        def resized(self, _event):
            if self.resize_timer:
                self.screen.after_cancel(self.resize_timer)
            self.resize_timer = self.screen.after(300, self.fit)

        def fit(self):
            self.resize_timer = None
            if self.path is None:
                return
            if not self.info["fps"]:
                self.show_note()
            elif self.playback is not None and self.playback.size != self.picture_size():
                self.seek(self.playback.position())

        def show_time(self, position, duration):
            self.seek_bar.set(position)
            self.clock["text"] = f"{length_text(position)} / {length_text(duration)}"

        def show_picture(self, data):
            w, h = self.playback.size
            if self.image is None or (self.image.width(), self.image.height()) != (w, h):
                self.image = tk.PhotoImage(master=self.screen, width=w, height=h)
            self.image.configure(data=b"P6 %d %d 255\n" % (w, h) + data)
            self.screen.delete("all")
            self.screen.create_image(self.screen.winfo_width() // 2,
                                     self.screen.winfo_height() // 2, image=self.image)

        def tick(self):
            while not self.messages.empty():
                open_id, path, info, problem = self.messages.get()
                if open_id != self.open_id:
                    continue
                if problem:
                    self.status["text"] = problem
                else:
                    self.loaded(path, info)
            if self.playback is not None:
                data = self.playback.picture()
                if data:
                    self.show_picture(data)
                duration = self.info["duration"]
                if self.playback.ended() and not self.dragging:
                    self.halt()
                    self.show_time(duration, duration)
                elif not self.dragging:
                    self.show_time(min(self.playback.position(), duration), duration)
            self.timer = self.frame.after(100 if self.playback is None else 10, self.tick)

        def close(self):
            self.frame.after_cancel(self.timer)
            self.halt()
            if self.speaker is not None:
                self.speaker.close()

    class Settings:
        """The Settings tab."""
        OFF = "Off"

        def __init__(self, parent):
            self.browser = load_browser()
            self.frame = frame = ttk.Frame(parent, padding=16)
            ttk.Label(frame, text="Use my YouTube sign-in from").grid(
                row=0, column=0, sticky="w")
            self.choice = ttk.Combobox(frame, state="readonly", width=14,
                                       values=[self.OFF, *BROWSERS])
            self.choice.set(self.browser or self.OFF)
            self.choice.grid(row=0, column=1, sticky="w", padx=(10, 0))
            self.choice.bind("<<ComboboxSelected>>", lambda _e: self.changed())
            self.status = ttk.Label(frame)
            self.status.grid(row=1, column=0, columnspan=2, sticky="w", pady=(10, 0))
            notes = [
                "Sign in to YouTube in that browser first. LinkClip then uses that sign-in "
                "for every YouTube download.",
                "YouTube may suspend an account that is used for downloading, "
                "temporarily or for good. Consider using a separate account.",
                "Only the browser's name is saved here, never your password or cookies.",
            ]
            if WINDOWS:
                notes.append("On Windows, Firefox works best. Chrome, Edge and Brave often "
                             "don't let other programs read their sign-ins.")
            if MAC:
                notes.append("Safari only works if LinkClip has Full Disk Access in "
                             "System Settings > Privacy & Security.")
            for row, note in enumerate(notes, 2):
                ttk.Label(frame, text=note, wraplength=560, justify="left").grid(
                    row=row, column=0, columnspan=2, sticky="w", pady=(12, 0))
            self.show()

        def show(self):
            self.status["text"] = (f"On: using your sign-in from {self.browser}."
                                   if self.browser else "Off: downloading without a sign-in.")

        def changed(self):
            name = self.choice.get()
            self.browser = name if name in BROWSERS else None
            self.choice.selection_clear()
            self.show()
            try:
                save_browser(self.browser)
            except OSError as error:
                self.status["text"] += f" (couldn't be saved for next time: {error})"

    def show_signin_notice(root, browser, focus_after):
        """Explain how the YouTube sign-in is used. Returns the window."""
        top = tk.Toplevel(root)
        top.withdraw()  # until it is in place
        top.title("Your YouTube sign-in")
        top.resizable(False, False)
        top.transient(root)

        def close():
            top.destroy()
            focus_after.focus_set()

        top.protocol("WM_DELETE_WINDOW", close)
        frame = ttk.Frame(top, padding=20)
        frame.pack(fill="both", expand=True)
        bold = tkfont.nametofont("TkDefaultFont").copy()
        bold.configure(weight="bold")
        top.bold = bold  # Tk forgets fonts that nothing refers to
        state = f"On, using {browser}" if browser else "Off"
        ttk.Label(frame, text=f"YouTube sign-in is currently: {state}", font=bold).pack(
            anchor="w")
        for heading, text in SIGNIN_NOTICE:
            ttk.Label(frame, text=heading, font=bold).pack(anchor="w", pady=(12, 2))
            ttk.Label(frame, text=text, wraplength=440, justify="left").pack(anchor="w")
        okay = ttk.Button(frame, text="Okay", command=close)
        okay.pack(anchor="e", pady=(18, 0))
        for key in ("<Return>", "<KP_Enter>", "<Escape>"):
            top.bind(key, lambda _e: close())

        root.update_idletasks()
        x = root.winfo_rootx() + (root.winfo_width() - top.winfo_reqwidth()) // 2
        y = root.winfo_rooty() + (root.winfo_height() - top.winfo_reqheight()) // 2
        top.geometry(f"+{max(x, 0)}+{max(y, 0)}")
        top.deiconify()
        top.wait_visibility()
        top.grab_set()  # the main window waits for Okay
        okay.focus_set()
        return top

    class App:
        def __init__(self, root):
            self.root = root
            self.messages = queue.Queue()
            self.process = None
            self.closing = False
            self.items = {}  # queue row -> its download, in order
            self.current = None  # the row being downloaded
            self.finished = []  # outcomes since the queue last stood empty
            self.held = False  # YouTube is refusing: wait for the Resume button
            self.pause_timer = None  # set during the wait between downloads
            self.youtube_ended = None  # when the last YouTube download ended

            root.title(APP_NAME)
            root.minsize(640, 480)
            self.tabs = ttk.Notebook(root)
            self.tabs.pack(fill="both", expand=True)
            frame = ttk.Frame(self.tabs, padding=16)
            self.tabs.add(frame, text="Download")
            self.audio_only = tk.BooleanVar(value=False)
            self.search = Search(self, self.tabs)
            self.tabs.add(self.search.frame, text="Search")
            self.player = Player(self.tabs)
            self.tabs.add(self.player.frame, text="Player")
            self.settings = Settings(self.tabs)
            self.tabs.add(self.settings.frame, text="Settings")
            self.tabs.bind("<<NotebookTabChanged>>", lambda _e: self.tab_changed())
            frame.columnconfigure(0, weight=1)
            frame.rowconfigure(4, weight=1)
            frame.rowconfigure(6, weight=1)

            ttk.Label(frame, text="Video URL").grid(row=0, column=0, sticky="w")
            self.url = ttk.Entry(frame, width=60)
            self.url.grid(row=1, column=0, sticky="ew", pady=(4, 0))
            self.toggle = ttk.Checkbutton(frame, text="Audio only",
                                          variable=self.audio_only)
            self.toggle.grid(row=1, column=1, padx=(10, 2), pady=(4, 0))
            self.button = ttk.Button(frame, text="Enter", command=self.submit)
            self.button.grid(row=1, column=2, padx=(8, 0), pady=(4, 0))
            self.bar = ttk.Progressbar(frame, maximum=100)
            self.bar.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(14, 4))
            self.status = ttk.Label(frame, wraplength=560)
            self.status.grid(row=3, column=0, columnspan=3, sticky="w")

            queue_frame = ttk.Frame(frame)
            queue_frame.grid(row=4, column=0, columnspan=3, sticky="nsew", pady=(10, 0))
            queue_frame.columnconfigure(0, weight=1)
            queue_frame.rowconfigure(0, weight=1)
            self.list = ttk.Treeview(queue_frame, height=6, columns=("type", "state"))
            for column, text, width in (("#0", "Queue", 340), ("type", "Type", 70),
                                        ("state", "Status", 150)):
                self.list.heading(column, text=text, anchor="w")
                self.list.column(column, width=width, anchor="w", stretch=column == "#0")
            self.list.grid(row=0, column=0, sticky="nsew")
            scroll = ttk.Scrollbar(queue_frame, command=self.list.yview)
            scroll.grid(row=0, column=1, sticky="ns")
            self.list["yscrollcommand"] = scroll.set

            buttons = ttk.Frame(frame)
            buttons.grid(row=5, column=0, columnspan=3, sticky="ew", pady=(6, 0))
            buttons.columnconfigure(0, weight=1)
            self.count = ttk.Label(buttons)
            self.count.grid(row=0, column=0, sticky="w")
            self.resume_button = ttk.Button(buttons, text="Resume", command=self.resume)
            self.resume_button.grid(row=0, column=1, padx=(8, 0))
            self.remove_button = ttk.Button(buttons, text="Remove", command=self.remove)
            self.remove_button.grid(row=0, column=2, padx=(8, 0))
            self.clear_button = ttk.Button(buttons, text="Clear finished",
                                           command=self.clear_finished)
            self.clear_button.grid(row=0, column=3, padx=(8, 0))

            self.log = scrolledtext.ScrolledText(frame, height=7, width=70,
                                                 state="disabled", wrap="word")
            self.log.grid(row=6, column=0, columnspan=3, sticky="nsew", pady=(8, 0))

            self.url.bind("<Return>", lambda _e: self.submit())
            self.url.bind("<KP_Enter>", lambda _e: self.submit())
            self.url.focus_set()
            root.protocol("WM_DELETE_WINDOW", self.close)

            for widget in (self.button, self.toggle):
                widget.state(["disabled"])  # until the tools are unpacked
            self.status["text"] = "Getting ready (the first launch takes a little longer)..."
            threading.Thread(target=self.prepare, daemon=True).start()
            self.poll()
            root.after(200, self.show_notice)  # once the main window is up

        def show_notice(self):
            self.notice = show_signin_notice(self.root, self.settings.browser, self.url)

        def refresh_player(self):
            if self.tabs.select() == str(self.player.frame):
                self.player.refresh()

        def tab_changed(self):
            self.refresh_player()
            if self.tabs.select() == str(self.search.frame):
                self.search.query.focus_set()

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
            problem = self.enqueue(url)
            if problem:
                self.status["text"] = problem
            else:
                self.url.delete(0, "end")  # ready for the next link

        def unfinished(self):
            return [item for item in self.items.values()
                    if item["state"] in ("waiting", "active")]

        def enqueue(self, url, title=None):
            """Add a download. Returns the reason if it can't be added."""
            audio_only = self.audio_only.get()
            pending = self.unfinished()
            if any((i["url"], i["audio_only"]) == (url, audio_only) for i in pending):
                return "That one is already in the queue."
            if len(pending) >= QUEUE_LIMIT:
                return f"The queue is full ({QUEUE_LIMIT} at most)."
            row = self.list.insert("", "end", text=title or url,
                                   values=("Audio" if audio_only else "Video", "Waiting"))
            self.items[row] = {"url": url, "audio_only": audio_only, "state": "waiting"}
            self.list.see(row)
            if self.held:
                self.status["text"] = "Added. The queue is paused: click Resume to go on."
            elif self.current is None and self.pause_timer is None:
                self.finished = []
                self.log["state"] = "normal"
                self.log.delete("1.0", "end")
                self.log["state"] = "disabled"
                self.start_next()
            return None

        def next_waiting(self):
            return next((row for row, item in self.items.items()
                         if item["state"] == "waiting"), None)

        def start_next(self):
            """Start the next download, after a pause if YouTube needs one."""
            self.pause_timer = None
            row = self.next_waiting()
            if row is None:
                self.show_summary()
                return
            if is_youtube(self.items[row]["url"]) and self.youtube_ended is not None:
                wait = (random.uniform(*YOUTUBE_PAUSE)
                        - (time.monotonic() - self.youtube_ended))
                if wait > 0:
                    self.bar["value"] = 0
                    self.status["text"] = ("Pausing a few seconds before the next download, "
                                           "so YouTube is less likely to block you...")
                    self.pause_timer = self.root.after(int(wait * 1000), self.begin)
                    return
            self.begin()

        def begin(self):
            self.pause_timer = None
            self.current = self.next_waiting()
            if self.current is None:  # it was removed during the pause
                self.show_summary()
                return
            item = self.items[self.current]
            item["state"] = "active"
            self.list.set(self.current, "state", "Starting...")
            self.bar["value"] = 0
            self.status["text"] = "Starting..."
            threading.Thread(target=self.download, daemon=True, args=(
                item["url"], item["audio_only"], self.settings.browser)).start()

        def finish(self, kind, text):
            """The current download ended: note how, then start the next one."""
            row, self.current = self.current, None
            item = self.items[row]
            if is_youtube(item["url"]):
                self.youtube_ended = time.monotonic()
            if kind == "blocked":
                # The rest would fail the same way, so keep them all for later.
                item["state"] = "waiting"
                self.list.set(row, "state", "Waiting (blocked)")
                self.held = True
                self.bar["value"] = 0
                self.status["text"] = text + " Then click Resume."
                return
            item["state"] = kind
            self.list.set(row, "state", {
                "done": "Done", "exists": "Name already exists"}.get(kind, "Failed"))
            self.finished.append((kind, text))
            self.refresh_player()
            self.start_next()

        def show_summary(self):
            """The queue is empty: say how it went."""
            if not self.finished:
                self.status["text"] = "The queue is empty."
                return
            kinds = [kind for kind, _ in self.finished]
            self.bar["value"] = 0 if kinds[-1] == "failed" else 100
            total, failed = len(kinds), kinds.count("failed")
            skipped = kinds.count("exists")
            text = self.finished[-1][1]
            if total > 1:
                text = f"Queue finished: {total - failed - skipped} saved"
                if skipped:
                    text += f", {skipped} not saved (name already exists)"
                if failed:
                    text += f", {failed} failed (details below)"
                text += "."
            self.status["text"] = text

        def resume(self):
            if self.held:
                self.held = False
                self.start_next()

        def remove(self):
            for row in self.list.selection():
                if row != self.current:
                    self.list.delete(row)
                    del self.items[row]
            if self.held and self.next_waiting() is None:
                self.held = False
                self.show_summary()

        def clear_finished(self):
            for row, item in list(self.items.items()):
                if item["state"] not in ("waiting", "active"):
                    self.list.delete(row)
                    del self.items[row]

        def download(self, url, audio_only, browser):
            saved, last_error, existing = None, None, set()
            try:
                outdir = downloads_dir()
                outdir.mkdir(parents=True, exist_ok=True)
                self.process = start(
                    download_args(url, outdir, audio_only, browser))
                if self.closing:
                    stop(self.process)
                for line in self.process.stdout:
                    line = line.strip()
                    if line.startswith("@PROGRESS"):
                        self.messages.put(("progress", line[9:].strip()))
                    elif line.startswith("@SAVED"):
                        saved = line[6:].strip()
                    elif line.startswith("@TITLE"):
                        self.messages.put(("title", line[6:].strip()))
                    elif line:
                        if line.endswith(" has already been downloaded"):
                            existing.add(line[len("[download] "):
                                              -len(" has already been downloaded")])
                        if line.startswith("ERROR:"):
                            last_error = line
                        self.messages.put(("log", line))
                code = self.process.wait()
                if code == 0 and saved in existing:
                    self.messages.put(("exists", "Nothing new was saved, because this file "
                                                 f"already exists: {saved}"))
                elif code == 0:
                    text = f"Done. Saved to {saved}" if saved else "Done."
                    self.messages.put(("done", text))
                elif is_youtube(url) and explain_block(last_error, browser):
                    self.messages.put(("blocked", explain_block(last_error, browser)))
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
                        self.list.set(self.current, "state", f"Downloading {value}")
                    except ValueError:
                        self.status["text"] = "Downloading..."
                elif kind == "log":
                    self.log["state"] = "normal"
                    self.log.insert("end", value + "\n")
                    self.log.see("end")
                    self.log["state"] = "disabled"
                elif kind == "ready":
                    self.status["text"] = f"Ready. Files are saved to {downloads_dir()}"
                    for widget in (self.button, self.toggle, self.search.search_button):
                        widget.state(["!disabled"])
                elif kind == "title":
                    self.list.item(self.current, text=value)
                elif kind == "broken":
                    self.status["text"] = value
                else:
                    self.finish(kind, value)
            self.count["text"] = f"{len(self.unfinished())} of {QUEUE_LIMIT} in the queue"
            self.resume_button.state(["!disabled" if self.held else "disabled"])
            removable = any(row != self.current for row in self.list.selection())
            self.remove_button.state(["!disabled" if removable else "disabled"])
            clearable = len(self.items) > len(self.unfinished())
            self.clear_button.state(["!disabled" if clearable else "disabled"])
            self.root.after(100, self.poll)

        def close(self):
            self.closing = True
            self.search.close()
            self.player.close()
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
        import miniaudio  # sound for the Player tab
        lines.append(f"miniaudio {miniaudio.__version__}")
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
