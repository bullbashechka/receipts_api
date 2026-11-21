#!/usr/bin/env bash
# Проверяет закреплённые зависимости (requirements-dev.txt) на известные уязвимости.
#
# Если уязвимость нельзя исправить обновлением (исправленной версии ещё нет), её
# номер вносится в pip-audit-ignore.txt вместе с причиной и датой пересмотра.
# Формат строки: «<номер>  # причина, пересмотреть до <дата>». Без записи там проверка падает.
#
# В CI pip-audit ставится напрямую. Локально, если его нет, скрипт запустит его в Docker.
set -euo pipefail

PIP_AUDIT_VERSION="2.10.1"
PYTHON_IMAGE="python:3.12-slim"

cd "$(dirname "$0")/.."

args=(--requirement requirements-dev.txt --require-hashes --disable-pip)
if [ -f pip-audit-ignore.txt ]; then
  while read -r id _; do
    case "$id" in
      '' | '#'*) continue ;;
    esac
    args+=(--ignore-vuln "$id")
  done < pip-audit-ignore.txt
fi

if command -v pip-audit > /dev/null 2>&1; then
  exec pip-audit "${args[@]}"
fi

# /tmp в памяти: ничего не пишется на диск Docker.
docker run --rm -i \
  --user "$(id -u):$(id -g)" \
  --tmpfs /tmp:exec,size=1g \
  -e HOME=/tmp \
  -e PIP_CACHE_DIR=/tmp/pip-cache \
  -e PYTHONPATH=/tmp/pip-audit \
  -e PIP_AUDIT_VERSION="$PIP_AUDIT_VERSION" \
  -v "$PWD:/work:ro" \
  -w /work \
  "$PYTHON_IMAGE" sh -s -- "${args[@]}" <<'EOF'
set -eu
pip install --quiet --disable-pip-version-check --target /tmp/pip-audit \
  "pip-audit==${PIP_AUDIT_VERSION}"
exec python -m pip_audit "$@"
EOF
