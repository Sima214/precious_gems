"""CLI entry point for resumable conversation summarization."""

import argparse
import contextlib
import logging
import signal
import threading
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from scripts.summarize.conversation import (
    build_turn_schema,
    iter_conversations,
    load_conversation,
    load_prompt_config,
    summarize_conversation,
)
from scripts.summarize.llama_client import LlamaClient

logger = logging.getLogger(__name__)
EXIT_INTERRUPTED = 130


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments for the summarization script."""
    parser = argparse.ArgumentParser(
        description="Resumable per-turn summarization and topic tracking via llama-server."
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("./output"),
        help="Directory containing manifest.json and exported conversations (default: ./output).",
    )
    parser.add_argument(
        "--conversation-id",
        type=str,
        default=None,
        help="Optional conversation ID (slug) to process instead of all conversations.",
    )
    parser.add_argument(
        "--llama-url",
        type=str,
        default="http://127.0.0.1:9783",
        help="Base URL of externally managed llama-server (default: http://127.0.0.1:9783).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=600.0,
        help="HTTP request timeout in seconds (default: 600).",
    )
    parser.add_argument(
        "-t",
        "--thinking-effort",
        type=str,
        default=None,
        choices=("none", "minimal", "low", "medium", "high"),
        help="Reasoning/thinking effort passed to llama-server (default: unset).",
    )
    parser.add_argument(
        "--clear",
        action="store_true",
        help="Clear existing summary.json files and re-summarize from scratch.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report input token usage via /tokenize without running completions.",
    )
    parser.add_argument(
        "--log-level",
        type=str,
        default="INFO",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Logging verbosity level (default: INFO).",
    )
    return parser.parse_args(argv)


@contextlib.contextmanager
def graceful_sigint(stop: threading.Event) -> Iterator[None]:
    """First Ctrl+C sets `stop` so the current turn can finish; the second one quits now."""

    def handler(signum: int, frame: object) -> None:
        if stop.is_set():
            raise KeyboardInterrupt
        stop.set()
        logger.warning("Ctrl+C: finishing the current turn, then stopping. Press again to quit.")

    previous = signal.signal(signal.SIGINT, handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the summarization script."""
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    stop = threading.Event()
    try:
        with graceful_sigint(stop):
            stopped_early = _run(args, stop)
    except KeyboardInterrupt:
        logger.error("Forced quit. The turn in progress was not saved; rerun to resume.")
        return EXIT_INTERRUPTED
    return EXIT_INTERRUPTED if stopped_early else 0


def _count_tokens_pass(
    args: argparse.Namespace,
    client: LlamaClient,
    system_prompt: str,
    turn_schema: dict[str, Any],
    stop: threading.Event,
) -> tuple[list[tuple[int, str, Path]], int, int]:
    """Pass 1: count tokens for every conversation in manifest order. Writes nothing.

    Return (worst_case_clear_tokens, conversation_id, export_dir) for each conversation,
    plus the largest worst-case clear and remainder values. Conversation bodies are not
    kept, so only the sort key and the location are returned. The loop stops early
    when `stop` is set.
    """
    ranked: list[tuple[int, str, Path]] = []
    total_worst_clear = 0
    total_worst_remainder = 0
    for export_dir, conversation in iter_conversations(
        args.output_dir, conversation_id=args.conversation_id
    ):
        if stop.is_set():
            break
        result = summarize_conversation(
            export_dir=export_dir,
            conversation=conversation,
            client=client,
            system_prompt=system_prompt,
            turn_schema=turn_schema,
            clear=args.clear,
            dry_run=True,
            stop=stop,
        )
        ranked.append((result["worst_case_clear_tokens"], result["conversation_id"], export_dir))
        total_worst_clear = max(total_worst_clear, result["worst_case_clear_tokens"])
        total_worst_remainder = max(total_worst_remainder, result["worst_case_remainder_tokens"])
        if args.dry_run:
            print(
                f"{result['conversation_id']}: pending_turns={result['pending_turns']} "
                f"input_tokens={result['total_input_tokens']}"
            )
    return ranked, total_worst_clear, total_worst_remainder


def _run(args: argparse.Namespace, stop: threading.Event) -> bool:
    """Run pass 1 (token stats) and, unless dry-run, pass 2 (summaries, largest first).

    Return True if stopped before finishing.
    """
    system_prompt, topics_cfg = load_prompt_config()
    turn_schema = build_turn_schema(topics_cfg)

    client = LlamaClient(
        base_url=args.llama_url,
        timeout=args.timeout,
        thinking_effort=args.thinking_effort,
    )
    client.check_health()

    ranked, total_worst_clear, total_worst_remainder = _count_tokens_pass(
        args, client, system_prompt, turn_schema, stop
    )
    if stop.is_set():
        return True

    if args.dry_run:
        print(
            f"Dry-run worst-case token usage: clear={total_worst_clear} "
            f"remainder={total_worst_remainder}"
        )
        return False

    # Pass 2: largest worst-case context first. Every conversation is re-rendered,
    # including those that are already complete.
    ranked.sort(key=lambda item: item[0], reverse=True)
    logger.info("Summarizing %d conversations, largest first", len(ranked))
    for _worst_clear, cid, export_dir in ranked:
        if stop.is_set():
            return True
        conversation = load_conversation(export_dir, cid)
        result = summarize_conversation(
            export_dir=export_dir,
            conversation=conversation,
            client=client,
            system_prompt=system_prompt,
            turn_schema=turn_schema,
            clear=args.clear,
            dry_run=False,
            stop=stop,
        )
        done, total = len(result["turns"]), len(conversation["turns"])
        if done < total:
            print(f"{result['conversation_id']}: stopped after {done}/{total} turns")
            return True
        print(
            f"{result['conversation_id']}: summarized {done} turns "
            f"-> {export_dir / 'summary.json'}"
        )
    return False


if __name__ == "__main__":
    raise SystemExit(main())
