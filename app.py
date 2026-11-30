"""YT Cutter - download a YouTube video and trim it. Tkinter + yt-dlp + ffmpeg."""

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT = os.path.join(APP_DIR, "downloads")
NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
PLAY_FPS = 25

QUALITIES = {
    "Best (mp4)": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best",
    "1080p": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=1080]+bestaudio/best[height<=1080]/best",
    "720p": "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=720]+bestaudio/best[height<=720]/best",
    "480p": "bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=480]+bestaudio/best[height<=480]/best",
    "Audio only (mp3)": "bestaudio/best",
}


# ---------- helpers ----------

def parse_time(text):
    """'83', '1:23', '00:01:23.5' -> seconds (float). Raises ValueError."""
    text = text.strip()
    if not text:
        raise ValueError("Time is empty.")
    parts = text.split(":")
    if len(parts) > 3:
        raise ValueError(f"Invalid time '{text}'.")
    secs = 0.0
    for p in parts:
        try:
            secs = secs * 60 + float(p)
        except ValueError:
            raise ValueError(f"Invalid time '{text}'. Use e.g. 83, 1:23 or 00:01:23.5") from None
    if secs < 0:
        raise ValueError("Time can't be negative.")
    return secs


def fmt_time(secs):
    secs = max(0.0, secs)
    h = int(secs // 3600)
    m = int(secs % 3600 // 60)
    s = secs % 60
    return f"{h:02d}:{m:02d}:{s:06.3f}" if h else f"{m:02d}:{s:06.3f}"


def find_tool(name):
    return shutil.which(name)


def probe_media(path):
    """Return dict(duration, width, height, audio, start); width/height are 0 for audio-only.
    duration is None if the file can't be read."""
    info = {"duration": None, "width": 0, "height": 0, "audio": False, "start": 0.0}
    ffprobe = find_tool("ffprobe")
    if not ffprobe:
        return info
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries",
             "format=duration,start_time:stream=codec_type,width,height", "-of", "json", path],
            capture_output=True, text=True, creationflags=NO_WINDOW, timeout=30,
        ).stdout
        data = json.loads(out)
        info["duration"] = float(data["format"]["duration"])
        try:
            info["start"] = float(data["format"].get("start_time", 0) or 0)
        except ValueError:
            pass
        for s in data.get("streams", []):
            if s.get("codec_type") == "video" and s.get("width") and not info["width"]:
                info["width"], info["height"] = int(s["width"]), int(s["height"])
            elif s.get("codec_type") == "audio":
                info["audio"] = True
    except (ValueError, KeyError, subprocess.SubprocessError):
        pass
    return info


def probe_duration(path):
    return probe_media(path)["duration"]


class AudioClock:
    """Follows ffplay's status line (its real audio position) so video can stay locked to it."""

    _re = re.compile(rb"(-?\d+\.\d+)\s+M-A:")

    def __init__(self, offset=0.0):
        self.offset = offset      # container start_time, so the clock matches our 0-based times
        self.value = None
        self.stamp = 0.0

    def follow(self, stream):
        buf = b""
        while True:
            chunk = stream.read1(4096) if hasattr(stream, "read1") else stream.read(4096)
            if not chunk:
                return
            buf = (buf + chunk)[-4096:]
            *lines, buf = re.split(rb"[\r\n]", buf)
            for line in reversed(lines):
                m = self._re.search(line)
                if m:
                    self.value = float(m.group(1)) - self.offset
                    self.stamp = time.perf_counter()
                    break

    def now(self):
        """Current audio position (extrapolated between status updates), or None before audio starts."""
        if self.value is None:
            return None
        return self.value + (time.perf_counter() - self.stamp)


def next_keyframe(path, t):
    """First video keyframe time >= t (within a 30s window), or t if none/unknown."""
    ffprobe = find_tool("ffprobe")
    if not ffprobe:
        return t
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "v:0", "-read_intervals", f"{max(0, t - 1)}%+31",
             "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0", path],
            capture_output=True, text=True, creationflags=NO_WINDOW, timeout=60,
        ).stdout
    except subprocess.SubprocessError:
        return t
    for line in out.splitlines():
        parts = line.split(",")
        if len(parts) >= 2 and "K" in parts[1]:
            try:
                kt = float(parts[0])
            except ValueError:
                continue
            if kt >= t - 0.01:
                return kt
    return t


def grab_frame(src, t, w, h, crop=False):
    """Decode one frame at time t, scaled to w x h, as PPM bytes (or None)."""
    ffmpeg = find_tool("ffmpeg")
    if not ffmpeg:
        return None
    vf = (f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}" if crop
          else f"scale={w}:{h}")
    for tt in (t, max(0.0, t - 0.5), max(0.0, t - 2)):  # seeking to the very end yields nothing
        try:
            data = subprocess.run(
                [ffmpeg, "-v", "error", "-ss", f"{tt:.3f}", "-i", src, "-frames:v", "1", "-vf", vf,
                 "-f", "image2pipe", "-c:v", "ppm", "pipe:1"],
                capture_output=True, creationflags=NO_WINDOW, timeout=30,
            ).stdout
        except subprocess.SubprocessError:
            return None
        if data:
            return data
    return None


def fit_size(vw, vh, cw, ch):
    """Largest even-sized w x h with the video's aspect ratio inside cw x ch."""
    if vw <= 0 or vh <= 0 or cw < 4 or ch < 4:
        return 0, 0
    s = min(cw / vw, ch / vh)
    return max(2, int(vw * s) // 2 * 2), max(2, int(vh * s) // 2 * 2)


SETTINGS_FILE = os.path.join(APP_DIR, "settings.json")


def load_settings():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(data):
    try:
        with open(SETTINGS_FILE, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
    except OSError:
        pass


def safe_stamp(secs):
    return fmt_time(secs).replace(":", "-").replace(".", "_")


# ---------- timeline widget ----------

class Timeline(tk.Canvas):
    """Filmstrip with draggable start/end handles and a playhead."""

    H = 72
    PAD = 14       # horizontal padding so handles stay grabbable at the edges
    HW = 10        # handle width
    TOP = 16       # space above strip for the playhead knob
    ACCENT = "#f5c518"

    def __init__(self, master, on_range, on_seek, on_press):
        k = max(1.0, master.winfo_fpixels("1i") / 96)
        self.H, self.PAD, self.HW, self.TOP = int(self.H * k), int(self.PAD * k), int(self.HW * k), int(self.TOP * k)
        super().__init__(master, height=self.H, bg="#202020", highlightthickness=0, cursor="hand2")
        self.on_range, self.on_seek, self.on_press = on_range, on_seek, on_press
        self.duration = 0.0
        self.start = self.end = self.pos = 0.0
        self.thumbs = []
        self.drag = None
        self.bind("<Configure>", lambda e: self.redraw())
        self.bind("<ButtonPress-1>", self._press)
        self.bind("<B1-Motion>", self._motion)
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<Motion>", self._hover)

    # geometry
    def _width(self):
        return max(self.winfo_width(), 2 * self.PAD + 10)

    def x_of(self, t):
        if self.duration <= 0:
            return self.PAD
        return self.PAD + t / self.duration * (self._width() - 2 * self.PAD)

    def t_of(self, x):
        if self.duration <= 0:
            return 0.0
        frac = (x - self.PAD) / (self._width() - 2 * self.PAD)
        return min(max(frac, 0.0), 1.0) * self.duration

    def strip_slot(self, n):
        return max(8, int((self._width() - 2 * self.PAD) / n)), self.H - self.TOP - 6

    # state
    def set_media(self, duration):
        self.duration = duration
        self.start, self.end, self.pos = 0.0, duration, 0.0
        self.thumbs = []
        self.redraw()

    def set_thumbs(self, thumbs):
        self.thumbs = thumbs
        self.redraw()

    def set_range(self, start, end):
        self.start, self.end = start, end
        self._draw_sel()

    def set_pos(self, t):
        self.pos = min(max(t, 0.0), self.duration)
        self._draw_playhead()

    # drawing
    def redraw(self):
        self.delete("all")
        y0, y1 = self.TOP, self.H - 6
        x0, x1 = self.PAD, self._width() - self.PAD
        self.create_rectangle(x0, y0, x1, y1, fill="#3a3a3a", outline="", tags="bg")
        if self.thumbs:
            slot = (x1 - x0) / len(self.thumbs)
            for i, img in enumerate(self.thumbs):
                self.create_image(x0 + i * slot, y0, image=img, anchor="nw", tags="bg")
            # clip any overhang past the strip end
            self.create_rectangle(x1, 0, self._width(), self.H, fill="#202020", outline="", tags="bg")
        self._draw_sel()

    def _draw_sel(self):
        self.delete("sel")
        if self.duration <= 0:
            self._draw_playhead()
            return
        y0, y1 = self.TOP, self.H - 6
        x0, x1 = self.PAD, self._width() - self.PAD
        xs, xe = self.x_of(self.start), self.x_of(self.end)
        # dim the parts that will be cut away
        for a, b in ((x0, xs), (xe, x1)):
            if b - a > 0.5:
                self.create_rectangle(a, y0, b, y1, fill="black", stipple="gray75", outline="", tags="sel")
        # selection frame + handles
        self.create_rectangle(xs, y0 - 3, xe, y0, fill=self.ACCENT, outline="", tags="sel")
        self.create_rectangle(xs, y1, xe, y1 + 3, fill=self.ACCENT, outline="", tags="sel")
        for hx0, hx1 in ((xs - self.HW, xs), (xe, xe + self.HW)):
            self.create_rectangle(hx0, y0 - 3, hx1, y1 + 3, fill=self.ACCENT, outline="", tags="sel")
            mx = (hx0 + hx1) / 2
            for dy in (-6, 0, 6):
                my = (y0 + y1) / 2 + dy
                self.create_line(mx - 2, my, mx + 2, my, fill="#5a4a00", width=2, tags="sel")
        self._draw_playhead()

    def _draw_playhead(self):
        self.delete("ph")
        if self.duration <= 0:
            return
        x = self.x_of(self.pos)
        self.create_line(x, 6, x, self.H - 2, fill="white", width=2, tags="ph")
        self.create_polygon(x - 6, 0, x + 6, 0, x, 8, fill="white", outline="", tags="ph")

    # interaction
    def _hit(self, x):
        xs, xe = self.x_of(self.start), self.x_of(self.end)
        in_left = xs - self.HW - 4 <= x <= xs + 4
        in_right = xe - 4 <= x <= xe + self.HW + 4
        if in_left and in_right:  # handles overlap: pick by side
            return "start" if x < (xs + xe) / 2 else "end"
        if in_left:
            return "start"
        if in_right:
            return "end"
        return "pos"

    def _hover(self, e):
        if self.duration > 0:
            self.configure(cursor="sb_h_double_arrow" if self._hit(e.x) != "pos" else "hand2")

    def _press(self, e):
        if self.duration <= 0:
            return
        self.focus_set()
        self.on_press()
        self.drag = self._hit(e.x)
        self._motion(e)

    def _motion(self, e):
        if not self.drag or self.duration <= 0:
            return
        min_len = min(0.1, self.duration / 2)
        t = self.t_of(e.x)
        if self.drag == "start":
            self.start = min(t, self.end - min_len)
            self.pos = self.start
            self._draw_sel()
            self.on_range(self.start, self.end, "start")
        elif self.drag == "end":
            self.end = max(t, self.start + min_len)
            self.pos = self.end
            self._draw_sel()
            self.on_range(self.start, self.end, "end")
        else:
            self.set_pos(t)
            self.on_seek(self.pos)

    def _release(self, e):
        self.drag = None


# ---------- embedded player ----------

class Player:
    """Shows frames on a Canvas; plays a time range with ffmpeg (video) + ffplay (audio)."""

    def __init__(self, app, canvas):
        self.app = app
        self.canvas = canvas
        self.src = None
        self.vw = self.vh = 0
        self.has_audio, self.start_offset = True, 0.0
        self.photo = None
        self.item = None
        self.playing = False
        self._procs = []
        self._gen = 0                 # bumps on every play/stop/load to cancel stale work
        self._want = None             # pending still-frame request
        self._grab_lock = threading.Lock()
        self._grab_running = False
        self._frame_pending = False
        self._latest = None

    def load(self, src, vw, vh, has_audio=True, start_offset=0.0):
        self.stop()
        self.src, self.vw, self.vh = src, vw, vh
        self.has_audio, self.start_offset = has_audio, start_offset
        self.canvas.delete("all")
        self.item = None
        if not vw:
            self.canvas.create_text(self._cw() / 2, self._ch() / 2, text="♪  Audio only",
                                    fill="#aaa", font=("Segoe UI", 18), tags="msg")

    def placeholder(self, text):
        self.stop()
        self.src = None
        self.canvas.delete("all")
        self.item = None
        self.canvas.create_text(self._cw() / 2, self._ch() / 2, text=text, fill="#888",
                                font=("Segoe UI", 13), justify="center", tags="msg")

    def _cw(self):
        return max(self.canvas.winfo_width(), 1)

    def _ch(self):
        return max(self.canvas.winfo_height(), 1)

    def display_size(self):
        return fit_size(self.vw, self.vh, self._cw(), self._ch())

    def _show_ppm(self, data):
        try:
            self.photo = tk.PhotoImage(data=data)
        except tk.TclError:
            return
        cx, cy = self._cw() / 2, self._ch() / 2
        if self.item is None:
            self.canvas.delete("msg")
            self.item = self.canvas.create_image(cx, cy, image=self.photo)
        else:
            self.canvas.coords(self.item, cx, cy)
            self.canvas.itemconfigure(self.item, image=self.photo)

    # --- still frames (debounced: only the latest request is rendered) ---
    def show(self, t):
        if not self.src or not self.vw or self.playing:
            return
        w, h = self.display_size()
        if not w:
            return
        with self._grab_lock:
            self._want = (t, w, h, self._gen)
            if self._grab_running:
                return
            self._grab_running = True
        threading.Thread(target=self._grab_loop, daemon=True).start()

    def _grab_loop(self):
        while True:
            with self._grab_lock:
                req, self._want = self._want, None
                if req is None:
                    self._grab_running = False
                    return
            t, w, h, gen = req
            data = grab_frame(self.src, t, w, h)
            if data and gen == self._gen:
                self.app.ui(self._show_if_current, data, gen)

    def _show_if_current(self, data, gen):
        if gen == self._gen and not self.playing:
            self._show_ppm(data)

    # --- playback ---
    def play(self, t_from, t_to, on_tick, on_done):
        self.stop()
        if not self.src or t_to - t_from < 0.05:
            return
        self.playing = True
        gen = self._gen
        w, h = self.display_size() if self.vw else (0, 0)
        threading.Thread(target=self._play_worker, args=(gen, t_from, t_to, w, h, on_tick, on_done),
                         daemon=True).start()

    def _play_worker(self, gen, t_from, t_to, w, h, on_tick, on_done):
        """Video frames are slaved to ffplay's audio clock (the audio device sets the pace).
        Late frames are dropped; if decoding falls far behind, the decoder restarts at the
        current audio position, so drift can never accumulate."""
        ffplay, ffmpeg = find_tool("ffplay"), find_tool("ffmpeg")
        frame_bytes = w * h * 3
        header = f"P6 {w} {h} 255\n".encode()
        # ffmpeg decodes the audio from exactly t_from and pipes it to ffplay, whose clock then
        # starts at 0 (ffplay's own -ss jumps to the previous keyframe, putting audio out of sync)
        clock = AudioClock(offset=-t_from)
        wall = {"t0": None}  # fallback clock when there's no audio (or ffplay never reports)

        fps = PLAY_FPS  # lowered automatically if this machine can't decode fast enough

        def open_video(at):
            p = subprocess.Popen(
                [ffmpeg, "-v", "error", "-ss", f"{at:.3f}", "-i", self.src, "-t", f"{t_to - at:.3f}",
                 "-an", "-sn", "-vf", f"scale={w}:{h}:flags=fast_bilinear,fps={fps}",
                 "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=NO_WINDOW, bufsize=frame_bytes * 4)
            self._procs.append(p)
            return p

        def master():
            c = clock.now()
            if c is not None:
                return c
            if wall["t0"] is None:
                if audio is not None and time.perf_counter() - started < 3.0:
                    return None  # still waiting for audio to start
                wall["t0"] = time.perf_counter()
            return t_from + (time.perf_counter() - wall["t0"])

        audio = None
        started = time.perf_counter()
        try:
            if self.has_audio and ffplay and ffmpeg:
                decoder = subprocess.Popen(
                    [ffmpeg, "-v", "error", "-ss", f"{t_from:.3f}", "-i", self.src, "-t", f"{t_to - t_from:.3f}",
                     "-vn", "-sn", "-ac", "2", "-ar", "48000", "-f", "wav", "pipe:1"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    creationflags=NO_WINDOW)
                self._procs.append(decoder)
                audio = subprocess.Popen(
                    [ffplay, "-nodisp", "-autoexit", "-stats", "-loglevel", "info", "-f", "wav", "-i", "pipe:0"],
                    stdin=decoder.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                    creationflags=NO_WINDOW)
                decoder.stdout.close()  # ffplay owns the read end now
                self._procs.append(audio)
                threading.Thread(target=clock.follow, args=(audio.stderr,), daemon=True).start()

            video = open_video(t_from) if (w and ffmpeg) else None
            v_start, i, first = t_from, 0, True
            last_tick = 0.0
            while gen == self._gen:
                if video:
                    buf = video.stdout.read(frame_bytes)
                    if len(buf) < frame_bytes:
                        video = None  # video done; keep going on the clock until t_to
                        continue
                    ft = v_start + i / fps
                    i += 1
                    if first:  # show the first frame right away while audio spins up
                        self._push_frame(header + buf, gen)
                        first = False
                    m = master()
                    while gen == self._gen and (m is None or m < ft):
                        time.sleep(0.005 if m is None else min(ft - m, 0.02))
                        m = master()
                    if gen != self._gen:
                        break
                    lag = m - ft
                    if lag > 0.6 and m < t_to - 0.3:
                        # decoder can't keep up: jump it to where the audio is now (+ a little lead)
                        try:
                            video.kill()
                        except OSError:
                            pass
                        fps = max(10, int(fps * 0.75))  # ease the load so it can keep up
                        v_start, i = min(m + 0.3, t_to), 0
                        video = open_video(v_start)
                        continue
                    self._push_frame(header + buf, gen)  # slightly late is better than blank
                    cur = ft
                else:
                    m = master()
                    if m is None:
                        time.sleep(0.005)
                        continue
                    if m >= t_to - 0.01:
                        break
                    if audio is not None and audio.poll() is not None and clock.value is not None \
                            and time.perf_counter() - clock.stamp > 0.5:
                        break  # ffplay finished
                    time.sleep(1.0 / PLAY_FPS)
                    cur = m
                now = time.perf_counter()
                if now - last_tick >= 0.05:
                    last_tick = now
                    self.app.ui(self._tick_if_current, on_tick, min(cur, t_to), gen)
        finally:
            if gen == self._gen:
                self.app.ui(self._finish_if_current, on_tick, on_done, t_to, gen)

    def _push_frame(self, data, gen):
        self._latest = data
        if not self._frame_pending:
            self._frame_pending = True
            self.app.ui(self._draw_latest, gen)

    def _draw_latest(self, gen):
        self._frame_pending = False
        if gen == self._gen and self._latest:
            self._show_ppm(self._latest)

    def _tick_if_current(self, on_tick, t, gen):
        if gen == self._gen:
            on_tick(t)

    def _finish_if_current(self, on_tick, on_done, t_to, gen):
        if gen != self._gen:
            return
        self._kill()
        self.playing = False
        on_tick(t_to)
        on_done()

    def _kill(self):
        for p in self._procs:
            try:
                p.kill()
            except OSError:
                pass
        self._procs = []

    def stop(self):
        self._gen += 1
        self._kill()
        self.playing = False


# ---------- app ----------

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("YT Cutter")
        k = self.winfo_fpixels("1i") / 96  # display scaling factor
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        self.geometry(f"{min(int(820 * k), sw - 40)}x{min(int(900 * k), sh - 80)}")
        self.minsize(int(620 * k), int(600 * k))
        self.events = queue.Queue()
        self.duration = 0.0
        self.busy = False
        self.ffmpeg = find_tool("ffmpeg")
        self._thumb_gen = 0
        self._resize_job = None

        self.settings = load_settings()
        self.dark_var = tk.BooleanVar(value=self.settings.get("dark", True))
        self.apply_theme(self.dark_var.get())

        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=10, pady=(6, 0))
        ttk.Checkbutton(bar, text="Dark mode", variable=self.dark_var, takefocus=False,
                        command=self.toggle_theme).pack(side="right")

        self._build_download()
        self._build_trim()
        self.player = Player(self, self.screen)
        self.after(50, lambda: self.player.placeholder(
            "Download a video above, or Browse for a local file.\n\n"
            "Drag the yellow handles to choose what to keep.\n"
            "Space = play/pause   ←/→ = step 1s   I / O = set start / end"))
        self._bind_keys()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(15, self._poll)

        if not self.ffmpeg:
            messagebox.showwarning(
                "ffmpeg not found",
                "ffmpeg was not found on PATH.\nDownloads may fail to merge and trimming won't work.\n\n"
                "Install with: winget install Gyan.FFmpeg")

    # ----- theme -----

    DARK = {"bg": "#1e1f22", "field": "#2b2d31", "fg": "#e3e3e3", "muted": "#9a9da3",
            "border": "#3c3f45", "btn": "#33363b", "hover": "#3f4248", "press": "#4a4d54",
            "accent": "#4a90e2", "sel": "#3d5a80", "disabled": "#6b6e74"}

    def toggle_theme(self):
        self.apply_theme(self.dark_var.get())
        self.settings["dark"] = self.dark_var.get()
        save_settings(self.settings)

    def apply_theme(self, dark):
        style = ttk.Style(self)
        if dark:
            c = self.DARK
            style.theme_use("clam")
            style.configure(".", background=c["bg"], foreground=c["fg"], fieldbackground=c["field"],
                            bordercolor=c["border"], lightcolor=c["bg"], darkcolor=c["bg"],
                            troughcolor=c["field"], selectbackground=c["sel"], selectforeground=c["fg"],
                            insertcolor=c["fg"], focuscolor=c["border"], arrowcolor=c["fg"])
            style.map(".", foreground=[("disabled", c["disabled"])])
            style.configure("TButton", background=c["btn"], lightcolor=c["btn"], darkcolor=c["btn"],
                            bordercolor=c["border"], padding=(10, 3))
            style.map("TButton",
                      background=[("disabled", c["bg"]), ("pressed", c["press"]), ("active", c["hover"])],
                      lightcolor=[("pressed", c["press"]), ("active", c["hover"])],
                      darkcolor=[("pressed", c["press"]), ("active", c["hover"])])
            style.configure("TEntry", fieldbackground=c["field"], lightcolor=c["field"], darkcolor=c["field"])
            style.map("TEntry", bordercolor=[("focus", c["accent"])], lightcolor=[("focus", c["accent"])])
            style.configure("TCombobox", background=c["btn"], fieldbackground=c["field"],
                            lightcolor=c["field"], darkcolor=c["field"])
            style.map("TCombobox", fieldbackground=[("readonly", c["field"])],
                      foreground=[("readonly", c["fg"])], background=[("active", c["hover"])],
                      selectbackground=[("readonly", c["field"])], selectforeground=[("readonly", c["fg"])])
            k = max(1.0, self.winfo_fpixels("1i") / 96)
            for w in ("TCheckbutton", "TRadiobutton"):
                style.configure(w, indicatorsize=int(13 * k), indicatormargin=(0, 0, int(5 * k), 0),
                                indicatorbackground=c["field"], indicatorforeground=c["fg"],
                                indicatorcolor=c["field"], upperbordercolor=c["border"],
                                lowerbordercolor=c["border"])
                style.map(w, background=[("active", c["bg"])],
                          indicatorcolor=[("selected", c["accent"]), ("pressed", c["hover"])],
                          indicatorbackground=[("selected", c["accent"])])
            style.configure("TLabelframe", bordercolor=c["border"], lightcolor=c["bg"], darkcolor=c["bg"])
            style.configure("TLabelframe.Label", foreground=c["fg"])
            style.configure("Horizontal.TProgressbar", background=c["accent"], lightcolor=c["accent"],
                            darkcolor=c["accent"], bordercolor=c["border"], troughcolor=c["field"])
            style.configure("Muted.TLabel", foreground=c["muted"])
            lb = {"background": c["field"], "foreground": c["fg"], "selectBackground": c["sel"],
                  "selectForeground": c["fg"]}
            self.configure(bg=c["bg"])
        else:
            style.theme_use("vista" if "vista" in style.theme_names() else "default")
            style.configure("Muted.TLabel", foreground="#555")
            lb = {"background": "white", "foreground": "black", "selectBackground": "#0078d7",
                  "selectForeground": "white"}
            self.configure(bg=style.lookup(".", "background") or "SystemButtonFace")
        # combobox drop-down lists: future ones via the option db, existing ones directly
        for k, v in lb.items():
            self.option_add(f"*TCombobox*Listbox.{k}", v)
        for cb in self._all_widgets(ttk.Combobox):
            try:
                pop = self.tk.call("ttk::combobox::PopdownWindow", cb)
                self.tk.call(f"{pop}.f.l", "configure", *sum(([f"-{k.lower()}", v] for k, v in lb.items()), []))
            except tk.TclError:
                pass
        self._dark_titlebar(dark)

    def _all_widgets(self, cls, root=None):
        root = root or self
        for w in root.winfo_children():
            if isinstance(w, cls):
                yield w
            yield from self._all_widgets(cls, w)

    def _dark_titlebar(self, dark):
        if sys.platform != "win32":
            return
        try:
            import ctypes
            self.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.winfo_id())
            val = ctypes.c_int(1 if dark else 0)
            for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (new / pre-20H1 builds)
                if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), 4) == 0:
                    break
            # nudge the frame so Windows repaints the title bar right away
            w, h = self.winfo_width(), self.winfo_height()
            if w > 1:
                self.geometry(f"{w + 1}x{h}")
                self.after(10, lambda: self.geometry(f"{w}x{h}"))
        except (AttributeError, OSError):
            pass

    # ----- UI construction -----

    def _build_download(self):
        f = ttk.LabelFrame(self, text=" 1. Download ", padding=10)
        f.pack(fill="x", padx=10, pady=(2, 5))
        f.columnconfigure(1, weight=1)

        ttk.Label(f, text="URL:").grid(row=0, column=0, sticky="w")
        self.url_var = tk.StringVar()
        url_entry = ttk.Entry(f, textvariable=self.url_var)
        url_entry.grid(row=0, column=1, sticky="ew", padx=5)
        url_entry.focus_set()
        self.info_btn = ttk.Button(f, text="Fetch info", command=self.fetch_info)
        self.info_btn.grid(row=0, column=2)

        self.info_var = tk.StringVar(value="")
        ttk.Label(f, textvariable=self.info_var, style="Muted.TLabel").grid(
            row=1, column=1, columnspan=2, sticky="w", padx=5, pady=(2, 4))

        row = ttk.Frame(f)
        row.grid(row=2, column=0, columnspan=3, sticky="ew")
        row.columnconfigure(3, weight=1)
        ttk.Label(row, text="Quality:").grid(row=0, column=0, sticky="w")
        self.quality_var = tk.StringVar(value="720p")
        ttk.Combobox(row, textvariable=self.quality_var, values=list(QUALITIES),
                     state="readonly", width=16).grid(row=0, column=1, sticky="w", padx=(13, 12))
        ttk.Label(row, text="Save to:").grid(row=0, column=2, sticky="w")
        self.outdir_var = tk.StringVar(value=DEFAULT_OUT)
        ttk.Entry(row, textvariable=self.outdir_var).grid(row=0, column=3, sticky="ew", padx=5)
        ttk.Button(row, text="Browse…", command=self.pick_outdir).grid(row=0, column=4)

        self.dl_btn = ttk.Button(f, text="Download", command=self.download)
        self.dl_btn.grid(row=3, column=0, pady=(8, 0), sticky="w")
        self.dl_progress = ttk.Progressbar(f, maximum=100)
        self.dl_progress.grid(row=3, column=1, columnspan=2, sticky="ew", padx=5, pady=(8, 0))
        self.dl_status = tk.StringVar(value="Ready.")
        ttk.Label(f, textvariable=self.dl_status).grid(row=4, column=0, columnspan=3, sticky="w", pady=(4, 0))

    def _build_trim(self):
        f = ttk.LabelFrame(self, text=" 2. Trim ", padding=10)
        f.pack(fill="both", expand=True, padx=10, pady=(5, 10))
        f.columnconfigure(0, weight=1)
        f.rowconfigure(1, weight=1)

        top = ttk.Frame(f)
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(1, weight=1)
        ttk.Label(top, text="Input:").grid(row=0, column=0, sticky="w")
        self.in_var = tk.StringVar()
        self.in_var.trace_add("write", lambda *_: self.load_input())
        ttk.Entry(top, textvariable=self.in_var).grid(row=0, column=1, sticky="ew", padx=5)
        ttk.Button(top, text="Browse…", command=self.pick_input).grid(row=0, column=2)

        # preview screen
        self.screen = tk.Canvas(f, bg="black", width=640, height=360, highlightthickness=0)
        self.screen.grid(row=1, column=0, sticky="nsew", pady=(8, 6))
        self.screen.bind("<Configure>", lambda e: self._screen_resized())
        self.screen.bind("<Button-1>", lambda e: (self.screen.focus_set(), self.toggle_play()))

        # timeline
        self.timeline = Timeline(f, on_range=self._on_range, on_seek=self._on_seek,
                                 on_press=self._stop_playback)
        self.timeline.grid(row=2, column=0, sticky="ew")

        # transport + range controls
        ctl = ttk.Frame(f)
        ctl.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        self.play_btn = ttk.Button(ctl, text="▶ Play", width=9, command=self.toggle_play, takefocus=False)
        self.play_btn.pack(side="left")
        self.loop_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(ctl, text="Loop", variable=self.loop_var, takefocus=False).pack(side="left", padx=(6, 10))
        self.pos_var = tk.StringVar(value="00:00.000 / 00:00.000")
        ttk.Label(ctl, textvariable=self.pos_var, font=("Consolas", 10)).pack(side="left")

        self.len_var = tk.StringVar(value="")
        ttk.Label(ctl, textvariable=self.len_var, font=("Segoe UI", 9, "bold")).pack(side="right")

        rng = ttk.Frame(f)
        rng.grid(row=4, column=0, sticky="ew", pady=(6, 0))
        self.start_var = tk.StringVar(value="00:00.000")
        self.end_var = tk.StringVar(value="00:00.000")
        ttk.Button(rng, text="[ Set start here", command=self.set_start_here, takefocus=False).pack(side="left")
        ttk.Label(rng, text="Start:").pack(side="left", padx=(10, 3))
        self._time_entry(rng, self.start_var, "start").pack(side="left")
        ttk.Label(rng, text="End:").pack(side="left", padx=(12, 3))
        self._time_entry(rng, self.end_var, "end").pack(side="left")
        ttk.Button(rng, text="Set end here ]", command=self.set_end_here, takefocus=False).pack(side="left", padx=(10, 0))

        self.precise_var = tk.BooleanVar(value=False)
        mode = ttk.Frame(f)
        mode.grid(row=5, column=0, sticky="w", pady=(8, 0))
        ttk.Label(mode, text="Mode:").pack(side="left")
        ttk.Radiobutton(mode, text="Fast (no re-encode, keyframe cut)", variable=self.precise_var,
                        value=False).pack(side="left", padx=(12, 6))
        ttk.Radiobutton(mode, text="Precise (re-encode, exact cut)", variable=self.precise_var,
                        value=True).pack(side="left")

        out = ttk.Frame(f)
        out.grid(row=6, column=0, sticky="ew", pady=(8, 0))
        out.columnconfigure(1, weight=1)
        ttk.Label(out, text="Output:").grid(row=0, column=0, sticky="w")
        self.out_var = tk.StringVar()
        ttk.Entry(out, textvariable=self.out_var).grid(row=0, column=1, sticky="ew", padx=5)
        ttk.Button(out, text="Save as…", command=self.pick_output).grid(row=0, column=2)

        cut = ttk.Frame(f)
        cut.grid(row=7, column=0, sticky="ew", pady=(10, 0))
        cut.columnconfigure(1, weight=1)
        self.cut_btn = ttk.Button(cut, text="✂ Cut", command=self.cut)
        self.cut_btn.grid(row=0, column=0, sticky="w")
        self.cut_progress = ttk.Progressbar(cut, maximum=100)
        self.cut_progress.grid(row=0, column=1, sticky="ew", padx=5)
        ttk.Button(cut, text="Open folder", command=self.open_out_folder).grid(row=0, column=2)
        self.cut_status = tk.StringVar(value="")
        ttk.Label(cut, textvariable=self.cut_status).grid(row=1, column=0, columnspan=3, sticky="w", pady=(4, 0))

    def _time_entry(self, parent, var, which):
        e = ttk.Entry(parent, textvariable=var, width=12, font=("Consolas", 10))
        e.bind("<Return>", lambda ev: self._on_entry(which))
        e.bind("<FocusOut>", lambda ev: self._on_entry(which))
        return e

    def _bind_keys(self):
        def guard(fn):
            def handler(event):
                if isinstance(self.focus_get(), (tk.Entry, ttk.Entry, ttk.Combobox)):
                    return None
                fn()
                return "break"
            return handler
        self.bind_all("<space>", guard(self.toggle_play))
        self.bind_all("<Left>", guard(lambda: self.step(-1)))
        self.bind_all("<Right>", guard(lambda: self.step(1)))
        self.bind_all("<Shift-Left>", guard(lambda: self.step(-5)))
        self.bind_all("<Shift-Right>", guard(lambda: self.step(5)))
        for k in ("i", "I"):
            self.bind_all(k, guard(self.set_start_here))
        for k in ("o", "O"):
            self.bind_all(k, guard(self.set_end_here))

    # ----- loading media -----

    def load_input(self):
        path = self.in_var.get().strip()
        if not os.path.isfile(path):
            return
        if path == getattr(self, "_loaded_path", None):
            return
        self._loaded_path = path
        info = probe_media(path)
        dur, vw = info["duration"], info["width"]
        if dur is None:
            self.player.placeholder("Could not read this file (ffprobe failed).")
            return
        self.duration = dur
        self.player.load(path, vw, info["height"], info["audio"], info["start"])
        self.timeline.set_media(dur)
        self.start_var.set(fmt_time(0))
        self.end_var.set(fmt_time(dur))
        self._update_len()
        self._update_pos()
        self.player.show(0)
        if vw:
            self._make_thumbs(path, dur)

    def _make_thumbs(self, path, dur):
        self._thumb_gen += 1
        gen = self._thumb_gen
        n = 12
        tw, th = self.timeline.strip_slot(n)

        def worker():
            frames = []
            for i in range(n):
                if gen != self._thumb_gen:
                    return
                frames.append(grab_frame(path, (i + 0.5) * dur / n, tw, th, crop=True))
            self.ui(apply, frames)

        def apply(frames):
            if gen != self._thumb_gen:
                return
            imgs = []
            for data in frames:
                try:
                    imgs.append(tk.PhotoImage(data=data) if data else tk.PhotoImage(width=tw, height=th))
                except tk.TclError:
                    imgs.append(tk.PhotoImage(width=tw, height=th))
            self.timeline.set_thumbs(imgs)

        threading.Thread(target=worker, daemon=True).start()

    def _screen_resized(self):
        if self._resize_job:
            self.after_cancel(self._resize_job)
        self._resize_job = self.after(200, self._after_resize)

    def _after_resize(self):
        self._resize_job = None
        if self.player.src and not self.player.playing:
            self.player.show(self.timeline.pos)
        elif not self.player.src:
            for item in self.screen.find_withtag("msg"):
                self.screen.coords(item, self.screen.winfo_width() / 2, self.screen.winfo_height() / 2)
        if self.player.src and self.player.vw and self.timeline.thumbs:
            tw, _ = self.timeline.strip_slot(len(self.timeline.thumbs))
            if abs(tw - self.timeline.thumbs[0].width()) > 6:
                self._make_thumbs(self.player.src, self.duration)

    # ----- timeline / range callbacks -----

    def _on_range(self, start, end, which):
        self.start_var.set(fmt_time(start))
        self.end_var.set(fmt_time(end))
        self._update_len()
        self._update_pos()
        self.player.show(start if which == "start" else end)

    def _on_seek(self, t):
        self._update_pos()
        self.player.show(t)

    def _on_entry(self, which):
        if self.duration <= 0:
            return
        var = self.start_var if which == "start" else self.end_var
        try:
            v = min(parse_time(var.get()), self.duration)
        except ValueError:
            var.set(fmt_time(self.timeline.start if which == "start" else self.timeline.end))
            return
        s, e = self.timeline.start, self.timeline.end
        if which == "start":
            s = min(v, e - 0.05)
        else:
            e = max(v, s + 0.05)
        self.timeline.set_range(s, e)
        self.timeline.set_pos(s if which == "start" else e)
        self._on_range(s, e, which)

    def set_start_here(self):
        if self.duration <= 0:
            return
        s = min(self.timeline.pos, self.timeline.end - 0.05)
        self.timeline.set_range(s, self.timeline.end)
        self._on_range(s, self.timeline.end, "start")

    def set_end_here(self):
        if self.duration <= 0:
            return
        e = max(self.timeline.pos, self.timeline.start + 0.05)
        self.timeline.set_range(self.timeline.start, e)
        self._on_range(self.timeline.start, e, "end")

    def step(self, secs):
        if self.duration <= 0:
            return
        self._stop_playback()
        self.timeline.set_pos(self.timeline.pos + secs)
        self._on_seek(self.timeline.pos)

    def _update_len(self):
        s, e = self.timeline.start, self.timeline.end
        self.len_var.set(f"Keeping {fmt_time(e - s)} of {fmt_time(self.duration)}" if self.duration else "")
        self._suggest_output(s, e)

    def _update_pos(self):
        self.pos_var.set(f"{fmt_time(self.timeline.pos)} / {fmt_time(self.duration)}")

    def _suggest_output(self, s, e):
        src = self.in_var.get().strip()
        if not src:
            return
        base, ext = os.path.splitext(src)
        self.out_var.set(f"{base}_trim_{safe_stamp(s)}-{safe_stamp(e)}{ext or '.mp4'}")

    # ----- playback -----

    def toggle_play(self):
        if self.player.playing:
            self._stop_playback()
            return
        if not self.player.src:
            return
        s, e, p = self.timeline.start, self.timeline.end, self.timeline.pos
        t_from = p if s <= p < e - 0.1 else s
        self.play_btn.configure(text="⏸ Pause")
        self.player.play(t_from, e, on_tick=self._on_tick, on_done=self._on_play_done)

    def _stop_playback(self):
        if self.player.playing:
            self.player.stop()
            self.play_btn.configure(text="▶ Play")
            self.player.show(self.timeline.pos)

    def _on_tick(self, t):
        self.timeline.set_pos(t)
        self._update_pos()

    def _on_play_done(self):
        if self.loop_var.get():
            self.timeline.set_pos(self.timeline.start)
            self.toggle_play()
        else:
            self.play_btn.configure(text="▶ Play")

    # ----- pickers -----

    def pick_outdir(self):
        d = filedialog.askdirectory(initialdir=self.outdir_var.get() or APP_DIR)
        if d:
            self.outdir_var.set(d)

    def pick_input(self):
        p = filedialog.askopenfilename(
            initialdir=self.outdir_var.get() or APP_DIR,
            filetypes=[("Media", "*.mp4 *.mkv *.webm *.mov *.avi *.mp3 *.m4a"), ("All files", "*.*")])
        if p:
            self.in_var.set(os.path.normpath(p))

    def pick_output(self):
        cur = self.out_var.get()
        p = filedialog.asksaveasfilename(
            initialdir=os.path.dirname(cur) if cur else DEFAULT_OUT,
            initialfile=os.path.basename(cur) if cur else "clip.mp4",
            defaultextension=os.path.splitext(cur)[1] if cur else ".mp4")
        if p:
            self.out_var.set(os.path.normpath(p))

    def open_out_folder(self):
        target = self.out_var.get() or self.in_var.get()
        folder = os.path.dirname(target) if target else self.outdir_var.get()
        if not os.path.isdir(folder):
            folder = DEFAULT_OUT
        os.makedirs(folder, exist_ok=True)
        os.startfile(folder) if sys.platform == "win32" else subprocess.Popen(["xdg-open", folder])

    # ----- busy state & event pump -----

    def set_busy(self, busy):
        self.busy = busy
        state = "disabled" if busy else "normal"
        for b in (self.info_btn, self.dl_btn, self.cut_btn):
            b.configure(state=state)

    def _poll(self):
        try:
            while True:
                fn, args = self.events.get_nowait()
                fn(*args)
        except queue.Empty:
            pass
        self.after(15, self._poll)

    def ui(self, fn, *args):
        """Schedule fn(*args) on the Tk thread from a worker."""
        self.events.put((fn, args))

    def _on_close(self):
        self.player.stop()
        self.destroy()

    # ----- download -----

    def _ydl_base_opts(self):
        opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "noprogress": True}
        if self.ffmpeg:
            opts["ffmpeg_location"] = os.path.dirname(self.ffmpeg)
        return opts

    def fetch_info(self):
        url = self.url_var.get().strip()
        if not url:
            messagebox.showerror("No URL", "Paste a YouTube URL first.")
            return
        self.set_busy(True)
        self.dl_status.set("Fetching info…")
        threading.Thread(target=self._fetch_info_worker, args=(url,), daemon=True).start()

    def _fetch_info_worker(self, url):
        try:
            import yt_dlp
            with yt_dlp.YoutubeDL(self._ydl_base_opts()) as ydl:
                info = ydl.extract_info(url, download=False)
            text = f"{info.get('title', '?')}  —  {fmt_time(info.get('duration') or 0)}  —  {info.get('uploader', '')}"
            self.ui(self.info_var.set, text)
            self.ui(self.dl_status.set, "Info loaded.")
        except Exception as e:  # noqa: BLE001
            self.ui(self._error, "Could not fetch info", e)
            self.ui(self.dl_status.set, "Failed.")
        finally:
            self.ui(self.set_busy, False)

    def download(self):
        url = self.url_var.get().strip()
        if not url:
            messagebox.showerror("No URL", "Paste a YouTube URL first.")
            return
        outdir = self.outdir_var.get().strip() or DEFAULT_OUT
        try:
            os.makedirs(outdir, exist_ok=True)
        except OSError as e:
            messagebox.showerror("Bad folder", str(e))
            return
        self.set_busy(True)
        self.dl_progress["value"] = 0
        self.dl_status.set("Starting download…")
        threading.Thread(target=self._download_worker,
                         args=(url, outdir, self.quality_var.get()), daemon=True).start()

    def _download_worker(self, url, outdir, quality):
        result = {"file": None}

        def hook(d):
            if d["status"] == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                done = d.get("downloaded_bytes", 0)
                pct = done * 100 / total if total else 0
                speed = d.get("speed") or 0
                eta = d.get("eta")
                msg = f"Downloading {d.get('info_dict', {}).get('format_id', '')}: {pct:5.1f}%"
                if speed:
                    msg += f"  {speed / 1_048_576:.1f} MB/s"
                if eta is not None:
                    msg += f"  ETA {int(eta)}s"
                self.ui(self.dl_progress.configure, {"value": pct})
                self.ui(self.dl_status.set, msg)
            elif d["status"] == "finished":
                self.ui(self.dl_status.set, "Processing (merging / converting)…")

        def post_hook(filepath):
            result["file"] = filepath

        opts = self._ydl_base_opts()
        opts.update({
            "format": QUALITIES[quality],
            "outtmpl": os.path.join(outdir, "%(title).150B [%(id)s].%(ext)s"),
            "progress_hooks": [hook],
            "post_hooks": [post_hook],
            "windowsfilenames": True,
        })
        if quality.startswith("Audio"):
            opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                                       "preferredquality": "192"}]
        else:
            opts["merge_output_format"] = "mp4"

        try:
            import yt_dlp
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                path = result["file"] or ydl.prepare_filename(info)
            path = os.path.normpath(path)
            self.ui(self.dl_progress.configure, {"value": 100})
            self.ui(self.dl_status.set, f"Done: {os.path.basename(path)}")
            if os.path.isfile(path):
                self.ui(self.in_var.set, path)
        except Exception as e:  # noqa: BLE001
            self.ui(self._error, "Download failed", e)
            self.ui(self.dl_status.set, "Failed.")
        finally:
            self.ui(self.set_busy, False)

    # ----- trim -----

    def _validate_trim(self):
        src = self.in_var.get().strip()
        if not os.path.isfile(src):
            raise ValueError("Choose an existing input file.")
        if not self.ffmpeg:
            raise ValueError("ffmpeg is not installed / not on PATH.")
        s, e = parse_time(self.start_var.get()), parse_time(self.end_var.get())
        if e <= s:
            raise ValueError("End time must be after start time.")
        if self.duration and s >= self.duration:
            raise ValueError("Start time is past the end of the video.")
        dst = self.out_var.get().strip()
        if not dst:
            raise ValueError("Choose an output file.")
        if os.path.abspath(dst) == os.path.abspath(src):
            raise ValueError("Output must be different from the input file.")
        return src, dst, s, min(e, self.duration or e)

    def cut(self):
        try:
            src, dst, s, e = self._validate_trim()
        except ValueError as err:
            messagebox.showerror("Can't cut", str(err))
            return
        if os.path.exists(dst) and not messagebox.askyesno("Overwrite?", f"{os.path.basename(dst)} exists. Overwrite?"):
            return
        self._stop_playback()
        self.set_busy(True)
        self.cut_progress["value"] = 0
        self.cut_status.set("Cutting…")
        threading.Thread(target=self._cut_worker, args=(src, dst, s, e, self.precise_var.get()),
                         daemon=True).start()

    def _cut_worker(self, src, dst, s, e, precise):
        note = ""
        if not precise:
            ks = next_keyframe(src, s)
            if ks < e and abs(ks - s) > 0.01:
                note = f" (fast mode started at keyframe {fmt_time(ks)})"
                s = ks
        length = e - s
        cmd = [self.ffmpeg, "-hide_banner", "-y", "-ss", f"{s:.3f}", "-i", src, "-t", f"{length:.3f}"]
        audio_only = os.path.splitext(dst)[1].lower() in (".mp3", ".m4a", ".wav", ".aac", ".opus")
        if precise:
            if audio_only:
                cmd += ["-vn"]
            else:
                cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"]
            cmd += ["-c:a", "aac" if not dst.lower().endswith(".mp3") else "libmp3lame", "-b:a", "192k"]
        else:
            cmd += ["-c", "copy", "-avoid_negative_ts", "make_zero"]
        if dst.lower().endswith(".mp4"):
            cmd += ["-movflags", "+faststart"]
        cmd += ["-progress", "pipe:1", "-nostats", dst]

        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                    creationflags=NO_WINDOW, encoding="utf-8", errors="replace")
            err_lines = []
            threading.Thread(target=lambda: err_lines.extend(proc.stderr), daemon=True).start()
            for line in proc.stdout:
                m = re.match(r"out_time_us=(\d+)", line)
                if m and length > 0:
                    pct = min(100, int(m.group(1)) / 1e6 * 100 / length)
                    self.ui(self.cut_progress.configure, {"value": pct})
            proc.wait()
            if proc.returncode != 0:
                raise RuntimeError("ffmpeg failed:\n" + "".join(err_lines[-15:]))
            self.ui(self.cut_progress.configure, {"value": 100})
            self.ui(self.cut_status.set, f"Saved: {os.path.basename(dst)}{note}")
        except Exception as ex:  # noqa: BLE001
            self.ui(self._error, "Cut failed", ex)
            self.ui(self.cut_status.set, "Failed.")
        finally:
            self.ui(self.set_busy, False)

    def _error(self, title, exc):
        msg = re.sub(r"\x1b\[[0-9;]*m", "", str(exc))  # strip ANSI colors from yt-dlp
        messagebox.showerror(title, msg[:1500])


if __name__ == "__main__":
    if sys.platform == "win32":
        try:  # crisp rendering on scaled (high-DPI) displays
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass
    os.makedirs(DEFAULT_OUT, exist_ok=True)
    App().mainloop()
