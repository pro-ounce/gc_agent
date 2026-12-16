# GC Agent push-deploy webhook (event-driven deploy)

Replaces the every-minute `gc-agent-autopull.timer` poll with a GitHub **push** webhook:
GitHub POSTs on each push to `main` → apache proxies it to a localhost receiver → the
receiver verifies the HMAC signature and runs `deploy.sh`. Deploys land within seconds of
a push, and there's no polling.

> **Status: developed but NOT activated.** These files live in the repo for review. Nothing
> on the box, in apache, or in GitHub has been changed. The `git ls-remote` poll (option C,
> in `autopull.sh`) stays the live mechanism until you run the activation steps below.

## Feasibility prerequisite (check first)
A webhook only works if **GitHub can reach the box inbound** over HTTPS. apache here listens
on `:443` for the agent host, but confirm that host is resolvable/reachable from the public
internet (not VPN-only DNS). Quick check from an outside network:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' https://<agent-host>/gc-agent/admin
```

If GitHub cannot reach it, use the self-hosted GitHub Actions runner approach instead (also
event-driven, outbound-only) rather than this webhook.

## Files
| File | Installs to | Purpose |
|------|-------------|---------|
| `webhook-receiver.py` | runs from the checkout | localhost HTTP receiver: verifies HMAC, runs `deploy.sh` |
| `gc-agent-webhook.service` | `/etc/systemd/system/` | runs the receiver as `gcusr` |
| `apache-gc-agent-webhook.conf` | into the agent `:443` vhost | proxies `/gc-agent/deploy-hook` → `127.0.0.1:9008` |

## Activation (one-time, needs sudo + GitHub repo admin)
1. **Secret** (shared with GitHub; never commit it):
   ```bash
   umask 077; openssl rand -hex 32 > /apps/gc_agent/deploy/webhook/secret
   chown gcusr:gcgrp /apps/gc_agent/deploy/webhook/secret
   ```
2. **Receiver service:**
   ```bash
   sudo cp /apps/gc_agent/deploy/webhook/gc-agent-webhook.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now gc-agent-webhook.service
   curl -s http://127.0.0.1:9008/health   # -> ok
   ```
3. **apache:** include `apache-gc-agent-webhook.conf` in the agent host's `:443` vhost, then
   ```bash
   sudo a2enmod proxy proxy_http
   sudo apachectl configtest && sudo systemctl reload apache2
   ```
4. **GitHub webhook** (repo → Settings → Webhooks → Add webhook):
   - Payload URL: `https://<agent-host>/gc-agent/deploy-hook`
   - Content type: `application/json`
   - Secret: the value from step 1
   - Events: **Just the push event**
   - Use **"Redeliver"** on the first delivery to test; the receiver logs to the journal:
     ```bash
     journalctl -u gc-agent-webhook -f
     ```
5. **Retire the poll** once a redelivery deploys cleanly:
   ```bash
   sudo systemctl disable --now gc-agent-autopull.timer
   ```
   (Keep `autopull.sh`/the timer unit in place as a fallback you can re-enable.)

## Security notes
- The receiver **only** deploys on a request whose `X-Hub-Signature-256` HMAC matches the
  secret (constant-time compare) **and** whose event is `push` to `main`. Anything else is
  rejected/ignored — an unauthenticated request never triggers a deploy.
- It binds to `127.0.0.1`; only apache (TLS-terminated) can reach it.
- Deploys are serialized; a burst of pushes coalesces into one trailing deploy.
- The secret lives in a `0600` file, not in the unit or the repo.

## Rollback
`sudo systemctl disable --now gc-agent-webhook.service`, remove the apache include + reload,
delete the GitHub webhook, and `sudo systemctl enable --now gc-agent-autopull.timer`.
