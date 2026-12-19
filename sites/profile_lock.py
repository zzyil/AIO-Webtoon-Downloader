"""Alias of the top-level `file_lock` module (moved there so the app core can
lock .aio_series.json without importing the `sites` package; see file_lock.py's
header). Replacing this module in sys.modules makes `sites.profile_lock` and
`file_lock` the SAME object: one lock registry per process, and a test that
monkeypatches `sites.profile_lock.X` patches what every caller uses.
"""

import sys

import file_lock

sys.modules[__name__] = file_lock
