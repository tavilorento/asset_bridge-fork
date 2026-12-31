from threading import Lock

from .main_thread import update_prop, force_ui_update


class Progress:
    """Used to keep track of the progress of a task, usually downloading an asset."""

    def __init__(self, max, data=None, propname=""):
        self.max = max
        self.data = data
        self.propname = propname
        self.message = ""
        self.cancelled = False
        # Download workers call increment(), so keep everything here plain Python.
        # The Blender property is only written, on the main thread, through update_prop.
        self._lock = Lock()
        self._written = None
        self._progress = 0
        if self.data is not None and self.propname:
            setattr(self.data, f"{self.propname}_active", True)
        self.progress = 0

    @property
    def progress(self):
        return self._progress

    @progress.setter
    def progress(self, value):
        self._progress = value
        prop_val = self.read()
        if self.data is not None and self.propname and prop_val != self._written:
            self._written = prop_val
            update_prop(self.data, self.propname, prop_val)
            force_ui_update()

    def increment(self, value=1):
        with self._lock:
            self.progress = self._progress + value

    def read(self):
        if not self.max or self.max <= 0:
            return 0.0
        return self.progress / self.max * 100

    def end(self):
        """Reset progress and clear instance state (never touches class attributes)."""
        if self.data is not None and self.propname:
            update_prop(self.data, f"{self.propname}_active", False)
        self._progress = 0
        self.data = None
        self.propname = ""

    def cancel(self):
        if self.data is not None and self.propname:
            update_prop(self.data, f"{self.propname}_active", False)
        self.cancelled = True
