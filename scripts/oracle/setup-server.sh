#!/usr/bin/env bash
# One-time setup of an Oracle Cloud "Always Free" VM for DocuFlow (docs/runbooks/oracle.md).
# Run as the default `ubuntu` user (it uses sudo) on Ubuntu 22.04/24.04, Ampere A1 (ARM):
#
#   curl -fsSL https://raw.githubusercontent.com/AdithyaD24/docuflow-backend/main/scripts/oracle/setup-server.sh -o setup.sh
#   less setup.sh            # read it first
#   bash setup.sh [DOMAIN]   # default: <public-ip>.sslip.io (free DNS that points at the IP)
#
# It installs Docker, opens ports 80/443 in the VM's own firewall (Oracle images block them
# even after the VCN security list allows them), clones both repositories into /opt/docuflow,
# writes .env.production with generated secrets, and adds a nightly database backup.
# It starts nothing: the first "Deploy (Oracle)" run in GitHub Actions does that.
set -euo pipefail

BASE=/opt/docuflow
BACKEND_REPO=https://github.com/AdithyaD24/docuflow-backend.git
FRONTEND_REPO=https://github.com/AdithyaD24/docuflow-frontend.git

say() { printf '\n\033[1m== %s\033[0m\n' "$*"; }

[[ "$(id -u)" != 0 ]] || { echo "run as the ubuntu user, not root" >&2; exit 1; }
mem_gb=$(awk '/MemTotal/ {printf "%d", $2/1024/1024}' /proc/meminfo)
if (( mem_gb < 6 )); then
  echo "warning: ${mem_gb} GB RAM; DocuFlow needs ~6 GB (use the Ampere A1 shape with 4 OCPU / 24 GB)" >&2
fi

say "System updates and automatic security upgrades"
sudo apt-get update -q
sudo DEBIAN_FRONTEND=noninteractive apt-get upgrade -yq
sudo DEBIAN_FRONTEND=noninteractive apt-get install -yq ca-certificates curl git unattended-upgrades iptables-persistent
sudo dpkg-reconfigure -f noninteractive unattended-upgrades

say "Docker"
if ! command -v docker >/dev/null; then
  sudo install -m 0755 -d /etc/apt/keyrings
  sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
    | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
  sudo apt-get update -q
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -yq docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
sudo usermod -aG docker "$USER"
# Keep container logs from filling the disk.
echo '{"log-driver":"local","log-opts":{"max-size":"20m","max-file":"5"}}' | sudo tee /etc/docker/daemon.json >/dev/null
sudo systemctl enable --now docker
sudo systemctl restart docker

say "Firewall: allow HTTP/HTTPS (Oracle images REJECT everything but SSH by default)"
for rule in "-p tcp --dport 80" "-p tcp --dport 443" "-p udp --dport 443"; do
  # shellcheck disable=SC2086
  sudo iptables -C INPUT $rule -m state --state NEW -j ACCEPT 2>/dev/null && continue
  # Insert before the image's catch-all REJECT rule (appending after it would never match).
  pos=$(sudo iptables -L INPUT --line-numbers -n | awk '$2 == "REJECT" {print $1; exit}')
  if [[ -n "$pos" ]]; then
    sudo iptables -I INPUT "$pos" $rule -m state --state NEW -j ACCEPT
  else
    sudo iptables -A INPUT $rule -m state --state NEW -j ACCEPT
  fi
done
sudo netfilter-persistent save

say "Code in $BASE"
sudo mkdir -p "$BASE" && sudo chown "$USER:$USER" "$BASE"
[[ -d "$BASE/docuflow-backend/.git" ]] || git clone -q "$BACKEND_REPO" "$BASE/docuflow-backend"
[[ -d "$BASE/docuflow-frontend/.git" ]] || git clone -q "$FRONTEND_REPO" "$BASE/docuflow-frontend"

say "Settings (.env.production)"
cd "$BASE/docuflow-backend"
if [[ ! -f .env.production ]]; then
  ip=$(curl -fsS https://checkip.amazonaws.com | tr -d '[:space:]')
  domain="${1:-${ip//./-}.sslip.io}"
  secret() { openssl rand -hex "$1"; }
  sed -e "s|^DOMAIN=.*|DOMAIN=$domain|" \
      -e "s|^S3_DOMAIN=.*|S3_DOMAIN=files.$domain|" \
      -e "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=$(secret 20)|" \
      -e "s|^S3_SECRET_KEY=.*|S3_SECRET_KEY=$(secret 20)|" \
      -e "s|^JWT_SECRET=.*|JWT_SECRET=$(secret 32)|" \
      -e "s|^METRICS_TOKEN=.*|METRICS_TOKEN=$(secret 16)|" \
      .env.production.example > .env.production
  chmod 600 .env.production
  echo "wrote .env.production for https://$domain (edit it for SMTP or AI settings)"
else
  echo ".env.production already exists; left unchanged"
fi

say "Nightly database backup (03:15, keeps 14 days, in $BASE/backups)"
mkdir -p "$BASE/backups"
cat > "$BASE/backup.sh" <<BACKUP
#!/usr/bin/env bash
set -euo pipefail
cd "$BASE/docuflow-backend"
out="$BASE/backups/docuflow-\$(date -u +%Y%m%dT%H%M%SZ).dump"
docker compose -f docker-compose.prod.yml --env-file .env.production --env-file .deploy.env \\
  exec -T postgres pg_dump -U docuflow -d docuflow --format=custom --compress=6 > "\$out"
sha256sum "\$out" | awk '{print \$1}' > "\$out.sha256"
find "$BASE/backups" -name 'docuflow-*' -mtime +14 -delete
BACKUP
chmod +x "$BASE/backup.sh"
( crontab -l 2>/dev/null | grep -v docuflow; echo "15 3 * * * $BASE/backup.sh >> $BASE/backups/backup.log 2>&1 # docuflow" ) | crontab -

say "Done"
cat <<NEXT
Next (docs/runbooks/oracle.md):
  1. In the Oracle console, allow TCP 80 and 443 (and UDP 443) in the VCN security list.
  2. Add the GitHub secrets/variables listed in the runbook to BOTH repositories.
  3. Run "Deploy (Oracle)" in docuflow-backend first, then in docuflow-frontend
     (nginx needs the API running; after that, every push to main deploys itself).
  The app will be at https://$(grep -E '^DOMAIN=' "$BASE/docuflow-backend/.env.production" | cut -d= -f2-)
Log out and back in once so the docker group applies to your shell.
NEXT
