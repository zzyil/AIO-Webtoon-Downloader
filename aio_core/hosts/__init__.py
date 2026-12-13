"""Host-side pieces written in Python: the Android host's engine executor.

On desktop the host is another program (Electron: UI-source/electron/core/).
On Android the core runs in the app's main process, so the part of the host that
starts, reads and stops engine jobs is Python and lives here (proc_engine.py,
android_spawner.py, activity.py). Each job runs in a process of its own, whose
bootstrap is engine_child.py. The Kotlin half (android/.../web/ and
android/.../engine/) keeps only what needs the OS.
"""
