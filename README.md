# Saarang Control Plane

Saarang is a work in progress for managing ticket-driven development from a Mac. The [build plan](BUILD-PLAN.md) describes the target architecture and the release gates.

## Offline demo

Use Python 3.9 or later. The demo needs no packages, accounts or credentials.

```sh
python3 -m saarang demo
python3 -m unittest discover -s tests -v
```

The demo creates a temporary SQLite database, files a synthetic ticket, simulates both approvals, runs a failing baseline and a passing candidate in separate Python processes, and records a simulated draft PR. The JSON output includes the diff, acceptance evidence and ordered history. Only the built-in label fixture runs. The demo never submits a real PR.

## Mac app

From the repository root, use macOS 13 or newer with the Xcode command line tools and Python 3.9+. Build the local app and open it.

```sh
sh mac/build.sh
open mac/.build/Saarang.app
```

The app starts Off. Choose **Use sample task**, **Create job**, then **On**. Approve the plan, inspect the diff and evidence, and create a demo draft. Use **Off** to stop processing. The app keeps the local queue in `~/.saarang/demo.sqlite`. The build is signed for local use. Cloud execution and real tracker connections are future milestones.

The desktop uses a private loopback API and a per-launch session. For browser development, use `python3 -m saarang serve` and open the printed local URL. Treat the URL as a credential. To run the UI test, install Playwright in a separate development environment and make its Node package available to `tests/desktop.cjs`.

## Development reviews

Each milestone gets a separate LLM critic and judge review. The critic looks for defects with concrete reproduction steps. The judge checks the phase requirements against the source, test results and critic findings. Resolve blocking issues and repeat both reviews on the corrected snapshot. Keep raw review inputs and logs outside the repository.
