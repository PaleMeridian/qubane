<h1 align="center"><picture><source media="(prefers-color-scheme: dark)" srcset="docs/logo-dark.png"><img src="docs/logo.png" width="374" alt="Qubane"></picture></h1>

**A privacy-focused sandboxed agentic harness that gives each chat its own docker container and only shares the folders you explicitly allow.**

![A chat in Qubane, with one shared folder and changes that wait for review](docs/screenshot.webp)

## Start in one minute

On Windows 10 or 11, in PowerShell:

    irm https://github.com/PaleMeridian/qubane/releases/latest/download/install.ps1 | iex

The page opens in your browser. Sign in with your ChatGPT, Claude, Google or Grok account, or add an OpenAI or Anthropic API key.
The rest (about 600 MB) downloads while you do that, and the browser for the model (1.4 GB) only when a chat first uses it.

You need 10 GB of free space and an Intel or AMD processor. If WSL isn't on yet, Windows asks for your permission and restarts once.
Run the same command again to update. To remove Qubane, use "Installed apps" in Windows Settings.

After that, Qubane is in the Start menu, and while it runs, its icon is next to the clock. There you can open it, let it start with Windows, or quit. Scheduled tasks only run while Qubane does.

**On Linux, or in your own WSL distro,** with Docker Engine and Python 3.11 or newer:

    curl -fL https://github.com/PaleMeridian/qubane/releases/latest/download/qubane.tar.gz | tar xz -C /tmp && bash /tmp/qubane/install.sh
    qubane web

On a desktop, Qubane is in the menu too. For its icon in the panel, install `python3-gi` and `gir1.2-ayatanaappindicator3-0.1` (names on Debian and Ubuntu).
GNOME also needs the AppIndicator extension, which Ubuntu already has.

To remove it, download it again and run `bash /tmp/qubane/uninstall.sh`.

It doesn't run on macOS yet.

## What it does

- **Shares nothing by default.** Add a folder as read-only, with review, or with direct write. The model can ask for one, and you choose.
- **Review changes** before they reach your real files, as a diff, file by file.
- **Runs anything:** shell, packages, web apps, subagents and background work, all inside the chat's container.
- **A browser** you can watch live and take over.
- **Documents, PDFs, tables and diagrams** open beside the chat. Word and Excel files can be edited there.
- **Skills, memory, scheduled tasks and MCP servers.** Memory and servers are switched on for each chat.
- **Persistent mode** for long work: the chat goes on until the task is done, waits when your plan is used up, and goes on after a restart.
- **A spending limit** for API keys, if you want one.
- **Notifications,** if you want them, when a chat is done or needs you while you do something else.
- **ChatGPT, Claude, Gemini and Grok side by side,** and any service that works like the OpenAI or Anthropic API, such as Ollama or LM Studio on your PC. Each chat can change models at any time.

## Architecture

    Your browser
       │  localhost, protected by a key
    Qubane, in its own WSL distro
       ├── Claude Code and Antigravity, each in a container of its own
       ├── ChatGPT, Grok, Anthropic API, OpenAI API, or other services like them
       └── Docker
            ├── chat 1: workspace, and the folders you shared with it
            ├── chat 2
            └── ...

The installer adds a small Linux to WSL that has only Qubane and its Docker in it. Your other distros and their Docker aren't touched,
and removing Qubane gives back all the space.

Qubane talks to the models and starts the containers. The containers of your chats never get your sign-ins, the keys of your models or control of Docker.
An MCP server that is a program runs in the chat's container, so the model could read the keys you give it.
A shared folder is mounted into that one container. With review, it's mounted read-only with a layer on top, and only what you approve is written.

## What it protects, and what not

- A chat can't reach folders you didn't share, other chats, Windows, or your home network. The system enforces this, not the prompt. `qubane check` tests it on your PC.
- Your messages, and what the model reads, go to the company whose model you chose. Chat titles, web pages and subagents use the same model, unless you choose others for them. Web searches go to Exa. Containers look up addresses at 1.1.1.1 and 8.8.8.8.
- Sharing your whole home folder, or a drive, shares everything in it, also what Qubane keeps there.
- Chats can use the internet, so whatever a chat can read, it could also send out. There is a "No internet" switch for each chat.
- With direct write, the model could change a script or git hook that you run later. Use review for projects.

**When a chat isn't used for 14 days, the files in its workspace are deleted.** Pinned chats and chats with a scheduled task keep them. Messages, archives and your own folders always stay. You can change this in Settings.

## Good to know

- Folders inside another WSL distro can't be shared with the installed version. Use `install.sh` in that distro instead.
- For a bug report: what went wrong is in `qubane.log`, in the folder below.
- `qubane --help` lists what works in a terminal. From Windows: `wsl -d Qubane qubane --help`.
- Everything Qubane keeps is in `/home/qubane/qubane`, which Explorer shows as `\\wsl.localhost\Qubane\home\qubane\qubane`.

## Building it yourself

`bash distro/build.sh` makes the files of a release in `dist/`. To install from there, in PowerShell in the source folder:

    $env:QUBANE_FROM = "$PWD\dist"; Get-Content -Raw install.ps1 | iex

Pushing a tag such as `v1.0.0` makes GitHub build and publish them.

Tests: `python3 -m unittest discover tests`. It takes a few minutes and needs no Docker. Those of the page itself run when Playwright for Python and Chrome are there. With `QUBANE_TESTS=1`, on a PC with Qubane installed, those with real containers run too.
`python3 tests/world.py` starts a Qubane of its own with stand-ins for all the services, to try things without an account.

## License

[MIT](LICENSE). The libraries in `qubane/web/vendor` have their own licenses, which are beside them.
