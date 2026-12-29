# 西南交通大学课程视频工具

`mock_vedio.py` 从 `lesson_data.py` 读取课程视频列表，支持检查链接、缓存官网返回的 MP4 地址、播放视频或音轨，以及[无视频播放](#无视频播放)模式。

**第一次使用建议先运行 `--list-only`。** 这条命令只读取本地数据。下表中的四种模式都会向学校平台提交请求，请仅使用本人有权访问的课程，并遵守课程要求。

| 模式 | 是否播放媒体 | 心跳位置来自哪里 |
| --- | --- | --- |
| [视频播放](#播放课程) · `--run-all` | 播放画面和声音 | 视频播放器的实际位置 |
| 纯音频 · `--audio-only` | 仅播放声音 | 音频播放器的实际位置 |
| [无视频播放](#无视频播放) · `--no-play` | 不播放画面或声音 | 脚本计时器计算的位置 |
| [暂停心跳测试](#暂停心跳测试) · `--heartbeat-test` | 不播放画面或声音 | 固定为 0 秒 |

## 安装

建议使用 Python 3.11。以下命令在项目根目录执行，适用于 Linux、WSL 和 macOS。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install requests gmssl playwright
python -m playwright install chromium
```

Windows PowerShell 用户可用 `py -3.11 -m venv .venv` 创建环境，用 `.\.venv\Scripts\Activate.ps1` 激活，再执行上面的依赖安装命令。

- 登录、缓存地址和播放需要图形界面。Windows 下脚本使用 Edge，Linux 下优先使用已安装的 Google Chrome，否则使用 Playwright 的 Chromium。
- 可选安装 FFmpeg，并让 `ffprobe` 和 `ffmpeg` 在 `PATH` 中可用。前者用于读取媒体时长，后者用于本地 MP4 无法播放时的兼容转码。转码可能需要较多临时磁盘空间。

## 查看列表与检查链接

| 命令 | 行为 |
| --- | --- |
| `python mock_vedio.py --help` | 查看当前版本的参数和默认值 |
| `python mock_vedio.py --list-only` | 离线打印视频序号、标题、资源 ID 和候选地址 |
| `python mock_vedio.py` | 按列表顺序联网检查每个视频的文件头，不创建学习会话 |

列表只包含 `resType` 为“视频”的记录，序号从 1 开始。脚本优先使用 `video_urls.json` 中与 `lessonResId` 对应的地址。缺少直接地址时会根据 `fileId` 推算，因此列表中显示的 URL 仍可能返回 404。

## 登录后缓存地址

```bash
python mock_vedio.py --cache-urls
```

1. 在脚本打开的浏览器中登录学校门户，进入课程目录。
2. 依次点击视频，可以在同一窗口的新标签页中打开。看到终端提示“已保存”“已更新”或“已有缓存”后，再点下一条。
3. 关闭所有门户标签页或按 `Ctrl+C` 结束。每次匹配都会立即写入本地，之后可以继续补充。

`--sync-urls` 是同一命令的别名。脚本通过课程信息、文件 ID 或唯一的完整文件大小匹配资源。缓存文件只保存校内公开课程的 MP4 地址，跳过带查询参数的临时链接。缓存中不包含视频文件、Cookie 或登录凭证。官网页面自身仍可能播放视频或记录访问。

## 播放课程

```bash
python mock_vedio.py --run-all
```

默认从当前列表最后一条开始，按序号递减。需要登录时，在弹出的学校门户完成登录。如果登录后仍停留在等待页面，进入“我的课程”，再切回播放器点击“已登录，继续当前视频”。

正常播放时，脚本先读取时长并建立会话（`start`），然后从播放器采样进度（`heartbeat`）。播放器结束且最后一次心跳得到确认后，脚本发送 `finish`，收到成功响应才会进入下一条。

| 目标 | 命令 |
| --- | --- |
| 从第 3 条开始，依次播放第 3、2、1 条 | `python mock_vedio.py --run-all --from-index 3` |
| 从指定资源开始倒序播放 | `python mock_vedio.py --run-all --from-id RESOURCE_ID` |
| 重新从官网匹配本次第一条视频的地址 | `python mock_vedio.py --run-all --refresh-course` |
| 仅播放最后一条的音轨 | `python mock_vedio.py --audio-only` |
| 仅播放指定资源的音轨 | `python mock_vedio.py --audio-only --resource-id RESOURCE_ID` |
| 倒序播放全部音轨 | `python mock_vedio.py --run-all --audio-only` |

把 `RESOURCE_ID` 替换为 `--list-only` 输出的 `lessonResId`。列表增删后序号可能改变，建议按 ID 定位。`--from-index` 和 `--from-id` 只能选一个，都需要 `--run-all`。它们选择起始视频，重新启动脚本时不会自动跳到上次的播放秒数。

## 无视频播放

**`--no-play` 会写入真实学习会话。** 脚本不播放视频或音轨，但会根据计时器上报进度，并在到达时长后尝试提交完成记录。这样产生的记录可能与实际观看情况不符。仅在获得授权的测试场景使用。如果只是想验证代码，请使用本节末尾的离线测试。

### 单条与批量

| 命令 | 处理范围 |
| --- | --- |
| `python mock_vedio.py --no-play` | 仅处理当前列表的最后一条 |
| `python mock_vedio.py --no-play --resource-id RESOURCE_ID` | 仅处理指定的 `lessonResId` |
| `python mock_vedio.py --run-all --no-play` | 从最后一条倒序处理至第 1 条 |
| `python mock_vedio.py --run-all --no-play --from-index 3` | 按第 3、2、1 条的顺序处理 |
| `python mock_vedio.py --run-all --no-play --from-id RESOURCE_ID` | 从指定资源开始，包含该条，按列表倒序继续 |

将 `RESOURCE_ID` 替换为 `--list-only` 输出的资源 ID。`--resource-id` 选择单条任务，`--from-id` 选择批量任务的起点。单独使用 `--resource-id` 也会进入计时上报路径，但该入口没有交互登录流程。

### 运行过程与日志

1. **读取时长。** 脚本优先使用缓存地址读取媒体元数据。即使禁用了播放，登录或重新匹配失效地址时仍会打开浏览器。出现 `[匹配]` 提示时，在门户中点击日志指定的资源。也可以事先[缓存地址](#登录后缓存地址)。
2. **建立会话。** 看到 `[start] OK` 后计时开始。日志中的 `[duration]` 是媒体时长，`start` 使用整秒时长，两者可能略有差异。
3. **上报心跳。** 计时器按选定的[心跳间隔](#心跳间隔)推进位置。日志中的 `paused=False` 表示请求上报的状态，不能据此判断播放器是否运行。
4. **结束或中断。** 最后一次心跳得到确认后才发送 `finish`。批量模式收到 `[finish #…] OK` 后才进入下一条。进程内重连会沿用最后确认的位置。退出后重新启动只能选择起始资源，不能从日志自动恢复秒数。

### 参数与限制

- `--interval` 指定固定秒数，`--interval-range` 指定随机范围。省略两者时，目标间隔在 10 到 20 秒之间随机取值。
- `--refresh-course` 忽略本次首条资源的缓存，要求从官网重新匹配地址。后续资源仍优先使用缓存。
- `--duration` 只适用于单条会话，单位为秒。批量任务逐条读取时长，不能统一指定。
- `--no-play`、`--audio-only` 和 `--heartbeat-test` 互斥。`--list-only` 与 `--cache-urls` 需要单独运行。

### 离线验证

以下命令使用模拟的浏览器和 HTTP 响应，不会访问学校平台或创建学习记录。

```bash
python -B -m unittest -v -k no_play test_mock_vedio
```

当前有两项断言仍沿用旧版暂停测试的预期，分别涉及结束失败时的日志文案，以及小数时长的最后一次心跳时间。

## 心跳间隔

默认每次在 **10 到 20 秒**之间随机取值。手动设置时单位为秒，支持小数，两种设置互斥。

```bash
# 固定每 15 秒一次
python mock_vedio.py --run-all --interval 15

# 每次在 8.5 到 15 秒之间随机取值
python mock_vedio.py --run-all --interval-range 8.5 15
```

间隔必须是有限正数，下限不能大于上限。日志中的目标间隔和实际间隔以毫秒显示。网络耗时、浏览器调度和媒体提前结束都可能影响实际间隔。

## 暂停心跳测试

`--heartbeat-test` 会建立真实会话，默认对列表最后一条资源发送 3 次暂停心跳。位置始终为 0 秒，`paused=True`，`ended=False`。可在参数后指定正整数次数，或用 `--resource-id` 选择单条资源。该模式不能与 `--run-all` 一起使用。

测试结束时，脚本尝试用 `pagehide` 关闭会话。平台可能确认每次心跳后仍拒绝关闭请求，请分别检查心跳日志和 `finish` 的业务响应。

## 日志与排查

默认日志为 `logs/mock_vedio.log`，每个文件最大 5 MiB，保留 3 份轮转备份。可用 `--log-file` 指定其他路径。

```bash
tail -f logs/mock_vedio.log
```

| 现象 | 检查方法 |
| --- | --- |
| 404、无法读取时长或一直等待匹配 | 在脚本打开的门户里点击日志指定的视频。地址过期时，使用 `--cache-urls` 重新缓存。 |
| `start` 返回“请求参数错误” | 核对资源 ID、章节、版本和媒体时长。用 `--refresh-course` 重新读取首条资源信息。 |
| HTTP 200 但仍报错 | 查看同一请求的业务码和错误信息。脚本要求业务码为 `00000`。 |
| 心跳中断或超时 | 查看请求序号、失败阶段、实际请求耗时和最后确认的位置。心跳请求超时上限为 30 秒，`start` 和 `finish` 为 15 秒。 |
| `finish` 返回“结束原因错误” | 查看前一条心跳的 `ended` 值和 `finish` 的 `endReason`，到官网核对该条记录。 |

播放期间遇到心跳传输错误，脚本会尝试新建会话，连续失败时依次等待 5、10、15 秒。超时请求可能已到达服务端。若看到“会话中断”，请先核对平台记录，再决定从哪条视频继续。

## 项目文件与测试

| 文件 | 用途 |
| --- | --- |
| `lesson_data.py`、`lesson_data_backup.py` | 当前课程数据和备份。默认只加载前者。 |
| `video_urls.json` | 资源 ID 到公开 MP4 地址的映射 |
| `mock_vedio.py`、`models.py` | 命令行入口、会话流程和请求数据结构 |
| `video_player.py`、`course_media.py` | 浏览器登录、播放、监听及资源匹配 |
| `helper.py`、`playback_log.py` | 媒体辅助函数、请求封装和日志脱敏 |
| `test_mock_vedio.py` | 使用模拟浏览器和 HTTP 响应的离线测试 |

```bash
# 只测试地址缓存
python -B -m unittest -v -k sync_urls test_mock_vedio

# 运行全部离线测试
python -B -m unittest -v test_mock_vedio
```

部分测试仍按旧的默认间隔、重连和无播放行为编写。排查失败时，请对照当前命令行帮助和实际日志。

**分享前检查敏感信息。** 脚本支持从环境变量 `YHXT_YTOKEN` 和 `YHXT_ACCESS_TOKEN` 读取凭证。不要将凭证、Cookie 或完整请求头写入仓库。课程数据、地址缓存和日志也可能包含个人信息或访问记录，提交或分享前请检查 `git status` 和 `git diff`。
