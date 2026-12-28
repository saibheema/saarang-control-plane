# Run Saarang locally

**Codex CLI is the only supported coding agent.** The free synthetic demo uses built-in Python code. It needs no credentials, model calls, hosted services or GitHub writes. The optional live path uses your configured Codex account and may incur usage charges.

## Docker Compose

Install Git and Docker with Compose v2 and Linux containers. On macOS use Docker Desktop. On Windows use Docker Desktop with Linux containers and run these commands in PowerShell. On Linux use Docker Engine and the Compose plugin. Start the engine and check `docker compose version`.

```sh
git clone https://github.com/saibheema/saarang-control-plane.git
cd saarang-control-plane
docker compose up --build -d --wait
```

The first start downloads Python and PostgreSQL images if needed. The UI binds to `127.0.0.1:8765`. PostgreSQL has no network interface or published port. A migration container applies the planner SQL through a private Unix socket. The synthetic queue and its event journal use SQLite. The browser can run the demo independently of live agent setup.

Get the private link with `docker compose exec app python -m saarang.quickstart url`. Open it in a local browser. Keep the fragment private. The application generates the access token on first start and stores it in the journal volume.

1. Select **Use sample task**, **Create job**, then **On**.
2. Open the job under **Inbox** and choose **Approve plan**.
3. Inspect **Diff** and **Evidence**, then choose **Create demo draft**.
4. Check **Execution** and the job **Timeline**. Expect one simulated draft and five passing candidate checks. Select **Off**.

Use `docker compose down` to stop. Restart with `docker compose up -d --wait`. The named volumes preserve the journal, access token and PostgreSQL data. Keep the same Compose project name and directory. Avoid `down --volumes` for a workspace you intend to keep.

For a port conflict, copy [.env.example](.env.example) to `.env` and set `SAARANG_PORT` to an unused port. Use `docker compose ps -a` and `docker compose logs postgres migrate app` for startup issues. A successful migration exits with code 0. If a browser session loses access, retrieve the private link again.

## Python without Docker

Use Python 3.9+ from the repository root. The synthetic demo uses only the standard library.

```sh
python -m saarang demo
python -m saarang serve --open-browser
```

Use `python3` on macOS/Linux or `py -3` on Windows if needed. Stop the server with Ctrl+C. The default journal is `~/.saarang/demo.sqlite`. Use `--db PATH` for a separate workspace. The optional [native Mac viewer](README.md) requires Xcode tools. The browser UI is the portable entry point.

## Optional live Codex setup

Use a separate Python 3.11+ environment, a dedicated PostgreSQL database, Docker with Linux containers, GitHub CLI with repository read access and Codex CLI. The Compose demo deliberately has no account access, host Docker socket or live provider configuration.

```sh
python -m venv .venv
```

Activate with `source .venv/bin/activate` on macOS/Linux or `.venv\Scripts\Activate.ps1` in Windows PowerShell. Install the planner dependencies with `python -m pip install -r planner/requirements.txt`. Install Codex CLI using the [official setup instructions](https://developers.openai.com/codex/cli/) and sign in interactively. Check `codex --version` and `gh auth status` locally.

Set the variables shown in [.env.example](.env.example) in your shell. Use `export NAME=value` in a POSIX shell or `$env:NAME = "value"` in PowerShell. Use a private connection string and an approved Codex model. Follow the [planner guide](planner/README.md) for repository scope, pinned images, skills, grants and the approval hash. Optional Linear integration uses [separate intake services](control-plane/README.md). Never place live credentials in the repository.

The [testing report](TESTING.md) lists the platforms exercised and the boundaries of the synthetic tests.
