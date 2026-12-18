"""Local media playback and artwork for Grabbit's Tk windows."""
import math
import os
import queue
import random
import subprocess
import threading
import time
import tkinter as tk
from tkinter import font, ttk, messagebox


def clock(seconds):
    seconds = max(0, int(seconds))
    return f'{seconds // 60}:{seconds % 60:02}'


def title(item):
    return item.get('title') or os.path.basename(item['path'])


class Player:
    """One playback session shared by the library and the download window."""
    def __init__(self, app):
        self.app = app
        self.current = None
        self.backend = None
        self.video = None
        self.timer = None
        self.duration = 0
        self.items = []
        self.volume = tk.DoubleVar(app, 65)
        self.volume.trace_add('write', self._volume)
        self.shuffle = tk.BooleanVar(app)
        self.repeat = tk.BooleanVar(app)
        self.caption = tk.StringVar(app, 'Choose a track or video')
        self.button = tk.StringVar(app, '▶')
        self.elapsed = tk.StringVar(app, '0:00')
        self.total = tk.StringVar(app, '0:00')
        self.percent = tk.DoubleVar(app, 0)
        self.dragging = False
        self.shuffle.trace_add('write', self._order)

    def bar(self, parent):
        frame = ttk.Frame(parent, padding=(4, 9))
        row = ttk.Frame(frame)
        row.pack(fill='x')
        for label, action in [('◀◀', lambda: self.step(-1)), ('▶', self.toggle), ('▶▶', self.step), ('■', self.stop)]:
            if action == self.toggle:
                btn = ttk.Button(row, textvariable=self.button, command=action, style='Accent.TButton', width=2)
            else:
                btn = ttk.Button(row, text=label, command=action, width=4)
            btn.pack(side='left', padx=(0, 4))
        ttk.Scale(row, variable=self.volume, from_=0, to=100, length=85).pack(side='right')
        ttk.Label(row, text='Volume', style='Hint.TLabel').pack(side='right', padx=6)
        ttk.Checkbutton(row, text='Repeat', variable=self.repeat).pack(side='right', padx=5)
        ttk.Checkbutton(row, text='Shuffle', variable=self.shuffle).pack(side='right', padx=5)
        ttk.Label(row, textvariable=self.caption, style='Head.TLabel', width=12).pack(
            side='left', expand=True, fill='x', padx=10)
        progress = ttk.Frame(frame)
        progress.pack(fill='x', pady=(5, 0))
        ttk.Label(progress, textvariable=self.elapsed, style='Hint.TLabel').pack(side='left')
        ttk.Label(progress, textvariable=self.total, style='Hint.TLabel').pack(side='right')
        slider = ttk.Scale(progress, variable=self.percent, from_=0, to=100)
        slider.pack(fill='x', expand=True, padx=10)
        def scrub(event):
            self.dragging = True
            self.percent.set(max(0, min(100, 100 * event.x / max(slider.winfo_width(), 1))))
            self.elapsed.set(clock(self.duration * self.percent.get() / 100))
            return 'break'
        def release(event):
            scrub(event)
            self.dragging = False
            if self.backend and self.duration:
                self.backend.seek(self.duration * self.percent.get() / 100, relative=False)
            return 'break'
        slider.bind('<Button-1>', scrub)
        slider.bind('<B1-Motion>', scrub)
        slider.bind('<ButtonRelease-1>', release)
        return frame

    def _volume(self, *_):
        if self.backend:
            self.backend.set_volume(self.volume.get() / 100)

    def _order(self, *_):
        self.order = self.items.copy()
        if self.shuffle.get() and self.current:
            self.order.remove(self.current)
            random.shuffle(self.order)
            self.order.insert(0, self.current)

    def play(self, item, items):
        self.items = [e for e in items if not e.get('_missing')]
        if item not in self.items:
            return
        self.current = item
        self._order()
        self._start(item)

    def step(self, direction=1, automatic=False):
        if not self.current:
            return
        idx = self.order.index(self.current) + direction
        if automatic and self.repeat.get():
            idx -= direction
        if automatic and idx >= len(self.order):
            self.stop()
            return
        self._start(self.order[idx % len(self.order)])

    def _start(self, item):
        self.stop()
        path = item['path']
        if not os.path.isfile(path):
            messagebox.showinfo('Playback', 'File moved or deleted. Refresh the library to update its status.',
                                parent=self.app)
            return
        self.current = item
        self.events = queue.SimpleQueue()
        events = self.events
        def notify(kind, value):
            if kind == 'eof' or kind.endswith(':error'):
                events.put((kind, value))
        try:
            from ffpyplayer.player import MediaPlayer
            opts = {'volume': self.volume.get() / 100, 'vn': item['_audio'], 'out_fmt': 'rgb24',
                    'af': 'aformat=channel_layouts=stereo'}
            if not item['_audio']:
                opts.update(x=960, y=-1)
            self.backend = MediaPlayer(path, ff_opts=opts, callback=notify)
        except Exception as exc:
            self._error(str(exc))
            return
        self.started = time.monotonic()
        self.caption.set(title(item))
        self.button.set('Ⅱ')
        self.app.show_player()
        if not item['_audio']:
            self.video = win = tk.Toplevel(self.app)
            win.title(title(item))
            win.geometry('960x626')
            win.minsize(650, 300)
            self.bar(win).pack(side='bottom', fill='x')
            self.screen = tk.Label(win, bg='black', bd=0)
            self.screen.pack(fill='both', expand=True)
            win.protocol('WM_DELETE_WINDOW', self.stop)
            win.bind('<space>', lambda _: self.toggle())
            win.bind('<Escape>', lambda _: win.attributes('-fullscreen', False))
            self.screen.bind('<Double-1>', lambda _: win.attributes('-fullscreen', not win.attributes('-fullscreen')))
        self.timer = self.app.after(25, self.tick)

    def _error(self, reason):
        self.stop()
        messagebox.showerror('Playback', f'{reason}\n\nTry Open externally from the library.', parent=self.app)

    def toggle(self):
        if self.backend:
            self.backend.toggle_pause()
            self.started = time.monotonic()
            self.button.set('▶' if self.backend.get_pause() else 'Ⅱ')

    def tick(self):
        self.timer = None
        if not self.events.empty():
            kind, reason = self.events.get()
            if kind == 'eof':
                self.step(automatic=True)
            else:
                self._error(str(reason))
            return
        try:
            frame, delay = self.backend.get_frame()
            if frame and self.video:
                from PIL import Image, ImageTk
                pixels, _ = frame
                image = Image.frombytes('RGB', pixels.get_size(), bytes(pixels.to_bytearray()[0]))
                w, h = self.screen.winfo_width(), self.screen.winfo_height()
                scale = min(w / image.width, h / image.height)
                if scale > 0:
                    image = image.resize((max(1, int(image.width * scale)), max(1, int(image.height * scale))),
                                         Image.Resampling.BILINEAR)
                self.screen.picture = ImageTk.PhotoImage(image, master=self.screen)
                self.screen.configure(image=self.screen.picture)
            seconds = self.backend.get_pts() or 0
            self.duration = self.backend.get_metadata().get('duration') or 0
            if not self.dragging and math.isfinite(seconds) and math.isfinite(self.duration):
                self.elapsed.set(clock(seconds))
                self.total.set(clock(self.duration))
                self.percent.set(min(100, 100 * seconds / self.duration) if self.duration else 0)
            if seconds > 0:
                self.started = time.monotonic()
            if not self.backend.get_pause() and seconds <= 0 and time.monotonic() - self.started > 12:
                self._error('The player could not start this file.')
                return
            ms = max(5, min(100, int(delay * 1000))) if self.video and isinstance(delay, float) else 100
            self.timer = self.app.after(ms, self.tick)
        except Exception as exc:
            self._error(str(exc))

    def stop(self):
        if self.timer:
            self.app.after_cancel(self.timer)
            self.timer = None
        if self.backend:
            self.backend.close_player()
            self.backend = None
        if self.video:
            self.video.destroy()
            self.video = None
        self.current = None
        self.duration = 0
        self.dragging = False
        self.elapsed.set('0:00')
        self.total.set('0:00')
        self.percent.set(0)
        self.button.set('▶')
        self.caption.set('Choose a track or video')
        self.app.hide_player()


class CoverGrid(ttk.Frame):
    """Draw visible tiles only. A single worker reads embedded art or a video frame."""
    def __init__(self, library):
        super().__init__(library.content)
        self.library = library
        self.canvas = c = tk.Canvas(self, highlightthickness=0, yscrollincrement=24, takefocus=True)
        bar = ttk.Scrollbar(self, command=c.yview)
        bar.pack(side='right', fill='y')
        c.pack(fill='both', expand=True)
        self.pending = None
        self.visible = {}
        self.cache = {}
        self.jobs = queue.LifoQueue()
        self.results = queue.Queue()
        self.requested = set()
        self.closed = threading.Event()
        self.cols = 1
        self.cell = self.height = 200
        self.name_font = font.Font(root=self, family='Segoe UI', size=10, weight='bold')
        self.detail_font = font.Font(root=self, family='Segoe UI', size=9)
        c.configure(yscrollcommand=lambda a,b: (bar.set(a,b), self.schedule()))
        c.bind('<Configure>', self.layout)
        c.bind('<MouseWheel>', lambda e: c.yview_scroll(-3 if e.delta > 0 else 3, 'units'))
        c.bind('<Button-1>', self.select)
        c.bind('<Double-1>', lambda e: self.select(e, play=True))
        c.bind('<Button-3>', lambda e: self.select(e, menu=True))
        c.bind('<Return>', lambda e: library._play())
        c.bind('<Delete>', lambda e: library._remove())
        self.bind('<Destroy>', self._close)
        threading.Thread(target=self._load, args=(self.jobs, self.results, self.closed), daemon=True).start()
        self.poll = self.after(80, self._collect)

    def _close(self, event):
        self.after_cancel(self.poll)
        if self.pending:
            self.after_cancel(self.pending)
        self.closed.set()
        self.jobs.put(None)

    @staticmethod
    def _load(jobs, results, closed):
        while not closed.is_set():
            job = jobs.get()
            if job is None:
                break
            path, audio = job
            png = None
            try:
                cmd = ['ffmpeg', '-v', 'error', '-nostdin', '-threads', '1']
                if not audio:
                    cmd += ['-ss', '0.4']
                cmd += ['-i', path, '-frames:v', '1', '-an', '-vf',
                        'scale=180:140:force_original_aspect_ratio=increase,crop=180:140',
                        '-f', 'image2pipe', '-vcodec', 'png', '-']
                png = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), timeout=8).stdout
            except (OSError, subprocess.TimeoutExpired):
                pass
            results.put((path, png))

    def _collect(self):
        while not self.results.empty():
            path, png = self.results.get()
            self.requested.discard(path)
            try:
                self.cache[path] = tk.PhotoImage(master=self, data=png) if png else None
            except tk.TclError:
                self.cache[path] = None
            if len(self.cache) > 120:
                self.cache.pop(next(iter(self.cache)))
            if path in self.visible:
                self.schedule()
        self.poll = self.after(80, self._collect)

    def layout(self, event=None):
        w = self.canvas.winfo_width()
        self.cols = max(1, w // 196)
        self.cell = w // self.cols
        self.height = 180 + self.name_font.metrics('linespace') + self.detail_font.metrics('linespace')
        self.canvas.configure(scrollregion=(0, 0, w, math.ceil(len(self.library.shown) / self.cols) * self.height))
        self.schedule()

    def schedule(self):
        if not self.pending:
            self.pending = self.after_idle(self.draw)

    def select(self, event, play=False, menu=False):
        c, tree = self.canvas, self.library.tree
        col = event.x // max(1, self.cell)
        idx = int(c.canvasy(event.y) // self.height) * self.cols + col
        if col >= self.cols or not 0 <= idx < len(self.library.shown):
            return
        c.focus_set()
        if menu:
            self.library._menu(event, str(idx))
        elif event.state & 4 and not play:
            tree.selection_toggle(str(idx))
        else:
            tree.selection_set(str(idx))
        self.schedule()
        if play:
            self.library._play()

    @staticmethod
    def _fit(value, face, width):
        if face.measure(value) <= width:
            return value
        value = value[:64]
        while value and face.measure(value + '…') > width:
            value = value[:-1]
        return value + '…'

    def draw(self):
        self.pending = None
        c = self.canvas
        p = self.library.app.palette
        if c.cget('background') != p['bg']:
            c.configure(bg=p['bg'])
        c.delete('all')
        self.visible.clear()
        top = max(0, int(c.canvasy(0) // self.height))
        end = top + 2 + c.winfo_height() // self.height
        selected = set(self.library.tree.selection())
        for i in range(top * self.cols, min(len(self.library.shown), end * self.cols)):
            item = self.library.shown[i]
            path = item['path']
            x = (i % self.cols) * self.cell + self.cell // 2
            y = (i // self.cols) * self.height + 4
            active = str(i) in selected
            c.create_rectangle(x-95, y, x+95, y+self.height-10, fill=p['select'] if active else p['surface'],
                               outline=p['accent'] if active else p['border'], width=2 if active else 1)
            art = self.cache.get(path)
            self.visible[path] = art
            if art and not item['_missing']:
                c.create_image(x, y+75, image=art)
            else:
                colors = ['#173f56', '#403663', '#204b49', '#673a45', '#344463']
                color = colors[sum(map(ord, path)) % len(colors)]
                c.create_rectangle(x-90, y+5, x+90, y+145, fill=color, outline='')
                c.create_oval(x-44, y+31, x+44, y+119, outline='#ffffff', width=1)
                glyph = '!' if item['_missing'] else ('♫' if item['_audio'] else '▶')
                c.create_text(x, y+74, text=glyph, fill='white', font=('Segoe UI Symbol', 26))
                if path not in self.cache and path not in self.requested and not item['_missing']:
                    self.requested.add(path)
                    self.jobs.put((path, item['_audio']))
            c.create_text(x-84, y+152, text=self._fit(title(item), self.name_font, 168),
                          font=self.name_font, fill=p['fg'], anchor='nw')
            sub = 'Missing file' if item['_missing'] else (item.get('site') or 'Local')
            c.create_text(x-84, y+self.height-18, text=self._fit(sub, self.detail_font, 113),
                          font=self.detail_font, fill=p['muted'], anchor='sw')
            c.create_text(x+84, y+self.height-18, text=item['_type'][:5], font=('Segoe UI', 8, 'bold'),
                          fill=p['accent_text'], anchor='se')
