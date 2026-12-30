#!/usr/bin/env bash
# 从 T01 的 configs 目录读取托盘和独立设备地址。
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT" || exit 1
umask 077
export REPORT_DIR="${REPORT_DIR:-$REPO_ROOT/reports}"
export HOSTS_FILE="${HOSTS_FILE:-$REPO_ROOT/configs/hosts.txt}"
export PYTHONDONTWRITEBYTECODE=1

run_module() {
  exec python3 -B -m gb300.acceptance "$@"
}
