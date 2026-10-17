#!/usr/bin/env bash
# Install or update mimonade2 as a systemd service. Needs only python3 (3.10+) and,
# for YAML configs, python3-yaml (preinstalled on most distros). No pip, no venv.
#
#   sudo ./deploy/install.sh            # install / update code + unit
#   sudo ./deploy/install.sh --user someuser  # run as an existing user (e.g. to use its SSH keys)
set -euo pipefail

RUN_USER=mimonade2
while [[ $# -gt 0 ]]; do
  case "$1" in
    --user) RUN_USER="$2"; shift 2 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done

SRC="$(cd "$(dirname "$0")/.." && pwd)"
DEST=/opt/mimonade2

python3 -c 'import sys; assert sys.version_info >= (3, 10), "python 3.10+ required"'
python3 -c 'import yaml' 2>/dev/null || echo "note: python3-yaml missing - use a .json config or install python3-yaml"

if [[ "$RUN_USER" == "mimonade2" ]] && ! id mimonade2 >/dev/null 2>&1; then
  useradd --system --home /var/lib/mimonade2 --shell /usr/sbin/nologin mimonade2
fi

install -d -m 0755 "$DEST"
rm -rf "$DEST/mimonade2"
cp -r "$SRC/mimonade2" "$DEST/"
find "$DEST/mimonade2" -name '__pycache__' -prune -exec rm -rf {} +

install -d -m 0750 -o root -g "$(id -gn "$RUN_USER")" /etc/mimonade2
if [[ ! -f /etc/mimonade2/config.yaml ]]; then
  install -m 0640 -o root -g "$(id -gn "$RUN_USER")" "$SRC/config.example.yaml" /etc/mimonade2/config.yaml
  echo "created /etc/mimonade2/config.yaml - edit it (or generate one with 'import-legacy')"
fi
if [[ ! -f /etc/mimonade2/mimonade2.env ]]; then
  install -m 0600 -o root -g root /dev/null /etc/mimonade2/mimonade2.env
  echo "MIMONADE2_API_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')" \
    >> /etc/mimonade2/mimonade2.env
  echo "created /etc/mimonade2/mimonade2.env with a random API token"
fi

sed "s/^User=.*/User=$RUN_USER/; s/^Group=.*/Group=$(id -gn "$RUN_USER")/" \
  "$SRC/deploy/mimonade2.service" > /etc/systemd/system/mimonade2.service
systemctl daemon-reload

# Check the config as the service will see it: as RUN_USER, with the secrets from the env file
# (systemd's EnvironmentFile=). Exported in a subshell and kept by sudo, so they never appear in argv.
(
  cd "$DEST"
  names=()
  if [[ -f /etc/mimonade2/mimonade2.env ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
      [[ "$line" =~ ^[[:space:]]*(#|\;|$) ]] && continue
      [[ "$line" =~ ^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]] || continue
      k="${BASH_REMATCH[1]}" v="${BASH_REMATCH[2]}"
      if [[ "$v" =~ ^\"(.*)\"$ || "$v" =~ ^\'(.*)\'$ ]]; then v="${BASH_REMATCH[1]}"; fi
      export "$k=$v"; names+=("$k")
    done < /etc/mimonade2/mimonade2.env
  fi
  keep=$(IFS=,; echo "${names[*]}")
  sudo -u "$RUN_USER" ${keep:+--preserve-env="$keep"} python3 -m mimonade2 --config /etc/mimonade2/config.yaml check-config
) || {
  echo "config invalid - fix /etc/mimonade2/config.yaml, then: systemctl enable --now mimonade2"; exit 1; }

if systemctl is-active --quiet mimonade2; then
  systemctl restart mimonade2 && echo "mimonade2 restarted"
else
  echo "ready: systemctl enable --now mimonade2"
fi
