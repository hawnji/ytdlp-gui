import queue
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import ytdlp_gui as g


class SunoTests(unittest.TestCase):
    sid = 'f26ae2bd-2025-497e-831c-39773c222647'
    share = 'https://suno.com/s/znqbXFYW1boKm45o'

    def test_cancel_before_launch(self):
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(g.DownloadCancelled):
            g.suno_player_audio(self.sid, 1, 4, cancel, print)

    def test_share_failure_uses_the_playing_row(self):
        settings = dict(g.DEFAULTS, mode='audio', audio_format='mp3', only_new=False)
        messages = queue.Queue()
        worker = g.Worker([self.share], g.build_args(settings), messages, suno_settings=settings, wait_live=True)
        redirect = ('', SimpleNamespace(url='https://suno.com/song/' + self.sid))
        with patch.object(g.SunoIE, '_download_webpage_handle', return_value=redirect), \
             patch.object(g, 'suno_api', return_value={'title': 'Test'}), \
             patch.object(g, 'suno_player_audio', side_effect=g.ExtractorError('Stopped', expected=True)) as play:
            worker.run()
        play.assert_called_once()
        rows = [(k, d['key']) for k, d in messages.queue if k in ('progress', 'item_failed')]
        self.assertEqual(rows, [('progress', self.sid), ('item_failed', self.sid)])


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'needs FFmpeg')
class SunoAudioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.audio = subprocess.check_output([
            'ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', 'sine=duration=1',
            '-c:a', 'libopus', '-movflags', 'frag_keyframe+empty_moov', '-f', 'mp4', 'pipe:1'])

    def test_short_recording_is_rejected(self):
        with self.assertRaises(g.ExtractorError):
            g.check_suno_audio(self.audio, 5)

    def test_download_limits_suno_to_five_players(self):
        urls = [f'https://suno.com/song/aaaaaaaa-aaaa-aaaa-aaaa-{i:012d}' for i in range(6)]
        lock = threading.Lock()
        ready = threading.Event()
        active = peak = 0
        speeds = []

        def play(song_id, duration, speed, cancel, report):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                speeds.append(speed)
                if active == 5:
                    ready.set()
            self.assertTrue(ready.wait(10))
            with lock:
                active -= 1
            return self.audio, duration

        with tempfile.TemporaryDirectory() as folder:
            settings = dict(g.DEFAULTS, outdir_audio=folder, embed_thumb=False, only_new=False)
            messages = queue.Queue()
            worker = g.Worker(urls, g.build_args(settings), messages, parallel=8, suno_settings=settings)
            clip = {'title': 'Test', 'metadata': {'duration': 1}}
            with patch.object(g, 'suno_api', return_value=clip), patch.object(g, 'suno_player_audio', side_effect=play):
                worker.run()
            self.assertEqual(messages.queue[-1], ('finished', True), str(list(messages.queue))[-1000:])
            self.assertEqual(peak, 5)
            self.assertEqual(speeds, [16] * 6)
            self.assertEqual(len(list(Path(folder).glob('*.m4a'))), 6)

    def test_download_routes_mixed_links_and_reports_playlist_progress(self):
        playlist = 'https://suno.com/playlist/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
        other = 'https://example.org/movie'
        clip = {'id': SunoTests.sid, 'title': 'Test', 'metadata': {'duration': 1}}
        seen = []
        expand = g.Worker._expand

        def route(worker, ydl, url):
            if url == other:
                seen.append((ydl.params.get('suno_capture'), ydl.params['format']))
                return [], None
            return expand(worker, ydl, url)

        def play(song_id, duration, speed, cancel, report):
            for percent in (21, 57, 99):
                report(percent)
            return self.audio, duration

        with tempfile.TemporaryDirectory() as folder:
            audio = Path(folder) / 'audio'
            settings = dict(g.DEFAULTS, outdir=folder, outdir_audio=str(audio), mode='video',
                            embed_thumb=False, only_new=False)
            args = g.build_args(settings)
            messages = queue.Queue()
            worker = g.Worker([playlist, other], args, messages, wait_live=True, suno_settings=settings)
            data = {'name': 'Collection', 'playlist_clips': [{'clip': clip}], 'num_total_results': 1}
            with patch.object(g.Worker, '_expand', route), \
                 patch.object(g.SunoPlaylistIE, '_download_json', return_value=data), \
                 patch.object(g, 'suno_api', return_value=clip), \
                 patch.object(g, 'suno_player_audio', side_effect=play):
                worker.run()
            events = list(messages.queue)
            self.assertEqual(events[-1], ('finished', True), str(events)[-1400:])
            self.assertEqual(seen, [(None, args[args.index('-f') + 1])])
            self.assertEqual(len(list(audio.glob('*.m4a'))), 1)
            progress = [(d['key'], d['pct']) for k, d in events if k == 'progress']
            self.assertEqual(progress, [(SunoTests.sid, p) for p in (0, 21, 57, 99, 100)])

    def test_batch(self):
        redirect = ('', SimpleNamespace(url='https://suno.com/song/' + SunoTests.sid))
        other = 'https://suno.com/song/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
        for fmt, codec in [('Original M4A', 'opus'), ('mp3', 'mp3'), ('m4a (AAC)', 'aac'), ('wav', 'pcm_s16le')]:
            with self.subTest(fmt=fmt), tempfile.TemporaryDirectory() as folder:
                playback = g.SunoPlayback(output=fmt)
                settings = playback.settings(dict(g.DEFAULTS, outdir_audio=folder, embed_thumb=False, only_new=False))
                messages = queue.Queue()
                worker = g.Worker([SunoTests.share, other], g.build_args(settings), messages, parallel=4, playback=playback)
                self.assertEqual(worker.parallel, 4)
                clip = {'title': 'Test', 'metadata': {'duration': 1}}
                with patch.object(g.SunoIE, '_download_webpage_handle', return_value=redirect), \
                     patch.object(g, 'suno_api', return_value=clip), \
                     patch.object(g, 'suno_player_audio', return_value=(self.audio, 1)), \
                     patch.object(g, 'suno_download_link', side_effect=AssertionError('unexpected authorization')):
                    worker.run()
                self.assertEqual(messages.queue[-1], ('finished', True), str(list(messages.queue))[-1000:])
                files = list(Path(folder).iterdir())
                self.assertEqual(len(files), 2)
                for path in files:
                    actual = subprocess.check_output(['ffprobe', '-v', 'error', '-select_streams', 'a:0',
                                                      '-show_entries', 'stream=codec_name', '-of', 'csv=p=0', path])
                    self.assertEqual(actual.decode().strip(), codec)
                    self.assertAlmostEqual(g.probe_duration((str(path), None)), 1, delta=0.1)
