# Installation and Configuration

Requirements: Python 3.12+, PostgreSQL 14+, and an HTTPS reverse proxy. Use an independent database and database account for this deployment.

1. `cp .env.example .env`. Fill in an independent PostgreSQL connection string, a `CUBE_TOKEN_PEPPER` generated with `openssl rand -hex 32`, `CUBE_EVIDENCE_ROOT`, and your own HTTPS domain. Do not use wildcards for allowed Origins or MCP Hosts.
2. Run `./scripts/install.sh --install-dir /opt/plan-cube-community --org-id demo-org --org-name "Demo Org" --admin-actor admin`. It installs the isolated Python environment, creates an empty organization and an initial human identity, and writes the deployment fingerprint `_build_stamp.json`; it does not create a default password or issue a token.
3. Run `./scripts/bootstrap_admin.sh --install-dir /opt/plan-cube-community --actor-id admin --login-name admin` to create a web administrator account. The password is entered without echo and must be 12–128 characters; the account is marked to change its password on first login. To issue a one-time machine administrator token instead, add `--machine-token` and store the printed token in the AI client's secure configuration, never in Git or logs. See [admin-guide.md](admin-guide.md) for permissions and account management.
4. Point the HTTPS reverse proxy for both `/` and `/mcp` to the same service. Configure AI clients with a Bearer credential as described in [agent-connection.md](agent-connection.md).
5. Run `./scripts/start.sh --install-dir /opt/plan-cube-community` to start the service. `start.sh` refreshes `_build_stamp.json` and `/health` reports `build_version`, `build_tree_sha256`, and other deployment fingerprint fields. In another shell run `CUBE_BASE_URL=https://your-domain ./scripts/verify.sh --install-dir /opt/plan-cube-community`.

See [.env.example](../../.env.example) for all supported environment variables. For a public deployment keep `CUBE_COOKIE_SECURE=true` and `CUBE_TRIAL_MANAGED=false`. Back up PostgreSQL and the `CUBE_EVIDENCE_ROOT` directory regularly.
