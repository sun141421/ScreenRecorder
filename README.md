# 屏幕记录器（ScreenRecorder）

按固定间隔截取整个屏幕，按“日期 / 时间”保存 PNG，自动删除超过保留天数的旧目录；支持通过命令行退出参数 `--stop` 让正在运行的记录器安全退出。

## 环境要求

- Windows 10 / 11（主要目标；其他平台是否可截图取决于 Pillow）
- Python 3.10+
- Pillow（用于截图）

## 安装

```powershell
python -m pip install -r requirements.txt
```

如果本机已经装好 Pillow，可以直接运行，无需其他安装步骤。

## 快速开始

```powershell
# 每 30 秒截一张，保存到 D:\ScreenShots，保留 7 天
python screen_recorder.py -i 30 -o D:\ScreenShots -r 7
```

另开一个终端停止：

```powershell
python screen_recorder.py --stop -o D:\ScreenShots
```

> `--stop` 必须和录制命令使用**相同的 `-o` 输出目录**（建议两边都写绝对路径）。
> 如果启动录制时没有写 `-o`，停止时也可以省略，默认都是 `./screenshots`。

## 参数

| 参数 | 默认值 | 说明 |
|---|---|---|
| `-i, --interval` | `60` | 截图间隔。支持 `90`、`1.5`、`30s`、`5m`、`1h`，最小 0.1 秒 |
| `-o, --output` | `./screenshots` | 保存根目录，支持 `~`；不存在会自动创建 |
| `-r, --retention-days` | `7` | 保留天数（含今天），整数且 ≥1 |
| `-n, --max-shots` | 不限 | 成功截图 N 张后自动停止，适合测试或定时任务 |
| `-q, --quiet` | 关 | 只输出警告和错误 |
| `--stop` / `--exit` | — | 停止指定输出目录下正在运行的记录器；没有实例时也安全返回 |
| `--version` / `-h` | — | 版本与帮助 |

`--stop` 是控制模式，只接受 `-o/--output`；搭配 `-i`、`-r`、`-n`、`-q` 会报参数错误。

```powershell
# 单张测试
python screen_recorder.py -n 1 -i 1 -o .\screenshots

# 每 5 分钟一张，保留 30 天
python screen_recorder.py -i 5m -o D:\ScreenShots -r 30
```

## 停止记录器

```powershell
python screen_recorder.py --stop -o D:\ScreenShots
```

| 情况 | 结果 | 退出码 |
|---|---|---|
| 记录器正在运行 | 发送停止请求，等待其退出（最多 5 秒），打印“记录器已退出” | 0 |
| 记录器已收到请求但 5 秒内未退出 | 提示未确认；请求保留，恢复响应后仍会退出 | 1 |
| 没有记录器在运行 | 打印“没有正在运行的记录器”，不创建残留请求 | 0 |
| 输出目录不存在 | 按“没有实例”处理 | 0 |
| 参数错误 | 打印用法错误 | 2 |

停止过程是**安全退出**：记录器会完成当前这张截图、清理临时文件、释放实例锁，然后以 0 退出。不会强杀进程。

也可以直接按 `Ctrl+C` 停止（适合本地调试）。

## 输出结构

```text
D:\ScreenShots\
├─ 2026-12-03\
│  ├─ 14-52-01-123.png
│  ├─ 14-52-31-456.png
│  └─ ...
├─ 2026-12-02\
├─ .partial\                # 写入中的临时图片，正常退出后为空
├─ .recorder.lock           # 实例锁，请勿手工删除
└─ .recorder.stop           # 停止请求，仅停止过程中短暂存在
```

- 文件夹：本地日期 `YYYY-MM-DD`。
- 图片：`HH-MM-SS-fff.png`（毫秒避免短间隔重名）；极少数重名时会追加 `-1`、`-2`。
- 图片先写到 `.partial`，再原子替换到日期目录，进程被杀不会留下半张有效图片。

## 保留规则

保留**含今天在内的最近 N 天**。目录日期 `d` 满足 `(今天 - d).days >= N` 时删除。

例如今天 `2026-12-03`、`-r 7`：

- 保留 `2026-11-27` 至 `2026-12-03`（共 7 天）
- 删除 `2026-11-26` 及更早的日期目录

清理在启动时和跨天时执行。只处理名称严格为 `YYYY-MM-DD` 且日期合法的目录；普通文件、非法日期目录、未来日期目录、符号链接/目录联接都不会被删除。

## 磁盘占用

1080p 屏幕的 PNG 截图通常约 1–3 MB/张：

- 60 秒间隔：约 1440 张/天，约 1.5–4.5 GB/天
- 5 分钟间隔：约 288 张/天，约 0.3–0.9 GB/天

请根据间隔和 `-r` 保留天数估算磁盘空间。

## 退出码

| 退出码 | 含义 |
|---|---|
| 0 | 正常停止（`--stop`、Ctrl+C、达到 `--max-shots`；停止命令确认退出或无实例） |
| 1 | 运行期错误（已有实例、目录不可用、连续截图失败、Pillow 缺失、停止未确认等） |
| 2 | 参数错误 |

## 后台运行

```powershell
Start-Process pythonw -ArgumentList 'screen_recorder.py','-i','60','-o','D:\ScreenShots','-r','7' -WorkingDirectory 'C:\path\to\ScreenRecorder' -WindowStyle Hidden
```

`pythonw` 不显示控制台，日志不会保存到屏幕；需要长期后台运行时建议使用“任务计划程序”并配合日志重定向。停止仍然执行：

```powershell
python screen_recorder.py --stop -o D:\ScreenShots
```

同一输出目录只允许一个记录器；启动第二个会直接报错退出（退出码 1）。不同输出目录可以并行运行。

## 测试

```powershell
python -m unittest discover -s tests -v
```

单元测试覆盖时间间隔解析、保留边界、只读文件清理、截图命名/原子保存、实例锁、停止请求与 CLI 参数校验，不会触发真实截图。

如果在受限沙箱中临时目录不可写，可指定测试临时根目录：

```powershell
$env:SCREEN_RECORDER_TEST_TMP = '.\test_tmp'
python -m unittest discover -s tests -v
```

## 限制与注意事项

- 截图依赖 Windows 交互式桌面会话；锁屏、安全桌面、Windows 服务会话中可能黑屏或失败。
- 多显示器通过 `all_screens=True` 合成一张完整虚拟桌面；混合 DPI 时以虚拟桌面物理像素为准。
- 启动时会设置 DPI 感知，避免缩放屏截出低分辨率图。
- 停止命令依靠输出目录中的 `.recorder.lock`/`.recorder.stop` 文件；不要手工删除 `.recorder.lock`，否则无法定位正在运行的实例。
- 文件锁在网络共享目录上的可靠性取决于文件系统；不支持时记录器会在启动阶段报错，而不是无停止通道地运行。
- 如果控制台中文显示为乱码，可执行 `chcp 65001` 或设置 `PYTHONUTF8=1` 后重试。
