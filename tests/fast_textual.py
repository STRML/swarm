"""Speed up Textual Pilot tests without sacrificing event processing.

Textual's `wait_for_idle` sleeps in 20 ms (`1/50` s) wall-clock increments until
process CPU drops below 5% (up to 1 s per call), and `App._press_keys` invokes
it twice per keystroke. Under `pytest -n auto` CPU load, that burns ~150+ s of
pure `select()` waiting even though `Pilot._wait_for_screen()` already drains
every widget message queue deterministically.

Replacing `wait_for_idle` with a short multi-tick `asyncio.sleep(0)` yield
preserves deterministic message/refresh processing while cutting Textual test
wall time by ~6-8x.
"""
import asyncio

_INSTALLED = False


async def _fast_wait_for_idle(min_sleep: float = 0.0, max_sleep: float = 1.0) -> None:
    # A 1ms real sleep lets Textual's short timers/compositor ticks advance while
    # eliminating its 20ms-1000ms CPU-busy wall-clock spin under parallel pytest.
    await asyncio.sleep(0.001)
    await asyncio.sleep(0)


def install() -> None:
    global _INSTALLED
    if _INSTALLED:
        return
    try:
        import textual._wait
        import textual.app
        import textual.pilot
    except ImportError:
        return
    textual._wait.wait_for_idle = _fast_wait_for_idle
    textual.app.wait_for_idle = _fast_wait_for_idle
    textual.pilot.wait_for_idle = _fast_wait_for_idle

    orig_pause = textual.pilot.Pilot.pause

    async def _fast_pause(self, delay: float | None = None) -> None:
        await orig_pause(self, delay)
        if delay is None:
            stack = getattr(self.app, "_screen_stack", None)
            screen = stack[-1] if stack else None
            if getattr(screen, "render_pending", False) and hasattr(screen, "render_frame"):
                screen.render_frame()
            await self._wait_for_screen()

    textual.pilot.Pilot.pause = _fast_pause

    orig_resize = textual.pilot.Pilot.resize_terminal

    async def _fast_resize_terminal(self, width: int, height: int) -> None:
        await orig_resize(self, width, height)
        # Textual debounces/composes resize across a short timer; drain screen + 1 tick.
        await asyncio.sleep(0.005)
        await self._wait_for_screen()

    textual.pilot.Pilot.resize_terminal = _fast_resize_terminal
    _INSTALLED = True
