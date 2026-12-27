import io
import json
import os
import pathlib
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import agy_usage as au


def _write_transcript(data_dir: pathlib.Path, cid: str, events: list[dict]) -> pathlib.Path:
    tp = data_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    tp.parent.mkdir(parents=True, exist_ok=True)
    tp.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    return tp


class TestAgyUsageP0Fixes(unittest.TestCase):
    def test_retried_step_index_counted(self) -> None:
        """AGY-01: retried/rewound LLM calls sharing step_index must both be counted."""
        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td)
            _write_transcript(
                d,
                "conv-retry",
                [
                    {
                        "type": "PLANNER_RESPONSE",
                        "step_index": 98,
                        "model": "gemini-4-neon-high",
                        "created_at": "2026-12-25T10:00:00Z",
                        "input_tokens": 1000,
                        "cache_read_tokens": 500,
                        "output_tokens": 200,
                    },
                    {
                        "type": "PLANNER_RESPONSE",
                        "step_index": 98,
                        "model": "gemini-4-neon-high",
                        "created_at": "2026-12-25T10:01:21Z",
                        "input_tokens": 1200,
                        "cache_read_tokens": 600,
                        "output_tokens": 300,
                    },
                ],
            )
            rep = au.scan_usage(
                [d],
                au.parse_iso_utc("2026-12-25T00:00:00Z"),
                au.parse_iso_utc("2026-12-26T00:00:00Z"),
                au.DEFAULT_WEIGHTS,
            )
            self.assertEqual(rep["totals"]["steps"], 2)
            self.assertEqual(rep["totals"]["input_tokens"], 2200)
            self.assertEqual(rep["totals"]["cache_read_tokens"], 1100)
            self.assertEqual(rep["totals"]["output_tokens"], 500)

    def test_duplicate_data_dir_and_mirrored_event_deduped(self) -> None:
        """AGY-01: mirrored identical events across two data_dirs or symlinked dirs stay deduped."""
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            d1 = td_p / "dir1"
            d2 = td_p / "dir2"
            link_d1 = td_p / "dir1_link"
            event = {
                "type": "PLANNER_RESPONSE",
                "step_index": 7,
                "model": "gemini-4-neon-high",
                "created_at": "2026-12-25T10:00:00Z",
                "input_tokens": 1000,
                "cache_read_tokens": 500,
                "output_tokens": 200,
            }
            _write_transcript(d1, "conv-mirror", [event])
            _write_transcript(d2, "conv-mirror", [event])
            os.symlink(d1, link_d1)

            rep = au.scan_usage(
                [d1, link_d1, d2],
                au.parse_iso_utc("2026-12-25T00:00:00Z"),
                au.parse_iso_utc("2026-12-26T00:00:00Z"),
                au.DEFAULT_WEIGHTS,
            )
            self.assertEqual(rep["totals"]["steps"], 1)
            self.assertEqual(rep["totals"]["input_tokens"], 1000)

    def test_import_inline_export_payload_and_invalid_overlong(self) -> None:
        """AGY-02: inline >255B JSON must not raise ENAMETOOLONG; NUL/overlong invalid exits 1."""
        with tempfile.TemporaryDirectory() as td:
            state_path = pathlib.Path(td) / "agy-usage-state.json"
            with mock.patch.object(au, "STATE_PATH", state_path):
                out_buf = io.StringIO()
                with redirect_stdout(out_buf):
                    rc_exp = au.handle_export_calibration({"cycles": [], "snapshots": [], "weights": {}})
                self.assertEqual(rc_exp, 0)
                exported = out_buf.getvalue()
                self.assertGreater(len(exported), 255)

                state = {"cycles": [], "snapshots": [], "weights": {}}
                imp_buf = io.StringIO()
                with redirect_stdout(imp_buf):
                    rc_imp = au.handle_import_calibration(state, exported)
                self.assertEqual(rc_imp, 0)
                self.assertTrue(state_path.is_file())
                self.assertAlmostEqual(
                    state["weights"]["rate_per_weighted_token"],
                    au.DEFAULT_WEIGHTS["rate_per_weighted_token"],
                )

                # NUL + overlong invalid string must cleanly return 1 without raising OSError/ValueError
                err_buf = io.StringIO()
                with redirect_stderr(err_buf):
                    rc_bad = au.handle_import_calibration(state, "\x00" + "x" * 400)
                self.assertEqual(rc_bad, 1)
                self.assertIn("invalid JSON", err_buf.getvalue())

                # File-based import still works
                calib_file = pathlib.Path(td) / "calib.json"
                calib_file.write_text(exported, encoding="utf-8")
                with redirect_stdout(io.StringIO()):
                    rc_file = au.handle_import_calibration(state, str(calib_file))
                self.assertEqual(rc_file, 0)

    def test_share_redacts_paths_and_stderr(self) -> None:
        """AGY-03: --share never prints local binary path, username, email, or raw agy stderr."""
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            state_path = td_p / "state.json"
            data_dir = td_p / "data"
            _write_transcript(
                data_dir,
                "conv-priv",
                [
                    {"type": "USER_INPUT", "content": "<USER_REQUEST>TOP SECRET TITLE</USER_REQUEST>"},
                    {
                        "type": "PLANNER_RESPONSE",
                        "step_index": 1,
                        "model": "gemini-4-neon-high",
                        "created_at": "2026-12-25T12:00:00Z",
                        "input_tokens": 500,
                        "cache_read_tokens": 0,
                        "output_tokens": 100,
                    },
                ],
            )
            leaks = [
                "`/home/secretuser/.local/bin/agy usage --json` timed out after 30s",
                "`agy usage --json` exited 1: token expired for alice@corp.example via /home/secretuser/.config",
            ]
            for raw_err in leaks:
                stdout_buf = io.StringIO()
                with (
                    mock.patch.object(au, "STATE_PATH", state_path),
                    mock.patch.object(au, "fetch_agy_usage", return_value=(None, raw_err)),
                    redirect_stdout(stdout_buf),
                ):
                    rc = au.main(
                        [
                            "--share",
                            "--since",
                            "2026-12-25",
                            "--until",
                            "2026-12-26",
                            "--data-dir",
                            str(data_dir),
                        ]
                    )
                self.assertEqual(rc, 0)
                out = stdout_buf.getvalue()
                self.assertNotIn("secretuser", out)
                self.assertNotIn("alice@corp.example", out)
                self.assertNotIn("/home/", out)
                self.assertNotIn("TOP SECRET TITLE", out)
                self.assertNotIn("conv-priv", out)

    def test_share_json_allowlist_no_db_open_and_clean_date_error(self) -> None:
        """AGY-03: --share --json strips scope/descriptions and never opens SQLite; bad date exits 1."""
        with tempfile.TemporaryDirectory() as td:
            td_p = pathlib.Path(td)
            state_path = td_p / "state.json"
            data_dir = td_p / "data"
            _write_transcript(
                data_dir,
                "conv-share-json",
                [
                    {
                        "type": "PLANNER_RESPONSE",
                        "step_index": 1,
                        "model": "gemini-4-neon-high",
                        "created_at": "2026-12-25T12:00:00Z",
                        "input_tokens": 400,
                        "cache_read_tokens": 100,
                        "output_tokens": 50,
                    }
                ],
            )
            fake_db = data_dir / "conversation_summaries.db"
            fake_db.write_bytes(b"placeholder")

            fake_usage = {
                "status": "SUCCESS",
                "command": {
                    "data": {
                        "groups": [
                            {
                                "name": "Family Ultra Sensitive Group Name",
                                "buckets": [
                                    {
                                        "id": "gemini-weekly",
                                        "name": "Gemini Weekly",
                                        "window": "weekly",
                                        "remaining_fraction": 0.75,
                                        "remaining_amount": "750",
                                        "reset_time": "2026-12-31T00:00:00Z",
                                        "description": "Private upstream tier description",
                                    }
                                ],
                            }
                        ]
                    }
                },
            }

            stdout_buf = io.StringIO()
            with (
                mock.patch.object(au, "STATE_PATH", state_path),
                mock.patch.object(au, "fetch_agy_usage", return_value=(fake_usage, None)),
                mock.patch.object(
                    sqlite3, "connect", side_effect=AssertionError("sqlite3.connect must not be called in --share")
                ),
                redirect_stdout(stdout_buf),
            ):
                rc = au.main(
                    [
                        "--share",
                        "--json",
                        "--since",
                        "2026-12-25",
                        "--until",
                        "2026-12-26",
                        "--data-dir",
                        str(data_dir),
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(stdout_buf.getvalue())
            self.assertNotIn("root_conversations", payload)
            self.assertNotIn("subagent_dirs", payload)
            self.assertNotIn("conversations", payload)
            gw = payload["quota"]["gemini-weekly"]
            self.assertEqual(set(gw.keys()), {"id", "window", "remaining_fraction", "reset_time"})
            self.assertNotIn("Family Ultra", stdout_buf.getvalue())
            self.assertNotIn("Private upstream", stdout_buf.getvalue())

            # Bad --since returns 1 cleanly with no local-path traceback
            err_buf = io.StringIO()
            with (
                mock.patch.object(au, "STATE_PATH", state_path),
                redirect_stderr(err_buf),
            ):
                rc_bad_date = au.main(["--share", "--no-quota", "--since", "not-a-date", "--data-dir", str(data_dir)])
            self.assertEqual(rc_bad_date, 1)
            self.assertIn("invalid date argument", err_buf.getvalue())
            self.assertNotIn("Traceback", err_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
