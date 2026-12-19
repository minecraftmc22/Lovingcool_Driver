# 04 · HID 数显协议(附录)

> 适用:酷灵的 HID"数显"产品线(小段码屏 / 水冷头数显),**不是你这块 4.0 寸串口屏**。
> 来源:`_baseClass/device_hid.js` + `_replace_LOVINGCOOL_MONITOR_INTERNAL/util/device_hid.js`。
> 状态:**只做了静态分析,没有真机验证**(手头没有数显设备)。字节布局照源码逐项抄录,命名与源码一致。

---

## 1. 设备识别

`HIDClass.getDeviceList()`(:118):`HID.devices()` 再按 `hidWhiteList` 过滤(vid / pid 在源码里是十进制):

| VID | PID | 十进制(源码写法) | 说明 |
|---|---|---|---|
| `5111` | `2007` | 20785 / 8199 | 公版,通天晓数显 |
| `5111` | `2008` ~ `2023` | 20785 / 8200 ~ 8227 | 各品牌 OEM(弈城 / 奥斯艾 / 锐拓 / MSI / 酷迈 / 磐利 / 首席 / COUGAR / 先马 …) |
| **`5111`** | **`200B`** | **20785 / 8203** | **酷灵**(本品牌白名单 `LOVINGCOOL_HID_WHITE_LIST`) |
| **`5111`** | **`2017`** | **20785 / 8215** | **酷灵 2026-03-26 新协议**,发送间隔 1000 ms |
| `1A2C` | `434D` | 6700 / 17229 | 隐翅虫自有数显,要求 `usagePage == 65281`(0xFF01) |
| `0DB0` | `99CB` | 3504 / 39371 | MSI EZ 数显 |
| `12B7` / `AAAA` | `1001` / `5555` | 4791 / 4097、43690 / 21845 | 首席玩家自有数显 |

打开方式:`new HID.HID(path)`,**只写不读**。设备识别串形如 `USB\VID_5111&PID_200B\...`,
代码里的 `isHidVidPid(deviceId, vid, pid)` 用正则从里面取十六进制再和十进制参数比较(`util/common.js`)。

## 2. 发送节奏

- 每次传感器数据回调(超时 1000 ms)重算一次 64 字节的 `sendList`。
- 发送循环 `startSendData`(:629):距上次发送满 `getSendIntervalTime()` 才发,发完立刻排下一次 → 实际就是固定周期。
  默认 **200 ms**(5 Hz);`5111:2017` 为 **1000 ms**(`_replace_…/util/device_hid.js:7-14`)。
- 连续失败 ≤ 10 次:等 200 ms 重试;超过:关闭设备。
- 用 node-hid 的 `write(Buffer(64))`,Windows 下**缓冲区第 0 字节是 Report ID**。

## 3. 报文布局(共 4 种,按设备选一)

数值预处理(`getIntValue`):`floor(min(值, 上限))`,温度上限 999、其它 9999;
温度在设置为华氏度时先做 `9/5×t+32` 转换。`xxxStart` 是整数或高位,`xxxEnd` 是小数×100 或低位。

### 3.1 默认布局(酷灵 `200B` / `2017` 都走这个)

Report ID = `0x01`。下表"偏移"是 64 字节缓冲区里的下标(含 Report ID):

| 偏移 | 字段 | 内容 |
|---|---|---|
| 0 | — | Report ID = `01` |
| 1~3 | — | 固定 `00 01 02` |
| 4 / 5 | `cpu_TempStart` / `cpu_TempEnd` | CPU 温度整数 / 小数×100 |
| 6 | `tempInt` | 0 = 摄氏,1 = 华氏 |
| 7 | `cpu_UnitInt` | CPU 利用率整数 % |
| 8 / 9 | `cpu_PowerDrawStart` / `End` | CPU 功耗:锐拓(`200A`)、酷灵 `200B` 发整数;否则发 `% 100`。`End` = 小数×100 |
| 10 / 11 | `cpu_RefreshRateStart` / `End` | CPU 频率 `/ 100` / `% 100` |
| 12 / 13 | `cpu_VidStart` / `End` | CPU VID 电压整数 / 小数×100 |
| 14 / 15 | `gpu_TempStart` / `gpu_TempEnd` | GPU 温度整数 / 小数×100 |
| 16 | `tempInt` | 同偏移 6 |
| 17 | `gpu_UnitInt` | GPU 利用率整数 % |
| 18 / 19 | `gpu_PowerDrawStart` / `End` | GPU 功耗 `% 100`;`End` 源码引用了不存在的变量,恒为 0 |
| 20 / 21 | `gpu_RefreshRateStart` / `End` | GPU 频率 `/ 100` / `% 100` |
| 22 / 23 | `cpuFan_RefreshRateStart` / `End` | CPU 风扇转速 `/ 100` / `% 100` |
| 24 / 25 | `fan_RefreshRateStart` / `End` | 第 2 个风扇转速 `/ 100` / `% 100` |
| 26 / 27 | `yearStar` / `yearEnd` | 年份前两位 / 后两位(`"20"` / `"26"`,注意是**字符串**,编码后同数字) |
| 28 / 29 | `month` / `date` | 月 / 日 |
| 30 / 31 / 32 | `hours` / `minutes` / `seconds` | 时 / 分 / 秒 |
| 33 | `day` | 星期,0 = 周日 |
| 34 | — | 内存利用率整数 % |
| 35 / 36 | `cpu_PowerDrawExtra` / `gpu_PowerDrawExtra` | CPU / GPU 功耗整百位(功耗 / 100) |
| 37 | `displayMode` | 酷迈:0 温度 1 利用率 2 循环 |
| 38 | `cycleInterval` | 循环切换间隔(秒),默认 5 |
| 39 | `cpuFlag` | 0 选 CPU,1 选 GPU |
| 40 | `darkFlash` | 中尉:显示标志位,1 CPU 温度 / 2 CPU 利用率 / 4 GPU 温度 / 8 GPU 利用率,可相加;默认 1 |
| 41 / 42 | `displayMode` | 奥斯艾(0 温度 1 功率)/ 锐拓(0 利用率 1 功率) |
| 43 / 44 | `mem_TempStart` / `mem_TempEnd` | 内存温度整数 / 小数×100 |
| 45 | `tempInt` | 同偏移 6 |
| 46 / 47 | `mem_RefreshRateStart` / `End` | 内存频率 `/ 100` / `% 100` |
| 48 | `displayMode` | 0 CPU / 1 GPU / 2 RAM / 3 循环 |
| 49 / 50 / 51 | `cpu_ / gpu_ / mem_Utilization_Decimal` | 利用率小数×100 |
| 52~63 | — | 0 |

源码位置:`_baseClass/device_hid.js:523`(数组初值)、`:564` 起(逐项赋值)。

### 3.2 "新 HID"布局(`usagePage == 12`)

Report ID = `0x00`,多字节字段一律 **u16 大端**(`toUint16Be`):

```
00 40  cpuTemp  cpuUtil  cpuFreq(H L)  fan(H L)  cpuPower(H L)
gpuTemp  gpuUtil  gpuFreq(H L)  gpuFan(H L)  gpuPower(H L)
memUsage  memTotalMB(H L)  diskUtil  diskTotal(H L)  00 ×9
```

### 3.3 首席玩家数显(`12B7:1001`、`5111:200F`)

```
偏移: 0     1     2     3     4     5        6         7       8       9     10       11        12   13   14
      00    87    65    01    01    cpuTemp  cpuUtil  fanL    fanH    02    gpuTemp  gpuUtil   00   00   checksum
```

所有数值先 `min(值, 99)`;`checksum = sum(偏移 0~13) & 0xFF`(偏移 14 原本被赋成"摄氏 0 / 华氏 1",随即被校验和覆盖)。

### 3.4 YCC 数显(`1A2C:434D`,usagePage 0xFF01)

6 字节:`07 FF FF 百 十 个` —— Report ID `07`,后跟所选温度(`cpuFlag` 为 0 取 CPU,否则 GPU)的三个十进制位。

---

## 4. 源码里的疑点(照抄即可,别"修")

- 华氏度模式下 `cpu_TempEnd = (摄氏原值 − 华氏整数) × 100`,单位混用,值没有意义。
- `yearStar/yearEnd/month/...` 以 JS 字符串形式放进 `Buffer.from([...])`,`"20"` 会被当成数值 20,结果碰巧正确。
- `gpu_PowerDrawEnd` 引用了未定义的 `gpuPowerDraw`,`NaN` 进 `Buffer.from` 变成 0。
- `cpu_PowerDrawExtra` 把 100 W 进位到单独字节,但 `cpu_PowerDrawStart` 在酷灵机型上发的又是完整整数功耗,两者语义重叠,固件怎么用未知。

这些说明固件大概率只读其中一小部分字节。真要实现,建议先用现成软件抓一轮实际报文再对照。
