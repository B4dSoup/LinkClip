<img src="assets/logo.png" alt="LinkClip" width="440">

# LinkClip

Paste a video link, press Enter, and an MP4 (720p where available) is saved to
a LinkClip folder inside your Downloads folder. Tick **Audio only** to save just
the sound as an M4A file. Nothing else needs to be installed.

Don't have a link? Open the **Search** tab, type what you're looking for,
then double-click a result to download it, or select several (Ctrl-click, or
Cmd-click on a Mac) and click **Add to queue**. Live streams are left out of the
results.

Up to 10 videos can be in the queue. They download one at a time, in order.
**Audio only** applies to whatever you add while it is ticked, on either tab.
Closing the app stops the current download and forgets the rest of the queue.

The **Player** tab plays the videos and sound files in that LinkClip folder.
Double-click one to start it. Click the picture or press Space to pause, and
click the picture once to use the left and right arrow keys to skip 5 seconds.

Only download videos you have the right to download.

## Opening it the first time

The app isn't signed with a paid developer certificate, so your computer will
warn you once.

- **Windows:** right-click the zip, choose Extract All, and open
  `LinkClip.exe` from the extracted folder. Keep the folder together.
  If SmartScreen appears, click More info, then Run anyway.
- **Mac:** unzip and try to open the app. When it's blocked, go to System
  Settings > Privacy & Security, scroll down, and click Open Anyway.
  Choose the Intel or Apple Silicon download to match Apple menu > About This Mac.
  If Open Anyway isn't there, move the app to your Applications folder, run this
  in Terminal, and open the app again. It clears the "downloaded from the
  internet" flag for this app only:

      xattr -dr com.apple.quarantine "/Applications/LinkClip.app"

- **Linux (64-bit Intel/AMD):** extract the archive and run `LinkClip`
  inside the folder.

The first launch takes longer because it unpacks its tools. The app checks for
yt-dlp updates once a day when it opens.

## If YouTube asks you to sign in

YouTube sometimes refuses downloads until you sign in. LinkClip then pauses the
queue and keeps your videos in it. Turn off any VPN, wait a while, and click
**Resume**. LinkClip also waits 5 to 10 seconds between YouTube downloads to
make this less likely.

If it keeps happening, sign in to YouTube in your browser, then choose that
browser on the **Settings** tab. LinkClip remembers the choice and uses that
sign-in for every YouTube download. It saves only the browser's name, never your
password or cookies. YouTube may suspend accounts used for downloading, so
consider a separate account. On Windows, Firefox works best. A short explanation of
this appears each time the app opens.

## Building it

On GitHub: Actions > Build apps > Run workflow. The finished downloads appear
under Releases.

On your own computer, with Python 3.10 or newer that includes Tk:

    python3 -m pip install miniaudio
    python3 fetch_tools.py
    python3 app.py

## Changing the quality or audio type

Edit the settings near the top of `app.py`, then build again. For 1080p, change
`res:720` to `res:1080`. For MP3 files, change `AUDIO_TYPE` to `"mp3"`.

## Licenses

See `licenses/NOTICES.txt`.
