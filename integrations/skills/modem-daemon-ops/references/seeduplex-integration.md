# 豆包端到端实时语音（Seeduplex 1.2.6.1）接入指南

本文档记录 NAS 上 `modem-daemon`（结合 Quectel EC20/EC25 UAC 声卡）接入火山引擎豆包端到端实时全双工语音模型的协议细节、音频 DSP 处理及排障经验。

---

## 一、协议与鉴权规范

### 1. 接入地址与 Header
- **WebSocket URL**: `wss://openspeech.bytedance.com/api/v3/duplex/realtime/dialogue`
- **请求头**:
  ```http
  X-Api-Key: <火山引擎 API Key Secret>
  ```
- **关键避坑（HTTP 401 Unauthorized）**：
  火山引擎控制台“API Key 管理”中，列表显示的名称往往带有时间戳（如 `api-key-20261112...`），这是 **Key 名称（Name）**，并非真正的密文。必须点击右侧的“查看/复制”按钮获取那一串 UUID / Secret 字符（形如 `xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx`）。传错名称会直接被服务端以 `HTTP 401` 拒接握手。

---

## 二、音频 DSP 与时钟节拍对齐

### 1. 硬件采样率与模型采样率约束
- **电话声卡（EC20 UAC）**：`8000Hz, 16-bit Mono S16_LE`（ALSA: `plughw:CARD=EC20CEHDLG,DEV=0`）。
- **Seeduplex 上行要求**：`16000Hz, 16-bit Mono PCM`，**必须以 20ms 为单位切片**（每包正好 640 字节）。
- **Seeduplex 下行输出**：`24000Hz, 16-bit Mono PCM`（格式声明为 `pcm_s16le`）。

### 2. 双向重采样算法（零额外依赖，纯 NumPy 实现）
- **上行（8kHz → 16kHz，2x 插值）**：
  ```python
  def resample_8k_to_16k(pcm_8k: bytes) -> bytes:
      if not pcm_8k: return b""
      arr_8k = np.frombuffer(pcm_8k, dtype=np.int16).astype(np.float32)
      n = len(arr_8k)
      if n == 0: return b""
      x_old = np.arange(n)
      x_new = np.linspace(0, n - 1, n * 2)
      return np.interp(x_new, x_old, arr_8k).astype(np.int16).tobytes()
  ```
- **下行（24kHz → 8kHz，3:1 平滑抽取与抗混叠）**：
  ```python
  def resample_24k_to_8k(pcm_24k: bytes) -> bytes:
      if not pcm_24k: return b""
      arr_24k = np.frombuffer(pcm_24k, dtype=np.int16).astype(np.float32)
      n = len(arr_24k)
      trim = n - (n % 3)
      if trim <= 0: return b""
      arr = arr_24k[:trim].reshape(-1, 3)
      # 三点平滑低通，防止抽取产生高频混叠啸叫
      smoothed = (arr[:, 0] * 0.25 + arr[:, 1] * 0.5 + arr[:, 2] * 0.25)
      return np.clip(smoothed, -32768, 32767).astype(np.int16).tobytes()
  ```

### 3. 上行严格时钟节奏发送
官方硬性约束：**发送速率偏离实际节奏（过快或过慢）都将触发服务端错误**。
上行发送线程必须以 `tick = 0.02`（20ms）为基准循环：
```python
next_time = time.time()
while running:
    # 读取 320 字节 8k PCM -> 升采样为 640 字节 16k PCM
    ...
    await ws.send(json.dumps({"type": "input_audio_buffer.append", "audio": b64_pcm}))
    next_time += 0.02
    sleep_s = next_time - time.time()
    if sleep_s > 0:
        await asyncio.sleep(sleep_s)
    else:
        next_time = time.time() # 追赶防漂移
```

---

## 三、实时打断（Barge-in）与工具调用（FC）

### 1. 毫秒级打断实现
下行音频播放由独立的后台工作线程通过标准管道喂给 `aplay`：
```bash
aplay -q -D plughw:CARD=EC20CEHDLG,DEV=0 -f S16_LE -r 8000 -c 1 -t raw
```
当 WebSocket 收到事件 `conversation.item.input_audio_transcription.started`（服务端检测到用户开口起音）时：
1. 立刻清空 Python 本地内存音频队列 `_audio_queue`；
2. 对当前 `aplay` 进程调用 `proc.terminate()`，模组端声音立即停止，避免残音自激回灌；
3. 新增回复出声时重新启动 `aplay` 进程。

### 2. 工具调用回传
模型下发 `response.function_call_arguments.done` 时包含 `name`, `call_id` 和 `arguments`：
- 本地执行函数（如 `hangup_call` 或 `dispatch_task` 创建后台任务）；
- 必须通过 `conversation.item.create` 携带 `type: function_call_output` 与相同 `call_id` 回传给服务端。

---

## 四、双轨热切换与环境变量持久化

- **环境变量**：
  - `TALK_ENGINE=seeduplex`（可选 `pipeline` / `seeduplex`）；
  - `VOLC_API_KEY=<REDACTED>`；
  - `SEEDUPLEX_VOICE=zh_female_vv_jupiter_bigtts`；
  - `SEEDUPLEX_URL=wss://openspeech.bytedance.com/api/v3/duplex/realtime/dialogue`。
- **持久化陷阱**：
  Docker 容器内部的进程在不重建（仅 restart）时无法读取宿主 `.env` 的增量变量。在 `talk.py` 启动阶段增加自动解析挂载卷 `/data/.env` 的逻辑，确保无需销毁容器即可动态加载最新密钥与切换引擎。

---

## 五、模组底层硬件音频开流陷阱（严重：麦克风全静音无回复）

### 1. 故障现象
接听电话后能正常听到开场白和系统播报，但**对方说话后 AI 没有任何反应或回复**，最终导致通话超时挂机。

### 2. 根因机制
Quectel EC20/EC25 模组在电话建立后，基带芯片与 USB Audio 之间是断开的。
必须显式向模组串口发送 **`AT+QPCMV=1,2`**，模组才会把通话下行音频路由到 UAC 扬声器，并把通话上行音频路由到 UAC 麦克风。
如果仅仅在软件层启动了 Linux ALSA 的 `arecord`，声卡读出的全部是振幅为 0 的静音字节。由于豆包服务端持续接收静音帧，VAD 永远不会触发开口事件，导致模型完全无回复。

### 3. 标准解决流程
在启动全双工收发前，必须调用底层驱动的 `_audio_on()`，挂机后调用 `_audio_off()`：
```python
# 必须先向模组下发 AT+QPCMV=1,2 并启动 uac
self.p._audio_on()
try:
    asyncio.run(self._async_run(system, opening))
finally:
    self.p._audio_off()  # 发送 AT+QPCMV=0 并释放声卡
```
在麦克风推送循环中，可计算每个 20ms 分片的 RMS 能量，若 RMS > 300 打印日志，用于取证是否真正采集到了人声。

---

## 六、低延迟与稳定性优化（生产参数）

上面第二、三节的基础实现能用，但长通话会累积时延、出现帧边界爆音。以下四条是实测后应当直接采用的参数，不要退回基础版。

### 1. 下行重采样必须带残差缓冲
基础版 `resample_24k_to_8k` 每次丢弃 `n % 3` 个采样点。下行音频块长度不保证是 3 的整数倍，逐块丢弃会让波形相位不断跳变，听感是轻微爆音与嘶声。改为类封装，把余数留到下一块拼接：

```python
class Downsampler24kTo8k:
    def __init__(self):
        self.rem = np.zeros(0, dtype=np.int16)

    def reset(self):                      # 每次打断/新回复前必须 reset
        self.rem = np.zeros(0, dtype=np.int16)

    def process(self, pcm_24k: bytes) -> bytes:
        if not pcm_24k:
            return b""
        cur = np.frombuffer(pcm_24k, dtype=np.int16)
        if len(self.rem):
            cur = np.concatenate([self.rem, cur])
        n = len(cur)
        trim = n - (n % 3)
        self.rem = cur[trim:]
        if trim == 0:
            return b""
        arr = cur[:trim].astype(np.float32).reshape(-1, 3)
        smoothed = arr[:, 0] * 0.25 + arr[:, 1] * 0.5 + arr[:, 2] * 0.25
        return np.clip(smoothed, -32768, 32767).astype(np.int16).tobytes()
```

### 2. 上行升采样不要用 np.interp + linspace
`np.linspace` / `np.interp` 每 20ms 调一次，构造坐标数组的开销在这个频率下不可忽略。直接按偶数位复制、奇数位取相邻均值：

```python
def process(self, pcm_8k: bytes) -> bytes:
    arr = np.frombuffer(pcm_8k, dtype=np.int16)
    n = len(arr)
    out = np.empty(n * 2, dtype=np.int16)
    out[0::2] = arr
    interp = np.empty(n, dtype=np.float32)
    interp[:-1] = (arr[:-1].astype(np.float32) + arr[1:].astype(np.float32)) * 0.5
    interp[-1] = arr[-1]
    out[1::2] = np.clip(interp, -32768, 32767).astype(np.int16)
    return out.tobytes()
```

### 3. 上行节拍必须做滞后纠正
只做 `next_time += 0.02` 追赶不够：系统瞬时卡顿后采集指针会落后于真实时间，落后量不随时间自愈，表现为通话越久延迟越大。每轮读位置时检查滞后量，超过 5 帧（100ms）就把指针跳到最新位置，主动丢帧换低延迟：

```python
lag = uac.pos() - seen
if lag > CHUNK_20MS_8K * 5:      # 320 * 5 = 1600 字节 = 100ms
    seen = uac.pos() - CHUNK_20MS_8K
```

### 4. aplay 必须显式压低驱动缓冲
默认 ALSA 缓冲可达数百毫秒，模型已经出声但电话里还没响，打断时也会拖尾。启动 `aplay` 时加：

```
aplay -q -D <dev> -f S16_LE -r 8000 -c 1 -t raw --buffer-time=80000 --period-time=20000
```

同时下行队列用 `queue.Queue(maxsize=100)` 且 `put_nowait` 吞掉 `queue.Full`——宁可丢最新帧也不能让接收协程阻塞，接收协程一卡，整个会话的事件处理（含打断）全部延迟。

### 5. WebSocket 心跳参数
`websockets.connect(..., ping_interval=15, ping_timeout=10, max_size=10*1024*1024)`。默认 20s 心跳在弱网下恢复慢；`max_size` 默认 1MB，长回复的音频帧聚合后可能超限。

---

## 七、第三方依赖在容器重建后不丢

`websockets` 这类新增依赖若只 `pip install` 进容器层，镜像重建即丢失。`/data` 是挂载卷，把依赖装进 `/data/pylib` 并在模块顶部前置 `sys.path`：

```bash
docker exec modem-daemon pip install -t /data/pylib -i https://mirrors.aliyun.com/pypi/simple/ websockets
```

```python
import sys
if "/data/pylib" not in sys.path:
    sys.path.insert(0, "/data/pylib")
import websockets
```

`/app` 下的 `.py` 修改同理——`docker cp` 写入即可热生效，但容器重建会回退到镜像内版本，重要修改必须同步回宿主构建目录 `/path/to/nas/Docker/modem-daemon/app/` 并重新 `docker build`。

