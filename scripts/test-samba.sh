#!/usr/bin/env bash
# Start a throwaway Samba server for backend/tests/test_live_samba.py.
#
#   sudo scripts/test-samba.sh start   # then run pytest with SMB_TEST_PORT=4455
#   sudo scripts/test-samba.sh stop
#
# It adds two system users (smbtest1, smbtest2) and is meant for CI or a
# disposable container, not for a machine that serves files to anyone.
set -euo pipefail

ROOT=${SMB_TEST_ROOT:-/tmp/smb-web-client-samba}
PORT=${SMB_TEST_PORT:-4455}

stop() {
  if [ -f "$ROOT/run/smbd.pid" ]; then
    kill "$(cat "$ROOT/run/smbd.pid")" 2>/dev/null || true
    rm -f "$ROOT/run/smbd.pid"
  fi
}

case "${1:-}" in
  stop) stop; exit 0 ;;
  start) ;;
  *) echo "usage: $0 start|stop" >&2; exit 2 ;;
esac

stop
mkdir -p "$ROOT"/{run,state,private,share,other}
chmod 755 "$ROOT"
chmod 1777 "$ROOT/share" "$ROOT/other"

cat > "$ROOT/smb.conf" <<CONF
[global]
  server role = standalone server
  smb ports = $PORT
  bind interfaces only = yes
  interfaces = 127.0.0.1
  pid directory = $ROOT/run
  lock directory = $ROOT/state
  state directory = $ROOT/state
  cache directory = $ROOT/state
  ncalrpc dir = $ROOT/run/ncalrpc
  private dir = $ROOT/private
  passdb backend = tdbsam
  log file = $ROOT/smbd.log
  map to guest = never
  disable netbios = yes
  load printers = no

[share]
  path = $ROOT/share
  read only = no

[other]
  path = $ROOT/other
  read only = no
CONF

for n in 1 2; do
  id "smbtest$n" >/dev/null 2>&1 || useradd --no-create-home --shell /usr/sbin/nologin "smbtest$n"
  printf 'test-pass-%s\ntest-pass-%s\n' "$n" "$n" \
    | smbpasswd -c "$ROOT/smb.conf" -s -a "smbtest$n" >/dev/null
done

smbd -s "$ROOT/smb.conf" -D
for _ in $(seq 50); do
  if (exec 3<>"/dev/tcp/127.0.0.1/$PORT") 2>/dev/null; then
    echo "samba ready on 127.0.0.1:$PORT"; exit 0
  fi
  sleep 0.1
done
echo "samba did not start; see $ROOT/smbd.log" >&2
exit 1
