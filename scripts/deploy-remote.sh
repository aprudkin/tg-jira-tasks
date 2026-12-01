#!/usr/bin/env bash
set -Eeuo pipefail

remote=${DEPLOY_REMOTE:-/srv/tg-jira-bot}
export COMPOSE_FILE=docker-compose.nc.yml
container=tg-jira-bot
volume=tg_jira_bot_data
wait_timeout=${DEPLOY_WAIT_TIMEOUT:-90}
new_image=''
old_image=''
backup_dir=''
switch_started=0
compose_switch_started=0
snapshot_ready=0
builder=''
release=''
cleanup() {
  if [[ -n "$builder" ]]; then docker buildx rm "$builder" >/dev/null 2>&1 || true; fi
  if [[ -n "$release" ]]; then rm -rf -- "$release" || true; fi
}
trap cleanup EXIT

bot_container_ids() {
  docker container ls --all --filter "name=^/${container}$" --format '{{.ID}}'
}

check_previous_state_file() {
  local mismatch
  # Settings keys are case-insensitive. Inspect emits only a marker, never env values.
  mismatch=$(docker inspect --format \
    '{{range .Config.Env}}{{if eq (lower (index (split . "=") 0)) "state_file"}}{{if ne (slice . 11) "/app/data/sync_state.json"}}unsupported{{end}}{{end}}{{end}}' "$1")
  if [[ -n "$mismatch" ]]; then
    echo 'Existing bot STATE_FILE does not use the production snapshot path; refusing to stop it' >&2
    exit 1
  fi
}

restore_state() {
  docker run --rm --network none --user 0 \
    -v "$volume:/data" -v "$backup_dir:/backup:ro" \
    --entrypoint python "$new_image" \
    -m bot.state_snapshot restore /data/sync_state.json /backup \
    || return 1
  docker run --rm --network none --user 0 -v "$volume:/data" \
    --entrypoint sh "$new_image" -ceu 'chown -R 10001:10001 /data'
}

rollback() {
  trap - ERR
  set +e
  echo 'Deployment failed during the bot switch; attempting rollback' >&2
  if ! docker rm -f "$container" >/dev/null 2>&1; then
    local remaining
    if ! remaining=$(bot_container_ids) \
      || [[ -n "$remaining" ]]; then
      echo 'Cannot confirm candidate container is absent; refusing to restore state or start the previous image' >&2
      exit 1
    fi
  fi

  if ((compose_switch_started)); then
    if ! cp -p -- "$backup_dir/$COMPOSE_FILE" "$release/.compose-rollback" \
      || ! mv -fT -- "$release/.compose-rollback" "$COMPOSE_FILE"; then
      echo 'Could not restore the previous Compose configuration; refusing to restart the bot' >&2
      exit 1
    fi
  fi

  restore_status=0
  if ((snapshot_ready)); then
    restore_state || restore_status=$?
  else
    # Backup reads the volume through a read-only mount. If it failed, production
    # state was not modified yet and must be left untouched.
    echo 'No complete rollback snapshot; leaving the untouched state in place' >&2
  fi

  start_status=1
  if ((restore_status != 0)); then
    echo 'State restore failed; refusing to start the previous image on uncertain state' >&2
  elif [[ -n "$old_image" ]]; then
    BOT_IMAGE="$old_image" docker compose up -d --no-deps --no-build --force-recreate bot
    start_status=$?
    if ((start_status == 0)); then
      python3 "$release/scripts/wait_for_startup.py" "$container" --timeout "$wait_timeout"
      start_status=$?
    fi
  else
    echo 'No previous bot image existed; automatic image rollback is unavailable' >&2
  fi

  if ((restore_status != 0 || start_status != 0)); then
    echo 'Automatic rollback did not complete; the bot remains stopped or unhealthy' >&2
  else
    echo 'Previous image and Compose configuration restored; duplicate events remain possible under at-least-once delivery' >&2
  fi
  exit 1
}

on_error() {
  trap '' HUP TERM
  if ((switch_started)); then
    rollback
  fi
  exit 1
}

main() {
  local attempt=${1:-}
  [[ "$attempt" =~ ^[0-9a-f]{32}$ ]] \
    || { echo 'Invalid deployment attempt identifier' >&2; exit 1; }
  cd "$remote"
  [[ -d ".release-$attempt" && ! -L ".release-$attempt" ]] \
    || { echo 'Deployment release directory is missing or invalid' >&2; exit 1; }
  release="$PWD/.release-$attempt"

  # Hold the same host lock through build, readiness and any rollback.
  local lock_fd
  exec {lock_fd}>.deploy.lock
  flock -n "$lock_fd" || { echo 'Another deployment holds the deploy lock (or it is unavailable)' >&2; exit 1; }

  revision=$(tr -d '\n' < "$release/.deploy-revision")
  [[ "$revision" =~ ^[0-9a-f]{40}$ ]] \
    || { echo 'Invalid deployment revision metadata' >&2; exit 1; }
  new_image="tg-jira-tasks-bot:${revision}"
  local previous_container
  previous_container=$(bot_container_ids)
  if [[ -n "$previous_container" ]]; then
    check_previous_state_file "$previous_container"
    old_image=$(docker inspect --format '{{.Image}}' "$previous_container")
  fi

  builder="tg-jira-deploy-${revision:0:12}-$$"
  docker buildx create --name "$builder" --driver docker-container \
    --driver-opt network=example-bot-build --driver-opt memory=2g \
    --driver-opt cpu-quota=200000 --bootstrap >/dev/null
  docker buildx build --builder "$builder" --load -t "$new_image" "$release"

  # Use the candidate's effective environment without replacing the live Compose file.
  BOT_IMAGE="$new_image" docker compose --project-directory "$PWD" \
    -f "$release/$COMPOSE_FILE" run --rm --no-deps --entrypoint python bot -m bot.config_check

  backup_dir="$remote/backups/${revision}-$(date -u +%Y%m%dT%H%M%SZ)-${attempt}"
  mkdir -p "$backup_dir"
  chmod 700 "$remote/backups" "$backup_dir"
  cp -p -- "$COMPOSE_FILE" "$backup_dir/$COMPOSE_FILE"
  trap on_error ERR HUP TERM

  # Stop exactly the bot service before taking the rollback snapshot. Other services are untouched.
  # Arm rollback before Docker can stop the bot, even if its client is interrupted.
  switch_started=1
  docker compose stop bot

  docker run --rm --network none --user 0 \
    -v "$volume:/data:ro" -v "$backup_dir:/backup" \
    --entrypoint python "$new_image" \
    -m bot.state_snapshot backup /data/sync_state.json /backup
  snapshot_ready=1

  # Validate only a temporary copy: compatibility checks never migrate production state.
  docker run --rm --network none --user 0 --env-file runtime.env \
    -e STATE_FILE=/tmp/state/sync_state.json \
    -v "$volume:/source:ro" --entrypoint sh "$new_image" -ceu '
      mkdir -p /tmp/state
      if test -f /source/sync_state.json; then
        cp /source/sync_state.json /tmp/state/sync_state.json
      fi
      python -m bot.state_check
    '

  # One-time migration is constrained to the dedicated bot_data volume.
  docker run --rm --network none --user 0 -v "$volume:/app/data" \
    --entrypoint sh "$new_image" -ceu 'chown -R 10001:10001 /app/data'

  # Prove the runtime UID can read state and atomically create files in its directory.
  docker run --rm --network none --user 10001:10001 -v "$volume:/app/data" \
    --entrypoint sh "$new_image" -ceu '
      test ! -f /app/data/sync_state.json || test -r /app/data/sync_state.json
      probe=$(mktemp /app/data/.deploy-write.XXXXXX)
      rm -f "$probe"
    '

  # A signal may arrive after the rename has taken effect but before mv returns.
  compose_switch_started=1
  mv -fT -- "$release/$COMPOSE_FILE" "$COMPOSE_FILE"
  BOT_IMAGE="$new_image" docker compose up -d --no-deps --no-build --force-recreate bot
  python3 "$release/scripts/wait_for_startup.py" "$container" --timeout "$wait_timeout"

  mapfile -t running < <(docker ps --filter "name=^/${container}$" --format '{{.ID}}')
  ((${#running[@]} == 1)) || { echo 'Singleton polling check failed' >&2; false; }
  runtime_user=$(docker inspect --format '{{.Config.User}}' "$container")
  [[ "$runtime_user" == '10001:10001' ]] \
    || { echo 'Non-root runtime check failed' >&2; false; }

  trap - ERR HUP TERM
  printf 'Deployment succeeded: committed image is polling as one container; rollback state is %s\n' "$backup_dir"
}

if [[ ${DEPLOY_REMOTE_LIB_ONLY:-0} != 1 ]]; then
  main "$@"
fi
