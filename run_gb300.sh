#!/usr/bin/env bash
# NVIDIA GB300 NVL72 整柜配置检查与单次功能验证总入口
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/scripts/common.sh"

if (( $# == 0 )); then
  if [[ ! -t 0 ]]; then run_module --help; fi
  echo "NVIDIA GB300 NVL72 整柜检查总控台"
  echo "1. 准备离线包    2. 检查配置    3. 读取管理快照    4. 汇总并打包"
  echo "5. 列出模块      6. 离线自检    0. 退出"
  read -r -p "请选择操作 > " choice
  case "$choice" in
    1) set -- --prepare ;;
    2) set -- --deploy ;;
    3) set -- --start ;;
    4) set -- --finish ;;
    5) set -- --list ;;
    6) set -- --unit-test ;;
    0) exit 0 ;;
    *) echo '无效选项' >&2; exit 2 ;;
  esac
fi
case "$1" in
  --unit-test|--test|test)
    [[ $# == 1 ]] || exit 2
    exec python3 -B -m unittest discover -v ;;
  --download|download|--prepare) shift; exec bash scripts/download_offline_deps.sh "$@" ;;
  --check|check) shift; exec bash scripts/check_env.sh "$@" ;;
  --check-local) shift; exec bash scripts/check_env.sh --local "$@" ;;
  --report|report) shift; run_module --report "$@" ;;
  --pack|pack) shift; run_module --pack "$@" ;;
  help) run_module --help ;;
  list) run_module --list ;;
  *) run_module "$@" ;;
esac
