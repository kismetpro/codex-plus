# Codex Plus

[![Linux 构建和测试](https://github.com/kismetpro/codex-plus/actions/workflows/codex-plus.yml/badge.svg?branch=plus)](https://github.com/kismetpro/codex-plus/actions/workflows/codex-plus.yml)

Codex Plus 是基于 [OpenAI Codex CLI 0.180.0](https://github.com/openai/codex/releases/tag/rust-v0.180.0) 的独立社区分支。定制代码在 `plus`，`main` 保留给上游。本机交互界面使用内置服务，命令、用户配置、登录和历史记录与官方 CLI 分开。项目里的 `AGENTS.md` 和受信任的项目配置仍按上游规则读取。

| 用途 | Codex Plus | 官方 Codex |
| --- | --- | --- |
| 启动 | `codex-plus` | `codex` |
| 用户目录 | `~/.codex-plus` | `~/.codex` |
| 自定义用户目录 | `CODEX_PLUS_HOME` | `CODEX_HOME` |
| 自定义数据库目录 | `CODEX_PLUS_SQLITE_HOME` | `CODEX_SQLITE_HOME` |

## 配置与使用

首次安装会创建 [配置示例](scripts/codex-plus/config.example.toml)。可运行 `codex-plus login`，也可以在 `~/.codex-plus/config.toml` 配置自己的模型服务。在第一个 TOML 表头之前设置以下选项。

```toml
# 取消注释并换成当前服务支持的模型 ID
# compact_model = "gpt-5-mini"
auto_recover_400 = true
check_for_update_on_startup = false
```

- `compact_model` 接受同一服务上的模型 ID。指定后，手动 `/compact` 和自动摘要通过 Responses 请求生成文本摘要，下一轮继续使用原来的对话模型。请为摘要模型选择足够大的上下文窗口。省略或留空时沿用上游的压缩策略。实验性的 token budget 重置不产生摘要请求。
- `auto_recover_400` 默认开启。仅当本地交互会话或本地 `codex-plus exec` 的模型请求返回 HTTP 400，且 `error.message` 表明会话已达 100 轮上限时，Plus 才会压缩上下文。成功后在当前工作区创建新会话，再发送一次 `continue`。不创建新 Git 工作树。原会话保留，可以用 `codex-plus resume` 打开。
- 先精确匹配已知的 GPT New 100 轮上限消息，再按「100」「轮数或轮次」「上限或限制」等关键词识别措辞变化。其他 400（包括普通上下文超限）保留错误并停下。仅有相同错误码不会触发恢复。
- 同一任务可以无人值守地连续恢复，次数不限。每次自动发送英文 `continue` 后，只要主模型成功完成一次请求（包括发出工具调用），再次收到指定的 400 就会从当前会话重新压缩、分支并续发。无需手动发消息。Plus 不统计或修改会话轮数，任务正常结束后也不会主动续发。
- 如果新会话的主模型尚未成功完成请求就再次报错，Plus 会停下，避免无进展的重复调用。压缩产生的摘要、部分流式输出和历史回放均不算主模型成功响应。压缩或分支失败、用户中断时也会停下。恢复会额外调用模型，已执行的工具可能再次运行。可设置 `auto_recover_400 = false` 关闭。
- 本地输入校验、工具输出、策略拒绝、非 400 错误、临时会话及后台代理不会触发自动分支。远程服务由服务端决定压缩行为。

## 从 GitHub Actions 安装或升级

从 [Codex Plus 的 Actions 页面](https://github.com/kismetpro/codex-plus/actions/workflows/codex-plus.yml) 选择成功的运行记录。推送到 `plus` 自动运行 Linux x86_64 开发构建和本地模拟测试，也可手动选择 `release`。以下命令从本仓库根目录运行，使用已登录的 GitHub CLI 下载最新成功的开发构建。

```bash
repo=kismetpro/codex-plus
run_id=$(gh run list --repo "$repo" --workflow codex-plus.yml --branch plus --event push --status success --limit 1 --json databaseId --jq '.[0].databaseId')
out=$(mktemp -d)
gh run download "$run_id" --repo "$repo" --name codex-plus-linux-x86_64-dev-small --dir "$out"
scripts/codex-plus/install.sh "$out/codex-plus-linux-x86_64.tar.gz"
codex-plus --version
```

安装脚本先校验完整的 SHA-256 清单，再把 `~/.local/bin/codex-plus` 指向 `~/.local/lib/codex-plus/` 下的独立版本目录。升级保留已有配置和旧版本目录，方便正在运行的会话继续使用原有组件。升级后重新启动 Plus 即可使用新版本。

Actions 从本分支构建主程序、`codex-code-mode-host` 和 `codex-exec-server`。文件搜索工具 `rg`、沙箱工具 `bwrap` 和语音运行组件取自同版本的官方 Linux 发布包，下载后按 GitHub 提供的 SHA-256 校验。所有组件随 Plus 一起安装，无需安装官方 CLI。辅助程序不会写入共享的 `~/.local/bin`。Linux 上仍需系统提供 OpenSSL、ALSA 和 libcap 等运行库。

可运行 `python3 scripts/codex-plus/smoke.py ~/.local/bin/codex-plus` 在临时目录复测。测试只连接本机临时模拟服务，使用独立的测试配置。交互测试需要 tmux。

## 跟进上游

在干净的工作区运行以下命令，脚本只合并最新稳定标签，不自动提交或推送。也可传入指定标签。标签与上游开发分支可能分叉，升级时请检查版本号和冲突。

```bash
git switch plus
scripts/codex-plus/sync-upstream.sh
git status
```

如果有新的合并，检查变更并处理冲突后，提交并推送到 `origin/plus`。需要取消正在进行的合并时使用 `git merge --abort`。下方保留上游说明，其中的安装命令安装官方版本。

---

## 上游 README

<p align="center"><strong>Codex CLI</strong> is a coding agent from OpenAI that runs locally on your computer.
<p align="center">
  <img src="https://github.com/openai/codex/blob/main/.github/codex-cli-splash.png" alt="Codex CLI splash" width="80%" />
</p>
</br>
If you want Codex in your code editor (VS Code, Cursor, Windsurf), <a href="https://developers.openai.com/codex/ide">install in your IDE.</a>
</br>If you want the desktop app experience, run <code>codex app</code> or visit <a href="https://chatgpt.com/codex?app-landing-page=true">the Codex App page</a>.
</br>If you are looking for the <em>cloud-based agent</em> from OpenAI, <strong>Codex Web</strong>, go to <a href="https://chatgpt.com/codex">chatgpt.com/codex</a>.</p>

---

## Quickstart

### Installing and running Codex CLI

Run the following on Mac or Linux to install Codex CLI:

```shell
curl -fsSL https://chatgpt.com/codex/install.sh | sh
```

Run the following on Windows to install Codex CLI:

```shell
powershell -ExecutionPolicy ByPass -c "irm https://chatgpt.com/codex/install.ps1 | iex"
```

The standalone installers download from `https://releases.openai.com/codex` by default and fall back to GitHub Releases if a metadata or asset download is unavailable. To force GitHub Releases, set `CODEX_INSTALLER_USE_RELEASES_OPENAI_COM` to `false` (`0` and `no` are also accepted):

```shell
curl -fsSL https://chatgpt.com/codex/install.sh | CODEX_INSTALLER_USE_RELEASES_OPENAI_COM=false sh
```

```powershell
$env:CODEX_INSTALLER_USE_RELEASES_OPENAI_COM='false'; irm https://chatgpt.com/codex/install.ps1 | iex
```

Codex CLI can also be installed via the following package managers:

```shell
# Install using npm
npm install -g @openai/codex
```

```shell
# Install using Homebrew
brew install --cask codex
```

Then simply run `codex` to get started.

<details>
<summary>You can also go to the <a href="https://github.com/openai/codex/releases/latest">latest GitHub Release</a> and download the appropriate binary for your platform.</summary>

Each GitHub Release contains many executables, but in practice, you likely want one of these:

- macOS
  - Apple Silicon/arm64: `codex-aarch64-apple-darwin.tar.gz`
  - x86_64 (older Mac hardware): `codex-x86_64-apple-darwin.tar.gz`
- Linux
  - x86_64: `codex-x86_64-unknown-linux-musl.tar.gz`
  - arm64: `codex-aarch64-unknown-linux-musl.tar.gz`

Each archive contains a single entry with the platform baked into the name (e.g., `codex-x86_64-unknown-linux-musl`), so you likely want to rename it to `codex` after extracting it.

</details>

### Using Codex with your ChatGPT plan

Run `codex` and select **Sign in with ChatGPT**. We recommend signing into your ChatGPT account to use Codex as part of your Plus, Pro, Business, Edu, or Enterprise plan. [Learn more about what's included in your ChatGPT plan](https://help.openai.com/en/articles/11369540-codex-in-chatgpt).

You can also use Codex with an API key, but this requires [additional setup](https://developers.openai.com/codex/auth#sign-in-with-an-api-key).

## Docs

- [**Codex Documentation**](https://developers.openai.com/codex)
- [**Contributing**](./docs/contributing.md)
- [**Installing & building**](./docs/install.md)
- [**Open source fund**](./docs/open-source-fund.md)

This repository is licensed under the [Apache-2.0 License](LICENSE).
