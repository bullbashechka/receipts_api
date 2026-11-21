#!/usr/bin/env bash
# Пересобирает requirements.txt и requirements-dev.txt из requirements*.in.
#
# Сборка идёт внутри образа python:3.12-slim (как в Dockerfile и CI), поэтому
# результат не зависит от ОС и версии Python на машине разработчика.
# Нужен только Docker.
#
#   ./scripts/lock.sh             добавить недостающее, закреплённые версии не трогать
#   ./scripts/lock.sh --upgrade   обновить все версии до последних допустимых
set -euo pipefail

PYTHON_IMAGE="python:3.12-slim"
PIP_TOOLS_VERSION="7.7.0"

cd "$(dirname "$0")/.."

# /tmp в памяти: ничего не пишется на диск Docker и не остаётся кэша между запусками.
docker run --rm -i \
  --user "$(id -u):$(id -g)" \
  --tmpfs /tmp:exec,size=1g \
  -e HOME=/tmp \
  -e PIP_CACHE_DIR=/tmp/pip-cache \
  -e PYTHONPATH=/tmp/pip-tools \
  -e PIP_TOOLS_VERSION="$PIP_TOOLS_VERSION" \
  -v "$PWD:/work" \
  -w /work \
  "$PYTHON_IMAGE" sh -s -- "$@" <<'EOF'
set -eu
pip install --quiet --disable-pip-version-check --target /tmp/pip-tools \
  "pip-tools==${PIP_TOOLS_VERSION}"
# Сначала приложение: requirements-dev.in использует его как ограничение версий.
for name in requirements requirements-dev; do
  python -m piptools compile --quiet --generate-hashes --strip-extras --allow-unsafe \
    "$@" --output-file="${name}.txt" "${name}.in"
done
EOF
