"""One lock for the shared browser profile.

Chrome refuses to open the same user-data directory twice ("Opening in existing browser session"), so two
shopping runs at once used to make the second one fail. Runs now queue for the profile instead.
"""

import threading

from app.services import cancellation

PROFILE_LOCK = threading.Lock()


def acquire_profile() -> None:
    """Wait for the profile, giving up if the user cancels this run while it is queued."""
    cancellation.check()
    while not PROFILE_LOCK.acquire(timeout=0.5):
        cancellation.check()
