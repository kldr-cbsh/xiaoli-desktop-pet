"""小栗与 MiniSkydive 的进程适配层。

通过上游的运行时、HTTP 路由与执行器接入，第三方源码保持独立。
引擎来源 https://github.com/MiG-NJU/MiniSkydive （3979e60fe35a）
本机识别采用 SenseVoiceSmall 的 int8 ONNX 版，模型来自
https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17
"""

import asyncio
import base64
import json
import os
import re
import secrets
import sys
import tempfile
import threading
from pathlib import Path

wire = sys.stdout.buffer if __name__ == "__main__" else None
if __name__ == "__main__":
    sys.stdout = sys.stderr


def notify_jh(kind, **data):
    """向桌宠进程发送一条 UTF-8 事件，保证每个事件占一行。"""
    wire.write((json.dumps(dict(event=kind, **data), ensure_ascii=False) + "\n").encode())
    wire.flush()


HOME = Path(__file__).resolve().parents[1] / "runtime" / "MiniSkydive"


def dependencies_jh():
    """从独立运行环境加载语音引擎与 DLL，不依赖开发机的 Python 包目录。"""
    global dll_dir
    sys.path[:0] = [str(HOME / "src"), str(HOME / "lib")]
    dll_dir = os.add_dll_directory(str(HOME / "lib/sherpa_onnx/lib"))
    os.chdir(HOME)
    # 先加载数值库再加载识别器，避免 Windows 在混用 DLL 时初始化失败。
    import numpy  # noqa: F401
    import onnxruntime  # noqa: F401
    import sherpa_onnx  # noqa: F401


def needs_check_jh(cmd, careful):
    """按动作类型与用户勾选的保护选项决定是否需要逐步确认。"""
    v = cmd.verb.lower()
    if v in (
        "say",
        "noop",
        "wait",
        "done",
        "escalate",
        "pen",
        "marker",
        "label",
        "caption",
        "clear",
        "move",
        "scroll",
    ):
        return False
    text = str(cmd.args.get("text", "")).strip().lower()
    if v == "open_app" and text in (
        "计算器",
        "记事本",
        "画图",
        "文件资源管理器",
        "资源管理器",
        "calculator",
        "notepad",
        "notepad.exe",
        "calc.exe",
        "calc",
        "explorer",
        "explorer.exe",
        "mspaint",
        "paint",
        "浏览器",
        "chrome",
        "edge",
        "msedge",
        "chrome.exe",
        "msedge.exe",
    ):
        return False
    if v == "open_url" and text.startswith(("https://", "http://")) and not careful:
        return False
    if v in ("open_app", "open_url", "hotkey", "press", "type", "drag", "stroke", "mouse_down"):
        return True
    return careful or v not in ("click", "double_click", "right_click", "mouse_up")


class Gate:
    """操作执行前的确认关卡：记录敏感动作、等待用户允许并统计执行次数。"""

    def initialize_jh(self, executor, mode):
        """保存平台执行器和操作状态，每次任务独立记录确认请求。"""
        self.executor = executor
        self.dry = mode == "dry"
        self.active = False
        self.pending = None
        self.careful = True
        self.auto = False
        self.fail = False
        self.epoch = 0
        self.count = 0
        self.screen_error = threading.Event()

    def reset_jh(self):
        """使旧任务编号失效，唤醒仍在等待的许可请求并按拒绝处理。"""
        self.epoch += 1
        self.active = False
        if self.pending and not self.pending[1].done():
            self.pending[1].set_result(False)
        self.pending = None

    async def execute_jh(self, cmd, frame):
        """为每个敏感动作单独生成一次许可，等待期间若已停止则不再执行。"""
        from skydive_agent.types import ActionResult

        seq = self.epoch
        if not self.active:
            raise asyncio.CancelledError()
        if self.screen_error.is_set():
            raise RuntimeError("screen_unavailable")
        if len(cmd.raw) > 4096:
            self.fail = True
            return ActionResult(command=cmd, ok=False, error="Command too long to review")
        if not self.auto and needs_check_jh(cmd, self.careful):
            permit = asyncio.get_running_loop().create_future()
            ident = secrets.token_hex(8)
            self.pending = (ident, permit)
            notify_jh("confirm", id=ident, action=cmd.raw[:4096], verb=cmd.verb)
            try:
                ok = await asyncio.wait_for(permit, 40)
            except asyncio.TimeoutError:
                ok = False
            finally:
                if self.pending and self.pending[0] == ident:
                    self.pending = None
            if not ok:
                if seq == self.epoch:
                    self.active = False
                    self.fail = True
                    notify_jh("reject")
                    asyncio.create_task(self.stop_jh())
                return ActionResult(command=cmd, ok=False, error="Cancelled by user")
        if not self.active or seq != self.epoch:
            raise asyncio.CancelledError()
        if self.screen_error.is_set():
            raise RuntimeError("screen_unavailable")
        res = await self.executor.execute(cmd, frame)
        if cmd.verb not in ("noop", "done", "say", "escalate"):
            self.count += 1
        if not res.ok:
            self.fail = True
        return res

    # Python、Qt 或外部库按固定名称调用的入口统一映射到上方带成员后缀的实现。
    __init__ = initialize_jh
    execute = execute_jh


async def run_jh(params, root):
    """初始化原生引擎，通过进程内 HTTP 路由处理指令、事件与语音流。"""
    from io import BytesIO

    import httpx
    from PIL import Image
    from skydive_agent.actions.esc_monitor import GlobalEscMonitor
    from skydive_agent.actions.executor import make_platform_executor
    from skydive_agent.agent.runtime import SkyDiveRuntime
    from skydive_agent.api.server import create_app
    from skydive_agent.config import AppConfig
    from skydive_agent.llm.client import UnifiedDualModeLLM
    from skydive_agent.types import ScreenFrame

    # 转换 DeepSeek 的推理参数。桌宠只通过管道和本进程通信，不监听外部端口。
    class Compat(httpx.AsyncHTTPTransport):
        """兼容传输层：按目标接口调整推理参数，不改动其他请求。"""

        async def handle_async_request_jh(self, req):
            """根据目标接口调整推理参数，其他请求沿用原传输逻辑。"""
            if req.url.path.endswith("/_dedup_health"):
                return httpx.Response(404, request=req)
            if (
                req.method == "POST"
                and req.url.host == "api.deepseek.com"
                and req.url.path.endswith("chat/completions")
            ):
                body = json.loads(await req.aread())
                body.pop("chat_template_kwargs", None)
                body["thinking"] = {"type": "disabled"}
                headers = dict(req.headers)
                headers.pop("content-length", None)
                req = httpx.Request(
                    req.method, req.url, headers=headers, json=body, extensions=req.extensions
                )
            return await super().handle_async_request(req)

        # Python、Qt 或外部库按固定名称调用的入口统一映射到上方带成员后缀的实现。
        handle_async_request = handle_async_request_jh

    cfg = AppConfig()
    cfg.llm.base_url = params["base"]
    cfg.llm.model = params["model"]
    cfg.llm.dialect = "openai"
    cfg.llm.api_key_value = params["key"]
    cfg.llm.api_key_cleared = not params["key"]
    cfg.llm.reflect_max_tokens = 1536
    cfg.llm.timeout_s = 38
    cfg.context.runs_dir = str(root)
    cfg.context.persistent_desktop_memory = False
    cfg.context.restore_recent_memory = False
    cfg.context.prefill_on_rollover = False
    cfg.context.max_tokens = 32768
    cfg.vad.silero_model_path = str(HOME / "models/silero_vad.onnx")
    cfg.vad.streaming_partial = False
    cfg.asr.mode = "local"
    cfg.asr.local_model_dir = str(HOME / "models/sensevoice")
    cfg.agent.device_target = "windows"
    dry = params.get("mode") != "drive"
    cfg.agent.dry_run = dry
    cfg.agent.allow_slow_bash = False
    cfg.agent.auto_capture_screen = not dry
    cfg.agent.proactive_screen_watch = False
    cfg.agent.early_action_on_partial = False
    cfg.agent.watch_max_edge = 1440
    cfg.agent.jpeg_quality = 68
    cfg.agent.think_frame_interval_ms = 1150
    cfg.agent.max_steps_per_task = 12
    cfg.agent.fast_burst_max_steps = 5
    cfg.agent.reflect_mode = "always"
    gate = Gate(make_platform_executor(target="windows", dry_run=dry), "dry" if dry else "drive")
    from skydive_agent.actions.windows_executor import capture_windows_screen

    if dry:
        data = base64.b64decode(params["fixture"])
        w, h = Image.open(BytesIO(data)).size

    def provide_frame_jh(seq):
        """正常执行读取主屏，失败时停止使用旧画面；只读测试采用传入的固定图片。"""
        if dry:
            return ScreenFrame(jpeg_bytes=data, width=w, height=h, seq=seq)
        error = gate.screen_error
        if not gate.active or error.is_set():
            raise RuntimeError("screen_unavailable")
        try:
            frame = capture_windows_screen(
                max_edge=cfg.agent.watch_max_edge, jpeg_quality=cfg.agent.jpeg_quality, seq=seq
            )
            if not frame.jpeg_bytes or min(frame.width, frame.height) < 2:
                raise ValueError("empty screen")
            return frame
        except Exception:
            error.set()
            raise RuntimeError("screen_unavailable") from None

    http = httpx.AsyncClient(transport=Compat(retries=0), timeout=httpx.Timeout(38, connect=8))
    llm = UnifiedDualModeLLM(cfg.llm, http_client=http)
    from skydive_agent.context.history_store import HistoryStore

    class TransientHistory(HistoryStore):
        """临时历史记录：只在内存保留当前会话上下文，不把截图和操作写成日志。"""

        # 只保留当前会话的上下文，不把桌面截图和操作过程写成持久日志。
        def save_frame_jh(self, frame, *, label="frame"):
            """保留帧序号与内存对象，不将屏幕内容写入临时目录。"""
            self.last_frame_seq = frame.seq
            return frame

        def _append_event_jh(self, *args, **kwargs):
            """禁用持久化事件记录，避免保存用户指令。"""
            pass

        def _append_line_jh(self, *args, **kwargs):
            """禁用文本历史的磁盘写入。"""
            pass

        def read_tail_jh(self, *args, **kwargs):
            """不跨电脑操作会话回读本地记录。"""
            return ""

        # Python、Qt 或外部库按固定名称调用的入口统一映射到上方带成员后缀的实现。
        save_frame = save_frame_jh
        _append_event = _append_event_jh
        _append_line = _append_line_jh
        read_tail = read_tail_jh

    rt = SkyDiveRuntime(
        cfg, llm=llm, executor=gate, frame_provider=provide_frame_jh, history=TransientHistory(root)
    )
    app = create_app(runtime=rt)
    api = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1")
    loop = asyncio.get_running_loop()
    queue = asyncio.Queue()
    running = None
    speech = None
    muted = True
    epoch = 0
    said = ""

    def event_jh(ev):
        """将当前任务的动作、校验与文字回复转换成桌宠消息。"""
        nonlocal said
        if not gate.active:
            return
        if ev.type == "assistant.reply":
            said = str(ev.data.get("text", ""))[:1600]
            notify_jh("say", text=said)
        if ev.type == "action.emit":
            notify_jh("action", verb=ev.data.get("verb", ""))
        if ev.type == "reflection.started":
            notify_jh("verifying")

    rt.on_event(event_jh)

    async def task_jh(text, n):
        """通过原生应用接口提交指令，区分执行完成、验证失败和捕获失败。"""
        nonlocal said
        said = ""
        try:
            reply = await api.post("/v1/input/text", json={"text": text, "wait": True})
            reply.raise_for_status()
            res = reply.json()
            if n != epoch:
                return
            if gate.screen_error.is_set():
                notify_jh("done", status="screen_unavailable", reply="")
                return
            status = res.get("status", "error")
            if gate.fail and status == "completed":
                status = "not_verified"
            if status == "completed" and not said and gate.count == 0:
                status = "not_verified"
            notify_jh(
                "done",
                status=status,
                reply=said,
                steps=res.get("total_steps", 0),
                count=gate.count,
                code=next(
                    (
                        v
                        for v in ("400", "401", "402", "403", "404", "429", "500", "503")
                        if v in str(res.get("error", ""))
                    ),
                    "",
                ),
            )
        except asyncio.CancelledError:
            pass
        except Exception as e:
            if n == epoch:
                notify_jh(
                    "done",
                    status="screen_unavailable" if gate.screen_error.is_set() else "error",
                    reply="",
                    code=type(e).__name__,
                )
        finally:
            if n == epoch:
                gate.reset_jh()

    async def stop_jh(pause=True):
        """取消未完成的语音识别和执行请求，重置语音活动检测。"""
        nonlocal epoch, running, speech, muted
        epoch += 1
        gate.reset_jh()
        if pause:
            muted = True
        rt.vad.reset()
        if speech and speech is not asyncio.current_task():
            speech.cancel()
        speech = None
        if running and not running.done():
            await api.post("/v1/control/stop", json={})
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
        running = None
        rt.set_soft_pause(False)
        notify_jh("stopped", paused=muted)

    gate.stop_jh = stop_jh

    async def start_jh(text, careful, auto=False):
        """以当前指令替换上一轮任务，避免两条指令并发操作同一桌面。"""
        nonlocal running, epoch
        if not text.strip():
            return
        if running and not running.done():
            await stop_jh(False)
        epoch += 1
        gate.reset_jh()
        gate.careful = careful
        gate.auto = auto
        gate.fail = False
        gate.screen_error = threading.Event()
        gate.count = 0
        gate.active = True
        notify_jh("started", text=text[:350])
        running = asyncio.create_task(task_jh(text, epoch))

    async def recognize_jh(pcm, n, one, careful, auto=False):
        """将语音转为文本，优先处理停止口令，丢弃旧任务迟到的结果。"""
        try:
            result = await rt.asr.transcribe(pcm, 16000)
            if n != epoch or (not one and muted):
                return
            phrase = result.text.strip()
            norm = re.sub(r"[\W_]+", "", phrase)
            if not norm or norm in ("嗯", "啊", "哦", "噢"):
                rt.set_soft_pause(False)
                notify_jh("silence")
            elif norm.removeprefix("小栗") in (
                "停",
                "停下",
                "暂停",
                "立即停止",
                "不要操作了",
                "停止",
                "别动",
                "停一下",
                "停止操作",
                "取消",
                "别操作了",
                "等一下",
                "打住",
            ):
                await stop_jh()
            elif one:
                notify_jh("draft", text=phrase)
            else:
                await start_jh(phrase, careful, auto)
        except asyncio.CancelledError:
            pass
        except Exception:
            rt.set_soft_pause(False)
            notify_jh("voice_error")

    def feed_jh(obj):
        """从输入线程安全地投递消息到异步事件循环。"""
        if not loop.is_closed():
            loop.call_soon_threadsafe(queue.put_nowait, obj)

    def input_loop_jh():
        """逐行解析父进程指令，管道断开时通知主循环退出。"""
        try:
            for line in sys.stdin.buffer:
                d = json.loads(line)
                feed_jh(d)
                if d.get("op") == "quit":
                    return
        except Exception:
            pass
        feed_jh({"op": "quit"})

    monitor = GlobalEscMonitor(loop, lambda twice: queue.put_nowait({"op": "stop", "double": twice}))
    try:
        health = (await api.get("/health")).json()
        assert health["device_target"] == "windows" and health["dry_run"] == dry
        await rt.asr.prewarm()
        esc = monitor.start() if not dry else False
        if not dry and not esc:
            raise RuntimeError("esc_unavailable")
        threading.Thread(target=input_loop_jh, daemon=True).start()
        notify_jh("ready", vad=rt.vad.backend_name, esc=esc, dry=dry)
        while True:
            msg = await queue.get()
            op = msg.get("op")
            careful = bool(msg.get("careful", True))
            auto = bool(msg.get("auto", False))
            if op == "quit":
                break
            if op == "stop":
                await stop_jh()
            elif op == "allow":
                pending = gate.pending
                if pending and pending[0] == msg.get("id") and not pending[1].done():
                    pending[1].set_result(True)
            elif op == "text":
                await start_jh(msg["text"][:4000], careful, auto)
            elif op == "live":
                muted = not msg["on"]
                rt.vad.reset()
                if muted:
                    rt.set_soft_pause(False)
            elif op == "voice" or (op == "pcm" and not muted):
                raw = base64.b64decode(msg["pcm"])
                if op == "voice":
                    if speech:
                        speech.cancel()
                    speech = asyncio.create_task(recognize_jh(raw, epoch, True, careful, auto))
                else:
                    for e in rt.vad.feed(raw):
                        if e.kind == "speech_start":
                            if speech and not speech.done():
                                speech.cancel()
                            rt.set_soft_pause(True)
                            notify_jh("hearing")
                        elif e.kind == "speech_end":
                            notify_jh("recognizing")
                            speech = asyncio.create_task(recognize_jh(e.pcm, epoch, False, careful, auto))
    finally:
        monitor.stop()
        await stop_jh()
        await rt.aclose()
        await api.aclose()
        await http.aclose()


def main_jh():
    """区分普通转写和完整电脑操作，运行结束时清理临时会话。"""
    if sys.argv[1:] == ["--transcribe"]:
        # 聊天语音只需要短句转写，跳过屏幕、键鼠、网络和连续监听。
        dependencies_jh()
        from skydive_agent.audio.asr import LocalSenseVoiceASR
        from skydive_agent.config import ASRConfig

        cfg = ASRConfig()
        cfg.local_model_dir = str(HOME / "models" / "sensevoice")
        decoder = LocalSenseVoiceASR(cfg, auto_download=False)
        result = asyncio.run(decoder.transcribe(sys.stdin.buffer.read(), 16000))
        wire.write(result.text.strip().encode("utf-8"))
        wire.flush()
        return
    params = json.loads(sys.stdin.buffer.readline())
    dependencies_jh()
    with tempfile.TemporaryDirectory(prefix="Xiaoli_Mini_") as cache:
        asyncio.run(run_jh(params, cache))
    notify_jh("closed")


if __name__ == "__main__":
    try:
        main_jh()
    except BaseException as exc:
        import traceback

        notify_jh(
            "fatal",
            reason=type(exc).__name__,
            location=[
                (Path(f.filename).name, f.lineno) for f in traceback.extract_tb(exc.__traceback__)[-4:]
            ],
        )
        sys.exit(1)
