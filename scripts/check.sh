#!/usr/bin/env bash
# Все проверки проекта. Запускается локально перед каждым пушем и слиянием в main:
# CI на GitHub нет. Хук .githooks/pre-push вызывает этот скрипт сам при пуше в main.
#
#   ./scripts/check.sh            все проверки
#   ./scripts/check.sh --fast     без lock-файлов, тестов отказов, pip-audit и gitleaks
#
# Нужны Docker (test_db, test_redis, lock.sh, audit.sh) и gitleaks (brew install gitleaks).
set -euo pipefail

cd "$(dirname "$0")/.."

if [ -d .venv ]; then
  export PATH="$PWD/.venv/bin:$PATH"
fi

fast=false
if [ "${1:-}" = "--fast" ]; then
  fast=true
fi

step() { printf '\n==> %s\n' "$1"; }

if ! $fast; then
  step "Lock-файлы совпадают с requirements*.in"
  before=$(shasum requirements.txt requirements-dev.txt)
  ./scripts/lock.sh
  if [ "$before" != "$(shasum requirements.txt requirements-dev.txt)" ]; then
    echo "requirements*.txt пересобраны и изменились: проверьте и закоммитьте их." >&2
    exit 1
  fi
fi

step "ruff format"
ruff format --check .

step "ruff check"
ruff check .

step "mypy"
mypy .

step "pytest"
if ! docker compose up -d --wait test_db test_redis test_minio > /dev/null 2>&1; then
  echo "Не запустились test_db, test_redis и test_minio: docker compose up -d test_db test_redis test_minio" >&2
  exit 1
fi
pytest -q

if ! $fast; then
  step "Тесты отказов (таблица в reports/failure-tests.md)"
  pytest -q -m "failures or scenario" --scenario-report reports/failure-tests.md

  step "pip-audit"
  ./scripts/audit.sh

  step "gitleaks"
  if ! command -v gitleaks > /dev/null 2>&1; then
    echo "gitleaks не установлен: brew install gitleaks" >&2
    exit 1
  fi
  # Известные старые находки перечислены в .gitleaksignore.
  gitleaks git --no-banner --redact .
fi

printf '\nВсе проверки пройдены.\n'
