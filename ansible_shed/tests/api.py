#!/usr/bin/env python3

import asyncio
import os
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, Mock, patch

from aioprometheus.collectors import Registry

from ansible_shed.shed import Shed


class APITests(unittest.TestCase):
    def setUp(self) -> None:
        self.original_path = os.environ.get("PATH", "")
        self.original_virtual_env = os.environ.get("VIRTUAL_ENV")
        self.test_dir = tempfile.TemporaryDirectory()
        self.test_path = Path(self.test_dir.name)
        self.repo_path = self.test_path / "repo"
        self.bin_path = self.test_path / "bin"
        self.bin_path.mkdir(parents=True)
        self.repo_path.mkdir(parents=True)
        (self.repo_path / "site.yaml").write_text("---")
        (self.bin_path / "activate").write_text("# venv activate script\n")
        (self.bin_path / "ansible-playbook").write_text("#!/bin/sh\nexit 0\n")
        (self.bin_path / "ansible-playbook").chmod(0o755)
        self.config_file = self.test_path / "test_config.ini"
        self.config_file.write_text(f"""[ansible_shed]
interval=60
port=12345
log_dir={self.test_path / "logs"}
repo_path={self.repo_path}
repo_url=git@github.com:test/test.git
repo_key={self.test_path / "key"}
ansible_playbook_binary={self.bin_path / "ansible-playbook"}
ansible_hosts_inventory=hosts
ansible_playbook_init=site.yaml
api_token=test-token
""")

    def tearDown(self) -> None:
        os.environ["PATH"] = self.original_path
        if self.original_virtual_env is None:
            os.environ.pop("VIRTUAL_ENV", None)
        else:
            os.environ["VIRTUAL_ENV"] = self.original_virtual_env
        self.test_dir.cleanup()

    @patch("pathlib.Path.mkdir")
    def test_api_token_validation(self, mock_mkdir: Mock) -> None:
        shed = Shed(self.config_file)
        self.assertTrue(shed._has_valid_api_token({"X-API-Token": "test-token"}))
        self.assertFalse(shed._has_valid_api_token({"X-API-Token": "wrong"}))

    @patch("pathlib.Path.mkdir")
    def test_parse_timestamp(self, mock_mkdir: Mock) -> None:
        shed = Shed(self.config_file)
        self.assertEqual(shed._parse_timestamp_to_epoch("12345"), 12345)
        self.assertEqual(
            shed._parse_timestamp_to_epoch("2026-03-11T01:45:55Z"), 1773193555
        )
        self.assertIsNone(shed._parse_timestamp_to_epoch("bad"))

    @patch("pathlib.Path.mkdir")
    @patch("ansible_shed.shed.asyncio.create_subprocess_exec")
    @patch("ansible_shed.shed.shutil.which")
    def test_healthcheck(
        self, mock_which: Mock, mock_subprocess: AsyncMock, mock_mkdir: Mock
    ) -> None:
        mock_which.return_value = "/usr/bin/tool"
        process = AsyncMock()
        process.wait.return_value = 0
        process.returncode = 0
        mock_subprocess.return_value = process
        shed = Shed(self.config_file)
        health = asyncio.run(shed._healthcheck())
        self.assertEqual(health["ok"], True)
        self.assertEqual(mock_subprocess.call_count, 2)

    @patch("pathlib.Path.mkdir")
    @patch("ansible_shed.shed.asyncio.create_subprocess_exec")
    @patch("ansible_shed.shed.shutil.which")
    def test_healthcheck_timeout(
        self, mock_which: Mock, mock_subprocess: AsyncMock, mock_mkdir: Mock
    ) -> None:
        mock_which.return_value = "/usr/bin/tool"
        process_1 = AsyncMock()
        process_1.wait.side_effect = [asyncio.TimeoutError, 0]
        process_1.kill = Mock()
        process_2 = AsyncMock()
        process_2.wait.side_effect = [asyncio.TimeoutError, 0]
        process_2.kill = Mock()
        mock_subprocess.side_effect = [process_1, process_2]
        shed = Shed(self.config_file)
        health = asyncio.run(shed._healthcheck())
        self.assertEqual(health["ok"], False)
        checks = cast(Mapping[str, object], health["checks"])
        ansible_check = cast(Mapping[str, object], checks["ansible-playbook"])
        self.assertEqual(ansible_check["reason"], "timeout")
        process_1.kill.assert_called_once()
        process_2.kill.assert_called_once()

    @patch("pathlib.Path.mkdir")
    def test_metrics_url_for_log_ipv6(self, mock_mkdir: Mock) -> None:
        shed = Shed(self.config_file)
        self.assertEqual(shed._metrics_url_for_log("::"), "http://[::]:12345/metrics")
        self.assertEqual(shed._metrics_url_for_log(""), "http://0.0.0.0:12345/metrics")

    @patch("pathlib.Path.mkdir")
    def test_add_ansible_binary_path_to_path(self, mock_mkdir: Mock) -> None:
        os.environ["PATH"] = "/usr/bin"
        shed = Shed(self.config_file)
        self.assertIn(str(self.bin_path), os.environ["PATH"].split(os.pathsep))
        self.assertEqual(os.environ.get("VIRTUAL_ENV"), str(self.test_path))
        shed.reload_config_vars()
        self.assertEqual(
            os.environ["PATH"].split(os.pathsep).count(str(self.bin_path)), 1
        )

    @patch("pathlib.Path.mkdir")
    def test_wait_for_force_run(self, mock_mkdir: Mock) -> None:
        shed = Shed(self.config_file)

        async def run_test() -> bool:
            async def set_event() -> None:
                await asyncio.sleep(0.01)
                shed.force_run_requested.set()

            set_task = asyncio.create_task(set_event())
            triggered = await shed._wait_for_force_run(1)
            await set_task
            return triggered

        self.assertTrue(asyncio.run(run_test()))
        self.assertFalse(shed.force_run_requested.is_set())

    def test_metrics_before_and_after_first_run(self) -> None:
        shed = Shed(self.config_file)
        shed.prom_registry = Registry()
        request = Mock()
        request.headers.getall.return_value = []

        async def run_test() -> None:
            updater = asyncio.create_task(shed._update_prom_stats())
            try:
                await asyncio.sleep(0)
                initial = (await shed._handle_metrics(request)).text
                assert initial is not None
                self.assertIn("ansible_last_run_returncode -1\n", initial)
                self.assertIn("ansible_last_run_time 0\n", initial)
                self.assertIn("ansible_stats_last_updated 0\n", initial)

                shed.prom_stats["ansible_last_run_time"] = 12
                with patch("ansible_shed.shed.time", return_value=12345):
                    shed.parse_ansible_stats("", 0)
                await asyncio.sleep(0)
                updated = (await shed._handle_metrics(request)).text
                assert updated is not None
                self.assertIn("ansible_last_run_returncode 0\n", updated)
                self.assertIn("ansible_last_run_time 12\n", updated)
                self.assertIn("ansible_stats_last_updated 12345\n", updated)
            finally:
                updater.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await updater

        asyncio.run(run_test())
