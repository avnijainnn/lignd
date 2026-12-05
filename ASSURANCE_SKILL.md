# LignD Assurance

Use the same LignD skill in Claude Code and other assistants that support Agent Skills. The bundle includes a
local Claude Code plugin, a project installer, and a standalone Python client. It works with the LignD private
release and uses the app's verdicts and client access controls.

## Connect to LignD

1. Open the selected client in LignD, choose **Private skill**, and create a token.
2. Set `LIGND_ASSURANCE_URL` to the app's HTTPS origin and `LIGND_ASSURANCE_TOKEN` to the client token in
   the environment that runs your assistant's commands. Keep the token in that environment or your host's
   secret manager. A token is valid for seven days or until replaced or revoked.
3. Make Python 3.10 or newer available to that environment. The app must be reachable from it. Local tests
   can use a loopback HTTP URL.

For a local macOS or Linux terminal, enter the token when prompted and launch the assistant from the same terminal.

```bash
export LIGND_ASSURANCE_URL='https://your-lignd-app.example'
printf 'LignD token: '
read -rs LIGND_ASSURANCE_TOKEN
printf '\n'
export LIGND_ASSURANCE_TOKEN
```

On Windows, use your assistant's environment settings or PowerShell 7.2 and later.

```powershell
$env:LIGND_ASSURANCE_URL = 'https://your-lignd-app.example'
$env:LIGND_ASSURANCE_TOKEN = Read-Host 'LignD token' -MaskInput
```

## Claude Code

From the extracted bundle directory, load the local plugin and invoke **`/lignd:lignd-assurance`**.

```bash
claude --plugin-dir .
```

When working in another project's directory, pass the absolute path of the extracted bundle to `--plugin-dir`.
For permanent discovery in a project, run the installer from the bundle directory with the target project path,
then use **`/lignd-assurance`** in Claude Code. [Claude Code skills](https://code.claude.com/docs/en/skills) · [Local plugins](https://code.claude.com/docs/en/plugins/overview)

```bash
python3 install_lignd_skill.py --assistant claude-code --project "/path/to/project"
```

## Other coding assistants

Run the same installer with the appropriate `--assistant` value. Restart or refresh the assistant after
installation, then ask it to use **`lignd-assurance`** for the named client and task.

| Assistant | Value | Project skill directory |
| --- | --- | --- |
| Codex | `codex` | `.agents/skills/` |
| GitHub Copilot in VS Code | `copilot` | `.github/skills/` |
| Cursor / Grok Build Agents Window | `cursor` | `.agents/skills/` |
| Grok Build Terminal UI | `grok-build` | `.grok/skills/` |
| Gemini CLI | `gemini-cli` | `.gemini/skills/` |
| OpenCode | `opencode` | `.opencode/skills/` |
| Windsurf | `windsurf` | `.windsurf/skills/` |
| Devin Local | `devin` | `.devin/skills/` |

Use `--skills-dir` for another Agent Skills directory. The installer prints the installed path. Repeating an
install is safe. Use `--replace` to update the bundled files in an existing installation.

Gemini CLI loads project skills in trusted workspaces. Use `/skills list` in the project to confirm discovery. [Gemini CLI discovery and troubleshooting](https://geminicli.com/docs/cli/tutorials/skills-getting-started/#verify-discovery)

[Agent Skills specification](https://agentskills.io/specification) · [VS Code skill locations](https://code.visualstudio.com/docs/agents/reference/agent-skills-reference) · [Grok Build skills](https://docs.grok.com/build/agents-window/skills) · [Gemini CLI skills](https://geminicli.com/docs/cli/tutorials/skills-getting-started/) · [OpenCode skills](https://opencode.ai/docs/skills/) · [Devin and Windsurf skill locations](https://docs.devin.ai/desktop/devin-local/customizations)

## Python client

Use the Python commands directly from the extracted bundle directory or from a coding assistant with terminal
access. Use `py -3` in place of `python3` on Windows. Set the client ID returned by `clients` and the finding
ID from an audit before running commands that require them.

```bash
python3 .agents/skills/lignd-assurance/scripts/lignd_assurance.py clients
python3 .agents/skills/lignd-assurance/scripts/lignd_assurance.py check-setup --client 12
python3 .agents/skills/lignd-assurance/scripts/lignd_assurance.py audit --client 12 --days 30
python3 .agents/skills/lignd-assurance/scripts/lignd_assurance.py explain --client 12 45
python3 .agents/skills/lignd-assurance/scripts/lignd_assurance.py recheck --client 12 45
```

An example request is “Use LignD Assurance to check setup for Cedar Dental and audit the last 30 days.” Recheck
reads the record system and adds a fresh LignD observation. The response reports the calendar verdict and
customer follow-up separately.

## Verification

The Claude Code runtime loaded both the plugin and the project skill using a local model fixture. Codex and
Gemini CLI discovered the project install. All four commands passed against a local LignD instance, including
a corrected appointment and a denied request for a different client. The other installer presets were checked
against their documented folder layouts.
