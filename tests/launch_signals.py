"""Restore Python's SIGINT handler for tests launched as shell background jobs."""

import signal
import threading


if (threading.current_thread() is threading.main_thread()
        and signal.getsignal(signal.SIGINT) is signal.SIG_IGN):
    signal.signal(signal.SIGINT, signal.default_int_handler)
