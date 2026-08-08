"""
Shared live-log channel between userbot (producer) and logs_bot (consumer).

Design:
  • userbot._ads_worker calls emit_line() / emit_instant() after every ad
    send, passing the owner's Telegram user_id alongside the text.
  • logs_bot runs a consumer coroutine that drains the queue and delivers
    each event ONLY to the subscriber whose user_id matches the owner_id.
  • Complete per-user isolation: no subscriber ever sees another user's logs.
  • Subscribers are stored in memory (_subscribers set) and persisted to the
    DB (settings key "logs_bot_subscribers") so they survive restarts.

Queue item format:
  ("line",    text, owner_id)  — individual delivery result (success / failure).
  ("instant", text, owner_id)  — sent immediately (cycle start / end / stats).

Both kinds are routed exclusively to the subscriber whose ID == owner_id.
"""
import asyncio

# Created by init() — must be called before any emit.
_queue: asyncio.Queue | None = None

# In-memory set of subscriber Telegram user IDs.
_subscribers: set[int] = set()


def init() -> None:
    """Initialise the shared queue.  Call once at process startup."""
    global _queue
    _queue = asyncio.Queue(maxsize=50_000)


def emit_line(text: str, owner_id: int) -> None:
    """Enqueue a per-delivery log line tagged with the owner's user ID.

    Only enqueues if the owner is currently subscribed — avoids filling the
    queue for users who have never opened the Ads Logs Bot.  Non-blocking.
    """
    if _queue is not None and owner_id in _subscribers:
        try:
            _queue.put_nowait(("line", text, owner_id))
        except asyncio.QueueFull:
            pass


def emit_instant(text: str, owner_id: int) -> None:
    """Enqueue a cycle-level message (sent immediately) tagged with owner_id."""
    if _queue is not None and owner_id in _subscribers:
        try:
            _queue.put_nowait(("instant", text, owner_id))
        except asyncio.QueueFull:
            pass


def add_subscriber(user_id: int) -> None:
    _subscribers.add(user_id)


def remove_subscriber(user_id: int) -> None:
    _subscribers.discard(user_id)


def get_subscribers() -> frozenset[int]:
    return frozenset(_subscribers)


def load_subscribers(ids: list[int]) -> None:
    """Bulk-load subscriber IDs at startup (from DB)."""
    _subscribers.update(ids)
