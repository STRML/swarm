#!/usr/bin/env python3
"""Compare the CPU and terminal output of one or more board builds on a live room.

Each build runs `thebees board` in a hidden terminal at the same time, so they share the room's activity and the
machine's load. The boards only read Redis: the idle-room sweep that a board runs at start is off. CPU is a percent of
one core over each window. Linux `ps` counts whole seconds, so use long windows there.

    mkdir -p /tmp/main && git archive origin/main src | tar -x -C /tmp/main
    python3 scripts/board_bench.py --room my-room main=/tmp/main/src branch=src
"""
from __future__ import annotations

import argparse
import fcntl
import os
import pty
import signal
import struct
import subprocess
import sys
import termios
import threading
import time


class Board:
    def __init__(self, name, src, room, rows, cols):
        self.name = name
        self.written = 0
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.environ.update(PYTHONPATH=os.path.abspath(src), TERM="xterm-256color", COLORTERM="truecolor",
                              THEBEES_ARCHIVE_IDLE_HOURS="0")
            os.execv(sys.executable, [sys.executable, "-m", "thebees", "board", "--room", room])
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        threading.Thread(target=self.drain, daemon=True).start()

    def drain(self):
        while True:
            try:
                data = os.read(self.fd, 1 << 16)
            except OSError:
                return
            if not data:
                return
            self.written += len(data)

    def cpu_seconds(self):
        out = subprocess.run(["ps", "-p", str(self.pid), "-o", "time="], capture_output=True, text=True).stdout
        parts = [float(p) for p in out.strip().replace("-", ":").split(":") if p]
        if not parts:
            sys.exit(f"{self.name}: the board exited")
        seconds = 0.0
        for part in parts:
            seconds = seconds * 60 + part
        return seconds

    def stop(self):
        os.kill(self.pid, signal.SIGKILL)
        os.waitpid(self.pid, 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--room", required=True)
    parser.add_argument("--rows", type=int, default=64)
    parser.add_argument("--cols", type=int, default=114)
    parser.add_argument("--secs", type=float, default=20)
    parser.add_argument("--windows", type=int, default=2)
    parser.add_argument("--warmup", type=float, default=10)
    parser.add_argument("builds", nargs="+", metavar="name=src-dir")
    args = parser.parse_args()
    boards = []
    try:
        for build in args.builds:
            boards.append(Board(*build.split("=", 1), args.room, args.rows, args.cols))
        time.sleep(args.warmup)
        for window in range(args.windows):
            before = [(b.cpu_seconds(), b.written, time.time()) for b in boards]
            time.sleep(args.secs)
            for board, (cpu, written, started) in zip(boards, before):
                elapsed = time.time() - started
                percent = (board.cpu_seconds() - cpu) / elapsed * 100
                rate = (board.written - written) / elapsed / 1024
                print(f"{window}  {board.name:<16} {percent:5.1f}%  {rate:7.1f} KB/s", flush=True)
    finally:
        for board in boards:
            board.stop()


if __name__ == "__main__":
    main()
