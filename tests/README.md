# Tests

```bat
__ctrl__\rust-dioxus-ctrl.bat test all
__ctrl__\rust-dioxus-ctrl.bat test backend
__ctrl__\rust-dioxus-ctrl.bat test frontend
__ctrl__\rust-dioxus-ctrl.bat test contract
```

| Folder | Runner | What it covers |
|--------|--------|----------------|
| `backend/` | `cargo test` in `backend/` (`[[test]]` targets point here) | Auth, users, notes isolation and caching, private routes. In-memory fakes; no database. |
| `frontend/` | `cargo test --no-default-features` in `frontend/` | API base URL resolution (web vs native), `detail` error parsing. No renderer needed. |
| `contract/` | `python tests/contract/contract_test.py --base URL --local --jobs` | A running API against [CONTRACT.md](../../../../CONTRACT.md). |

`test frontend` also runs `cargo check --target wasm32-unknown-unknown --features web`.

## Deploy (`contract/test_deploy.py`)

Covers the two deploy protocols without a VM, a network or Docker: the stage machine in
`__ctrl__/remote/start-prod.sh` (run for real with a stubbed `docker`), and the names and remote paths
`ship` works out for itself. It is the test that catches an `up` stage which untags the images `ship`
just loaded, and a remote path whose `$HOME` would never expand.

```bat
python tests\contract	est_deploy.py
```

`backend/hardening.rs` (client address, sign-in throttle, security stamp, readiness, error shapes, validation, specification) and `backend/db_policy.rs` (the migration drift rule) are the tests of the shared mechanisms in `backend/src/core`; see [docs/testing.md](../docs/testing.md).
