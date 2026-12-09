#!/usr/bin/env bash
# GoatFi launcher for Ubuntu: installs on first run, then runs the TUI.
#   bash goatfi.sh                -> real Wi-Fi (asks for sudo password); GoatFi asks which interface
#   bash goatfi.sh --iface wlan1  -> use a specific Wi-Fi interface, skip the picker
#   bash goatfi.sh --mock         -> fake venue, for practice
#   bash goatfi.sh creds.csv      -> nearest AP per SSID from an ssid,psk CSV (same as --csv creds.csv)
# GoatFi itself borrows the interface (NetworkManager/iwd) and gives it back when you quit.
set -e
# We cd into the repo below, so make every path argument absolute first (relative to where you ran this).
abspath() { case "$1" in /*) printf '%s' "$1" ;; "~"|"~/"*) printf '%s' "$HOME${1#"~"}" ;; *) printf '%s/%s' "$PWD" "$1" ;; esac; }
ARGS=()
NEXT_IS_PATH=0
NEXT_IS_RAW=0
HAVE_CSV=0
for a in "$@"; do
  if [ "$NEXT_IS_PATH" = 1 ]; then
    ARGS+=("$(abspath "$a")"); NEXT_IS_PATH=0; continue
  fi
  if [ "$NEXT_IS_RAW" = 1 ]; then     # value of another flag (--location foo.csv): leave it alone
    ARGS+=("$a"); NEXT_IS_RAW=0; continue
  fi
  case "$a" in
    --csv|-c|--config) ARGS+=("$a"); NEXT_IS_PATH=1; [ "$a" = --csv ] && HAVE_CSV=1 ;;
    --csv=*|--config=*) ARGS+=("${a%%=*}=$(abspath "${a#*=}")"); [ "${a%%=*}" = --csv ] && HAVE_CSV=1 ;;
    -c=*)               ARGS+=(-c "$(abspath "${a#-c=}")") ;;
    -c?*)               ARGS+=(-c "$(abspath "${a#-c}")") ;;
    --location|--vendor|--oui|--iface|--mode|--seed|--rescan-every|--try-others) ARGS+=("$a"); NEXT_IS_RAW=1 ;;
    *.[cC][sS][vV])     # the first bare .csv on the line is the credentials file (same as --csv creds.csv)
      if [ "$HAVE_CSV" = 1 ]; then ARGS+=("$a"); continue; fi
      HAVE_CSV=1
      if [ ! -f "$a" ]; then echo "goatfi: file not found: $a" >&2; exit 2; fi
      ARGS+=(--csv "$(abspath "$a")") ;;
    *) ARGS+=("$a") ;;
  esac
done
set -- ${ARGS[@]+"${ARGS[@]}"}
D="$(cd "$(dirname "$0")" && pwd)"
cd "$D"

if [ ! -x .venv/bin/goatfi ]; then
  echo "🐐 First run: installing (needs internet)..."
  sudo apt-get update
  sudo apt-get install -y python3-venv wpasupplicant iw iputils-arping iputils-ping dnsutils curl isc-dhcp-client rfkill
  python3 -m venv .venv
  .venv/bin/pip install -e .
fi

for a in "$@"; do
  [ "$a" = "--mock" ] && exec .venv/bin/goatfi "$@"
done

[ -f goatfi.yaml ] || echo 'dhcp_client: dhclient' > goatfi.yaml
exec sudo .venv/bin/goatfi -c goatfi.yaml "$@"
