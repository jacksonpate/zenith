"""Window placement: find the right window, and move it onto the VDD."""

from types import SimpleNamespace

import pytest
from conftest import FakeRunner

from zenith_display import cli, snapshot, windows
from zenith_display.detect import Environment
from zenith_display.layouts import OutputState
from zenith_display.windows import (
    KWinWindowManager,
    Window,
    X11WindowManager,
    fit_window,
    get_window_manager,
    wait_for_window,
)

# ---------------------------------------------------------------- KWin ----

KWIN_ENV = {"KDE_SESSION_VERSION": "6"}


def test_kwin_find_reads_title_and_geometry():
    runner = FakeRunner({
        ("kdotool", "search", "--title", "Steam"): "{abc}\n",
        ("kdotool", "getwindowname", "{abc}"): "Steam Big Picture Mode\n",
        ("kdotool", "getwindowgeometry", "{abc}"):
            "Window {abc}\n  Position: 5120,0\n  Geometry: 1920x1080\n",
    })
    found = KWinWindowManager(runner).find("Steam")
    assert found == [Window("{abc}", "Steam Big Picture Mode", 5120, 0, 1920, 1080)]
    # kdotool refuses to run on Plasma 6 without this, even though it is one.
    assert runner.envs[0] == KWIN_ENV


def test_kwin_move_uses_the_id_and_sets_the_session_version():
    runner = FakeRunner()
    KWinWindowManager(runner).move(Window("{abc}", "Steam Big Picture Mode"),
                                   5120, 0, 1920, 1080)
    assert runner.trace[-1] == [
        "kdotool", "windowmove", "{abc}", "5120", "0",
        "windowsize", "{abc}", "1920", "1080",
    ]
    assert runner.envs[-1] == KWIN_ENV


def test_kwin_error_output_is_a_failure_even_with_exit_status_zero():
    """kdotool prints "Error: ..." and still exits 0."""
    from zenith_display.runner import Result

    runner = FakeRunner({
        ("kdotool", "windowmove", "{abc}", "0", "0",
         "windowsize", "{abc}", "1", "1"):
            Result(argv=[], returncode=0, stdout="Error: Unsupported KDE version."),
    })
    with pytest.raises(RuntimeError, match="kdotool"):
        KWinWindowManager(runner).move(Window("{abc}", "t"), 0, 0, 1, 1)


# ----------------------------------------------------------------- X11 ----

def test_x11_find_parses_wmctrl_and_matches_on_title():
    runner = FakeRunner({"wmctrl": (
        "0x01200007  0 2560 0 2560 1440 host Steam Big Picture Mode\n"
        "0x01400009  0 0    0 1920 1080 host Konsole\n"
    )})
    found = X11WindowManager(runner).find("Big Picture")
    assert found == [Window("0x01200007", "Steam Big Picture Mode", 2560, 0, 2560, 1440)]


def test_x11_move_uses_wmctrl_by_id():
    runner = FakeRunner()
    X11WindowManager(runner).move(Window("0x01200007", "t"), 5120, 0, 1920, 1080)
    assert runner.trace[-1] == ["wmctrl", "-ir", "0x01200007",
                                "-e", "0,5120,0,1920,1080"]


# ----------------------------------------------------------- selection ----

def test_kwin_is_used_on_kde_wayland():
    env = Environment(session_type="wayland", desktop="kde", tools={"kdotool": True})
    assert isinstance(get_window_manager(env, FakeRunner()), KWinWindowManager)


def test_x11_needs_wmctrl():
    env = Environment(session_type="x11", desktop="xfce", tools={"wmctrl": True})
    assert isinstance(get_window_manager(env, FakeRunner()), X11WindowManager)
    assert get_window_manager(Environment(session_type="x11", tools={}),
                              FakeRunner()) is None


def test_gnome_wayland_has_no_placement_tool():
    """No cross-app window placement protocol there: degrade, never guess."""
    env = Environment(session_type="wayland", desktop="gnome", tools={"kdotool": True})
    assert get_window_manager(env, FakeRunner()) is None


# -------------------------------------------------- waiting / fitting -----

class RecordingWM:
    def __init__(self, found=()):
        self.found = list(found)
        self.moves = []

    def find(self, pattern):
        return self.found

    def move(self, window, x, y, width, height):
        self.moves.append((window.id, x, y, width, height))


def test_wait_for_window_returns_none_on_timeout():
    assert wait_for_window(RecordingWM(), "Nope", timeout=0, poll=0) is None


def test_wait_for_window_returns_the_first_match():
    win = Window("w1", "Steam Big Picture Mode")
    assert wait_for_window(RecordingWM([win]), "Steam", timeout=0) == win


def test_fit_window_applies_twice(monkeypatch):
    """Big Picture re-asserts its geometry just after mapping."""
    monkeypatch.setattr(windows.time, "sleep", lambda _s: None)
    wm = RecordingWM()
    fit_window(wm, Window("w1", "t"), 5120, 0, 1920, 1080)
    assert wm.moves == [("w1", 5120, 0, 1920, 1080)] * 2


# ------------------------------------------------------------ CLI --------

class FakeBackend:
    name = "fake"

    def __init__(self, outputs):
        self._outputs = outputs

    def outputs(self):
        return self._outputs


def _cli_env(monkeypatch, tmp_path, outputs, wm):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    snapshot.save("fake", {"outputs": [{"name": "HDMI-A-1", "enabled": True}]},
                  provider="fake", vdd_output="DP-1")
    monkeypatch.setattr(cli.detect_mod, "detect", lambda runner=None: Environment())
    monkeypatch.setattr(cli, "get_backend", lambda env, runner: FakeBackend(outputs))
    monkeypatch.setattr(cli, "get_window_manager", lambda env, runner: wm)


def test_place_window_moves_the_window_to_the_recorded_vdd(monkeypatch, tmp_path):
    vdd = OutputState(name="DP-1", enabled=True, width=1920, height=1080,
                      x=5120, y=0, scale=1.0)
    wm = RecordingWM([Window("w1", "Steam Big Picture Mode")])
    _cli_env(monkeypatch, tmp_path, [vdd], wm)
    moved = []
    monkeypatch.setattr(cli, "fit_window",
                        lambda wm_, win, x, y, w, h: moved.append((win.id, x, y, w, h)))
    rc = cli.cmd_place_window(SimpleNamespace(
        title="Steam", output=None, timeout=0, dry_run=False, strict=False))
    assert rc == 0
    assert moved == [("w1", 5120, 0, 1920, 1080)]


def test_place_window_degrades_when_no_window_appears(monkeypatch, tmp_path):
    vdd = OutputState(name="DP-1", enabled=True, width=1920, height=1080)
    _cli_env(monkeypatch, tmp_path, [vdd], RecordingWM())
    rc = cli.cmd_place_window(SimpleNamespace(
        title="Steam", output=None, timeout=0, dry_run=False, strict=False))
    assert rc == cli.EXIT_OK  # degrade: never fail a stream that works


def test_place_window_strict_reports_the_missing_window(monkeypatch, tmp_path):
    vdd = OutputState(name="DP-1", enabled=True, width=1920, height=1080)
    _cli_env(monkeypatch, tmp_path, [vdd], RecordingWM())
    rc = cli.cmd_place_window(SimpleNamespace(
        title="Steam", output=None, timeout=0, dry_run=False, strict=True))
    assert rc == cli.EXIT_APPLY_FAILED
