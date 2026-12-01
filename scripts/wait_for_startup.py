#!/usr/bin/env python3
"""Wait for the current container start to reach aiogram polling."""

from __future__ import annotations

import argparse
import subprocess
import time
from collections.abc import Callable

POLLING_MARKER = "Run polling for bot"
INSPECT_FORMAT = "{{.Id}} {{.State.StartedAt}} {{.State.Status}} {{.RestartCount}}"


def _docker(*args: str, timeout: float) -> str:
    # Docker returns container stdout/stderr as separate client streams. Python
    # logging and aiogram normally write the polling marker to stderr.
    stderr = subprocess.STDOUT if args and args[0] == "logs" else subprocess.DEVNULL
    result = subprocess.run(
        ["docker", *args],
        check=True,
        stdout=subprocess.PIPE,
        stderr=stderr,
        text=True,
        timeout=timeout,
    )
    return result.stdout


def wait_for_startup(
    container: str,
    timeout: float,
    interval: float = 2.0,
    *,
    docker: Callable[..., str] = _docker,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    deadline = monotonic() + timeout

    def run(*args: str) -> str:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(args, timeout)
        return docker(*args, timeout=remaining)

    def inspect() -> tuple[str, str, str, int]:
        container_id, started_at, status, restarts = run(
            "inspect", "--format", INSPECT_FORMAT, container
        ).split()
        return container_id, started_at, status, int(restarts)

    try:
        initial = inspect()
        container_id, started_at, status, restarts = initial
        if status != "running" or restarts != 0:
            return False

        while True:
            logs = run("logs", "--since", started_at, container_id)
            if POLLING_MARKER in logs:
                # The name may now resolve to another container, or this one may
                # have restarted or exited while Docker was returning the logs.
                return inspect() == initial and monotonic() < deadline

            remaining = deadline - monotonic()
            if remaining <= 0:
                return False
            sleep(min(interval, remaining))
            if inspect() != initial:
                return False
    except subprocess.TimeoutExpired:
        return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("container")
    parser.add_argument("--timeout", type=float, default=90)
    parser.add_argument("--interval", type=float, default=2)
    args = parser.parse_args()

    try:
        ready = wait_for_startup(args.container, args.timeout, args.interval)
    except (OSError, subprocess.CalledProcessError, ValueError):
        ready = False

    if ready:
        print(f"{args.container}: current start reached polling")
        return 0
    print(f"{args.container}: startup failed or timed out before polling")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
