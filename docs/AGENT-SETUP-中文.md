# 让 AI 助手替你装

[English](AGENT-SETUP.md) · [自己装](DEPLOYMENT-中文.md)

把下面整段发给能操作你电脑的助手（Claude Code、Codex 等），不用改：

```text
请在这台电脑上安装 Evolving Profile（EP），它是在本机运行的 AI 记忆系统。
1. git clone https://github.com/ccygod/evolving-profile.git 并进入该目录。
2. 先问我要不要现在配置大模型：需要接口地址、模型名，密钥让我自己放进环境变量 EP_LLM_API_KEY，不要让我贴在对话里。我说不要就跳过。
3. 运行安装脚本。macOS 或 Linux：./scripts/install.sh --yes
   Windows：powershell -ExecutionPolicy Bypass -File .\scripts\install.ps1 --yes
   有模型时加 --llm-base-url 地址 --llm-model 名称；我在中国大陆就加 --mirror cn。
   首次约 5 到 15 分钟，请放到后台运行并看它的输出。
4. 它会自己装好 Python、数据库、向量模型和网页，接入本机软件并体检。不要手工拆开做其中任何一步，
   不要改端口、改代码或另写配置。中断或网络失败就重新运行同一条命令。
5. 如果仍有没通过的项目，运行 ~/.evolving-profile/bin/ep doctor，把没通过的那几行和
   ~/.evolving-profile/logs/ 里对应日志的最后 30 行给我看，先不要自行修改。
6. 全部通过后告诉我：网页地址、接入了哪些软件、还需要我亲自做什么（例如在 Codex 里输入 /hooks 信任钩子）。
```

装好后，助手平时怎么用这些记忆，已经由钩子自动告诉它；细节见[日常使用说明](AGENT-USAGE-中文.md)。
