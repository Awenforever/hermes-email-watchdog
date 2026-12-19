#!/usr/bin/env bash
set -Eeuo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
HERMES_HOME_DIR="${HERMES_HOME:-${HERMES_EMAIL_WATCHDOG_DATA_ROOT:-/opt/data}}"
SKILL_DIR="${HERMES_EMAIL_WATCHDOG_SKILL_DIR:-${HERMES_HOME_DIR}/skills/hermes-email-watchdog}"
ACTIVE_DIR="${HERMES_EMAIL_WATCHDOG_ACTIVE_HOOK_DIR:-${HERMES_HOME_DIR}/hooks/hermes-email-watchdog}"
PLUGIN_STATE="${HERMES_EMAIL_WATCHDOG_STATE_ROOT:-${HERMES_HOME_DIR}/plugin-data/hermes-email-watchdog}"
STATE_DIR="${HERMES_EMAIL_WATCHDOG_INSTALL_STATE_DIR:-${PLUGIN_STATE}/install}"
LEGACY_STATE="${HERMES_EMAIL_WATCHDOG_LEGACY_STATE_ROOT:-${HERMES_HOME_DIR}/.hermes-home/.hermes}"
MANIFEST="${STATE_DIR}/install-manifest.json"
CHECKSUMS="${ROOT}/checksums/SHA256SUMS"
OPERATION="${HERMES_EMAIL_WATCHDOG_OPERATION:-install}"

fail() { printf 'INSTALL_FAILED=%s\n' "$1" >&2; exit 1; }

# Not every host exposes the interpreter as python3 (Windows, some venvs).
PYBIN=""
for candidate in python3 python py; do
  if command -v "${candidate}" >/dev/null 2>&1; then
    PYBIN="$(command -v "${candidate}")"
    break
  fi
done
[[ -n "${PYBIN}" ]] || fail "no-python-interpreter"

# Python < 3.11 has no tomllib. The plugin reads Himalaya TOML configs, so a
# missing parser makes it useless in a way that is easy to miss at install
# time. Declare it in requirements.txt, try once, and report the outcome.
ensure_toml_support() {
  if python3 -c 'import tomllib' >/dev/null 2>&1; then
    printf 'TOML_SUPPORT=tomllib\n'
    return 0
  fi
  if python3 -c 'import tomli' >/dev/null 2>&1; then
    printf 'TOML_SUPPORT=tomli\n'
    return 0
  fi
  python3 -m pip install --user --quiet 'tomli==1.2.3' >/dev/null 2>&1 || true
  if python3 -c 'import tomli' >/dev/null 2>&1; then
    printf 'TOML_SUPPORT=tomli_installed\n'
    return 0
  fi
  printf 'TOML_SUPPORT=missing\n' >&2
  printf 'INSTALL_WARNING=no toml parser; run: python3 -m pip install tomli==1.2.3\n' >&2
  return 0
}
ensure_toml_support

python3 "${ROOT}/scripts/repository_contract_check.py" "${ROOT}" >/dev/null
python3 "${ROOT}/scripts/verify_checksums.py" "${ROOT}" "${CHECKSUMS}"

mkdir -p "$(dirname "${SKILL_DIR}")" "$(dirname "${ACTIVE_DIR}")" "${PLUGIN_STATE}" "${STATE_DIR}/backups"

# One-way, non-destructive migration from the pre-v0.21 layout. Existing
# canonical files always win, so upgrades cannot overwrite live state.
migrate_if_absent() {
  local old="$1" new="$2"
  [[ ! -e "${new}" && -e "${old}" ]] || return 0
  mkdir -p "$(dirname "${new}")"
  cp -a -- "${old}" "${new}"
}
migrate_if_absent "${LEGACY_STATE}/email_watchdog_config.json" "${PLUGIN_STATE}/config.json"
migrate_if_absent "${LEGACY_STATE}/email_watchdog_enabled" "${PLUGIN_STATE}/enabled"
migrate_if_absent "${LEGACY_STATE}/email_watchdog_interval_seconds" "${PLUGIN_STATE}/interval_seconds"
migrate_if_absent "${LEGACY_STATE}/email_watchdog_status.json" "${PLUGIN_STATE}/status.json"
migrate_if_absent "${LEGACY_STATE}/email_watchdog_outbox.json" "${PLUGIN_STATE}/outbox.json"
migrate_if_absent "${LEGACY_STATE}/email_watch_seen.json" "${PLUGIN_STATE}/seen.json"
migrate_if_absent "${LEGACY_STATE}/email.db" "${PLUGIN_STATE}/email.db"
migrate_if_absent "${LEGACY_STATE}/email_learning" "${PLUGIN_STATE}/learning"
migrate_if_absent "${LEGACY_STATE}/email_cache" "${PLUGIN_STATE}/email_cache"
migrate_if_absent "${LEGACY_STATE}/email_threads.json" "${PLUGIN_STATE}/email_threads.json"
migrate_if_absent "${LEGACY_STATE}/email_contacts.json" "${PLUGIN_STATE}/email_contacts.json"
migrate_if_absent "${LEGACY_STATE}/email_decision_engine_config.json" "${PLUGIN_STATE}/decision_engine_config.json"
migrate_if_absent "${LEGACY_STATE}/email_watchdog_onboarding.json" "${PLUGIN_STATE}/onboarding.json"
migrate_if_absent "${LEGACY_STATE}/email_watchdog_onboarding.lock" "${PLUGIN_STATE}/onboarding.lock"
migrate_if_absent "${LEGACY_STATE}/email_watchdog_onboarding_backups" "${PLUGIN_STATE}/onboarding-backups"
migrate_if_absent "${LEGACY_STATE}/email_watchdog_himalaya" "${PLUGIN_STATE}/himalaya"
if [[ ! -f "${MANIFEST}" && -f "${LEGACY_STATE}/email_watchdog_install/install-manifest.json" ]]; then
  cp -a -- "${LEGACY_STATE}/email_watchdog_install/install-manifest.json" "${MANIFEST}"
  if [[ -d "${LEGACY_STATE}/email_watchdog_install/backups" ]]; then
    cp -a -n -- "${LEGACY_STATE}/email_watchdog_install/backups/." "${STATE_DIR}/backups/"
  fi
fi
root_real="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "${ROOT}")"
skill_real="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "${SKILL_DIR}")"

old_manifest_owner=""
if [[ -f "${MANIFEST}" ]]; then
  old_manifest_owner="$(python3 - "${MANIFEST}" <<'PY'
import json,sys
try:
    d=json.load(open(sys.argv[1],encoding="utf-8"))
except Exception:
    d={}
print(d.get("owner") or "")
PY
)"
fi

if [[ -e "${SKILL_DIR}" && "${root_real}" != "${skill_real}" && "${old_manifest_owner}" != "hermes-email-watchdog" ]]; then
  # A previous run can die after the tree is moved into place but before the
  # manifest is written; refusing forever would need a manual rm to recover.
  if [[ -f "${SKILL_DIR}/plugin.yaml" ]] && grep -q "name: hermes-email-watchdog" "${SKILL_DIR}/plugin.yaml" 2>/dev/null; then
    printf 'INSTALL_WARNING=adopted interrupted install at %s\n' "${SKILL_DIR}" >&2
  else
    fail "target exists without an owned install manifest"
  fi
fi

backup_dir=""
if [[ -e "${SKILL_DIR}" && "${root_real}" != "${skill_real}" ]]; then
  backup_dir="${STATE_DIR}/backups/$(date +%Y%m%d-%H%M%S)-${OPERATION}"
  mkdir -p "${backup_dir}"
  cp -a "${SKILL_DIR}" "${backup_dir}/skill.before"
  [[ ! -e "${ACTIVE_DIR}" ]] || cp -a "${ACTIVE_DIR}" "${backup_dir}/active-hook.before"
  [[ ! -f "${PLUGIN_STATE}/config.json" ]] || cp -a "${PLUGIN_STATE}/config.json" "${backup_dir}/config.before"
fi

if [[ "${root_real}" != "${skill_real}" ]]; then
  staging="${SKILL_DIR}.staging.$$"
  old="${SKILL_DIR}.old.$$"
  rm -rf "${staging}" "${old}"
  mkdir -p "${staging}"
  (
    cd "${ROOT}"
    tar --exclude='./.git' --exclude='./diagnostics' --exclude='*/__pycache__' --exclude='*.pyc' --exclude='*.pyo' -cf - .
  ) | tar -C "${staging}" -xf -
  python3 "${staging}/scripts/verify_checksums.py" "${staging}" "${staging}/checksums/SHA256SUMS"
  if [[ -e "${SKILL_DIR}" ]]; then
    mv "${SKILL_DIR}" "${old}"
  fi
  mv "${staging}" "${SKILL_DIR}"
  rm -rf "${old}"
fi

# Archives created on Windows and some network filesystems do not preserve the
# executable bit.  Normalize runnable entry points and directory modes after every install/upgrade
# so the same package behaves consistently on Linux, WSL, and NAS containers.
find "${SKILL_DIR}" -type f \( -name '*.sh' -o -name '*.py' \) -exec chmod 0755 {} +
find "${SKILL_DIR}" -type d -exec chmod 0755 {} +

# The hook resolves its scripts from ${HERMES_HOME}/plugins/... before
# skills/... . When a plugin-tree copy exists, sync it too: an install that
# only updated skills/ would leave the running hook on the old code.
PLUGIN_DIR="${HERMES_HOME_DIR}/plugins/hermes-email-watchdog"
plugin_real="$(cd "${PLUGIN_DIR}" 2>/dev/null && pwd -P || true)"
if [[ -d "${PLUGIN_DIR}" && "${plugin_real}" != "${root_real}" ]]; then
  ( cd "${ROOT}" && tar --exclude=./.git --exclude=*/__pycache__ --exclude=*.pyc -cf - . ) | tar -C "${PLUGIN_DIR}" -xf -
  python3 "${PLUGIN_DIR}/scripts/verify_checksums.py" "${PLUGIN_DIR}" "${PLUGIN_DIR}/checksums/SHA256SUMS"
  printf 'plugin_tree_synced=%s\n' "${PLUGIN_DIR}"
fi

install -d -m 0755 "${ACTIVE_DIR}"
install -m 0644 "${SKILL_DIR}/hooks/hermes-email-watchdog/handler.py" "${ACTIVE_DIR}/.handler.py.tmp.$$"
install -m 0644 "${SKILL_DIR}/hooks/hermes-email-watchdog/HOOK.yaml" "${ACTIVE_DIR}/.HOOK.yaml.tmp.$$"
mv -f "${ACTIVE_DIR}/.handler.py.tmp.$$" "${ACTIVE_DIR}/handler.py"
mv -f "${ACTIVE_DIR}/.HOOK.yaml.tmp.$$" "${ACTIVE_DIR}/HOOK.yaml"

# Upgrade only the exact v0.2.x release-default policy. The migration is
# independently backed up and atomic; customized configs are left byte-for-byte
# untouched. It never accesses or mutates the mailbox.
HERMES_HOME="${HERMES_HOME_DIR}" \
HERMES_EMAIL_WATCHDOG_STATE_ROOT="${PLUGIN_STATE}" \
EMAIL_WATCHDOG_CONFIG="${PLUGIN_STATE}/config.json" \
python3 "${SKILL_DIR}/scripts/email_onboarding.py" migrate-current --json >/dev/null

enabled_file="${PLUGIN_STATE}/enabled"
if [[ ! -e "${enabled_file}" ]]; then
  mkdir -p "$(dirname "${enabled_file}")"
  printf 'false\n' > "${enabled_file}"
  chmod 0600 "${enabled_file}" 2>/dev/null || true
fi

python3 - "${MANIFEST}" "${SKILL_DIR}" "${ACTIVE_DIR}" "${backup_dir}" "${OPERATION}" <<'PY'
from pathlib import Path
from datetime import datetime
import hashlib,json,os,sys
manifest,skill,active,backup,operation=sys.argv[1:]
skill=Path(skill); active=Path(active)
def sha(p): return hashlib.sha256(Path(p).read_bytes()).hexdigest()
data={
  "schema_version":2,
  "owner":"hermes-email-watchdog",
  "version":(skill/"VERSION").read_text(encoding="utf-8").strip(),
  "installed":True,
  "skill_dir":str(skill),
  "active_hook_dir":str(active),
  "installed_handler_sha256":sha(active/"handler.py"),
  "installed_hook_sha256":sha(active/"HOOK.yaml"),
  "installed_at":datetime.now().astimezone().isoformat(timespec="seconds"),
  "last_operation":operation,
  "user_data_preserved_on_uninstall":True,
  "weixin_modified":False,
}
if backup:
  data["last_backup_dir"]=backup
path=Path(manifest)
path.parent.mkdir(parents=True,exist_ok=True)
tmp=path.with_suffix(".tmp")
tmp.write_text(json.dumps(data,ensure_ascii=False,indent=2,sort_keys=True)+"\n",encoding="utf-8")
os.replace(tmp,path)
os.chmod(path,0o600)
PY

printf 'INSTALL_OK\n'
printf 'operation=%s\n' "${OPERATION}"
printf 'version=%s\n' "$(cat "${SKILL_DIR}/VERSION")"
printf 'scheduler_enabled=%s\n' "$(cat "${enabled_file}")"
printf 'restart_required=true\n'
printf 'mailbox_read_only=true\n'
printf 'weixin_modified=false\n'
