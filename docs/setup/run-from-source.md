# Run Astrid from source

Use this when you work on the Runtime, the agent or the editor from git
checkouts instead of the installed program. It was tested on Linux and macOS
with `astrid-runtime`, `astrid-agent` and `astrid-app` on `release/18/main`
(in development; `release/17/main` is the last finished release).
Use absolute paths below. Keep the three checkouts side by side.

Prerequisites: Git, Python 3.11 or newer, FFmpeg on `PATH`, Node.js **20.19.4**
(with npm **10.8.2**, which that Node release bundles) for the Remotion renderer,
a headless Chrome or `chrome-headless-shell` binary, and Bun **1.3.14** (the chat
service runs on it).

## 1. Install one Python environment

```sh
git clone https://github.com/banodoco/astrid-runtime
git clone https://github.com/banodoco/astrid-agent
git clone https://github.com/banodoco/astrid-app
python3 -m venv ~/astrid-venv
. ~/astrid-venv/bin/activate
pip install -e astrid-runtime -e astrid-agent
```

Run the `pip` line from the folder that holds the clones. Activate the venv in
every terminal you use for these commands.

## 2. Install the Remotion renderer

Get exactly Node 20.19.4 first (the repo's `.node-version` pins it), for example
with `fnm install 20.19.4` or `nvm install 20.19.4`, or by unpacking the
v20.19.4 tarball from nodejs.org and using its `bin` folder. Then check:

```sh
cd astrid-agent/remotion
node -v && npm -v    # must print v20.19.4 and 10.8.2
npm ci
```

Remotion's `package.json` pins these versions exactly, and engine-strict installs
refuse other Node releases.

## 3. Set the environment, then start the Runtime

The Runtime's render host inherits the environment it was started with. CLI
commands do not pass it on, so set these variables **before** `run`:

```sh
export PATH=/absolute/path/to/node-20.19.4/bin:$PATH
export ASTRID_REMOTION_BROWSER_EXECUTABLE=/absolute/path/to/chrome-headless-shell
export ASTRID_CHECKOUT=/absolute/path/to/astrid-agent
export RUNTIME_CHECKOUT=/absolute/path/to/astrid-runtime
export PYTHONPATH="$ASTRID_CHECKOUT:$RUNTIME_CHECKOUT"
export DATA=$HOME/astrid-scratch        # disposable; any empty path
mkdir -p "$DATA"
```

`PYTHONPATH` is what makes both checkouts importable, and it must be set in
every terminal — not only the one running the Runtime. Without it the first
command fails with `ModuleNotFoundError: No module named 'runtime_protocol'`,
from `astrid.core.pack.cli`, `astrid.services` and `astrid_runtime` alike. Skip
it only if step 1's `pip install -e` put both packages in your venv.

```sh
# The Runtime starts the agent's services (the pack host and chat) only from a
# declaration named in the manifest. Without it the chat panel reports that
# chat is not running.
python -m astrid.services declare --source-checkout "$ASTRID_CHECKOUT" \
  --data-root "$DATA" --bun "$(command -v bun)" > "$DATA/services.json"

python - <<'PY'
import json, os
from pathlib import Path
data = Path(os.environ["DATA"])
(data / "source-manifest.json").write_text(json.dumps({
    "profile": "astrid",
    "source_checkout": os.environ["ASTRID_CHECKOUT"],
    "runtime_checkout": os.environ["RUNTIME_CHECKOUT"],
    "runtime_environment": os.environ["VIRTUAL_ENV"],
    "service_declaration": str(data / "services.json"),
}, indent=2) + "\n", encoding="utf-8")
PY

python -m astrid_runtime workspace create --profile astrid \
  --data-root "$DATA" --realm-root "$DATA/runtime/realms/scratch" \
  --realm-id scratch --source-manifest "$DATA/source-manifest.json" \
  --process-control sandbox --json

python -m astrid_runtime run --profile astrid --data-root "$DATA" \
  --source-manifest "$DATA/source-manifest.json" --hosted-origin off
```

Start it with `run`, not `up`. `up` re-executes the Runtime as a detached child
through `astrid_runtime.custody_broker`, which Python starts with `-I`; an
isolated interpreter ignores `PYTHONPATH`, so from checkouts alone the child
cannot import `astrid_runtime`, its custody registration never arrives, and `up`
answers `Runtime rollback cleanup remains uncertain; support state retained.`
after a ten-second admission timeout. `up`, `restart` and `down` need step 1's
install. `run` starts in the foreground in your own interpreter and works either
way; stop it with Ctrl+C.

`run` stays in the foreground and prints nothing for a while. Its log goes to the
platform log directory, not to `--data-root`:

- Linux: `${XDG_STATE_HOME:-$HOME/.local/state}/astrid-runtime/logs/runtime.log`
- macOS: `~/Library/Logs/Astrid Runtime/runtime.log`

Use `tail -f` on that file to watch it. Stop the Runtime with Ctrl+C.

**Restart after source edits.** The Runtime checks the checkouts' identity when it
starts. After you change code in `astrid-agent` or `astrid-runtime`, or change any
variable above, restart it. If you see "An older Astrid is still running. Restart
it after its running tasks finish.", run the same environment and
`python -m astrid_runtime restart --profile astrid --data-root "$DATA" --source-manifest "$DATA/source-manifest.json"`
once running tasks finish, or stop with Ctrl+C and start `run` again.

**Restart after installing Remotion packages.** The Runtime validates Remotion
when it launches. If you run `npm ci` in `remotion/` while it is running, renders
fail with "missing or invalid launch validation" until you restart it as above.

**A second checkout beside an existing Astrid.** To try a branch without touching
an installed or already-running Astrid, give the second checkout its own Runtime:

- its own `remotion/node_modules`, installed with `npm ci` as in step 2. A symlink
  to another checkout's copy is refused when the render starts ("installed
  Remotion package escapes the project");
- its own empty `DATA`, with its own source manifest and `workspace create`, as
  above;
- optionally, on Linux, its own `XDG_STATE_HOME` (for example
  `export XDG_STATE_HOME=$DATA/state`), so the two Runtimes don't write to the
  same `runtime.log`.

Then start it with `run` as above and point the CLI at that `DATA` (step 4). The
CLI refuses a Runtime started from other checkouts ("An older Astrid is still
running"), so don't reuse the existing data root. The second Runtime starts with
an empty workspace: copying an existing workspace into it is not supported yet.

## 4. Use the CLI

With the Runtime running in another terminal, point the `astrid` commands at the
same data root and source checkout. This is the source-checkout form of the
installed `run-astrid` launcher:

```sh
export ASTRID_RUNTIME_DATA_ROOT="$DATA"
python -m astrid status
python -m astrid projects list
```

`PYTHONPATH` from step 3 must still be set. The skills' `run-astrid` paths do not
exist in a source setup; use `python -m astrid` in their place.

## 5. Run the editor from source

Chat needs no editor flag: the Runtime from step 3 starts it. Once `run` is up,
`$DATA/runtime/chat.json` appears within a few seconds. If you started the
Runtime without the declaration, add it to the manifest as in step 3, then
restart the Runtime.

```sh
cd astrid-app
export PATH=/absolute/path/to/node-20.19.4/bin:$PATH
npx -y npm@11 ci
ASTRID_APP_LOOPBACK_ORIGIN=off ASTRID_RUNTIME_PYTHON="$VIRTUAL_ENV/bin/python" \
  npm run dev:local -- \
  --data-root "$DATA" --runtime "$RUNTIME_CHECKOUT" --astrid "$ASTRID_CHECKOUT"
```

`ASTRID_APP_LOOPBACK_ORIGIN=off` matches the Runtime's `--hosted-origin off` from
step 3. Without it the launcher stops with "Astrid's engine is running without a
door for https://astrid.haus".

`npm ci` may warn that some install scripts were not run. The editor still works.
Open `http://127.0.0.1:5180/tools/video-editor?connect=1` and confirm it shows
Connected. For one timeline, add `&project=<project-id>&timeline=<timeline>`.
If the chat panel says chat is not running, check that `$DATA/runtime/chat.json` exists.
