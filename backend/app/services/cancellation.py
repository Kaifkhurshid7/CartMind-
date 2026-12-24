"""Lets the user stop a run that is in progress.

Every run has a token. After `request()` the run can no longer save anything or start an Add to Cart click: its next
attempt raises `RunCancelled`, which unwinds the graph and closes the browser. The one exception is a click that has
already begun (`commit`): it can't be undone, so the run finishes checking the cart and reports what really happened.

The token travels in a context variable, so code outside a run (API requests, tests) is unaffected.
"""

import threading
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Literal

MAYBE_IN_CART = "Cancelled, but Add to Cart had already been pressed, so the item may be in your cart. Please check it."


class RunCancelled(Exception):
    """The user cancelled this run."""


class _Token:
    """Cancellation flags for one run."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requested = False  # cancelled: stop at the next opportunity
        self.committed = False  # Add to Cart is being pressed: too late to stop
        self.late = False  # the user tried to cancel while committed
        self.clicked = False  # Add to Cart was pressed at some point in this run


_current: ContextVar[_Token | None] = ContextVar("cartmind_run", default=None)
_active: dict[str, _Token] = {}
_active_lock = threading.Lock()


@contextmanager
def run(session_id: str):
    """Marks the enclosed code as the session's current run."""
    token = _Token()
    with _active_lock:
        _active[session_id] = token
    reset = _current.set(token)
    try:
        yield
    finally:
        _current.reset(reset)
        with _active_lock:
            if _active.get(session_id) is token:  # a newer run may have replaced it
                del _active[session_id]


def request(session_id: str) -> Literal["cancelled", "cancelled_after_click", "too_late"] | None:
    """Ask the session's run to stop. None when nothing is running."""
    with _active_lock:
        token = _active.get(session_id)
    if token is None:
        return None
    with token.lock:
        if token.committed:
            token.late = True
            return "too_late"
        token.requested = True
        return "cancelled_after_click" if token.clicked else "cancelled"


def check() -> None:
    """Raise if the current run was cancelled."""
    token = _current.get()
    if token is not None and token.requested:
        raise RunCancelled()


def guarded(fn):
    """For functions that save run state: a cancelled run must not write, not even if it is cancelled mid-write."""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        token = _current.get()
        if token is None:
            return fn(*args, **kwargs)
        with token.lock:
            if token.requested:
                raise RunCancelled()
            return fn(*args, **kwargs)

    return wrapper


def commit() -> None:
    """Call immediately before pressing Add to Cart. Raises if the user has already cancelled."""
    token = _current.get()
    if token is None:
        return
    with token.lock:
        if token.requested:
            raise RunCancelled()
        token.committed = token.clicked = True


def end_attempt() -> bool:
    """An add-to-cart attempt ended without success. True if the user tried to cancel during it: stop here."""
    token = _current.get()
    if token is None:
        return False
    with token.lock:
        if not token.late:
            token.committed = False
        return token.late


def cart_was_clicked() -> bool:
    """Whether Add to Cart was pressed during this run."""
    token = _current.get()
    return token is not None and token.clicked
