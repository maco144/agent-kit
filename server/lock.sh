#!/bin/sh
# Rewrite the pinned requirements files from pyproject.toml. Needs uv and Python 3.11+.
#   ./lock.sh             after a change in pyproject.toml: other pins stay as they are
#   ./lock.sh --upgrade   move every pin to the newest allowed version
# A version is allowed once it has been on PyPI for 7 days.
set -eu
cd "$(dirname "$0")"

export UV_EXCLUDE_NEWER="7 days"
export UV_CUSTOM_COMPILE_COMMAND="./lock.sh"

compile() {
  uv pip compile --quiet --universal --python-version 3.11 --generate-hashes "$@"
}

build_requires() {
  python3 -c 'import tomllib; print(*tomllib.load(open("pyproject.toml", "rb"))["build-system"]["requires"], sep="\n")'
}

# What the image runs, what builds the app's wheel, and what CI and development use
# (hatchling needs editables for "pip install -e").
compile pyproject.toml -o requirements.txt "$@"
build_requires | compile - -o requirements-build.txt "$@"
{ build_requires; echo editables; } | compile pyproject.toml - --extra dev \
  -c requirements.txt -c requirements-build.txt -o requirements-dev.txt "$@"
