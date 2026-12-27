"""小栗的模型设置、流式聊天、低频系统采样和本地日程。"""

import os
import random
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path

import services as sv
from control import Computer, RoundCard, btn_jh, label_jh, line_jh
from PyQt5.QtCore import QObject, Qt, QTime, QTimer, pyqtSignal
from PyQt5.QtGui import QTextCursor
from PyQt5.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QFrame,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QScrollArea,
    QSpinBox,
    QSystemTrayIcon,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)


class Events(QObject):
    """后台线程向界面线程回传资源、天气与流式对话结果的信号集合。"""

    resource = pyqtSignal(object)
    weather = pyqtSignal(object)
    chat = pyqtSignal(int, str, str)


def field_jh(value, placeholder="", size=180):
    """创建具有占位提示和输入长度限制的单行文本框。"""
    t = QLineEdit(value)
    t.setPlaceholderText(placeholder)
    t.setMaxLength(size)
    return t


def check_jh(p, name, text, default=False):
    """恢复复选框上次的状态，并将后续变化保存到当前用户的偏好表。"""
    w = QCheckBox(text)
    w.setChecked(p.read_cdy(name, "1" if default else "0") == "1")
    w.toggled.connect(lambda v: p.put_cdy(name, str(int(v))))
    return w


def number_jh(p, name, initial, a, b, suffix=""):
    """创建限定范围的数值设置框，恢复并同步用户配置。"""
    t = QSpinBox()
    t.setRange(a, b)
    t.setValue(int(p.read_cdy(name, str(initial))))
    t.setSuffix(suffix)
    t.valueChanged.connect(lambda value: p.put_cdy(name, str(value)))
    return t


def section_jh(box):
    """为较长的设置页面提供滚动区，便于小屏幕访问。"""
    scroll = QScrollArea()
    scroll.setFrameShape(QFrame.NoFrame)
    scroll.setWidgetResizable(True)
    scroll.setStyleSheet("QScrollArea, QScrollArea>QWidget>QWidget {background:transparent;}")
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    page = QWidget()
    layout = QVBoxLayout(page)
    layout.setContentsMargins(1, 1, 7, 2)
    layout.setSpacing(8)
    scroll.setWidget(page)
    box.addWidget(scroll, 1)
    return layout


class Extras:
    """扩展功能：模型设置、流式对话、系统监控、生活提醒与本地存档。"""

    def begin_extras_jh(self):
        """建立聊天与重复提醒数据表，恢复个人设置，按服务地址隔离密钥。"""
        db = self.progress.db
        db.execute(
            "CREATE TABLE IF NOT EXISTS chat_archive(id INTEGER PRIMARY KEY,question TEXT,answer TEXT,provider TEXT)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS repeat_plans(id INTEGER PRIMARY KEY, days TEXT, clock TEXT, caption TEXT)"
        )
        db.execute(
            "CREATE TRIGGER IF NOT EXISTS forget_repeat AFTER DELETE ON reminders BEGIN DELETE FROM repeat_plans WHERE id=OLD.id; END;"
        )
        self.events = Events(self)
        self.events.resource.connect(self.resource_ready_jh)
        self.events.weather.connect(self.weather_ready_jh)
        self.events.chat.connect(self.chat_event_jh)
        self.serial = 0
        self.job = None
        self.cached_weather = {}
        self.weather_loading = self.sampling = False
        self.api_base = self.progress.read_cdy("provider", sv.OFFICIAL)
        self.model = self.progress.read_cdy("model_name", sv.DEFAULT)
        self.vision_model = self.progress.read_cdy("screen_model", self.model)
        transient = os.environ.pop("DEEPSEEK_API_KEY", "").strip()
        self.key = transient if self.api_base == sv.OFFICIAL else ""
        self.key_saved = False
        self.key_warning = ""
        blob = self.progress.read_cdy("windows_protected_key", b"")
        if blob:
            try:
                remembered = sv.read_key_jh(blob, self.api_base)
                self.key = remembered or self.key
                self.key_saved = bool(remembered)
            except Exception:
                self.key_warning = "本机保存的密钥无法读取，请重新填写或清除密钥。"
        self.sampler = sv.Sampler()
        self.last_ping = {k: time.monotonic() for k in ("water", "hello", "break", "eyes")}
        self.chat_retry = ""
        self.archived = False
        self.blink_pin = 0
        self.accessory = None

    def finish_extras_jh(self, convert):
        """组装电脑操作、监控与生活面板，连接短时交互和低频定时器。"""
        self.read_archive_jh()
        self.computer = Computer(self, self.page_cdy(), convert)
        self.build_monitor_jh()
        self.build_routine_jh()
        self.load_appearance_cdy()
        self.daily = QTimer(self)
        self.daily.timeout.connect(self.habits_jh)
        self.daily.start(30000)
        self.resource_timer = QTimer(self)
        self.resource_timer.timeout.connect(self.read_resource_jh)
        self.resource_timer.start(5000)
        self.notice = RoundCard(
            self, Qt.Tool | Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint | Qt.WindowDoesNotAcceptFocus
        )
        self.notice.setAttribute(Qt.WA_ShowWithoutActivating)
        self.notice.setObjectName("panel")
        self.notice.setStyleSheet(self.panel.styleSheet())
        self.notice.setFixedWidth(272)
        box = QVBoxLayout(self.notice)
        self.tip_text = label_jh("", "green")
        box.addWidget(self.tip_text)
        line_jh(box, btn_jh("稍后提醒", self.delay_hint_jh), btn_jh("知道了", self.notice.hide, "primary"))
        self.ttl = QTimer(self)
        self.ttl.setSingleShot(True)
        self.ttl.timeout.connect(self.notice.hide)
        self.tray = None
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = QSystemTrayIcon(QApplication.windowIcon(), self)
            self.tray.setToolTip("小栗  ·  双击召唤")
            m = QMenu(self)
            m.addAction("召唤小栗", self.summon_cdy)
            m.addAction("电脑操作", lambda: self.open_tab_jh(8))
            m.addAction("停止操作并退出引擎", self.computer.close_jh)
            m.addAction("退出小栗", QApplication.quit)
            self.tray.setContextMenu(m)
            self.tray.activated.connect(
                lambda r: self.summon_cdy()
                if r in (QSystemTrayIcon.DoubleClick, QSystemTrayIcon.Trigger)
                else None
            )
            self.tray.show()
            QApplication.instance().aboutToQuit.connect(self.tray.hide)
        QApplication.instance().aboutToQuit.connect(self.stop_chat_jh)

    def summon_cdy(self):
        """在主屏可用区域的右下角重新显示桌宠，并停止当前位置的散步。"""
        self.hidden_for_game = False
        if not self.cat.paused and not self.cat.animation.isActive():
            self.cat.animation.start()
        self.cat.halt_walk_cdy()
        g = QApplication.primaryScreen().availableGeometry()
        self.move(g.right() - self.width() - 32, g.bottom() - self.height() - 24)
        self.show()
        self.remember_position_cdy()
        self.place_cdy()
        self.cat.act_cdy("wave", 1.6)

    def open_tab_jh(self, n):
        """处理快捷入口；正在等待操作确认时不遮挡确认条。"""
        if self.busy or (self.computer.approval and n != 8):
            return
        if self.computer.approval:
            return
        self.tab_cdy(n)
        self.computer.bar.hide()
        self.reveal_cdy()

    def can_ask_jh(self):
        """只有已配置密钥或使用本机服务时才尝试对话。"""
        return bool(self.key) or sv.local_url_jh(self.api_base)

    def build_settings_jh(self):
        """将模型、引擎空闲时间和外观设置放入同一滚动页。"""
        layout = self.page_cdy()
        box = section_jh(layout)
        p = self.progress
        box.addWidget(label_jh("模型接口   /   兼容 OpenAI 对话格式", "green"))
        self.url_edit = field_jh(self.api_base, "https://api.deepseek.com", 220)
        self.chat_edit = field_jh(self.model, "聊天模型", 100)
        self.vision_edit = field_jh(self.vision_model, "看图与电脑操作模型", 100)
        self.key_field = field_jh("", "换地址需重填，不显示已有密钥", 320)
        self.key_field.setEchoMode(QLineEdit.Password)
        for title, w in [
            ("地址", self.url_edit),
            ("对话", self.chat_edit),
            ("视觉", self.vision_edit),
            ("密钥", self.key_field),
        ]:
            line_jh(box, label_jh(title), w)
        self.remember_key = QCheckBox("在这台电脑记住密钥（当前 Windows 账户加密）")
        self.remember_key.setEnabled(not p.temporary)
        self.remember_key.setChecked(self.key_saved)
        box.addWidget(self.remember_key)
        line_jh(
            box,
            btn_jh("保存设置", self.use_key_jh, "primary"),
            btn_jh("清除密钥", self.forget_jh),
            btn_jh("恢复默认", self.reset_fields_jh),
        )
        self.key_info = label_jh("")
        box.addWidget(self.key_info)
        box.addWidget(
            label_jh(
                "普通对话附最近 6 轮文字，截图仅随当次提问发送。电脑操作使用独立会话，运行时会读取主屏。"
            )
        )
        line_jh(box, label_jh("空闲退出操作引擎", "green"), None, self.spin_sleep_jh(p))
        box.addWidget(label_jh("桌面偏好", "green"))
        self.stroll = QCheckBox("自动散步")
        self.stroll.setChecked(self.cat.wander)
        self.stroll.toggled.connect(self.cat.switch_walk_cdy)
        self.nudge = QCheckBox("快速略过时让路")
        self.nudge.setChecked(self.cat.nudge)
        self.nudge.toggled.connect(self.change_nudge_cdy)
        self.save_energy = check_jh(p, "save_energy", "省电动画", True)
        line_jh(box, self.stroll, self.nudge, self.save_energy)
        self.scale_box = number_jh(p, "scale", 100, 65, 210, " %")
        self.scale_box.setSingleStep(5)
        self.opacity_box = number_jh(p, "alpha", 100, 35, 100, " %")
        self.opacity_box.setSingleStep(5)
        line_jh(box, label_jh("大小"), self.scale_box, None, label_jh("不透明度"), self.opacity_box)
        self.scale_box.valueChanged.connect(self.load_appearance_cdy)
        self.opacity_box.valueChanged.connect(self.load_appearance_cdy)
        box.addWidget(label_jh("长按摸头，拖动换位置。右键可逗一逗。托盘图标可召唤小栗。"))
        self.setup_personal_cdy(box)
        line_jh(layout, btn_jh("贴边", self.dock_cdy), btn_jh("退出小栗", QApplication.quit))

    def spin_sleep_jh(self, p):
        """将引擎闲置退出时间限制在 30 到 900 秒。"""
        self.sleep_secs = number_jh(p, "engine_sleep", 90, 30, 900, " 秒")
        self.sleep_secs.setSingleStep(30)
        return self.sleep_secs

    def reset_fields_jh(self):
        """将编辑框恢复到默认配置，保存以后才切换服务。"""
        self.key_field.clear()
        self.url_edit.setText(sv.OFFICIAL)
        self.chat_edit.setText(sv.DEFAULT)
        self.vision_edit.setText(sv.DEFAULT)
        self.key_info.setText("点保存设置生效。")

    def load_appearance_cdy(self, *_):
        """结合屏幕缩放比例设置桌宠尺寸、透明度与可见位置。"""
        dpi = self.cat.devicePixelRatioF()
        factor = max(1, int(dpi + 0.5)) / (3 * dpi) * self.scale_box.value() / 100
        self.cat.setFixedSize(round(206 * factor), round(176 * factor))
        self.setFixedSize(self.cat.size())
        self.setWindowOpacity(self.opacity_box.value() / 100)
        if self.isVisible():
            area = self.screen().availableGeometry()
            self.move(
                max(area.left(), min(self.x(), area.right() + 1 - self.width())),
                max(area.top(), min(self.y(), area.bottom() + 1 - self.height())),
            )
            self.place_cdy()

    def use_key_jh(self):
        """检查协议、模型和密钥格式。地址变化时不沿用旧服务的认证内容。"""
        try:
            base = sv.endpoint_jh(self.url_edit.text())
            model = self.chat_edit.text().strip()
            vis = self.vision_edit.text().strip() or model
            if not model or re.search(r"\s", model + vis):
                raise ValueError("请填写有效模型名称。")
            key = self.key_field.text().strip()
            if key and (not key.isascii() or any(ord(c) < 33 or ord(c) > 126 for c in key)):
                raise ValueError("请检查密钥是否包含空格或非英文符号。")
            if base != self.api_base and not key and not sv.local_url_jh(base):
                raise ValueError("地址已变化，请填写新地址对应的密钥。不会自动发送之前的密钥。")
        except ValueError as e:
            self.key_info.setText(str(e))
            return
        next_key = key if key or base != self.api_base else self.key
        remember = self.remember_key.isChecked() and bool(next_key)
        try:
            if remember:
                self.progress.put_cdy("windows_protected_key", sv.protect_key_jh(next_key, base))
            else:
                self.progress.db.execute("DELETE FROM prefs WHERE name='windows_protected_key'")
        except Exception:
            self.key_info.setText("无法更新本机密钥，原有配置未更改。")
            return
        self.key_saved = remember
        self.key_warning = ""
        self.remember_key.setChecked(remember)
        self.computer.close_jh()
        if base != self.api_base or key:
            self.log.clear()
            self.chat_retry = ""
            self.history.clear()
            self.key = key
        self.key_field.clear()
        self.api_base, self.model, self.vision_model = base, model, vis
        for k, v in [("provider", base), ("model_name", model), ("screen_model", vis)]:
            self.progress.put_cdy(k, v)
        self.url_edit.setText(base)
        self.vision_edit.setText(vis)
        self.refresh_cdy()
        self.key_info.setText("已保存。" + self.key_status_jh())

    def key_status_jh(self):
        """仅反馈密钥是否配置和保存，不显示密钥内容。"""
        if self.key_warning:
            return self.key_warning
        if self.key_saved:
            return "密钥已使用本机 Windows 账户加密保存。"
        if self.key:
            return "密钥仅本次运行使用。"
        return "未配置密钥，仍可使用本地功能。"

    def forget_jh(self):
        """关闭使用旧密钥的引擎，清理本机保存项和当前凭据。"""
        self.computer.close_jh()
        try:
            self.progress.db.execute("DELETE FROM prefs WHERE name='windows_protected_key'")
        except Exception:
            self.key_info.setText("无法删除本机密钥，请检查存储权限。")
            return
        self.key_saved = False
        self.key_warning = ""
        self.remember_key.setChecked(False)
        self.key = ""
        self.history.clear()
        self.key_field.clear()
        self.refresh_cdy()

    def ask_style_jh(self, prompt):
        """将当前输入或上一条回答作为翻译、总结等快捷操作的材料。"""
        text = self.input.toPlainText().strip()
        if not text and not self.images and self.last_speech:
            text = self.last_speech[:6000]
        self.input.setPlainText(prompt + "\n" + text)
        if text or self.images:
            self.send_jh()
        else:
            self.input.setFocus()
            self.input.moveCursor(QTextCursor.End)

    def retry_jh(self):
        """复用上一次可以重试的提问，避免覆盖正在生成的回复。"""
        if self.chat_retry:
            self.input.setPlainText(self.chat_retry)
            self.send_jh()
        else:
            self.note_jh("先发一个问题吧。")

    def chat_start_jh(self, body):
        """为本轮流式请求分配序号，迟到的旧消息不能覆盖新回复。"""
        self.serial += 1
        body["messages"][0]["content"] += " 语气偏好：" + self.tone.currentText()
        if self.nick.text().strip():
            body["messages"][0]["content"] += " 用户称呼：" + self.nick.text().strip() + "。"
        n = self.serial
        self.voice.cancel_jh()
        self.job = call = sv.ChatCall()
        self.busy = True
        self.stop_btn.show()
        self.badge.setText("正在回答…")
        self.note_jh("我   " + self.pending + "\n\n小栗   ")
        self.chat_retry = self.pending
        self.solved.hide()
        self.input.clear()
        self.input.setReadOnly(True)
        for q in self.chat_locks_jh():
            q.setDisabled(True)
        key = self.key
        model = self.vision_model if self.images else self.model
        url = self.api_base

        def work_jh():
            """接收流式片段并传给界面线程，在完成或断开时反馈状态。"""
            try:
                result = call.ask_jh(key, body, url, model, lambda s: self.events.chat.emit(n, "delta", s))
                self.events.chat.emit(n, "done", result)
            except Exception as exc:
                if not call.cancelled:
                    self.events.chat.emit(
                        n,
                        "error",
                        str(exc) if isinstance(exc, RuntimeError) else "连接中断，请检查地址和网络。",
                    )

        threading.Thread(target=work_jh, daemon=True).start()

    def chat_locks_jh(self):
        """对话期间控制输入和切页，保留中断生成的入口。"""
        return [
            *self.tabs.buttons(),
            self.send_btn,
            self.capture_btn,
            self.local_btn,
            self.clear_btn,
            self.listen_btn,
            self.read_btn,
            self.quick,
            self.translate,
            self.summary,
            self.retry_btn,
            self.remove,
            self.more_btn,
        ]

    def chat_event_jh(self, n, kind, text):
        """在界面线程增量显示回复，成功后才写入会话上下文。"""
        if n != self.serial or not self.job:
            return
        if kind == "delta":
            self.log.moveCursor(QTextCursor.End)
            self.log.insertPlainText(text)
            self.log.ensureCursorVisible()
            return
        if kind == "done":
            if not self.shared:
                self.save_exchange_jh(self.pending, text)
                self.history.extend(
                    [
                        dict(role="user", content=self.pending[:8000]),
                        dict(role="assistant", content=text[:3000]),
                    ]
                )
                self.history = self.history[-12:]
            self.offer_fix_jh(self.pending.encode() + b"".join(self.images))
            self.images.clear()
            self.preview_images_jh()
            self.mood = "happy"
        else:
            self.note_jh(text)
            self.input.setPlainText(self.pending)
        self.chat_end_jh()
        if kind == "done":
            self.talk_back_jh(text)

    def chat_end_jh(self):
        """清理本轮请求状态并恢复界面。"""
        self.busy = False
        self.job = None
        self.stop_btn.hide()
        self.input.setReadOnly(False)
        for q in self.chat_locks_jh():
            q.setDisabled(False)
        self.refresh_cdy()

    def stop_chat_jh(self):
        """取消当前网络请求并使旧序号失效，保留用户原问题以便重试。"""
        if self.job:
            self.serial += 1
            self.job.cancel_jh()
            self.input.setPlainText(self.pending)
            self.note_jh("已停止生成。")
            self.chat_end_jh()

    def pocket_closed_jh(self):
        """收起界面时释放截图缓存和闲置音频设备，保留正在进行的操作提示条。"""
        self.stop_chat_jh()
        if (
            self.images
            and not self.overlays
            and not getattr(self, "keeping_picture", False)
            and not self.busy
        ):
            self.images.clear()
            self.preview_images_jh()
        if not self.computer.bar.isVisible():
            self.voice.cancel_jh()
        from PyQt5.QtGui import QPixmapCache

        QPixmapCache.clear()
        if hasattr(self, "large") and self.large is not None:
            try:
                self.large.clear()
                self.large.deleteLater()
            except RuntimeError:
                pass
            self.large = None
        QTimer.singleShot(1200, self.relax_jh)

    def relax_jh(self):
        """面板持续收起后释放隐藏窗口的系统资源，保留可复用的界面对象。"""
        if self.panel.isVisible() or self.overlays or self.busy or self.computer.bar.isVisible():
            return
        self.panel.destroy()
        self.cool.start(23000)
        self.panel.setAttribute(Qt.WA_ShowWithoutActivating, False)

    def build_monitor_jh(self):
        """设置资源概览、进程排行和用户主动触发的清理入口。"""
        box = self.page_cdy()
        self.warn = check_jh(self.progress, "res_warn", "资源告警", True)
        self.rtime = label_jh("本机概览", "green")
        line_jh(box, self.rtime, None, self.warn)
        self.gauges = []
        for title in ("处理器", "内存"):
            name = label_jh(title, "metric")
            bar = QProgressBar()
            bar.setTextVisible(False)
            bar.setFixedHeight(7)
            self.gauges.append((name, bar))
            box.addWidget(name)
            box.addWidget(bar)
        self.net = label_jh("等待第二次网络采样…", "green")
        self.own = label_jh("小栗正在读取资源用量", "banner")
        box.addWidget(self.net)
        box.addWidget(self.own)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        box.addWidget(self.details, 1)
        self.advice = label_jh("资源持续紧张时提醒你，不自动关闭程序。")
        box.addWidget(self.advice)
        line_jh(
            box,
            btn_jh("刷新", lambda: self.read_resource_jh(True)),
            btn_jh("清理临时文件", self.pick_temp_jh),
            btn_jh("优化建议", self.optimise_jh, "primary"),
        )
        self.stats = None

    def read_resource_jh(self, force=False):
        """面板可见时每两秒更新，后台降低采样频率。上次任务未结束时跳过本轮。"""
        shown = self.panel.isVisible() and self.book.currentIndex() == 9
        interval = 2000 if shown else 7000
        if self.resource_timer.interval() != interval:
            self.resource_timer.setInterval(interval)
        if self.sampling or (not shown and not self.warn.isChecked()):
            return
        self.sampling = True

        def worker_jh():
            """在后台采样，将结果发回界面线程。"""
            try:
                data = self.sampler.sample_jh(shown, force)
            except Exception:
                data = None
            try:
                self.events.resource.emit(data)
            except RuntimeError:
                pass

        threading.Thread(target=worker_jh, daemon=True).start()

    def resource_ready_jh(self, d):
        """显示处理器、内存、磁盘、进程与网速，对持续异常给出提醒。"""
        self.sampling = False
        if not d:
            self.rtime.setText("暂时无法读取系统数据")
            return
        self.stats = d
        if d["warning"] and self.warn.isChecked():
            self.hint_jh(d["warning"])
        if self.book.currentIndex() != 9 or not self.panel.isVisible():
            return
        self.rtime.setText("本机概览   /   " + time.strftime("%H:%M:%S"))

        def percent_jh(v):
            """尚无第二次采样时显示采样提示，否则显示一位小数。"""
            return "采样中" if v is None else f"{v:.1f}%"

        for (n, g), k, prefix in zip(self.gauges, ("cpu", "ram"), ("CPU   ", "内存   ")):
            n.setText(
                prefix + percent_jh(d[k]) + (f"    ·    可用 {d['available']:.1f} GB" if k == "ram" else "")
            )
            g.setValue(round(d[k] or 0))
            g.setProperty("danger", bool((d[k] or 0) >= 90))
            g.style().unpolish(g)
            g.style().polish(g)
        if d["up"]:
            self.net.setText("↑  上传  " + d["up"] + "       ↓  下载  " + d["down"])
        self.own.setText(
            "小栗   CPU "
            + percent_jh(d["self_cpu"])
            + f"    内存 {d['self_ram']:.1f} MB"
            + (f"    子进程 {d['child']:.0f} MB" if d["child"] > 0 else "")
        )
        lines = ["磁盘剩余空间"]
        for name, free, total, pct in d["drives"]:
            lines.append(f"{name}      {free:.1f} / {total:.0f} GB 可用      已用 {pct:.0f}%")
        lines += ["", "内存占用前四名"]
        for mb, name, pid in d["top"]:
            lines.append(f"{name[:23]}   ·   {pid}    {mb:.0f} MB")
        data = "\n".join(lines)
        if self.details.toPlainText() != data:
            self.details.setPlainText(data)
        self.advice.setText(
            "内存紧张，建议先保存工作，检查高占用程序。"
            if d["ram"] >= 85
            else "每 2 秒刷新，进程排行每 15 秒更新。"
        )

    def optimise_jh(self):
        """结合本机资源快照给出低风险建议，不自动终止其他应用。"""
        d = self.stats
        if not d:
            return
        items = []
        if d["ram"] >= 80:
            items.append("可用内存偏少，先保存工作，关闭不需要的标签页与项目。")
        else:
            items.append("内存仍有余量，不需要强制释放缓存。")
        if d["top"]:
            mb, name, pid = d["top"][0]
            items.append(f"目前 {name} 占用约 {mb:.0f} MB。确认不再使用后可从应用内正常退出。")
        if d["child"] > 100:
            items.append("任务结束后可退出小栗的电脑操作引擎。")
        if any(q[3] > 90 for q in d["drives"]):
            items.append("有磁盘使用率超过 90%，请检查下载目录或选择临时文件。")
        items.append("不会自动结束进程或修改系统设置。")
        QMessageBox.information(self.panel, "小栗的优化建议", "\n\n".join(items))

    def pick_temp_jh(self):
        """只接受用户指定的临时文件；跳过新文件和使用中的文件，确认后送入回收站。"""
        import tempfile

        files, _ = QFileDialog.getOpenFileNames(
            self.panel,
            "选择一天前的临时文件",
            tempfile.gettempdir(),
            "临时文件 (*.tmp *.temp *.cache *.dmp)",
        )
        if not files:
            return
        allowed = []
        for path in dict.fromkeys(files):
            try:
                allowed.append((path, sv.temp_info_jh(path)))
            except (ValueError, OSError):
                pass
        if not allowed:
            QMessageBox.information(
                self.panel,
                "没有可清理的文件",
                "仅可选择用户临时目录中超过 24 小时、未被占用且没有链接的临时文件。",
            )
            return
        msg = QMessageBox(self.panel)
        msg.setWindowTitle("移到回收站")
        msg.setTextFormat(Qt.PlainText)
        msg.setText(
            f"共 {len(allowed)} 个临时文件，合计 {sum(x[1][2] for x in allowed) / 2**20:.2f} MB。跳过 {len(files) - len(allowed)} 个。"
        )
        msg.setInformativeText(
            "\n".join(v[0] for v in allowed[:4]) + ("\n其余文件见详细信息。" if len(allowed) > 4 else "")
        )
        msg.setDetailedText("\n".join(f"{a}   {b[2]} 字节" for a, b in allowed))
        b = msg.addButton("移到回收站", QMessageBox.AcceptRole)
        cancel = msg.addButton("取消", QMessageBox.RejectRole)
        msg.setDefaultButton(cancel)
        msg.exec_()
        if msg.clickedButton() != b:
            return
        try:
            n, total = sv.recycle_jh(allowed)
        except Exception:
            QMessageBox.warning(self.panel, "无法清理", "请检查回收站和文件权限。")
            return
        QMessageBox.information(
            self.panel, "已处理", f"{n} 个文件已移到回收站，合计 {total / 2**20:.2f} MB。未改动其他文件。"
        )
        self.read_resource_jh(True)

    def build_routine_jh(self):
        """设置城市、生活提醒间隔、工作时段和勿扰时段。"""
        p = self.progress
        shell = self.page_cdy()
        box = section_jh(shell)
        self.city = field_jh(p.read_cdy("city", ""), "输入城市，如南京", 30)
        self.city.returnPressed.connect(self.lookup_jh)
        line_jh(
            box,
            self.city,
            btn_jh("查天气", self.lookup_jh, "primary"),
            btn_jh("播报", lambda: self.lookup_jh(True)),
        )
        self.forecast = label_jh("城市由你填写，数据来自 Open-Meteo。", "banner")
        box.addWidget(self.forecast)
        line_jh(box, label_jh("工作时段提醒", "green"), None, label_jh("间隔可单独调整"))
        self.habit = {}
        for k, t, m in [
            ("water", "喝水", 60),
            ("hello", "问候", 120),
            ("break", "起身走走", 60),
            ("eyes", "放松眼睛", 30),
        ]:
            en = check_jh(p, "rem_" + k, t, k == "water")
            num = number_jh(p, "delay_" + k, m, 1, 360, " 分钟")
            num.setSingleStep(5)
            self.habit[k] = (en, num)
            en.toggled.connect(lambda _, name=k: self.reset_habit_jh(name))
            num.valueChanged.connect(lambda _, name=k: self.reset_habit_jh(name))
            line_jh(box, en, None, num)
        self.times = []
        for k, default in [
            ("work0", "09:00"),
            ("work1", "18:00"),
            ("silent0", "22:00"),
            ("silent1", "08:00"),
        ]:
            q = QTimeEdit(QTime.fromString(p.read_cdy(k, default), "HH:mm"))
            q.setDisplayFormat("HH:mm")
            q.setFixedWidth(92)
            q.setAlignment(Qt.AlignCenter)
            q.timeChanged.connect(lambda v, name=k: p.put_cdy(name, v.toString("HH:mm")))
            self.times.append(q)
        self.work_on = check_jh(p, "work_limit", "工作时间限制", True)
        line_jh(box, self.work_on, None, self.times[0], label_jh("至"), self.times[1])
        self.quiet = check_jh(p, "quiet", "勿扰时间", True)
        line_jh(box, self.quiet, None, self.times[2], label_jh("至"), self.times[3])
        self.allow_todos = check_jh(p, "allow_todos", "待办提醒", True)
        line_jh(
            box,
            self.allow_todos,
            None,
            btn_jh("预览问候", lambda: self.hint_jh("忙了好一会儿啦，要不要和我一起伸个懒腰？", True)),
        )
        box.addWidget(label_jh("勾选的限制时段只作用于喝水、问候、走动和护眼提醒；勿扰结束后会补发到期待办。"))
        line_jh(shell, btn_jh("管理待办与专注", lambda: self.tab_cdy(4), "primary"))

    def reset_habit_jh(self, k):
        """用单调时钟重新计算指定提醒的等待时间。"""
        self.last_ping[k] = time.monotonic()

    def quiet_now_jh(self, clock=None):
        """判断当前时刻是否处于启用的勿扰区间。"""
        if not hasattr(self, "quiet") or not self.quiet.isChecked():
            return False
        now = clock or time.strftime("%H:%M")
        return sv.in_span_jh(now, self.times[2].text(), self.times[3].text())

    def habits_jh(self):
        """检查工作和勿扰时段，再分别判断喝水、活动、护眼和问候的间隔。"""
        if (
            self.quiet_now_jh()
            or not self.isVisible()
            or self.overlays
            or self.computer.proc
            or self.toaster.isVisible()
        ):
            return
        now = time.strftime("%H:%M")
        if self.work_on.isChecked():
            lo, hi = self.times[0].text(), self.times[1].text()
            if lo != hi and not sv.in_span_jh(now, lo, hi):
                return
        text = {
            "water": ["喝一口水吧，我帮你守着桌面。", "给水杯续点水，顺便歇一歇。"],
            "hello": [
                "忙得怎么样？需要我帮忙就点点我。",
                "今天也辛苦了，先做完手里的这一小步。",
                "有难题的话，框选给我看看吧。",
            ],
            "break": ["起来走两步，我也伸个懒腰。", "坐了好一会儿，起来活动一下吧。"],
            "eyes": ["暂时把视线移到远处，歇一歇眼睛。", "看看窗外的风景，放松一下吧。"],
        }
        due = [
            k
            for k, (on, t) in self.habit.items()
            if on.isChecked() and time.monotonic() - self.last_ping[k] >= 60 * t.value()
        ]
        if due:
            self.hint_jh(" ".join(random.choice(text[k]) for k in due))
            for k in due:
                self.reset_habit_jh(k)

    def delay_hint_jh(self):
        """暂时隐藏生活提醒并安排稍后再次显示。"""
        self.notice.hide()
        self.new_timer_jh(time.time() + 300, self.tip_text.text()[:96])

    def hint_jh(self, text, force=False):
        """在桌宠附近显示可自动消失的通知，减少对全屏和操作任务的干扰。"""
        if not force and (
            self.quiet_now_jh() or self.overlays or self.computer.proc or self.toaster.isVisible()
        ):
            return
        self.tip_text.setText(text)
        self.notice.adjustSize()
        g = self.screen().availableGeometry()
        anchor = self.panel if self.panel.isVisible() else self
        x = max(
            g.left(),
            min(anchor.x() + anchor.width() - self.notice.width(), g.right() - self.notice.width() + 1),
        )
        y = anchor.y() - self.notice.height() - 7
        if y < g.top():
            y = min(g.bottom() - self.notice.height() + 1, anchor.y() + anchor.height() + 4)
        self.notice.move(x, y)
        self.notice.show()
        self.ttl.start(16000)
        self.cat.act_cdy("wave", 1.7)

    def lookup_jh(self, say=False, chat=False, city=None):
        """查询指定城市的天气，优先复用短期缓存，避免重复请求。"""
        name = (city or self.city.text()).strip()
        if not name:
            self.forecast.setText("先填写要查询的城市。")
            if chat:
                self.note_jh("先告诉我城市，例如“南京天气”。")
            return
        if self.weather_loading:
            return
        self.forecast.setText("正在查询 " + name + "…")
        if chat:
            self.note_jh("小栗   正在查 " + name + " 的天气…")
        if name in self.cached_weather and time.time() - self.cached_weather[name][0] < 900:
            self.weather_ready_jh((name, self.cached_weather[name][1], say, chat, True))
            return
        self.weather_loading = True

        def work_jh():
            """在网络线程获取天气，不阻塞桌宠动画。"""
            ok = True
            try:
                result = sv.weather_jh(name)
            except Exception as e:
                result = str(e) if type(e) is ValueError else "天气服务暂时不可用，请稍后再试。"
                ok = False
            try:
                self.events.weather.emit((name, result, say, chat, ok))
            except RuntimeError:
                pass

        threading.Thread(target=work_jh, daemon=True).start()

    def weather_ready_jh(self, data):
        """更新城市与预报内容，按用户选择显示或朗读。"""
        name, s, say, chat, ok = data
        self.weather_loading = False
        if ok:
            if name not in self.cached_weather or time.time() - self.cached_weather[name][0] >= 900:
                self.cached_weather[name] = (time.time(), s)
            self.city.setText(name)
            self.progress.put_cdy("city", name)
        self.forecast.setText(s + ("   ·   Open-Meteo" if ok else ""))
        if chat:
            self.note_jh("小栗   " + s + ("   ·   Open-Meteo" if ok else ""))
            self.last_speech = s
        if (
            (say or chat and self.auto_read.isChecked())
            and self.panel.isVisible()
            and not self.computer.proc
        ):
            self.voice.speak_jh(s)

    def special_jh(self, text):
        """识别由本地规则优先处理的日常问法。"""
        s = text.strip().rstrip("？?！!。")
        if s in (
            "电脑操作",
            "打开电脑操作",
            "语音控制",
            "语音操作",
            "系统监控",
            "打开系统监控",
            "生活助手",
            "天气设置",
        ):
            self.input.clear()
            self.tab_cdy(9 if "监控" in s else 10 if "天气" in s or "生活" in s else 8)
            return True
        if re.fullmatch(
            r"小栗(自己|自身|你)?(占了多少内存|占用|资源占用|内存占用)|网速|上传速度|下载速度", s
        ):
            self.input.clear()
            self.tab_cdy(9)
            return True
        m = re.fullmatch(
            r"(?:请|帮我|小栗|请帮我)?(?:查一下|查查|看看|查询|播报|告诉我)?(?:今天|现在)?(.{0,12}?)(?:今天|现在)?(?:的)?天气(?:情况|如何|怎么样|预报)?",
            s,
        )
        if m or s in ("今天要带伞吗", "要带伞吗", "今天下雨吗", "出门要带伞吗"):
            name = m.group(1) if m else ""
            self.input.clear()
            self.note_jh("我   " + s)
            self.lookup_jh("播报" in s, True, name or None)
            return True
        return False

    def setup_personal_cdy(self, box):
        """构建称呼、对话习惯、外观与启动行为等选项。"""
        from PyQt5.QtWidgets import QComboBox

        p = self.progress
        box.addWidget(label_jh("个性与隐私", "green"))
        self.nick = field_jh(p.read_cdy("nick", ""), "怎么称呼你", 12)
        self.tone = QComboBox()
        self.tone.addItems(["自然简洁", "软萌活泼", "耐心讲解", "直接给结论"])
        self.tone.setCurrentText(p.read_cdy("tone", "自然简洁"))
        self.nick.editingFinished.connect(lambda: p.put_cdy("nick", self.nick.text().strip()))
        self.tone.currentTextChanged.connect(lambda v: p.put_cdy("tone", v))
        line_jh(box, self.nick, self.tone)
        self.radius = number_jh(p, "radius", 155, 40, 600, " px")
        self.fullscreen = check_jh(p, "game_hide", "全屏时自动隐藏")
        line_jh(box, self.fullscreen, None, label_jh("散步范围"), self.radius)
        self.saved_chats = check_jh(p, "save_chat", "在本机保留聊天文字")
        line_jh(box, self.saved_chats, None, btn_jh("清除历史", self.clear_archive_jh))
        box.addWidget(
            label_jh("仅保留最近 30 轮普通问答，不存图。带入记忆的问答不保存。昵称会随 AI 对话发送。")
        )
        self.saved_chats.toggled.connect(self.archive_opt_jh)
        self.startup = QCheckBox("登录 Windows 时启动小栗")
        try:
            self.startup.setChecked(self.startup_link_cdy().is_file())
        except Exception:
            self.startup.setDisabled(True)
        self.startup.clicked.connect(self.switch_startup_cdy)
        box.addWidget(self.startup)
        self.hidden_for_game = False
        self.compact_memory = check_jh(p, "compact_memory", "收起后释放闲置工作集", True)
        self.compact_memory.setToolTip("窗口收起一段时间后，仅请求 Windows 回收小栗自身的闲置内存页。")
        box.addWidget(self.compact_memory)
        self.cool = QTimer(self)
        self.cool.setSingleShot(True)
        self.cool.timeout.connect(self.enter_idle_jh)
        self.cool.start(24000)
        self.screen_check = QTimer(self)
        self.screen_check.timeout.connect(self.check_full_cdy)
        self.fullscreen.toggled.connect(self.screen_pref_cdy)
        self.screen_pref_cdy(self.fullscreen.isChecked())

    def startup_link_cdy(self):
        """只定位当前用户启动目录中的本项目快捷方式。"""
        return (
            Path(os.environ["APPDATA"])
            / "Microsoft/Windows/Start Menu/Programs/Startup/小栗桌宠-第四组.lnk"
        )

    def switch_startup_cdy(self, on):
        """按用户开关维护快捷方式，先检查同名项是否属于本项目。"""
        try:
            from win32com.client.dynamic import Dispatch

            file = self.startup_link_cdy()
            shell = Dispatch("WScript.Shell")
            link = shell.CreateShortcut(str(file))
            source = Path(__file__).resolve().with_name("小栗.py")
            if file.exists() and (
                str(source).casefold() not in link.Arguments.casefold()
                or link.Description != "小栗 · 桌面搭子"
            ):
                raise ValueError()
            if on:
                link.TargetPath = str(Path(sys.executable).with_name("pythonw.exe"))
                link.Arguments = '-B -X utf8 "' + str(source) + '"'
                link.WorkingDirectory = str(source.parent)
                link.Description = "小栗 · 桌面搭子"
                link.IconLocation = str(source.with_name("xiaoli.ico"))
                link.Save()
            elif file.is_file() and not file.is_symlink():
                file.unlink()
        except Exception:
            self.startup.setChecked(not on)
            QMessageBox.information(
                self.panel, "小栗", "启动项设置失败。请检查目录权限或是否已有同名快捷方式。"
            )

    def enter_idle_jh(self):
        # 收起面板进入待机后仅尝试一次，释放本进程闲置物理页，不干预其他程序。
        """面板不可见且语音与操作引擎空闲时，尝试释放暂时不用的物理页。"""
        if (
            not self.compact_memory.isChecked()
            or self.panel.isVisible()
            or self.overlays
            or self.busy
            or self.computer.proc
            or self.voice.state != "idle"
        ):
            return
        try:
            import ctypes as c
            import gc

            import psutil

            gc.collect()
            if psutil.Process().memory_info().rss > 60 * 2**20:
                h = c.windll.kernel32.GetCurrentProcess
                h.restype = c.c_void_p
                c.windll.psapi.EmptyWorkingSet(c.c_void_p(h()))
        except (ImportError, AttributeError, OSError):
            pass

    def screen_pref_cdy(self, on):
        """仅在开启全屏避让时检查前台窗口，关闭后恢复桌宠。"""
        if on:
            self.screen_check.start(4000)
        else:
            self.screen_check.stop()
            if self.hidden_for_game:
                self.summon_cdy()
                self.hidden_for_game = False

    def check_full_cdy(self):
        """根据当前窗口几何范围判断是否处于全屏状态，按用户偏好临时隐藏桌宠。"""
        if self.panel.isVisible() or self.overlays or self.computer.proc:
            return
        import ctypes as c
        from ctypes import wintypes as w

        u = c.windll.user32
        h = u.GetForegroundWindow()
        if not h:
            return
        buf = c.create_unicode_buffer(128)
        u.GetClassNameW(h, buf, 128)
        rect = w.RECT()
        if not u.GetWindowRect(h, c.byref(rect)):
            return
        g = self.screen().geometry()
        dpi = self.devicePixelRatioF()
        full = (
            buf.value not in ("WorkerW", "Progman", "Shell_TrayWnd")
            and rect.left <= g.left() + 1
            and rect.top <= g.top() + 1
            and rect.right >= g.left() + g.width() * dpi - 1
            and rect.bottom >= g.top() + g.height() * dpi - 1
            and not u.IsZoomed(h)
        )
        if full and self.isVisible():
            self.hidden_for_game = True
            self.hide()
            self.notice.hide()
            self.toaster.hide()
            self.cat.animation.stop()
        elif not full and self.hidden_for_game:
            self.hidden_for_game = False
            if not self.cat.paused:
                self.cat.animation.start()
            self.show()

    def archive_opt_jh(self, on):
        """同步本地聊天保留选项，关闭时清空当次上下文。"""
        if not on:
            self.history.clear()

    def clear_archive_jh(self):
        """清空已保存的文字对话并刷新显示。"""
        self.progress.db.execute("DELETE FROM chat_archive")
        self.history.clear()
        self.chat_retry = ""
        self.log.clear()
        self.last_speech = ""
        self.note_jh("聊天文字已清除。")

    def read_archive_jh(self):
        """只加载当前服务对应的历史记录，避免不同服务混用上下文。"""
        if not self.saved_chats.isChecked():
            return
        for q, a in self.progress.db.execute(
            "SELECT question,answer FROM chat_archive WHERE provider=? ORDER BY id", (self.api_base,)
        ):
            self.note_jh("我   " + q + "\n\n小栗   " + a)
            self.history.extend([dict(role="user", content=q), dict(role="assistant", content=a)])
        self.history = self.history[-12:]

    def save_exchange_jh(self, q, a):
        """仅保存用户同意保留的文字问答，不写入截图。"""
        if (
            self.saved_chats.isChecked()
            and not self.images
            and not self.life._sensitive_cdy(q)
            and not self.life._sensitive_cdy(a)
        ):
            try:
                self.progress.db.execute(
                    "INSERT INTO chat_archive(question,answer,provider) VALUES(?,?,?)",
                    (q[:8000], a[:3000], self.api_base),
                )
                self.progress.db.execute(
                    "DELETE FROM chat_archive WHERE id NOT IN (SELECT id FROM chat_archive ORDER BY id DESC LIMIT 30)"
                )
            except sqlite3.Error:
                pass

    def repeat_request_jh(self, s, parser):
        """从自然语言提取重复周期和提醒内容。"""
        if not re.search(r"提醒|定时", s):
            return None
        m = re.search(r"每天|每日|工作日|每周[一二三四五六日天1-7]", s)
        if not m:
            return None
        kind = m.group()
        row = parser(s[: m.start()] + s[m.end() :])
        if not isinstance(row, tuple):
            return row
        return self.add_repeat_jh(row[0], row[1], kind)

    def add_repeat_jh(self, due, title, kind):
        """计算下次触发日期，并关联待办条目与重复规则。"""
        import datetime as dt

        target = dt.datetime.fromtimestamp(due)
        if kind in ("每天", "每日"):
            days = "0123456"
        elif kind == "工作日":
            days = "01234"
        else:
            who = kind[-1].replace("天", "日")
            days = str(int(who) - 1 if who.isdigit() else "一二三四五六日".index(who))
        while str(target.weekday()) not in days:
            target += dt.timedelta(days=1)
        due = target.timestamp()
        result = self.new_timer_jh(due, title)
        if result.startswith("已设"):
            k = next(k for k, ts, t in self.agenda if abs(ts - due) < 0.2 and t == " ".join(title.split()))
            self.progress.db.execute(
                "INSERT OR REPLACE INTO repeat_plans VALUES(?,?,?,?)",
                (k, days, target.strftime("%H:%M:%S"), kind),
            )
            self.reload_agenda_jh()
            return kind + "  ·  " + result
        return result

    def reschedule_jh(self, task_id):
        """完成循环待办后计算下次日期，单次提醒不重复创建。"""
        row = self.progress.db.execute(
            "SELECT days,clock FROM repeat_plans WHERE id=?", (task_id,)
        ).fetchone()
        if not row:
            return False
        import datetime as dt

        now = dt.datetime.now()
        at = dt.datetime.combine(now.date(), dt.time.fromisoformat(row[1]))
        while at <= now or str(at.weekday()) not in row[0]:
            at += dt.timedelta(days=1)
        self.progress.db.execute("UPDATE reminders SET due=? WHERE id=?", (at.timestamp(), task_id))
        return True
