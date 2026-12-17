"""Timestamp script events without changing third-party log output."""
from datetime import datetime


def event(message, *, file=None, flush=True):
    print(f'{datetime.now():%Y-%m-%d %H:%M:%S} {message}', file=file, flush=flush)
