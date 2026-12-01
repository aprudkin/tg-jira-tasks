"""Local regression fixtures for the bounded deployment workflow."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]


def _load_script(name: str):
    path = ROOT / "scripts" / name
    spec = importlib.util.spec_from_file_location(name.removesuffix(".py"), path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


deploy = _load_script("deploy.py")
startup = _load_script("wait_for_startup.py")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, stdout=subprocess.PIPE)


def test_committed_snapshot_is_allowlisted_and_excludes_worktree_secrets(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for relative in deploy.DEPLOY_PATHS:
        path = repo / relative
        if relative == "bot":
            path.mkdir()
            (path / "main.py").write_text("print('bot')\n")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"fixture for {relative}\n")
    _git(repo, "add", ".")
    _git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        "fixture",
    )
    (repo / ".env.local").write_text("TOKEN=must-not-transfer\n")
    (repo / ".pi").mkdir()
    (repo / ".pi" / "runtime.json").write_text("private")

    staging = tmp_path / "staging"
    staging.mkdir()
    revision = deploy.stage_snapshot(repo, "HEAD", staging)

    assert len(revision) == 40
    assert not (staging / ".env.local").exists()
    assert not (staging / ".pi").exists()
    assert (staging / "bot" / "main.py").exists()
    assert (staging / deploy.DEPLOY_METADATA).read_text().strip() == revision


@pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync is required")
def test_rsync_uploads_only_to_the_new_release(tmp_path):
    staging = tmp_path / "staging"
    remote = tmp_path / "remote"
    staging.mkdir()
    remote.mkdir()
    (staging / "bot").mkdir()
    (staging / "bot" / "main.py").write_text("new\n")

    protected = {
        ".env": "TOKEN=production\n",
        "runtime.env": "TOKEN=production-runtime\n",
        ".env.local": "TOKEN=local\n",
        ".env.bak": "TOKEN=backup\n",
        "server-only.bak": "backup\n",
        "backups/state.json": "state backup\n",
        "secrets/token": "secret\n",
        "data/sync_state.json": "state\n",
        ".pi/runtime.json": "agent runtime\n",
        ".memory/notes.md": "private notes\n",
        "README.md": "unrelated remote documentation\n",
        "arbitrary/owned-by-another-workflow.txt": "leave alone",
        "bot/main.py": "previous source\n",
        "docker-compose.nc.yml": "current compose\n",
    }
    for relative, content in protected.items():
        path = remote / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    release = remote / ".release-staged"

    dry = subprocess.run(
        deploy.rsync_command(staging, f"{release}/", dry_run=True, rsync_shell="ssh"),
        check=True,
        text=True,
        stdout=subprocess.PIPE,
    ).stdout
    assert "bot/main.py" in dry
    assert not release.exists()
    assert "deleting" not in dry

    subprocess.run(
        deploy.rsync_command(staging, f"{release}/", dry_run=False, rsync_shell="ssh"),
        check=True,
        stdout=subprocess.PIPE,
    )
    assert (release / "bot" / "main.py").read_text() == "new\n"
    for relative, content in protected.items():
        assert (remote / relative).read_text() == content


def test_deploy_uses_a_fresh_upload_destination_per_attempt(tmp_path, monkeypatch):
    revision = "a" * 40
    uploads = []
    previews = []
    launched = []

    def stage_snapshot(_repo, _ref, staging):
        (staging / "scripts").mkdir()
        for name in ("deploy-preflight.sh", "deploy-remote.sh"):
            (staging / "scripts" / name).write_text(f"# {name}\n")
        return revision

    def run(command):
        if command[0] == "rsync":
            (previews if "--dry-run" in command else uploads).append(command[-1])
        elif "--timeout" in command:
            wrapper = Path(command[command.index("--body-file") + 1]).read_text()
            launched.append(wrapper.splitlines()[1].split()[6])

    monkeypatch.setattr(deploy, "stage_snapshot", stage_snapshot)
    monkeypatch.setattr(deploy, "run", run)

    deploy.deploy(tmp_path, revision=revision, dry_run=True)
    assert uploads == launched == []
    deploy.deploy(tmp_path, revision=revision, dry_run=False)
    deploy.deploy(tmp_path, revision=revision, dry_run=False)

    assert len(set(previews)) == 3
    assert previews[1:] == uploads == [
        f"{deploy.DEFAULT_DESTINATION}.release-{attempt}/" for attempt in launched
    ]


def test_configuration_diagnostic_does_not_echo_sensitive_values():
    env = os.environ.copy()
    telegram_secret = "telegram-secret-must-not-leak"
    jira_secret = "jira-secret-must-not-leak"
    invalid_users = "123,private-invalid-user"
    env.update(
        TELEGRAM_TOKEN=telegram_secret,
        JIRA_URL="https://jira.example.invalid",
        JIRA_PAT=jira_secret,
        ALLOWED_USERS=invalid_users,
        PYTHONPATH=str(ROOT),
    )
    result = subprocess.run(
        [sys.executable, "-m", "bot.config_check"],
        cwd=ROOT,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert telegram_secret not in output
    assert jira_secret not in output
    assert invalid_users not in output


@pytest.mark.parametrize(
    "state_file",
    [None, "/app/data/sync_state.json", "/app/data/private-state.json"],
)
def test_configuration_diagnostic_checks_production_state_path(state_file, tmp_path):
    env = {
        "TELEGRAM_TOKEN": "fixture",
        "JIRA_URL": "https://jira.example.invalid",
        "JIRA_PAT": "fixture",
        "ALLOWED_USERS": "123",
        "PYTHONPATH": str(ROOT),
    }
    if state_file is not None:
        env["STATE_FILE"] = state_file
    result = subprocess.run(
        [sys.executable, "-m", "bot.config_check"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    if state_file == "/app/data/private-state.json":
        assert result.returncode == 1
        assert "STATE_FILE must use the production snapshot path" in result.stdout
        assert state_file not in result.stdout + result.stderr
    else:
        assert result.returncode == 0, result.stderr


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, duration):
        self.now += duration


def test_state_diagnostic_does_not_echo_persisted_identities(tmp_path):
    private_identity = "private-tracked-user"
    state_file = tmp_path / "sync_state.json"
    state_file.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "chat_id": -100123,
                "channels": {
                    private_identity: {
                        "interval_minutes": 30,
                        "emoji": None,
                        "cursor_utc": "2999-01-01T00:00:00Z",
                        "processed_events": {},
                    }
                },
                "silent_users": [],
            }
        )
    )
    env = os.environ.copy()
    env.update(
        TELEGRAM_TOKEN="test-token",
        JIRA_URL="http://jira.test",
        JIRA_PAT="test-pat",
        STATE_FILE=str(state_file),
        PYTHONPATH=str(ROOT),
    )
    result = subprocess.run(
        [sys.executable, "-m", "bot.state_check"],
        cwd=ROOT,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0
    assert private_identity not in output
    assert "-100123" not in output


def test_state_diagnostic_rejects_forbidden_destination_without_echoing_it(tmp_path):
    forbidden_chat = "-100987654321"
    state_file = tmp_path / "sync_state.json"
    state_file.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "chat_id": int(forbidden_chat),
                "channels": {},
                "silent_users": [],
            }
        )
    )
    env = os.environ.copy()
    env.update(
        TELEGRAM_TOKEN="test-token",
        JIRA_URL="http://jira.test",
        JIRA_PAT="test-pat",
        ALLOWED_USERS="123",
        ALLOWED_CHAT_IDS="",
        ALLOW_OPEN_ACCESS="false",
        STATE_FILE=str(state_file),
        PYTHONPATH=str(ROOT),
    )

    result = subprocess.run(
        [sys.executable, "-m", "bot.state_check"],
        cwd=ROOT,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert forbidden_chat not in output
    assert "forbidden by the access policy" in output


STARTED_AT = "2026-09-17T10:00:00Z"
INSPECT_BOT = (
    "inspect",
    "--format",
    "{{.Id}} {{.State.StartedAt}} {{.State.Status}} {{.RestartCount}}",
    "bot",
)
LOGS_BOT = ("logs", "--since", STARTED_AT, "fixture-id")
RUNNING_BOT = f"fixture-id {STARTED_AT} running 0"


def test_startup_wait_accepts_initial_polling_delay():
    clock = Clock()
    calls = []

    def docker(*args, timeout):
        calls.append((args, timeout))
        clock.sleep(0.5)
        if args == INSPECT_BOT:
            return RUNNING_BOT
        if args == LOGS_BOT:
            return "Run polling for bot @fixture\n" if len(calls) == 6 else ""
        raise AssertionError(args)

    assert startup.wait_for_startup(
        "bot", 10, 2, docker=docker, monotonic=clock.monotonic, sleep=clock.sleep
    )
    assert calls == [
        (INSPECT_BOT, 10),
        (LOGS_BOT, 9.5),
        (INSPECT_BOT, 7),
        (LOGS_BOT, 6.5),
        (INSPECT_BOT, 4),
        (LOGS_BOT, 3.5),
        (INSPECT_BOT, 3),
    ]


def test_startup_wait_rejects_restart_before_observation():
    clock = Clock()

    def docker(*args, timeout):
        assert args == INSPECT_BOT
        return f"fixture-id {STARTED_AT} running 1"

    assert not startup.wait_for_startup(
        "bot", 10, 2, docker=docker, monotonic=clock.monotonic, sleep=clock.sleep
    )


@pytest.mark.parametrize(
    "changed_snapshot",
    [
        f"replacement-id {STARTED_AT} running 0",
        "fixture-id 2026-09-17T10:00:01Z running 0",
        f"fixture-id {STARTED_AT} running 1",
        f"fixture-id {STARTED_AT} exited 0",
    ],
)
def test_startup_wait_rejects_marker_if_container_changed_during_logs(changed_snapshot):
    clock = Clock()
    responses = iter(
        [
            (INSPECT_BOT, RUNNING_BOT),
            (LOGS_BOT, "Run polling for bot @stale-fixture\n"),
            (INSPECT_BOT, changed_snapshot),
        ]
    )

    def docker(*args, timeout):
        command, response = next(responses)
        assert args == command
        return response

    assert not startup.wait_for_startup(
        "bot", 10, docker=docker, monotonic=clock.monotonic, sleep=clock.sleep
    )
    assert next(responses, None) is None


def test_startup_wait_caps_sleep_at_deadline():
    clock = Clock()

    def docker(*args, timeout):
        assert timeout == 1
        if args == INSPECT_BOT:
            return RUNNING_BOT
        assert args == LOGS_BOT
        return ""

    assert not startup.wait_for_startup(
        "bot", 1, docker=docker, monotonic=clock.monotonic, sleep=clock.sleep
    )
    assert clock.now == 1


@pytest.mark.parametrize(
    ("hang_stage", "expected_calls"),
    [
        ("ready", ["inspect", "logs", "verify"]),
        ("inspect", ["inspect"]),
        ("logs", ["inspect", "logs"]),
        ("verify", ["inspect", "logs", "verify"]),
    ],
)
def test_wait_cli_reads_stderr_and_bounds_every_docker_call(tmp_path, hang_stage, expected_calls):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    docker = fake_bin / "docker"
    docker.write_text(
        """#!/usr/bin/env bash
set -eu
case "$*" in
  'inspect --format '*)
    if [[ -e "$FAKE_LOG" ]]; then step=verify; else step=inspect; fi
    output='fixture-id 2026-09-17T10:00:00Z running 0'
    ;;
  'logs --since 2026-09-17T10:00:00Z fixture-id')
    step=logs
    output='Run polling for bot @stderr-fixture'
    ;;
  *) exit 2 ;;
esac
echo "$step" >> "$FAKE_LOG"
if [[ "$step" == "$HANG_STAGE" ]]; then exec sleep 5; fi
if [[ "$step" == logs ]]; then echo "$output" >&2; else echo "$output"; fi
"""
    )
    docker.chmod(0o755)
    env = os.environ.copy()
    log = tmp_path / "commands.log"
    env.update(PATH=f"{fake_bin}:{env['PATH']}", HANG_STAGE=hang_stage, FAKE_LOG=str(log))

    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/wait_for_startup.py"),
            "fixture-bot",
            "--timeout",
            "1" if hang_stage == "ready" else "0.25",
            "--interval",
            "0.01",
        ],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=2,
    )

    assert log.read_text().splitlines() == expected_calls
    if hang_stage == "ready":
        assert result.returncode == 0
        assert "current start reached polling" in result.stdout
    else:
        assert result.returncode == 1
        assert "startup failed or timed out before polling" in result.stdout
    assert "stderr-fixture" not in result.stdout + result.stderr


PREVIOUS_COMPOSE = "previous compose"
BROKEN_COMPOSE = "command: missing-program"
PREVIOUS_START = f"COMPOSE_UP image=sha256:previous-image config={PREVIOUS_COMPOSE}"


def _run_remote_deploy_fixture(tmp_path, scenario: str):
    remote = tmp_path / "remote"
    attempt = "1" * 32
    contender = "2" * 32
    release = remote / f".release-{attempt}"
    competing_release = remote / f".release-{contender}"
    candidate_compose = BROKEN_COMPOSE if scenario == "invalid-command" else "a" * 40
    for directory, revision, config in (
        (release, "a" * 40, candidate_compose),
        (competing_release, "b" * 40, "b" * 40),
    ):
        (directory / "scripts").mkdir(parents=True)
        (directory / ".deploy-revision").write_text(revision + "\n")
        (directory / "docker-compose.nc.yml").write_text(config + "\n")
    (remote / "docker-compose.nc.yml").write_text(PREVIOUS_COMPOSE + "\n")
    log = tmp_path / "commands.log"
    wait_count = tmp_path / "wait-count"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()

    docker = fake_bin / "docker"
    docker.write_text(
        """#!/usr/bin/env bash
set -eu
case "$*" in
  'buildx build'*) echo "BUILD ${*: -3}" >> "$FAKE_LOG" ;;
  *'bot.state_snapshot backup'*)
    echo STATE_BACKUP >> "$FAKE_LOG"
    test "$SCENARIO" != backup-failure
    ;;
  *'bot.state_snapshot restore'*)
    if [[ "$SCENARIO" == concurrent || "$SCENARIO" == term-during-readiness ]]; then
      if flock -n "$DEPLOY_REMOTE/.deploy.lock" true; then
        echo ROLLBACK_WITHOUT_LOCK >> "$FAKE_LOG"
      fi
    fi
    echo STATE_RESTORE >> "$FAKE_LOG"
    if [[ "$SCENARIO" == term-during-readiness ]]; then kill -HUP "$PPID"; fi
    test "$SCENARIO" != restore-failure
    ;;
  'compose --project-directory '*)
    [[ "$3" == "$DEPLOY_REMOTE" && "$4" == -f && "$6" == run ]]
    [[ "$*" == *'--entrypoint python bot -m bot.config_check' ]]
    echo "CONFIG_CHECK config=$(cat "$5") live=$(cat "$COMPOSE_FILE")" >> "$FAKE_LOG"
    if [[ "$SCENARIO" == candidate-state-path ]]; then
      echo 'Configuration invalid: STATE_FILE must use the production snapshot path'
      exit 1
    fi
    ;;
  'compose up'*)
    config=$(cat "$COMPOSE_FILE")
    echo "COMPOSE_UP image=${BOT_IMAGE:-unset} config=$config" >> "$FAKE_LOG"
    [[ "$config" != 'command: missing-program' ]]
    ;;
  'compose stop'*)
    echo "COMPOSE_STOP config=$(cat "$COMPOSE_FILE")" >> "$FAKE_LOG"
    if [[ "$SCENARIO" == term-after-stop ]]; then kill -TERM "$PPID"; fi
    ;;
  'rm -f'*)
    if [[ "$SCENARIO" == invalid-command ]]; then
      [[ $(cat "$COMPOSE_FILE") == 'command: missing-program' ]]
    fi
    echo CONTAINER_REMOVE >> "$FAKE_LOG"
    [[ "$SCENARIO" != remove-* ]]
    ;;
  'container ls --all --filter name=^/tg-jira-bot$ --format {{.ID}}')
    if ! grep -q '^CONTAINER_REMOVE$' "$FAKE_LOG" 2>/dev/null; then
      echo previous-container
    else
      case "$SCENARIO" in
        remove-running*) echo running-candidate ;;
        remove-unknown) exit 1 ;;
        remove-absent) : ;;
        *) exit 2 ;;
      esac
    fi
    ;;
  'container ls'*) exit 2 ;;
  'ps '*) echo fixture-container ;;
  *'{{.Image}}'*) echo sha256:previous-image ;;
  *'.Config.Env'*)
    [[ "${*: -1}" == previous-container ]]
    if [[ "$SCENARIO" == previous-state-path ]]; then echo unsupported; fi
    ;;
  *'{{.Config.User}}'*) echo 10001:10001 ;;
  'inspect '*) : ;;
  *) : ;;
esac
"""
    )
    docker.chmod(0o755)

    mv = fake_bin / "mv"
    mv.write_text(
        """#!/usr/bin/env bash
set -eu
if [[ "$3" == */"$COMPOSE_FILE" && "$4" == "$COMPOSE_FILE" ]]; then
  case "$SCENARIO" in
    hup-before-publish) kill -HUP "$PPID"; exit 1 ;;
    hup-after-publish) "$REAL_MV" "$@"; kill -HUP "$PPID"; exit 0 ;;
  esac
fi
exec "$REAL_MV" "$@"
"""
    )
    mv.chmod(0o755)

    python = fake_bin / "python3"
    python.write_text(
        """#!/usr/bin/env bash
set -eu
echo WAIT >> "$FAKE_LOG"
count=0
test ! -f "$WAIT_COUNT" || count=$(cat "$WAIT_COUNT")
count=$((count + 1))
echo "$count" > "$WAIT_COUNT"
if [[ "$count" == 1 ]]; then
  case "$SCENARIO" in
    concurrent)
      if bash "$DEPLOY_SCRIPT" "$CONTENDER" 2>"$CONTENDER_STDERR"; then
        echo CONTENDER_SUCCEEDED >> "$FAKE_LOG"
      fi
      exit 1
      ;;
    term-during-readiness|remove-running-signal) kill -TERM "$PPID" ;;
    startup-failure|restore-failure|remove-*) exit 1 ;;
  esac
fi
"""
    )
    python.chmod(0o755)

    env = os.environ.copy()
    env.update(
        PATH=f"{fake_bin}:{env['PATH']}",
        REAL_MV=shutil.which("mv"),
        DEPLOY_REMOTE=str(remote),
        DEPLOY_WAIT_TIMEOUT="1",
        FAKE_LOG=str(log),
        WAIT_COUNT=str(wait_count),
        SCENARIO=scenario,
        DEPLOY_SCRIPT=str(ROOT / "scripts/deploy-remote.sh"),
        CONTENDER=contender,
        CONTENDER_STDERR=str(tmp_path / "contender.stderr"),
    )
    result = subprocess.run(
        ["bash", env["DEPLOY_SCRIPT"], attempt],
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=3,
    )
    commands = log.read_text().splitlines() if log.exists() else []
    return result, commands


def test_remote_deploy_success_starts_one_new_container(tmp_path):
    result, commands = _run_remote_deploy_fixture(tmp_path, "success")

    assert result.returncode == 0
    release = tmp_path / "remote" / (".release-" + "1" * 32)
    assert commands[0] == f"BUILD -t tg-jira-tasks-bot:{'a' * 40} {release}"
    assert not release.exists()
    assert commands.count("STATE_BACKUP") == 1
    assert commands.count("STATE_RESTORE") == 0
    assert f"CONFIG_CHECK config={'a' * 40} live={PREVIOUS_COMPOSE}" in commands
    assert f"COMPOSE_STOP config={PREVIOUS_COMPOSE}" in commands
    assert (release.parent / "docker-compose.nc.yml").read_text() == "a" * 40 + "\n"
    assert sum(command.startswith("COMPOSE_UP") for command in commands) == 1
    assert commands.count("WAIT") == 1


def test_remote_startup_failure_restores_snapshot_before_previous_image(tmp_path):
    result, commands = _run_remote_deploy_fixture(tmp_path, "startup-failure")

    assert result.returncode != 0
    assert commands.count("STATE_RESTORE") == 1
    assert sum(command.startswith("COMPOSE_UP") for command in commands) == 2
    assert commands[-2:] == [PREVIOUS_START, "WAIT"]


def test_rollback_starts_previous_image_with_previous_compose_after_bad_command(tmp_path):
    result, commands = _run_remote_deploy_fixture(tmp_path, "invalid-command")

    assert result.returncode != 0
    assert f"CONFIG_CHECK config={BROKEN_COMPOSE} live={PREVIOUS_COMPOSE}" in commands
    assert commands[-5:] == [
        f"COMPOSE_UP image=tg-jira-tasks-bot:{'a' * 40} config={BROKEN_COMPOSE}",
        "CONTAINER_REMOVE",
        "STATE_RESTORE",
        PREVIOUS_START,
        "WAIT",
    ]
    remote = tmp_path / "remote"
    assert (remote / "docker-compose.nc.yml").read_text() == PREVIOUS_COMPOSE + "\n"


@pytest.mark.parametrize("scenario", ["previous-state-path", "candidate-state-path"])
def test_deploy_rejects_nonstandard_state_path_before_stopping_bot(tmp_path, scenario):
    result, commands = _run_remote_deploy_fixture(tmp_path, scenario)

    assert result.returncode != 0
    assert "STATE_FILE" in result.stdout + result.stderr
    assert not any(command.startswith(("COMPOSE_STOP", "COMPOSE_UP", "STATE_")) for command in commands)
    assert "CONTAINER_REMOVE" not in commands
    assert (tmp_path / "remote" / "docker-compose.nc.yml").read_text() == PREVIOUS_COMPOSE + "\n"


def test_remote_backup_failure_restarts_old_image_without_restore(tmp_path):
    result, commands = _run_remote_deploy_fixture(tmp_path, "backup-failure")

    assert result.returncode != 0
    assert commands.count("STATE_BACKUP") == 1
    assert commands.count("STATE_RESTORE") == 0
    assert commands.count(PREVIOUS_START) == 1
    assert "leaving the untouched state in place" in result.stderr


def test_signal_after_stop_restarts_previous_image_without_restoring_partial_snapshot(tmp_path):
    result, commands = _run_remote_deploy_fixture(tmp_path, "term-after-stop")

    assert result.returncode != 0
    assert commands[-4:] == [
        f"COMPOSE_STOP config={PREVIOUS_COMPOSE}", "CONTAINER_REMOVE", PREVIOUS_START, "WAIT"
    ]
    assert not any(command.startswith("STATE_") for command in commands)
    assert "leaving the untouched state in place" in result.stderr


@pytest.mark.parametrize("scenario", ["hup-before-publish", "hup-after-publish"])
def test_signal_during_compose_rename_restores_previous_configuration(tmp_path, scenario):
    result, commands = _run_remote_deploy_fixture(tmp_path, scenario)

    assert result.returncode != 0
    assert commands[-5:] == [
        "STATE_BACKUP", "CONTAINER_REMOVE", "STATE_RESTORE", PREVIOUS_START, "WAIT"
    ]
    assert (tmp_path / "remote" / "docker-compose.nc.yml").read_text() == PREVIOUS_COMPOSE + "\n"


def test_second_signal_does_not_interrupt_rollback_or_release_lock(tmp_path):
    result, commands = _run_remote_deploy_fixture(tmp_path, "term-during-readiness")

    assert result.returncode != 0
    assert "ROLLBACK_WITHOUT_LOCK" not in commands
    assert commands[-5:] == ["WAIT", "CONTAINER_REMOVE", "STATE_RESTORE", PREVIOUS_START, "WAIT"]
    assert (tmp_path / "remote" / "docker-compose.nc.yml").read_text() == PREVIOUS_COMPOSE + "\n"


def test_remote_restore_failure_keeps_previous_image_stopped(tmp_path):
    result, commands = _run_remote_deploy_fixture(tmp_path, "restore-failure")

    assert result.returncode != 0
    assert commands.count("STATE_RESTORE") == 1
    assert sum(command.startswith("COMPOSE_UP") for command in commands) == 1
    assert "refusing to start the previous image" in result.stderr


@pytest.mark.parametrize("scenario", ["remove-running", "remove-running-signal", "remove-unknown"])
def test_rollback_does_not_touch_state_without_proof_candidate_is_gone(tmp_path, scenario):
    result, commands = _run_remote_deploy_fixture(tmp_path, scenario)

    assert result.returncode != 0
    assert commands[-1] == "CONTAINER_REMOVE"
    assert "STATE_RESTORE" not in commands
    assert "Cannot confirm candidate container is absent" in result.stderr
    assert PREVIOUS_START not in commands


def test_rollback_restores_if_failed_removal_left_no_candidate(tmp_path):
    result, commands = _run_remote_deploy_fixture(tmp_path, "remove-absent")

    assert result.returncode != 0
    assert commands[-4:] == [
        "CONTAINER_REMOVE", "STATE_RESTORE", PREVIOUS_START, "WAIT"
    ]


def test_concurrent_deploy_cannot_build_or_switch_during_readiness_and_rollback(tmp_path):
    result, commands = _run_remote_deploy_fixture(tmp_path, "concurrent")

    assert result.returncode != 0
    contender_error = (tmp_path / "contender.stderr").read_text()
    assert "Another deployment holds the deploy lock" in contender_error
    assert sum(command.startswith("BUILD ") for command in commands) == 1
    assert "ROLLBACK_WITHOUT_LOCK" not in commands
    assert commands.count(f"COMPOSE_STOP config={PREVIOUS_COMPOSE}") == 1
    remote = tmp_path / "remote"
    assert commands[-3:] == ["STATE_RESTORE", PREVIOUS_START, "WAIT"]
    assert not (remote / (".release-" + "2" * 32)).exists()
    assert (remote / "docker-compose.nc.yml").read_text() == PREVIOUS_COMPOSE + "\n"


def test_startup_wait_does_not_read_logs_for_an_exited_container():
    clock = Clock()

    def docker(*args, timeout):
        assert args == INSPECT_BOT
        return f"fixture-id {STARTED_AT} exited 0"

    assert not startup.wait_for_startup(
        "bot", 10, 2, docker=docker, monotonic=clock.monotonic, sleep=clock.sleep
    )


@pytest.mark.parametrize(
    ("scenario", "error"),
    [
        ("compose-ps-failure", "could not query bot service containers"),
        ("multiple", "more than one bot service container exists"),
        ("missing-volume", "expected bot state volume is unavailable"),
        ("wrong-mount", "bot state volume mount is not the expected named volume"),
        ("no-container", None),
        ("mounted", None),
    ],
)
def test_preflight_checks_compose_and_existing_volume(tmp_path, scenario, error):
    remote = tmp_path / "remote"
    remote.mkdir()
    (remote / "runtime.env").touch()
    (remote / "docker-compose.nc.yml").touch()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    log = tmp_path / "commands.log"
    docker = fake_bin / "docker"
    docker.write_text(
        """#!/usr/bin/env bash
set -eu
echo "$*" >> "$FAKE_LOG"
case "$*" in
  'compose config --quiet') ;;
  'compose ps -aq bot')
    case "$SCENARIO" in
      compose-ps-failure) exit 1 ;;
      multiple) printf 'first\\nsecond\\n' ;;
      wrong-mount|mounted) echo fixture-id ;;
    esac
    ;;
  'volume inspect tg_jira_bot_data') [[ "$SCENARIO" != missing-volume ]] ;;
  'inspect tg-jira-bot') [[ "$SCENARIO" == wrong-mount || "$SCENARIO" == mounted ]] ;;
  'inspect --format '*)
    if [[ "$SCENARIO" == mounted ]]; then echo tg_jira_bot_data; else echo other_volume; fi
    ;;
  *) exit 2 ;;
esac
"""
    )
    docker.chmod(0o755)
    env = os.environ.copy()
    env.update(PATH=f"{fake_bin}:{env['PATH']}", DEPLOY_REMOTE=str(remote),
               FAKE_LOG=str(log), SCENARIO=scenario)

    result = subprocess.run(
        ["bash", ROOT / "scripts/deploy-preflight.sh"],
        env=env,
        text=True,
        capture_output=True,
        timeout=2,
    )

    expected_calls = ["compose config --quiet", "compose ps -aq bot"]
    if scenario not in {"compose-ps-failure", "multiple"}:
        expected_calls.append("volume inspect tg_jira_bot_data")
    assert log.read_text().splitlines()[:len(expected_calls)] == expected_calls
    if error is None:
        assert result.returncode == 0
        assert "Preflight passed" in result.stdout
    else:
        assert result.returncode == 1
        assert error in result.stderr


def test_production_defaults_use_new_host_sudo_and_existing_state():
    assert deploy.DEFAULT_HOST == "nc-bot-01"
    assert deploy.DEFAULT_DESTINATION == "nc-bot-01:/srv/tg-jira-bot/"
    assert "StrictHostKeyChecking=yes" in deploy.DEFAULT_RSYNC_SHELL
    assert "docker-compose.nc.yml" in deploy.DEPLOY_PATHS
    command = deploy.rsync_command(Path("/synthetic"), deploy.DEFAULT_DESTINATION, dry_run=True)
    assert "--rsync-path=sudo -n rsync" in command
    assert {"--no-perms", "--no-owner", "--no-group"} <= set(command)
    preflight = (ROOT / "scripts/deploy-preflight.sh").read_text()
    assert "volume=tg_jira_bot_data" in preflight
    assert "$remote/runtime.env" in preflight
    assert "143.110.233.82" not in preflight


def test_remote_body_elevates_ops_without_changing_payload(tmp_path):
    source = tmp_path / "source.sh"
    source.write_text("set -eu\necho synthetic\n")
    wrapper = deploy.elevated_body(source, tmp_path / "wrapper.sh")
    assert "exec sudo -n bash" in wrapper.read_text()
    assert source.read_text() in wrapper.read_text()
