#!/usr/bin/env python3

import asyncio
import ipaddress
import logging
import os
import re
import secrets
import shutil
from collections import defaultdict
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from configparser import ConfigParser
from datetime import datetime, timezone
from json import dumps, JSONDecodeError, loads
from pathlib import Path
from random import randint
from subprocess import PIPE, Popen, run, STDOUT
from time import time
from typing import TypedDict

import aiohttp
import aiohttp.web
from aioprometheus.collectors import Gauge, Registry
from aioprometheus.renderer import render
from git.repo.base import Repo

from ansible_shed.constants import (
    DEFAULT_API_PORT,
    DEFAULT_API_TOKEN_PLACEHOLDER,
    SHED_CONFIG_SECTION,
)

LOG = logging.getLogger(__name__)
HEALTHCHECK_TIMEOUT_SECONDS = 5


class HealthcheckCommandResult(TypedDict, total=False):
    ok: bool
    reason: str
    returncode: int


def _load_shed_config(config_path: Path) -> ConfigParser:
    cp = ConfigParser()
    with config_path.open("r") as cpfp:
        cp.read_file(cpfp)
    return cp


class AnsibleJob:
    """One ansible-playbook invocation inside a stage of ``ansible_stages``."""

    def __init__(self, stage: int, playbook: str, limit: str | None) -> None:
        self.stage = stage
        self.playbook = playbook
        self.limit = limit

    @property
    def name(self) -> str:
        return f"{self.playbook}@{self.limit}" if self.limit else self.playbook

    @property
    def labels(self) -> dict[str, str]:
        return {
            "stage": str(self.stage),
            "playbook": self.playbook,
            "limit": self.limit or "",
        }

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, AnsibleJob):
            return NotImplemented
        return (self.stage, self.playbook, self.limit) == (
            other.stage,
            other.playbook,
            other.limit,
        )

    def __hash__(self) -> int:
        return hash((self.stage, self.playbook, self.limit))

    def __repr__(self) -> str:
        return f"AnsibleJob({self.stage}, {self.playbook!r}, {self.limit!r})"


def parse_ansible_stages(raw: str) -> list[list[AnsibleJob]]:
    """Parse the ``ansible_stages`` config value.

    Stages are separated by ``;`` and run sequentially. Jobs within a stage
    are separated by ``,`` and run in parallel. A job is ``playbook`` or
    ``playbook@limit``; join several hosts/groups inside one job's limit with
    ansible's ``:`` pattern separator (e.g. ``main.yaml@home1:home2``), since
    ``,`` already separates jobs. Whitespace and newlines are ignored, so the
    value can be wrapped over indented continuation lines.
    """
    stages: list[list[AnsibleJob]] = []
    for stage_raw in raw.split(";"):
        jobs: list[AnsibleJob] = []
        for job_raw in stage_raw.split(","):
            job_str = job_raw.strip()
            if not job_str:
                continue
            playbook, sep, limit = job_str.partition("@")
            playbook = playbook.strip()
            limit = limit.strip()
            if not playbook:
                raise ValueError(f"ansible_stages job {job_str!r} has no playbook")
            if sep and not limit:
                raise ValueError(f"ansible_stages job {job_str!r} has an empty limit")
            jobs.append(AnsibleJob(len(stages), playbook, limit or None))
        if jobs:
            stages.append(jobs)
    return stages


class Shed:
    # PLAY RECAP row. Anchored, and "-" allowed: unanchored [a-z.0-9]* matched
    # only the "0.cooperlees.com" suffix of node-0.cooperlees.com. No "_",
    # since the host_<hostname>_<stat> keys are split on it.
    ansible_stats_line_re = re.compile(r"^([A-Za-z0-9.-]+)\s+: (ok=.*)")
    # Anything shaped like a recap row ("<host> : ok=..." / "... f$REDACTED$led=0")
    recap_row_like_re = re.compile(r"^\S+\s+: \S*ok=\d+\s.*unreachable=")
    # ansible.posix.profile_tasks TASKS RECAP body row, e.g.:
    #   "ansible_shed : Install latest ansible_shed --------- 29.80s"
    profile_task_row_re = re.compile(
        r"^(?P<name>.+?) -+\s+(?P<seconds>\d+(?:\.\d+)?)s\s*$"
    )
    profile_tasks_recap_header_re = re.compile(r"^TASKS RECAP \*+\s*$")
    profile_task_header_re = re.compile(r"^TASK \[")
    profile_warning_re = re.compile(r"^\[WARNING\]:")
    profile_deprecation_re = re.compile(r"^\[DEPRECATION WARNING\]:")

    def __init__(self, config_path: Path) -> None:
        self.config = _load_shed_config(config_path)
        self.config_path = config_path
        self._default_api_token_warning_logged = False
        self.reload_config_vars()

        self.prom_stats: dict[str, int] = defaultdict(int)
        self.prom_stats_update = asyncio.Event()
        self.force_run_requested = asyncio.Event()
        self.version_check_packages: list[dict[str, str]] = []
        self.profile_task_runtimes: list[dict[str, float | str]] = []
        self.profile_role_runtimes: dict[str, float] = {}
        # Per-job (labels, returncode, runtime_seconds) from the last staged run
        self.job_stats: list[tuple[dict[str, str], int, int]] = []
        self.paused_until_epoch: int | None = None

        # Set and create log directory
        log_dir = self.config[SHED_CONFIG_SECTION].get("log_dir")
        self.latest_log_symlink = None
        self.log_dir_path = Path(log_dir) if log_dir else None
        if self.log_dir_path:
            self.log_dir_path.mkdir(exist_ok=True, parents=True)
            self.latest_log_symlink = self.log_dir_path / "latest.log"

    def reload_config_vars(self) -> None:
        self.repo_path = Path(self.config[SHED_CONFIG_SECTION]["repo_path"])
        self.init_file = (
            Path(self.config[SHED_CONFIG_SECTION]["repo_path"])
            / self.config[SHED_CONFIG_SECTION]["ansible_playbook_init"]
        )
        self.repo_url = self.config[SHED_CONFIG_SECTION]["repo_url"]
        self.run_interval_seconds = (
            self.config[SHED_CONFIG_SECTION].getint("interval", fallback=60) * 60
        )
        self.stats_port = self.config[SHED_CONFIG_SECTION].getint(
            "port", fallback=DEFAULT_API_PORT
        )
        self.vault_pass_file = self.config[SHED_CONFIG_SECTION].get("vault_pass_file")
        self.version_check_state_enabled = self.config[SHED_CONFIG_SECTION].getboolean(
            "version_check_state_enabled", fallback=False
        )
        self.profile_tasks_top_n = self.config[SHED_CONFIG_SECTION].getint(
            "profile_tasks_top_n", fallback=20
        )
        self.ansible_stages: list[list[AnsibleJob]] = []
        stages_raw = self.config[SHED_CONFIG_SECTION].get("ansible_stages", "")
        if stages_raw.strip():
            try:
                self.ansible_stages = parse_ansible_stages(stages_raw)
            except ValueError:
                # The config is re-read every loop: a bad edit must not kill
                # the runner. Fall back to the single ansible_playbook_init run.
                LOG.exception(
                    "Invalid ansible_stages; falling back to a single "
                    "ansible_playbook_init run"
                )
        self._activate_ansible_virtualenv()
        configured_api_token = self.config[SHED_CONFIG_SECTION].get("api_token")
        if configured_api_token == DEFAULT_API_TOKEN_PLACEHOLDER:
            self.api_token = None
            if not self._default_api_token_warning_logged:
                LOG.warning(
                    "api_token is using the default placeholder value and is ignored; "
                    "set a random unique token to enable authenticated APIs"
                )
                self._default_api_token_warning_logged = True
            return
        self.api_token = configured_api_token
        self._default_api_token_warning_logged = False

    def _activate_ansible_virtualenv(self) -> None:
        ansible_playbook_binary = self.config[SHED_CONFIG_SECTION].get(
            "ansible_playbook_binary"
        )
        if not ansible_playbook_binary:
            return
        binary_dir = Path(ansible_playbook_binary).parent
        if binary_dir == Path(".") or not binary_dir.exists():
            return
        activate_script = binary_dir / "activate"
        if not activate_script.exists():
            LOG.warning(
                "ansible_playbook_binary should point to a Python virtualenv binary "
                f"(missing activate script: {activate_script})"
            )
            return
        virtual_env = str(binary_dir.parent)
        os.environ["VIRTUAL_ENV"] = virtual_env
        current_path = os.environ.get("PATH", "")
        path_entries = current_path.split(os.pathsep) if current_path else []
        binary_dir_str = str(binary_dir)
        if binary_dir_str not in path_entries:
            os.environ["PATH"] = (
                f"{binary_dir_str}{os.pathsep}{current_path}"
                if current_path
                else binary_dir_str
            )
        LOG.info(f"Activated ansible virtualenv from: {activate_script}")

    def _has_valid_api_token(self, headers: Mapping[str, str]) -> bool:
        if not self.api_token:
            return False
        request_token = headers.get("X-API-Token")
        if request_token is None:
            return False
        return secrets.compare_digest(request_token, self.api_token)

    @staticmethod
    def _parse_timestamp_to_epoch(timestamp_raw: str) -> int | None:
        timestamp_str = timestamp_raw.strip()
        if not timestamp_str:
            return None
        if timestamp_str.isdigit():
            return int(timestamp_str)
        try:
            return int(
                datetime.fromisoformat(timestamp_str.replace("Z", "+00:00")).timestamp()
            )
        except ValueError:
            return None

    def _is_paused(self) -> bool:
        if self.paused_until_epoch is None:
            return False
        return int(time()) < self.paused_until_epoch

    def _metrics_url_for_log(self, bind_addr: str) -> str:
        host = bind_addr or "0.0.0.0"
        try:
            ip = ipaddress.ip_address(host)
            if ip.version == 6:
                host = f"[{host}]"
        except ValueError:
            pass
        return f"http://{host}:{self.stats_port}/metrics"

    async def _healthcheck_command(
        self, binary_name: str
    ) -> tuple[str, HealthcheckCommandResult]:
        binary_path = shutil.which(binary_name)
        if not binary_path:
            return (binary_name, {"ok": False, "reason": "not found"})
        try:
            process = await asyncio.create_subprocess_exec(
                binary_path,
                "--help",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError as err:
            return (binary_name, {"ok": False, "reason": str(err)})
        try:
            await asyncio.wait_for(
                process.wait(),
                timeout=HEALTHCHECK_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            process.kill()
            try:
                await process.wait()
            except ProcessLookupError:
                pass
            return (binary_name, {"ok": False, "reason": "timeout"})
        returncode = process.returncode if process.returncode is not None else -1
        return (
            binary_name,
            {"ok": returncode == 0, "returncode": returncode},
        )

    async def _healthcheck(self) -> dict[str, object]:
        checks = {
            binary_name: check
            for binary_name, check in await asyncio.gather(
                self._healthcheck_command("ansible-playbook"),
                self._healthcheck_command("git"),
            )
        }
        return {"ok": all(c["ok"] for c in checks.values()), "checks": checks}

    async def _wait_for_force_run(self, timeout_seconds: int) -> bool:
        if timeout_seconds <= 0:
            if not self.force_run_requested.is_set():
                return False
            self.force_run_requested.clear()
            return True
        try:
            await asyncio.wait_for(self.force_run_requested.wait(), timeout_seconds)
        except asyncio.TimeoutError:
            return False
        self.force_run_requested.clear()
        return True

    async def _handle_metrics(
        self, request: aiohttp.web.Request
    ) -> aiohttp.web.Response:
        content, http_headers = render(
            self.prom_registry, request.headers.getall("Accept", [])
        )
        return aiohttp.web.Response(body=content, headers=http_headers)

    async def _handle_pause(self, request: aiohttp.web.Request) -> aiohttp.web.Response:
        if not self._has_valid_api_token(request.headers):
            return aiohttp.web.json_response({"error": "unauthorized"}, status=401)
        try:
            body = await request.json()
        except (JSONDecodeError, aiohttp.ContentTypeError):
            body = {}

        timestamp_raw = body.get("timestamp") if isinstance(body, dict) else None
        if timestamp_raw is None:
            timestamp_raw = request.query.get("timestamp")
        if timestamp_raw is None:
            return aiohttp.web.json_response(
                {"error": "missing timestamp in JSON body or query"},
                status=400,
            )

        pause_until_epoch = self._parse_timestamp_to_epoch(str(timestamp_raw))
        if pause_until_epoch is None:
            return aiohttp.web.json_response(
                {
                    "error": "invalid timestamp format, use UNIX epoch seconds or ISO8601"
                },
                status=400,
            )
        self.paused_until_epoch = pause_until_epoch
        LOG.info(
            "Pause requested via API until "
            f"{datetime.fromtimestamp(pause_until_epoch, tz=timezone.utc).isoformat()}"
        )
        return aiohttp.web.json_response(
            {"paused_until_epoch": pause_until_epoch, "paused": self._is_paused()}
        )

    async def _handle_force_run(
        self, request: aiohttp.web.Request
    ) -> aiohttp.web.Response:
        if not self._has_valid_api_token(request.headers):
            return aiohttp.web.json_response({"error": "unauthorized"}, status=401)
        self.force_run_requested.set()
        LOG.info("Force run requested via API")
        return aiohttp.web.json_response({"status": "scheduled"})

    async def _handle_healthz(
        self, request: aiohttp.web.Request
    ) -> aiohttp.web.Response:
        if not self._has_valid_api_token(request.headers):
            return aiohttp.web.json_response({"error": "unauthorized"}, status=401)
        health = await self._healthcheck()
        status = 200 if bool(health.get("ok")) else 503
        return aiohttp.web.json_response(health, status=status)

    def _rebase_or_clone_repo(self) -> None:
        git_ssh_cmd = f"ssh -i {self.config[SHED_CONFIG_SECTION].get('repo_key')}"
        if self.init_file.exists():
            LOG.info(f"Rebasing {self.repo_path} from {self.repo_url}")
            # Repo must be closed (context manager) or it leaks a persistent
            # `git cat-file --batch-check` helper subprocess per call. A
            # fresh Repo(...) is created every run_interval_seconds here, so
            # an unclosed one accumulates one leaked process per cycle
            # forever - eventually enough of them pile up (holding the repo
            # open) that a later fetch/checkout hangs indefinitely, wedging
            # this whole coroutine with no exception and no crash.
            with Repo(self.repo_path) as repo:
                with repo.git.custom_environment(GIT_SSH_COMMAND=git_ssh_cmd):
                    repo.remotes.origin.fetch()
                    repo.remotes.origin.refs.main.checkout()
            self._setup_vault_pass()
            return

        # if we are at the point where init doesn't exist, git failed in the first pass
        # clear house and start again. Never hurts to start clean.
        if self.repo_path.exists():
            LOG.info("Repo is corrupted, re-cloning")
            # must use shutil because rmdir requires empty directory which is not guaranteed
            shutil.rmtree(self.repo_path)

        self.repo_path.mkdir(parents=True)
        LOG.info(f"Cloning {self.repo_url} to {self.repo_path}")

        with Repo.clone_from(
            self.repo_url,
            self.repo_path,
            env={"GIT_SSH_COMMAND": git_ssh_cmd},
            branch="main",
        ):
            pass

        self._setup_vault_pass()

    def _setup_vault_pass(self) -> None:
        """Copy vault password file to .vault_pass in repo if configured"""
        vault_pass_dest = self.repo_path / ".vault_pass"

        if not self.vault_pass_file:
            LOG.info("No vault_pass_file configured in config")
            return

        vault_pass_source = Path(self.vault_pass_file)
        if not vault_pass_source.exists():
            LOG.warning(
                f"Configured vault_pass_file '{self.vault_pass_file}' does not exist"
            )
            return

        LOG.info(
            f"Copying vault password file from {vault_pass_source} to {vault_pass_dest}"
        )
        shutil.copy(vault_pass_source, vault_pass_dest)
        # Set restrictive permissions (owner read/write only) for security
        vault_pass_dest.chmod(0o600)

    def _create_logfile(self) -> Path | None:
        """Create a timestamped logfile"""
        if not self.log_dir_path:
            return None

        now = datetime.now().strftime("%Y%m%d%H%M%S")
        return self.log_dir_path / f"ansible_shed_run_{now}.log"

    def _update_latest_log_symlink(self, latest_log: Path) -> None:
        if not self.latest_log_symlink:
            LOG.debug("No latest log symlink set. Returning ...")
            return

        try:
            if self.latest_log_symlink.exists():
                self.latest_log_symlink.unlink()
            self.latest_log_symlink.symlink_to(latest_log)
        except OSError:
            LOG.exception("Problem creating latest log symlink")

    def _run_ansible(self) -> tuple[int, str]:
        """Run ansible-playbook and parse out statistics for prometheus"""
        if self.ansible_stages:
            return self._run_ansible_stages(self.ansible_stages)

        run_log_path = self._create_logfile()
        if run_log_path:
            self._update_latest_log_symlink(run_log_path)
        cmd = self._build_ansible_cmd(
            self.config[SHED_CONFIG_SECTION]["ansible_playbook_init"],
            self.config[SHED_CONFIG_SECTION].get("ansible_limit"),
        )
        ansible_start_time = time()
        return_code, ansible_output = self._run_ansible_cmd(cmd, run_log_path)
        runtime = int(time() - ansible_start_time)
        self.prom_stats["ansible_last_run_time"] = runtime
        self.job_stats = []
        LOG.info(f"Finished running ansible in {runtime}s")
        return (return_code, ansible_output)

    def _job_log_path(self, run_stamp: str, job: AnsibleJob) -> Path | None:
        if not self.log_dir_path:
            return None
        safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", job.name)
        return (
            self.log_dir_path
            / f"ansible_shed_run_{run_stamp}_s{job.stage}_{safe_name}.log"
        )

    def _run_ansible_job(self, job: AnsibleJob, run_stamp: str) -> tuple[int, str, int]:
        """Run one staged job; returns (returncode, output, runtime_seconds)."""
        cmd = self._build_ansible_cmd(job.playbook, job.limit)
        start = time()
        returncode, output = self._run_ansible_cmd(
            cmd, self._job_log_path(run_stamp, job)
        )
        runtime = int(time() - start)
        LOG.info(
            f"Job {job.name} (stage {job.stage}) finished rc={returncode} in {runtime}s"
        )
        return returncode, output, runtime

    def _run_ansible_stages(self, stages: list[list[AnsibleJob]]) -> tuple[int, str]:
        """Run each stage in order, the jobs inside a stage in parallel.

        Later stages still run when a job fails - the same as one big
        ansible-playbook run, where a failed host does not stop the others.
        The returned output is every job's output concatenated (so the
        existing parsers see all recaps), and the returncode is the first
        non-zero one in stage/job order.
        """
        run_stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        start = time()
        returncode = 0
        outputs: list[str] = []
        job_stats: list[tuple[dict[str, str], int, int]] = []
        for stage in stages:
            LOG.info(
                f"Starting stage {stage[0].stage}: {', '.join(j.name for j in stage)}"
            )
            with ThreadPoolExecutor(max_workers=len(stage)) as pool:
                futures = [
                    pool.submit(self._run_ansible_job, j, run_stamp) for j in stage
                ]
                results = [f.result() for f in futures]
            for job, (job_rc, job_output, job_runtime) in zip(stage, results):
                outputs.append(
                    f"===== ansible_shed job {job.name} stage={job.stage} "
                    f"rc={job_rc} runtime={job_runtime}s =====\n{job_output}"
                )
                job_stats.append((job.labels, job_rc, job_runtime))
                if job_rc != 0 and returncode == 0:
                    returncode = job_rc

        ansible_output = "\n".join(outputs)
        if self.log_dir_path:
            # Combined, de-interleaved log of the whole run, stamped like the
            # per-job logs next to it (those are the ones to tail mid-run).
            run_log_path = self.log_dir_path / f"ansible_shed_run_{run_stamp}.log"
            run_log_path.write_text(ansible_output)
            self._update_latest_log_symlink(run_log_path)

        runtime = int(time() - start)
        self.prom_stats["ansible_last_run_time"] = runtime
        self.job_stats = job_stats
        LOG.info(f"Finished running {len(job_stats)} ansible jobs in {runtime}s")
        return (returncode, ansible_output)

    def _build_ansible_cmd(self, playbook: str, limit: str | None) -> list[str]:
        cmd = [
            self.config[SHED_CONFIG_SECTION]["ansible_playbook_binary"],
            "--inventory",
            self.config[SHED_CONFIG_SECTION]["ansible_hosts_inventory"],
            playbook,
        ]
        # Add vault password file if it exists
        vault_pass_file = self.repo_path / ".vault_pass"
        if vault_pass_file.exists():
            cmd.extend(["--vault-password-file", str(vault_pass_file)])
        # Handle optional parameters
        forks = self.config[SHED_CONFIG_SECTION].get("ansible_forks")
        if forks:
            cmd.extend(["--forks", forks])
        if (
            "ansible_show_diff" in self.config[SHED_CONFIG_SECTION]
            and self.config[SHED_CONFIG_SECTION]["ansible_show_diff"]
        ):
            cmd.append("--diff")
        if limit:
            cmd.extend(["--limit", limit])
        if (
            "ansible_tags" in self.config[SHED_CONFIG_SECTION]
            and self.config[SHED_CONFIG_SECTION]["ansible_tags"]
        ):
            cmd.extend(["--tags", self.config[SHED_CONFIG_SECTION]["ansible_tags"]])
        if (
            "ansible_skip_tags" in self.config[SHED_CONFIG_SECTION]
            and self.config[SHED_CONFIG_SECTION]["ansible_skip_tags"]
        ):
            cmd.extend(
                ["--skip-tags", self.config[SHED_CONFIG_SECTION]["ansible_skip_tags"]]
            )
        return cmd

    def _run_ansible_cmd(
        self, cmd: list[str], run_log_path: Path | None
    ) -> tuple[int, str]:
        """Run one ansible-playbook command, streaming to run_log_path if set."""
        LOG.info(f"Running ansible-playbook: '{' '.join(cmd)}'")
        if not run_log_path:
            cp = run(
                cmd, stdout=PIPE, stderr=STDOUT, cwd=self.repo_path, encoding="utf-8"
            )
            ansible_output = cp.stdout
            return_code = cp.returncode
        else:
            ansible_output = ""
            with (
                Popen(
                    cmd, stderr=PIPE, stdout=PIPE, cwd=self.repo_path, encoding="utf8"
                ) as p,
                run_log_path.open("w", buffering=1) as lf,
            ):
                if p.stdout:
                    for output_line in p.stdout:
                        ansible_output += output_line
                        lf.write(output_line)

                if p.stderr:
                    stderr_output = p.stderr.read()
                    ansible_output += stderr_output
                    lf.write(stderr_output)

            return_code = p.returncode

        return (return_code, ansible_output)

    def parse_ansible_stats(self, ansible_output: str, returncode: int) -> None:
        LOG.info("Parsing ansible run output to update stats")
        # Clear out old stats
        for key in list(self.prom_stats.keys()):
            if key.startswith("host_"):
                del self.prom_stats[key]

        # Parse Ansible output to get stats
        hosts: set[str] = set()
        unparsed: list[str] = []
        for output_line in ansible_output.splitlines():
            if not (lm := self.ansible_stats_line_re.search(output_line)):
                # Looks like a PLAY RECAP row but didn't parse: count it so
                # losing every per-host metric is loud, not silent.
                if self.recap_row_like_re.search(output_line):
                    unparsed.append(output_line.strip())
                continue

            hostname = lm.group(1)
            results = lm.group(2)
            hosts.add(hostname)
            # Summed, not assigned: with ansible_stages one host appears in
            # the PLAY RECAP of every job it ran in.
            for stat in results.split():
                k, v = stat.split("=", maxsplit=1)
                self.prom_stats[f"host_{hostname}_{k}"] += int(v)

        self.prom_stats["ansible_recap_hosts_parsed"] = len(hosts)
        self.prom_stats["ansible_recap_lines_unparsed"] = len(unparsed)
        if unparsed:
            hint = (
                " - ansible-core >= 2.22 masks vaulted values as $REDACTED$ in all"
                " output; a short non-secret vaulted value (e.g. a username) can"
                " mangle hostnames. Move such values out of the vault."
                if any("$REDACTED$" in line for line in unparsed)
                else ""
            )
            LOG.warning(
                f"{len(unparsed)} PLAY RECAP line(s) did not parse, so their per-host"
                f" metrics are missing (e.g. {unparsed[0]!r}){hint}"
            )
        self.prom_stats["ansible_last_run_returncode"] = returncode
        self.prom_stats["ansible_stats_last_updated"] = int(time())
        self.parse_ansible_profile(ansible_output)
        self.prom_stats_update.set()

    def _count_run_artifacts(self, lines: list[str]) -> tuple[int, int, int]:
        """Count TASK headers, [WARNING]: lines and [DEPRECATION WARNING]: lines."""
        task_count = 0
        warnings_count = 0
        deprecation_count = 0
        for line in lines:
            if self.profile_task_header_re.match(line):
                task_count += 1
            if self.profile_deprecation_re.match(line):
                deprecation_count += 1
            elif self.profile_warning_re.match(line):
                warnings_count += 1
        return task_count, warnings_count, deprecation_count

    def _parse_recap_row(self, line: str) -> tuple[str, str, float] | None:
        """Parse one TASKS RECAP body line into (role, task, seconds) or None."""
        m = self.profile_task_row_re.match(line)
        if not m:
            return None
        name = m.group("name").strip()
        try:
            seconds = float(m.group("seconds"))
        except ValueError:
            return None
        if " : " in name:
            role, task = name.split(" : ", 1)
        else:
            role, task = "", name
        return role, task, seconds

    def _extract_recap_rows(self, lines: list[str]) -> list[tuple[str, str, float]]:
        """Pull (role, task, seconds) tuples out of the TASKS RECAP block."""
        rows: list[tuple[str, str, float]] = []
        in_recap = False
        for line in lines:
            if self.profile_tasks_recap_header_re.match(line):
                in_recap = True
                continue
            if not in_recap:
                continue
            stripped = line.strip()
            if stripped.startswith("PLAYBOOK RECAP") or (not stripped and rows):
                in_recap = False
                continue
            row = self._parse_recap_row(line)
            if row is not None:
                rows.append(row)
        return rows

    def parse_ansible_profile(self, ansible_output: str) -> None:
        """Parse output from ansible.posix.profile_tasks / .timer callbacks.

        Populates self.profile_task_runtimes and self.profile_role_runtimes
        from the TASKS RECAP block (truncated to self.profile_tasks_top_n by
        descending duration). Also counts TASK headers, [WARNING]: lines and
        [DEPRECATION WARNING]: lines for companion gauges.

        Silently no-ops when the callbacks aren't producing output.
        """
        self.profile_task_runtimes = []
        self.profile_role_runtimes = {}

        lines = ansible_output.splitlines()
        task_count, warnings_count, deprecation_count = self._count_run_artifacts(lines)
        recap_rows = self._extract_recap_rows(lines)

        recap_rows.sort(key=lambda row: row[2], reverse=True)
        for role, task, seconds in recap_rows[: self.profile_tasks_top_n]:
            self.profile_task_runtimes.append(
                {"role": role, "task": task, "seconds": seconds}
            )
            self.profile_role_runtimes[role] = (
                self.profile_role_runtimes.get(role, 0.0) + seconds
            )

        self.prom_stats["ansible_task_count_total"] = task_count
        self.prom_stats["ansible_warnings_count"] = warnings_count
        self.prom_stats["ansible_deprecation_warnings_count"] = deprecation_count
        self.prom_stats["ansible_profile_tasks_detected"] = 1 if recap_rows else 0

    def parse_version_check_state(self) -> None:
        """Parse version_check_state.json and update prometheus stats if enabled"""
        if not self.version_check_state_enabled:
            return

        version_check_state_file = self.repo_path / "version_check_state.json"
        if not version_check_state_file.exists():
            LOG.warning(
                f"version_check_state_enabled is set but {version_check_state_file} does not exist"
            )
            return

        with version_check_state_file.open("r") as f:
            state = loads(f.read())

        results = state.get("results", [])
        self.prom_stats["version_check_state_results"] = len(results)

        checked_at_str = state.get("checked_at", "")
        if checked_at_str:
            checked_at = datetime.strptime(
                checked_at_str, "%Y-%m-%dT%H:%M:%SZ"
            ).replace(tzinfo=timezone.utc)
            self.prom_stats["version_check_state_checked_at"] = int(
                checked_at.timestamp()
            )

        self.version_check_packages = results

    async def _update_prom_stats(self) -> None:
        """Check for new stats every 30 seconds - Only run if last updated is newer"""
        prom_gauges = {
            "ansible_last_run_returncode": Gauge(
                "ansible_last_run_returncode",
                "UNIX return code of the ansible-playbook process",
                registry=self.prom_registry,
            ),
            "ansible_last_run_time": Gauge(
                "ansible_last_run_time",
                "Time in seconds it took the ansible-playbook process to execute",
                registry=self.prom_registry,
            ),
            "ansible_stats_last_updated": Gauge(
                "ansible_stats_last_updated",
                "UNIX timestamp of last time we updated the stats",
                registry=self.prom_registry,
            ),
            "ok": Gauge(
                "ansible_ok",
                "Number of 'ok' (no change) plays",
                registry=self.prom_registry,
            ),
            "changed": Gauge(
                "ansible_changed",
                "Number of 'changed' plays",
                registry=self.prom_registry,
            ),
            "unreachable": Gauge(
                "ansible_unreachable",
                "Number of inaccessible hosts",
                registry=self.prom_registry,
            ),
            "failed": Gauge(
                "ansible_failed",
                "Number of failed plays on hosts",
                registry=self.prom_registry,
            ),
            "skipped": Gauge(
                "ansible_skipped",
                "Number of skipped plays on hosts",
                registry=self.prom_registry,
            ),
            "rescued": Gauge(
                "ansible_rescued",
                "Number of rescued plays on hosts",
                registry=self.prom_registry,
            ),
            "ignored": Gauge(
                "ansible_ignored",
                "Number of ignored plays on hosts",
                registry=self.prom_registry,
            ),
            "version_check_state_results": Gauge(
                "version_check_state_results",
                "Total number of packages needing upgrades",
                registry=self.prom_registry,
            ),
            "version_check_state_checked_at": Gauge(
                "version_check_state_checked_at",
                "Timestamp (seconds since epoch) of last version check",
                registry=self.prom_registry,
            ),
            "ansible_recap_hosts_parsed": Gauge(
                "ansible_recap_hosts_parsed",
                "Hosts whose PLAY RECAP row parsed in the last run",
                registry=self.prom_registry,
            ),
            "ansible_recap_lines_unparsed": Gauge(
                "ansible_recap_lines_unparsed",
                "PLAY RECAP-shaped lines that failed to parse in the last run "
                "(their per-host metrics are missing; >0 needs a look)",
                registry=self.prom_registry,
            ),
            "ansible_task_count_total": Gauge(
                "ansible_task_count_total",
                "Total number of TASK [...] headers seen in the last run",
                registry=self.prom_registry,
            ),
            "ansible_warnings_count": Gauge(
                "ansible_warnings_count",
                "Number of [WARNING]: lines in the last run",
                registry=self.prom_registry,
            ),
            "ansible_deprecation_warnings_count": Gauge(
                "ansible_deprecation_warnings_count",
                "Number of [DEPRECATION WARNING]: lines in the last run",
                registry=self.prom_registry,
            ),
            "ansible_profile_tasks_detected": Gauge(
                "ansible_profile_tasks_detected",
                "1 if ansible.posix.profile_tasks output was detected in the last run, else 0",
                registry=self.prom_registry,
            ),
        }

        # A scrape during start splay or the first run must not imply success.
        prom_gauges["ansible_last_run_returncode"].set({}, -1)
        prom_gauges["ansible_last_run_time"].set({}, 0)
        prom_gauges["ansible_stats_last_updated"].set({}, 0)

        version_check_state_package_gauge = Gauge(
            "version_check_state_package",
            "Package that needs an upgrade (value=1)",
            registry=self.prom_registry,
        )
        prev_pkg_labels: list[dict[str, str]] = []

        role_runtime_gauge = Gauge(
            "ansible_role_runtime_seconds",
            "Sum of top-N task runtimes per role (seconds)",
            registry=self.prom_registry,
        )
        task_runtime_gauge = Gauge(
            "ansible_task_runtime_seconds",
            "Per-task runtime from ansible.posix.profile_tasks (seconds)",
            registry=self.prom_registry,
        )
        prev_role_labels: list[dict[str, str]] = []
        prev_task_labels: list[dict[str, str]] = []

        job_runtime_gauge = Gauge(
            "ansible_job_run_time",
            "Seconds each ansible_stages job took in the last run",
            registry=self.prom_registry,
        )
        job_returncode_gauge = Gauge(
            "ansible_job_returncode",
            "UNIX return code of each ansible_stages job in the last run",
            registry=self.prom_registry,
        )
        prev_job_labels: list[dict[str, str]] = []
        # (metric name, hostname) of every per-host series currently exported
        prev_host_series: set[tuple[str, str]] = set()

        while True:
            await self.prom_stats_update.wait()
            LOG.debug("Updating prometheus stats due to event being set")

            metric_count = 0
            current_host_series: set[tuple[str, str]] = set()
            for k, v in self.prom_stats.items():
                metric_count += 1
                if not k.startswith("host_"):
                    prom_gauges[k].set({}, v)
                    continue

                _, hostname, metric_name = k.split("_", maxsplit=2)
                prom_gauges[metric_name].set({"hostname": hostname}, v)
                current_host_series.add((metric_name, hostname))

            # Remove gauge entries for hosts that were not in the last run
            for metric_name, hostname in prev_host_series - current_host_series:
                prom_gauges[metric_name].values.pop({"hostname": hostname}, None)
            prev_host_series = current_host_series

            current_pkg_labels: list[dict[str, str]] = []
            for pkg in self.version_check_packages:
                labels = {
                    "name": pkg["name"],
                    "current_version": pkg["current_version"],
                    "latest_version": pkg["latest_version"],
                }
                version_check_state_package_gauge.set(labels, 1)
                current_pkg_labels.append(labels)
                metric_count += 1

            # Remove gauge entries for packages no longer in the list
            for old_labels in prev_pkg_labels:
                if old_labels not in current_pkg_labels:
                    version_check_state_package_gauge.values.pop(old_labels, None)
            prev_pkg_labels = current_pkg_labels

            prev_task_labels, prev_role_labels = self._refresh_profile_gauges(
                task_runtime_gauge,
                role_runtime_gauge,
                prev_task_labels,
                prev_role_labels,
            )
            metric_count += len(prev_task_labels) + len(prev_role_labels)

            prev_job_labels = self._refresh_job_gauges(
                job_runtime_gauge, job_returncode_gauge, prev_job_labels
            )
            metric_count += 2 * len(prev_job_labels)

            LOG.info(f"Updated {metric_count} metrics")
            self.prom_stats_update.clear()

    def _refresh_profile_gauges(
        self,
        task_gauge: Gauge,
        role_gauge: Gauge,
        prev_task_labels: list[dict[str, str]],
        prev_role_labels: list[dict[str, str]],
    ) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
        """Set/clean ansible_task_runtime_seconds + ansible_role_runtime_seconds.

        Removes labels from prev_*_labels that are no longer present so renamed
        or absent tasks/roles do not leak as stale series.
        """
        current_task_labels: list[dict[str, str]] = []
        for entry in self.profile_task_runtimes:
            labels = {"role": str(entry["role"]), "task": str(entry["task"])}
            task_gauge.set(labels, float(entry["seconds"]))
            current_task_labels.append(labels)
        for old_labels in prev_task_labels:
            if old_labels not in current_task_labels:
                task_gauge.values.pop(old_labels, None)

        current_role_labels: list[dict[str, str]] = []
        for role, seconds in self.profile_role_runtimes.items():
            labels = {"role": role}
            role_gauge.set(labels, seconds)
            current_role_labels.append(labels)
        for old_labels in prev_role_labels:
            if old_labels not in current_role_labels:
                role_gauge.values.pop(old_labels, None)

        return current_task_labels, current_role_labels

    def _refresh_job_gauges(
        self,
        runtime_gauge: Gauge,
        returncode_gauge: Gauge,
        prev_job_labels: list[dict[str, str]],
    ) -> list[dict[str, str]]:
        """Set/clean the per-job gauges; drops jobs no longer in ansible_stages."""
        current_job_labels: list[dict[str, str]] = []
        for labels, returncode, runtime in self.job_stats:
            runtime_gauge.set(labels, runtime)
            returncode_gauge.set(labels, returncode)
            current_job_labels.append(labels)
        for old_labels in prev_job_labels:
            if old_labels not in current_job_labels:
                runtime_gauge.values.pop(old_labels, None)
                returncode_gauge.values.pop(old_labels, None)
        return current_job_labels

    async def prometheus_server(self) -> None:
        """Use aioprometheus to server statistics to prometheus"""
        self.prom_registry = Registry()
        app = aiohttp.web.Application()
        app.router.add_route("GET", "/metrics", self._handle_metrics)
        app.router.add_route("POST", "/pause", self._handle_pause)
        app.router.add_route("POST", "/force-run", self._handle_force_run)
        app.router.add_route("GET", "/healthz", self._handle_healthz)
        runner = aiohttp.web.AppRunner(app, shutdown_timeout=2.0)
        await runner.setup()
        bind_addr = self.config[SHED_CONFIG_SECTION].get("prometheus_bind_addr", "::")
        site = aiohttp.web.TCPSite(runner, bind_addr, self.stats_port)
        await site.start()
        LOG.info(
            f"Serving prometheus metrics on: {self._metrics_url_for_log(bind_addr)}"
        )
        if not self.api_token:
            LOG.warning(
                "api_token is not configured or uses the default placeholder; "
                "authenticated API endpoints are unavailable"
            )
        try:
            await self._update_prom_stats()
        finally:
            await runner.cleanup()

    # TODO: Make coroutine cleanly exit on shutdown
    async def ansible_runner(self) -> None:
        loop = asyncio.get_running_loop()
        force_run_once = False

        if "start_splay" in self.config[SHED_CONFIG_SECTION]:
            start_splay_int = self.config[SHED_CONFIG_SECTION].getint(
                "start_splay", fallback=0
            )
            if start_splay_int > 0:
                splay_time = randint(0, start_splay_int)
                LOG.info(f"Waiting for the start splay sleep of {splay_time}s")
                await asyncio.sleep(splay_time)

        while True:
            run_start_time = time()
            # Reload Config File
            self.config = await loop.run_in_executor(
                None, _load_shed_config, self.config_path
            )
            self.reload_config_vars()

            force_run_once = await self._wait_for_force_run(0)

            if self._is_paused() and not force_run_once:
                if self.paused_until_epoch is not None:
                    pause_until = datetime.fromtimestamp(
                        self.paused_until_epoch, tz=timezone.utc
                    ).isoformat()
                    LOG.info(f"Paused until {pause_until}, skipping this runtime")
                force_run_once = await self._wait_for_force_run(
                    self.run_interval_seconds
                )
                if force_run_once:
                    LOG.info("Force run requested while paused; running once")
                continue
            force_run_once = False
            # Rebase ansible repo
            await loop.run_in_executor(None, self._rebase_or_clone_repo)
            # Run ansible playbook
            returncode, ansible_output = await loop.run_in_executor(
                None, self._run_ansible
            )
            # Parse version check state before ansible stats because
            # parse_ansible_stats sets the prom_stats_update event that
            # triggers _update_prom_stats to export metrics.
            await loop.run_in_executor(None, self.parse_version_check_state)
            # Parse ansible success or error (sets prom_stats_update event)
            await loop.run_in_executor(
                None, self.parse_ansible_stats, ansible_output, returncode
            )

            run_finish_time = time()
            run_time = int(run_finish_time - run_start_time)
            if run_time > self.run_interval_seconds:
                LOG.warning(
                    "Ansible run exceeded configured interval by "
                    f"{run_time - self.run_interval_seconds}s"
                )
            sleep_time = max(self.run_interval_seconds - run_time, 0)
            LOG.info(f"Finished ansible run in {run_time}s. Sleeping for {sleep_time}s")
            LOG.debug(f"Stats:\n{dumps(self.prom_stats, indent=2, sort_keys=True)}")
            force_run_once = await self._wait_for_force_run(sleep_time)
            if force_run_once:
                LOG.info("Force run requested; starting next run now")
