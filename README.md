# ansible_shed

Simple Ansible tower to run playbooks via `ansible-playbook` + export prometheus metrics about success.

## Example Run + Stats

Playbook(s) will be run on host(s) and then the output parsed to generated statistics

**Log example:**
```console
[2021-03-09 15:59:36,239] DEBUG: Starting /usr/local/bin/ansible-shed (main.py:71)
[2021-03-09 15:59:36,239] DEBUG: Using selector: EpollSelector (selector_events.py:59)
[2021-03-09 15:59:36,241] DEBUG: Prometheus metrics server starting on :::12345/metrics (service.py:133)
[2021-03-09 15:59:36,243] INFO: Rebasing /tmp/ansible_shed/repo from git@github.com:cooperlees/clc_ansible.git (shed.py:36)
[2021-03-09 15:59:36,246] DEBUG: Prometheus metrics server started on http://[::]:12345/metrics (service.py:160)
[2021-03-09 15:59:36,246] INFO: Serving prometheus metrics on: http://[::]:12345/metrics (shed.py:150)
Already up to date.
Current branch master is up to date.
[2021-03-09 15:59:37,480] INFO: Running ansible-playbook: '/home/cooper/venvs/a/bin/ansible-playbook --inventory hosts site.yaml --limit home2.cooperlees.com --tags chrony --skip-tags php_static_files,zfs' (shed.py:70)
[2021-03-09 15:59:38,906] DEBUG: negotiating {'*/*'} resulted in choosing TextFormatter (negotiator.py:32)
[2021-03-09 15:59:38,908] INFO: ::1 [09/Mar/2021:15:59:38 +0000] "GET /metrics HTTP/1.1" 200 1128 "-" "curl/7.68.0" (web_log.py:206)
[2021-03-09 15:59:53,651] INFO: Finished running ansible in 16s (shed.py:75)
[2021-03-09 15:59:53,651] INFO: Parsing ansible run output to update stats (shed.py:79)
[2021-03-09 15:59:53,652] DEBUG: Host Results: home2.cooperlees.com - ok=7    changed=0    unreachable=0    failed=0    skipped=1    rescued=0    ignored=0    (shed.py:92)
[2021-03-09 15:59:53,652] DEBUG: Updating prometheus stats due to event being set (shed.py:129)
[2021-03-09 15:59:53,652] INFO: Updated 10 metrics (shed.py:141)
[2021-03-09 15:59:53,652] INFO: Finished ansible run in 17s. Sleeping for 43s (shed.py:176)
[2021-03-09 15:59:53,652] DEBUG: Stats:
{
  "ansible_last_run_returncode": 0,
  "ansible_last_run_time": 16,
  "ansible_stats_last_updated": 1615305593,
  "host_home2.cooperlees.com_changed": 0,
  "host_home2.cooperlees.com_failed": 0,
  "host_home2.cooperlees.com_ignored": 0,
  "host_home2.cooperlees.com_ok": 7,
  "host_home2.cooperlees.com_rescued": 0,
  "host_home2.cooperlees.com_skipped": 1,
  "host_home2.cooperlees.com_unreachable": 0
} (shed.py:177)
[2021-03-09 15:59:57,045] DEBUG: negotiating {'*/*'} resulted in choosing TextFormatter (negotiator.py:32)
[2021-03-09 15:59:57,047] INFO: ::1 [09/Mar/2021:15:59:57 +0000] "GET /metrics HTTP/1.1" 200 1577 "-" "curl/7.68.0" (web_log.py:206)
```

**Metrics Example:**
```console
# HELP ansible_changed Number of 'changed' plays
# TYPE ansible_changed gauge
ansible_changed{hostname="home2.cooperlees.com"}
# HELP ansible_failed Number of failed plays on hosts
# TYPE ansible_failed gauge
ansible_failed{hostname="home2.cooperlees.com"} 0
# HELP ansible_ignored Number of ignored plays on hosts
# TYPE ansible_ignored gauge
ansible_ignored{hostname="home2.cooperlees.com"} 0
# HELP ansible_last_run_returncode UNIX return code of the ansible-playbook process
# TYPE ansible_last_run_returncode gauge
ansible_last_run_returncode 0
# HELP ansible_last_run_time Time in seconds it took the ansible-playbook process to execute
# TYPE ansible_last_run_time gauge
ansible_last_run_time 17
# HELP ansible_ok Number of 'ok' (no change) plays
# TYPE ansible_ok gauge
ansible_ok{hostname="home2.cooperlees.com"} 7
# HELP ansible_rescued Number of rescued plays on hosts
# TYPE ansible_rescued gauge
ansible_rescued{hostname="home2.cooperlees.com"} 0
# HELP ansible_skipped Number of skipped plays on hosts
# TYPE ansible_skipped gauge
ansible_skipped{hostname="home2.cooperlees.com"} 1
# HELP ansible_stats_last_updated UNIX timestamp of last time we updated the stats
# TYPE ansible_stats_last_updated gauge
ansible_stats_last_updated 1615305655
# HELP ansible_unreachable Number of inaccessible hosts
# TYPE ansible_unreachable gauge
ansible_unreachable{hostname="home2.cooperlees.com"} 0
```

Before the first playbook run finishes, `ansible_last_run_returncode` is -1
and both `ansible_last_run_time` and `ansible_stats_last_updated` are 0.
Check for `ansible_stats_last_updated == 0` to distinguish startup from a
completed run, including when a start splay is configured.

`ansible_recap_hosts_parsed` / `ansible_recap_lines_unparsed` report how many
PLAY RECAP rows parsed, and how many recap-shaped lines didn't. Alert on
`ansible_recap_lines_unparsed > 0`: any line counted there has silently lost its
per-host metrics above. A warning is logged too. A known cause is
ansible-core >= 2.22 masking every vault-encrypted value as `$REDACTED$` in all
output, so a short, non-secret vaulted value (a username like `ai`) mangles
hostnames. Keep non-secrets out of the vault.

- Avaliable http://IP:PORT/metrics
  - All [aioprometheus](https://github.com/claws/aioprometheus) powered
- Additional REST APIs (token-authenticated using `X-API-Token` header):
  - `POST /pause` with `timestamp` in JSON body (UNIX epoch or ISO8601) or query
  - `POST /force-run`
  - `GET /healthz` validates `ansible-playbook --help` and `git --help`

## Host concurrency (`ansible_forks`)

Set `ansible_forks=12` in the `[ansible_shed]` section to pass
`--forks 12` to every `ansible-playbook` invocation. Leave it unset to use
Ansible's own configuration/default. This is the limit per playbook process,
not a global limit on all jobs in a parallel stage.

## Parallel staged runs (`ansible_stages`)

By default each run is one `ansible-playbook <ansible_playbook_init>`. Under
Ansible's default `linear` strategy every task waits for the slowest host, so
one high-latency host paces the whole fleet. `ansible_stages` splits a run into
stages of jobs instead:

```ini
# ";" separates stages, which run one after another.
# "," separates jobs inside a stage, which run in parallel.
# A job is "playbook" or "playbook@limit". Inside one job's limit, join hosts
# or groups with ansible's ":" pattern separator (e.g. main.yaml@home1:home2).
ansible_stages=
    main.yaml@home1.example.com, main.yaml@us.example.com, main.yaml@k8s;
    post.yaml
```

- Keep the jobs inside a stage on **disjoint hosts**: two ansible processes
  converging the same host at once will fight over things like the dpkg lock.
- Plays with `run_once` / `delegate_to: localhost` (git pushes, writing state
  files in the repo) belong in a single-job stage.
- A job's `@limit` replaces `ansible_limit`; jobs without one use
  `ansible_limit`. `ansible_tags`, `ansible_skip_tags`, `ansible_show_diff`,
  `ansible_forks` and the vault file apply to every job.
- Later stages still run when a job fails, the same as one big run where a
  failed host does not stop the others. `ansible_last_run_returncode` is the
  first non-zero job return code and `ansible_last_run_time` is the whole run's
  wall time.
- Each job streams to its own `ansible_shed_run_<stamp>_s<stage>_<job>.log`
  (tail these during a run). After the run, every job's output is written
  de-interleaved to `ansible_shed_run_<stamp>.log`, and `latest.log` points
  at that file.
- Per-host recap counters are summed across jobs. There are also two per-job
  gauges, `ansible_job_run_time` and `ansible_job_returncode`, labelled
  `stage`, `playbook` and `limit`.
- An invalid value is logged and the shed falls back to the single
  `ansible_playbook_init` run, since the config is re-read on every loop.

## API CLI

`ansible_shed` now installs `ansible-shed-cli` in the same Python environment as the
service. It reads `api_token` and `port` from the same config file:

- `ansible-shed-cli --config /etc/ansible_shed.ini pause --timestamp 1735689600`
- `ansible-shed-cli --config /etc/ansible_shed.ini force-run`
- `ansible-shed-cli --config /etc/ansible_shed.ini healthz`

## Grafana Dashboard

- Available here: https://grafana.com/grafana/dashboards/14073

## Install

We're not on PyPI as I don't feel the need (if we get popular that's easy to fix).

- `pip install git+https://github.com/cooperlees/ansible_shed`

or if you want `ansible` tools installed into the same Python environment use our *ansible* extra install:

- `pip install git+https://github.com/cooperlees/ansible_shed#egg=ansible_shed[ansible]`

### SystemD

Today I only run it by systemd cause it makes SSH auth easier. Would happily take a Dockerfile PR.

- [Example SystemD Unit](ansible_shed.service)

## Config

*(TODO: Full config file docs - PR welcome)*

We have a simple ini file to point @ your `ansbile-playbook` binary and arguments.
If not specified, ansible_shed defaults to look for `/etc/ansible_shed.ini`

- We have an example config here: [ansible_shed.ini](ansible_shed.ini)

Config Settings:

- `interval`: Minutes between `ansible-playbook` runs
- `start_splay`: Upper max of time to wait before first `ansible-playbook` run after starting the service - Code generates a random int from 0 to this upper max.
- `port`: Statistics listening port + interval
- `vault_pass_file`: (Optional) Path to Ansible vault password file. If set, this file will be copied to `.vault_pass` in the checked out repo and ansible-playbook will be run with `--vault-password-file` flag.
- `api_token`: API token required in `X-API-Token` for `/pause`, `/force-run`, and `/healthz`
- `ansible_playbook_binary`: Must point to an `ansible-playbook` binary inside a Python virtualenv (`<venv>/bin/ansible-playbook`); ansible_shed uses the sibling `<venv>/bin/activate` script path to activate that venv environment

## mypyc build/install

`ansible_shed` can be compiled with mypyc. The code is strictly typed and that allows for it to be converted to C and compiled.

To enable, set a environment variable asking for a mypyc build

*Only tested on Linux*

- `export MYPYC_BUILD=1`
- `pip install -U pip mypy setuptools wheel`
- `pip install ansible_shed`
