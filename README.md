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
- `auto_recover_400` 默认开启。本地交互会话或本地 `codex-plus exec` 的主模型请求返回任意 HTTP 400 时，Plus 都会压缩上下文，不再匹配错误文字或错误码。压缩成功后在当前工作区 Fork 新会话，再自动发送英文 `continue`。原会话保留，可以用 `codex-plus resume` 打开。
- 自动发送 `continue` 后，主模型首个请求立即报 400，记为一次连续立即失败。连续达到 10 次时停止，显示提示并保留最后的错误，第 10 次失败后不再压缩、Fork 或续发。首次用户请求的 400 只触发恢复，不计入这 10 次。
- 只要主模型已经产生输出、推理内容或工具调用，连续立即失败计数就会清零。之后再次报 400，仍会重新压缩、Fork 并续发，可以无人值守地反复恢复。压缩摘要、用户输入事件和历史回放不视为主模型进展，手动开始新一轮会重新计数。Plus 不统计或修改会话轮数，任务正常结束后不会主动续发。
- 上下文压缩遇到模型、网络、流中断或空摘要错误时，首次失败后最多额外重试 10 次，共最多 11 次压缩尝试。退避等待依次为 1、2、4、8、16、30、30、30、30、30 秒，服务端要求更长等待时遵循服务端时间。界面显示当前重试次数和等待时间，只有成功安装摘要才会 Fork 并续发。该机制覆盖达到上下文阈值的自动压缩、400 恢复压缩和手动 `/compact`，每次压缩独立计数，与主模型连续立即失败计数分开。
- 压缩重试耗尽或 Fork 失败时会停下，保留当前会话和最终错误。用户中断可以取消退避等待，显式停止的钩子、本地预算和计费控制仍按上游规则执行。恢复会额外调用模型，已执行的工具可能再次运行。可设置 `auto_recover_400 = false` 关闭 400 恢复，压缩的错误重试仍然生效。
- 本地输入校验、工具输出中的 400 文字、非 400 错误、临时会话及后台代理不会触发自动分支。远程服务由服务端决定压缩行为。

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
