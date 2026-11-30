#!/bin/sh
# A practice restore of a backup set, with Docker (docs/deployment.md, "Practicing a
# restore"): the set is installed into a throwaway scratch volume as a restore installs it
# and checked there, a one-off container of the matching Navidrome image is started on that
# volume alone, without a network, and the practice asks it as each account. Nothing of the
# installation is changed; the scratch volume and the container are removed at the end
# (and, after a practice killed outright, at the start of the next one).
#
#   ./practice-restore.sh shijhon-backup-20261127T030000Z
#
# Run it in packaging/, where Compose finds its files and .env. Exit status 0: completed;
# 3: checked the files only; 1: failed.
set -eu

name=${1:-}
case $name in
  shijhon-backup-*) ;;
  *) echo "usage: $0 SET-NAME (a folder shijhon-backup-... in the backups volume)" >&2; exit 2 ;;
esac
case $name in
  */* | *..*) echo "$0: name the set's folder, not a path" >&2; exit 2 ;;
esac

image=$(docker compose config --images navidrome | head -n 1)
if [ -z "$image" ]; then
  echo "$0: Compose names no Navidrome image here (run it in packaging/)" >&2
  exit 1
fi
label=shijhon-practice
scratch="shijhon-practice-$(date +%s)-$$"
started=""

cleanup() {
  if [ -n "$started" ]; then
    docker stop "$scratch" >/dev/null 2>&1 || true
  fi
  docker volume rm "$scratch" >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM

# What an earlier practice that was killed outright left (its trap did not run).
for old in $(docker ps -q --filter "label=$label"); do
  docker stop "$old" >/dev/null 2>&1 || true
done
for old in $(docker volume ls -q --filter "label=$label"); do
  docker volume rm "$old" >/dev/null 2>&1 || true
done

# The user the backup job runs as (PUID:PGID): the scratch volume is given to it.
uid=$(docker compose run --rm --no-deps --entrypoint id backup -u | tr -d '\r')
gid=$(docker compose run --rm --no-deps --entrypoint id backup -g | tr -d '\r')
docker volume create --label "$label" "$scratch" >/dev/null
# A new volume belongs to root: given to that user by a one-off container that can do that
# alone (no network, only the capability to change an owner).
docker run --rm --network none --user 0:0 --cap-drop ALL --cap-add CHOWN \
  --security-opt no-new-privileges:true --entrypoint chown -v "$scratch:/scratch" \
  "$image" "$uid:$gid" /scratch

status=0
docker compose run --rm --no-deps -v "$scratch:/scratch" backup \
  --config /config/shijhon.toml practice-restore "/backups/$name" --prepare /scratch/copy \
  || status=$?
if [ "$status" -ne 3 ]; then
  exit "$status"
fi

# The installation's key for Navidrome's passwords, when it has one of its own.
key=""
if [ -n "${ND_PASSWORDENCRYPTIONKEY:-}" ]; then
  key="-e ND_PASSWORDENCRYPTIONKEY"
fi
# shellcheck disable=SC2086  # (key: no word or one option and its name)
docker run -d --rm --name "$scratch" --label "$label" --network none --user "$uid:$gid" \
  --read-only --cap-drop ALL --security-opt no-new-privileges:true --tmpfs /tmp \
  -v "$scratch:/scratch" $key \
  -e ND_DATAFOLDER=/scratch/copy/navidrome -e ND_MUSICFOLDER=/scratch/copy/music \
  -e ND_CACHEFOLDER=/scratch/cache -e ND_ADDRESS=unix:/scratch/nd.sock \
  -e ND_EXTAUTH_TRUSTEDSOURCES=@ -e ND_EXTAUTH_USERHEADER=Remote-User \
  -e ND_LOGLEVEL=error -e ND_ENABLEINSIGHTSCOLLECTOR=false \
  -e ND_ENABLEEXTERNALSERVICES=false -e ND_ENABLEARTWORKPRECACHE=false \
  -e ND_ENABLEGRAVATAR=false -e ND_PLUGINS_ENABLED=false -e ND_SCANNER_SCHEDULE=0 \
  -e ND_SCANNER_SCANONSTARTUP=false -e ND_SCANNER_WATCHERWAIT=0 -e ND_ENABLESHARING=false \
  -e ND_JELLYFIN_ENABLED=false -e ND_BACKUP_SCHEDULE= \
  "$image" >/dev/null
started=1

docker compose run --rm --no-deps -v "$scratch:/scratch" backup \
  --config /config/shijhon.toml practice-restore --ask /scratch/copy --socket /scratch/nd.sock
