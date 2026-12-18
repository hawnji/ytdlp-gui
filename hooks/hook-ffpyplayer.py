"""Include ffpyplayer's Windows FFmpeg and SDL dependencies in the standalone app."""
from pathlib import Path

from ffpyplayer import dep_bins
from PyInstaller.utils.hooks import collect_submodules

hiddenimports = collect_submodules('ffpyplayer', filter=lambda name: 'tests' not in name)
binaries = [(str(dll), '.') for folder in dep_bins for dll in Path(folder).glob('*.dll')]
