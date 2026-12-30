#!/usr/bin/env bash
# 现场配置只需在 T01 填写。可用同名环境变量覆盖默认值。
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"
umask 077
export REPORT_DIR="${REPORT_DIR:-$REPO_ROOT/reports}"
export HOSTS_FILE="${HOSTS_FILE:-$REPO_ROOT/configs/hosts.txt}"
export ACCEPT_CONFIG="${ACCEPT_CONFIG:-$REPO_ROOT/configs/site.json}"
export RACK_DEVICES="${RACK_DEVICES:-$REPO_ROOT/configs/rack_devices.json}"
export PYTHONDONTWRITEBYTECODE=1

run_module() {
  exec python3 -B -m gb300.acceptance "$@"
}
