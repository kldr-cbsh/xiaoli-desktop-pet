"""本机资源采样、天气和兼容 OpenAI 格式的对话接口。"""

import http.client
import json
import re
import socket
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit

OFFICIAL = "https://api.deepseek.com"
DEFAULT = "deepseek-flash"


def endpoint_jh(raw):
    """检查接口协议、主机和端口，非本机服务必须使用 HTTPS。"""
    text = raw.strip().rstrip("/")
    if text.endswith("/chat/completions"):
        text = text[:-17].rstrip("/")
    try:
        u = urlsplit(text)
        if (
            not u.hostname
            or not u.hostname.isascii()
            or u.username is not None
            or u.password is not None
            or u.query
            or u.fragment
            or any(c.isspace() or c in "\\?#" for c in text)
            or not text.isascii()
            or u.port == 0
            or (
                u.scheme != "https"
                and not (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1"))
            )
        ):
            raise ValueError()
    except ValueError:
        raise ValueError("请用 HTTPS 接口地址，或本机 localhost / 127.0.0.1 的 HTTP 地址。")
    return text


def local_url_jh(base):
    """判断接口主机是否是本机环回地址。"""
    return urlsplit(base).hostname in ("127.0.0.1", "localhost", "::1")


class ChatCall:
    """兼容 OpenAI 格式的流式对话调用，可在界面中主动取消。"""

    def initialize_jh(self):
        """初始化本轮连接和可由界面触发的取消标志。"""
        self.cancelled = False
        self.conn = None
        self.sock = None

    def cancel_jh(self):
        """主动断开当前请求的连接，避免继续等待流式响应。"""
        self.cancelled = True
        try:
            if self.sock:
                self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        if self.conn:
            self.conn.close()

    def ask_jh(self, key, request, base, model, delta=None):
        """按兼容接口发送消息，分块接收回复，并将服务错误转为界面提示。"""
        u = urlsplit(endpoint_jh(base))
        body = dict(request, model=model, stream=bool(delta))
        if u.hostname != "api.deepseek.com":
            body.pop("thinking", None)
        conn = (http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection)(
            u.hostname, u.port, timeout=45
        )
        self.conn = conn
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if delta else "application/json",
        }
        if key:
            headers["Authorization"] = "Bearer " + key
        try:
            if self.cancelled:
                return ""
            conn.connect()
            self.sock = conn.sock
            if self.cancelled:
                return ""
            conn.request(
                "POST",
                u.path.rstrip("/") + "/chat/completions",
                json.dumps(body, ensure_ascii=False).encode(),
                headers,
            )
            with conn.getresponse() as resp:
                if resp.status != 200:
                    msg = {
                        400: "请检查模型能否读取图片或缩短问题。",
                        401: "密钥无效，请检查模型设置。",
                        402: "账户余额不足。",
                        403: "接口拒绝访问。",
                        404: "检查 API 地址与模型名称。",
                        413: "图片过大，请缩小框选范围。",
                        429: "请求太多，请稍后重试。",
                    }
                    raise RuntimeError(msg.get(resp.status, "接口错误，请稍后重试。") + f" ({resp.status})")
                stream = delta and "json" not in resp.getheader("Content-Type", "").lower()
                if stream:
                    parts = []
                    end = False
                    for line in resp:
                        if self.cancelled:
                            return ""
                        if not line.startswith(b"data:"):
                            continue
                        value = line[5:].strip()
                        if value == b"[DONE]":
                            end = True
                            break
                        if not value:
                            continue
                        part = json.loads(value)
                        if part.get("error"):
                            raise RuntimeError("生成中断，请重试。")
                        if not part.get("choices"):
                            continue
                        answer = part["choices"][0]
                        fragment = answer.get("delta", {}).get("content")
                        if isinstance(fragment, str) and fragment:
                            parts.append(fragment)
                            delta(fragment)
                        if answer.get("finish_reason"):
                            end = True
                    if not end:
                        raise RuntimeError("连接中断，未保存这次回答。")
                    result = "".join(parts)
                else:
                    result = json.loads(resp.read())["choices"][0]["message"]["content"]
                    if result and delta:
                        delta(result)
                if not result or not result.strip():
                    raise RuntimeError("没有收到有效回答，请重试。")
                return result.strip()
        finally:
            conn.close()
            self.sock = None

    # Python、Qt 或外部库按固定名称调用的入口统一映射到上方带成员后缀的实现。
    __init__ = initialize_jh


def in_span_jh(now, start, end):
    """检查给定时刻是否落在设定时段，支持跨越午夜的区间。"""
    return (start <= now < end) if start < end else (now >= start or now < end) if start > end else False


def rate_jh(n):
    """根据字节数切换网速单位，便于比较上传和下载。"""
    if n >= 1048576:
        return f"{n / 1048576:.1f} MB/s"
    if n >= 1024:
        return f"{n / 1024:.0f} KB/s"
    return f"{n:.0f} B/s"


class Sampler:
    """本机资源采样器：通过两次采样计算 CPU、内存、网速和进程排行。"""

    def initialize_jh(self):
        """初始化前后两次采样的差值基线、缓存和告警时间。"""
        self.prev = None
        self.drives = []
        self.top = []
        self.last_disk = self.last_rank = -1e6
        self.above = 0
        self.last_warn = -1e6

    def sample_jh(self, opened, force=False):
        """按两次采样差值计算 CPU、上传和下载速度，磁盘和进程排行单独降频。"""
        import ctypes

        import psutil as ps

        now = time.monotonic()
        ticks = ps.cpu_times()
        cpu_total = ticks.user + ticks.system + ticks.idle
        net = ps.net_io_counters()
        p = ps.Process()
        pt = p.cpu_times()
        cpu = proc = up = down = None
        if self.prev:
            t, total, idle, own, rx, tx = self.prev
            dt = max(0.01, now - t)
            cpu = min(100, max(0, 100 * (1 - (ticks.idle - idle) / max(0.001, cpu_total - total))))
            proc = max(0, (pt.user + pt.system - own) * 100 / dt / (ps.cpu_count() or 1))
            up = rate_jh(max(0, net.bytes_sent - tx) / dt)
            down = rate_jh(max(0, net.bytes_recv - rx) / dt)
        self.prev = (now, cpu_total, ticks.idle, pt.user + pt.system, net.bytes_recv, net.bytes_sent)
        ram = ps.virtual_memory()
        if force or now - self.last_disk > (30 if opened else 300):
            self.last_disk = now
            self.drives = []
            mask = ctypes.windll.kernel32.GetLogicalDrives()
            for i in range(26):
                if not (mask & (1 << i)):
                    continue
                root = chr(65 + i) + ":\\"
                if ctypes.windll.kernel32.GetDriveTypeW(root) != 3:
                    continue
                try:
                    d = ps.disk_usage(root)
                except OSError:
                    continue
                self.drives.append((root[:2], d.free / 2**30, d.total / 2**30, d.percent))
        risks = []
        if ram.percent >= 90:
            risks.append("内存占用超过 90%，可先保存工作并关闭闲置标签。")
        if cpu and cpu >= 95:
            risks.append("CPU 持续繁忙，建议暂停不必要的导出或计算。")
        if any(d[1] < 3 or d[3] >= 97 for d in self.drives):
            risks.append("磁盘空间紧张，请检查监控页。")
        self.above = self.above + 1 if risks else 0
        warn = ""
        if self.above >= 3 and now - self.last_warn > 1800:
            self.last_warn = now
            warn = risks[0]
        if (opened or risks) and (force or now - self.last_rank > 15):
            self.last_rank = now
            values = []
            for q in ps.process_iter(["name", "memory_info"]):
                try:
                    m = q.info["memory_info"]
                    if m:
                        values.append((m.rss / 2**20, q.info["name"] or "其他", q.pid))
                except (ps.Error, OSError):
                    continue
            self.top = sorted(values, reverse=True)[:4]
        rss = p.memory_info().rss / 2**20
        children = 0
        for child in p.children():
            try:
                children += child.memory_info().rss / 2**20
            except ps.Error:
                pass
        return dict(
            cpu=cpu,
            ram=ram.percent,
            available=ram.available / 2**30,
            up=up,
            down=down,
            drives=self.drives,
            self_cpu=proc,
            self_ram=rss,
            child=children,
            top=self.top,
            warning=warn,
        )

    # Python、Qt 或外部库按固定名称调用的入口统一映射到上方带成员后缀的实现。
    __init__ = initialize_jh


def temp_info_jh(path):
    """只允许用户临时目录内的普通临时文件，拒绝链接、目录和正在使用的文件。"""
    import ctypes
    import stat
    import tempfile
    from ctypes import wintypes as w

    file = Path(path)
    parent = Path(tempfile.gettempdir()).resolve()
    if (
        not file.is_absolute()
        or not file.is_relative_to(parent)
        or file.suffix.lower() not in (".tmp", ".temp", ".cache", ".dmp")
    ):
        raise ValueError("请选择本机临时目录中的临时文件。")
    if not file.resolve(strict=True).is_relative_to(parent):
        raise ValueError("越界文件")
    for p in (file, *file.parents):
        if p == parent:
            break
        if p.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("跳过链接")
    st = file.stat()
    if st.st_nlink != 1 or not stat.S_ISREG(st.st_mode) or time.time() - st.st_mtime < 24 * 3600:
        raise ValueError("文件较新或有多个链接")
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    fn = k.CreateFileW
    fn.restype = w.HANDLE
    fn.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, w.LPVOID, w.DWORD, w.DWORD, w.HANDLE]
    h = fn(str(file), 0x80000000, 0, None, 3, 0, None)
    if h == w.HANDLE(-1).value:
        raise ValueError("文件正被使用")
    k.CloseHandle(w.HANDLE(h))
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def recycle_jh(items):
    """再次比较文件标识和时间戳，确认未发生变化后才移入回收站。"""
    from send2trash import send2trash

    size = ok = 0
    for path, identity in items:
        try:
            if temp_info_jh(path) != identity:
                continue
            send2trash(str(path))
            if not Path(path).exists():
                ok += 1
                size += identity[2]
        except (ValueError, OSError):
            continue
    return ok, size


def weather_jh(city):
    """在候选城市中选择匹配项，再请求当前气象数据和当日预报。"""
    from urllib.request import Request, urlopen

    def fetch_jh(server, args):
        """编码天气查询参数，限制网络等待时间和响应体积。"""
        with urlopen(
            Request(
                "https://" + server + "?" + urlencode(args), headers={"User-Agent": "XiaoliWeather/1.0"}
            ),
            timeout=7,
        ) as resp:
            return json.loads(resp.read(1024 * 1024))

    name = city.strip()
    if not re.fullmatch(r"[\u4e00-\u9fffA-Za-z .-]{1,32}", name):
        raise ValueError("请填写城市名称。")
    cn = name.removesuffix("市") or name
    places = []
    for word in dict.fromkeys(
        [cn, {"玉溪": "Yuxi", "大理": "Dali", "西安": "Xi'an", "重庆": "Chongqing"}.get(cn, name)]
    ):
        results = fetch_jh(
            "geocoding-api.open-meteo.com/v1/search",
            dict(name=word, count=25, language="zh", format="json"),
        ).get("results", [])
        places.extend(x for x in results if x.get("feature_code", "").startswith("PPL"))
        if any(x["feature_code"] in ("PPLC", "PPLA", "PPLA2") for x in places) and cn != "玉溪":
            break
    if not places:
        raise ValueError("没找到这个城市，可输入拼音重试。")

    def priority_jh(x):
        """综合地区、行政级别和人口，在重名城市中确定优先项。"""
        return (
            x.get("country_code") == "CN" if re.search("[\u4e00-\u9fff]", name) else True,
            x.get("feature_code") in ("PPLC", "PPLA", "PPLA2"),
            x.get("population", 0),
        )

    x = max(places, key=priority_jh)
    data = fetch_jh(
        "api.open-meteo.com/v1/forecast",
        dict(
            latitude=x["latitude"],
            longitude=x["longitude"],
            current="temperature_2m,weather_code",
            daily="temperature_2m_max,temperature_2m_min,precipitation_probability_max",
            timezone="auto",
            forecast_days=1,
        ),
    )
    cur = data["current"]
    day = data["daily"]
    code = cur["weather_code"]
    w = (
        "晴"
        if code == 0
        else "多云"
        if code < 3
        else "阴"
        if code == 3
        else "有雾"
        if code in (45, 48)
        else "雷雨"
        if code >= 95
        else "有雪"
        if 71 <= code <= 77 or code in (85, 86)
        else "有雨"
    )
    pop = day["precipitation_probability_max"][0]
    region = x.get("admin1", "")
    where = " ".join(dict.fromkeys(i for i in (region, x["name"]) if i))
    tip = "，记得带伞。" if (pop or 0) >= 45 or w in ("有雨", "雷雨", "有雪") else "。"
    return (
        f"{where}  {cur['time'][11:]}  {w}  {cur['temperature_2m']:.0f}℃\n"
        f"今天 {day['temperature_2m_min'][0]:.0f}～{day['temperature_2m_max'][0]:.0f}℃"
        + (f"  降水概率 {pop}%" if pop is not None else "")
        + tip
    )


def protect_key_jh(key, provider):
    """只有用户选择记住后才调用。使用当前 Windows 账户保护并绑定服务地址。"""
    import win32crypt

    if not key:
        return b""
    return win32crypt.CryptProtectData(
        key.encode("ascii"), "小栗", ("Xiaoli-v5|" + provider).encode(), None, None, 1
    )


def read_key_jh(blob, provider):
    """仅在当前 Windows 用户和同一接口地址下读取已选择保存的密钥。"""
    if not blob:
        return ""
    import win32crypt

    return win32crypt.CryptUnprotectData(bytes(blob), ("Xiaoli-v5|" + provider).encode(), None, None, 1)[
        1
    ].decode("ascii")
