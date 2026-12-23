# thermal-notify

热成像发现热源后，把告警推送到局域网 Android 手机的独立通知桥接服务。

它旁听热成像服务写出的扫描调试包，不需要修改热成像服务本身。手机端支持：

- 普通“发现热源”通知（带抓拍图）
- 通知里的 **【收到】** 按钮，点了就确认
- 30 秒未确认时自动发送 **【未确认】热源告警**
- 专用手机 App“热源警报”监听升级通知，弹出全屏警报界面（闹钟级响铃/震动/闪光/语音）
- 多条未确认告警同时显示，一次“我知道了（全部确认）”分别回发到各台电脑
- 多台热成像电脑各自独立部署，手机可同时订阅

## 整体流程

```text
热成像服务（不修改）
  └─ 写 records\scan_debug\<bundle>\
          │
          ▼
     bridge.py（本仓库）
       ├─ 轮询调试包 → 判定/聚类/冷却/选图
       ├─ 推送到本机 ntfy :2586
       │      └─ 手机 ntfy 显示通知 +【收到】按钮
       ├─ 本机 ack 服务 :2587
       │      └─ 收到确认 → 取消 30 秒升级计时
       └─ 30 秒未确认 → 发送【未确认】热源告警（priority=5）
              └─ 手机 App“热源警报”弹出全屏警报
                     └─ 点“我知道了（全部确认）”→ POST 回各台电脑 :2587/ack/<id>
```

## 界面截图

以下截图来自 USB 调试模式的静音联调测试（模拟扫描包，抓拍图为红色占位图，确认地址为 `127.0.0.1` 测试端口；实际局域网部署会显示真实图和各台电脑的 IP）。

<table>
  <tr>
    <td align="center"><img src="docs/images/ntfy-received-button.png" width="230" alt="ntfy 通知与收到按钮"><br>ntfy 通知：【收到】按钮 + 抓拍图</td>
    <td align="center"><img src="docs/images/single-alert.png" width="230" alt="单条未确认告警全屏界面"><br>单条“未确认”告警全屏界面</td>
    <td align="center"><img src="docs/images/multi-alert.png" width="230" alt="两条同时告警全屏界面"><br>两条同时告警：一次全部确认</td>
    <td align="center"><img src="docs/images/app-settings.png" width="230" alt="热源警报 App 主界面"><br>App 主界面：权限/测试/兜底地址</td>
  </tr>
</table>

## 环境要求

- Windows 10/11 + PowerShell 7（`pwsh`）
- Python 3.10+（仅用标准库，无需额外 pip 依赖）
- ntfy 服务端 v2.38.4（Windows amd64）
- Android 手机：
  - ntfy App（F-Droid 或官方渠道安装，本仓库不分发第三方 APK）
  - 本仓库的“热源警报”App（minSdk 26，需 Android 8.0+；可从 Releases 下载 APK，或按本文档自行构建）

## 目录结构

```text
thermal-notify/
├─ bridge.py                   # 主程序：监听 scan_debug、推送 ntfy、提供 ack 服务
├─ config.example.json         # 配置模板；复制为 config.json 后修改
├─ start-notify.bat            # 一键启动（ntfy + bridge）
├─ stop-notify.bat             # 一键停止
├─ scripts/
│  ├─ service-ctl.ps1          # 启动/停止/状态；只管理本项目的进程
│  └─ fetch-ntfy-server.ps1    # 下载并校验 ntfy 服务端，可解压到 vendor\ntfy-server
├─ android-app/                # “热源警报” Android App 源码与构建脚本
│  ├─ AndroidManifest.xml
│  ├─ build.ps1                # aapt2 + javac + d8 + zipalign + apksigner，无需 Gradle
│  ├─ src/
│  ├─ res/
│  └─ tools/
└─ tests/
   ├─ test_unit.py             # 单元测试（纯标准库）
   ├─ run_e2e.py               # 端到端测试（临时目录 + 临时 ntfy）
   ├─ make_manual_bundle.py    # 生成模拟扫描包，便于手测
   ├─ send_test_notification.py
   └─ fixtures/
```

## 快速开始

### 1. 准备 Python 环境

```powershell
python -m venv .venv
```

本项目运行时不依赖第三方 Python 包；使用虚拟环境是为了隔离环境。

### 2. 获取 ntfy 服务端

```powershell
pwsh -NoProfile -File scripts\fetch-ntfy-server.ps1 -Extract
```

脚本会从 ntfy 官方 GitHub Release 下载 `ntfy_2.38.4_windows_amd64.zip`，校验 SHA256，并解压到 `vendor\ntfy-server\`。如果网络访问受限，可以用 `-Url` 指定镜像地址；脚本只校验压缩包。

### 3. 配置

复制模板并修改：

```powershell
Copy-Item config.example.json config.json
```

至少修改：

| 配置项 | 说明 |
|---|---|
| `scan_debug_dir` | 热成像服务写出的 `records\scan_debug` 目录（Windows 绝对路径） |
| `ntfy_url` | bridge 访问本机 ntfy 的地址，通常保持 `http://127.0.0.1:2586` |
| `public_base_url` | 手机访问本机 ntfy 的地址，例如 `http://192.168.1.100:2586`；USB 调试时可用 `http://127.0.0.1:2586` |
| `ack_port` | 本机确认服务端口，默认 `2587` |
| `ack_public_base_url` | 手机回发确认的地址，例如 `http://192.168.1.100:2587`；会写进通知里的【收到】按钮和“确认地址” |
| `source_name` | 机器显示名，例如 `1号机`；留空则不显示机器后缀 |
| `topic` | ntfy 主题，默认 `thermal-alert`；只允许字母、数字、`-`、`_` |
| `escalate_after_sec` | 未确认升级等待时间，默认 30 秒；升级通知正文中的秒数也使用该配置 |
| `escalate_priority` / `escalate_title` / `escalate_tags` | 升级通知的优先级、标题、标签；`escalate_title` 必须包含“未确认”（手机 App 只识别标题含“未确认”的通知） |

`config.json` 已被 `.gitignore` 忽略，不会被提交。

### 4. 启动服务

```powershell
.\start-notify.bat
```

或查看状态：

```powershell
pwsh -NoProfile -File scripts\service-ctl.ps1 -Action status
```

启动后会等待并校验两项健康检查，任一项失败都会打印对应日志并返回非零：

- ntfy：`http://127.0.0.1:2586/v1/health`，返回 `healthy: true`
- ack：`http://127.0.0.1:2587/health`，返回 `{"ok": true}`

启动脚本会按配置文件所在目录解析配置里的相对路径（`log_dir`、`pid_file`、`archive_dir`、ntfy 缓存目录等），与 `bridge.py` 行为一致；`stop-notify.bat` 在 `config.json` 丢失或损坏时也会回退到默认路径清理本项目进程。

停止：

```powershell
.\stop-notify.bat
```

停止逻辑只结束本项目启动的 `vendor\ntfy-server\ntfy.exe` 和命令行含本项目 `bridge.py` 路径的 Python 进程，不会按端口误杀其它服务。

### 5. 手机 ntfy 订阅

在手机 ntfy App 中添加订阅：

- 完整写法：`http://192.168.1.100:2586/thermal-alert`
- 若界面分成两栏：服务器地址 `http://192.168.1.100:2586`，主题 `thermal-alert`

手机和电脑需在同一局域网，Windows 防火墙需要允许入站 TCP **2586** 和 **2587**。

- **2586**：手机订阅 ntfy、拉取图片
- **2587**：手机点击【收到】或 App 点“我知道了”后回发 ack

防火墙示例（管理员 PowerShell）：

```powershell
netsh advfirewall firewall add rule name="thermal-notify ntfy 2586" dir=in action=allow protocol=TCP localport=2586 profile=private
netsh advfirewall firewall add rule name="thermal-notify ack 2587" dir=in action=allow protocol=TCP localport=2587 profile=private
```

### 6. 安装“热源警报”App

#### 从 Releases 安装

从 [Releases](https://github.com/rain-zhi/thermal-notify/releases) 下载 `thermal-alert-v1.1.apk`（版本 1.1，versionCode 2；SHA256 以 Release 页面说明为准）并安装到 Android 手机。

> 注：当前 Release 中的 `thermal-alert-v1.1.apk` 是较早的构建，尚未包含仓库最新源码里的修复（如相机权限/闪光灯、静音提示、确认地址限制等）；如需这些修复，请按下方“从源码构建”重新构建并安装。后续发布新 Release 后会更新此说明。

手机需要授予：

- 通知使用权（监听 ntfy 通知）
- 通知权限、全屏通知（Android 14+）
- 相机权限（运行时授权；仅用于警报时闪光灯）
- 电池优化白名单 / 自启动 / 后台高耗电允许（国产 ROM 常见要求）

Android 13+ 通过浏览器/文件管理器侧载 APK 时，系统可能以“受限设置”拦截“通知使用权”。如开启开关为灰色不可用，请到系统“设置 → 应用 → 热源警报 → 应用信息 → 右上角菜单 → 允许受限设置”，再返回开启通知使用权。

可在 App 主界面查看权限状态并跳转系统设置。App 默认处于正常状态（“静音测试模式”默认关闭）；测试时可勾选“静音测试模式”，只显示全屏界面/通知/日志，不响铃、不震动、不闪光、不改音量。注意：该模式开启期间对真实告警同样不响铃/不震动/不闪光，全屏界面和通知会显示“静音测试模式已开启（不响铃/不震动/不闪光）”提示；测试结束后请记得关闭。

#### 从源码构建

需要：

- JDK（`javac`、`java`、`keytool`），可用 `JAVA_HOME` 或 `-JbrBin` 指定
- Android SDK：Platform 35 + Build-Tools 35.0.0，可用 `ANDROID_HOME` / `ANDROID_SDK_ROOT` 或 `-ToolchainDir` 指定

```powershell
pwsh -NoProfile -File android-app\build.ps1 -JbrBin "C:\path\to\jdk\bin" -ToolchainDir "C:\path\to\android-sdk"
```

脚本用纯命令行工具链（aapt2 / javac / d8 / zipalign / apksigner）构建，不依赖 Gradle。构建产物为 `android-app\build\thermal-alert.apk`（minSdk 26 / Android 8.0+，targetSdk 35），并生成 `android-app\build\build_info.txt` 记录 size/SHA256。

首次构建会在 `android-app\keystore\` 生成本地调试签名密钥，该目录已被 `.gitignore` 忽略。自建 APK 使用的是这个本地 keystore，与 Releases 发布包签名不同：如果手机上已安装 Release 版，直接覆盖安装会因签名不一致失败，需要先卸载旧版再安装自建版；或者长期固定保留同一个 `android-app\keystore\` 用于自建升级。

## 手机端工作方式

1. 手机 ntfy 收到普通通知：`发现热源 · 方向`（可选带抓拍图）。
2. 升级等待时间内（默认 30 秒，由 `escalate_after_sec` 配置）点击通知里的【收到】按钮：
   - ntfy 向通知里的 `ack_public_base_url/ack/<告警编号>` 发 HTTP POST；
   - bridge 取消该告警的升级计时，不再发送升级通知。
3. 超时未点击：
   - bridge 发送 `【未确认】热源告警`（priority、tags 可配），正文带告警编号、方向、置信度、时间和“确认地址”。
4. 手机“热源警报”App 监听 ntfy 通知，只对标题含“未确认”的通知触发：
   - 弹出全屏红色界面；
   - 默认播放闹钟音、震动、闪光灯、中文语音播报；
   - 90 秒无操作自动停止（不确认）。
5. 点“我知道了（全部确认）”：
   - 停止警报；
   - 向当前显示的所有告警分别 POST 各自的 `确认地址`。

多条告警同时存在时（例如两台电脑同时升级），全屏界面会显示多张卡片，底部按钮固定可见，点一次会向每台电脑分别回发确认。

## 多台电脑部署（每台独立，方式 A）

两台（或多台）热成像电脑各自运行一套 `bridge + ntfy + ack`，互不依赖。

每台电脑的 `config.json` 只填自己的信息：

| 配置项 | 1号机示例 | 2号机示例 |
|---|---|---|
| `scan_debug_dir` | 本机 `records\scan_debug` | 本机 `records\scan_debug` |
| `ntfy_url` | `http://127.0.0.1:2586` | `http://127.0.0.1:2586` |
| `public_base_url` | `http://192.168.1.100:2586` | `http://192.168.1.101:2586` |
| `ack_port` | `2587` | `2587` |
| `ack_public_base_url` | `http://192.168.1.100:2587` | `http://192.168.1.101:2587` |
| `source_name` | `1号机` | `2号机` |
| `topic` | `thermal-alert` | `thermal-alert` |

注意：

- `ntfy_url` 始终是本机回环地址，不要填另一台电脑的 IP。
- 每台电脑的 Windows 防火墙都放行入站 TCP 2586、2587。
- 手机 ntfy 分别添加两个订阅：
  - `http://192.168.1.100:2586/thermal-alert`
  - `http://192.168.1.101:2586/thermal-alert`
- 通知标题和正文会带机器名（`source_name`），手机能区分来源。
- 每条告警的【收到】按钮和“确认地址”都指向发送它的那台电脑；App 点一次“我知道了（全部确认）”会按每条告警自己的地址分别回发。

## USB 调试模式（临时测试）

手机通过 USB 连接电脑时，可以不用局域网：

```powershell
adb reverse tcp:2586 tcp:2586
adb reverse tcp:2587 tcp:2587
```

配置里把 `public_base_url` 和 `ack_public_base_url` 改为本机回环地址（`http://127.0.0.1:2586` / `http://127.0.0.1:2587`），手机 ntfy 订阅 `http://127.0.0.1:2586/thermal-alert`。

USB 断开/重连或 adb 重启后，reverse 映射会丢失，需要重新执行上面两条命令。正式部署请使用局域网模式。

## 测试

### 单元测试

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_unit -v
```

覆盖：配置校验、中文 RFC 2047 编码、聚类/冷却/选图、alert_id、Actions 按钮编码、升级正文、AckManager 状态机、ack HTTP 接口、推送失败重试、source_name 等。

### 端到端测试

需要先按“获取 ntfy 服务端”准备好 `vendor\ntfy-server\ntfy.exe`，并创建 `.venv`。

```powershell
.\.venv\Scripts\python.exe -X utf8 .\tests\run_e2e.py
```

测试会在临时目录里启动临时 ntfy 和 bridge，不会写入真实 `scan_debug` 目录。默认使用 `127.0.0.1:2586`；如果本机正式服务已占用 2586，可以临时换端口：

```powershell
$env:THERMAL_NOTIFY_TEST_NTFY_PORT = "25986"
.\.venv\Scripts\python.exe -X utf8 .\tests\run_e2e.py
Remove-Item Env:THERMAL_NOTIFY_TEST_NTFY_PORT
```

如果 `.venv` 或 ntfy 可执行文件放在其它位置，可用环境变量 `THERMAL_NOTIFY_PYTHON`、`THERMAL_NOTIFY_NTFY_EXE` 覆盖路径。

测试输出位于 `tests\evidence\e2e\`（已忽略，不提交）。

### 手动模拟

```powershell
.\.venv\Scripts\python.exe tests\make_manual_bundle.py --dir tests\manual_scan_debug --position center --score 0.91
```

再让测试用 `bridge.py --config <测试配置>` 指向该目录即可。注意不要把模拟目录指向真实热成像的 `records\scan_debug`。

## 注意事项与已知限制

- **无认证、无 TLS**：ntfy 和 ack 服务默认是明文 HTTP，没有账号鉴权。建议只在可信局域网使用；需要公网/跨网访问时请自行加反向代理、TLS 和鉴权。
- **topic 可见性与伪造告警**：知道 ntfy 服务器地址和 topic 的人可以订阅或发布消息，也可以伪造标题含“未确认”的通知，触发手机全屏警报或伪造“确认地址”。建议仅在内网/可信局域网使用，配合防火墙限制来源；可用难以猜测的 topic 名降低被扫到概率，必要时在反向代理增加鉴权。
- **确认地址限制**：手机 App 只会向回环地址、RFC1918 私有地址、链路本地地址（含 IPv6 等价地址）以及你在 App 主界面配置的兜底确认地址主机发送 ack，其他地址会被拒绝并写入日志。升级通知里的“确认地址”仍应在可信网络中使用。
- **静音测试模式**：开启时对真实告警也只显示全屏/通知/日志，不响铃、不震动、不闪光、不改音量；界面和通知会显示静音提示，测试后请关闭。
- **手机通知监听**：App 依赖 Android 通知使用权监听 ntfy 通知。部分系统在覆盖安装 App 后不会自动重新绑定监听服务，如收不到通知，执行：
  ```powershell
  adb shell cmd notification allow_listener com.jiqigou.thermalalert/com.jiqigou.thermalalert.AlertListenerService
  ```
  或在系统“通知使用权”里关闭再打开。确认日志出现 `NotificationListener connected`。
- **全屏通知**：Android 14+ 需要允许“全屏通知”权限；否则可能只显示普通通知，不自动弹出全屏界面。
- **省电策略**：国产 ROM 建议允许自启动/后台高耗电，并把 App 加入电池优化白名单。
- **勿扰/音量为 0**：不同 ROM 对闹钟音量和勿扰的处理可能不同；正式使用前请在目标手机上实测一次真实响铃/震动/闪光。
- **ntfy 详情页**：触发升级时不要让手机停留在 ntfy 某个 topic 的详情页面，否则升级通知可能只出现在 App 内列表而不产生系统通知，导致“热源警报”App 收不到。
- **USB reverse**：每次 USB 重连后要重新执行 `adb reverse`。
- **自建/Release 签名**：Releases 包与自建 APK 签名不同；覆盖安装前需卸载旧版，或固定使用同一 `android-app\keystore\` 构建。
- **App 更新**：更新 APK 后建议检查通知监听服务是否仍在 Live 状态。

## 第三方组件

- ntfy 服务端与 ntfy Android App 是独立第三方项目，本仓库不包含其二进制，请遵循其各自许可证。
- 本项目不需要 npm；Android App 仅使用 Android 系统 API，无第三方 Java 依赖。

## License

MIT License，见 [LICENSE](LICENSE)。