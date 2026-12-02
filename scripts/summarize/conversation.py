"""Conversation iteration, prompt loading, and resumable turn summarization."""

import json
import logging
import math
import os
import re
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from precious_gems.storage import Manifest
from scripts.summarize.llama_client import LlamaClient

logger = logging.getLogger(__name__)
PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
_ASSISTANT_KEYS = ("topic", "scope", "topic_changed", "topic_change_reason", "summary")
_WORST_CASE_SUMMARY_TOKENS = 2048


def load_prompt_config(prompts_dir: Path = PROMPTS_DIR) -> tuple[str, dict[str, list[str]]]:
    """Load system prompt template and topic/scope classes from external files."""
    topics_path = prompts_dir / "topics.json"
    system_path = prompts_dir / "system.txt"

    with open(topics_path, "r", encoding="utf-8") as f:
        topics_cfg: dict[str, list[str]] = json.load(f)

    with open(system_path, "r", encoding="utf-8") as f:
        system_template = f.read()

    system_prompt = system_template.format(
        topics=", ".join(topics_cfg["topics"]),
        scopes=", ".join(topics_cfg["scopes"]),
    )
    return system_prompt, topics_cfg


def build_turn_schema(topics_cfg: dict[str, list[str]]) -> dict[str, Any]:
    """Build JSON schema for structured per-turn summary output."""
    return {
        "type": "object",
        "properties": {
            "topic": {"type": "string", "enum": topics_cfg["topics"]},
            "scope": {"type": "string", "enum": topics_cfg["scopes"]},
            "topic_changed": {"type": "boolean"},
            "topic_change_reason": {"type": "string"},
            "summary": {"type": "string"},
        },
        "required": [
            "topic",
            "scope",
            "topic_changed",
            "topic_change_reason",
            "summary",
        ],
        "additionalProperties": False,
    }


def iter_conversations(
    output_dir: Path,
    conversation_id: str | None = None,
) -> Iterator[tuple[Path, dict[str, Any]]]:
    """Yield (export_dir, conversation_data) pairs from the export directory."""
    manifest = Manifest(output_dir)
    if conversation_id is not None:
        slug = conversation_id.removeprefix("c_")
        record = manifest.conversations.get(slug)
        if record is None:
            raise KeyError(f"Conversation '{slug}' not found in {manifest.manifest_path}")
        records = [(slug, record)]
    else:
        records = [
            (cid, manifest.conversations[cid])
            for cid in manifest.order
            if cid in manifest.conversations
        ]

    for cid, record in records:
        if record.get("format", "json") != "json":
            continue
        export_dir = output_dir / record["export_filename"]
        # Yield after the file is closed: the consumer may work on this for hours.
        yield export_dir, load_conversation(export_dir, cid)


def load_conversation(export_dir: Path, cid: str) -> dict[str, Any]:
    """Load and parse conversation.json from one export directory."""
    json_path = export_dir / "conversation.json"
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            conversation: dict[str, Any] = json.load(f)
    except FileNotFoundError as err:
        raise FileNotFoundError(f"Missing conversation.json for '{cid}' at {json_path}") from err
    except json.JSONDecodeError as err:
        raise ValueError(f"Invalid JSON in {json_path} for conversation '{cid}'") from err
    return conversation


def format_turn_message(turn_index: int, turn: dict[str, Any]) -> str:
    """Format a single conversation turn as a user prompt message."""
    user_prompt = turn.get("user_prompt") or {}
    model_response = turn.get("model_response") or {}
    user_text = user_prompt.get("text") or ""
    assistant_text = model_response.get("text") or ""
    return (
        f"Turn {turn_index}:\n"
        f"[User]\n{user_text}\n\n"
        f"[Assistant]\n{assistant_text}"
    )


def turn_timestamp(turn: dict[str, Any]) -> str | None:
    """Return the time the user sent the prompt of a conversation turn, if recorded."""
    user_prompt = turn.get("user_prompt") or {}
    return user_prompt.get("timestamp")


def _apply_turn_timestamps(state: dict[str, Any], turns: list[dict[str, Any]]) -> None:
    """Copy each summarized turn's prompt time from conversation.json onto its entry.

    Entries whose turn index no longer exists in the conversation are left as they are.
    """
    for entry in state["turns"]:
        idx = entry["turn_index"]
        if idx < len(turns):
            entry["timestamp"] = turn_timestamp(turns[idx])


def _format_token_confidence(
    tok_item: dict[str, Any], top_p: float = 0.95
) -> dict[str, Any]:
    """Normalize a single token logprob entry into a readable confidence dict."""
    lp = float(tok_item.get("logprob", 0.0))
    entry: dict[str, Any] = {
        "token": tok_item.get("token", ""),
        "confidence": round(math.exp(lp), 6),
    }
    top_items = tok_item.get("top_logprobs")
    if top_items:
        candidates = sorted(
            (
                (
                    cand.get("token", ""),
                    math.exp(float(cand.get("logprob", 0.0))),
                )
                for cand in top_items
            ),
            key=lambda pair: pair[1],
            reverse=True,
        )
        filtered: list[dict[str, Any]] = []
        cum_prob = 0.0
        for tok, prob in candidates:
            filtered.append({"token": tok, "confidence": round(prob, 6)})
            cum_prob += prob
            if cum_prob >= top_p:
                break
        entry["alternatives"] = filtered
    return entry


def extract_important_confidence(
    raw_content: str,
    token_logprobs: list[dict[str, Any]],
    fields: tuple[str, ...] = ("topic", "scope", "topic_changed"),
    top_p: float = 0.95,
) -> dict[str, dict[str, Any]]:
    """Extract per-field confidence scores and token alternatives from logprobs."""
    if not token_logprobs:
        return {}

    value_spans: dict[str, tuple[int, int]] = {}
    for field in fields:
        pattern = rf'"{re.escape(field)}"\s*:\s*(?:"([^"]*)"|(true|false))'
        match = re.search(pattern, raw_content)
        if not match:
            continue
        val_group = 1 if match.group(1) is not None else 2
        val_start, val_end = match.span(val_group)
        if val_start != val_end:
            value_spans[field] = (val_start, val_end)
    if not value_spans:
        return {}

    spans: list[tuple[int, int, dict[str, Any]]] = []
    cursor = 0
    for item in token_logprobs:
        end = cursor + len(item.get("token", ""))
        spans.append((cursor, end, item))
        cursor = end

    # token_logprobs also holds the reasoning tokens that came before the answer.
    # Find the answer by its leading text only. That text is the JSON up to the last
    # wanted value, so it is plain ASCII. Later text (such as a summary with split
    # UTF-8 characters) may not match the token strings, and a failed search of the
    # whole answer used to fall back to offset 0, which read the reasoning tokens.
    prefix = raw_content[: max(end for _, end in value_spans.values())]
    full_text = "".join(item.get("token", "") for item in token_logprobs)
    content_offset = full_text.rfind(prefix)
    if content_offset < 0:
        raise ValueError(
            f"Answer text not found in token logprobs; cannot align confidence: {prefix!r}"
        )

    extracted: dict[str, dict[str, Any]] = {}
    for field, (val_start, val_end) in value_spans.items():
        adj_start = content_offset + val_start
        adj_end = content_offset + val_end
        matched_items = [
            item
            for tok_start, tok_end, item in spans
            if tok_end > adj_start and tok_start < adj_end
        ]
        if matched_items:
            total_lp = sum(float(item.get("logprob", 0.0)) for item in matched_items)
            # Tokens with a single option carry no information, so leave them out of
            # the breakdown. They still count toward the score.
            tokens = [_format_token_confidence(item, top_p=top_p) for item in matched_items]
            extracted[field] = {
                "score": round(math.exp(total_lp), 6),
                "tokens": [tok for tok in tokens if len(tok.get("alternatives", [])) > 1],
            }
    return extracted


def _format_assistant_message(data: dict[str, Any]) -> str:
    """Serialize assistant payload with canonical key order for KV cache stability."""
    payload = {k: data[k] for k in _ASSISTANT_KEYS if k in data}
    return json.dumps(payload)


def _atomic_write_text(path: Path, text: str) -> None:
    """Write text atomically via a temporary file and os.replace."""
    tmp_path = path.with_name(path.name + ".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp_path, path)


def render_summary_markdown(state: dict[str, Any]) -> str:
    """Render per-turn summaries as Markdown, one '##' section per turn."""
    lines = [f"# {state.get('title') or state['conversation_id']}", ""]
    for turn in state["turns"]:
        lines.append(f"## Turn {turn['turn_index']}")
        lines.append("")
        if turn.get("timestamp"):
            lines.append(f"- Timestamp: {turn['timestamp']}")
        lines.append(f"- Topic: `{turn['topic']}` (scope: `{turn['scope']}`)")
        if turn["topic_changed"]:
            reason = turn["topic_change_reason"]
            lines.append(f"- Topic changed: {reason}" if reason else "- Topic changed")
        lines.extend(["", turn["summary"], ""])
    return "\n".join(lines)


def _find_branched_prefix_turns(
    export_dir: Path, turns: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Return summarized turn entries from a sibling chat sharing a common prefix."""
    output_dir = export_dir.parent
    if not turns or not output_dir.is_dir():
        return []

    best_prefix: list[dict[str, Any]] = []
    best_source = ""
    for sibling in sorted(output_dir.iterdir()):
        if sibling == export_dir or not sibling.is_dir():
            continue
        sib_summary_path = sibling / "summary.json"
        sib_conv_path = sibling / "conversation.json"
        if not sib_summary_path.exists() or not sib_conv_path.exists():
            continue
        with open(sib_conv_path, "r", encoding="utf-8") as f:
            sib_turns = json.load(f).get("turns", [])
        with open(sib_summary_path, "r", encoding="utf-8") as f:
            sib_summary = json.load(f)
        sib_by_idx = {t["turn_index"]: t for t in sib_summary.get("turns", [])}

        prefix: list[dict[str, Any]] = []
        for idx, (turn, sib_turn) in enumerate(zip(turns, sib_turns)):
            if idx not in sib_by_idx:
                break
            if format_turn_message(idx, turn) != format_turn_message(idx, sib_turn):
                break
            prefix.append(sib_by_idx[idx])

        if len(prefix) > len(best_prefix):
            best_prefix = prefix
            best_source = sibling.name

    if best_prefix:
        logger.info(
            "Detected branched chat dir=%s; skipping %d common turns from %s",
            export_dir.name,
            len(best_prefix),
            best_source,
        )
    return best_prefix


def _save_state(export_dir: Path, state: dict[str, Any]) -> None:
    """Persist summary.json and summary.md atomically."""
    data = json.dumps(state, indent=2, ensure_ascii=False) + "\n"
    _atomic_write_text(export_dir / "summary.json", data)
    _atomic_write_text(export_dir / "summary.md", render_summary_markdown(state))


def summarize_conversation(
    export_dir: Path,
    conversation: dict[str, Any],
    client: LlamaClient,
    system_prompt: str,
    turn_schema: dict[str, Any],
    clear: bool = False,
    dry_run: bool = False,
    stop: threading.Event | None = None,
) -> dict[str, Any]:
    """Summarize a single conversation resumably, or report token usage in dry-run.

    When `stop` is set, the turn in progress finishes and is saved, then the loop ends.
    """
    if stop is None:
        stop = threading.Event()
    summary_path = export_dir / "summary.json"
    conv_id = conversation.get("conversation_id", export_dir.name)
    title = conversation.get("title", "")
    turns = conversation.get("turns", [])

    if clear and not dry_run:
        summary_path.unlink(missing_ok=True)
        (export_dir / "summary.md").unlink(missing_ok=True)

    if summary_path.exists() and not clear:
        with open(summary_path, "r", encoding="utf-8") as f:
            state: dict[str, Any] = json.load(f)
    else:
        state = {
            "conversation_id": conv_id,
            "title": title,
            "turns": [],
        }

    if not state["turns"]:
        branched_turns = _find_branched_prefix_turns(export_dir, turns)
        if branched_turns:
            state["turns"] = [dict(t) for t in branched_turns]
            if not dry_run:
                _save_state(export_dir, state)

    completed_indices = {t["turn_index"] for t in state["turns"]}
    messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]

    # Reconstruct prior chat history for continuation
    for existing in state["turns"]:
        idx = existing["turn_index"]
        if idx < len(turns):
            messages.append({"role": "user", "content": format_turn_message(idx, turns[idx])})
            messages.append({"role": "assistant", "content": _format_assistant_message(existing)})

    if dry_run:
        sys_tokens = client.tokenize(system_prompt)
        turn_tokens = 0
        pending = 0
        cumulative_turn_tokens = 0
        worst_case_clear_tokens = 0
        worst_case_remainder_tokens = 0
        for idx, turn in enumerate(turns):
            t_tokens = client.tokenize(format_turn_message(idx, turn))
            cumulative_turn_tokens += t_tokens
            turn_context = sys_tokens + cumulative_turn_tokens + (idx + 1) * _WORST_CASE_SUMMARY_TOKENS
            worst_case_clear_tokens = max(worst_case_clear_tokens, turn_context)
            if idx not in completed_indices:
                pending += 1
                turn_tokens += t_tokens
                worst_case_remainder_tokens = max(worst_case_remainder_tokens, turn_context)
        return {
            "conversation_id": conv_id,
            "pending_turns": pending,
            "system_tokens": sys_tokens,
            "turn_tokens": turn_tokens,
            "total_input_tokens": sys_tokens + turn_tokens,
            "worst_case_clear_tokens": worst_case_clear_tokens,
            "worst_case_remainder_tokens": worst_case_remainder_tokens,
        }

    # Real runs always re-stamp existing turns and re-render summary.md, even when
    # nothing is pending. This backfills timestamps into exports summarized earlier.
    _apply_turn_timestamps(state, turns)
    _save_state(export_dir, state)

    logger.info(
        "Summarizing conversation=%s total_turns=%d completed=%d",
        conv_id,
        len(turns),
        len(completed_indices),
    )

    for idx, turn in enumerate(turns):
        if idx in completed_indices:
            continue
        if stop.is_set():
            logger.info("Stop requested; leaving conv=%s before turn=%d", conv_id, idx)
            break
        t0 = time.monotonic()
        user_msg = format_turn_message(idx, turn)
        messages.append({"role": "user", "content": user_msg})
        completion = client.chat_completion(messages=messages, json_schema=turn_schema)
        messages.append(
            {"role": "assistant", "content": _format_assistant_message(completion.parsed)}
        )

        entry: dict[str, Any] = {
            "turn_index": idx,
            "timestamp": turn_timestamp(turn),
            **completion.parsed,
        }
        if completion.thinking:
            entry["thinking"] = completion.thinking
        confidence = extract_important_confidence(
            completion.raw_content, completion.token_logprobs
        )
        if confidence:
            entry["confidence"] = confidence
        state["turns"].append(entry)
        _save_state(export_dir, state)
        logger.info(
            "Saved turn=%d/%d conv=%s topic=%s scope=%s changed=%s elapsed=%.2fs",
            idx + 1,
            len(turns),
            conv_id,
            completion.parsed.get("topic"),
            completion.parsed.get("scope"),
            completion.parsed.get("topic_changed"),
            time.monotonic() - t0,
        )

    return state
