#!/usr/bin/env bash
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"
echo '正在准备 GB300 NVL72 整柜离线包，目标为 Ubuntu 24.04 ARM64（SBSA）。'
run_module --prepare "$@"
