# Runbook: free hosting on Oracle Cloud with CI/CD

DocuFlow runs on one Oracle Cloud **Always Free** Ampere A1 VM (ARM64) using
`docker-compose.prod.yml` (D-076). GitHub Actions deploys every green commit on `main` (D-077).

```
push to main ─► CI (tests, lint, compose stack, deploy + rollback drill)
                 │ green
                 ▼
      Deploy (Oracle):  check ─► build ARM64 image (ubuntu-24.04-arm) ─► push ghcr.io/adithyad24/<repo>:<sha>
                                                                  │
                         SSH to the VM ─► scripts/deploy_server.sh ─► healthy? ── no ─► roll back, fail the run
                                                                  │ yes
                                                                  ▼
                                               smoke test the public URL
```

Both repositories have their own `Deploy (Oracle)` workflow. Until the `ORACLE_HOST` variable
exists, the workflow skips with a notice, so nothing fails before the server is ready.

## What it costs

Nothing, within Oracle's Always Free limits: up to 4 OCPU and 24 GB of RAM of Ampere A1, a
200 GB boot volume and 10 TB of outbound traffic a month. Check Oracle's current Always Free
terms when you sign up. GHCR and the GitHub ARM runners are free for public repositories.
`sslip.io` gives a free domain name, and Caddy gets free Let's Encrypt certificates.

Oracle asks for a card to verify your identity. It doesn't charge it while the account stays
on **Always Free** (don't upgrade to Pay As You Go). Idle free VMs can be reclaimed; a
running DocuFlow isn't idle.

## One-time setup (about 30 minutes)

### 1. Create the VM

1. Sign up at <https://www.oracle.com/cloud/free/> and pick a home region near your users.
   Free A1 capacity is per region, and you can't change the home region later.
2. Go to **Compute → Instances → Create instance**:
   - Image: **Canonical Ubuntu 24.04**.
   - Shape: **Ampere → VM.Standard.A1.Flex**, **4 OCPU, 24 GB** (the app needs about 6 GB).
   - Networking: a new VCN with a public subnet, and **assign a public IPv4 address**.
   - SSH keys: upload your own public key (for you, not for GitHub).
   - Boot volume: 100 GB or more, which leaves room for documents and backups.

   If you get "Out of capacity", try another availability domain, or try again later.
3. Open the ports: **Networking → Virtual cloud networks → your VCN → Security Lists →
   Default → Add Ingress Rules**, with source `0.0.0.0/0`:
   - TCP destination port 80;
   - TCP destination port 443;
   - UDP destination port 443 (HTTP/3, optional).
4. Optional but recommended: **reserve the public IP** (Networking → IP Management), so it
   survives a VM rebuild. Your sslip.io domain is derived from the IP.

### 2. Prepare the server

```bash
ssh ubuntu@<public-ip>
curl -fsSL https://raw.githubusercontent.com/AdithyaD24/docuflow-backend/main/scripts/oracle/setup-server.sh -o setup.sh
less setup.sh                 # read it first
bash setup.sh                 # or: bash setup.sh docuflow.yourdomain.com
exit                          # log in again so the docker group applies
```

The script does the following:

- installs Docker and automatic security updates;
- opens 80/443 in the VM's own iptables (Oracle's Ubuntu images block them even when the
  security list allows them);
- clones both repositories into `/opt/docuflow`;
- writes `/opt/docuflow/docuflow-backend/.env.production` with generated secrets;
- schedules a nightly `pg_dump` to `/opt/docuflow/backups`.

By default the domain is `<ip-with-dashes>.sslip.io`, and storage is at `files.<that>`. To
use your own domain, point two A records (`app` and `files.app`) at the IP and pass the
domain to the script.

Edit `.env.production` if you want working email or AI:

- **Email:** any SMTP provider works. Brevo, Resend and Mailjet have free tiers.
- **AI:** `AI_ENABLED=true`, `AI_PROVIDER=anthropic` and `ANTHROPIC_API_KEY=...`. The AI
  provider is the only part that costs money; leave AI off to stay free.

### 3. Give GitHub Actions a deploy key

On your own computer:

```bash
ssh-keygen -t ed25519 -N '' -C docuflow-deploy -f docuflow_deploy
ssh-copy-id -i docuflow_deploy.pub ubuntu@<public-ip>   # or append it to ~/.ssh/authorized_keys on the VM
ssh-keyscan -t ed25519 <public-ip> > known_hosts.txt
```

In **both** repositories (`docuflow-backend` and `docuflow-frontend`), go to **Settings →
Secrets and variables → Actions** and add the following.

| Kind | Name | Value |
|---|---|---|
| Secret | `ORACLE_SSH_KEY` | contents of `docuflow_deploy` (the private key) |
| Secret | `ORACLE_SSH_KNOWN_HOSTS` | contents of `known_hosts.txt` |
| Variable | `ORACLE_HOST` | the VM's public IP |
| Variable | `ORACLE_USER` | `ubuntu` (optional, it is the default) |
| Variable | `APP_URL` | `https://<ip-with-dashes>.sslip.io` (as printed by the setup script) |

Then delete the private key file from your computer, or store it in a password manager.

Optionally, under **Settings → Environments → production**, add yourself as a required
reviewer. Every deploy will then wait for one click.

### 4. First deploy

1. **docuflow-backend → Actions → Deploy (Oracle) → Run workflow.** This starts the
   database, storage, ClamAV, migrations, API, realtime, worker and beat. Its smoke test
   fails this first time, because the web server isn't running yet.
2. **docuflow-frontend → Actions → Deploy (Oracle) → Run workflow.** This starts nginx and
   Caddy. Caddy gets the certificates, and the Playwright smoke test opens the live site.
3. Re-run the failed smoke job from step 1: it now passes.
4. Open `APP_URL` and create your account.

From now on, every push to `main` that passes CI deploys itself.

## Day to day

| Task | How |
|---|---|
| See what is deployed | `cat /opt/docuflow/docuflow-backend/.deploy.env` (image tags = commit SHAs) |
| Roll back | Actions → Deploy (Oracle) → Run workflow, with `ref` set to an older SHA |
| Logs | `cd /opt/docuflow/docuflow-backend && make prod-logs`, or `docker compose ... logs -f api worker` |
| Restart one service | `docker compose -f docker-compose.prod.yml --env-file .env.production --env-file .deploy.env restart worker` |
| Backups | `/opt/docuflow/backups/*.dump`, nightly, kept 14 days. Copy them off the VM regularly (see [backup-restore](backup-restore.md) for restoring) |
| Change settings | edit `.env.production`, then re-run the backend deploy (or `docker compose ... up -d`) |
| OS updates | automatic (unattended-upgrades); reboot now and then: `sudo reboot` (containers restart by themselves) |

A failed deploy changes nothing visible. `deploy_server.sh` waits up to four minutes for
`/health/ready` (backend) or the HTTPS page (frontend), and if the new release doesn't
answer, it restores the previous image and commit and fails the workflow with the
containers' logs.

**Migrations still have to be expand → contract** ([deploy](deploy.md)): a rollback runs the
previous code against the already-migrated schema.

## Troubleshooting

- **Site doesn't load and Caddy's logs show ACME errors:** ports 80/443 aren't reachable from
  the internet. Check the security list and run `sudo iptables -L INPUT -n --line-numbers`:
  the ACCEPT rules for 80 and 443 must come before the REJECT rule.
- **Deploy fails at `docker login` or `pull`:** the job's token only grants pull access to
  the image pushed by that same repository. Make sure the build job ran. Or make both GHCR
  packages public under GitHub → Packages → Package settings.
- **`Permission denied (publickey)`:** check that the public key is in
  `~ubuntu/.ssh/authorized_keys` and that `ORACLE_SSH_KEY` holds the whole private key,
  including its BEGIN and END lines.
- **`Host key verification failed`:** the VM was rebuilt. Regenerate `ORACLE_SSH_KNOWN_HOSTS`
  with `ssh-keyscan`.
- **Out of memory:** use the full 24 GB shape. ClamAV alone uses about 1.5 GB.
