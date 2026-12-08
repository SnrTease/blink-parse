"""App exit: AI browser closed, its virtual desktop removed only when nothing else is on it (no real keys/desktops)."""
import sys

import pytest

from app import ai_browser as A


class FakeVD:
    def __init__(self, count, cur, left=()):
        self.count, self.cur, self.left, self.calls = count, cur, list(left), []

    def state(self):
        return self.count, self.cur

    def go_to(self, t):
        self.calls.append(("go", t))
        self.cur = t

    def _combo(self, key, extended=False):
        self.calls.append(("combo", key))

    VK_F4 = A.VirtualDesktops.VK_F4
    remove = A.VirtualDesktops.remove

    def desktop_ids(self):
        return [b"d%d" % i for i in range(self.count)]

    def windows_on(self, desktop_id, skip_pids=None):
        return self.left


def test_remove_switches_closes_and_returns():
    vd = FakeVD(3, 0)
    assert vd.remove(1) and vd.calls == [("go", 1), ("combo", 0x73), ("go", 0)]
    vd = FakeVD(3, 2)                       # user was right of the removed desktop -> its index shifts left
    assert vd.remove(1) and vd.calls == [("go", 1), ("combo", 0x73), ("go", 1)]
    assert not FakeVD(2, 0).remove(0) and not FakeVD(2, 0).remove(5)


@pytest.mark.skipif(sys.platform != "win32", reason="virtual desktops are Windows-only")
def test_shutdown_keeps_desktop_with_other_windows(monkeypatch):
    logs = []
    monkeypatch.setattr(A, "cdp_alive", lambda url: False)
    busy = FakeVD(2, 0, left=["Документ — Word"])
    monkeypatch.setattr(A, "VirtualDesktops", lambda: busy)
    A.shutdown(2, log=logs.append)
    assert busy.calls == [] and "не удаляю" in logs[-1]

    free = FakeVD(2, 0)
    monkeypatch.setattr(A, "VirtualDesktops", lambda: free)
    A.shutdown(2, log=logs.append)
    assert ("combo", 0x73) in free.calls and logs[-1] == "Рабочий стол 2 удалён."

    none = FakeVD(1, 0)                     # desktop 2 does not exist -> nothing to do
    monkeypatch.setattr(A, "VirtualDesktops", lambda: none)
    A.shutdown(2, log=logs.append)
    assert none.calls == []


def test_shutdown_desktop_0_never_touches_desktops(monkeypatch):
    monkeypatch.setattr(A, "cdp_alive", lambda url: False)
    monkeypatch.setattr(A, "VirtualDesktops", lambda: pytest.fail("must not touch desktops"))
    A.shutdown(0, log=lambda m: None)


def test_launcher_calls_shutdown_unless_kept(monkeypatch):
    from app import launcher
    from app.config import get_settings
    called = []

    async def fake_serve(port, mode):
        raise KeyboardInterrupt

    monkeypatch.setattr(launcher, "serve", fake_serve)
    monkeypatch.setattr(launcher, "free_port", lambda p: p)
    monkeypatch.setattr(A, "shutdown", lambda desktop, log=print: called.append(desktop))
    monkeypatch.setattr(A, "ensure", lambda desktop, log=print: True)
    launcher.main(["--mode", "none", "--desktop", "3"])
    launcher.main(["--mode", "none", "--keep-ai-browser"])
    launcher.main(["--mode", "none", "--no-ai-browser"])
    monkeypatch.setattr(get_settings(), "ai_browser_on_exit", "keep")
    launcher.main(["--mode", "none"])
    assert called == [3]
