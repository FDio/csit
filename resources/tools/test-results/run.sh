#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
if (( $# != 0 )); then
    echo "Usage: ./run.sh (use test_results.py for options)" >&2
    exit 2
fi

if [[ ! -x .venv/bin/python || ! -f .venv/bin/activate ]] ||
    ! .venv/bin/python -c 'import sys; assert sys.version_info >= (3, 10)' ||
    ! .venv/bin/python -m pip --version >/dev/null 2>&1 ||
    ! (source .venv/bin/activate && [[ ${VIRTUAL_ENV:-} -ef .venv ]]); then
    if [[ -L .venv ]]; then
        unlink .venv
    fi
    python3 -m venv --clear .venv
fi
source .venv/bin/activate
if ! .venv/bin/python -c 'import openpyxl; assert (3, 1) <= tuple(map(int, openpyxl.__version__.split(".")[:2])) < (4,)' >/dev/null 2>&1; then
    .venv/bin/python -m pip install --disable-pip-version-check -r requirements.txt
fi
exec .venv/bin/python test_results.py
