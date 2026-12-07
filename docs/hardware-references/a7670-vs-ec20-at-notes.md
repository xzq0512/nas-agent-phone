# Quectel EC20 与 SIMCom A7670 常用 AT 指令对比速查

> 本文档整理自实际调试沉淀，用于硬件替换或底板调试参考。**生产运行期间请勿与 `modem-daemon` 并发打开 `/dev/modem` 串口。**

## 1. 基础信息、SIM 与电信 VoLTE 状态

| 用途 | Quectel EC20 | SIMCom A7670G |
|---|---|---|
| 模组固件版本 | `ATI` | `ATI` |
| SIM 卡就绪状态 | `AT+CPIN?`（期望 `READY`） | `AT+CPIN?` |
| 信号强度 | `AT+CSQ` | `AT+CSQ` |
| 运营商与制式 | `AT+COPS?` / `AT+QNWINFO` | `AT+COPS?` / `AT+CPSI?` |
| 开启电信 VoLTE | `AT+QCFG="ims",1` | `AT*IMSRCFG="switch",1` |
| 查询 VoLTE IMS 注册 | `AT+QCFG="ims"`（返回 `"ims",0,1` 或 `1,1`） | `AT+CGREG?` / `AT+CEREG?` |
| 查询电信 MBN 配置 | `AT+QMBNCFG="List"` | — |

## 2. 通话控制与 DTMF

| 用途 | Quectel EC20 | SIMCom A7670G |
|---|---|---|
| 拨号（分号语音呼叫不可少） | `ATD<号码>;` | `ATD<号码>;` |
| 来电接听 | `ATA` | `ATA` |
| 挂断电话 | `AT+CHUP` | `AT+CHUP` |
| 发送 DTMF 按键音 | `AT+VTS="<key>"` | `AT+VTS="<key>"` |
| 开启/关闭硬件 DTMF 检测 | `AT+QTONEDET=1` / `AT+QTONEDET=0`（URC `+QTONEDET:`） | — |

## 3. 音频通路对比（关键差异）

- **Quectel EC20（USB UAC 实时全双工）**：
  - 永久开启 USB UAC 声卡功能（第 7 位功能掩码置 `1`）：
    ```at
    AT+QCFG="USBCFG"
    AT+QCFG="USBCFG",0x2C7C,0x0125,1,1,1,1,1,0,1
    AT+CFUN=1,1
    ```
  - 每次通话接通后路由语音到 UAC（不保存，重启或挂断需重设）：
    ```at
    AT+QPCMV=1,2    # 接通时打开 UAC 语音路由
    AT+QPCMV=0      # 挂断后关闭
    ```
  - 若出现单通或杂音，部分固件可尝试 `AT+QAUDMOD=3`。

- **SIMCom A7670G（无 UAC，仅支持文件级放音/录音）**：
  - 上传音频文件到模组内部文件系统：`AT+CFTRANRX="c:/agent_play.wav",<len>`
  - 通话内向对端播放文件：`AT+CCMXPLAY="c:/agent_play.wav",0`
  - 通话内录对端语音：`AT+CREC=2,"c:/rec.wav"` / 停止 `AT+CREC=0` / 下载 `AT+CFTRANTX`

## 4. 短信（PDU 模式，支持中文与长短信）

| 指令 | 作用 |
|---|---|
| `AT+CMGF=0` | 设置为 PDU 模式 |
| `AT+CSCS="UCS2"` | 配合 PDU 编码中文 |
| `AT+CNMI=2,1,0,0,0` | 启用新短信 `+CMTI` URC 主动上报 |
| `AT+CMGL=4` | 读取全部短信（与 URC 互补防漏） |
| `AT+CMGS=<len>` | 发送 PDU 短信（`<Ctrl+Z>` 提交） |
| `AT+CMGD=<idx>` | 删除已读/已处理短信，避免模组 SIM/存储满导致拒收 |
