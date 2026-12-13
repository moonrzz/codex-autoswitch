"""Unit tests for codex_monitor (strictly isolated in temp directories, never touches ~/.codex)."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from codex_autoswitch.codex_monitor import (
    CodexMonitor,
    normalize_windows_path,
    parse_rollout_tail,
)


def _create_state_db(path: Path, rows: list[tuple]) -> None:
    con = sqlite3.connect(str(path))
    con.execute(
        """
        CREATE TABLE threads (
            id TEXT PRIMARY KEY,
            rollout_path TEXT NOT NULL,
            cwd TEXT NOT NULL,
            title TEXT NOT NULL,
            updated_at INTEGER NOT NULL,
            thread_source TEXT,
            archived INTEGER NOT NULL DEFAULT 0,
            model TEXT,
            creator_account_id TEXT
        )
        """
    )
    con.executemany(
        "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    con.commit()
    con.close()


def _create_history_db(path: Path, rows: list[tuple]) -> None:
    con = sqlite3.connect(str(path))
    con.execute(
        """
        CREATE TABLE thread_turns (
            thread_id TEXT NOT NULL,
            turn_id TEXT NOT NULL,
            rollout_ordinal INTEGER NOT NULL,
            status TEXT NOT NULL,
            error_json TEXT,
            started_at INTEGER,
            completed_at INTEGER,
            PRIMARY KEY (thread_id, turn_id)
        )
        """
    )
    con.executemany(
        "INSERT INTO thread_turns VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    con.commit()
    con.close()


def _create_queue_db(path: Path, rows: list[tuple]) -> None:
    con = sqlite3.connect(str(path))
    con.execute(
        """
        CREATE TABLE queued_items (
            id TEXT PRIMARY KEY NOT NULL,
            thread_id TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            queue_order INTEGER NOT NULL,
            created_at_ms INTEGER NOT NULL,
            updated_at_ms INTEGER NOT NULL
        )
        """
    )
    con.executemany(
        "INSERT INTO queued_items VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )
    con.commit()
    con.close()


def _write_jsonl(path: Path, events: list[dict], *, pad_bytes: int = 0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        if pad_bytes > 0:
            chunk = json.dumps({"type": "padding", "data": "x" * 200}) + "\n"
            written = 0
            while written < pad_bytes:
                handle.write(chunk)
                written += len(chunk)
        for ev in events:
            handle.write(json.dumps(ev, ensure_ascii=False) + "\n")


class TestNormalizeAndRolloutTail(unittest.TestCase):
    def test_normalize_windows_path(self) -> None:
        self.assertEqual(
            normalize_windows_path(r"\\?\C:\Users\Demo\.codex\rollout.jsonl"),
            r"C:\Users\Demo\.codex\rollout.jsonl",
        )
        self.assertEqual(
            normalize_windows_path(r"\\?\UNC\server\share\dir"),
            r"\\server\share\dir",
        )
        self.assertEqual(normalize_windows_path(r"E:\work\proj"), r"E:\work\proj")

    def test_rollout_tail_filters_codex_limit_id_and_handles_large_seek(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rp = Path(td) / "rollout.jsonl"
            events = [
                {
                    "timestamp": "2026-12-12T04:00:00.000Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "rate_limits": {
                            "limit_id": "codex",
                            "primary": {"used_percent": 92.5, "window_minutes": 300, "resets_at": 1797070000},
                            "secondary": {"used_percent": 20.0, "window_minutes": 10080, "resets_at": 1797600000},
                            "plan_type": "plus",
                        },
                    },
                },
                {
                    "timestamp": "2026-12-12T04:00:05.000Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "rate_limits": {
                            "limit_id": "premium",
                            "primary": None,
                            "secondary": None,
                        },
                    },
                },
                {
                    "timestamp": "2026-12-12T04:01:00.000Z",
                    "type": "event_msg",
                    "payload": {"type": "task_started", "turn_id": "turn-1"},
                },
                {
                    "timestamp": "2026-12-12T04:01:30.000Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "task_complete",
                        "turn_id": "turn-1",
                        "error": {
                            "codex_error_info": "usage_limit_exceeded",
                            "message": "You've hit your usage limit.",
                        },
                    },
                },
            ]
            # Pad with > 10KB and read with max_bytes=4096 to verify mid-file seek & partial line drop.
            _write_jsonl(rp, events, pad_bytes=12000)

            tail = parse_rollout_tail(rp, max_bytes=4096)
            self.assertTrue(tail["exists"])
            self.assertFalse(tail["is_running"])
            self.assertIsNotNone(tail["rate_limits"])
            self.assertEqual(tail["rate_limits"].limit_id, "codex")
            self.assertAlmostEqual(tail["rate_limits"].primary_used_percent, 92.5)
            self.assertAlmostEqual(tail["rate_limits"].primary_remaining_percent, 7.5)
            self.assertIsNotNone(tail["last_limit_event"])
            self.assertEqual(tail["last_limit_event"]["turn_id"], "turn-1")

    def test_running_state_respects_turn_aborted_and_stale_mtime(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rp_run = Path(td) / "running.jsonl"
            _write_jsonl(
                rp_run,
                [
                    {
                        "timestamp": "2026-12-12T04:00:00.000Z",
                        "type": "event_msg",
                        "payload": {"type": "task_started", "turn_id": "t-open"},
                    }
                ],
            )
            now_ts = rp_run.stat().st_mtime + 10.0
            self.assertTrue(parse_rollout_tail(rp_run, now=now_ts)["is_running"])
            # Stale mtime (> 600s) must not report running.
            self.assertFalse(parse_rollout_tail(rp_run, now=now_ts + 700.0)["is_running"])

            rp_abort = Path(td) / "aborted.jsonl"
            _write_jsonl(
                rp_abort,
                [
                    {
                        "timestamp": "2026-12-12T04:00:00.000Z",
                        "type": "event_msg",
                        "payload": {"type": "task_started", "turn_id": "t-ab"},
                    },
                    {
                        "timestamp": "2026-12-12T04:00:10.000Z",
                        "type": "event_msg",
                        "payload": {"type": "turn_aborted", "turn_id": "t-ab"},
                    },
                ],
            )
            self.assertFalse(parse_rollout_tail(rp_abort)["is_running"])

    def test_rollout_tail_expands_past_512kb_single_compacted_line_and_preserves_fractional_ts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rp = Path(td) / "huge_compacted.jsonl"
            events = [
                {
                    "timestamp": "2026-12-12T04:44:10.125Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "rate_limits": {
                            "limit_id": "codex",
                            "primary": {"used_percent": 100.0, "window_minutes": 300, "resets_at": 1797070000},
                            "secondary": {"used_percent": 30.0, "window_minutes": 10080, "resets_at": 1797600000},
                        },
                    },
                },
                {
                    "timestamp": "2026-12-12T04:44:14.000Z",
                    "type": "event_msg",
                    "payload": {"type": "task_started", "turn_id": "turn-big"},
                },
                {
                    "timestamp": "2026-12-12T04:44:14.466Z",
                    "type": "event_msg",
                    "payload": {
                        "type": "task_complete",
                        "turn_id": "turn-big",
                        "completed_at": 1797050654,
                        "error": {
                            "codex_error_info": "usage_limit_exceeded",
                            "message": "limit hit",
                        },
                    },
                },
                # Single >650KB line at EOF (simulates real 3MB compacted entry where 512KB seek has newline_idx == -1).
                {
                    "timestamp": "2026-12-12T04:44:15.000Z",
                    "type": "compacted",
                    "payload": {"blob": "A" * 680000},
                },
            ]
            _write_jsonl(rp, events)

            tail = parse_rollout_tail(rp, max_bytes=524288)
            self.assertIsNotNone(tail["rate_limits"])
            self.assertAlmostEqual(tail["rate_limits"].primary_used_percent, 100.0)
            self.assertIsNotNone(tail["rate_limits"].observed_at)
            self.assertIsNotNone(tail["last_limit_event"])
            self.assertEqual(tail["last_limit_event"]["turn_id"], "turn-big")
            # Fractional ISO timestamp (.466) preserved instead of truncated integer completed_at!
            self.assertAlmostEqual(
                tail["last_limit_event"]["timestamp"] - int(tail["last_limit_event"]["timestamp"]),
                0.466,
                places=3,
            )


class TestCodexMonitor(unittest.TestCase):
    def test_filters_subagents_and_archived_and_detects_limit_events(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            r_user = home / "sessions" / "user.jsonl"
            r_sub = home / "sessions" / "sub.jsonl"
            r_arch = home / "sessions" / "arch.jsonl"
            r_hist = home / "sessions" / "hist.jsonl"

            limit_ts = "2026-12-12T05:00:00.000Z"  # epoch = 1797051600
            _write_jsonl(
                r_user,
                [
                    {
                        "timestamp": "2026-12-12T04:59:50.000Z",
                        "type": "event_msg",
                        "payload": {"type": "task_started", "turn_id": "turn-u1"},
                    },
                    {
                        "timestamp": limit_ts,
                        "type": "event_msg",
                        "payload": {
                            "type": "task_complete",
                            "turn_id": "turn-u1",
                            "error": {
                                "codex_error_info": "usage_limit_exceeded",
                                "message": "limit reached",
                            },
                        },
                    },
                ],
            )
            _write_jsonl(
                r_sub,
                [
                    {
                        "timestamp": limit_ts,
                        "type": "event_msg",
                        "payload": {
                            "type": "task_complete",
                            "turn_id": "turn-s1",
                            "error": {"codex_error_info": "usage_limit_exceeded", "message": "sub"},
                        },
                    }
                ],
            )
            _write_jsonl(
                r_arch,
                [
                    {
                        "timestamp": limit_ts,
                        "type": "event_msg",
                        "payload": {
                            "type": "task_complete",
                            "turn_id": "turn-a1",
                            "error": {"codex_error_info": "usage_limit_exceeded", "message": "arch"},
                        },
                    }
                ],
            )
            # Thread whose rollout only has task_started (older mtime), while thread_history has failed usageLimitExceeded.
            _write_jsonl(r_hist, [])
            old_mtime = 1797050000.0
            os.utime(r_hist, (old_mtime, old_mtime))

            _create_state_db(
                home / "state_5.sqlite",
                [
                    ("th-user", "\\\\?\\" + str(r_user), r"\\?\E:\work\app", "Main Task", 1797051600, "user", 0, "gpt-6.3-astra", "acc1"),
                    ("th-sub", str(r_sub), r"E:\work\app", "Subagent", 1797051605, "subagent", 0, "gpt-6.3-astra", "acc1"),
                    ("th-arch", str(r_arch), r"E:\work\app", "Archived", 1797051610, "user", 1, "gpt-6.3-astra", "acc1"),
                    ("th-hist", str(r_hist), r"E:\work\app", "Hist Fallback", 1797051620, "user", 0, "gpt-6.3-astra", "acc1"),
                ],
            )
            _create_history_db(
                home / "thread_history_1.sqlite",
                [
                    # Stale historical inProgress row for th-user (older started_at) must not confuse monitor.
                    ("th-user", "turn-old-crash", 1, "inProgress", None, 1797000000, None),
                    # Secondary confirmation row for th-hist (camelCase codexErrorInfo!).
                    (
                        "th-hist",
                        "turn-h1",
                        2,
                        "failed",
                        json.dumps({"codexErrorInfo": "usageLimitExceeded", "message": "hit limit"}),
                        1797051615,
                        1797051620,
                    ),
                ],
            )

            mon = CodexMonitor(home)
            threads = mon.list_recent_user_threads(limit=10)
            self.assertEqual([t.thread_id for t in threads], ["th-hist", "th-user"])
            self.assertEqual(threads[1].cwd, r"E:\work\app")
            self.assertEqual(threads[1].rollout_path, r_user)

            events = mon.find_new_limit_events(since_epoch=1797051500.0, processed_turn_keys=set())
            self.assertEqual(len(events), 2)
            by_id = {ev.thread_id: ev for ev in events}
            self.assertEqual(by_id["th-user"].source, "rollout")
            self.assertEqual(by_id["th-user"].turn_id, "turn-u1")
            self.assertEqual(by_id["th-hist"].source, "thread_history")
            self.assertEqual(by_id["th-hist"].turn_id, "turn-h1")

            # Processed keys and since_epoch filtering work properly.
            events_dedup = mon.find_new_limit_events(
                since_epoch=1797051500.0,
                processed_turn_keys={"th-user:turn-u1", "th-hist:turn-h1"},
            )
            self.assertEqual(events_dedup, [])

            events_future = mon.find_new_limit_events(
                since_epoch=1797052000.0, processed_turn_keys=set()
            )
            self.assertEqual(events_future, [])

    def test_queue_inspection_and_turn_started_after(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            _create_queue_db(
                home / "queue_1.sqlite",
                [
                    (
                        "q1",
                        "th-1",
                        json.dumps({"input": [{"type": "text", "text": "继续"}]}),
                        1,
                        1797052000000,
                        1797052000000,
                    ),
                    (
                        "q2",
                        "th-2",
                        json.dumps({"message": "other prompt"}),
                        1,
                        1797052001000,
                        1797052001000,
                    ),
                ],
            )
            mon = CodexMonitor(home)
            self.assertEqual(mon.count_queued_items("th-1"), 1)
            self.assertEqual(mon.count_queued_items("th-missing"), 0)
            self.assertTrue(mon.has_queued_message("th-1"))
            self.assertTrue(mon.has_queued_message("th-1", "继续"))
            self.assertFalse(mon.has_queued_message("th-1", "不匹配"))
            self.assertTrue(mon.has_queued_message("th-2", "other prompt"))

            rp = home / "rollout.jsonl"
            _write_jsonl(
                rp,
                [
                    {
                        "timestamp": "2026-12-12T05:00:00.000Z",  # 1797051600
                        "type": "event_msg",
                        "payload": {"type": "task_started", "turn_id": "turn-1"},
                    },
                    {
                        "timestamp": "2026-12-12T05:05:00.000Z",  # 1797051900
                        "type": "event_msg",
                        "payload": {"type": "task_started", "turn_id": "turn-2"},
                    },
                ],
            )
            self.assertTrue(mon.has_turn_started_after(rp, "turn-1", 1797051800.0))
            self.assertFalse(mon.has_turn_started_after(rp, "turn-2", 1797051800.0))
            self.assertFalse(mon.has_turn_started_after(rp, "turn-1", 1797052000.0))

    def test_count_queued_items_returns_none_on_sqlite_busy_and_zero_when_table_absent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            qdb = home / "queue_1.sqlite"
            # Empty SQLite file without queued_items table -> 0.
            con = sqlite3.connect(str(qdb))
            con.close()
            mon = CodexMonitor(home)
            self.assertEqual(mon.count_queued_items("th-1"), 0)

            # Transient SQLITE_BUSY -> None (must NOT be misread as drained 0!).
            with mock.patch.object(
                CodexMonitor, "_connect_ro", side_effect=sqlite3.OperationalError("database is locked")
            ):
                self.assertIsNone(mon.count_queued_items("th-1"))

    def test_mid_turn_over_window_cross_checks_thread_history_in_progress(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            rp = home / "sessions" / "long_turn.jsonl"
            # Simulate a rollout whose last >512KB has only tool/padding lines (task_started fell outside max_expand_bytes).
            _write_jsonl(rp, [{"timestamp": "2026-12-12T05:00:00.000Z", "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-long"}}])
            # Add enough padding so even 16KB small tail won't see task_started if rollout_tail_bytes is small,
            # or simulate thread_history inProgress with a recent rollout file having no lifecycle events.
            rp_only_pad = home / "sessions" / "pad_only.jsonl"
            _write_jsonl(rp_only_pad, [{"timestamp": "2026-12-12T05:01:00.000Z", "type": "response_item", "payload": {"text": "working..."}}])

            _create_state_db(
                home / "state_5.sqlite",
                [
                    ("th-run", str(rp_only_pad), r"E:\work\app", "Long Running", 1797051660, "user", 0, "gpt-6.3-astra", "acc1"),
                ],
            )
            _create_history_db(
                home / "thread_history_1.sqlite",
                [
                    ("th-run", "turn-active", 5, "inProgress", None, 1797051600, None),
                ],
            )
            mon = CodexMonitor(home)
            recent_now = rp_only_pad.stat().st_mtime + 20.0
            threads_recent = mon.list_recent_user_threads(limit=5, now=recent_now)
            self.assertEqual(len(threads_recent), 1)
            self.assertTrue(threads_recent[0].is_running)
            self.assertEqual(threads_recent[0].last_started_turn_id, "turn-active")

            # If mtime is stale (> 600s), stale inProgress row must NOT mark thread as running.
            threads_stale = mon.list_recent_user_threads(limit=5, now=recent_now + 700.0)
            self.assertFalse(threads_stale[0].is_running)


if __name__ == "__main__":
    unittest.main()
