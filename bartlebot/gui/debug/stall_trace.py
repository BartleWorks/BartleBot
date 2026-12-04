"""Developer-only watchdog for a frozen window: what held the event loop, caught while it held.

On only with ``BARTLEBOT_DEV`` set (see ``store_roots.dev_mode``), for the whole session.
The run trace (``bot/run_trace.py``) measures stalls too, but only during a run, and only
once a stall is over, when whatever held the loop has returned and left nothing behind to
say what it was. A freeze outside a run -- the window opened maximized, TP to player from
the editor -- was measured by nothing at all.

So a heartbeat on the loop stamps the time, and a watchdog thread of its own wakes when
the next stamp is ``DUMP_AFTER`` overdue and writes every Python thread's stack, taken
*during* the freeze, once per freeze. A main thread whose stack ends in qasync's
``run_forever``, with no BartleBot frame above it, is held in Qt's or Windows' native code
rather than in ours.

The watchdog takes the stacks with :func:`sys._current_frames`, under the GIL. It was
:func:`faulthandler.dump_traceback_later` until it crashed the app twice (2026-11-01 and
-12-04, an access violation in ``python313.dll``): faulthandler's C thread walks every
thread's frames *without* the GIL, so a loop that let go just as the dump began popped
frames out from under it. The GIL is the price: native code that holds it for the whole
freeze is dumped only once it lets go. Qt and Windows calls release it, which covers the
freezes seen here.

Each session writes ``logs/stalls/stalls_<time>.txt``: the dump, then a line with the wall
time and how long the loop was held, written once it lets go, when a WARNING in the
session log names the length and the file too. A session that never froze leaves no file.
A dump is file names, line numbers and function names, never a value, so no player data
reaches it.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import sys
import threading
import time
from pathlib import Path
from types import FrameType

logger = logging.getLogger(__name__)

#: How often the heartbeat wakes.
HEARTBEAT_INTERVAL = 0.25

#: How long past a heartbeat's time the loop has to be held before the stacks are dumped.
#: Long enough that start-up's ordinary work, and a run's sub-second stalls, dump nothing.
DUMP_AFTER = 1.0

#: Stall files kept, as session logs keep ten.
KEEP_FILES = 10


def stall_dir() -> Path:
    from bartleby.qt.app.logging_setup import session_log_dir  # noqa: PLC0415 - kept off this module's import path

    return session_log_dir() / "stalls"


class StallTracer:
    """Dumps every thread's stack whenever the event loop is held. See the module docstring."""

    def __init__(
        self,
        directory: Path | None = None,
        *,
        interval: float = HEARTBEAT_INTERVAL,
        dump_after: float = DUMP_AFTER,
    ) -> None:
        self._directory = directory or stall_dir()
        self._interval = interval
        self._dump_after = dump_after
        self._path: Path | None = None
        self._file = None
        self._task: asyncio.Task | None = None
        self._beat = 0.0
        self._stopping = threading.Event()
        self._watchdog: threading.Thread | None = None
        # The loop's heartbeat and the watchdog both write the file.
        self._write_lock = threading.Lock()

    @property
    def path(self) -> Path | None:
        """This session's stall file, once started."""
        return self._path

    def start(self) -> None:
        """Open the session's file, start the watchdog, then keep stamping the heartbeat from the loop.

        Stamped here, not only from the heartbeat, so a freeze before the loop first gets
        round to the heartbeat is caught as well. Call with the app's loop set, running
        or about to run.
        """
        try:
            self._directory.mkdir(parents=True, exist_ok=True)
            _prune(self._directory)
            self._path = self._directory / datetime.datetime.now().strftime("stalls_%Y-%m-%d_%H-%M-%S.txt")
            self._file = self._path.open("w", encoding="utf-8")
        except OSError:
            logger.warning("Could not start the stall tracer", exc_info=True)
            return
        self._beat = time.perf_counter()
        self._stopping.clear()
        self._watchdog = threading.Thread(target=self._run_watchdog, name="stall-watchdog", daemon=True)
        self._watchdog.start()
        self._task = asyncio.get_event_loop().create_task(self._watch())
        logger.info("Stall tracer on (BARTLEBOT_DEV); the stacks of a held event loop go to %s", self._path)

    def stop(self) -> None:
        """Stop the watchdog and close the file, deleting it if nothing was ever held."""
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if self._file is None:
            return
        self._stopping.set()
        if self._watchdog is not None:
            self._watchdog.join(timeout=2.0)
            self._watchdog = None
        with self._write_lock:
            self._file.close()
            self._file = None
        try:
            if self._path.stat().st_size == 0:
                self._path.unlink()
        except OSError:
            pass

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            held = time.perf_counter() - self._beat - self._interval
            if held >= self._dump_after:
                self._record(held)
            self._beat = time.perf_counter()

    def _run_watchdog(self) -> None:
        """Sleep until the next heartbeat is ``dump_after`` overdue; if it still is, dump. Once per freeze."""
        dumped_for = None
        while True:
            beat = self._beat
            overdue_at = beat + self._interval + self._dump_after
            wait = self._interval if beat == dumped_for else overdue_at - time.perf_counter()
            if beat == dumped_for or wait > 0:
                if self._stopping.wait(max(wait, 0.0)):
                    return
                continue
            self._dump(time.perf_counter() - beat - self._interval)
            dumped_for = beat

    def _dump(self, held: float) -> None:
        """Write every thread's stack but the watchdog's own, most recent call first."""
        names = {thread.ident: thread.name for thread in threading.enumerate()}
        me = threading.get_ident()
        stacks = [(ident, _walk(frame)) for ident, frame in sys._current_frames().items() if ident != me]
        lines = [f"Stacks taken {held:.1f}s into a held event loop:\n"]
        for ident, frames in stacks:
            lines.append(f"\nThread {ident:#010x} {names.get(ident, '')} (most recent call first):\n")
            lines.extend(f'  File "{file}", line {line} in {name}\n' for file, line, name in frames)
        lines.append("\n")
        self._write("".join(lines))

    def _record(self, held: float) -> None:
        """Close off the dump the watchdog wrote while the loop was held, and say so in the log."""
        end = datetime.datetime.now()
        begin = end - datetime.timedelta(seconds=held)
        self._write(f"--- The event loop was held for {held:.1f}s, from {_clock(begin)} to {_clock(end)}.\n\n")
        logger.warning("Event loop held for %.1fs; the stacks taken during it are in %s", held, self._path)

    def _write(self, text: str) -> None:
        with self._write_lock:
            if self._file is None:
                return
            try:
                self._file.write(text)
                self._file.flush()
            except OSError:
                pass


def _walk(frame: FrameType | None) -> list[tuple[str, int | None, str]]:
    """A frame's stack as (file, line, function), copied out at once rather than formatted on the way."""
    frames = []
    while frame is not None:
        frames.append((frame.f_code.co_filename, frame.f_lineno, frame.f_code.co_name))
        frame = frame.f_back
    return frames


def _clock(moment: datetime.datetime) -> str:
    """*moment* as the session log writes it: to the millisecond."""
    return moment.strftime("%H:%M:%S.%f")[:-3]


def _prune(directory: Path) -> None:
    files = sorted(directory.glob("stalls_*.txt"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in files[KEEP_FILES - 1 :]:
        try:
            old.unlink()
        except OSError:
            pass
