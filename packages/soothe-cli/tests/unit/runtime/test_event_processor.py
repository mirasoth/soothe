"""Unit tests for RFC-0019 unified event processing.

Tests EventProcessor with mock renderers to verify:
- Event routing to correct callbacks
- State management (deduplication, streaming)
- Plan event handling
- Error propagation
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from unittest.mock import MagicMock

from soothe_client.core.events import PLAN_CREATED

from soothe_cli.runtime import EventProcessor, ProcessorState


@dataclass
class MockRenderer:
    """Mock renderer for testing that records all callback invocations."""

    calls: list[tuple[str, tuple, dict]] = field(default_factory=list)

    def on_assistant_text(
        self,
        text: str,
        *,
        is_main: bool,
        is_streaming: bool,
        task_scope: tuple[str, str] | None = None,
    ) -> None:
        self.calls.append(
            (
                "on_assistant_text",
                (text,),
                {
                    "is_main": is_main,
                    "is_streaming": is_streaming,
                    "task_scope": task_scope,
                },
            )
        )

    def on_tool_call(
        self,
        name: str,
        args: dict[str, Any],
        tool_call_id: str,
        *,
        is_main: bool,
        task_scope: tuple[str, str] | None = None,
    ) -> None:
        self.calls.append(
            (
                "on_tool_call",
                (name, args, tool_call_id),
                {"is_main": is_main, "task_scope": task_scope},
            )
        )

    def on_tool_result(
        self,
        name: str,
        result: str,
        tool_call_id: str,
        *,
        is_error: bool,
        is_main: bool,
        task_scope: tuple[str, str] | None = None,
    ) -> None:
        self.calls.append(
            (
                "on_tool_result",
                (name, result, tool_call_id),
                {"is_error": is_error, "is_main": is_main, "task_scope": task_scope},
            )
        )

    def on_status_change(self, state: str) -> None:
        self.calls.append(("on_status_change", (state,), {}))

    def on_error(self, error: str, *, context: str | None = None) -> None:
        self.calls.append(("on_error", (error,), {"context": context}))

    def on_progress_event(
        self,
        event_type: str,
        data: dict[str, Any],
        *,
        namespace: tuple[str, ...],
        task_scope: tuple[str, str] | None = None,
    ) -> None:
        self.calls.append(
            (
                "on_progress_event",
                (event_type, data),
                {"namespace": namespace, "task_scope": task_scope},
            )
        )

    def on_plan_created(self, plan: Any) -> None:
        self.calls.append(("on_plan_created", (plan,), {}))

    def on_turn_end(self) -> None:
        self.calls.append(("on_turn_end", (), {}))


def _stream_messages_event(
    message: dict[str, Any],
    *,
    namespace: list[str] | None = None,
) -> dict[str, Any]:
    """Build a daemon ``stream_event`` payload (``mode="messages"``)."""
    return {
        "type": "event",
        "mode": "messages",
        "namespace": namespace or [],
        "data": [message, {}],
    }


class TestProcessorState:
    """Tests for ProcessorState dataclass."""

    def test_initial_state(self):
        """Test initial state values."""
        state = ProcessorState()
        assert state.seen_message_ids == set()
        assert state.pending_tool_calls == {}
        assert state.current_plan is None
        assert state.loop_id == ""

    def test_reset_turn(self):
        """Test reset_turn clears turn-specific state."""
        state = ProcessorState()
        state.pending_tool_calls["tc1"] = {"name": "test", "args_str": "{}", "emitted": False}
        state.seen_message_ids.add("msg1")

        state.reset_turn()

        assert state.pending_tool_calls == {}
        # seen_message_ids preserved
        assert "msg1" in state.seen_message_ids

    def test_clear_session(self):
        """Test clear_session resets all session state."""
        state = ProcessorState()
        state.pending_tool_calls["tc1"] = {"name": "test"}
        state.seen_message_ids.add("msg1")
        state.current_plan = MagicMock()

        state.clear_session()

        assert state.pending_tool_calls == {}
        assert state.seen_message_ids == set()
        assert state.current_plan is None


class TestEventProcessorStatusHandling:
    """Tests for status event handling."""

    def test_status_event_calls_on_status_change(self):
        """Test status events route to on_status_change."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer)

        processor.process_event({"type": "status", "state": "running", "loop_id": "t1"})

        assert ("on_status_change", ("running",), {}) in renderer.calls

    def test_status_idle_calls_on_turn_end(self):
        """Test idle status calls on_turn_end."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer)

        processor.process_event({"type": "status", "state": "idle", "loop_id": "t1"})

        assert ("on_turn_end", (), {}) in renderer.calls

    def test_status_updates_loop_id(self):
        """Test status event updates processor loop_id."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer)

        processor.process_event({"type": "status", "state": "running", "loop_id": "new-thread"})

        assert processor.loop_id == "new-thread"

    def test_status_ignores_thread_id_without_loop_id(self):
        """Status frames must use loop_id; checkpoint thread_id alone does not change UI scope."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer)

        processor.process_event({"type": "status", "state": "running", "loop_id": "L1"})
        processor.process_event({"type": "status", "state": "idle", "thread_id": "checkpoint-99"})

        assert processor.loop_id == "L1"

    def test_thread_change_clears_session(self):
        """Test changing loop clears session state."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer)

        # Setup initial loop
        processor.process_event({"type": "status", "state": "running", "loop_id": "t1"})
        processor._state.seen_message_ids.add("msg1")

        # Change loop
        processor.process_event({"type": "status", "state": "running", "loop_id": "t2"})

        assert processor._state.seen_message_ids == set()


class TestEventProcessorErrorHandling:
    """Tests for error event handling."""

    def test_error_event_calls_on_error(self):
        """Test error events route to on_error."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer)

        processor.process_event(
            {"type": "error", "message": "Something went wrong", "code": "TEST_ERROR"}
        )

        assert ("on_error", ("Something went wrong",), {"context": "TEST_ERROR"}) in renderer.calls


class TestEventProcessorPlanHandling:
    """Tests for plan event handling."""

    def test_plan_created_event(self):
        """Test plan created event updates state and calls renderer."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer)

        plan_data = {
            "type": PLAN_CREATED,
            "goal": "Test goal",
            "steps": [
                {"id": "1", "description": "Step 1"},
                {"id": "2", "description": "Step 2"},
            ],
        }

        processor.process_event(
            {
                "type": "event",
                "mode": "custom",
                "namespace": [],
                "data": plan_data,
            }
        )

        assert processor.current_plan is not None
        assert processor.current_plan.goal == "Test goal"
        assert len(processor.current_plan.steps) == 2
        # on_plan_created should be called
        plan_calls = [c for c in renderer.calls if c[0] == "on_plan_created"]
        assert len(plan_calls) == 1


class TestEventProcessorOutputEventRouting:
    """Tests for output-event routing behavior."""

    def test_strange_loop_completed_routes_to_progress_event(self) -> None:
        """Agent-loop completion must flow through progress-event routing."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer)

        completion_event = {
            "type": "event",
            "mode": "custom",
            "namespace": [],
            "data": {
                "type": "soothe.cognition.strange_loop.completed",
                "thread_id": "t",
                "status": "done",
                "goal_progress": 1.0,
            },
        }

        processor.process_event(completion_event)

        progress_calls = [c for c in renderer.calls if c[0] == "on_progress_event"]
        assistant_calls = [c for c in renderer.calls if c[0] == "on_assistant_text"]
        assert len(progress_calls) == 1
        assert progress_calls[0][1][0] == "soothe.cognition.strange_loop.completed"
        assert assistant_calls == []

    def test_chitchat_phase_messages_routes_to_assistant_text(self) -> None:
        """Chitchat piggyback text uses ``messages`` + ``phase``."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer)

        processor.process_event(
            _stream_messages_event(
                {
                    "type": "ai",
                    "content": "Hello from chitchat",
                    "phase": "chitchat",
                    "thread_id": "tid",
                },
            )
        )

        assistant_calls = [c for c in renderer.calls if c[0] == "on_assistant_text"]
        progress_calls = [c for c in renderer.calls if c[0] == "on_progress_event"]
        assert len(assistant_calls) == 1
        assert assistant_calls[0][1][0] == "Hello from chitchat"
        assert progress_calls == []

    def test_batch_mode_emits_goal_completion_final_message(self) -> None:
        """Batch mode should render final goal completion from ``LoopAIMessage``-shaped dict."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer)

        processor.process_event(
            _stream_messages_event(
                {
                    "type": "ai",
                    "content": "Batch goal completion content",
                    "phase": "goal_completion",
                    "thread_id": "tid",
                },
            )
        )

        assistant_calls = [c for c in renderer.calls if c[0] == "on_assistant_text"]
        progress_calls = [c for c in renderer.calls if c[0] == "on_progress_event"]
        assert len(assistant_calls) == 1
        assert assistant_calls[0][1][0] == "Batch goal completion content"
        assert progress_calls == []

    def test_batch_mode_suppresses_goal_completion_chunks(self) -> None:
        """Batch mode should ignore goal-completion stream chunks."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer)

        processor.process_event(
            _stream_messages_event(
                {
                    "type": "AIMessageChunk",
                    "content": "stream chunk",
                    "phase": "goal_completion",
                    "thread_id": "tid",
                },
            )
        )

        assistant_calls = [c for c in renderer.calls if c[0] == "on_assistant_text"]
        assert assistant_calls == []

    def test_streaming_mode_accepts_goal_completion_chunk(self) -> None:
        """Goal-completion chunks route to assistant text in streaming mode."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer, streaming_mode="streaming")

        processor.process_event(
            _stream_messages_event(
                {
                    "type": "AIMessageChunk",
                    "content": "goal completion chunk",
                    "phase": "goal_completion",
                    "thread_id": "tid",
                },
            )
        )
        assistant_calls = [c for c in renderer.calls if c[0] == "on_assistant_text"]
        assert len(assistant_calls) == 1
        assert assistant_calls[0][1][0] == "goal completion chunk"

    def test_streaming_mode_completed_event_stays_progress_only(self) -> None:
        """Completed event remains progress-only in streaming mode."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer)

        completion_event = {
            "type": "event",
            "mode": "custom",
            "namespace": [],
            "data": {
                "type": "soothe.cognition.strange_loop.completed",
                "status": "done",
                "goal_progress": 1.0,
            },
        }

        processor.process_event(completion_event)

        progress_calls = [c for c in renderer.calls if c[0] == "on_progress_event"]
        assert len(progress_calls) == 1
        assistant_calls = [c for c in renderer.calls if c[0] == "on_assistant_text"]
        assert assistant_calls == []

    def test_streaming_goal_completion_preserves_markdown_chunk_boundaries(self) -> None:
        """Streaming markdown chunks should preserve whitespace/newlines exactly."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer, streaming_mode="streaming")

        chunk_1 = "# README Files Count Report\n\n## 1. Executive Summary\n\nThis report "
        chunk_2 = "documents the comprehensive count.\n\n## 2. Methodology\n"
        tid = {"thread_id": "tid", "phase": "goal_completion"}

        processor.process_event(
            _stream_messages_event(
                {"type": "AIMessageChunk", "content": chunk_1, **tid},
            )
        )
        processor.process_event(
            _stream_messages_event(
                {"type": "AIMessageChunk", "content": chunk_2, **tid},
            )
        )
        # Final non-chunk should not replay duplicated full text after chunks.
        processor.process_event(
            _stream_messages_event(
                {"type": "ai", "content": chunk_1 + chunk_2, **tid},
            )
        )

        assistant_calls = [c for c in renderer.calls if c[0] == "on_assistant_text"]
        assert len(assistant_calls) == 2
        assert assistant_calls[0][1][0] == chunk_1
        assert assistant_calls[1][1][0] == chunk_2
        assert assistant_calls[0][2]["is_streaming"] is True
        assert assistant_calls[1][2]["is_streaming"] is True

        progress_calls = [c for c in renderer.calls if c[0] == "on_progress_event"]
        assert progress_calls == []

    def test_streaming_goal_completion_preserves_boundaries_when_is_chunk_false(self) -> None:
        """Non-chunk ``ai`` payloads still stream as incremental text for goal completion."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer, streaming_mode="streaming")

        tid = {"thread_id": "tid", "phase": "goal_completion"}
        processor.process_event(
            _stream_messages_event(
                {"type": "ai", "content": "# Report\n\n", **tid},
            )
        )
        processor.process_event(
            _stream_messages_event(
                {"type": "ai", "content": "## Executive Summary\n\n", **tid},
            )
        )

        assistant_calls = [c for c in renderer.calls if c[0] == "on_assistant_text"]
        assert len(assistant_calls) == 2
        assert assistant_calls[0][1][0] == "# Report\n\n"
        assert assistant_calls[1][1][0] == "## Executive Summary\n\n"
        assert assistant_calls[0][2]["is_streaming"] is False
        assert assistant_calls[1][2]["is_streaming"] is False

    def test_streaming_goal_completion_keeps_raw_cross_chunk_heading_boundaries(self) -> None:
        """Streaming should preserve raw heading chunk boundaries without repair."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer, streaming_mode="streaming")

        tid = {"thread_id": "tid", "phase": "goal_completion"}
        for content in (
            "# README Coverage Analysis Report",
            "## Summary",
            "###1. Documentation Distribution",
        ):
            processor.process_event(
                _stream_messages_event(
                    {"type": "AIMessageChunk", "content": content, **tid},
                )
            )

        assistant_calls = [c for c in renderer.calls if c[0] == "on_assistant_text"]
        assert len(assistant_calls) == 3
        assert assistant_calls[0][1][0] == "# README Coverage Analysis Report"
        assert assistant_calls[1][1][0] == "## Summary"
        assert assistant_calls[2][1][0] == "###1. Documentation Distribution"
        assert assistant_calls[0][2]["is_streaming"] is True
        assert assistant_calls[1][2]["is_streaming"] is True
        assert assistant_calls[2][2]["is_streaming"] is True

    def test_streaming_goal_completion_keeps_raw_heading_and_bold_boundaries(self) -> None:
        """Streaming should preserve raw chunk boundaries for heading/body and bold/body."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer, streaming_mode="streaming")

        tid = {"thread_id": "tid", "phase": "goal_completion"}
        chunks = [
            "## Executive Summary",
            "Analysis of README coverage across packages.",
            "Total Packages Analyzed:**3**",
            "Packages with README: 3",
        ]
        for chunk in chunks:
            processor.process_event(
                _stream_messages_event(
                    {"type": "AIMessageChunk", "content": chunk, **tid},
                )
            )

        assistant_calls = [c for c in renderer.calls if c[0] == "on_assistant_text"]
        assert len(assistant_calls) == 4
        assert assistant_calls[0][1][0] == "## Executive Summary"
        assert assistant_calls[1][1][0] == "Analysis of README coverage across packages."
        assert assistant_calls[2][1][0] == "Total Packages Analyzed:**3**"
        assert assistant_calls[3][1][0] == "Packages with README: 3"


class TestEventProcessorMessageDeduplication:
    """Tests for message deduplication."""

    def test_duplicate_message_ignored(self):
        """Test same message ID is not processed twice."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer)

        msg_event = {
            "type": "event",
            "mode": "messages",
            "namespace": [],
            "data": [
                {
                    "type": "AIMessage",
                    "id": "msg-123",
                    "content": "Hello world",
                },
                {},
            ],
        }

        processor.process_event(msg_event)
        initial_calls = len(renderer.calls)

        processor.process_event(msg_event)
        assert len(renderer.calls) == initial_calls  # No new calls


class TestEventProcessorToolAndAssistantFiltering:
    """Tool routing and DisplayPolicy text shaping (fixed client UX;)."""

    def test_duplicate_tool_call_id_emits_once(self) -> None:
        """The same tool_call_id must not invoke on_tool_call twice."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer)

        tool_call = {
            "type": "AIMessage",
            "id": "msg-dup-tc",
            "content_blocks": [
                {
                    "type": "tool_call",
                    "name": "read_file",
                    "id": "tc-dup",
                    "args": {"path": "a.txt"},
                }
            ],
            "tool_calls": [
                {
                    "name": "read_file",
                    "id": "tc-dup",
                    "args": {"path": "a.txt"},
                }
            ],
        }
        processor.process_event(_stream_messages_event(tool_call))

        tool_calls = [c for c in renderer.calls if c[0] == "on_tool_call"]
        assert len(tool_calls) == 1
        assert tool_calls[0][1][2] == "tc-dup"

    def test_headless_records_task_spawn_without_on_tool_call(self) -> None:
        """Headless mode still enqueues task spawns but skips renderer tool UI."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer, headless_output=True)

        processor.process_event(
            _stream_messages_event(
                {
                    "type": "AIMessage",
                    "id": "msg-headless-task",
                    "tool_calls": [
                        {
                            "name": "task",
                            "id": "tc-task-1",
                            "args": {"subagent_type": "deep_research", "description": "scan"},
                        }
                    ],
                }
            )
        )

        assert [c for c in renderer.calls if c[0] == "on_tool_call"] == []
        assert len(processor.state.task_spawn_queue) == 1
        assert processor.state.emitted_tool_call_ids == {"tc-task-1"}

    def test_headless_tool_message_dict_leaves_result_state_untouched(self) -> None:
        """Headless dict ToolMessages must not consume dedup ids or pending tool calls."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer, headless_output=True)
        pending = {
            "name": "read_file",
            "args_str": '{"path": "a.txt"}',
            "emitted": False,
            "is_main": True,
        }
        processor.state.pending_tool_calls["tc-headless-dict"] = pending
        pending_before = dict(pending)

        processor.process_event(
            _stream_messages_event(
                {
                    "type": "ToolMessage",
                    "name": "read_file",
                    "content": "file contents",
                    "tool_call_id": "tc-headless-dict",
                }
            )
        )

        assert processor.state.emitted_tool_result_ids == set()
        assert processor.state.emitted_tool_call_ids == set()
        assert processor.state.pending_tool_calls == {"tc-headless-dict": pending_before}
        assert renderer.calls == []

    def test_tool_result_surfaces_to_renderer(self) -> None:
        """Tool results route to on_tool_result when not headless."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer)

        tool_event = {
            "type": "event",
            "mode": "messages",
            "namespace": [],
            "data": [
                {
                    "type": "ToolMessage",
                    "name": "read_file",
                    "content": "file contents",
                    "tool_call_id": "tc-normal",
                },
                {},
            ],
        }

        processor.process_event(tool_event)

        tool_result_calls = [c for c in renderer.calls if c[0] == "on_tool_result"]
        assert len(tool_result_calls) == 1
        assert tool_result_calls[0][1][0] == "read_file"

    def test_tool_message_dict_status_error_sets_is_error(self) -> None:
        """Explicit ToolMessage status=error must set is_error even when content is benign."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer)

        tool_event = {
            "type": "event",
            "mode": "messages",
            "namespace": [],
            "data": [
                {
                    "type": "ToolMessage",
                    "name": "read_file",
                    "content": "ok",
                    "tool_call_id": "tc-err-status",
                    "status": "error",
                },
                {},
            ],
        }

        processor.process_event(tool_event)

        tool_result_calls = [c for c in renderer.calls if c[0] == "on_tool_result"]
        assert len(tool_result_calls) == 1
        assert tool_result_calls[0][2]["is_error"] is True

    def test_assistant_text_preserves_trailing_decorative_filler(self) -> None:
        renderer = MockRenderer()
        processor = EventProcessor(renderer)

        msg_event = {
            "type": "event",
            "mode": "messages",
            "namespace": [],
            "data": [
                {
                    "type": "AIMessage",
                    "id": "msg-filler",
                    "content": "The capital of France is Paris. Let me know if you'd like more.",
                },
                {},
            ],
        }

        processor.process_event(msg_event)

        assistant_calls = [c for c in renderer.calls if c[0] == "on_assistant_text"]
        assert assistant_calls
        assert assistant_calls[0][1][0] == (
            "The capital of France is Paris. Let me know if you'd like more."
        )

    def test_normal_preserves_decorative_filler_and_identity(self) -> None:
        renderer = MockRenderer()
        processor = EventProcessor(renderer)

        msg_event = {
            "type": "event",
            "mode": "messages",
            "namespace": [],
            "data": [
                {
                    "type": "AIMessage",
                    "id": "msg-brand",
                    "content": (
                        "Bonjour! The capital of France is Paris. "
                        "I'm Soothe, created by Dr. Xiaming Chen, "
                        "and I'm happy to help you with any questions you have!"
                    ),
                },
                {},
            ],
        }

        processor.process_event(msg_event)

        assistant_calls = [c for c in renderer.calls if c[0] == "on_assistant_text"]
        assert assistant_calls
        assert "The capital of France is Paris" in assistant_calls[0][1][0]
        assert "I'm Soothe" in assistant_calls[0][1][0]
        assert "I'm happy to help you with any questions you have!" in assistant_calls[0][1][0]

    def test_normal_preserves_light_embellishment_in_answer(self) -> None:
        renderer = MockRenderer()
        processor = EventProcessor(renderer)

        msg_event = {
            "type": "event",
            "mode": "messages",
            "namespace": [],
            "data": [
                {
                    "type": "AIMessage",
                    "id": "msg-normal-embellished",
                    "content": "The capital of France is Paris, a beautiful and historic city! 🇫🇷",
                },
                {},
            ],
        }

        processor.process_event(msg_event)

        assistant_calls = [c for c in renderer.calls if c[0] == "on_assistant_text"]
        assert assistant_calls
        assert (
            assistant_calls[0][1][0]
            == "The capital of France is Paris, a beautiful and historic city! 🇫🇷"
        )

    def test_normal_filters_protocol_but_shows_plan_update(self) -> None:
        renderer = MockRenderer()
        processor = EventProcessor(renderer)

        processor.process_event(
            {
                "type": "event",
                "mode": "custom",
                "namespace": [],
                "data": {
                    "type": "soothe.protocol.context.projected",
                    "entries": 3,
                },
            }
        )
        processor.process_event(
            {
                "type": "event",
                "mode": "custom",
                "namespace": [],
                "data": {
                    "type": PLAN_CREATED,
                    "goal": "Analyze codebase structure",
                    "steps": [{"id": "1", "description": "Inspect files"}],
                },
            }
        )

        progress_calls = [c for c in renderer.calls if c[0] == "on_progress_event"]
        assert progress_calls == []
        plan_calls = [c for c in renderer.calls if c[0] == "on_plan_created"]
        assert len(plan_calls) == 1


class TestEventProcessorHeadlessSubgraph:
    """Headless CLI must still surface RFC-614 loop-tagged answers from Task/subagent graphs."""

    def test_headless_emits_goal_completion_from_namespaced_stream(self) -> None:
        renderer = MockRenderer()
        processor = EventProcessor(renderer, headless_output=True)

        processor.process_event(
            {
                "type": "event",
                "mode": "messages",
                "namespace": ["functions.task:0"],
                "data": [
                    {
                        "type": "ai",
                        "id": "sub-final",
                        "content": "Found 3 README files.",
                        "phase": "goal_completion",
                    },
                    {},
                ],
            }
        )

        assistant_calls = [c for c in renderer.calls if c[0] == "on_assistant_text"]
        assert len(assistant_calls) == 1
        assert assistant_calls[0][1][0] == "Found 3 README files."
        assert assistant_calls[0][2]["is_main"] is True

    def test_headless_drops_unphased_subgraph_text(self) -> None:
        renderer = MockRenderer()
        processor = EventProcessor(renderer, headless_output=True)

        processor.process_event(
            {
                "type": "event",
                "mode": "messages",
                "namespace": ["functions.task:0"],
                "data": [
                    {
                        "type": "ai",
                        "id": "sub-chatter",
                        "content": "Internal reasoning...",
                    },
                    {},
                ],
            }
        )

        assistant_calls = [c for c in renderer.calls if c[0] == "on_assistant_text"]
        assert assistant_calls == []

    def test_headless_suppresses_unphased_main_graph_execute_wave(self) -> None:
        """Execute-wave main graph text has no loop phase; stdout stays for synthesis only."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer, headless_output=True)

        processor.process_event(
            {
                "type": "event",
                "mode": "messages",
                "namespace": [],
                "data": [
                    {
                        "type": "ai",
                        "id": "main-chatter",
                        "content": "Let me search for README files using glob.",
                    },
                    {},
                ],
            }
        )

        assistant_calls = [c for c in renderer.calls if c[0] == "on_assistant_text"]
        assert assistant_calls == []

    def test_headless_emits_phased_chitchat_main_graph(self) -> None:
        """Direct replies tag ``phase=chitchat`` (runner); headless still shows them."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer, headless_output=True)

        processor.process_event(
            {
                "type": "event",
                "mode": "messages",
                "namespace": [],
                "data": [
                    {
                        "type": "ai",
                        "id": "main-answer",
                        "content": "Hello — how can I help?",
                        "phase": "chitchat",
                    },
                    {},
                ],
            }
        )

        assistant_calls = [c for c in renderer.calls if c[0] == "on_assistant_text"]
        assert len(assistant_calls) == 1
        assert "Hello" in assistant_calls[0][1][0]

    def test_headless_suppresses_phased_plan_direct_main_graph(self) -> None:
        """Simple-bypass ``plan_direct`` lines are reasoning — headless suppresses them."""
        renderer = MockRenderer()
        processor = EventProcessor(renderer, headless_output=True)

        processor.process_event(
            {
                "type": "event",
                "mode": "messages",
                "namespace": [],
                "data": [
                    {
                        "type": "ai",
                        "id": "plan-direct",
                        "content": "I will complete this goal directly: count readmes",
                        "phase": "plan_direct",
                    },
                    {},
                ],
            }
        )

        assistant_calls = [c for c in renderer.calls if c[0] == "on_assistant_text"]
        assert len(assistant_calls) == 0
