#!/usr/bin/env bash
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"
echo '不需要下载镜像或第三方 Python 包，正在打包本地程序。'
run_module --prepare "$@"
