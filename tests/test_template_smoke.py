#!/usr/bin/env python3
"""Self-contained smoke & privacy regression suite for Pull-Only Local AI Memory."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
sys.path.insert(0, str(SRC_DIR))

import sync_corpus  # noqa: E402


class TestPullOnlyTemplate(unittest.TestCase):
    def test_six_class_secret_redaction(self) -> None:
        sample = "\n".join([
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEFAKEKEYBODY\n-----END RSA PRIVATE KEY-----",
            "google=AIzaSyDummyKeyValue12345678901234567890",
            "openai=sk-proj-DummySecretValue1234567890abcdef",
            "gh=ghp_DummyGitHubToken1234567890abcdefghij",
            "jwt=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.DummySignaturePart123456",
            "Authorization: Bearer super_secret_bearer_token_9999",
            "Cookie: session_id=abc123xyz987",
            "https://alice:SuperPass99@example.internal/repo",
            '{"api_key": "MyJsonSecret99", "password": "MyJsonPass88"}',
            "cli --password MyCliSecret77 --auth-token TokValue8899",
            "管理员Key：MyCnSecret66",
        ])
        redacted = sync_corpus.redact_text(sample)
        for leaked in (
            "MIIEFAKEKEYBODY",
            "AIzaSyDummyKeyValue",
            "sk-proj-DummySecretValue",
            "ghp_DummyGitHubToken",
            "DummySignaturePart123456",
            "super_secret_bearer_token_9999",
            "abc123xyz987",
            "SuperPass99",
            "MyJsonSecret99",
            "MyJsonPass88",
            "MyCliSecret77",
            "TokValue8899",
            "MyCnSecret66",
        ):
            self.assertNotIn(leaked, redacted, f"Secret leaked: {leaked}")

    def test_end_to_end_sync_build_search_and_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            projects_root = root / "projects"
            web_dir = projects_root / "web-app"
            web_dir.mkdir(parents=True)
            (web_dir / "STATE.md").write_text(
                "# Web App State\n\nCurrent database baseline uses WAL mode with `wal_checkpoint_interval=60`.\n",
                encoding="utf-8",
            )

            # Synthetic Codex JSONL sessions (normal + private-vault + isolated client-sandbox)
            codex_dir = root / "codex_sessions"
            codex_dir.mkdir()

            def _write_codex(name: str, sid: str, cwd: str, user_msg: str, asst_msg: str) -> None:
                rows = [
                    {"type": "session_meta", "timestamp": "2026-10-01T10:00:00Z", "payload": {"id": sid, "cwd": cwd}},
                    {
                        "type": "response_item",
                        "timestamp": "2026-10-01T10:01:00Z",
                        "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": user_msg}]},
                    },
                    {
                        "type": "response_item",
                        "timestamp": "2026-10-01T10:02:00Z",
                        "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": asst_msg}]},
                    },
                ]
                (codex_dir / name).write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

            _write_codex(
                "s1.jsonl",
                "sess-web-001",
                str(web_dir),
                "How do we fix ErrorCode_Z9918 during deployment?",
                "Use RetryPolicyV2 in deploy_worker.py with --password SecretInChat123 redacted.",
            )
            _write_codex(
                "s2.jsonl",
                "sess-vault-002",
                str(root / "private-vault" / "finance"),
                "Private tax record VaultMarker777",
                "Should never be exported or indexed.",
            )
            _write_codex(
                "s3.jsonl",
                "sess-iso-003",
                str(root / "client-sandbox"),
                "Isolated host maintenance SandboxToken888",
                "Restarted isolated service cleanly.",
            )

            cfg = {
                "paths": {
                    "corpus_dir": str(root / "data" / "corpus"),
                    "index_dir": str(root / "data" / "index"),
                    "cloud_export_dir": str(root / "data" / "cloud-export"),
                    "projects_root": str(projects_root),
                },
                "clients": {
                    "t3_code": {"enabled": False},
                    "antigravity": {"enabled": False},
                    "claude_code": {"enabled": False},
                    "codex": {"enabled": True, "sessions_glob": str(codex_dir / "*.jsonl")},
                },
                "privacy": {
                    "exclude_patterns": ["private-vault"],
                    "extra_doc_exclude_substrings": [".git"],
                },
                "projects": {
                    "rules": [
                        {"id": "web-app", "name": "Web App", "isolated": False, "match_tokens": ["web-app"]},
                        {"id": "client-sandbox", "name": "Client Sandbox", "isolated": True, "match_tokens": ["client-sandbox"]},
                    ]
                },
            }
            cfg_path = root / "config.json"
            cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

            # 1. Sync corpus
            r_sync = subprocess.run(
                [sys.executable, str(SRC_DIR / "sync_corpus.py"), "--config", str(cfg_path)],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("privacy_excluded=1", r_sync.stdout)
            self.assertIn("isolated=1", r_sync.stdout)

            # Verify secret redaction in written Markdown
            md_web = root / "data" / "corpus" / "codex" / "sess-web-001.md"
            self.assertTrue(md_web.exists())
            md_txt = md_web.read_text(encoding="utf-8")
            self.assertNotIn("SecretInChat123", md_txt)
            self.assertIn("[REDACTED]", md_txt)

            # 2. Build offline FTS index
            r_build = subprocess.run(
                [sys.executable, str(SRC_DIR / "history_index.py"), "build", "--config", str(cfg_path), "--backend", "none"],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("[OK] v3 index ready", r_build.stdout)

            # 3. Verify no-op incremental skip
            r_skip = subprocess.run(
                [sys.executable, str(SRC_DIR / "history_index.py"), "build", "--config", str(cfg_path), "--backend", "none"],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("[SKIP] index already up to date", r_skip.stdout)

            # 4. Verify cloud export excludes both private-vault and isolated client-sandbox
            cloud_json = json.loads((root / "data" / "cloud-export" / "personal_cards_index.json").read_text(encoding="utf-8"))
            cloud_text = json.dumps(cloud_json)
            self.assertNotIn("VaultMarker777", cloud_text)
            self.assertNotIn("SandboxToken888", cloud_text)
            self.assertIn("sess-web-001", cloud_text)

            # 5. Exact identifier search hits sess-web-001 at Top-1
            r_id = subprocess.run(
                [sys.executable, str(SRC_DIR / "history_index.py"), "search", "ErrorCode_Z9918", "--config", str(cfg_path), "--json"],
                capture_output=True,
                text=True,
                check=True,
            )
            res_id = json.loads(r_id.stdout)
            self.assertEqual(res_id["lane"], "identifier")
            self.assertEqual(res_id["results"][0]["doc_id"], "codex:sess-web-001")
            self.assertTrue(res_id["results"][0]["exact_literal"])

            # 6. False-positive guard drops non-existent `.py` file
            r_fp = subprocess.run(
                [sys.executable, str(SRC_DIR / "history_index.py"), "search", "NoSuchFakeScript999.py", "--config", str(cfg_path), "--json"],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(json.loads(r_fp.stdout)["results"], [])

            # 7. Isolated project hidden by default, returned when explicitly included
            r_iso_hide = subprocess.run(
                [sys.executable, str(SRC_DIR / "history_index.py"), "search", "SandboxToken888", "--config", str(cfg_path), "--json"],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(json.loads(r_iso_hide.stdout)["results"], [])

            r_iso_show = subprocess.run(
                [
                    sys.executable,
                    str(SRC_DIR / "history_index.py"),
                    "search",
                    "SandboxToken888",
                    "--config",
                    str(cfg_path),
                    "--include-isolated",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(json.loads(r_iso_show.stdout)["results"][0]["doc_id"], "codex:sess-iso-003")

            # 8. Current lane surfaces truth-doc STATE.md
            r_cur = subprocess.run(
                [sys.executable, str(SRC_DIR / "history_index.py"), "search", "current setup wal_checkpoint_interval", "--config", str(cfg_path), "--json"],
                capture_output=True,
                text=True,
                check=True,
            )
            res_cur = json.loads(r_cur.stdout)
            self.assertEqual(res_cur["lane"], "current")
            self.assertEqual(res_cur["results"][0]["doc_role"], "truth-doc")

            # Confirm SQLite DB is readable and intact
            db_path = root / "data" / "index" / "history_index_fts.sqlite"
            con = sqlite3.connect(str(db_path))
            cnt = con.execute("SELECT count(*) FROM docs").fetchone()[0]
            con.close()
            self.assertEqual(cnt, 3)


if __name__ == "__main__":
    unittest.main()
