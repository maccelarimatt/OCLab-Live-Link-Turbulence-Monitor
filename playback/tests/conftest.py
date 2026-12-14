"""Make oclab_voa (playback/) and the recorder's oclab package (src/) importable without installing."""
import sys
from pathlib import Path

PLAYBACK = Path(__file__).resolve().parents[1]
for path in (PLAYBACK, PLAYBACK.parent / "src"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
