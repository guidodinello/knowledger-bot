# Migrating to Oracle Cloud Free Tier

Oracle Cloud Always Free gives you 2 ARM VMs (1 OCPU, 1GB RAM each) that never expire and require no credit card tricks.

## 1. Create an Oracle Cloud account

Sign up at cloud.oracle.com. Choose a home region close to you (can't be changed later).

## 2. Provision a VM

1. Go to **Compute → Instances → Create Instance**
2. Change shape to **Ampere (ARM)** → `VM.Standard.A1.Flex` → 1 OCPU, 1GB RAM
3. Under **Networking**, ensure a public IP is assigned
4. Add your SSH public key (`~/.ssh/id_rsa.pub`)
5. Click **Create**

## 3. Open firewall (if needed)

For a long-polling bot no inbound ports are needed — skip this.

## 4. SSH in and install dependencies

```bash
ssh ubuntu@<your-instance-ip>

# Update and install Docker
sudo apt update && sudo apt upgrade -y
sudo apt install -y docker.io
sudo systemctl enable --now docker
sudo usermod -aG docker ubuntu
# Log out and back in for group change to take effect
```

## 5. Clone the repo and configure

```bash
git clone https://github.com/guidodinello/knowledger-bot.git
cd knowledger-bot
cp .env.example .env
nano .env   # fill in the three variables
```

## 6. Run the bot

```bash
docker build -t knowledger .
docker run -d --name knowledger --restart unless-stopped --env-file .env knowledger
```

Check logs:

```bash
docker logs -f knowledger
```

## 7. Updating the Claude session token

When the token expires, SSH in and run:

```bash
cd knowledger-bot
nano .env   # update CLAUDE_SESSION_TOKEN
docker restart knowledger
```

## 8. Day-2 operations (deploy script)

A `deploy.sh` script at the project root handles common operations from your local machine:

```bash
./deploy.sh env      # push .env.oracle to server and recreate container
./deploy.sh update   # deploy the image CI built for origin/main
./deploy.sh logs     # follow the running container's logs
./deploy.sh history  # print the end of the log file, which survives deploys
./deploy.sh restart  # recreate container (e.g. after manual server edits)
```

Keep `.env.oracle` locally, edit it there, and run `./deploy.sh env` to push.

> **Note:** `docker restart` is not enough for env changes — it reuses the container's
> original environment. You must `rm -f` the container and recreate it to pick up new
> values from `--env-file`.

### When a deploy fails

A push to `main` and the `deploy.sh` commands that recreate the container all run
`scripts/remote_deploy.sh` on the server. It stops the old bot, starts the new one and watches
it for 90 seconds. If the new one exits or restarts in that time, the deploy fails and the old
bot is put back.

Only one can run at a time. A second one fails at once and touches no container, but
`./deploy.sh env` and `cookies` have already replaced their file on the server by then, and the
next deploy reads it.

| Container | What it is |
|-----------|------------|
| `knowledger` | The last bot that passed the 90 seconds. It is the one running, except during a deploy |
| `knowledger-new` | The bot a deploy is watching |
| `knowledger-previous` | The last bot from a different image that passed, stopped |
| `knowledger-failed` | The last one that didn't stay up, stopped |

`docker logs knowledger-failed` on the server shows why the bot didn't stay up. The deploy
doesn't print the bot's logs, because the repo's Actions logs are public. That container is from
the last deploy that got as far as creating one. If a deploy fails before that, its own output
has the error.

If the new bot can't be stopped, the old one isn't started, because two bots would share the
Telegram token and the data folder. The deploy says so and prints the commands to run.

Commands that keep the same image, like `./deploy.sh env` or `restart`, don't change
`knowledger-previous`.

If the server goes down in the middle of a deploy, `knowledger-new` can be left running. Deploy
again: the next deploy sets it aside and goes back to `knowledger` if it fails.

Some things don't go back with the old bot: state files that the new version already rewrote,
and the server's `.env` and `cookies.txt` after a bad `./deploy.sh env` or `cookies`. The old bot
runs with its old settings, but it reads the new `cookies.txt`, and the next deploy reads both.

### Old images

Once the new bot is confirmed, the deploy removes the bot's images that no container on the
server uses, so that they don't fill the disk. The images of the containers above stay. An image
is the bot's only if its repository is the one being deployed, `ghcr.io/<owner>/knowledger`.
Everything else on the server is left alone, and so is any image in doubt. The deploy says how
many it removes and how many stay. If it can't remove them, it says so and still passes. It
gives this up after 5 minutes, and the next deploy goes on with the rest.

The deploy never removes an image without a tag, because it can't be sure whose it is. The bot's
own can be left behind that way, for example when the same commit is built again. To see them
and remove one, on the server:

```bash
docker images --filter dangling=true \
  --filter label=org.opencontainers.image.source=https://github.com/guidodinello/knowledger-bot
docker rmi <IMAGE ID>
```

### Going back by hand

For a deploy that passed but misbehaves later. On the server, with no deploy running:

```bash
docker rm -f knowledger-failed
docker stop -t 30 knowledger && docker rename knowledger knowledger-failed
docker rename knowledger-previous knowledger && docker start knowledger
```

The next push to `main` deploys the new version again, so revert the change too.

### Logs

The bot writes to `~/knowledger-bot/data/logs/knowledger.log` on the server, which survives
deploys. It keeps at most 20 MB, with secrets removed. If `LOG_FILE` is set in the server's
`.env`, it replaces that location, and `./deploy.sh history` says so instead of printing an old
file.

To try a change to `scripts/remote_deploy.sh` without a server:

```bash
scripts/rehearse_deploy.sh
```

## 9. YouTube IP blocking — resolved with residential proxy

Oracle Cloud IPs are blocked by YouTube's transcript API (`RequestBlocked` error).
**Solved by routing through a residential proxy (Decodo PAYG, ~$4/GB).**

### What was tried and why it failed

| Approach | Result |
|----------|--------|
| Cloudflare WARP (proxy mode, `socks5://127.0.0.1:40000`) | Routes through Cloudflare datacenter IPs — also blocked by YouTube |
| Webshare free proxies (`WebshareProxyConfig`) | Free tier uses datacenter IPs — also blocked/rate-limited (429 + Google CAPTCHA redirect) |
| [iplocate/free-proxy-list](https://github.com/iplocate/free-proxy-list) | Open/datacenter proxies — also blocked |

**Key insight:** YouTube blocks all datacenter/cloud provider IPs. Only **residential** proxies
(traffic routed through real home ISP connections) reliably bypass this.

### Current solution — Decodo residential proxy

- **Provider:** [Decodo](https://decodo.com) — $4/GB PAYG, no subscription, 14-day money-back
- **Env var:** `YOUTUBE_PROXY_URL=http://user:password@gate.decodo.com:10001`
- **Integration:** `GenericProxyConfig(http_url=proxy.url)` in `transcript.py`

Credentials live in `.env.oracle` (not committed). Sync with `./deploy.sh env`.

**Cheaper alternative for high volume:** [PacketStream](https://packetstream.io) at $1/GB —
requires contacting sales, no self-serve signup.

### Proxy provider comparison (spiked 2026-05-24)

| Provider | PAYG rate | Free trial | Notes |
|----------|-----------|-----------|-------|
| **PacketStream** | $1/GB | Contact sales | Cheapest, no self-serve |
| **Decodo** ✓ | $4/GB | 3-day, needs CC | Current provider |
| Webshare residential | $3.50/GB | No | Already integrated in lib |
| Bright Data | $8/GB | 7-day, needs CC | Largest pool |
| IPRoyal | $7.35/GB | Vague | Most expensive |

## 10. Troubleshooting

### A1.Flex out of capacity

São Paulo has only one availability domain, so there is no alternative AD to try.
Fall back to **VM.Standard.E2.1.Micro** (AMD, x86_64) — it is also Always Free and
always has capacity. The rest of the guide is identical.

### Public IP not assignable during instance creation

If the "Assign public IPv4" toggle is greyed out with a warning about needing a public
subnet, skip it and assign the IP post-creation:

1. Instance page → **Networking** tab → click the VNIC
2. **IP Addresses** tab → three-dot menu next to the private IP → **Edit**
3. Select **Ephemeral public IP** → Save

### `.env` values must not be quoted

Docker's `--env-file` parser passes values literally — surrounding quotes become part of
the string. Unlike `python-dotenv` (which strips them), Docker will pass `"8713385393"`
as-is, causing `int()` conversion to fail.

Keep values unquoted in `.env.oracle`:

```
ALLOWED_USER_IDS=123456789    # correct
ALLOWED_USER_IDS="123456789"  # wrong — quotes included in value
```
