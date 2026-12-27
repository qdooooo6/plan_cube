# Recurring Work Scheduling

Project owners create recurring-work rules in the web UI or through the MCP tool `create_periodic_work`. Due-work generation is triggered by the host scheduler calling `scripts/periodic_runner.py`. The runner does not hold a long-lived administrator credential and does not add another HTTP write endpoint.

## Enable
Set `CUBE_PERIODIC_ORG=your-org-id` in `.env` (the organization ID is the one created during initialization). For an independent deployment keep `CUBE_TRIAL_MANAGED=false`.

## systemd timer example (every 30 seconds)
Place these two units in `/etc/systemd/system/`, replacing paths with your actual install directory:

`plan-cube-periodic.service`:
```ini
[Unit]
Description=Plan Cube Community periodic work generator
[Service]
Type=oneshot
WorkingDirectory=/opt/plan-cube-community
EnvironmentFile=/opt/plan-cube-community/.env
ExecStart=/opt/plan-cube-community/.venv/bin/python /opt/plan-cube-community/scripts/periodic_runner.py
```

`plan-cube-periodic.timer`:
```ini
[Unit]
Description=Run Plan Cube Community periodic generator every 30s
[Timer]
OnBootSec=30s
OnUnitActiveSec=30s
Unit=plan-cube-periodic.service
[Install]
WantedBy=timers.target
```

Run `sudo systemctl daemon-reload && sudo systemctl enable --now plan-cube-periodic.timer`. You can also validate the same command manually or through cron: `set -a; . ./.env; set +a; .venv/bin/python scripts/periodic_runner.py`.

Before the first real due time, MCP `generate_periodic_rounds(dry_run=true)` previews due slots without writing rounds or advancing the cursor. The runner calls the same `cube.periodic.generate_due` service and still checks contracts, capability versions, independent review assignments, and project permissions.
