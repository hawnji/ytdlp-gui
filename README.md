<p align="center"><img src="assets/grabbit.png" width="128" alt="Grabbit"></p>

# Grabbit

A desktop downloader for Windows built on [yt-dlp](https://github.com/yt-dlp/yt-dlp): videos, music and whole playlists from YouTube and well over a thousand other sites, playlists, albums and profiles.

- Video or audio (MP3, M4A, Opus, FLAC, WAV), with separate folders for each
- Several downloads at once, retry failed items, only-new-items syncing
- Preview & clip: scrub a video or song, listen, and download just the part you want
- Search YouTube, YouTube Music and SoundCloud from inside the app
- Pick an exact quality per link, see the file name before you download
- Pick which songs or videos to get from a playlist, album or channel
- A media library with cover art, local file import, audio and video playback, shuffle and repeat
- Unfinished downloads come back after a restart
- Convert files on your computer (pull the audio out of a video, change formats)
- Clipboard watching, drag and drop, dark mode, tray notifications, automatic updates

## Browse and play

Open **Library** to browse covers or switch to the sortable list. **Add files** includes local audio and video without copying them. Double-click a tile to play, or filter the collection and choose **Play all**. Ctrl-click multiple items and press **Play** to queue just those files. **Remove** only removes the library entry.

The player stays available below the download queue when you close the library. Double-click a playing video for full screen and press Esc to return. Right-click a completed download to **Play in Grabbit** or open it externally.

Use **View** to change the accent or hide the sidebar. Drag the divider above **Downloads** to resize the links panel, or click **Expand** beside **Suno playback…**. Repeated links are highlighted and counted.

## Save a Suno song

Paste public Suno songs, share links, playlists, albums or profiles alongside links from other sites and click **Download**. Grabbit saves Suno tracks to your audio folder. **Audio only** uses your chosen audio format. **Video** keeps the original Suno M4A while downloading videos from other sites as usual.

Suno playback defaults to **16×**. Set **Concurrent Download Limit** to **5** to play up to five songs at once. Lower limits are respected, and higher limits still allow at most five simultaneous Suno players. Each song has its own progress bar and Grabbit checks the audio for gaps before saving.

For a Suno-only batch, **Suno playback…** beside **Pick items…** lets you choose the format and switch to 8×, 4× or 1× if playback stalls.

Public playback uses a muted, temporary Edge or Chrome session, FFmpeg and ffprobe. Only save songs you have permission to download. Your personal Suno library still uses **Options → Cookies from** and may charge downloads against your Suno plan.

**Original M4A** keeps the stream's audio codec, which may be Opus. Choose **MP3** or **M4A (AAC)** for players that cannot read Opus in M4A. WAV and FLAC cannot restore detail lost in the streamed audio.

## Screenshots
![Grabbit in light mode: settings sidebar on the left, downloads in progress on the right](docs/screenshot-light.png)

![Grabbit in dark mode, recording a live stream while other downloads run](docs/screenshot-dark.png)

## Get it
Download **Grabbit-windows.zip** from the [Releases](../../releases/latest) page, unzip it and run **Grabbit.exe**. Keep `ffmpeg.exe`, `ffprobe.exe` and `deno.exe` next to it.

Every release lists what changed. The app updates itself from inside (**Update now**), and a new build with the latest yt-dlp is made every week.

## Run from source
`pip install "yt-dlp[default]" pillow pystray playwright ffpyplayer` then `python ytdlp_gui.py` (Python 3.11+), or build the .exe yourself with `build_exe.bat`. Keep `grabbit_media.py` alongside `ytdlp_gui.py`. The library uses FFmpeg to read embedded cover art and video stills.
