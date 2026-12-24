"""Unit tests for EventBus."""

import asyncio
import logging
from types import SimpleNamespace

import pytest
from soothe.events import EventPriority

from soothe_daemon.event import EventBus


@pytest.mark.asyncio
async def test_publish_to_single_subscriber():
    """Test publishing event to one subscriber."""
    bus = EventBus()
    queue: asyncio.Queue[dict[str, any]] = asyncio.Queue()

    await bus.subscribe("loop:abc123", queue)

    event = {"type": "test", "data": "hello"}
    await bus.publish("loop:abc123", event)

    received_data = await queue.get()
    # RFC-0022: EventBus now returns (event, event_meta) tuple
    assert isinstance(received_data, tuple)
    received_event, received_meta = received_data
    assert received_event == event
    assert received_meta is None  # No metadata provided


@pytest.mark.asyncio
async def test_publish_to_multiple_subscribers():
    """Test publishing event to multiple subscribers."""
    bus = EventBus()
    queue1: asyncio.Queue[dict[str, any]] = asyncio.Queue()
    queue2: asyncio.Queue[dict[str, any]] = asyncio.Queue()

    await bus.subscribe("loop:abc123", queue1)
    await bus.subscribe("loop:abc123", queue2)

    event = {"type": "test", "data": "hello"}
    await bus.publish("loop:abc123", event)

    # RFC-0022: EventBus now returns (event, event_meta) tuple
    received1 = await queue1.get()
    received2 = await queue2.get()
    assert isinstance(received1, tuple) and isinstance(received2, tuple)
    assert received1[0] == event
    assert received2[0] == event


@pytest.mark.asyncio
async def test_unsubscribe():
    """Test unsubscribing from topic."""
    bus = EventBus()
    queue: asyncio.Queue[dict[str, any]] = asyncio.Queue()

    await bus.subscribe("loop:abc123", queue)
    await bus.unsubscribe("loop:abc123", queue)

    event = {"type": "test", "data": "hello"}
    await bus.publish("loop:abc123", event)

    # Queue should be empty
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(queue.get(), timeout=0.1)


@pytest.mark.asyncio
async def test_unsubscribe_all():
    """Test unsubscribing from all topics."""
    bus = EventBus()
    queue: asyncio.Queue[dict[str, any]] = asyncio.Queue()

    await bus.subscribe("loop:abc123", queue)
    await bus.subscribe("loop:def456", queue)
    await bus.unsubscribe_all(queue)

    # Queue should not receive any events
    await bus.publish("loop:abc123", {"type": "test1"})
    await bus.publish("loop:def456", {"type": "test2"})

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(queue.get(), timeout=0.1)


@pytest.mark.asyncio
async def test_normal_drop_warnings_throttled(caplog: pytest.LogCaptureFixture) -> None:
    """Many NORMAL drops to a full queue produce at most one WARNING per throttle window."""
    bus = EventBus()
    queue: asyncio.Queue[dict[str, any]] = asyncio.Queue(maxsize=1)
    meta = SimpleNamespace(priority=EventPriority.NORMAL)

    await bus.subscribe("loop:flood", queue)

    with caplog.at_level(logging.WARNING):
        for _ in range(100):
            await bus.publish("loop:flood", {"type": "drop"}, event_meta=meta)

    warn_records = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warn_records) == 1
    assert "suppressing similar logs" in warn_records[0].message


@pytest.mark.asyncio
async def test_queue_overflow():
    """Test that events are dropped when queue is full."""
    bus = EventBus()
    # Queue with maxsize=1
    queue: asyncio.Queue[dict[str, any]] = asyncio.Queue(maxsize=1)

    await bus.subscribe("loop:abc123", queue)

    # Send 3 events, only first should be delivered
    for i in range(3):
        await bus.publish("loop:abc123", {"type": "test", "data": i})

    # Only one event in queue
    received_data = await queue.get()
    # RFC-0022: EventBus now returns (event, event_meta) tuple
    assert isinstance(received_data, tuple)
    event, _ = received_data
    assert event["data"] == 0

    # Queue is now empty (overflow events dropped)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(queue.get(), timeout=0.1)


@pytest.mark.asyncio
async def test_no_subscribers():
    """Test publishing to topic with no subscribers."""
    bus = EventBus()

    # Should not raise an error
    await bus.publish("loop:abc123", {"type": "test"})


@pytest.mark.asyncio
async def test_no_subscribers_drop_logs_at_debug(caplog):
    """Dropping pre-subscription status events is normal operation, not a fault."""
    from soothe_daemon.event.bus import _NO_SUBSCRIBER_LOG_LAST

    _NO_SUBSCRIBER_LOG_LAST.clear()
    bus = EventBus()
    with caplog.at_level(logging.DEBUG, logger="soothe_daemon.event.bus"):
        await bus.publish("global", {"type": "status"})
    drops = [r for r in caplog.records if "No subscribers" in r.getMessage()]
    assert drops, "expected the no-subscriber drop to be logged"
    assert drops[0].levelno == logging.DEBUG


@pytest.mark.asyncio
async def test_multiple_topics():
    """Test that subscribers only receive events for their topic."""
    bus = EventBus()
    queue1: asyncio.Queue[dict[str, any]] = asyncio.Queue()
    queue2: asyncio.Queue[dict[str, any]] = asyncio.Queue()

    await bus.subscribe("loop:abc123", queue1)
    await bus.subscribe("loop:def456", queue2)

    await bus.publish("loop:abc123", {"type": "test1"})
    await bus.publish("loop:def456", {"type": "test2"})

    # Each queue only gets its own topic
    # RFC-0022: EventBus now returns (event, event_meta) tuple
    received1 = await queue1.get()
    received2 = await queue2.get()
    assert isinstance(received1, tuple) and isinstance(received2, tuple)
    event1, _ = received1
    event2, _ = received2
    assert event1["type"] == "test1"
    assert event2["type"] == "test2"

    # Queues should be empty
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(queue1.get(), timeout=0.1)

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(queue2.get(), timeout=0.1)


@pytest.mark.asyncio
async def test_goal_completion_blocks_when_queue_full() -> None:
    """goal_completion wire frames block on overflow instead of being dropped."""
    bus = EventBus()
    queue: asyncio.Queue[dict[str, any]] = asyncio.Queue(maxsize=1)

    await bus.subscribe("loop:gc", queue)
    await bus.publish("loop:gc", {"type": "filler"})
    assert queue.full()

    gc_event = {
        "type": "event",
        "loop_id": "loop:gc",
        "mode": "messages",
        "data": ({"phase": "goal_completion", "content": "tail"}, {}),
    }
    publish_task = asyncio.create_task(bus.publish("loop:gc", gc_event))
    await asyncio.sleep(0.05)
    assert not publish_task.done()

    await queue.get()
    await asyncio.wait_for(publish_task, timeout=1.0)

    received_event, _ = await queue.get()
    assert received_event["data"][0]["phase"] == "goal_completion"


@pytest.mark.asyncio
async def test_event_batch_blocks_when_queue_near_capacity() -> None:
    """event_batch transport frames block when queue is full instead of dropping."""
    bus = EventBus()
    queue: asyncio.Queue[dict[str, any]] = asyncio.Queue(maxsize=10)

    await bus.subscribe("loop:batch", queue)
    for i in range(10):
        await bus.publish("loop:batch", {"type": "filler", "i": i})
    assert queue.full()

    batch_event = {
        "type": "event_batch",
        "loop_id": "loop:batch",
        "events": [
            {"type": "event", "mode": "custom", "data": {"type": "soothe.cognition.step.started"}}
        ],
    }
    publish_task = asyncio.create_task(bus.publish("loop:batch", batch_event))
    await asyncio.sleep(0.05)
    assert not publish_task.done()

    await queue.get()
    await asyncio.wait_for(publish_task, timeout=1.0)

    received_types = []
    while not queue.empty():
        received_event, _ = await queue.get()
        received_types.append(received_event.get("type"))
    assert "event_batch" in received_types


def test_drop_counter_increments_on_normal_drop() -> None:
    """Phase 0: Drop counter tracks NORMAL drops by topic."""
    from soothe_daemon.event.bus import _drop_counters, _increment_drop_counter

    # Reset state
    _increment_drop_counter("NORMAL", "loop:test")
    key = "NORMAL|loop:test"
    assert key in _drop_counters
    assert _drop_counters[key] >= 1


@pytest.mark.asyncio
async def test_topic_count():
    """Test topic_count property."""
    bus = EventBus()
    queue: asyncio.Queue[dict[str, any]] = asyncio.Queue()

    assert bus.topic_count == 0

    await bus.subscribe("loop:abc123", queue)
    assert bus.topic_count == 1

    await bus.subscribe("loop:def456", queue)
    assert bus.topic_count == 2

    await bus.unsubscribe("loop:abc123", queue)
    assert bus.topic_count == 1

    await bus.unsubscribe("loop:def456", queue)
    assert bus.topic_count == 0
