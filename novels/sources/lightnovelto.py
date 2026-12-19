"""Novels on lightnovel.to.

Links: /novel/{slug}, and /chapter-{number} behind it.
Its robots.txt shuts out Claude and other AI agents: an AI session working on this file
makes no request there; the tests are offline and a person runs the live ones.
Not written yet (novels/sources/__init__.py Unbuilt).
"""
from __future__ import annotations

from novels.sources import Unbuilt

_BASE = "https://lightnovel.to"


class LightNovelTo(Unbuilt):
    site = "lightnovelto"
