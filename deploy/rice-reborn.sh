#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
export PYTHONDONTWRITEBYTECODE=1

SERVICE_NAME="rice-reborn.service"
APP_USER="rice"
APP_GROUP="rice"
APP_DIR="/opt/rice-reborn"
UNIT_PATH="/etc/systemd/system/${SERVICE_NAME}"
CONTROL_PATH="/usr/local/sbin/rice-rebornctl"
SOURCE_RECORD="${APP_DIR}/.source-path"
SELF_PATH="${BASH_SOURCE[0]}"

usage() {
  cat <<'EOF'
Rice Reborn Linux launcher
  sudo bash deploy/rice-reborn.sh             Menu
  sudo bash deploy/rice-reborn.sh install     Install from this source
  sudo bash deploy/rice-reborn.sh install-release DIR  Install a checked release bundle
  sudo rice-rebornctl start|stop|restart|status|logs
  sudo rice-rebornctl update                  Git fast-forward + staged environment
  sudo rice-rebornctl rollback                Activate the previous verified environment
  sudo rice-rebornctl check                   Read-only environment check
  sudo rice-rebornctl doctor                  Read-only release, service and disk status
  sudo rice-rebornctl repair                  Rebuild a verified environment
  sudo rice-rebornctl state-check             Read-only local database check
  sudo rice-rebornctl real-risk-check         Review active or unreconciled local REAL records
  sudo rice-rebornctl preset-va               VA thresholds only, preserve capital/data
  sudo rice-rebornctl backup                  Protected backup, briefly stops backend
  sudo rice-rebornctl backup-verify ARCHIVE    Verify a backup in a temporary directory
  sudo rice-rebornctl password                Change password, revoke old sessions
  sudo rice-rebornctl access                  Show current network/access settings
  sudo rice-rebornctl access-set MODE [IPS]    direct / ssh / https; no firewall changes
EOF
}

require_linux() { [[ "$(uname -s)" == Linux ]] || { echo 'Linux required.' >&2; exit 1; }; }
require_root() { [[ "${EUID}" -eq 0 ]] || { echo 'Run with sudo.' >&2; exit 1; }; }

with_deploy_lock() (
  require_root
  local lock="${APP_DIR}/.deploy.lock" inherited="${RICE_DEPLOY_LOCK_FD:-}" fd owner mode
  [[ ! -L "${APP_DIR}" && ! -L "${lock}" ]] || { echo 'Invalid deployment lock path.' >&2; return 1; }
  if [[ ! -d "${APP_DIR}" ]]; then install -d -m 0755 "${APP_DIR}" || return; fi
  read -r owner mode < <(stat -c '%u %a' -- "${APP_DIR}") || return
  [[ "${owner}" == "${EUID}" ]] && (((8#${mode} & 022)==0)) || { echo 'Unsafe deployment directory ownership or mode.' >&2; return 1; }
  if [[ "${inherited}" =~ ^[0-9]+$ && "$(readlink -- "/proc/${BASHPID}/fd/${inherited}")" == "${lock}" ]] && flock -n "${inherited}"; then
    "$@"
    return
  fi
  exec {fd}>>"${lock}" || return
  flock -n "${fd}" || { echo 'Rice đang có thao tác triển khai hoặc bảo trì khác.' >&2; return 1; }
  export RICE_DEPLOY_LOCK_FD="${fd}"
  "$@"
)

is_source() {
  [[ -f "$1/pyproject.toml" && -f "$1/rice_reborn/main.py" && -f "$1/rice_reborn/maintenance.py" &&
     -f "$1/requirements.lock" && -f "$1/deploy/rice-reborn.sh" && -f "$1/.env.example" ]]
}

resolve_source() {
  local candidate script_dir
  if [[ -n "${RICE_SOURCE_DIR:-}" ]]; then
    is_source "${RICE_SOURCE_DIR}" || { echo 'Invalid RICE_SOURCE_DIR.' >&2; return 1; }
    (cd -- "${RICE_SOURCE_DIR}" && pwd); return
  fi
  script_dir="$(cd -- "$(dirname -- "${SELF_PATH}")" && pwd)"
  candidate="$(cd -- "${script_dir}/.." && pwd)"
  if is_source "${candidate}"; then printf '%s\n' "${candidate}"; return; fi
  if [[ -f "${SOURCE_RECORD}" ]]; then
    IFS= read -r candidate <"${SOURCE_RECORD}"
    if is_source "${candidate}"; then (cd -- "${candidate}" && pwd); return; fi
  fi
  echo 'Source not found. Run Install from a complete source checkout.' >&2; return 1
}

ensure_git() {
  if command -v git >/dev/null && command -v ssh >/dev/null; then return; fi
  . /etc/os-release
  case "${ID}" in
    ubuntu) apt-get update; apt-get install -y git openssh-client ca-certificates ;;
    almalinux) dnf install -y git openssh-clients ca-certificates ;;
    *) echo "Unsupported distribution: ${ID}" >&2; return 1 ;;
  esac
}

read_repo_url() {
  local url authority
  read -r -p 'Git URL (HTTPS or SSH, no embedded token): ' url
  case "${url}" in https://*|ssh://*|git@*:*) ;; *) echo 'Invalid Git URL.' >&2; return 1 ;; esac
  [[ "${url}" != *'?'* && "${url}" != *'#'* && "${url}" != *[$' \t\r\n']* ]] || { echo 'Use a plain repository URL without query/fragment/whitespace.' >&2; return 1; }
  authority="${url#*://}"; authority="${authority%%/*}"
  if [[ "${url}" == https://* && "${authority}" == *@* ]] ||
     [[ "${url}" == ssh://* && "${authority}" == *:*@* ]]; then
    echo 'Use SSH or a credential manager; do not embed credentials in URLs.' >&2; return 1
  fi
  printf '%s\n' "${url}"
}

install_or_clone() {
  require_root
  local source_dir repo_url target
  if source_dir="$(resolve_source 2>/dev/null)"; then
    RICE_SOURCE_DIR="${source_dir}" bash "${source_dir}/deploy/rice-reborn.sh" install; return
  fi
  repo_url="$(read_repo_url)"
  ensure_git
  target="${APP_DIR}/source"
  [[ ! -e "${target}" ]] || { echo 'Source target exists; refusing to overwrite.' >&2; return 1; }
  install -d -m 0755 "${APP_DIR}"
  git clone -- "${repo_url}" "${target}"
  is_source "${target}" || { echo 'Incomplete Rice Reborn checkout.' >&2; return 1; }
  RICE_SOURCE_DIR="${target}" bash "${target}/deploy/rice-reborn.sh" install
}

update_app() {
  require_root
  local source_dir repo_root dirty repo_url target
  source_dir="$(resolve_source)"
  ensure_git
  if ! repo_root="$(git -c safe.directory="${source_dir}" -C "${source_dir}" rev-parse --show-toplevel 2>/dev/null)"; then
    echo '[GIT] ZIP source: clone to a separate folder; keep current source and data.'
    repo_url="$(read_repo_url)"
    target="$(mktemp -d "${APP_DIR}/source-git-XXXXXXXX")"
    git clone -- "${repo_url}" "${target}"
    is_source "${target}" || { echo 'Incomplete Git checkout; old service unchanged.' >&2; return 1; }
    RICE_SOURCE_DIR="${target}" bash "${target}/deploy/rice-reborn.sh" install
    return
  fi
  [[ "$(cd -- "${repo_root}" && pwd)" == "${source_dir}" ]] || { echo 'Source must be repository root.' >&2; return 1; }
  dirty="$(git -c safe.directory="${source_dir}" -C "${source_dir}" status --porcelain)"
  [[ -z "${dirty}" ]] || { echo 'Local changes found. Nothing reset or stashed.' >&2; return 1; }
  git -c safe.directory="${source_dir}" -C "${source_dir}" pull --ff-only
  bash -n "${source_dir}/deploy/rice-reborn.sh"
  RICE_SOURCE_DIR="${source_dir}" bash "${source_dir}/deploy/rice-reborn.sh" install
}

show_menu() {
  local state='Chưa cài đặt'
  if app_installed; then
    if service_active; then state='Đang chạy'; else state='Đang dừng'; fi
  fi
  printf '\n========== RICE REBORN ==========\nTrạng thái: %s\n' "${state}"
  cat <<'EOF'
  1. Cài đặt / mở Rice
  2. Cập nhật bản mới
  3. Xem trạng thái / lỗi
  4. Cài đặt khác / bảo trì
  0. Thoát menu (Rice vẫn chạy)
================================
EOF
}

app_installed() { [[ -x "${APP_DIR}/.venv/bin/python" && -f "${UNIT_PATH}" ]]; }

open_app() {
  require_root
  if app_installed; then service_command start
  else
    echo 'Lần đầu: tự cài Python, thư viện, bộ rule VA và service Rice.'
    echo 'Khi được hỏi, đặt mật khẩu đăng nhập WEB RICE (riêng với mật khẩu SSH).'
    install_or_clone
  fi
}

quick_status() {
  require_root
  if ! app_installed; then echo 'Chưa cài Rice. Chọn 1 ở menu chính để bắt đầu.'; return 0; fi
  systemctl status "${SERVICE_NAME}" --no-pager --full || true
  echo '--- 60 dòng log gần nhất ---'
  journalctl -u "${SERVICE_NAME}" -n 60 --no-pager
}

menu_action() {
  case "$1" in
    1) echo open ;; 2) echo update ;; 3) echo overview ;; 4) echo maintenance ;; *) return 1 ;;
  esac
}

run_menu_action() { bash "${SELF_PATH}" "$1"; }
menu() {
  require_root
  local choice action
  while true; do
    show_menu
    if ! read -r -p 'Chọn [0-4]: ' choice; then return 0; fi
    [[ "${choice}" != 0 ]] || return 0
    if action="$(menu_action "${choice}")"; then
      if run_menu_action "${action}"; then echo 'Hoàn tất.'
      else echo 'Chưa hoàn tất. Xem lỗi phía trên hoặc chọn 3 để xem log. Dữ liệu tài khoản không bị reset.'; fi
    else echo 'Vui lòng chọn từ 0 đến 4.'; fi
  done
}

maintenance_menu() {
  local choice action
  while true; do
    cat <<'EOF'

========== CÀI ĐẶT / BẢO TRÌ ==========
  1. Khởi động lại Rice (bot trở về TẮT)
  2. Tắt Rice (dừng quét và thông báo)
  3. Đổi mật khẩu đăng nhập web
  4. Đổi cách truy cập: SSH tunnel / IP trực tiếp / HTTPS
  5. Sao lưu dữ liệu và API
  6. Nạp lại rule VA (giữ vốn, API, lịch sử giao dịch)
  7. Kiểm tra môi trường / dữ liệu
  8. Cài lại môi trường (giữ dữ liệu và API)
  0. Quay lại
======================================
EOF
    if ! read -r -p 'Chọn [0-8]: ' choice; then return 0; fi
    case "${choice}" in
      0) return 0 ;; 1) action=restart ;; 2) action=stop ;; 3) action=password ;;
      4) action=network ;; 5) action=backup ;; 6) action=preset-va ;;
      7) action=diagnostics ;; 8) action=bootstrap ;; *) echo 'Vui lòng chọn từ 0 đến 8.'; continue ;;
    esac
    if run_menu_action "${action}"; then echo 'Hoàn tất.'
    else echo 'Chưa hoàn tất. Xem lỗi phía trên; dữ liệu tài khoản không bị reset.'; fi
  done
}

runtime() {
  [[ -x "${APP_DIR}/.venv/bin/python" ]] || { echo 'Chưa có môi trường Rice. Chọn 1 ở menu chính để cài đặt.' >&2; return 1; }
  runuser -u "${APP_USER}" -- env RICE_HOME="${APP_DIR}" RICE_ENV_FILE="${APP_DIR}/data/.env" PYTHONDONTWRITEBYTECODE=1 \
    "${APP_DIR}/.venv/bin/python" -I -B "$@"
}
service_active() { systemctl is-active --quiet "${SERVICE_NAME}"; }

resume_after_maintenance() {
  local result="$1"
  trap - EXIT
  trap '' INT TERM
  if ((resume_active)) && ! service_active; then
    if ! (systemctl start "${SERVICE_NAME}" && wait_healthy); then
      echo '[FAIL] Rice chưa khởi động lại sau bảo trì.' >&2
      if ((result==0)); then result=1; fi
    fi
  fi
  exit "${result}"
}

with_stopped() (
  require_root
  resume_active=0
  trap 'resume_after_maintenance "$?"' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  if service_active; then resume_active=1; systemctl stop "${SERVICE_NAME}" || exit 1; fi
  if [[ "$1" == backup ]]; then
    env RICE_HOME="${APP_DIR}" RICE_ENV_FILE="${APP_DIR}/data/.env" "${APP_DIR}/.venv/bin/python" -I -B \
      -m rice_reborn.maintenance backup --directory "${APP_DIR}/backups"
  elif [[ "$1" == password ]]; then
    runtime -m rice_reborn.main --set-password
  else
    runtime -m rice_reborn.maintenance "$@"
  fi
)

service_command() {
  require_root
  systemctl "$1" "${SERVICE_NAME}"
  if [[ "$1" == start || "$1" == restart ]]; then
    wait_healthy || { echo 'Rice chưa sẵn sàng. Kiểm tra trạng thái và log.' >&2; return 1; }
    echo 'Rice đã chạy. Khi khởi động mới, bot giao dịch mặc định TẮT.'; show_access
  fi
}

check_environment() {
  require_root
  echo '[CHECK] Read-only: no package installs, timezone changes or backend start.'
  if [[ -f /etc/os-release ]]; then . /etc/os-release; echo "OS: ${PRETTY_NAME}"; fi
  command -v git >/dev/null && git --version || echo '[WARN] Git missing (needed for Git updates only).'
  if command -v timedatectl >/dev/null; then timedatectl show -p NTPSynchronized --value || true; fi
  local lock="${APP_DIR}/.venv/requirements.lock"
  if [[ -f "${lock}" ]]; then runtime -m rice_reborn.maintenance check --lock "${lock}"
  else runtime -m rice_reborn.maintenance check; fi
  runtime -m pip check
  echo '[CHECK] Review firewall/provider security group separately.'
}

environment_menu() {
  local choice
  echo '1. Kiểm tra (không thay đổi hệ thống)'; echo '2. Cài đặt / sửa môi trường'; echo '0. Quay lại'
  read -r -p 'Chọn [0-2]: ' choice
  case "${choice}" in 1) bash "${SELF_PATH}" check ;; 2) bash "${SELF_PATH}" bootstrap ;; 0|'') return 0 ;; *) return 1 ;; esac
}
diagnostics_menu() {
  local choice
  echo '1. Kiểm tra Python / thư viện'; echo '2. Xem trạng thái / log gần nhất'; echo '3. Kiểm tra database (chỉ đọc)'; echo '4. Kiểm tra cấu hình bảo vệ service'; echo '0. Quay lại'
  read -r -p 'Chọn [0-4]: ' choice
  case "${choice}" in
    1) bash "${SELF_PATH}" check ;; 2) quick_status ;; 3) bash "${SELF_PATH}" state-check ;;
    4) systemd-analyze security --no-pager "${SERVICE_NAME}" ;; 0|'') return 0 ;; *) return 1 ;;
  esac
}

show_access() {
  RICE_SSH_LOGIN="${SUDO_USER:-${USER:-root}}" RICE_SSH_CONNECTION="${SSH_CONNECTION:-}" runtime -m rice_reborn.maintenance access-show
  echo 'Whitelist API trên Binance: dùng IP public đầu ra của VPS.'
  echo 'API Binance, Telegram, vốn và rule chi tiết: nhập trong giao diện web.'
}
network_menu() {
  local choice mode allowed
  show_access
  echo '1. SSH tunnel: chỉ cần mở cổng SSH, web giữ trong VPS'
  echo '2. IP trực tiếp: mở cổng web, tự whitelist IP ở Cloud Firewall'
  echo '3. HTTPS: dành cho VPS đã có reverse proxy và chứng chỉ'
  echo '0. Quay lại'
  read -r -p 'Chọn [0-3]: ' choice
  case "${choice}" in 1) mode=ssh ;; 2) mode=direct ;; 3) mode=https ;; 0|'') return 0 ;; *) return 1 ;; esac
  allowed=''
  with_stopped access-set --mode "${mode}" --allow-ips "${allowed}"
  show_access
}

render_unit() {
  local environment="${1:-${APP_DIR}/.venv}"
  cat <<EOF
[Unit]
Description=Rice Reborn Binance Spot VA terminal
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=60
StartLimitBurst=5

[Service]
Type=simple
User=${APP_USER}
Group=${APP_GROUP}
WorkingDirectory=${APP_DIR}
Environment=RICE_HOME=${APP_DIR}
Environment=RICE_ENV_FILE=${APP_DIR}/data/.env
Environment=PYTHONDONTWRITEBYTECODE=1
EnvironmentFile=-${environment}/release.env
ExecStart=${environment}/bin/python -I -B -m rice_reborn.main
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
PrivateDevices=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=${APP_DIR}/data
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
LockPersonality=true
CapabilityBoundingSet=
AmbientCapabilities=
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
Nice=5
MemoryHigh=768M
MemoryMax=1G
TasksMax=48

[Install]
WantedBy=multi-user.target
EOF
}

release_build() {
  local metadata="$1/release.env" line
  [[ -f "${metadata}" ]] || return 0
  IFS= read -r line <"${metadata}" || return 1
  [[ "${line}" =~ ^RICE_BUILD_SHA=([a-f0-9]{40}|[a-f0-9]{64}|[0-9][A-Za-z0-9.+-]*)$ ]] || return 1
  printf '%s\n' "${BASH_REMATCH[1]}"
}

probe_ready() {
  service_active && runtime -c '
import json, sys, urllib.request
from rice_reborn.maintenance import paths
expected = sys.argv[1]
port = int(paths()[2].get("RICE_PORT") or 8080)
endpoint = "/readyz" if expected else "/healthz"
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
with opener.open(f"http://127.0.0.1:{port}{endpoint}", timeout=2) as response:
    result = json.load(response)
sys.exit(0 if result.get("ok") is True and (not expected or result.get("build") == expected) else 1)
' "$1" >/dev/null 2>&1
}

wait_healthy() {
  local attempt success=0 expected
  expected="$(release_build "${APP_DIR}/.venv")" || return
  for attempt in {1..12}; do
    if probe_ready "${expected}"; then
      success=$((success+1)); [[ "${success}" -lt 2 ]] || return 0
    else success=0; fi
    sleep 1
  done
  return 1
}

doctor() {
  require_root
  if ! app_installed; then echo 'Chưa cài Rice.'; return 1; fi
  local expected latest result=0
  expected="$(release_build "${APP_DIR}/.venv")" || return
  printf 'Build: %s\n' "${expected:-legacy}"
  systemctl show "${SERVICE_NAME}" -p ActiveState -p SubState -p Result -p NRestarts -p MemoryCurrent -p MemoryPeak -p TasksCurrent
  df -h -- "${APP_DIR}"
  if [[ -d "${APP_DIR}/backups" ]]; then
    latest="$(TZ=UTC find "${APP_DIR}/backups" -maxdepth 1 -type f -name 'rice-backup-*.zip' -printf '%T@ %TY-%Tm-%TdT%TH:%TM:%.2TSZ %s\n' | sort -nr | sed -n '1p')" || return
    if [[ -n "${latest}" ]]; then printf 'Backup gần nhất (UTC, bytes): %s\n' "${latest#* }"; fi
  fi
  if probe_ready "${expected}"; then echo 'Readiness: OK'; else echo 'Readiness: FAIL'; result=1; fi
  return "${result}"
}

replace_file() {
  local source="$1" target="$2" mode="$3" temporary
  if [[ ! -e "${source}" ]]; then rm -f -- "${target}"; return; fi
  temporary="$(mktemp "${target}.XXXXXXXX")" || return
  if install -m "${mode}" -- "${source}" "${temporary}" && mv -Tf -- "${temporary}" "${target}"; then return 0; fi
  rm -f -- "${temporary}"
  return 1
}

replace_link() {
  local source="$1" target="$2" temporary="$2.next-${BASHPID}-${RANDOM}"
  if ln -s -- "${source}" "${temporary}" && mv -Tf -- "${temporary}" "${target}"; then return 0; fi
  rm -f -- "${temporary}"
  return 1
}

finish_activation() {
  local result="$1" failed=0
  trap - EXIT
  trap '' INT TERM
  if [[ "$(readlink -- "${APP_DIR}/.previous-activation" || true)" == "${transaction}" ]]; then exit 0; fi
  if ((result!=0 && activation_started)); then
    if ((unit_touched)); then
      systemctl stop "${SERVICE_NAME}" || failed=1
      if [[ "${enabled_before}" != enabled ]]; then systemctl disable "${SERVICE_NAME}" || failed=1; fi
      replace_file "${transaction}/unit" "${UNIT_PATH}" 0644 || failed=1
      replace_file "${transaction}/control" "${CONTROL_PATH}" 0755 || failed=1
      replace_file "${transaction}/source" "${SOURCE_RECORD}" 0600 || failed=1
    fi
    if ((link_touched)); then
      if [[ -n "${legacy}" && -d "${legacy}" ]]; then
        rm -f -- "${APP_DIR}/.venv" && mv -T -- "${legacy}" "${APP_DIR}/.venv" || failed=1
      elif [[ "${previous}" == "${APP_DIR}/.venv" ]]; then [[ -d "${previous}" ]] || failed=1
      elif [[ -n "${previous}" ]]; then replace_link "${previous}" "${APP_DIR}/.venv" || failed=1
      else rm -f -- "${APP_DIR}/.venv" || failed=1; fi
    fi
    if ((unit_touched)); then
      systemctl daemon-reload || failed=1
      if [[ "${enabled_before}" == enabled-runtime ]]; then systemctl enable --runtime "${SERVICE_NAME}" || failed=1; fi
    fi
    if ((was_active)) && ! service_active; then
      systemctl reset-failed "${SERVICE_NAME}" || true
      systemctl start "${SERVICE_NAME}" && wait_healthy || failed=1
    fi
    if ((failed)); then
      echo "[ROLLBACK] Khôi phục chưa hoàn tất. Trạng thái cũ: ${transaction}" >&2
      exit "${result}"
    fi
    echo '[ROLLBACK] Đã khôi phục trạng thái cũ. Sổ tài chính giữ nguyên.' >&2
  fi
  if ((result!=0)) || [[ -z "${previous:-}" ]]; then rm -rf -- "${transaction}"; fi
  exit "${result}"
}

activate_environment() (
  candidate="$(realpath -e -- "$1")" || return
  [[ "${candidate}" == "${APP_DIR}/venvs/"* && -x "${candidate}/bin/python" ]] || { echo 'Invalid candidate environment.' >&2; return 1; }
  local new_unit="$2" new_control="$3" new_source="$4" risk_python="${5:-}"
  [[ -f "${new_unit}" ]] || { echo 'Candidate unit missing.' >&2; return 1; }
  previous='' legacy='' was_active=0 activation_started=0 link_touched=0 unit_touched=0
  transaction="$(mktemp -d "${APP_DIR}/.activation-XXXXXXXX")" || return
  trap 'finish_activation "$?"' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  if [[ -e "${APP_DIR}/.venv" || -L "${APP_DIR}/.venv" ]]; then
    previous="$(realpath -e -- "${APP_DIR}/.venv")" || exit 1
    [[ "${previous}" == "${APP_DIR}/venvs/"* || "${previous}" == "${APP_DIR}/.venv" ]] || { echo 'Current environment points outside app root.' >&2; exit 1; }
  fi
  if [[ "${candidate}" == "${previous}" ]]; then echo '[DEPLOY] Môi trường này đang được chọn.' >&2; exit 1; fi
  if [[ -e "${UNIT_PATH}" ]]; then cp -- "${UNIT_PATH}" "${transaction}/unit" || exit 1; fi
  if [[ -e "${CONTROL_PATH}" ]]; then cp -- "${CONTROL_PATH}" "${transaction}/control" || exit 1; fi
  if [[ -e "${SOURCE_RECORD}" ]]; then cp -- "${SOURCE_RECORD}" "${transaction}/source" || exit 1; fi
  enabled_before="$(systemctl is-enabled "${SERVICE_NAME}" 2>/dev/null || true)"
  if service_active; then was_active=1; fi
  activation_started=1
  if ((was_active)); then systemctl stop "${SERVICE_NAME}" || exit 1; fi
  if [[ -n "${risk_python}" ]]; then
    runuser -u "${APP_USER}" -- env RICE_HOME="${APP_DIR}" RICE_ENV_FILE="${APP_DIR}/data/.env" \
      "${risk_python}" -I -B -m rice_reborn.maintenance real-risk-check || exit 1
  fi
  if [[ -d "${APP_DIR}/data/v1" ]]; then
    env RICE_HOME="${APP_DIR}" RICE_ENV_FILE="${APP_DIR}/data/.env" "${candidate}/bin/python" -I -B \
      -m rice_reborn.maintenance backup --directory "${APP_DIR}/backups" || exit 1
  fi
  link_touched=1
  if [[ "${previous}" == "${APP_DIR}/.venv" ]]; then
    legacy="${APP_DIR}/venvs/legacy-$(date -u +%Y%m%d-%H%M%S)-${BASHPID}"
    mv -T -- "${previous}" "${legacy}" || exit 1
    previous="${legacy}"
  fi
  replace_link "${candidate}" "${APP_DIR}/.venv" || exit 1
  unit_touched=1
  replace_file "${new_unit}" "${UNIT_PATH}" 0644 || exit 1
  systemctl daemon-reload || exit 1
  systemctl enable "${SERVICE_NAME}" || exit 1
  systemctl reset-failed "${SERVICE_NAME}" || true
  systemctl restart "${SERVICE_NAME}" && wait_healthy || { echo '[FAIL] Service chưa sẵn sàng sau khi triển khai.' >&2; exit 1; }
  replace_file "${new_control}" "${CONTROL_PATH}" 0755 || exit 1
  replace_file "${new_source}" "${SOURCE_RECORD}" 0600 || exit 1
  if [[ -n "${previous}" ]]; then
    printf '%s\n' "${previous}" >"${transaction}/release" || exit 1
    replace_link "${transaction}" "${APP_DIR}/.previous-activation" || exit 1
  fi
  echo '[OK] Service và readiness tại loopback đã được xác minh.' || true
)

rollback_app() {
  local record previous
  record="$(realpath -e -- "${APP_DIR}/.previous-activation")" || { echo 'Chưa có môi trường cũ để rollback.' >&2; return 1; }
  [[ "${record}" == "${APP_DIR}/.activation-"* && -f "${record}/unit" ]] || { echo 'Thông tin rollback không hợp lệ.' >&2; return 1; }
  IFS= read -r previous <"${record}/release" || return
  activate_environment "${previous}" "${record}/unit" "${record}/control" "${record}/source" "${APP_DIR}/.venv/bin/python"
}

install_source() {
  local source_dir sha='' repo_root
  source_dir="$(resolve_source)" || return
  if [[ -f "${source_dir}/BUILD_SHA" ]]; then
    IFS= read -r sha <"${source_dir}/BUILD_SHA" || return
    [[ "${sha}" =~ ^[a-f0-9]{40}$ ]] || { echo 'Invalid BUILD_SHA.' >&2; return 1; }
  elif repo_root="$(git -c safe.directory="${source_dir}" -C "${source_dir}" rev-parse --show-toplevel 2>/dev/null)" && [[ "${repo_root}" == "${source_dir}" ]]; then
    local dirty
    dirty="$(git -c safe.directory="${source_dir}" -C "${source_dir}" status --porcelain)" || return
    if [[ -z "${dirty}" ]]; then sha="$(git -c safe.directory="${source_dir}" -C "${source_dir}" rev-parse HEAD)" || return; fi
  fi
  install_app "${source_dir}" "${source_dir}/requirements.lock" "${sha}" "${source_dir}"
}

stage_release_bundle() {
  local directory="$1" staged="$2" manifest line name file
  local -a wheels
  shopt -s nullglob
  wheels=("${directory}"/*.whl)
  shopt -u nullglob
  [[ "${#wheels[@]}" == 1 ]] || { echo 'Bundle phải chứa đúng một wheel của Rice Reborn.' >&2; return 1; }
  name="${wheels[0]##*/}"
  [[ "${name}" =~ ^rice_reborn-[A-Za-z0-9_.+-]+\.whl$ ]] || return 1
  for file in BUILD_SHA requirements.lock SHA256SUMS "${name}"; do
    [[ -f "${directory}/${file}" && ! -L "${directory}/${file}" ]] || { echo "Thiếu file release hợp lệ: ${file}" >&2; return 1; }
    cp -- "${directory}/${file}" "${staged}/${file}" || return
  done
  manifest="$(LC_ALL=C sort -k2 -- "${staged}/SHA256SUMS")" || return
  local -a entries=()
  while IFS= read -r line; do
    [[ "${line}" =~ ^[a-f0-9]{64}\ \ ([A-Za-z0-9_.+-]+)$ ]] || { echo 'Dòng checksum không hợp lệ.' >&2; return 1; }
    entries+=("${BASH_REMATCH[1]}")
  done <<<"${manifest}"
  [[ "${entries[*]}" == "BUILD_SHA requirements.lock ${name}" ]] || { echo 'Danh sách checksum release không hợp lệ.' >&2; return 1; }
  (cd -- "${staged}" && sha256sum --strict --check --status SHA256SUMS) || { echo 'Checksum release không khớp.' >&2; return 1; }
  printf '%s\n' "${staged}/${name}"
}

install_release() (
  local directory="$1" staged wheel source_dir sha
  staged="$(mktemp -d "${APP_DIR}/.release-bundle-XXXXXXXX")" || return
  trap 'rm -rf -- "${staged}"' EXIT
  wheel="$(stage_release_bundle "${directory}" "${staged}")" || return
  sha="$(<"${staged}/BUILD_SHA")"
  [[ "${sha}" =~ ^[a-f0-9]{40}$ ]] || { echo 'Invalid BUILD_SHA.' >&2; return 1; }
  source_dir="$(resolve_source 2>/dev/null || true)"
  install_app "${wheel}" "${staged}/requirements.lock" "${sha}" "${source_dir}"
)

install_app() (
  local package="$1" requirements="$2" sha="$3" source_dir="$4" python_bin mode allowed port
  . /etc/os-release
  case "${ID}:${VERSION_ID}" in
    ubuntu:24.04|ubuntu:26.04) export DEBIAN_FRONTEND=noninteractive; apt-get update; apt-get install -y python3 python3-venv ca-certificates; python_bin=python3 ;;
    almalinux:9|almalinux:9.*) dnf install -y python3.11 python3.11-pip ca-certificates; python_bin=python3.11 ;;
    almalinux:10|almalinux:10.*) dnf install -y python3 python3-pip ca-certificates; python_bin=python3 ;;
    *) echo "Supported: Ubuntu 24.04/26.04, AlmaLinux 9/10. Detected ${ID} ${VERSION_ID}" >&2; return 1 ;;
  esac
  "${python_bin}" -c 'import sys; assert sys.version_info >= (3,11)'
  if ! getent group "${APP_GROUP}" >/dev/null; then groupadd --system "${APP_GROUP}"; fi
  if ! id "${APP_USER}" >/dev/null 2>&1; then useradd --system --gid "${APP_GROUP}" --home-dir "${APP_DIR}" --shell /usr/sbin/nologin "${APP_USER}"; fi
  [[ ! -L "${APP_DIR}" && ! -L "${APP_DIR}/data" && ! -L "${APP_DIR}/venvs" ]] || { echo 'App/data/environment roots must not be symlinks.' >&2; return 1; }
  install -d -m 0750 -o root -g "${APP_GROUP}" "${APP_DIR}" "${APP_DIR}/venvs"
  install -d -m 0750 -o "${APP_USER}" -g "${APP_GROUP}" "${APP_DIR}/data"
  [[ ! -L "${APP_DIR}/data/.env" && ! -L "${APP_DIR}/.env" ]] || { echo 'Refusing symlink .env.' >&2; return 1; }
  if [[ ! -f "${APP_DIR}/data/.env" ]]; then
    if [[ -f "${APP_DIR}/.env" ]]; then install -m 0600 -o "${APP_USER}" -g "${APP_GROUP}" "${APP_DIR}/.env" "${APP_DIR}/data/.env"
    elif [[ -n "${source_dir}" ]]; then install -m 0600 -o "${APP_USER}" -g "${APP_GROUP}" "${source_dir}/.env.example" "${APP_DIR}/data/.env"
    else
      printf '%s\n' 'RICE_ACCESS_MODE=ssh' 'RICE_HOST=127.0.0.1' 'RICE_PORT=8080' 'RICE_COOKIE_SECURE=0' >"${APP_DIR}/data/.env"
    fi
  fi
  chown "${APP_USER}:${APP_GROUP}" "${APP_DIR}/data/.env"; chmod 0600 "${APP_DIR}/data/.env"
  candidate="$(mktemp -d "${APP_DIR}/venvs/release-XXXXXXXX")"
  retain_candidate=0
  trap 'if ((retain_candidate==0)); then rm -rf -- "${candidate}"; fi' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  chgrp "${APP_GROUP}" "${candidate}"; chmod 0750 "${candidate}"
  # Stage pip changes separately; never change a package currently running.
  (umask 022; "${python_bin}" -m venv "${candidate}"; "${candidate}/bin/python" -I -B -m pip install --disable-pip-version-check -r "${requirements}"; "${candidate}/bin/python" -I -B -m pip install --disable-pip-version-check --no-deps "${package}")
  install -m 0644 "${requirements}" "${candidate}/requirements.lock"
  "${candidate}/bin/python" -I -B -m pip check
  runuser -u "${APP_USER}" -- env RICE_HOME="${APP_DIR}" RICE_ENV_FILE="${APP_DIR}/data/.env" PYTHONDONTWRITEBYTECODE=1 \
    "${candidate}/bin/python" -I -B -m rice_reborn.maintenance check --lock "${candidate}/requirements.lock"
  if [[ -z "${sha}" ]]; then sha="$("${candidate}/bin/python" -I -B -c 'from rice_reborn import __version__; print(__version__)')"; fi
  printf 'RICE_BUILD_SHA=%s\n' "${sha}" >"${candidate}/release.env"
  release_build "${candidate}" >/dev/null
  render_unit "${candidate}" >"${candidate}/rice-reborn.service"
  systemd-analyze verify "${candidate}/rice-reborn.service"
  render_unit >"${candidate}/rice-reborn.service"
  install -m 0700 -- "${SELF_PATH}" "${candidate}/rice-rebornctl"
  if [[ -n "${source_dir}" ]]; then printf '%s\n' "${source_dir}" >"${candidate}/source"; fi
  if [[ ! -f "${UNIT_PATH}" ]]; then
    if service_active; then echo 'Stop service before creating the initial password.' >&2; return 1; fi
    mode="$(RICE_ENV_FILE="${APP_DIR}/data/.env" "${candidate}/bin/python" -I -B -c 'import os; from dotenv import dotenv_values; print(dotenv_values(os.environ["RICE_ENV_FILE"]).get("RICE_ACCESS_MODE") or "ssh")')"
    allowed="$(RICE_ENV_FILE="${APP_DIR}/data/.env" "${candidate}/bin/python" -I -B -c 'import os; from dotenv import dotenv_values; print(dotenv_values(os.environ["RICE_ENV_FILE"]).get("RICE_ALLOWED_IPS") or "")')"
    port="$(RICE_ENV_FILE="${APP_DIR}/data/.env" "${candidate}/bin/python" -I -B -c 'import os; from dotenv import dotenv_values; print(dotenv_values(os.environ["RICE_ENV_FILE"]).get("RICE_PORT") or "8080")')"
    runuser -u "${APP_USER}" -- env RICE_HOME="${APP_DIR}" RICE_ENV_FILE="${APP_DIR}/data/.env" "${candidate}/bin/python" -I -B -m rice_reborn.maintenance access-set --mode "${mode}" --allow-ips "${allowed}" --port "${port}"
  fi
  if ! env RICE_ENV_FILE="${APP_DIR}/data/.env" "${candidate}/bin/python" -I -B -c 'import os,sys; from dotenv import dotenv_values; sys.exit(0 if dotenv_values(os.environ["RICE_ENV_FILE"]).get("RICE_PASSWORD_HASH") else 1)'; then
    if service_active; then echo 'Stop service before creating the initial password.' >&2; return 1; fi
    runuser -u "${APP_USER}" -- env RICE_HOME="${APP_DIR}" RICE_ENV_FILE="${APP_DIR}/data/.env" "${candidate}/bin/python" -I -B -m rice_reborn.main --set-password
  fi
  retain_candidate=1
  activate_environment "${candidate}" "${candidate}/rice-reborn.service" "${candidate}/rice-rebornctl" "${candidate}/source" "${candidate}/bin/python"
  echo '[OK] Rice đã cài và chạy. Giữ nguyên API, cấu hình và dữ liệu.'
  echo 'Không thay đổi firewall, cấu hình SSH hoặc múi giờ của VPS.'
  show_access
)

main() {
  require_linux
  local action="${1:-menu}"
  case "${action}" in
    menu) menu ;; open) with_deploy_lock open_app ;; overview) quick_status ;; maintenance) require_root; maintenance_menu ;;
    bootstrap) with_deploy_lock install_or_clone ;; install|repair) with_deploy_lock install_source ;; update) with_deploy_lock update_app ;;
    install-release) [[ $# == 2 ]] || { echo 'Usage: install-release DIR' >&2; return 1; }; with_deploy_lock install_release "$2" ;;
    rollback) with_deploy_lock rollback_app ;;
    start|stop|restart) with_deploy_lock service_command "${action}" ;;
    status) require_root; systemctl status "${SERVICE_NAME}" --no-pager ;;
    logs) require_root; journalctl -u "${SERVICE_NAME}" -f ;;
    check) check_environment ;; doctor) doctor ;; state-check) require_root; runtime -m rice_reborn.maintenance state-check ;;
    real-risk-check) require_root; runtime -m rice_reborn.maintenance real-risk-check ;;
    preset-va|backup|password) with_deploy_lock with_stopped "${action}" ;;
    backup-verify)
      require_root; [[ $# == 2 ]] || { echo 'Usage: backup-verify ARCHIVE' >&2; return 1; }
      "${APP_DIR}/.venv/bin/python" -I -B -m rice_reborn.maintenance backup-verify --archive "$2" ;;
    environment) environment_menu ;; diagnostics) diagnostics_menu ;; network) with_deploy_lock network_menu ;;
    access) require_root; show_access ;;
    access-set) require_root; [[ $# -ge 2 ]] || { echo 'Usage: access-set direct|ssh|https [IP/CIDR,...]' >&2; return 1; }; with_deploy_lock with_stopped access-set --mode "$2" --allow-ips "${3:-}" ;;
    help|-h|--help) usage ;; *) usage; return 2 ;;
  esac
}
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then main "$@"; fi
