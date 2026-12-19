#!/usr/bin/env bash
# Run the backend tests against a SEPARATE database (app_test), so your real
# data in the "app" database is never touched.
#
# Why: the template's tests delete ALL users when they finish (see
# backend/tests/conftest.py). That is fine in CI, where the database is thrown
# away anyway, but on a laptop it would wipe your real users and items.
#
# Do NOT use scripts/test.sh or scripts/test-local.sh: both run
# "docker compose down -v", which deletes the real database volume.
#
# Usage (from the demo-app folder, with the stack running):
#   bash scripts/test-safe.sh                 # run all tests
#   bash scripts/test-safe.sh -k metrics      # extra args go to pytest

set -euo pipefail

cd "$(dirname "$0")/.."

# Load POSTGRES_PASSWORD from .env
set -a
# shellcheck disable=SC1091
. ./.env
set +a

TEST_DB="app_test"
TEST_DATABASE_URL="postgresql://postgres:${POSTGRES_PASSWORD}@db:5432/${TEST_DB}"
# Redis has 16 numbered databases (0-15). The app uses 0; tests use 1, so test
# keys never mix with the real cache and tests may wipe theirs freely.
TEST_REDIS_URL="redis://redis:6379/1"

# 0. Rebuild the backend image so tests run against the CURRENT code.
#    The image is a snapshot taken at build time; without this, new or changed
#    files on disk would not be inside the container. Docker reuses cached
#    layers, so this is fast when only Python files changed.
docker compose build -q backend

# Make sure Redis is running (tests use it; --no-deps below won't start it).
docker compose up -d --wait redis

# 1. Create the test database if it does not exist yet.
if ! docker compose exec -T db psql -U postgres -tAc \
    "SELECT 1 FROM pg_database WHERE datname='${TEST_DB}'" | grep -q 1; then
  echo "Creating database ${TEST_DB}"
  docker compose exec -T db psql -U postgres -c "CREATE DATABASE ${TEST_DB};"
fi

# 2 + 3. In a throwaway backend container that points at app_test:
#   - bring its tables up to date (alembic upgrade head)
#   - run pytest
# The tests folder is mounted in, because it is not baked into the image.
# LOG_FILE points at /tmp inside this throwaway container: "compose run" also
# applies the ./logs mount, and test requests must never end up in the real
# demo-app/logs/app.log (the agent would read them as real incidents).
# "run --rm" starts a separate container, so the running app is not affected.
#
# Windows/Git Bash note: Git Bash silently rewrites paths like /app/... into
# C:/Program Files/Git/app/..., which breaks the volume mount. MSYS_NO_PATHCONV
# turns that off, and "pwd -W" gives the Windows form of the current folder.
HOST_DIR="$(pwd -W 2>/dev/null || pwd)"
MSYS_NO_PATHCONV=1 docker compose run --rm --no-deps \
  -e DATABASE_URL="${TEST_DATABASE_URL}" \
  -e FASTAPI_ENV=development \
  -e LOG_FILE=/tmp/test-app.log \
  -e REDIS_URL="${TEST_REDIS_URL}" \
  -v "${HOST_DIR}/backend/tests:/app/backend/tests" \
  backend \
  bash -c "alembic upgrade head && python -m pytest tests/ -q -p no:cacheprovider $*"
