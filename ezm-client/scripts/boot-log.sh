#!/usr/bin/env bash
# Keep the original startup output and exit status between timestamped markers.
set -uo pipefail
ROOT="$(cd -- "${BASH_SOURCE[0]%/*}/.." && pwd -P)"
printf '%s [boot] 开机启动开始。\n' "$(date '+%Y-%m-%d %H:%M:%S')"
status=0
/bin/bash "$ROOT/client.sh" start || status=$?
printf '%s [boot] 开机启动结束，退出码：%s。\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$status"
exit "$status"
