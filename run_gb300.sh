#!/usr/bin/env bash
# NVIDIA GB300 NVL72 整柜配置检查与单次功能验证总入口
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/scripts/common.sh"

if (( $# == 0 )); then
  if [[ ! -t 0 ]]; then run_module --help; fi
  cat <<'MENU'
NVIDIA GB300 NVL72 整柜检查
现场只登录第一台计算托盘（T01）。主机检查直接在 Linux 裸机运行，无需容器镜像。
菜单中的操作不要求 root。读取设备需相应权限，程序不会自动提权。

  联网电脑    1. 制作离线包和校验文件           --prepare
  现场 T01    2. 核对程序和本地配置             --deploy
              3. 读取机柜管理快照，生成报告     --start
              4. 校验并打包最近一次检查的结果   --finish

  其他操作    5. 查看模块编号、脚本和结果目录   --list
              6. 用模拟数据检查程序             --unit-test
              0. 退出

每次选一项。菜单不连接设备。要打包指定批次，请退出后运行
bash run_gb300.sh --finish 测试编号
主机清点和单次功能验证的条件及命令见 docs/测试详细手册.md。
MENU
  read -r -p "请输入操作编号 > " choice
  case "$choice" in
    1) set -- --prepare ;;
    2) set -- --deploy ;;
    3) set -- --start ;;
    4) set -- --finish ;;
    5) set -- --list ;;
    6) set -- --unit-test ;;
    0) exit 0 ;;
    *) echo '请输入 0 到 6 中的一个数字。' >&2; exit 2 ;;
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
