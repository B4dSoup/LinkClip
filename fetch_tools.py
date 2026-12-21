"""Download yt-dlp, ffmpeg, ffprobe and deno for this computer into tools.zip."""
import hashlib
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import time
import zipfile
from pathlib import Path

WORK = Path("tools-download")
YTDLP = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/"
DENO = "https://github.com/denoland/deno/releases/latest/download/"
FFMPEG = "https://github.com/yt-dlp/FFmpeg-Builds/releases/download/latest/"
FFMPEG_MAC_INTEL = "https://evermeet.cx/ffmpeg/"
FFMPEG_MAC_ARM = "https://ffmpeg.martin-riedl.de/redirect/latest/macos/arm64/release/"


def fetch(url, name=None):
    path = WORK / (name or url.rsplit("/", 1)[1])
    print("Downloading", url, flush=True)
    subprocess.run(["curl", "-fsSL", "--retry", "3", "-o", str(path), url], check=True)
    return path


def verify(path, sums_url, name=None):
    """Compare a download with the checksum its publisher lists."""
    text = fetch(sums_url, path.name + ".sums").read_text()
    if name:
        text = "\n".join(l for l in text.splitlines() if l.split()[-1:] and
                         l.split()[-1].lstrip("*") == name)
    published = {h.lower() for h in re.findall(r"\b[0-9a-fA-F]{64}\b", text)}
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    if actual not in published:
        sys.exit(f"Checksum mismatch for {path.name}")


def member(archive, filename):
    """Read one program out of a zip or tar, wherever it sits inside."""
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as z:
            for n in z.namelist():
                if n.rsplit("/", 1)[-1] == filename and "__MACOSX" not in n:
                    return z.read(n)
    else:
        with tarfile.open(archive) as t:
            for m in t:
                if m.isfile() and m.name.rsplit("/", 1)[-1] == filename:
                    return t.extractfile(m).read()
    sys.exit(f"{filename} not found in {archive.name}")


def main():
    arm = platform.machine().lower() in ("arm64", "aarch64")
    if sys.platform == "darwin":
        ytdlp, exe = "yt-dlp_macos", ""
        deno = f"deno-{'aarch64' if arm else 'x86_64'}-apple-darwin.zip"
    elif sys.platform == "win32" and not arm:
        ytdlp, exe, deno = "yt-dlp.exe", ".exe", "deno-x86_64-pc-windows-msvc.zip"
        bundle = "ffmpeg-master-latest-win64-gpl.zip"
    elif sys.platform == "linux" and not arm:
        ytdlp, exe, deno = "yt-dlp_linux", "", "deno-x86_64-unknown-linux-gnu.zip"
        bundle = "ffmpeg-master-latest-linux64-gpl.tar.xz"
    else:
        sys.exit("Unsupported system")

    shutil.rmtree(WORK, ignore_errors=True)
    WORK.mkdir()
    files = {}

    path = fetch(YTDLP + ytdlp)
    verify(path, YTDLP + "SHA2-256SUMS", ytdlp)
    files["yt-dlp" + exe] = path.read_bytes()

    path = fetch(DENO + deno)
    verify(path, DENO + deno + ".sha256sum")
    files["deno" + exe] = member(path, "deno" + exe)

    if sys.platform == "darwin":
        for name in ("ffmpeg", "ffprobe"):
            if arm:
                path = fetch(FFMPEG_MAC_ARM + name + ".zip")
                verify(path, FFMPEG_MAC_ARM + name + ".zip.sha256")
            else:  # this site publishes signatures, not checksums
                path = fetch(f"{FFMPEG_MAC_INTEL}{name}-9.1.zip")
            files[name] = member(path, name)
    else:
        path = fetch(FFMPEG + bundle)
        verify(path, FFMPEG + "checksums.sha256", bundle)
        for name in ("ffmpeg" + exe, "ffprobe" + exe):
            files[name] = member(path, name)

    with zipfile.ZipFile("tools.zip", "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for name, data in files.items():
            z.writestr(name, data)
        z.writestr("BUILD_ID", str(int(time.time())))
    shutil.rmtree(WORK)
    print("Wrote tools.zip", Path("tools.zip").stat().st_size // 2**20, "MB")


if __name__ == "__main__":
    main()
