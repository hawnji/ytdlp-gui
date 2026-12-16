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

    def test_batch(self):
        redirect = ('', SimpleNamespace(url='https://suno.com/song/' + SunoTests.sid))
        other = 'https://suno.com/song/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
        for fmt, codec in [('Original M4A', 'opus'), ('mp3', 'mp3'), ('m4a (AAC)', 'aac'), ('wav', 'pcm_s16le')]:
            with self.subTest(fmt=fmt), tempfile.TemporaryDirectory() as folder:
                playback = g.SunoPlayback(output=fmt)
                settings = playback.settings(dict(g.DEFAULTS, outdir_audio=folder, embed_thumb=False, only_new=False))
                messages = queue.Queue()
                worker = g.Worker([SunoTests.share, other], g.build_args(settings), messages, parallel=4, playback=playback)
                self.assertEqual(worker.parallel, 1)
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
