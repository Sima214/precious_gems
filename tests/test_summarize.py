"""Unit tests for scripts.summarize package."""

import io
import json
import math
import signal
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from scripts.summarize.conversation import (
    build_turn_schema,
    extract_important_confidence,
    iter_conversations,
    load_prompt_config,
    summarize_conversation,
)
from scripts.summarize.entry import graceful_sigint
from scripts.summarize.llama_client import (
    ChatCompletionResult,
    LlamaClient,
    LlamaClientError,
)


def _make_conversation(conv_id: str = "conv1", num_turns: int = 2) -> dict:
    return {
        "conversation_id": conv_id,
        "title": "Test Conversation",
        "turns": [
            {
                "user_prompt": {"text": f"Question {i}"},
                "model_response": {"text": f"Answer {i}"},
            }
            for i in range(num_turns)
        ],
    }


def test_load_prompt_config_and_schema() -> None:
    """External prompts and topics.json load and build a valid JSON schema."""
    system_prompt, topics_cfg = load_prompt_config()
    assert "software_engineering" in topics_cfg["topics"]
    assert "single_file_or_snippet" in topics_cfg["scopes"]
    assert "software_engineering" in system_prompt

    schema = build_turn_schema(topics_cfg)
    assert schema["properties"]["topic"]["enum"] == topics_cfg["topics"]
    assert schema["properties"]["scope"]["enum"] == topics_cfg["scopes"]


def test_summarize_resumable_and_chat_continuation(tmp_path: Path) -> None:
    """Resumes from partial summary.json and continues the same chat."""
    export_dir = tmp_path / "conv1"
    export_dir.mkdir()
    conv = _make_conversation(num_turns=2)

    # Pre-populate summary.json with turn 0 already completed
    existing_summary = {
        "conversation_id": "conv1",
        "title": "Test Conversation",
        "turns": [
            {
                "turn_index": 0,
                "topic": "software_engineering",
                "scope": "single_file_or_snippet",
                "topic_changed": False,
                "topic_change_reason": "",
                "summary": "Initial question.",
            }
        ],
    }
    (export_dir / "summary.json").write_text(json.dumps(existing_summary), encoding="utf-8")

    parsed_payload = {
        "topic": "debugging_and_troubleshooting",
        "scope": "module_or_component",
        "topic_changed": True,
        "topic_change_reason": "Shifted to debugging.",
        "summary": "Follow-up debugging.",
    }
    raw_content = (
        '{"topic": "debugging_and_troubleshooting", "scope": "module_or_component", '
        '"topic_changed": true, "topic_change_reason": "Shifted to debugging.", '
        '"summary": "Follow-up debugging."}'
    )
    token_logprobs = [
        {"token": '{"topic": "', "logprob": -0.01},
        {
            "token": "debugging_and_troubleshooting",
            "logprob": -0.12,
            "top_logprobs": [
                {"token": "debugging_and_troubleshooting", "logprob": -0.12},
                {"token": "software_engineering", "logprob": -2.3},
            ],
        },
        {"token": '", "scope": "', "logprob": -0.01},
        {"token": "module_or_component", "logprob": -0.05},
        {"token": '", "topic_changed": ', "logprob": -0.01},
        {
            "token": "true",
            "logprob": -0.5,
            "top_logprobs": [
                {"token": "true", "logprob": -0.5},
                {"token": "false", "logprob": -1.0},
            ],
        },
        {
            "token": ', "topic_change_reason": "Shifted to debugging.", "summary": "Follow-up debugging."}',
            "logprob": -0.01,
        },
    ]

    client = MagicMock(spec=LlamaClient)
    client.chat_completion.return_value = ChatCompletionResult(
        parsed=parsed_payload,
        raw_content=raw_content,
        token_logprobs=token_logprobs,
    )

    system_prompt, topics_cfg = load_prompt_config()
    schema = build_turn_schema(topics_cfg)

    state = summarize_conversation(
        export_dir=export_dir,
        conversation=conv,
        client=client,
        system_prompt=system_prompt,
        turn_schema=schema,
    )

    # Only turn 1 should have been sent to chat_completion
    assert client.chat_completion.call_count == 1
    sent_messages = client.chat_completion.call_args.kwargs["messages"]
    # system + turn 0 user + turn 0 assistant + turn 1 user + turn 1 assistant = 5 messages
    assert len(sent_messages) == 5
    assert sent_messages[0]["role"] == "system"
    assert sent_messages[1]["role"] == "user"
    assert sent_messages[2]["role"] == "assistant"
    assert sent_messages[3]["role"] == "user"
    assert "Turn 1:" in sent_messages[3]["content"]

    assert len(state["turns"]) == 2
    assert state["turns"][1]["turn_index"] == 1
    assert state["turns"][1]["topic_changed"] is True

    persisted = json.loads((export_dir / "summary.json").read_text(encoding="utf-8"))
    assert len(persisted["turns"]) == 2
    confidence = persisted["turns"][1]["confidence"]
    assert set(confidence.keys()) == {"topic", "scope", "topic_changed"}
    assert 0.8 < confidence["topic"]["score"] < 0.9
    assert confidence["topic"]["tokens"][0]["token"] == "debugging_and_troubleshooting"
    assert len(confidence["topic"]["tokens"][0]["alternatives"]) == 2
    assert confidence["topic_changed"]["tokens"][0]["token"] == "true"
    # "module_or_component" had no alternatives: scored, but not listed.
    assert confidence["scope"]["tokens"] == []
    assert 0.9 < confidence["scope"]["score"] < 1.0


def test_summarize_clear_resets_existing(tmp_path: Path) -> None:
    """--clear removes existing summary.json and re-summarizes all turns."""
    export_dir = tmp_path / "conv1"
    export_dir.mkdir()
    (export_dir / "summary.json").write_text('{"turns": [{"turn_index": 0}]}', encoding="utf-8")
    conv = _make_conversation(num_turns=2)

    parsed_clear = {
        "topic": "general_chat",
        "scope": "conceptual_or_general",
        "topic_changed": False,
        "topic_change_reason": "",
        "summary": "Summary.",
    }
    client = MagicMock(spec=LlamaClient)
    client.chat_completion.return_value = ChatCompletionResult(
        parsed=parsed_clear,
        raw_content=json.dumps(parsed_clear),
        token_logprobs=[],
    )

    system_prompt, topics_cfg = load_prompt_config()
    schema = build_turn_schema(topics_cfg)

    state = summarize_conversation(
        export_dir=export_dir,
        conversation=conv,
        client=client,
        system_prompt=system_prompt,
        turn_schema=schema,
        clear=True,
    )

    assert client.chat_completion.call_count == 2
    assert len(state["turns"]) == 2


def test_summarize_dry_run_reports_tokens_without_completion(tmp_path: Path) -> None:
    """--dry-run calls /tokenize and skips /v1/chat/completions."""
    export_dir = tmp_path / "conv1"
    export_dir.mkdir()
    conv = _make_conversation(num_turns=2)

    client = MagicMock(spec=LlamaClient)
    client.tokenize.side_effect = [10, 20, 30]

    system_prompt, topics_cfg = load_prompt_config()
    schema = build_turn_schema(topics_cfg)

    report = summarize_conversation(
        export_dir=export_dir,
        conversation=conv,
        client=client,
        system_prompt=system_prompt,
        turn_schema=schema,
        dry_run=True,
    )

    assert client.chat_completion.call_count == 0
    assert report["pending_turns"] == 2
    assert report["system_tokens"] == 10
    assert report["turn_tokens"] == 50
    assert report["total_input_tokens"] == 60
    assert not (export_dir / "summary.json").exists()


def test_llama_client_health_fail_fast() -> None:
    """LlamaClient.check_health raises LlamaClientError when server is unreachable."""
    client = LlamaClient(base_url="http://127.0.0.1:59999", timeout=0.2)
    with pytest.raises(LlamaClientError):
        client.check_health()


def test_summarize_persists_each_turn_and_retains_thinking(tmp_path: Path) -> None:
    """Persists summary.json after each turn and stores thinking traces separately."""
    export_dir = tmp_path / "conv1"
    export_dir.mkdir()
    conv = _make_conversation(num_turns=2)

    parsed_0 = {
        "topic": "software_engineering",
        "scope": "single_file_or_snippet",
        "topic_changed": False,
        "topic_change_reason": "",
        "summary": "Turn 0 summary.",
    }
    client = MagicMock(spec=LlamaClient)
    client.chat_completion.side_effect = [
        ChatCompletionResult(
            parsed=parsed_0,
            raw_content=json.dumps(parsed_0),
            token_logprobs=[],
            thinking="Let me analyze turn 0 carefully.",
        ),
        LlamaClientError("simulated failure on turn 1"),
    ]

    system_prompt, topics_cfg = load_prompt_config()
    schema = build_turn_schema(topics_cfg)

    with pytest.raises(LlamaClientError):
        summarize_conversation(
            export_dir=export_dir,
            conversation=conv,
            client=client,
            system_prompt=system_prompt,
            turn_schema=schema,
        )

    persisted = json.loads((export_dir / "summary.json").read_text(encoding="utf-8"))
    assert len(persisted["turns"]) == 1
    assert persisted["turns"][0]["turn_index"] == 0
    assert persisted["turns"][0]["thinking"] == "Let me analyze turn 0 carefully."

    # summary.md already holds the completed turn, with no thinking text.
    markdown = (export_dir / "summary.md").read_text(encoding="utf-8")
    assert markdown.count("\n## ") == 1
    assert "## Turn 0" in markdown and "Turn 0 summary." in markdown
    assert "analyze turn 0" not in markdown


def test_chat_completion_decodes_stream_as_utf8() -> None:
    """Non-ASCII text in the SSE stream is not decoded as ISO-8859-1."""
    content = json.dumps(
        {"summary": "Cost is \u20ac35 \u2014 about 70\u00b0C."}, ensure_ascii=False
    )
    chunk = {"choices": [{"delta": {"content": content}}]}
    body = f"data: {json.dumps(chunk, ensure_ascii=False)}\n\ndata: [DONE]\n\n".encode("utf-8")

    response = requests.Response()
    response.status_code = 200
    response.raw = io.BytesIO(body)
    # requests assigns this when a text/* response has no charset.
    response.encoding = "ISO-8859-1"
    session = MagicMock()
    session.post.return_value = response

    client = LlamaClient(session=session, top_logprobs=0)
    result = client.chat_completion(messages=[], json_schema={})

    assert result.parsed["summary"] == "Cost is \u20ac35 \u2014 about 70\u00b0C."


def _tok(text: str, logprob: float = -0.1, alts: list[tuple[str, float]] | None = None) -> dict:
    item: dict = {"token": text, "logprob": logprob}
    if alts:
        item["top_logprobs"] = [{"token": t, "logprob": lp} for t, lp in alts]
    return item


def test_confidence_ignores_reasoning_tokens_when_summary_has_split_utf8() -> None:
    """Reasoning tokens before the answer never leak into the field breakdown."""
    raw_content = (
        '{"topic": "general_chat", "scope": "conceptual_or_general", "topic_changed": false, '
        '"topic_change_reason": "", "summary": "Costs \u20ac35."}'
    )
    token_logprobs = [
        _tok(" responding"),
        _tok(" to"),
        _tok(" the"),
        _tok(' {"topic": "', -0.01),
        _tok("general_chat", -0.2, [("general_chat", -0.2), ("other", -1.8)]),
        _tok('", "scope": "', -0.01),
        _tok("conceptual_or_general", -0.3, [("conceptual_or_general", -0.3), ("x", -1.5)]),
        _tok('", "topic_changed": ', -0.01),
        _tok("false", -0.4, [("false", -0.4), ("true", -1.1)]),
        _tok(', "topic_change_reason": "", "summary": "Costs ', -0.01),
        _tok("\ufffd"),  # half of a split UTF-8 character: does not match raw_content
        _tok('35."}', -0.01),
    ]
    # Put the real answer after the reasoning, as the server streams it.
    result = extract_important_confidence(raw_content, token_logprobs)

    assert [t["token"] for t in result["topic"]["tokens"]] == ["general_chat"]
    assert [t["token"] for t in result["scope"]["tokens"]] == ["conceptual_or_general"]
    assert [t["token"] for t in result["topic_changed"]["tokens"]] == ["false"]
    assert result["topic"]["score"] == round(math.exp(-0.2), 6)


def test_confidence_raises_when_answer_is_missing_from_logprobs() -> None:
    """Misaligned logprobs fail loudly instead of returning the wrong tokens."""
    raw_content = '{"topic": "general_chat", "scope": "x", "topic_changed": true}'
    with pytest.raises(ValueError):
        extract_important_confidence(raw_content, [_tok(" some"), _tok(" reasoning")])


def test_stop_request_finishes_current_turn_then_halts(tmp_path: Path) -> None:
    """A stop set during a turn lets that turn be saved and skips the remaining ones."""
    export_dir = tmp_path / "conv1"
    export_dir.mkdir()
    conv = _make_conversation(num_turns=3)
    stop = threading.Event()
    parsed = {
        "topic": "general_chat",
        "scope": "conceptual_or_general",
        "topic_changed": False,
        "topic_change_reason": "",
        "summary": "Summary.",
    }

    def complete(**kwargs: object) -> ChatCompletionResult:
        stop.set()  # Ctrl+C arrives while this turn is running
        return ChatCompletionResult(
            parsed=parsed, raw_content=json.dumps(parsed), token_logprobs=[]
        )

    client = MagicMock(spec=LlamaClient)
    client.chat_completion.side_effect = complete
    system_prompt, topics_cfg = load_prompt_config()

    state = summarize_conversation(
        export_dir=export_dir,
        conversation=conv,
        client=client,
        system_prompt=system_prompt,
        turn_schema=build_turn_schema(topics_cfg),
        stop=stop,
    )

    assert client.chat_completion.call_count == 1
    assert len(state["turns"]) == 1
    persisted = json.loads((export_dir / "summary.json").read_text(encoding="utf-8"))
    assert [t["turn_index"] for t in persisted["turns"]] == [0]


def test_sigint_is_graceful_once_and_forced_twice() -> None:
    """First SIGINT sets the stop flag; the second raises KeyboardInterrupt."""
    stop = threading.Event()
    original = signal.getsignal(signal.SIGINT)
    with graceful_sigint(stop):
        signal.raise_signal(signal.SIGINT)
        assert stop.is_set()
        with pytest.raises(KeyboardInterrupt):
            signal.raise_signal(signal.SIGINT)
    assert signal.getsignal(signal.SIGINT) is original


def test_summary_markdown_has_one_section_per_turn_and_no_overall_summary(tmp_path: Path) -> None:
    """summary.md grows by one '##' section per turn and is removed by --clear."""
    export_dir = tmp_path / "conv1"
    export_dir.mkdir()
    conv = _make_conversation(num_turns=2)
    parsed = [
        {
            "topic": "general_chat",
            "scope": "conceptual_or_general",
            "topic_changed": False,
            "topic_change_reason": "",
            "summary": "First \u20ac summary.",
        },
        {
            "topic": "software_engineering",
            "scope": "module_or_component",
            "topic_changed": True,
            "topic_change_reason": "Moved to code.",
            "summary": "Second summary.",
        },
    ]
    client = MagicMock(spec=LlamaClient)
    client.chat_completion.side_effect = [
        ChatCompletionResult(parsed=p, raw_content=json.dumps(p), token_logprobs=[]) for p in parsed
    ]
    system_prompt, topics_cfg = load_prompt_config()
    schema = build_turn_schema(topics_cfg)

    summarize_conversation(export_dir, conv, client, system_prompt, schema)

    markdown = (export_dir / "summary.md").read_text(encoding="utf-8")
    assert [l for l in markdown.splitlines() if l.startswith("#")] == [
        "# Test Conversation",
        "## Turn 0",
        "## Turn 1",
    ]
    assert "First \u20ac summary." in markdown
    assert "- Topic changed: Moved to code." in markdown
    assert markdown.count("Topic changed") == 1  # turn 0 did not change topic
    assert not (export_dir / "summary.md.tmp").exists()

    # A rerun with nothing pending still produces summary.md for older exports.
    (export_dir / "summary.md").unlink()
    summarize_conversation(export_dir, conv, client, system_prompt, schema)
    assert (export_dir / "summary.md").exists()
    assert client.chat_completion.call_count == 2

    client.chat_completion.side_effect = [
        ChatCompletionResult(parsed=parsed[0], raw_content="{}", token_logprobs=[])
    ] * 2
    summarize_conversation(export_dir, conv, client, system_prompt, schema, clear=True)
    assert client.chat_completion.call_count == 4


def test_summary_turns_get_timestamps_backfilled_but_not_in_dry_run(tmp_path: Path) -> None:
    """Old summary.json entries gain prompt times on a real run; dry runs write nothing."""
    export_dir = tmp_path / "conv1"
    export_dir.mkdir()
    conv = _make_conversation(num_turns=2)
    conv["turns"][0]["user_prompt"]["timestamp"] = "2026-01-02T03:04:05+00:00"
    old_state = {
        "conversation_id": "conv1",
        "title": "Test Conversation",
        "turns": [
            {
                "turn_index": 0,
                "topic": "general_chat",
                "scope": "conceptual_or_general",
                "topic_changed": False,
                "topic_change_reason": "",
                "summary": "Old summary.",
            }
        ],
    }
    (export_dir / "summary.json").write_text(json.dumps(old_state), encoding="utf-8")
    system_prompt, topics_cfg = load_prompt_config()
    schema = build_turn_schema(topics_cfg)

    client = MagicMock(spec=LlamaClient)
    client.tokenize.return_value = 1
    summarize_conversation(export_dir, conv, client, system_prompt, schema, dry_run=True)
    assert not (export_dir / "summary.md").exists()
    assert (
        "timestamp" not in json.loads((export_dir / "summary.json").read_text("utf-8"))["turns"][0]
    )

    parsed = {
        "topic": "general_chat",
        "scope": "conceptual_or_general",
        "topic_changed": False,
        "topic_change_reason": "",
        "summary": "New summary.",
    }
    client.chat_completion.side_effect = [
        ChatCompletionResult(parsed=parsed, raw_content=json.dumps(parsed), token_logprobs=[])
    ]
    summarize_conversation(export_dir, conv, client, system_prompt, schema)

    state = json.loads((export_dir / "summary.json").read_text(encoding="utf-8"))
    assert state["turns"][0]["timestamp"] == "2026-01-02T03:04:05+00:00"
    assert state["turns"][1]["timestamp"] is None
    markdown = (export_dir / "summary.md").read_text(encoding="utf-8")
    assert markdown.count("- Timestamp: ") == 1
    assert "- Timestamp: 2026-01-02T03:04:05+00:00" in markdown
    assert client.chat_completion.call_count == 1


def test_iter_conversations_closes_file_before_yielding(tmp_path: Path) -> None:
    """conversation.json is closed while the consumer works on the yielded conversation."""
    (tmp_path / "conv1").mkdir()
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "version": 1,
                "conversations": {"c1": {"format": "json", "export_filename": "conv1"}},
                "order": ["c1"],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "conv1" / "conversation.json").write_text('{"turns": []}', encoding="utf-8")

    opened = []
    real_open = open

    def tracking_open(*args: object, **kwargs: object):
        handle = real_open(*args, **kwargs)
        opened.append(handle)
        return handle

    with patch("scripts.summarize.conversation.open", tracking_open, create=True):
        conversations = iter_conversations(tmp_path)  # keep it suspended, like the real loop
        export_dir, conversation = next(conversations)

    assert export_dir == tmp_path / "conv1" and conversation == {"turns": []}
    assert opened and all(handle.closed for handle in opened)
    conversations.close()


def test_chat_completion_closes_response_on_http_error() -> None:
    """The streaming response is released even when the server answers with an error."""
    response = requests.Response()
    response.status_code = 500
    response.raw = io.BytesIO(b"boom")
    session = MagicMock()
    session.post.return_value = response

    with pytest.raises(LlamaClientError):
        LlamaClient(session=session).chat_completion(messages=[], json_schema={})

    assert response.raw.closed


def test_health_check_uses_short_timeout() -> None:
    """A hung server fails health checks quickly instead of waiting for the long timeout."""
    session = MagicMock()
    session.get.return_value.json.return_value = {"status": "ok"}

    LlamaClient(timeout=600.0, session=session).check_health()

    assert session.get.call_args.kwargs["timeout"] == 30.0
