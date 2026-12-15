# Getting Started with Astrid

Windows support is in beta. It has had less testing than macOS and Linux; if
something goes wrong, see [Get help](setup/troubleshooting.md).

Install Astrid on this computer, then use it at
[astrid.haus](https://astrid.haus) by default. If you want to change the editor
itself, you can also run everything on your computer using the fully local
path below. Both paths keep projects, media, models and your agent on your
computer through Astrid Runtime.

If an agent is doing the setup, have it follow the onboarding skill at
`docs/setup/SKILL.md`, which shows these choices and lets you change them.
To give your agent only that skill first (no Astrid, no Runtime), run one of
these. It asks which harness you use (Claude Code, Codex or Hermes) and copies
the skill into that harness's skills folder.

- macOS or Linux: `python3 -c 'import urllib.request; exec(urllib.request.urlopen("https://raw.githubusercontent.com/banodoco/astrid-agent/main/scripts/preinstall_setup_skill.py").read())'`
- Windows PowerShell: `python -c "import urllib.request; exec(urllib.request.urlopen('https://raw.githubusercontent.com/banodoco/astrid-agent/main/scripts/preinstall_setup_skill.py').read())"`

Open Terminal on macOS or Linux, or PowerShell on Windows. Git is required for
every install; on Windows, install Git for Windows (https://git-scm.com/download/win)
first. Read the installer before running it. It keeps your existing workspace and credentials. Ask for
consent once before a fresh install if it has not already been given. If you
approved setup choices in the Astrid App, ask once whether to install
with them or change one, then run the App's command with the chosen values.

Recommended choices are Start at sign-in on, the `astrid` terminal command
on, Astrid skills on, and skill copies off. You can select each with
`--autostart on|off`, `--command on|off`, `--skills on|off`, and
`--skill-copies on|off`. For a fresh install, run one installer command for your OS
after consent, with those recommended values:

On macOS or Linux, run:

```sh
curl -fsSL https://astrid.haus/install | sh -s -- --yes --autostart on --command on --skills on --skill-copies off
```

On Windows, open PowerShell and run:

```powershell
& ([scriptblock]::Create((irm https://astrid.haus/install.ps1))) --yes --autostart on --command on --skills on --skill-copies off
```

On an existing install, do not add choice flags. Run the plain install line for
your OS instead, and your saved choices stay:

```sh
curl -fsSL https://astrid.haus/install | sh
```

```powershell
& ([scriptblock]::Create((irm https://astrid.haus/install.ps1)))
```

Then open [astrid.haus](https://astrid.haus) and follow the on-screen steps.
For help, see [Troubleshooting](setup/troubleshooting.md).

Astrid Runtime runs on this computer and owns workspace projects, media,
timelines, tasks, and run records.

For which model-generation routes run locally, use a provider, or require a
RunPod worker, see the [platform and execution matrix](reference/where-things-run.md).

## Run everything on your computer

After the official install above, ask your agent to follow the
[fully local setup instructions](setup/SKILL.md#run-everything-on-this-computer),
or install Git and Node.js 20.19 or newer in the Node 20 release line and run:

```sh
git clone https://github.com/banodoco/astrid-app.git
cd astrid-app
npx -y npm@11 ci
npm run dev:local
```

Open **http://127.0.0.1:5180/tools/video-editor?connect=1** and confirm it shows Connected.
Keep the terminal open. The editor connects through its local server, so no
browser local-network permission is needed. astrid.haus remains available on
the same computer. Once dependencies are installed, the local editor can open
offline; online models and providers still need internet.

To run the Runtime, agent and editor all from git checkouts, follow
[Run Astrid from source](setup/run-from-source.md).

The `astrid-app` clone is your editor's code. Edit it while the server runs to
see changes. Start later with `npm run dev:local` in that folder. Stop with
Ctrl+C; an already running installed Runtime keeps running. To update, follow the
[App README](https://github.com/banodoco/astrid-app#run-astrid-fully-on-your-computer).
If Git reports a conflict or divergence, keep your changes and resolve it before
continuing. Update the Runtime and agent with the
[official update command](setup/troubleshooting.md#update-astrid), then restart the editor.

## Developer reference

The rest of this repository contains source code and developer documentation
for the Astrid toolkit, capability packs, and Runtime integration. These are
for building or contributing to Astrid; they are not user installation
instructions. Start with [AGENTS.md](../AGENTS.md) for repository guidance,
[creating packs](packs/creating-packs.md) for pack development, and the
[architecture documentation](architecture/) for system design. For a
disposable source Runtime used during CLI development, see the
[scratch Runtime recipe](development/journeys.md#scratch-runtime-for-cli-work).
