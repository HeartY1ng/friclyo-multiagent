# Windows 和本地模型上手

你可以先用账本和看板。需要模型生成文字时，再选**这台电脑上已经在运行**的模型服务。仓库不含 Python、模型软件和权重，脚本不会替你安装或拉取模型。

## 1　解压后先检查

在 Windows 上使用 [Python 3.11 或更高版本](https://www.python.org/downloads/windows/)，无需 WSL、Git Bash 或 pip 包。把仓库解压到普通本地文件夹，在能看到 `aw.cmd` 的目录里打开 PowerShell。双击 **check-local.cmd**，或运行以下命令。

```powershell
.\aw.cmd --version
.\aw.cmd local doctor
```

macOS 使用 Python 3.9+，双击 **check-local.command**。也可以在终端运行 `./bin/aw local doctor`。如果压缩包解压后没有执行权限，可用 `python3 -I -B bin/aw local doctor`。下文的 `.\aw.cmd` 在 macOS 上换成 `./bin/aw`，初始化及看板按 [macOS 说明](../README.md#三步上手) 操作。

| 看到的提示 | 下一步 |
| --- | --- |
| Python 3.11+ required | 确认 `python --version` 或 `py -3 --version`，换到支持的解释器后重新打开终端 |
| 未找到可用接口 | 打开已有模型软件的本地 API，核对端口。只用看板可跳至第 3 步 |
| 可连接，0 个模型 | 在模型软件中确认本机有可用权重，且服务允许列出模型 |
| 显示模型名 | 复制完整 ID，包括冒号和标签。此时尚未验证模型能生成回答 |

没有指定地址时，体检只读取本机三个常用端口上的 `GET /v1/models`。可分别用 `--server ollama`（11434）、`--server lmstudio`（1234）、`--server llama.cpp`（8080），也可以指定 `--url http://127.0.0.1:9000/v1`。自检不会自动记住发现的服务。

## 2　选一个模型试答

下例使用 LM Studio。把 `MODEL` 改成上一步列出的本地聊天模型 ID。其他软件请修改 `$service`。试答发送一句固定的短消息，只检查能否收到文本。模型首次加载可能较慢，可加 `--timeout 300`。

```powershell
$service = "lmstudio"
$model = "MODEL"
.\aw.cmd local models --server $service
.\aw.cmd local doctor --server $service --live --model $model
.\aw.cmd local ask --server $service --model $model "Give a short greeting."
```

`ask` 不写账本。推理只请求选中的服务，走 `POST /v1/chat/completions`。没有指定地址时，默认使用 Ollama 端口。失败不会换端口重发。模型可能只支持向量或返回不兼容的数据，遇到这种情况请换本机的聊天模型。

## 3　跑第一张任务卡

Windows 上运行 `.\aw.cmd init` 就能准备数据目录。没有模型时可以直接运行 `.\aw.cmd board`，浏览器打开终端显示的地址（默认 http://127.0.0.1:8789/ ），用 Ctrl+C 停止。

接着用上一步的服务和模型处理[一段虚构的文字](local-card.txt)。在同一个 PowerShell 窗口里运行。

```powershell
.\aw.cmd init
$id = .\aw.cmd ledger new --source ZZ --project demo --title "Weekly update"
.\aw.cmd local run $id r1 --card .\docs\local-card.txt --server $service --model $model
.\aw.cmd handoff $id --json
.\aw.cmd board
```

每一轮写在数据目录的 `交付/<任务号>/r1/`。查看 `结果.txt` 与 `回执.json`，正常生成后还要人工验收。失败先看回执，同一轮不会覆盖，复核后再用 `r2`。服务未返回可靠用量时，回执中的用量留空。文本工人只能读选定的 UTF-8 文本卡（上限 512 KiB），没有 shell、工具或项目目录访问权。

## 4　日常使用和边界

- **数据位置**　默认放在用户主目录的 `AgentWork` 下。需要独立数据目录时，在运行命令前用 `$env:FRCLYO_HOME = Join-Path $HOME "AgentWorkDemo"`。避开仓库、桌面、文稿、云盘和目录联接。任务和结果是明文文件，请勿提交到 Git。
- **固定服务**　可用当前终端里的 `FRCLYO_LOCAL_URL` 和 `FRCLYO_LOCAL_MODEL`，也可以把下方 `local` 字段合并到数据目录中的 `配置/config.json`。命令行优先于环境变量，环境变量优先于配置文件。若服务要求鉴权，只从环境读取 `FRCLYO_LOCAL_API_KEY`，且仅在显式设置了完全相同的 `FRCLYO_LOCAL_URL` 时发送。不要把密钥写进配置或任务卡。
- **批量任务**　队列每项用 `{"任务":"已有任务号","轮":"r2","工人":"local","模型":"MODEL","卡":"任务卡/demo.txt"}`，多项放入 JSON 数组。相对路径按数据目录解析。先运行 `.\aw.cmd dispatch queue.json --dry-run`，通过后去掉 `--dry-run`。Windows 只支持本地文本队列，逐个执行。依赖 macOS 沙箱的 Codex、OpenCode、agy 和系统自启不在 Windows 上启动。
- **数据去向**　框架只向 HTTP 回环接口发送请求，不跟随重定向，过滤已知云模型后缀。模型软件仍可能自行联网或转发，使用私人材料前请核对软件设置和模型来源。回环看板仅适合可信的个人电脑使用。

```json
{
  "local": {
    "base_url": "http://127.0.0.1:1234/v1",
    "model": "MODEL",
    "timeout": 120,
    "max_tokens": 2048
  }
}
```

接口参考：[Ollama](https://docs.ollama.com/api/openai-compatibility) · [LM Studio](https://lmstudio.ai/docs/developer/openai-compat) · [llama.cpp server](https://github.com/ggml-org/llama.cpp/tree/master/tools/server)
