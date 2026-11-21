#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="${SCRIPT_DIR}/.venv"
PYTHON_BIN="${PYTHON:-python3}"
QUIET_BOOTSTRAP="${CODETTE_QUIET_BOOTSTRAP:-0}"
BOOTSTRAP_LOG=""

run_bootstrap_step() {
  if [[ "${QUIET_BOOTSTRAP}" == "1" ]]; then
    # shellcheck disable=SC2068
    "$@" >>"${BOOTSTRAP_LOG}" 2>&1
  else
    # shellcheck disable=SC2068
    "$@"
  fi
}

if [[ "${QUIET_BOOTSTRAP}" == "1" ]]; then
  BOOTSTRAP_LOG="$(mktemp "${TMPDIR:-/tmp}/codette-bootstrap.XXXXXX")"
fi

if [[ ! -d "${VENV_DIR}" ]]; then
  if ! run_bootstrap_step "${PYTHON_BIN}" -m venv "${VENV_DIR}"; then
    echo "codette bootstrap failed while creating virtualenv; see ${BOOTSTRAP_LOG}" >&2
    exit 1
  fi
fi

# shellcheck source=/dev/null
source "${VENV_DIR}/bin/activate"

export PIP_DISABLE_PIP_VERSION_CHECK=1

if ! run_bootstrap_step python -m pip install --upgrade pip; then
  echo "codette bootstrap failed while upgrading pip; see ${BOOTSTRAP_LOG}" >&2
  exit 1
fi
if ! run_bootstrap_step python -m pip install -r "${SCRIPT_DIR}/requirements.txt"; then
  echo "codette bootstrap failed while installing requirements; see ${BOOTSTRAP_LOG}" >&2
  exit 1
fi
if ! run_bootstrap_step python -m pip install -e "${SCRIPT_DIR}"; then
  echo "codette bootstrap failed while installing codette; see ${BOOTSTRAP_LOG}" >&2
  exit 1
fi

# The account helpers are submodules; fetch them if this checkout was cloned without them.
if [[ -e "${SCRIPT_DIR}/.git" ]] && {
  [[ ! -f "${SCRIPT_DIR}/helpers/codex-account/bin/account" ]] ||
    [[ ! -f "${SCRIPT_DIR}/helpers/claude-account/bin/account" ]]
}; then
  if ! run_bootstrap_step git -C "${SCRIPT_DIR}" submodule update --init; then
    echo "codette bootstrap could not fetch the account helpers (git submodule update --init)" >&2
  fi
fi

exec codette "$@"
