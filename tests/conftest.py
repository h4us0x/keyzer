"""Shared test setup for the KEYZER suite.

Importing this module (pytest auto-imports conftest.py; the unittest files
import it explicitly) guarantees, before any test runs:

  * ``app/`` is on ``sys.path`` so ``import engine`` / ``import backend`` work
    exactly as they do when the app launches from the repo root.
  * Qt runs headless. The backend constructs a ``QGuiApplication`` and touches
    the clipboard, so the offscreen platform must be selected *before* PySide6
    is imported anywhere.
  * input-remapper's noisy pydantic-v1 deprecation warning (emitted on import
    of the engine's transitive deps) is silenced so ``pytest -q`` stays clean.

It deliberately does NOT touch ``XDG_CONFIG_HOME`` globally: each backend test
points it at its own temp dir so profiles persist in isolation, and the engine
tests that write presets do the same. Setting it here would couple every test
to one shared dir and defeat that isolation.
"""
from __future__ import annotations

import os
import sys
import warnings
from pathlib import Path

# Headless Qt — must be set before PySide6 is imported by anyone.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# Hardware-independent: the backend's "which devices are plugged in" scan reads
# this instead of /sys/bus/usb, so a Razer on the dev box can't change test results.
os.environ.setdefault("KEYZER_USB_SYSFS", "/nonexistent/keyzer-test-usb")

warnings.filterwarnings("ignore")

REPO = Path(__file__).resolve().parent.parent
APP = REPO / "app"
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

# Never drive the real input-remapper daemon or systemd from a test run: a test
# that applies a profile would otherwise start/stop presets on the developer's
# actual devices (it did — every run stopped a plugged-in Naga's injection).
# Tests that need daemon behaviour patch engine._control themselves.
import subprocess as _subprocess  # noqa: E402

import actions as _actions  # noqa: E402
import engine as _engine  # noqa: E402


def _offline_control(*args):
    return _subprocess.CompletedProcess(list(args), 1, "", "input-remapper offline (test isolation)")


_engine._control = _offline_control
_actions.real_ensure_service = _actions.ensure_service   # for the one test that checks it
_actions.ensure_service = lambda: None

# engine.CONNECTIONS is fixed at import (from the real XDG_CONFIG_HOME); point it at a
# throwaway file so apply tests never write the developer's ~/.config/keyzer.
import atexit as _atexit  # noqa: E402
import tempfile as _tempfile  # noqa: E402

_conn_dir = _tempfile.TemporaryDirectory(prefix="keyzer-test-")
_atexit.register(_conn_dir.cleanup)
_engine.CONNECTIONS = Path(_conn_dir.name) / "connections.json"
