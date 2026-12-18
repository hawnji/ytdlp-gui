"""Queue and playback controls without a display, audio device or network."""
import tkinter as tk
import unittest
from unittest.mock import patch

from grabbit_media import Player, clock


class PlayerTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tcl()
        self.root.hide_player = lambda: None
        self.player = Player(self.root)
        self.items = [{'path': f'{n}.mp3'} for n in range(4)]
        self.items[1]['_missing'] = True
        self.played = []

        def start(item):
            self.player.current = item
            self.played.append(item['path'])

        self.player._start = start

    def test_queue_skips_missing_and_stops(self):
        p = self.player
        p.play(self.items[0], self.items)
        for _ in range(3):
            p.step(automatic=True)
        self.assertEqual(self.played, ['0.mp3', '2.mp3', '3.mp3'])
        self.assertIsNone(p.current)

    def test_repeat_and_manual_navigation(self):
        p = self.player
        p.play(self.items[2], self.items)
        p.repeat.set(True)
        p.step(automatic=True)
        p.step()
        p.step()
        p.step(-1)
        self.assertEqual(self.played, ['2.mp3','2.mp3','3.mp3','0.mp3','3.mp3'])

    def test_shuffle_preserves_selection_and_original_order(self):
        p = self.player
        p.play(self.items[2], self.items)
        with patch('grabbit_media.random.shuffle', side_effect=lambda items: items.reverse()):
            p.shuffle.set(True)
        self.assertEqual(p.order, [self.items[i] for i in (2, 3, 0)])
        p.shuffle.set(False)
        self.assertEqual(p.order, [self.items[i] for i in (0, 2, 3)])

    def test_clock(self):
        self.assertEqual(clock(121.5), '2:01')
        self.assertEqual(clock(-1), '0:00')
