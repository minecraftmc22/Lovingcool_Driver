# LOVINGCOOL MONITOR 逆向分析

| | |
|---|---|
| 分析对象 | `E:\Program Files\LOVINGCOOL MONITOR`(安装包 `HT_LED Setup 1.0.2.exe`,内部包名 `LOVINGCOOL_MONITOR_INTERNAL`,版本 **2.3.50**) |
| 作者信息 | 东莞宏泰科技(Dongguan Hongtai Technology)—— 同一套代码给 100 多个品牌贴牌 |
| 技术形态 | Electron 应用(非内核驱动),代码经混淆(单行、`_0x` 标识符) |
| 你的屏 | `USB\VID_33C3&PID_7791` → **COM10**,型号 `TXW818-ST7701S-4.0inch`,**480×480**,固件 **4.5**,UID `045868142D47` |
| 方法 | 解包 `app.asar` → 格式化 → 静态分析 → 用官方程序日志里的 **84 个真实收发帧逐字节验证** |

## 结论(先看这个)

1. **它不是驱动,也不需要驱动。** 屏是标准 **USB CDC-ACM** 设备,Windows 自带的 `usbser.sys` 自动接管成 COM 口。
   软件里那套 `devcon.exe` / `pnputil` 只是设备变成"未知 USB 设备"时的修复兜底。
   自己写只需要打开 `\\.\COM10`,2,000,000 波特率(名义值),8N1,**打开时把 DTR 拉高**(不拉屏就完全不应答)。
2. **协议非常简单,全部内容就三件事:**
   - **命令帧**:`55 AA | len(u16le, = payload+7) | cmd | payload | sum16(前面所有字节, u16le)`,应答同格式。
   - **实时推流**:发命令 `0x11` 进入实时模式 → 持续写 `len(u32le) | JPEG | sum16` → 每 1.5 秒再发一次 `0x11` 保活。
   - **收尾**:裸发 `FF D9 FF D9` 结束流。官方还会发 `0x01` 让屏重启回待机画面 —— 这步是可选的,而且有坑
     (屏会重启、约 12 秒不在线,期间占着串口会让它之后长时间不应答),见 [docs/02 §6](docs/02_串口屏协议.md)。
   详见 [docs/02_串口屏协议.md](docs/02_串口屏协议.md)。
3. **屏里不存主题。** 这个版本把主题(一个 JSON 控件树)在隐藏的 Chromium 窗口里渲染出来,抓帧压成 JPEG 推给屏;
   屏只是一块"串口帧接收器"(`upload`/`play`/`runTheme` 在代码里是空函数)。
   所以你自己写时,画面怎么画完全自由,只要最后是"设备分辨率的标准 JPEG"。
4. **真正又重又烂的部分你都不需要**:强制管理员运行、HWiNFO 取传感器、隐藏窗口抓帧、ffmpeg 转码、杀占用串口的进程、开机隐藏计划任务。
   问题清单见 [docs/05_原实现问题清单.md](docs/05_原实现问题清单.md)。

## 帧长什么样(已用真机帧验证)

```
发 55 AA 07 00 06 0C 01                      ← getDeviceInfo
收 55 AA 0B 01 06 7B 22 63 6D ... 7D 7D 72 4D  ← 260 字节 JSON:
     {"cmd":"info","data":{"uid":"045868142D47","width":480,"height":480,"model":"TXW818-ST7701S-4.0inch","version":"4.5",...}}

发 55 AA 07 00 11 17 01                      ← 进入实时模式(也是保活帧)
发 57 00 00 00 FF D8 ... FF D9 xx xx          ← 每帧图像:u32 长度 + JPEG + u16 和
发 55 AA 09 00 15 00 0A 27 01                 ← setMotionTimeout
收 55 AA 08 00 15 00 1C 01                    ← 应答 payload = 00 表示 OK
```

## 目录

```
_reverse/                      ← 仓库根目录
├─ README.md                      本文件
├─ docs/
│  ├─ 01_软件架构.md              包结构、模块职责、启动流程、提权/自启、网络端点
│  ├─ 02_串口屏协议.md   ★核心     帧格式、命令表、连接时序、实时推流、收尾、OTA(仅供了解)
│  ├─ 03_推流与主题格式.md         渲染链路、帧体积档位、主题 JSON、.ht 包格式
│  ├─ 04_HID数显协议.md            酷灵数显(5111:200B / 2017)的 64 字节 HID 报告
│  └─ 05_原实现问题清单.md         有代码/日志证据的设计问题
├─ reference/
│  ├─ lcmonitor.py       ★参考实现  零依赖 Python(Win32 串口 + 协议 + 命令行)
│  ├─ testpattern_480x480.jpg      demo 用的测试图
│  └─ captured/                    真机抓包证据(来自官方日志)
├─ app_asar/            原样解包的 app.asar(17106 个文件)—— 只在本地,不进仓库
├─ app_asar_pretty/     格式化后的 main/ 与 ui/ JS —— 只在本地,不进仓库
└─ tools/               本次用到的脚本(解包、格式化、日志取证、验帧、回环冒烟测试)
```

文档里引用源码的格式是 `文件:行号`,均相对 `app_asar_pretty/main/`。那两份是官方程序的解包 / 格式化副本(厂商代码,共 370 MB),
**不在这个仓库里**,只在逆向时的工作目录 `E:\Program Files\LOVINGCOOL MONITOR\_reverse` 下。
要自己复核行号:先 `python -I tools\asar_tool.py extract <安装目录>\resources\app.asar app_asar` 解包,再用 `tools\jsbeautify` 里锁定版本的
js-beautify(1.15.4,缩进 2 空格)格式化其中的 `main/` 和 `ui/`;版本或参数不同,行号会有出入。

## 参考实现怎么用

在仓库根目录下(本机是 `E:\Program Files\LOVINGCOOL MONITOR\_reverse`):

```bat
cd reference
python lcmonitor.py selftest
python ..\tools\smoke_test.py
python lcmonitor.py list
python lcmonitor.py info
python lcmonitor.py demo
python lcmonitor.py demo --fps 60 --profile highQuality
python lcmonitor.py demo --seconds 10 --restart
python lcmonitor.py show --image a.jpg b.jpg --fps 5
python lcmonitor.py light --value 80
python lcmonitor.py restart
python lcmonitor.py recover
```

| 命令 | 作用 |
|---|---|
| `selftest` | 不接设备:用真机抓包帧验证编解码器 |
| `..\tools\smoke_test.py` | 不接设备:假串口回放真机应答,跑完整连接 + 推流 + 两种收尾 + 恢复流程 |
| `list` / `info` | 找屏;读型号 / 分辨率 / 固件(只有一个屏时不用写 `--port`) |
| `demo` | 推动画测试卡(方向箭头 + 弹跳小球 + 帧计数),默认 30 fps,Ctrl+C 退出;默认不发重启命令 |
| `demo --restart` | 退出时按官方流程发 `0x01` 让屏重启(屏会掉线约 12 秒,见 docs/02 §6) |
| `show --image …` | 把图片按设定帧率推到屏上 |
| `light --value 0~100` | 背光 |
| `restart` | 只发重启命令并等屏重新枚举(慎用) |
| `recover` | 屏"端口在但不应答"时的恢复手段:重启即插即用设备(需要管理员) |

> **先退出托盘里的官方程序。** COM 口是独占的,官方程序在跑时打开会报"拒绝访问"。

**验证到哪一步了(2026-12-19 在你的屏上实测,均为最终版代码):**

| 项目 | 状态 |
|---|---|
| 帧编解码器 | 已验证:对官方日志里 84 个真实应答帧全部通过;真机 `getDeviceInfo` 应答解码后再编码,逐字节一致 |
| 回环测试 | 已验证(`tools\smoke_test.py`,18 项):假串口回放真机应答,跑完整个 `connect()` → 推流 → 两种收尾 → 等重新枚举 → `recover` |
| **真机 `info` / `list` / `light`** | **已跑通**:读回型号 `TXW818-ST7701S-4.0inch`、480×480、固件 4.5;背光设 90 读回 90、设回 100 读回 100 |
| **真机推流** | **已跑通**:静态图 5 fps × 20 秒(100 帧)、动画 30 fps × 15 秒(451 帧)、60 fps × 12 秒(720 帧) |
| 链路吞吐 | 已测:全速推送 **319 fps ≈ 11.1 MB/s** 持续 10 秒无反压(屏是 USB 2.0 高速设备,带宽不是瓶颈) |
| 退出后立刻重连(不发 `restart`) | 已验证:推流结束 → 关串口 → 马上 `info`,应答正常(多次) |
| `restart`(发 0x01) | 已验证新版流程。推流后发:屏重启并重新枚举,COM 口**约 12 秒**后回来;程序收到应答后立刻关串口、等端口回来、再留 3 秒,之后立刻连接正常(1 次;另有 1 次程序发完即退出,也正常)。待机下发:没有重新枚举,立刻连接正常(1 次)。旧流程(重启期间一直开着串口)出过 2 次"端口在但数分钟不应答",见 docs/02 §6 |
| `recover` | 已验证:重启即插即用设备 → 约 12 秒端口回来 → 握手成功 |
| **画面本身** | **你已确认(2026-12-19)**:`demo` 的画面和方向、`demo --fps 60`、结束后不发重启、`demo --restart` 之后,反馈都正常 |

想亲眼看一下(退出托盘程序后):

```bat
python lcmonitor.py demo
```

屏上应该是深蓝底、顶部一个白色箭头和 `TOP` 字样、一个黄色小球左右上下弹跳、底部有帧计数。
`Ctrl+C` 退出后默认**不发**重启命令,只是结束推流并关串口;想让屏重启回它自己的待机画面就用 `demo --restart`。

## 自己写的时候,建议的最小架构

```
[数据源] 传感器(LibreHardwareMonitor 等) / 时间 / 图片
     ↓
[渲染]   画到 480×480 的位图(SkiaSharp、Pillow、WebView2 截图……随意)
     ↓  转 JPEG,控制单帧体积(官方档位 30 / 60 / 80 KB)
[协议]   命令帧 + 图像帧(本目录 reference/lcmonitor.py 可直接照抄)
     ↓
[串口]   \\.\COMx,2000000,8N1,拉高 DTR;单写线程;每 1.5 s 保活;带超时的异步读写
```

- 不需要管理员权限(COM 口普通用户可开)。只有取传感器若用 HWiNFO 才需要。
- **DTR 必须拉高**,否则屏对任何命令都不应答(真机实测;RTS 无关)。pyserial 写 `ser.dtr = True`,Win32 把 `DCB.fDtrControl` 设成 `DTR_CONTROL_ENABLE`。
- 图像必须按设备信息里的 `width × height` 发,官方从不发别的分辨率。
- **带宽不是瓶颈**:实测全速推送 319 fps ≈ 11.1 MB/s,60 fps × 35 KB 毫无压力。真正决定帧率的是你这边画图 + 编码的速度,以及屏解码的速度。
- **连接要带重试**:刚关掉串口又立刻重连、或设备刚插回时,第一次握手可能失败;关掉端口隔几秒重试就行
  (官方 55 次握手里 14 次如此,重试后全部成功;它却提示用户"拔插设备")。
- **串口读写用带超时的异步 I/O**。同步调用在屏不响应时会无限期卡住(真机见过 `GetCommState` 永不返回)。
- **`restart`(0x01)能不发就不发**。推流结束只发 `FF D9 FF D9` 再关串口,屏不会重启。非要发的话:
  收到应答后**立刻关串口**,等 COM 口消失再出现(约 12 秒),再留几秒,然后带重试地连接。
  重启期间占着串口,会让屏之后数分钟"端口在但不应答"(详见 docs/02 §6)。
- 应答要按命令码匹配:保活 `0x11` 的应答会在缓冲里积压,别把读到的第一帧当成当前命令的应答。
- 画面方向:设备信息里 `angle: 270`,但官方默认不额外旋转(你的配置里 `rotate` 存的是 360,等价 0)。实测不旋转方向就是对的,别照着 `angle` 去转。

## 你已确认的点(2026-12-19)

- [x] 跑 `demo`:屏上画面正常,`TOP` 箭头朝上(不用额外旋转)
- [x] `demo --fps 60`:正常
- [x] `demo` 结束(默认不发重启)后:屏的表现正常
- [x] `demo --restart` 后:屏重新出现,表现正常
- [ ] (可选,没专门问)`show --image 你的图.jpg`:真实照片 / 主题画面的观感(JPEG 质量、色彩)

## 许可证

MIT,见 [LICENSE](LICENSE)。文档和代码都在其内,可以自由使用和修改,包括放进闭源项目;保留版权声明和许可声明即可。
