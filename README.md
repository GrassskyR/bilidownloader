# bilidownloader

单文件 `uv` Python 命令行工具，用于**备份某个 Bilibili UID 的全部公开投稿视频**。

脚本会自行抓取该 UP 主的公开投稿列表，通过 `yt-dlp` 逐个下载视频，保存视频元数据与封面，并把每个 BV 号的下载进度记录到 JSON 状态文件中。重复运行时会跳过已完成的视频，并自动重试失败或新增的视频。

## 功能特性

- 自带投稿列表抓取，含 **WBI 签名**（无需手动获取 `w_rid`）
- 通过 `yt-dlp` 下载，保存 `.info.json` 元数据与封面缩略图
- **可断点续传**：状态文件记录每个 BV 的进度，重复运行时
  - 跳过已完成（`completed`）的视频
  - 重试失败（`failed`）与待下载（`pending`）的视频
  - 自动发现 UP 主新增的投稿
- 每下载完一个视频即**原子写入状态文件**，中途中断（Ctrl+C）不会损坏状态
- 支持 Netscape 格式 Cookie 文件（下载会员/受限内容时使用）
- 支持 TOML 配置文件，可传入任意额外的 `yt-dlp` 参数（如代理、限速）

## 环境要求

- [`uv`](https://docs.astral.sh/uv/)
- Python `>= 3.11`
- 外部程序 **`ffmpeg`** 与 **`ffprobe`**（用于音视频合并，必需）

脚本启动时会用 `shutil.which()` 检查 `ffmpeg` 与 `ffprobe`，若缺失则立即报错退出并给出安装提示。**脚本不会自动安装它们。**

安装 ffmpeg（同时提供 ffprobe）：

```bash
# Debian / Ubuntu
sudo apt install ffmpeg
# macOS (Homebrew)
brew install ffmpeg
# Windows (winget)
winget install Gyan.FFmpeg
```

`requests`、`typer`、`rich`、`yt-dlp` 等 Python 依赖已通过 PEP 723 内联声明在脚本头部，`uv run` 会自动安装，无需手动 `pip install`。

## 快速开始

```bash
# 备份 UID 为 123456 的全部公开投稿到 ./downloads
uv run bilidownloader.py 123456

# 指定输出目录与清晰度
uv run bilidownloader.py 123456 --output ./downloads --quality 1080

# 使用 Cookie 文件（Netscape 格式）
uv run bilidownloader.py 123456 --cookie ./cookies.txt

# 使用指定的配置文件
uv run bilidownloader.py 123456 --config ./bilidownloader.toml
```

## 命令行参数

| 参数 | 简写 | 说明 | 默认值 |
| --- | --- | --- | --- |
| `UID` | — | 目标 Bilibili 用户 UID（mid），必填 | — |
| `--output` | `-o` | 输出目录 | `./downloads` |
| `--quality` | `-q` | 视频清晰度 | `best` |
| `--cookie` | — | Netscape 格式 Cookie 文件路径 | 无 |
| `--config` | — | TOML 配置文件路径 | 见下 |

可选清晰度：`best`、`2160`、`1440`、`1080`、`720`、`480`。

## 配置文件

配置优先级：**命令行参数 > TOML 配置 > 内置默认值**。

- 若指定了 `--config`，读取该文件；文件不存在则以退出码 `2` 报错。
- 若未指定 `--config`，尝试读取当前目录下的 `./bilidownloader.toml`；不存在则忽略并使用默认值。

仓库中提供了示例文件 `bilidownloader.toml.example`，可复制为 `bilidownloader.toml` 后按需修改：

```toml
output = "./downloads"
quality = "best"
cookie = "./cookies.txt"

# 透传给 yt-dlp 的额外参数，例如代理与请求间隔
yt_dlp_args = [
  "--proxy", "http://127.0.0.1:7890",
  "--sleep-requests", "1",
]
```

## 输出结构

视频下载到 `<output>/<uid>/` 目录，文件命名模板为：

```text
<上传日期> - <标题> [<BV号>].<扩展名>
```

下载进度保存在状态文件中：

```text
<output>/<uid>/.bilidownloader/state.json
```

状态文件记录每个视频的 `status`（`pending` / `completed` / `failed`）、首次发现时间、更新时间、重试次数与最近一次错误等信息。删除该文件会导致下次运行时重新下载全部视频。

## 退出码

| 退出码 | 含义 |
| --- | --- |
| `0` | 无致命错误，且没有视频下载失败 |
| `1` | 有一个或多个视频下载失败（或被 Ctrl+C 中断） |
| `2` | 参数校验、外部工具、配置、状态文件或 API 的致命错误 |

## 工作流程

`run_backup()` 按如下顺序执行：

1. 校验 UID、清晰度、配置、输出路径与 Cookie 路径
2. 检查 `ffmpeg` 与 `ffprobe`
3. 创建输出目录 `<output>/<uid>`
4. 创建带浏览器请求头的会话，并载入可选的 Cookie
5. 获取 WBI 密钥，抓取全部投稿分页（任一页失败即中止）
6. 载入状态文件，与本次扫描结果对账后保存一次
7. 逐个下载未完成的视频；每个视频结束后立即原子保存状态
8. 打印汇总信息并返回退出码

## 开发与测试

测试文件为 `test_bilidownloader.py`，使用 `pytest`：

```bash
uv run --with pytest --with requests --with typer --with rich pytest test_bilidownloader.py -q
```

> 注意：若本机 `uv`/`pip` 配置了访问受限的镜像源，可用官方源覆盖运行，例如：
> `uv run --no-config --default-index https://pypi.org/simple ...`

## 不在 v1 范围内

收藏夹、合集、番剧下载；私密/登录可见内容作为主要目标；字幕、弹幕下载；多 UID 配置；自动安装 ffmpeg；打包发布为 Python 包。
