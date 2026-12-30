#!/usr/bin/env bash
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"
case "${1:-}" in
  --local) shift; run_module --check-local "$@" ;;
  --mode)
    shift
    case "${1:-}" in
      local) shift; run_module --check-local "$@" ;;
      cluster) shift; run_module --check "$@" ;;
      bundle) shift; run_module --check-bundle "$@" ;;
      *) echo '请选择 local、cluster 或 bundle' >&2; exit 2 ;;
    esac ;;
  *) run_module --check "$@" ;;
esac
