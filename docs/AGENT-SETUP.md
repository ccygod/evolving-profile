# Let an AI agent install it

[简体中文](AGENT-SETUP-中文.md) · [Install it yourself](DEPLOYMENT.md)

Send this to an assistant that can work on your computer (Claude Code, Codex, …), as it is:

```text
Install Evolving Profile (EP) on this computer. It is an AI memory system that runs locally.
1. git clone https://github.com/ccygod/evolving-profile.git and enter the folder.
2. Ask me whether to configure a chat model now: you need the endpoint and the model name; have me put the key into
   the environment variable EP_LLM_API_KEY myself, never into this chat. If I say no, skip it.
3. Run the installer. macOS or Linux: ./scripts/install.sh --yes
   Windows: powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1 --yes
   With a model add --llm-base-url URL --llm-model NAME; in mainland China add --mirror cn.
   The first run takes 5 to 15 minutes: run it in the background and watch its output (it is in Chinese).
4. It installs Python, the database, the embedding model and the web console, connects the apps on this computer and
   checks itself. Do not do any of these steps by hand, and do not change ports, code or configuration.
   If it is interrupted or the network fails, run the same command again.
5. If something still does not pass, run ~/.evolving-profile/bin/ep doctor, show me the lines that did not pass and
   the last 30 lines of the matching log in ~/.evolving-profile/logs/, and change nothing yet.
6. When everything passes, tell me the address of the console, which apps are connected, and what I have to do myself
   (for example trusting the hooks with /hooks in Codex).
```

How the agent uses the memory afterwards is told to it by the hooks; details are in the [usage guide](AGENT-USAGE.md).
