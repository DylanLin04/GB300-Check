#!/usr/bin/env bash
# NVIDIA GB300 NVL72 整柜配置检查与单次功能验证总入口
set -euo pipefail

# 只把已核准的操作交给 T01。跳板机无需安装其余文件。
forward_usage() {
  cat >&2 <<'USAGE'
用法  bash run_gb300.sh --via-t01 T01的SSH别名 操作
  --deploy --powered-safe
  --start --powered-safe
  --run 01,02 --powered-safe
  --finish 测试编号
--run 可选 01、02 或 01,02。仅 --start 和 --run 可在末尾加
--functional --attended，之后可加 --trays T01,T03 或 --trays T01-T17。
SSH_USER=root 与 GB300_SUDO=1 二选一，仅影响 T01 访问托盘的权限。
跳板机登录 T01 用 SSH 别名中配置的账号。请先核对并保存主机指纹。
USAGE
  exit 2
}

forward_to_t01() {
  local LC_ALL=C target=${1-} privilege='' tray='T(0[1-9]|1[0-8])' prev='' item
  local -a slots
  [[ "$target" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,252}$ ]] || forward_usage
  shift
  case "${SSH_USER-}:${GB300_SUDO-}" in
    :) ;;
    root:) privilege=' SSH_USER=root' ;;
    :1) privilege=' GB300_SUDO=1' ;;
    *) forward_usage ;;
  esac
  unset SSH_USER GB300_SUDO HOSTS_FILE ACCEPT_CONFIG RACK_DEVICES REPORT_DIR
  # OpenSSH hands a single command to the remote shell. Rebuild it only from
  # fixed tokens and individually validated numbers. Never accept paths.
  local command="exec env -u SSH_USER -u GB300_SUDO$privilege bash /opt/gb300-check/run_gb300.sh"
  case "${1-}" in
    --deploy)
      [[ $# == 2 && "$2" == --powered-safe ]] || forward_usage
      command+=' --deploy --powered-safe' ;;
    --finish)
      [[ $# == 2 && "$2" =~ ^[0-9]{8}_[0-9]{6}(_[0-9]{6})?$ ]] || forward_usage
      command+=" --finish $2" ;;
    --start|--run)
      command+=" $1"
      if [[ "$1" == --run ]]; then
        [[ "${2-}" =~ ^(01|02|01,02)$ ]] || forward_usage
        command+=" $2"
        shift
      fi
      [[ "${2-}" == --powered-safe ]] || forward_usage
      command+=' --powered-safe'
      shift 2
      if (( $# )); then
        [[ "$1" == --functional && "${2-}" == --attended ]] || forward_usage
        command+=' --functional --attended'
        shift 2
        if (( $# )); then
          [[ $# == 2 && "$1" == --trays ]] || forward_usage
          [[ "$2" =~ ^$tray(-$tray|([,]$tray){0,17})$ ]] || forward_usage
          IFS=,- read -r -a slots <<< "$2"
          for item in "${slots[@]}"; do
            [[ "$prev" < "$item" ]] || forward_usage
            prev=$item
          done
          command+=" --trays $2"
        fi
      fi ;;
    *) forward_usage ;;
  esac
  echo '由 T01 执行，配置、报告和结果包均在 T01。跳板机登录账号由 SSH 别名指定。' >&2
  exec ssh -n -T -o BatchMode=yes -o StrictHostKeyChecking=yes -o UpdateHostKeys=no \
    -o ClearAllForwardings=yes -o ForwardAgent=no -o ForwardX11=no -o PermitLocalCommand=no \
    -o ControlPath=none -o ConnectTimeout=6 -o ServerAliveInterval=5 -o ServerAliveCountMax=2 \
    -- "$target" "$command"
}

if [[ "${1-}" == --via-t01 ]]; then
  shift
  forward_to_t01 "$@"
fi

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
