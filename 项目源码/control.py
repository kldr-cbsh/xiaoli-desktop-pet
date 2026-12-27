"""电脑操作面板。麦克风与引擎都按需打开，通信仅使用当前进程的子进程管道。"""

import base64
import json
import os
import re
import sys
import time
from pathlib import Path

from PyQt5.QtCore import QEvent, QObject, QProcess, QProcessEnvironment, QRectF, Qt, QTimer
from PyQt5.QtGui import QColor, QPainter, QPainterPath, QPen
from PyQt5.QtWidgets import (
    QApplication,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)


def btn_jh(title, call, style=""):
    """创建操作面板按钮，绑定点击回调和可选的样式名。"""
    q = QPushButton(title)
    q.setCursor(Qt.PointingHandCursor)
    if style:
        q.setObjectName(style)
    q.clicked.connect(call)
    return q


def line_jh(box, *widgets):
    """按顺序排列操作控件，空位用弹性间距分隔。"""
    row = QHBoxLayout()
    row.setSpacing(6)
    for w in widgets:
        if w is None:
            row.addStretch()
        else:
            row.addWidget(w)
    box.addLayout(row)


def label_jh(text, style="hint"):
    """创建可自动换行的纯文本标签，避免将模型输出解释为富文本。"""
    w = QLabel(text)
    w.setWordWrap(True)
    w.setTextFormat(Qt.PlainText)
    w.setObjectName(style)
    return w


def exclude_jh(widget, enabled):
    """请求系统在捕获画面时隐藏操作条，减少界面对任务画面的遮挡。"""
    if sys.platform == "win32":
        import ctypes

        try:
            ctypes.windll.user32.SetWindowDisplayAffinity(
                ctypes.c_void_p(int(widget.winId())), 17 if enabled else 0
            )
        except Exception:
            pass


def paint_card_jh(widget, fill, edge, width, radius):
    """在透明窗口上绘制圆角卡片背景和描边，圆角以外的区域保持透明。"""
    painter = QPainter(widget)
    painter.setRenderHint(QPainter.Antialiasing)
    inset = width / 2
    box = QRectF(widget.rect()).adjusted(inset, inset, -inset, -inset)
    path = QPainterPath()
    path.addRoundedRect(box, radius, radius)
    painter.fillPath(path, QColor(fill))
    if width > 0:
        painter.setPen(QPen(QColor(edge), width))
        painter.drawPath(path)
    painter.end()


class RoundCard(QFrame):
    """圆角悬浮卡片：半透明窗口配合自绘背景，避免四角露出白色方角。"""

    def initialize_jh(self, parent=None, flags=None, fill="#fffbf2", edge="#85725d", width=1, radius=14):
        """初始化圆角卡片窗口，保存背景颜色、描边宽度和圆角半径。"""
        super().__init__(parent, flags if flags is not None else Qt.WindowFlags())
        self.card_style = (fill, edge, width, radius)
        self.setAttribute(Qt.WA_TranslucentBackground)

    def paintEvent_jh(self, event):
        """绘制圆角背景；子控件的文字和样式仍由样式表负责。"""
        paint_card_jh(self, *self.card_style)

    # Python、Qt 或外部库按固定名称调用的入口统一映射到上方带成员后缀的实现。
    __init__ = initialize_jh
    paintEvent = paintEvent_jh


class Computer(QObject):
    """电脑操作面板：管理引擎子进程、语音输入与逐步确认。"""

    def initialize_jh(self, pet, layout, convert):
        """初始化指令面板与悬浮确认条，不启动引擎或录音。"""
        super().__init__(pet)
        self.pet = pet
        self.convert = convert
        self.proc = self.mic = self.source = None
        self.ready = self.running = self.live = self.single = self.closing = self.stopping = False
        self.approval = ""
        self.cache = b""
        self.title = label_jh("电脑操作   /   MiniSkydive", "green")
        self.title.setWordWrap(False)
        self.power = btn_jh("启动引擎", self.switch_jh)
        line_jh(layout, self.title, None, self.power)
        self.banner = label_jh("引擎未启动", "banner")
        layout.addWidget(self.banner)
        self.feed = QPlainTextEdit()
        self.feed.setReadOnly(True)
        self.feed.setMaximumBlockCount(90)
        self.feed.setPlaceholderText(
            "试试「打开计算器」或「屏幕上这段代码哪里错了？」\n\n点「说一句」可以先核对文字，再执行。"
        )
        layout.addWidget(self.feed, 1)
        self.info = label_jh(
            "执行时会读取主屏并把截图发给选定模型。连续语音会直接下达指令，请先关掉敏感内容。Esc 随时停止。"
        )
        layout.addWidget(self.info)
        self.guard = QCheckBox("点击前也要确认")
        self.guard.setToolTip("小栗移动鼠标点击前先询问你；取消后普通点击直接执行，输入文字、快捷键等仍会确认。")
        self.reader = QCheckBox("完成后朗读")
        line_jh(layout, self.guard, None, self.reader)
        self.auto = QCheckBox("全部直接执行，不再确认")
        self.auto.setToolTip(
            "开启后点击、输入文字、快捷键、打开程序或网页等都会直接执行，不再弹出确认条；请先关闭含隐私内容的窗口。"
        )
        auto_on = pet.progress.read_cdy("auto_run", "0") == "1"
        self.auto.setChecked(auto_on)
        self.guard.setChecked(False if auto_on else pet.progress.read_cdy("guard_click", "1") == "1")
        self.guard.toggled.connect(self.toggle_guard_jh)
        self.auto.toggled.connect(self.toggle_auto_jh)
        layout.addWidget(self.auto)
        self.text = QLineEdit()
        self.text.setMaxLength(3000)
        self.text.setPlaceholderText("写下指令，按回车执行")
        self.text.returnPressed.connect(self.send_jh)
        self.run = btn_jh("执行", self.send_jh, "primary")
        line_jh(layout, self.text, self.run)
        self.once = btn_jh("说一句", self.listen_once_jh)
        self.listen = btn_jh("连续语音", self.continuous_jh, "primary")
        self.abort = btn_jh("停止", self.stop_jh, "danger")
        line_jh(layout, self.once, self.listen, self.abort)
        self.bar = RoundCard(
            pet, Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint | Qt.Tool | Qt.WindowDoesNotAcceptFocus
        )
        self.bar.setWindowTitle("小栗 · 操作中")
        self.bar.setAttribute(Qt.WA_ShowWithoutActivating)
        self.bar.setObjectName("panel")
        self.bar.setStyleSheet(pet.panel.styleSheet())
        self.bar.setFixedWidth(323)
        outer = QVBoxLayout(self.bar)
        outer.setContentsMargins(12, 10, 12, 10)
        self.msg = label_jh("", "green")
        self.msg.setMaximumHeight(80)
        outer.addWidget(self.msg)
        self.request = QPlainTextEdit()
        self.request.setReadOnly(True)
        self.request.setFixedHeight(65)
        self.request.hide()
        outer.addWidget(self.request)
        self.allow = btn_jh("允许这一步", self.permit_jh, "primary")
        self.allow.hide()
        self.stopBtn = btn_jh("停止", self.stop_jh, "danger")
        self.back_btn = btn_jh("面板", self.expand_jh)
        line_jh(outer, self.allow, self.back_btn, self.stopBtn, btn_jh("退出", self.close_jh))
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick_jh)
        self.refresh_jh()
        pet.installEventFilter(self)
        pet.panel.installEventFilter(self)
        QApplication.instance().aboutToQuit.connect(self.shutdown_jh)

    def eventFilter_jh(self, o, e):
        """监听桌宠位置变化与收起事件，在退出操作时一并关闭引擎。"""
        if o is self.pet and e.type() == QEvent.Move and self.bar.isVisible():
            self.place_jh()
        if o is self.pet.panel and e.type() == QEvent.Hide and not self.bar.isVisible():
            self.close_jh()
        return False

    def place_jh(self):
        """按当前屏幕可用范围定位操作条，顶端放不下时改放在下方。"""
        self.bar.adjustSize()
        g = self.pet.screen().availableGeometry()
        x = min(
            max(g.left(), self.pet.x() + self.pet.width() - self.bar.width()),
            g.right() - self.bar.width() + 1,
        )
        y = self.pet.y() - self.bar.height() - 5
        if y < g.top():
            y = self.pet.y() + self.pet.height() + 5
        self.bar.move(x, y)

    def compact_jh(self):
        """执行前收起大面板，仅保留进度、确认和停止入口。"""
        self.pet.cat.halt_walk_cdy()
        self.place_jh()
        self.bar.show()
        exclude_jh(self.bar, True)
        exclude_jh(self.pet, True)
        self.pet.panel.hide()

    def expand_jh(self):
        """展开操作记录；有待确认的动作时继续保留确认条。"""
        if self.approval:
            return
        if self.live or self.running:
            self.stop_jh()
        self.bar.hide()
        exclude_jh(self.pet, False)
        self.pet.reveal_cdy()

    def status_jh(self, text, note=False):
        """同步面板和操作条的状态文字，可选追加到本次记录。"""
        self.banner.setText(text[:120])
        self.msg.setText(text[:135])
        if note:
            self.feed.appendPlainText(text)
        if self.bar.isVisible():
            self.place_jh()
        self.refresh_jh()

    def refresh_jh(self):
        """根据就绪、监听、执行和停止等状态切换按钮，避免重复提交。"""
        ready = self.ready and not self.closing and not self.stopping
        free = ready and not self.running
        self.power.setText("关闭中…" if self.closing else "退出引擎" if self.proc else "启动引擎")
        self.power.setEnabled(not self.closing)
        self.once.setText("结束录音" if self.single else "说一句")
        self.listen.setText("关闭连听" if self.live else "连续语音")
        self.once.setEnabled(free and not self.live)
        self.listen.setEnabled(ready and not self.single)
        self.run.setEnabled(free and not (self.live or self.single))
        self.abort.setEnabled(ready)
        self.stopBtn.setEnabled(ready)
        editable = not self.live and not self.single
        self.guard.setEnabled(editable)
        self.auto.setEnabled(editable)
        self.allow.setVisible(bool(self.approval))
        self.request.setVisible(bool(self.approval))
        self.back_btn.setVisible(not self.approval)
        if self.bar.isVisible():
            self.place_jh()
        self.pet.cat.update()

    def switch_jh(self):
        """根据子进程状态选择按需启动或关闭。"""
        if self.proc:
            self.close_jh()
        else:
            self.boot_jh()

    def boot_jh(self):
        """只在需要操作电脑时创建独立引擎，密钥通过子进程标准输入传递。"""
        if self.proc:
            return
        self.pet.voice.cancel_jh()
        self.ready = self.live = self.single = self.running = self.stopping = self.closing = False
        self.approval = ""
        self.chunks = bytearray()
        self.last = self.born = time.monotonic()
        self.timer.start(500)
        self.cache = b""
        self.fail = ""
        self.proc = p = QProcess(self)
        env = QProcessEnvironment()
        for k, v in os.environ.items():
            if k.upper() in (
                "PATH",
                "PATHEXT",
                "SYSTEMROOT",
                "WINDIR",
                "USERPROFILE",
                "TEMP",
                "TMP",
                "LOCALAPPDATA",
                "APPDATA",
                "PROGRAMFILES",
                "PROGRAMFILES(X86)",
                "PROGRAMDATA",
                "SYSTEMDRIVE",
                "HOMEDRIVE",
                "HOMEPATH",
                "COMSPEC",
                "PUBLIC",
                "NUMBER_OF_PROCESSORS",
                "USERNAME",
                "OS",
                "COMMONPROGRAMFILES",
                "PROGRAMW6432",
            ):
                env.insert(k, v)
        env.insert("OMP_NUM_THREADS", "2")
        p.setProcessEnvironment(env)
        p.setStandardErrorFile(QProcess.nullDevice())
        p.readyReadStandardOutput.connect(self.pump_jh)
        p.finished.connect(lambda *a: self.finished_jh(p))
        p.errorOccurred.connect(lambda err: self.failure_jh(p, err))
        here = Path(__file__).resolve().parent
        self.status_jh("正在唤醒本地语音引擎…")
        p.start(
            str(Path(sys.executable).with_name("python.exe")),
            ["-I", "-u", "-B", "-X", "utf8", str(here / "mini_worker.py")],
        )
        self.tx_jh("init", **self.settings_jh())

    def settings_jh(self):
        """为本次操作取出当前接口和视觉模型配置。"""
        return dict(base=self.pet.api_base, model=self.pet.vision_model, key=self.pet.key, mode="drive")

    def tx_jh(self, op, **kw):
        """将操作和参数写为一行 JSON，只发往已经启动的子进程。"""
        if self.proc and self.proc.state() != QProcess.NotRunning:
            self.proc.write((json.dumps(dict(op=op, **kw), ensure_ascii=False) + "\n").encode())

    def pump_jh(self):
        """保留管道中尚未收到换行符的数据，拼成完整消息后再分派。"""
        p = self.sender()
        if p is not self.proc:
            return
        self.cache += bytes(p.readAllStandardOutput())
        while b"\n" in self.cache:
            line, self.cache = self.cache.split(b"\n", 1)
            try:
                event = json.loads(line)
            except ValueError:
                continue
            self.handle_jh(event)

    def failure_jh(self, p, err):
        """将启动失败转化为面板提示，恢复可再次启动的状态。"""
        if self.proc is p and err == QProcess.FailedToStart:
            self.fail = "无法启动电脑操作，请检查 Python 运行环境。"
            self.finished_jh(p)

    def finished_jh(self, p):
        """子进程退出后释放音频输入、悬浮条和引用，停止轮询。"""
        if self.proc is not p:
            return
        self.timer.stop()
        self.pet.cool.start(24000)
        self.release_jh()
        self.proc = None
        self.bar.hide()
        exclude_jh(self.pet, False)
        self.fail = self.fail or (
            "引擎已退出，麦克风已关闭" if self.closing else "引擎意外退出，请重新启动"
        )
        self.ready = self.running = self.closing = self.stopping = False
        self.approval = ""
        self.status_jh(self.fail)
        p.deleteLater()

    def handle_jh(self, d):
        """处理语音、模型、确认和完成事件，已停止的任务不能继续改变操作状态。"""
        ev = d["event"]
        if self.closing:
            return
        if self.stopping and ev not in ("stopped", "fatal"):
            return
        self.last = time.monotonic()
        if ev == "ready":
            self.ready = True
            self.status_jh(
                "准备好了   ·   未开启麦克风"
                if self.pet.can_ask_jh()
                else "语音已就绪，请先在设置中填写模型密钥"
            )
        elif ev == "fatal":
            self.fail = "加载失败，请检查 MiniSkydive 目录和依赖。" + d.get("reason", "")
            exclude_jh(self.pet, False)
            self.status_jh(self.fail, True)
        elif ev == "started":
            self.running = True
            self.approval = ""
            self.feed.appendPlainText("你   " + d.get("text", ""))
            self.status_jh("正在看屏幕…")
        elif ev == "action":
            verb = d.get("verb")
            if verb not in ("done", "noop", "say"):
                self.status_jh(
                    "正在操作   ·   "
                    + {
                        "open_app": "启动程序",
                        "open_url": "打开网页",
                        "click": "点击",
                        "type": "输入文字",
                        "press": "按键",
                        "scroll": "滚动",
                        "wait": "等待窗口",
                        "hotkey": "快捷键",
                        "move": "移动鼠标",
                    }.get(verb, "检查画面")
                )
        elif ev == "confirm":
            self.approval = d["id"]
            name = {
                "hotkey": "使用快捷键",
                "press": "按下按键",
                "open_url": "打开网页",
                "type": "输入文字",
                "open_app": "打开应用或文件",
                "click": "单击",
                "right_click": "右键点击",
                "double_click": "双击",
                "drag": "拖动",
            }.get(d.get("verb"), "继续操作")
            self.request.setPlainText(d["action"])
            self.compact_jh()
            self.status_jh("允许" + name + "？  40 秒后自动取消")
            self.feed.appendPlainText("等待确认   " + name)
        elif ev == "verifying":
            self.status_jh("正在核对结果…")
        elif ev == "hearing":
            self.status_jh("正在听…")
        elif ev == "recognizing":
            self.status_jh("正在识别语音…")
        elif ev == "draft":
            self.text.setText(d["text"])
            self.status_jh("已转成文字，核对后点执行。")
        elif ev in ("silence", "voice_error"):
            self.status_jh("没听清，请再说一次。")
        elif ev == "say":
            self.status_jh("小栗   " + d["text"])
        elif ev == "done":
            self.running = False
            self.approval = ""
            status = d["status"]
            error = {
                "401": "密钥无效，请重新设置。",
                "402": "模型账户余额不足。",
                "429": "请求过多，请稍后重试。",
                "400": "模型或图片格式不兼容。",
                "404": "请检查接口地址和模型。",
            }.get(d.get("code"), "操作失败，请检查网络、模型或屏幕状态。")
            report = {
                "completed": "已完成",
                "screen_unavailable": "无法读取主屏，已停止。请确认屏幕已解锁，再重新执行。",
                "not_verified": "没有确认成功",
                "paused": "需要你接手",
                "max_steps": "达到步骤上限，已停下",
                "error": error,
                "stopped": "已停止",
            }.get(status, "没有确认成功")
            answer = d.get("reply", "")
            if answer and status in ("completed", "paused"):
                report += "  ·  " + answer
            self.status_jh(report + ("   /   继续听" if self.live else ""), True)
            if not self.live:
                # 单次任务结束后恢复正常显示，否则桌宠会在录屏/截图中消失到引擎空闲退出。
                exclude_jh(self.pet, False)
            self.pet.cat.act_cdy("yay" if status == "completed" else "wave", 1.4)
            if status == "screen_unavailable" and self.live:
                self.tx_jh("live", on=False)
                self.release_jh()
                self.status_jh(report)
            if self.reader.isChecked() and not self.live:
                self.pet.voice.speak_jh(report)
        elif ev in ("stopped", "reject"):
            exclude_jh(self.pet, False)
            if d.get("paused", True):
                self.release_jh()
            self.approval = ""
            self.running = self.stopping = False
            self.status_jh("已停止，麦克风已关" if not self.live else "等待下一句…", True)

    def permit_jh(self):
        """只批准当前等待的动作编号，下一步仍需独立判断。"""
        if self.approval:
            self.last = time.monotonic()
            self.tx_jh("allow", id=self.approval)
            self.approval = ""
            self.msg.setToolTip("")
            self.status_jh("正在执行…")

    def toggle_guard_jh(self, on):
        """保存“点击前也要确认”；勾选它时自动取消“全部直接执行”。"""
        self.pet.progress.put_cdy("guard_click", str(int(on)))
        if on and self.auto.isChecked():
            self.auto.blockSignals(True)
            self.auto.setChecked(False)
            self.auto.blockSignals(False)
            self.pet.progress.put_cdy("auto_run", "0")
        self.refresh_jh()

    def toggle_auto_jh(self, on):
        """保存“全部直接执行”；勾选它时自动取消“点击前确认”。"""
        self.pet.progress.put_cdy("auto_run", str(int(on)))
        if on and self.guard.isChecked():
            self.guard.blockSignals(True)
            self.guard.setChecked(False)
            self.guard.blockSignals(False)
            self.pet.progress.put_cdy("guard_click", "0")
        self.refresh_jh()

    def send_jh(self):
        """检查引擎、密钥与输入状态后提交一条文本指令。"""
        text = self.text.text().strip()
        if not self.ready or self.running or self.live or self.single or self.closing or self.stopping:
            return
        if not self.pet.can_ask_jh():
            self.status_jh("请先在设置里填写 API 密钥。")
            return
        if not text:
            self.status_jh("先说一句或输入指令。")
            return
        self.pet.voice.cancel_jh()
        self.running = True
        self.compact_jh()
        self.status_jh("开始执行…")
        self.tx_jh("text", text=text, careful=self.guard.isChecked(), auto=self.auto.isChecked())

    def record_jh(self, continuous):
        """申请默认录音设备，按单句或连续模式向转写模块提供 PCM 音频。"""
        if not self.ready or self.mic:
            return
        self.pet.voice.cancel_jh()
        try:
            from PyQt5.QtMultimedia import QAudioDeviceInfo, QAudioFormat, QAudioInput

            device = QAudioDeviceInfo.defaultInputDevice()
            if device.isNull() or re.search(
                "loopback|stereo mix|立体声混音|what u hear", device.deviceName(), re.I
            ):
                raise ValueError()
            f = QAudioFormat()
            f.setCodec("audio/pcm")
            f.setSampleRate(16000)
            f.setChannelCount(1)
            f.setSampleSize(16)
            f.setSampleType(QAudioFormat.SignedInt)
            f.setByteOrder(QAudioFormat.LittleEndian)
            if not device.isFormatSupported(f):
                f = device.nearestFormat(f)
            if not f.isValid() or f.codec() != "audio/pcm":
                raise ValueError()
            self.fmt = f
            self.mic = QAudioInput(device, f, self)
            self.source = self.mic.start()
            if self.mic.error() or not self.source:
                raise OSError()
            self.chunks.clear()
            self.voice_start = self.last = time.monotonic()
            self.single = not continuous
            self.live = continuous
            self.source.readyRead.connect(self.read_jh)
            if continuous:
                self.tx_jh("live", on=True)
                self.compact_jh()
            self.status_jh("连续语音已开   ·   Esc 停止" if continuous else "请说话，结束后先核对文字…")
        except Exception:
            self.release_jh()
            self.status_jh("没能打开麦克风，请检查设备或使用文字指令。")

    def read_jh(self):
        """转换录音格式；单句先缓存，连续监听则限制管道积压。"""
        if not self.source:
            return
        try:
            raw = bytes(self.source.readAll())
            if not raw:
                return
            pcm = self.convert(raw, self.fmt)
            if self.live:
                if self.proc and self.proc.bytesToWrite() < 320000:
                    self.tx_jh(
                        "pcm",
                        pcm=base64.b64encode(pcm).decode(),
                        careful=self.guard.isChecked(),
                        auto=self.auto.isChecked(),
                    )
                else:
                    self.stop_jh()
            elif self.single:
                self.chunks.extend(pcm)
        except Exception:
            self.stop_jh()
            self.feed.appendPlainText("录音中断，请检查麦克风设备。")

    def release_jh(self):
        """停止麦克风并解除音频设备引用，防止收起后继续录音。"""
        self.live = self.single = False
        m = self.mic
        self.mic = self.source = None
        if m:
            m.stop()
            m.deleteLater()

    def listen_once_jh(self):
        """第一次点击开始录音，第二次点击仅转写成可编辑的指令。"""
        if not self.single:
            self.record_jh(False)
            return
        self.read_jh()
        self.release_jh()
        if len(self.chunks) < 8000:
            self.status_jh("录音太短，重试一下。")
            return
        self.tx_jh("voice", pcm=base64.b64encode(self.chunks).decode())
        self.chunks.clear()
        self.status_jh("识别中…")

    def continuous_jh(self):
        """切换连续语音；开始前确认模型配置可用。"""
        if self.live:
            self.stop_jh()
            return
        if not self.pet.can_ask_jh():
            self.status_jh("请先在设置中填写模型密钥。")
            return
        self.record_jh(True)

    def stop_jh(self):
        """先停止采音，再向引擎发送中断请求并等待回执。"""
        if not self.proc or self.closing:
            return
        self.pet.voice.cancel_jh()
        self.release_jh()
        self.approval = ""
        self.stopping = True
        self.stoptime = time.monotonic()
        self.tx_jh("stop")
        self.status_jh("正在停止…")

    def close_jh(self):
        """停止本次引擎会话，保留桌宠主进程。"""
        if not self.proc or self.closing:
            return
        self.pet.voice.cancel_jh()
        self.closing = True
        self.release_jh()
        self.bar.hide()
        self.approval = ""
        self.tx_jh("quit")
        self.stoptime = time.monotonic()
        self.status_jh("正在关闭引擎…")

    def tick_jh(self):
        """检查录音、等待确认和闲置超时，超时后按状态停止任务或退出进程。"""
        now = time.monotonic()
        if self.closing or self.stopping:
            if now - self.stoptime > 3.5 and self.proc:
                self.closing = True
                self.proc.kill()
            return
        if not self.ready and now - self.born > 35:
            self.close_jh()
        elif self.mic and self.mic.error():
            self.stop_jh()
        elif self.single and now - self.voice_start >= 20:
            self.listen_once_jh()
        elif self.running and now - self.last > (43 if self.approval else 75):
            self.stop_jh()
        elif (
            self.ready
            and not self.running
            and not self.single
            and now - self.last > self.pet.sleep_secs.value()
        ):
            self.close_jh()

    def shutdown_jh(self):
        """退出应用前限时等待子进程结束，必要时只终止本次操作引擎。"""
        self.close_jh()
        if self.proc and not self.proc.waitForFinished(3500) and self.proc:
            self.proc.kill()
            self.proc.waitForFinished(1000)

    # Python、Qt 或外部库按固定名称调用的入口统一映射到上方带成员后缀的实现。
    __init__ = initialize_jh
    eventFilter = eventFilter_jh
