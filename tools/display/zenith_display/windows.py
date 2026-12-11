"""Put an application's window on the virtual display.

Making the display exist is only half of a usable stream.  In **Extend** mode
the virtual output is one monitor among several, and an app that opens its
window fullscreen on whatever the compositor considers primary will happily
render on a screen the client cannot see -- the stream shows an empty desktop
while the user hears the app running.  That is exactly what Steam Big Picture
does: it maps a ``Steam Big Picture Mode`` window seconds after launch, on the
monitor it last used, not on the one carrying the stream.

So after the layout is applied, move the window.  The compositor is the only
thing that knows where an output really is (it renorms positions after every
apply, and a scale change alters the logical size), so the target rectangle is
read back from the layout backend rather than assumed.

Two implementations, chosen by what the session speaks:

* **KWin (Wayland/X11)** -- ``kdotool``, the xdotool-alike for KDE.  It really
  talks to KWin's scripting interface, which is why it needs
  ``KDE_SESSION_VERSION`` in the environment even on Plasma 6: a Zenith stream
  started from a systemd user unit does not necessarily inherit the session's
  copy of that variable, and kdotool refuses to run without it.
* **X11** -- ``wmctrl``, which lists geometries and moves windows by id.

Everything else (GNOME Wayland, wlroots without a placement tool) degrades: a
window left where it was is a cosmetic problem, and must never fail the
stream that is otherwise working.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import List, Optional

from .detect import Environment
from .runner import Runner

log = logging.getLogger("zenith-display")


@dataclass(frozen=True)
class Window:
    """One toplevel window, as the placement backend sees it."""

    id: str
    title: str
    x: int = 0
    y: int = 0
    width: int = 0
    height: int = 0


class WindowManager:
    """Find a window by title, and move it somewhere.

    Deliberately small: Zenith needs exactly two operations, and every extra
    one is another thing that behaves differently on every compositor.
    """

    name = "abstract"

    def __init__(self, runner: Runner) -> None:
        self.runner = runner

    def find(self, pattern: str) -> List[Window]:
        raise NotImplementedError

    def move(self, window: Window, x: int, y: int, width: int, height: int) -> None:
        raise NotImplementedError


class KWinWindowManager(WindowManager):
    """KWin through kdotool."""

    name = "kwin-kdotool"

    # kdotool reads this to decide whether the running KWin is supported.  It
    # checks the session version, not the compositor version, so "6" is right
    # for every Plasma 6 release.
    ENV = {"KDE_SESSION_VERSION": "6"}

    _POSITION = re.compile(r"Position:\s*(-?\d+),(-?\d+)")
    _GEOMETRY = re.compile(r"Geometry:\s*(\d+)x(\d+)")

    def find(self, pattern: str) -> List[Window]:
        res = self.runner.query(["kdotool", "search", "--title", pattern], env=self.ENV)
        if not res.ok:
            return []
        windows = []
        for wid in res.stdout.split():
            title = self.runner.query(["kdotool", "getwindowname", wid], env=self.ENV).stdout.strip()
            geometry = self.runner.query(
                ["kdotool", "getwindowgeometry", wid], env=self.ENV).stdout
            pos = self._POSITION.search(geometry)
            size = self._GEOMETRY.search(geometry)
            windows.append(Window(
                id=wid,
                title=title,
                x=int(pos.group(1)) if pos else 0,
                y=int(pos.group(2)) if pos else 0,
                width=int(size.group(1)) if size else 0,
                height=int(size.group(2)) if size else 0,
            ))
        return windows

    def move(self, window: Window, x: int, y: int, width: int, height: int) -> None:
        # By id, not by title again: the title matched once, and re-searching it
        # could move a second window that appeared in between.
        res = self.runner.run(
            ["kdotool", "windowmove", window.id, str(x), str(y),
             "windowsize", window.id, str(width), str(height)],
            env=self.ENV,
        )
        # kdotool exits 0 even when it prints an error, so the exit status is
        # not evidence that anything moved.
        message = f"{res.stdout}\n{res.stderr}".lower()
        if not res.ok or "error" in message:
            raise RuntimeError(f"kdotool could not place {window.id}: "
                               f"{(res.stdout or res.stderr).strip()}")


class X11WindowManager(WindowManager):
    """X11 through wmctrl."""

    name = "x11-wmctrl"

    def find(self, pattern: str) -> List[Window]:
        res = self.runner.query(["wmctrl", "-lG"])
        if not res.ok:
            return []
        windows = []
        for line in res.stdout.splitlines():
            # id desktop x y width height host title...
            parts = line.split(None, 7)
            if len(parts) < 8 or not re.search(pattern, parts[7]):
                continue
            windows.append(Window(
                id=parts[0],
                title=parts[7],
                x=int(parts[2]),
                y=int(parts[3]),
                width=int(parts[4]),
                height=int(parts[5]),
            ))
        return windows

    def move(self, window: Window, x: int, y: int, width: int, height: int) -> None:
        # -1 = use the window's current desktop; 0 = leave gravity alone.
        self.runner.run(["wmctrl", "-ir", window.id,
                         "-e", f"0,{x},{y},{width},{height}"], check=True)


def get_window_manager(env: Environment, runner: Runner) -> Optional[WindowManager]:
    """The placement backend this session can actually use, if any."""
    if env.session_type == "wayland" and "kde" in env.desktop and env.tools.get("kdotool"):
        return KWinWindowManager(runner)
    if env.session_type == "x11" and env.tools.get("wmctrl"):
        return X11WindowManager(runner)
    return None


def wait_for_window(wm: WindowManager, pattern: str, timeout: float = 30.0,
                    poll: float = 0.25) -> Optional[Window]:
    """Block until a window matching `pattern` exists, or time runs out.

    A wait, not a sleep: Steam needs several seconds to switch into Big Picture
    on a good day and much longer on a cold client, and a fixed sleep is either
    too short or wasted on every connection.
    """
    deadline = time.monotonic() + timeout
    while True:
        found = wm.find(pattern)
        if found:
            return found[0]
        if time.monotonic() >= deadline:
            return None
        time.sleep(poll)


def fit_window(wm: WindowManager, window: Window, x: int, y: int,
               width: int, height: int, settle: float = 1.0) -> None:
    """Move and resize a window, twice.

    Once is not enough in practice: an app that maps fullscreen re-asserts its
    own geometry just after the first move, and the second one lands after
    that.  Cheap insurance, and the alternative is a window that is correct
    for a fraction of a second and then wrong for the whole session.
    """
    wm.move(window, x, y, width, height)
    if settle > 0:
        time.sleep(settle)
    wm.move(window, x, y, width, height)
