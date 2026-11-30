# YT Cutter

A small local app for downloading a YouTube video and trimming it.

![YT Cutter screenshot](docs/screenshot.png)

## Requirements
- Python 3.10+ (with tkinter, which the standard Windows installer includes)
- ffmpeg on PATH (`winget install Gyan.FFmpeg`)

## Run
Double-click `run.bat`. The first run creates `.venv` and installs `yt-dlp`.

## Use
1. **Download**: paste a URL, optionally click *Fetch info*, pick a quality, then click *Download*.
   Files go to `downloads\` unless you choose another folder.
2. **Trim**: the downloaded file loads into the preview automatically, or you can *Browse* for any local video.
   - Drag the **yellow handles** on the filmstrip to choose what to keep. The preview shows the frame under the handle.
   - Click or drag anywhere else on the filmstrip to move the playhead. Click the video or press **Space** to play the selection (tick *Loop* to repeat it).
   - Keys: **←/→** step 1s (**Shift** for 5s). **I** / **O** set the start / end at the playhead.
   - You can also type exact times (`1:23`, `00:01:23.5`, or `83`) and press Enter.
   - Click **Cut**.
     - *Fast* mode copies the streams without re-encoding. It is instant, but the clip starts at the next keyframe after your start point.
     - *Precise* mode re-encodes the clip so it cuts at the exact time. It is slower.

The **Dark mode** checkbox in the top-right corner switches themes. The app remembers your choice in `settings.json`.

To update yt-dlp when YouTube changes something:
`.venv\Scripts\python -m pip install -U yt-dlp`
