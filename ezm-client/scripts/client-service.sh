#!/usr/bin/env bash
# 读取出口模式与对应配置；出口配置不可用时保留监听并拒绝转发。
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1
# 管理命令及核心使用自身配置，不继承终端的代理与预加载。
unset LD_PRELOAD HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy NO_PROXY no_proxy
unset PROXYCHAINS_CONF_FILE PROXYCHAINS_QUIET_MODE _MIHOMO_PROXY_SNAPSHOT
ROOT="$(cd -- "${BASH_SOURCE[0]%/*}/.." && pwd -P)"
source "$ROOT/scripts/terminal-env.sh"
source "$ROOT/scripts/dependencies.sh"
# Managed starts have already prepared these dependencies in start_proxy.
if [[ "${1:-}" != --managed ]]; then client_dependencies service; fi
CORE="${ROOT}/bin/mihomo_1.19.33"
CONFIG="$ROOT/runtime/mihomo.json"
umask 077
service_note() {
  printf '%s [mihomo] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" >&2
}
[[ -x "$CORE" ]] || { echo '缺少仓库自带的 bin/mihomo_1.19.33，请重新获取完整项目' >&2; exit 1; }
mkdir -p "$ROOT/runtime" "$ROOT/config/links"
# The interactive start already holds management.lock while waiting for readiness.
# A direct/cron start must acquire it itself and release it before exec.
STARTUP_LOCK=0
if (($# > 1)); then echo '后台入口参数无效。' >&2; exit 1; fi
case "${1:-}" in
  --managed) ;;
  '')
    exec 8>"$ROOT/runtime/management.lock"
    flock -w 45 8 || { echo '其他管理操作尚未结束，未启动。' >&2; exit 1; }
    STARTUP_LOCK=1
    ;;
  *) echo '后台入口参数无效。' >&2; exit 1 ;;
esac
exec 9>"$ROOT/runtime/service.lock"
flock -n 9 || exit 0
for protocol in vless vmess hysteria2 trojan shadowsocks tuic anytls; do
  [[ -e "$ROOT/config/links/$protocol.link" ]] || : > "$ROOT/config/links/$protocol.link"
done
_mihomo_ensure_ports "$ROOT"
mode="$(_mihomo_load_mode "$ROOT")"
_mihomo_write_text "$ROOT/config/mode.activate" "$mode"
if [[ "$mode" == ssh_reverse ]]; then
  reverse_port="$(_mihomo_reverse_port "$ROOT")"
  [[ "$reverse_port" != "$PROXY_PORT" ]] || { echo 'SSH 转发端口不能与代理入口相同。' >&2; exit 1; }
  _mihomo_write_text "$ROOT/config/ports/ssh_reverse.port" "$reverse_port"
fi
_mihomo_check_available_ports "$ROOT" "$PROXY_PORT"
_mihomo_write_text "$ROOT/runtime/mihomo.pid" "$$"
trap 'rm -f "$ROOT/runtime/mihomo.pid"' EXIT
if [[ "$mode" != ssh_reverse ]]; then
  for _ in $(seq 1 30); do
    if ip route show default 2>/dev/null | grep . >/dev/null; then break; fi
    sleep 1
  done
fi
export MIHOMO_ROOT="$ROOT" MIHOMO_PROFILE="$mode" MIHOMO_PORT="$PROXY_PORT"
if [[ "$mode" == ssh_reverse ]]; then
  MIHOMO_LINK="$reverse_port"
  service_note "反向转发端口: 127.0.0.1:$reverse_port（仅支持 TCP）。"
elif [[ "$mode" == direct ]]; then
  MIHOMO_LINK=''
else
  MIHOMO_LINK="$(cat -- "$ROOT/config/links/$mode.link")"
fi
export MIHOMO_LINK
reject_config() {
  python3 - "$ROOT" "$PROXY_PORT" "$CONFIG" <<'PY'
import sys,json,os
from pathlib import Path
sys.path.insert(0,sys.argv[1]+'/scripts')
from link_config import config
p=Path(sys.argv[3]);t=p.with_name(p.name+f'.{os.getpid()}.tmp')
t.write_text(json.dumps(config(None,sys.argv[2]))+'\n');t.chmod(0o600);t.replace(p)
PY
  service_note '出口配置不可用，保留混合入口并拒绝转发。'
}
if ! python3 "$ROOT/scripts/link_config.py" "$CONFIG"; then reject_config; fi
# QUIC outbounds may build their TLS pools before mihomo applies global custom CAs.
# Supply the same explicitly imported CAs at process startup; keep system trust.
if python3 - "$CONFIG" "$ROOT/runtime/ca-bundle.pem" <<'PY_CA'
import json,os,ssl,sys
from pathlib import Path
certs=json.loads(Path(sys.argv[1]).read_text()).get('tls',{}).get('custom-certifactes',[])
if not certs:sys.exit(1)
system=os.environ.get('SSL_CERT_FILE') or ssl.get_default_verify_paths().cafile
base=Path(system).read_text() if system and Path(system).is_file() else ''
p=Path(sys.argv[2]);p.write_text(base+'\n'+'\n'.join(certs));p.chmod(0o600)
PY_CA
then export SSL_CERT_FILE="$ROOT/runtime/ca-bundle.pem"; fi
if ! "$CORE" -t -d "$ROOT/runtime" -f "$CONFIG" > "$ROOT/runtime/config-check.log" 2>&1; then
  service_note '核心配置校验失败，保留混合入口并拒绝转发。'
  reject_config
fi
# Credentials are only needed for parsing, not as exported process environment.
unset MIHOMO_LINK MIHOMO_PROFILE MIHOMO_PORT MIHOMO_ROOT
_mihomo_write_text "$ROOT/runtime/mode.running" "$mode"
service_note "启动模式 $mode，混合入口 127.0.0.1:$PROXY_PORT。"
if [[ "$STARTUP_LOCK" == 1 ]]; then exec 8>&-; fi
python3 "$ROOT/scripts/permissions.py"
exec "$CORE" -d "$ROOT/runtime" -f "$CONFIG"
