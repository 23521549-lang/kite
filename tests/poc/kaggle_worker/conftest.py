"""Shared test setup: keep the graphify code map and the fast path's gateway call out of tests
unless a test asks for them."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from poc.kaggle_worker import codemap, sandbox


def pytest_configure(config):
    config.addinivalue_line("markers", "graphify: test uses the real graphify command (skipped if missing)")
    config.addinivalue_line("markers", "gateway_asker: test uses the real sandbox.gateway_asker (with a fake urlopen)")
    config.addinivalue_line("markers", "idle_helpers: test uses the real sandbox.idle_helpers (with a fake urlopen)")


@pytest.fixture(autouse=True)
def _no_real_home(tmp_path_factory, monkeypatch):
    # Kite also looks in the home folder (bench folders for cleanup and bench history, the chat's
    # sessions for kite busy): on the machine that runs Kite (EC2) a test would see that machine's own.
    # Playwright keeps finding the browsers installed under the real one (the web pages test), and
    # so does Kite's Chromium fallback chain (the puppeteer cache under the real home): the
    # collection-time browser_missing() skip in test_browser.py must agree with what a launch
    # finds at run time, or a puppeteer-only machine un-skips tests its faked HOME then breaks.
    cache = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH",
                       os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or str(Path(cache) / "ms-playwright"))
    monkeypatch.setenv("PUPPETEER_CACHE_DIR",
                       os.environ.get("PUPPETEER_CACHE_DIR") or str(Path(cache) / "puppeteer"))
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))


@pytest.fixture(autouse=True)
def _no_graphify_by_default(request, monkeypatch):
    # With graphify installed (the EC2 venv), every sandbox test would otherwise build a real
    # code map and see different prompts; tests opt in with @pytest.mark.graphify or a fake build.
    if request.node.get_closest_marker("graphify") is None:
        monkeypatch.setattr(codemap, "graphify_cli", lambda: None)


@pytest.fixture(autouse=True)
def _no_gateway_fast_path(request, monkeypatch):
    # The fast path asks the real gateway; tests pass their own `asker` (or a fake gateway_asker).
    if request.node.get_closest_marker("gateway_asker") is None:
        monkeypatch.setattr(sandbox, "gateway_asker", lambda *args, **kwargs: None)


@pytest.fixture(autouse=True)
def _no_second_worker(request, monkeypatch):
    # Best-of-N looks for idle workers on the real gateway; tests say which helpers exist.
    if request.node.get_closest_marker("idle_helpers") is None:
        monkeypatch.setattr(sandbox, "idle_helpers", lambda *args, **kwargs: [])
