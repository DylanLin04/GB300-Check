#!/usr/bin/env bash
# NVIDIA GB300 NVL72 整柜配置检查与单次功能验证总入口
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/scripts/common.sh"

if (( $# == 0 )); then
  if [[ ! -t 0 ]]; then run_module --help; fi
  cat <<'MENU'
NVIDIA GB300 NVL72 整柜检查
现场只登录 T01，由 T01 统一调度全部 18 台计算托盘。

  联网电脑    1. 下载 ARM64 软件，制作整柜离线包
  现场 T01    2. 预检 18 台主机的环境和工具，不安装软件
              3. 只读清点整柜，生成报告
              4. 输入本次测试编号，校验并打包结果

  其他操作    5. 查看模块和检查范围
              6. 用模拟数据检查程序
              7. 只核对本地机柜管理快照
              8. 只核对 T01 的配置文件
              0. 退出

选 2 或 3 会通过内网访问 18 台主机，需现场确认已获准安全运行。
离线补装和单次功能验证另见 docs/测试详细手册.md。
MENU
  read -r -p "请输入操作编号 > " choice
  case "$choice" in
    1) set -- --prepare ;;
    2|3)
      read -r -p "已获准访问整柜，且所有主机已开机、空闲、可安全运行？输入 18 确认，其他输入退出 > " answer
      [[ "$answer" == 18 ]] || exit 0
      if [[ "$choice" == 2 ]]; then
        set -- --deploy --powered-safe
      else
        set -- --start --powered-safe
      fi ;;
    4)
      read -r -p "请输入本次测试编号 > " number
      [[ "$number" =~ ^[0-9]{8}_[0-9]{6}(_[0-9]{6})?$ ]] || { echo '请核对本次测试编号。'; exit 2; }
      set -- --finish "$number" ;;
    5) set -- --list ;;
    6) set -- --unit-test ;;
    7) set -- --start ;;
    8) set -- --deploy ;;
    0) exit 0 ;;
    *) echo '请输入 0 到 8 中的一个数字。' >&2; exit 2 ;;
  esac
fi
case "$1" in
  --unit-test|--test|test)
    [[ $# == 1 ]] || { echo '离线自检只需执行 bash run_gb300.sh --unit-test' >&2; exit 2; }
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
