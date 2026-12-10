#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DESKTOP_DIR="${ROOT_DIR}/desktop"
INSTALL_DIR="${MIRRORORDER_INSTALL_DIR:-/Applications}"
APP_NAME="${MIRRORORDER_APP_NAME:-镜序.app}"
SIGN_IDENTITY="${MIRRORORDER_SIGN_IDENTITY:--}"
DRY_RUN=0
SKIP_BUILD=0
NO_INSTALL=0
SOURCE_APP=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --skip-build)
      SKIP_BUILD=1
      shift
      ;;
    --no-install)
      NO_INSTALL=1
      shift
      ;;
    --sign-identity)
      SIGN_IDENTITY="${2:-}"
      shift 2
      ;;
    --source-app)
      SOURCE_APP="${2:-}"
      shift 2
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

if [[ "$(uname -s)" != "Darwin" ]]; then
  echo "This script only supports macOS (Darwin)." >&2
  exit 1
fi

STAGING_DIR=""
BACKUP_DIR=""
TARGET_APP="${INSTALL_DIR}/${APP_NAME}"

cleanup() {
  if [[ -n "${STAGING_DIR}" && -d "${STAGING_DIR}" ]]; then
    rm -rf "${STAGING_DIR}" || true
  fi
  if [[ -n "${BACKUP_DIR}" && -d "${BACKUP_DIR}" ]]; then
    rm -rf "${BACKUP_DIR}" || true
  fi
}
trap cleanup EXIT

if [[ -n "${SOURCE_APP}" ]]; then
  BUNDLE_APP="${SOURCE_APP}"
else
  TARGET_DIR="${CARGO_TARGET_DIR:-${DESKTOP_DIR}/src-tauri/target}"
  BUNDLE_APP="${TARGET_DIR}/release/bundle/macos/${APP_NAME}"
fi

if [[ "${DRY_RUN}" -eq 1 ]]; then
  echo "[DRY-RUN] root=${ROOT_DIR}"
  echo "[DRY-RUN] bundle=${BUNDLE_APP}"
  echo "[DRY-RUN] target=${TARGET_APP}"
  echo "[DRY-RUN] skip_build=${SKIP_BUILD} no_install=${NO_INSTALL} sign_identity=${SIGN_IDENTITY}"
  exit 0
fi

if [[ "${SKIP_BUILD}" -eq 0 ]]; then
  if [[ -z "${MIRRORORDER_PORTABLE_PYTHON_ROOT:-}" && -d "/Applications/${APP_NAME}/Contents/Resources/mirrororder-python" ]]; then
    export MIRRORORDER_PORTABLE_PYTHON_ROOT="/Applications/${APP_NAME}/Contents/Resources/mirrororder-python"
  fi
  if [[ -z "${MIRRORORDER_MEDIA_TOOLS_ROOT:-}" && -d "/Applications/${APP_NAME}/Contents/Resources/mirrororder-tools" ]]; then
    export MIRRORORDER_MEDIA_TOOLS_ROOT="/Applications/${APP_NAME}/Contents/Resources/mirrororder-tools"
  fi
  if [[ -f "/Applications/${APP_NAME}/Contents/Resources/mirrororder-runtime/mirrororder-runtime-manifest.json" ]]; then
    _MANIFEST="/Applications/${APP_NAME}/Contents/Resources/mirrororder-runtime/mirrororder-runtime-manifest.json"
    if [[ -z "${MIRRORORDER_MEDIA_TOOLS_SOURCE:-}" ]]; then
      MIRRORORDER_MEDIA_TOOLS_SOURCE="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["tools"]["source"])' "${_MANIFEST}" 2>/dev/null || true)"
      export MIRRORORDER_MEDIA_TOOLS_SOURCE
    fi
    if [[ -z "${MIRRORORDER_MEDIA_TOOLS_LICENSE:-}" ]]; then
      MIRRORORDER_MEDIA_TOOLS_LICENSE="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["tools"]["license_classification"])' "${_MANIFEST}" 2>/dev/null || true)"
      export MIRRORORDER_MEDIA_TOOLS_LICENSE
    fi
  fi
  echo "=== Building macOS .app bundle ==="
  npm --prefix "${DESKTOP_DIR}" run tauri -- build --bundles app
  if [[ ! -d "${BUNDLE_APP}" ]]; then
    echo "Built .app not found: ${BUNDLE_APP}" >&2
    exit 1
  fi
  echo "=== Codesigning bundle (${SIGN_IDENTITY}) ==="
  codesign --force --deep --sign "${SIGN_IDENTITY}" "${BUNDLE_APP}"
  echo "=== Verifying macOS bundle ==="
  MIRRORORDER_REQUIRE_CODESIGN=1 MIRRORORDER_BUNDLE_APP="${BUNDLE_APP}" \
    npm --prefix "${DESKTOP_DIR}" run verify:macos-bundle
fi

if [[ "${NO_INSTALL}" -eq 1 ]]; then
  echo "Skipping install (--no-install)."
  exit 0
fi

if [[ ! -d "${BUNDLE_APP}" ]]; then
  echo "Source .app not found: ${BUNDLE_APP}" >&2
  exit 1
fi

if [[ "${INSTALL_DIR}" == "/Applications" ]]; then
  if pgrep -f "/Applications/${APP_NAME}/Contents/MacOS/" >/dev/null 2>&1; then
    echo "镜序正在运行，请先退出后再覆盖安装。" >&2
    exit 1
  fi
fi

mkdir -p "${INSTALL_DIR}"
STAGING_DIR="$(mktemp -d "${INSTALL_DIR}/.mirrororder-update.XXXXXX")"
STAGED_APP="${STAGING_DIR}/${APP_NAME}"
ditto "${BUNDLE_APP}" "${STAGED_APP}"

TMP_BASE="${TMPDIR:-/tmp}"
TMP_BASE="${TMP_BASE%/}"
BACKUP_DIR="$(mktemp -d "${TMP_BASE}/mirrororder.previous.XXXXXX")"
BACKUP_APP="${BACKUP_DIR}/${APP_NAME}"

HAD_EXISTING=0
if [[ -e "${TARGET_APP}" ]]; then
  HAD_EXISTING=1
  mv "${TARGET_APP}" "${BACKUP_APP}"
fi

if ! mv "${STAGED_APP}" "${TARGET_APP}"; then
  echo "Atomic install failed; restoring previous bundle..." >&2
  if [[ "${HAD_EXISTING}" -eq 1 && -e "${BACKUP_APP}" ]]; then
    mv "${BACKUP_APP}" "${TARGET_APP}" || true
  fi
  exit 1
fi

echo "Installed ${TARGET_APP} cleanly."
