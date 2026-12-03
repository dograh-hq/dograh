# Devcontainer contributor setup

`setup_local.sh` and `setup_local.ps1` provision the OSS Docker stack for local
deployments. They are not the recommended contributor workflow for this
repository.

For day-to-day development, use `uv run scripts/dev.py setup` and
`uv run scripts/dev.py up` (see `../docs/contribution/setup.mdx`), or the
checked-in devcontainer under `.devcontainer/` (see the Devcontainer section of
`../docs/contribution/reference.mdx`).

The devcontainer flow pins Python 3.13, installs backend and frontend
dependencies in-container, creates a container-specific API env file, and
starts Postgres, Redis, and MinIO automatically.
