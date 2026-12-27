# Deployment Validation

1. **Deployment fingerprint**: after install/start, `_build_stamp.json` exists and `/health` reports a non-empty `build_version` and `build_tree_sha256` matching `scripts/stamp_build.py`. A source archive without Git is reported honestly as `build_commit=no-git`.
2. **Secret scan**: `.venv/bin/python scripts/secret_scan.py /opt/plan-cube-community` must print `SECRET_SCAN_PASS`.
3. **Documentation and code consistency**: `.venv/bin/python tools/export_guides.py --check` and `.venv/bin/python tools/gen_overview.py --check` must pass.
4. **Health check**: `curl https://your-domain/health` returns `status=ok` with the current version and fingerprint. `./scripts/verify.sh --install-dir /opt/plan-cube-community` bundles checks 1–3 and the health check.
5. **No default weak passwords**: create the web administrator interactively with a strong password and forced first-login change; machine tokens are generated once by CLI and never stored in the package.
6. **Permission isolation**: credentials from another organization, self-review on the same chain, capability management without an authorized grant, and restricted or private knowledge must be rejected. The included end-to-end example checks representative negative cases.
7. **Real closed loop**: run `examples/community_e2e.py` against an independent test database. It creates a synthetic organization, workstation, capability and mount, runs plan review and publishing, task claiming/submission, capability version and fingerprint evidence, independent review, knowledge confirmation and MCP calls, and waits for an actual recurring-work due slot to verify generated task capability usage. Success prints `COMMUNITY_E2E_PASS`. Never point the example at production data.
