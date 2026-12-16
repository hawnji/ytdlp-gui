<p align="center"><img src="assets/grabbit.png" width="128" alt="Grabbit"></p>

# Grabbit

A desktop downloader for Windows built on [yt-dlp](https://github.com/yt-dlp/yt-dlp): videos, music and whole playlists from YouTube and well over a thousand other sites, playlists, albums and profiles.

- Video or audio (MP3, M4A, Opus, FLAC, WAV), with separate folders for each
- Several downloads at once, retry failed items, only-new-items syncing
- Preview & clip: scrub a video or song, listen, and download just the part you want
- Search YouTube, YouTube Music and SoundCloud from inside the app
- Pick an exact quality per link, see the file name before you download
- Pick which songs or videos to get from a playlist, album or channel
- A library of everything you've downloaded, and unfinished downloads come back after a restart
- Convert files on your computer (pull the audio out of a video, change formats)
- Clipboard watching, drag and drop, dark mode, tray notifications, automatic updates

## Save a Suno song

For a direct file, use **Download**. Suno may require a signed-in browser under **Options → Cookies from** and may charge a download against your plan.

For public songs you have permission to save, **Suno playback** uses a muted, temporary Edge or Chrome session. It needs FFmpeg and ffprobe. No browser extension, tab sharing or Suno login is required.

1. Paste Suno songs, share links, playlists, albums or public profiles, one per line.
2. Click **Suno playback…** below the link box. Choose a format and playback speed, then click **Save audio**.
3. Grabbit processes one song at a time and checks the audio for gaps before saving it to your audio folder. If playback stalls, try **1×**.

**Original M4A** keeps the stream's audio codec, which may be Opus. Choose **MP3** or **M4A (AAC)** for players that cannot read Opus in M4A. WAV and FLAC cannot restore detail lost in the streamed audio.

## Screenshots
![Grabbit in light mode: settings sidebar on the left, downloads in progress on the right](docs/screenshot-light.png)

![Grabbit in dark mode, recording a live stream while other downloads run](docs/screenshot-dark.png)

## Get it
Download **Grabbit-windows.zip** from the [Releases](../../releases/latest) page, unzip it and run **Grabbit.exe**. Keep `ffmpeg.exe`, `ffprobe.exe` and `deno.exe` next to it.

Every release lists what changed. The app updates itself from inside (**Update now**), and a new build with the latest yt-dlp is made every week.

## Run from source
`pip install "yt-dlp[default]" pillow pystray playwright` then `python ytdlp_gui.py` (Python 3.11+), or build the .exe yourself with `build_exe.bat`.
