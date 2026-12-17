#!/usr/bin/env python3
"""iOS 投屏加控制小工具：显示 iPhone 画面，并把鼠标操作转成手机触控。

底层依赖 pymobiledevice3（只当驱动用）：USB 虚拟隧道 + 开发者服务。
  - 画面：iOS 27 起手机主动推的 HEVC 视频，本机用 VideoToolbox 解码
  - 触控：IndigoHIDService 发送触控事件（坐标为屏幕比例 0..1）
"""

import asyncio
import logging
import os
import signal
import sys
import threading
import time
import uuid

import pygame
from PIL import Image

from pymobiledevice3.exceptions import DeveloperDiskImageServiceError
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.usbmux import list_devices, wait_for_device_detach
from pymobiledevice3.remote.core_device.device_info import DeviceInfoService
from pymobiledevice3.remote.core_device.display_service import DisplayService, is_media_in_use_error
from pymobiledevice3.remote.core_device.hid_service import (
    ASCII_TO_HID,
    DIGITIZER_EDGE_BOTTOM,
    DIGITIZER_EDGE_NONE,
    DIGITIZER_EDGE_TOP,
    DIGITIZER_EVENT_END,
    DIGITIZER_EVENT_POSITION,
    DIGITIZER_EVENT_START,
    KEY_A,
    KEY_BACKSPACE,
    KEY_DOWN,
    KEY_ENTER,
    KEY_LEFT,
    KEY_LEFT_ALT,
    KEY_LEFT_CTRL,
    KEY_LEFT_GUI,
    KEY_LEFT_SHIFT,
    KEY_RIGHT,
    KEY_RIGHT_ALT,
    KEY_RIGHT_CTRL,
    KEY_RIGHT_GUI,
    KEY_RIGHT_SHIFT,
    KEY_SPACE,
    KEY_TAB,
    KEY_UP,
    KEY_0,
    KEY_1,
    IndigoHIDService,
    UniversalHIDServiceService,
)
from pymobiledevice3.remote.core_device.rtp import (
    extend_sequence,
    rtcp_pli,
    rtcp_receiver_report,
    rtcp_sdes,
    rtp_payload,
)
from pymobiledevice3.remote.core_device.screen_stream import depacketize_hevc, is_key_nal, open_media_receiver
from pymobiledevice3.remote.core_device.vt_jpeg import HevcToBgraTranscoder
from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
from pymobiledevice3.services.mobile_image_mounter import AlreadyMountedError, auto_mount

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
LOG_FMT = "%(asctime)s %(levelname)s %(message)s"
WINDOW_TITLE = "Scrcpy-IOS"

# HEVC NAL 类型：参数集，用来启动解码器
_NAL_VPS, _NAL_SPS, _NAL_PPS = 32, 33, 34

# 鼠标按下点距屏幕顶/底边小于该比例时，按系统边缘手势处理（下拉通知、上滑回桌面）
EDGE_THRESHOLD = 0.03

# 触控指令之间的最小间隔（秒）
SEND_GAP = 0.012

# 滚轮 1 个单位换成屏幕高度的比例。正值是向上滚，手指也向上移动
WHEEL_DRAG = 0.12


def wheel_finger_delta(wheel_y, step=WHEEL_DRAG):
    """向上滚时手指在手机上向上移，内容跟着往上，和 Mac 自然滚动一致。"""
    return -float(wheel_y) * step


def cable_unplugged(tunnel):
    """隧道建好之后又被拆掉，就是线拔了。还没建连时不算。"""
    if tunnel is None:
        return False
    return getattr(tunnel, "_exit_stack", None) is None


def session_dead(unplugged, tunnel):
    """画面已经开着，隧道拆了或者 USB 上报手机没了，就要退出。"""
    return bool(unplugged) or cable_unplugged(tunnel)




def is_user_quit(event_type):
    """红按钮发 WINDOWCLOSE，最后一个窗口关掉才发 QUIT。两种都是用户要退出。"""
    return event_type in (pygame.QUIT, pygame.WINDOWCLOSE)


# 线还插着时，退出前最多用这么久通知手机停掉投屏
QUIT_NOTIFY_SEC = 0.3


def frame_crop(video_w, video_h, device_w, device_h):
    """编码器补的黑边裁掉，留下手机真实屏幕。"""
    crop_w = min(device_w, video_w) if device_w > 0 else video_w
    crop_h = min(device_h, video_h) if device_h > 0 else video_h
    return crop_w, crop_h


def scale_bgra(data, video_w, video_h, device_w, device_h, target):
    """把一帧 BGRA 裁好并缩放到窗口像素大小。放在后台做，主线程才能马上收到退出。"""
    if not data or video_w <= 0 or video_h <= 0:
        return None
    if target[0] <= 0 or target[1] <= 0 or len(data) < video_w * video_h * 4:
        return None
    image = Image.frombuffer("RGBA", (video_w, video_h), data, "raw", "BGRA", 0, 1)
    crop_w, crop_h = frame_crop(video_w, video_h, device_w, device_h)
    if crop_w != video_w or crop_h != video_h:
        image = image.crop((0, 0, crop_w, crop_h))
    if image.size != target:
        image = image.resize(target, Image.Resampling.LANCZOS)
    return image.tobytes("raw", "BGRA")


_native_quit_hooked = False


def hook_native_quit():
    """程序坞「退出」在 SDLApplication.terminate:，红按钮在 windowShouldClose:。"""
    global _native_quit_hooked
    if _native_quit_hooked:
        return
    import ctypes
    import objc
    from AppKit import NSApplication

    def terminate_(self, sender):
        force_exit("已退出")

    def windowShouldClose_(self, sender):
        force_exit("已退出")
        return False

    app = NSApplication.sharedApplication()
    app_name = app.className()
    app_cls = objc.lookUpClass(app_name)
    term = objc.selector(terminate_, signature=b"v@:@")
    objc.classAddMethod(app_cls, b"scrcpy_terminate:", term)
    win_cls = objc.lookUpClass("Cocoa_WindowListener")
    close = objc.selector(windowShouldClose_, signature=b"B@:@")
    objc.classAddMethod(win_cls, b"scrcpy_windowShouldClose:", close)
    lib = ctypes.cdll.LoadLibrary("/usr/lib/libobjc.A.dylib")
    lib.sel_registerName.restype = ctypes.c_void_p
    lib.sel_registerName.argtypes = [ctypes.c_char_p]
    lib.class_getInstanceMethod.restype = ctypes.c_void_p
    lib.class_getInstanceMethod.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    lib.method_exchangeImplementations.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    lib.objc_getClass.restype = ctypes.c_void_p
    lib.objc_getClass.argtypes = [ctypes.c_char_p]
    app_ptr = lib.objc_getClass(app_name.encode())
    term_left = lib.class_getInstanceMethod(app_ptr, lib.sel_registerName(b"terminate:"))
    term_right = lib.class_getInstanceMethod(app_ptr, lib.sel_registerName(b"scrcpy_terminate:"))
    win_ptr = lib.objc_getClass(b"Cocoa_WindowListener")
    close_left = lib.class_getInstanceMethod(win_ptr, lib.sel_registerName(b"windowShouldClose:"))
    close_right = lib.class_getInstanceMethod(win_ptr, lib.sel_registerName(b"scrcpy_windowShouldClose:"))
    if term_left and term_right:
        lib.method_exchangeImplementations(term_left, term_right)
    if close_left and close_right:
        lib.method_exchangeImplementations(close_left, close_right)
    if term_left and term_right and close_left and close_right:
        _native_quit_hooked = True
        logger.info("退出已接到程序坞和红按钮")


def force_exit(reason):
    """立刻结束进程。不走日志锁，避免和缩放线程卡住。"""
    try:
        os.write(2, (str(reason) + "\n").encode())
    except Exception:
        pass
    os._exit(0)

# 窗口最大高度（像素），以及拖到多小就不再缩小
WINDOW_MAX_H = 820
WINDOW_MIN = 180
APP_ICON = os.path.expanduser("~/Applications/Scrcpy-IOS.app/Contents/Resources/AppIcon.png")

# 按键名 -> (HID usage_page, usage_code)
BUTTONS = {
    "home": (0x0C, 0x40),
    "lock": (0x0C, 0x30),
    "volume_up": (0x0C, 0xE9),
    "volume_down": (0x0C, 0xEA),
}

STATE_DOWN, STATE_UP = 1, 2  # HID 按键状态：按下 / 抬起

logger = logging.getLogger("ios_mirror")

# 方向键、退格、回车和修饰键没有字符，按物理键位对应 HID
_SPECIAL_KEYS = {}


def _fill_special_keys():
    """pygame 初始化之后才能读到键值，所以延迟填表。"""
    if _SPECIAL_KEYS:
        return
    _SPECIAL_KEYS.update({
        pygame.K_BACKSPACE: KEY_BACKSPACE,
        pygame.K_RETURN: KEY_ENTER,
        pygame.K_KP_ENTER: KEY_ENTER,
        pygame.K_TAB: KEY_TAB,
        pygame.K_SPACE: KEY_SPACE,
        pygame.K_UP: KEY_UP,
        pygame.K_DOWN: KEY_DOWN,
        pygame.K_LEFT: KEY_LEFT,
        pygame.K_RIGHT: KEY_RIGHT,
        pygame.K_LSHIFT: KEY_LEFT_SHIFT,
        pygame.K_RSHIFT: KEY_RIGHT_SHIFT,
        pygame.K_LCTRL: KEY_LEFT_CTRL,
        pygame.K_RCTRL: KEY_RIGHT_CTRL,
        pygame.K_LALT: KEY_LEFT_ALT,
        pygame.K_RALT: KEY_RIGHT_ALT,
        pygame.K_LMETA: KEY_LEFT_GUI,
        pygame.K_RMETA: KEY_RIGHT_GUI,
    })


def key_action(key, mods, text):
    """把一次按键分成退出、Command 快捷键，或要发给手机的键位。

    返回 ("quit", ())、("button", (名字,))、("type", (键位, 是否另加 Shift))、("ignore", ())。
    """
    _fill_special_keys()
    if key == pygame.K_ESCAPE:
        return "quit", ()
    # Command 按住才走原来的手机按键，否则这些键就是普通输入
    if mods & pygame.KMOD_META:
        if key == pygame.K_q:
            return "quit", ()
        if key == pygame.K_h:
            return "button", ("home",)
        if key == pygame.K_l:
            return "button", ("lock",)
        if key in (pygame.K_UP, pygame.K_EQUALS):
            return "button", ("volume_up",)
        if key in (pygame.K_DOWN, pygame.K_MINUS):
            return "button", ("volume_down",)
    special = _SPECIAL_KEYS.get(key)
    if special is not None:
        return "type", (special, False)
    ch = text or ""
    if len(ch) == 1 and ch in ASCII_TO_HID:
        usage, needs_shift = ASCII_TO_HID[ch]
        return "type", (usage, needs_shift)
    if pygame.K_a <= key <= pygame.K_z:
        return "type", (KEY_A + (key - pygame.K_a), False)
    if pygame.K_1 <= key <= pygame.K_9:
        return "type", (KEY_1 + (key - pygame.K_1), False)
    if key == pygame.K_0:
        return "type", (KEY_0, False)
    return "ignore", ()


def apply_dock_icon():
    """进程刚启动就换成苹果图标，不等到窗口打开。"""
    try:
        from AppKit import NSApplication, NSBundle, NSImage
        bundle = NSBundle.mainBundle()
        info = bundle.localizedInfoDictionary() or bundle.infoDictionary()
        if info is not None:
            info["CFBundleName"] = WINDOW_TITLE
            info["CFBundleDisplayName"] = WINDOW_TITLE
        if os.path.isfile(APP_ICON):
            image = NSImage.alloc().initWithContentsOfFile_(APP_ICON)
            if image is not None:
                NSApplication.sharedApplication().setApplicationIconImage_(image)
    except Exception as exc:
        logger.info("程序坞图标未换上: %s", exc)


apply_dock_icon()


class MirrorApp:
    """投屏窗口：后台接收视频，主线程显示画面并发送触控。"""

    def __init__(self):
        self.loop = None
        self.hid = None
        self.rsd = None
        self.tunnel = None
        self.udid = None
        self.capture = None
        self.scale = 1.0
        self.display_id = 1
        self.device_w = 0
        self.device_h = 0
        self.view = pygame.Rect(0, 0, 1, 1)
        self.frame_surface = None
        self.frame_image = None
        self.screen = None
        self.redraw = False
        self.quit_requested = False
        self._closed = False
        self._quitting = False
        self.dragging = False
        self.drag_edge = DIGITIZER_EDGE_NONE
        self.last_send = 0.0
        self.frame = None
        self.frame_event = threading.Event()
        self.video_w = 0
        self.video_h = 0
        self.transcoder = None
        self._refresh_pending = False
        self._video_tasks = []
        self._video_svc = None
        self._video_transport = None
        self._local_ssrc = 0
        self._remote_ssrc = 0
        self._rtcp_dest = None
        self._rtp_highest_seq = 0
        self._keyboard = None
        self._kb_id = None
        self._kb_failed = False
        self._kb_lock = None
        self._held_keys = {}
        self._scroll_q = None
        self._scroll_down = False
        self._unplugged = False
        self._released_once = False
        self._busy_logged = False
        self._status = "正在连接画面"
        self._font = None
        self._has_picture = False
        self._scale_target = (1, 1)
        self._scaled_lock = threading.Lock()
        self._scaled_bytes = None
        self._scaled_size = (0, 0)
        self._scaled_ready = False
        self._quit_once = threading.Lock()

    def run(self):
        """入口：建连 -> 挂载开发者镜像 -> 开窗口。"""
        self.ready = threading.Event()
        self.connect_error = None
        # 网络事件循环放在后台线程：建连完成后继续运行，负责执行触控和收视频
        th = threading.Thread(target=self.net_loop_thread, daemon=True)
        th.start()
        self.ready.wait()
        if self.connect_error is not None:
            raise self.connect_error
        self.start_window()

    def net_loop_thread(self):
        """后台线程：运行网络事件循环，直到主线程调用 stop。"""
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self.async_connect())
        except Exception as e:
            self.connect_error = e
            self.ready.set()
            return
        self.ready.set()
        try:
            self.loop.run_forever()
        finally:
            self.loop.close()

    async def async_connect(self):
        """建连：USB 隧道 -> 挂载镜像 -> 取屏幕尺寸。"""
        lockdown = await create_using_usbmux()
        product_version = lockdown.product_version
        device_name = lockdown.display_name or "iPhone"
        self.udid = lockdown.udid or lockdown.identifier
        logger.info("已连接设备: %s (iOS %s)", device_name, product_version)
        await lockdown.close()
        # iOS 27 的开发者镜像只能走隧道安装，所以先开隧道再挂载
        self.tunnel = UserspaceRsdTunnel(autopair=True)
        self.rsd = await self.tunnel.aopen()
        logger.info("USB 隧道已建立")
        try:
            await auto_mount(self.rsd)
            logger.info("开发者镜像已挂载")
        except AlreadyMountedError:
            logger.info("开发者镜像已存在，无需重复挂载")
        # 挂载前的隧道握手里还没有开发者服务，关掉重开才能看到它们
        display = await self._load_display_info()
        logger.info("屏幕信息: %s", display)
        self.pick_display(display)
        self.hid = IndigoHIDService(self.rsd)
        await self.hid.connect()
        logger.info("触控通道已建立")

    async def _load_display_info(self):
        """读屏幕信息。镜像刚挂上时旧握手里还没有开发者服务，就关掉隧道重开。"""
        last_error = None
        for attempt in range(6):
            try:
                async with DeviceInfoService(self.rsd) as info:
                    return await info.get_display_info()
            except DeveloperDiskImageServiceError as exc:
                last_error = exc
                logger.info("开发者服务还没就绪，重新握手 (%d/6)", attempt + 1)
                await self.tunnel.aclose()
                await asyncio.sleep(1.5)
                self.rsd = await self.tunnel.aopen()
        raise last_error

    def pick_display(self, display):
        """从设备返回的显示信息里取出主屏像素尺寸。无线屏尺寸为 0，跳过。"""
        displays = display.get("displays", [])
        chosen = None
        for item in displays:
            size = (item.get("currentMode") or {}).get("size") or []
            if len(size) == 2 and size[0] > 0 and size[1] > 0:
                chosen = item
                break
        if chosen is None:
            raise RuntimeError("设备没有返回可用的屏幕尺寸: %s" % display)
        size = chosen["currentMode"]["size"]
        self.device_w, self.device_h = int(size[0]), int(size[1])
        self.display_id = int(chosen.get("displayId", 1))

    def brand_dock(self):
        """窗口起来后再贴一次苹果图标，避免被窗口库换掉。"""
        apply_dock_icon()
        try:
            if os.path.isfile(APP_ICON):
                pygame.display.set_icon(pygame.image.load(APP_ICON))
        except Exception as exc:
            logger.info("窗口图标未换上: %s", exc)

    def install_quit_hook(self):
        """接住程序坞的「退出」。要在窗口创建之后装，否则系统把退出命令丢了。"""
        def on_signal(signum, frame):
            force_exit("已退出")

        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)
        try:
            from AppKit import NSApplication
            from Foundation import NSObject

            app = NSApplication.sharedApplication()
            # 启动器为了图标提前创建了 NSApp，SDL 就跳过退出事件注册。这里补上。
            app.finishLaunching()
            owner = self

            class QuitDelegate(NSObject):
                def applicationShouldTerminate_(self, sender):
                    owner.quit_app()
                    return 0

            self._quit_delegate = QuitDelegate.alloc().init()
            app.setDelegate_(self._quit_delegate)
            hook_native_quit()
            logger.info("系统退出已接上: %s", app.className())
        except Exception as exc:
            logger.info("退出菜单未接上: %s", exc)

    def claim_quit_hook(self):
        """窗口库有时会盖掉退出代理，每帧再装回去。"""
        delegate = getattr(self, "_quit_delegate", None)
        if delegate is None:
            return
        try:
            from AppKit import NSApplication
            app = NSApplication.sharedApplication()
            if app.delegate() is not delegate:
                app.setDelegate_(delegate)
        except Exception:
            pass

    def start_window(self):
        """打开窗口并进入事件循环。"""
        pygame.init()
        self.clock = pygame.time.Clock()
        self.scale = min(1.0, WINDOW_MAX_H / self.device_h)
        size = (max(1, int(self.device_w * self.scale)), max(1, int(self.device_h * self.scale)))
        # 高清窗口：Retina 上按物理像素画，避免系统再把画面拉糊
        self.screen = pygame.Window(WINDOW_TITLE, size, resizable=True, allow_high_dpi=True)
        self.screen.minimum_size = (WINDOW_MIN, WINDOW_MIN)
        self.win = self.screen.get_surface()
        self._win_size = size
        self.fit_view()
        self.brand_dock()
        self.install_quit_hook()
        # 视频和触控共用同一个网络事件循环
        self.submit(self.video_task())
        self.submit(self.watch_usb())
        # 不跟窗口线程绑在一起：窗口卡在上一帧时，这条线程照样能结束进程
        threading.Thread(target=self.watch_cable, name="cable-watch", daemon=True).start()
        # 缩放不占主线程，点退出时不用等这一帧做完
        self._scale_target = self.win.get_size()
        threading.Thread(target=self.scale_loop, name="scale-frame", daemon=True).start()
        logger.info("拔线检测已开启")
        self.event_loop()

    def on_video_frame(self, bgra):
        """解码线程回调：记下最新一帧，交给窗口线程显示。"""
        self.frame = bgra
        self.frame_event.set()

    def on_decode_error(self):
        """解码失败时，在网络线程上请求一个新的关键帧。"""
        if self.loop and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self._arm_refresh)

    def _arm_refresh(self):
        """标记等待关键帧，并请手机重发一帧完整画面。"""
        self._refresh_pending = True
        asyncio.create_task(self._send_pli())

    async def _send_pli(self):
        """向手机发 RTCP PLI，让编码器立刻出一帧关键帧。"""
        transport = self._video_transport
        dest = getattr(self, "_rtcp_dest", None)
        if transport is None or dest is None:
            return
        if not (self._local_ssrc and self._remote_ssrc):
            return
        try:
            await transport.sendto(rtcp_pli(self._local_ssrc, self._remote_ssrc), *dest)
        except OSError as exc:
            logger.info("请求关键帧失败: %s", exc)

    async def _rtcp_keepalive(self, transport):
        """每秒回一次接收报告，否则手机会在大约 25 秒后停掉视频。"""
        while True:
            await asyncio.sleep(1.0)
            dest = self._rtcp_dest
            if dest is None or not (self._local_ssrc and self._remote_ssrc):
                continue
            try:
                packet = rtcp_receiver_report(self._local_ssrc, self._remote_ssrc, self._rtp_highest_seq)
                await transport.sendto(packet + rtcp_sdes(self._local_ssrc), *dest)
            except OSError as exc:
                logger.info("视频保活失败: %s", exc)
                return

    async def video_task(self):
        """拉起 HEVC 视频流。手机还占着相机时，每秒再要一次，直到放开。"""
        svc = DisplayService(self.rsd)
        await svc.connect()
        self._video_svc = svc
        while not self._quitting and not self._unplugged:
            started = await self._start_video_once(svc)
            if started is None:
                return
            if started:
                await self._recv_video(self._video_transport)
                return
            await asyncio.sleep(1.0)

    async def _start_video_once(self, svc):
        """请求一次画面。相机被占返回 False，下次再试。别的失败返回 None。"""
        if self._video_transport is not None:
            self._video_transport.close()
            self._video_transport = None
        transport, receiver_ip = open_media_receiver(svc, (8 * 1024 * 1024, 4 * 1024 * 1024))
        self._video_transport = transport
        sender_ip = self.rsd.service.address[0]
        try:
            answer = await svc.start_video_stream(
                receiver_ip=receiver_ip,
                receiver_port=transport.port,
                sender_ip=sender_ip,
                display_id=self.display_id,
                client_session_id=uuid.uuid4(),
            )
        except Exception as exc:
            transport.close()
            self._video_transport = None
            if is_media_in_use_error(exc):
                if not self._released_once:
                    self._released_once = True
                    self._status = "正在放开上一次投屏"
                    logger.info("上一次投屏还占着相机，正在放开")
                    try:
                        await asyncio.wait_for(DisplayService.stop_all_streams(self.rsd), timeout=1.0)
                    except Exception as stop_exc:
                        logger.info("放开投屏: %s", stop_exc)
                elif not self._busy_logged:
                    self._busy_logged = True
                    self._status = "请关掉手机上的相机、通话或录音"
                    logger.info("手机相机或麦克风仍被占用，关掉相机或通话后再看")
                return False
            logger.exception("启动视频流失败")
            return None
        cfg = answer.get("connection", {}).get("streamConfig", {})
        source_port = int(cfg.get("SourcePort", 0))
        self._local_ssrc = int(cfg.get("RemoteSSRC", 0))
        self._remote_ssrc = int(cfg.get("LocalSSRC", 0))
        self._rtcp_dest = (sender_ip, source_port) if source_port else None
        self._rtp_highest_seq = 0
        logger.info(
            "视频流已启动: %sx%s HEVC",
            int(cfg.get("CustomWidth", 0)),
            int(cfg.get("CustomHeight", 0)),
        )
        self._status = ""
        await self._open_keyboard()
        keep = asyncio.create_task(self._rtcp_keepalive(transport))
        self._video_tasks.append(keep)
        return True

    async def _recv_video(self, transport):
        """收 RTP，拼成一帧 HEVC，交给 VideoToolbox 解码。"""
        fu_buffer = bytearray()
        current_au = []
        last_seq = None
        au_corrupt = False
        au_is_key = False
        nals = []
        cached_vps = cached_sps = cached_pps = None
        frames = 0
        last_log = time.monotonic()
        while True:
            try:
                data = await transport.recv()
            except asyncio.CancelledError:
                return
            except Exception:
                # 线拔了之后收包会失败。记下，窗口线程马上退出进程
                self._unplugged = True
                logger.info("视频通道已断")
                return
            payload = rtp_payload(data)
            if payload is None:
                continue
            marker = (data[1] >> 7) & 1
            seq = int.from_bytes(data[2:4], "big")
            self._rtp_highest_seq = extend_sequence(self._rtp_highest_seq, seq)
            if last_seq is not None and seq != ((last_seq + 1) & 0xFFFF):
                fu_buffer.clear()
                au_corrupt = True
            if last_seq is None or ((seq - last_seq) & 0xFFFF) < 0x8000:
                last_seq = seq
            nals.clear()
            depacketize_hevc(payload, fu_buffer, nals)
            for nal in nals:
                if not nal:
                    continue
                nal_type = (nal[0] >> 1) & 0x3F
                if nal_type == _NAL_VPS:
                    cached_vps = bytes(nal)
                elif nal_type == _NAL_SPS:
                    cached_sps = bytes(nal)
                elif nal_type == _NAL_PPS:
                    cached_pps = bytes(nal)
                elif is_key_nal(nal_type):
                    au_is_key = True
                current_au.append(nal)
            if marker:
                if current_au and not au_corrupt:
                    if self._refresh_pending and au_is_key and self.transcoder is not None:
                        self.transcoder.close()
                        self.transcoder = None
                        self._refresh_pending = False
                    if (
                        self.transcoder is None
                        and au_is_key
                        and cached_vps is not None
                        and cached_sps is not None
                        and cached_pps is not None
                    ):
                        try:
                            self.transcoder = HevcToBgraTranscoder(
                                cached_vps,
                                cached_sps,
                                cached_pps,
                                on_frame=self.on_video_frame,
                                on_decode_error=self.on_decode_error,
                            )
                            self.video_w = self.transcoder.width
                            self.video_h = self.transcoder.height
                            logger.info("解码器已启动: %sx%s", self.video_w, self.video_h)
                        except Exception:
                            logger.exception("解码器启动失败")
                    if self.transcoder is not None and not self._refresh_pending:
                        annexb = b"".join(b"\x00\x00\x00\x01" + nal for nal in current_au)
                        self.transcoder.feed(annexb)
                        frames += 1
                current_au = []
                au_is_key = False
                au_corrupt = False
            now = time.monotonic()
            if now - last_log >= 10.0:
                if frames == 0:
                    logger.info("这 10 秒没有收到画面")
                frames = 0
                last_log = now

    def fit_view(self):
        """点击区域按窗口逻辑尺寸算，铺满，不留黑边。"""
        win_w, win_h = self.screen.size
        self.view = pygame.Rect(0, 0, max(int(win_w), 1), max(int(win_h), 1))

    def scale_loop(self):
        """后台缩放。主线程只贴已经缩好的图，点退出不用等这一帧。"""
        while not self._quitting:
            if not self.frame_event.wait(0.2):
                continue
            self.frame_event.clear()
            target = self._scale_target
            try:
                raw = scale_bgra(
                    self.frame, self.video_w, self.video_h, self.device_w, self.device_h, target
                )
            except Exception as exc:
                logger.info("缩放画面失败: %s", exc)
                continue
            if raw is None:
                continue
            with self._scaled_lock:
                self._scaled_bytes = raw
                self._scaled_size = target
                self._scaled_ready = True
            if self._scale_target != target:
                self.frame_event.set()

    def show_frame(self):
        """把后台缩好的画面贴到窗口。这里不做缩放。"""
        if self.screen is None:
            return
        self.win = self.screen.get_surface()
        self.fit_view()
        target = self.win.get_size()
        if target != self._scale_target:
            self._scale_target = target
            self.frame_event.set()
        with self._scaled_lock:
            if not self._scaled_ready or self._scaled_size != target:
                # 已经有画面就留着，不要再用提示文字盖住
                if not self._has_picture:
                    self.paint_status()
                return
            raw = self._scaled_bytes
            size = self._scaled_size
            self._scaled_ready = False
            self._has_picture = True
            self._status = ""
        surface = pygame.image.frombuffer(raw, size, "BGRA").copy()
        self.win.blit(surface, (0, 0))
        self.screen.flip()

    def paint_status(self):
        """还没有画面时，在黑窗口上写明正在等什么。"""
        if self.screen is None or not self._status:
            return
        self.win.fill((0, 0, 0))
        if self._font is None:
            # 系统字体名对不上，方块字就是这么来的。直接用这份中文字体文件
            self._font = pygame.font.Font("/System/Library/Fonts/Hiragino Sans GB.ttc", 22)
        text = self._font.render(self._status, True, (240, 240, 240))
        rect = text.get_rect(center=(self.win.get_width() // 2, self.win.get_height() // 2))
        self.win.blit(text, rect)
        self.screen.flip()

    def to_device(self, pos):
        """窗口坐标 -> 屏幕比例 (0..1)，按画面实际画出的区域换算。"""
        if self.view.width <= 0 or self.view.height <= 0:
            return 0.5, 0.5
        x = (pos[0] - self.view.x) / self.view.width
        y = (pos[1] - self.view.y) / self.view.height
        return min(max(x, 0.0), 1.0), min(max(y, 0.0), 1.0)

    def edge_of(self, y):
        """按下点靠近顶边或底边时，返回对应的边缘手势标记。"""
        if y <= EDGE_THRESHOLD:
            return DIGITIZER_EDGE_TOP
        if y >= 1.0 - EDGE_THRESHOLD:
            return DIGITIZER_EDGE_BOTTOM
        return DIGITIZER_EDGE_NONE

    def submit(self, coro):
        """从主线程把协程交给网络事件循环执行。"""
        if self.loop and not self.loop.is_closed():
            asyncio.run_coroutine_threadsafe(coro, self.loop)

    def on_wheel(self, event):
        """滚轮每一格在鼠标位置合成一段竖向拖动。左键正在拖时这一格丢掉。"""
        if self.dragging or self.view is None or not self.view.collidepoint(pygame.mouse.get_pos()):
            return
        wheel_y = getattr(event, "precise_y", 0) or getattr(event, "y", 0) or 0
        delta = wheel_finger_delta(wheel_y)
        if abs(delta) < 0.004:
            return
        x, y = self.to_device(pygame.mouse.get_pos())
        self.submit(self._push_scroll(x, y, delta))

    async def _push_scroll(self, x, y, delta):
        """把一格滚轮放进队列。连续滚轮共用一根手指，停一下再抬起。"""
        if self._scroll_q is None:
            self._scroll_q = asyncio.Queue()
            asyncio.create_task(self._scroll_worker())
        await self._scroll_q.put((x, y, delta))

    async def _scroll_worker(self):
        """按队列把滚轮收成按下、移动、松开。"""
        while True:
            x, y, delta = await self._scroll_q.get()
            if self.dragging or self.hid is None:
                continue
            y = min(max(y, 0.0), 1.0)
            self._scroll_down = True
            try:
                await self.hid.send_digitizer(x, y, DIGITIZER_EVENT_START, edge=DIGITIZER_EDGE_NONE)
                while True:
                    y = await self._glide(x, y, delta)
                    if self.dragging or self.hid is None:
                        break
                    extra = 0.0
                    while True:
                        try:
                            x2, _mouse_y, piece = self._scroll_q.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                        x = min(max(x2, 0.0), 1.0)
                        extra += piece
                    if extra:
                        delta = extra
                        continue
                    try:
                        x2, _mouse_y, delta = await asyncio.wait_for(self._scroll_q.get(), 0.05)
                    except asyncio.TimeoutError:
                        break
                    x = min(max(x2, 0.0), 1.0)
            except Exception as exc:
                logger.info("滚轮滑动失败: %s", exc)
            finally:
                self._scroll_down = False
                if self.hid is not None:
                    try:
                        await self.hid.send_digitizer(x, y, DIGITIZER_EVENT_END, edge=DIGITIZER_EDGE_NONE)
                    except Exception as exc:
                        logger.info("滚轮抬手失败: %s", exc)

    async def _glide(self, x, y, delta):
        """把这一格的位移拆成几步，让手机认出是滑动而不是点击。"""
        step = delta / 5
        for _ in range(5):
            if self.dragging or self.hid is None:
                return y
            y = min(max(y + step, 0.0), 1.0)
            await self.hid.send_digitizer(x, y, DIGITIZER_EVENT_POSITION, edge=DIGITIZER_EDGE_NONE)
            await asyncio.sleep(0.01)
        return y

    def send_touch(self, x, y, event_type, edge):
        """发送一个触控点，并按固定间隔节流。"""
        now = time.monotonic()
        if event_type == DIGITIZER_EVENT_POSITION and now - self.last_send < SEND_GAP:
            return
        self.last_send = now
        x = min(max(x, 0.0), 1.0)
        y = min(max(y, 0.0), 1.0)
        self.submit(self.hid.send_digitizer(x, y, event_type, edge=edge))

    def press_button(self, name):
        """按一下手机按键（回桌面、锁屏、音量）。"""
        usage_page, usage_code = BUTTONS[name]
        self.submit(self.press_button_task(usage_page, usage_code))

    async def press_button_task(self, usage_page, usage_code):
        """按键的按下和抬起。按住过久会被识别为长按（锁屏键会唤起 Siri），所以固定 0.05 秒。"""
        await self.hid.send_button(usage_page, usage_code, STATE_DOWN)
        await asyncio.sleep(0.05)
        await self.hid.send_button(usage_page, usage_code, STATE_UP)

    async def _open_keyboard(self):
        """视频流已经开着时，向手机注册一把虚拟键盘。失败不影响画面和触控。"""
        if self._kb_id is not None or self._kb_failed or self.rsd is None:
            return
        if self._kb_lock is None:
            self._kb_lock = asyncio.Lock()
        async with self._kb_lock:
            if self._kb_id is not None or self._kb_failed:
                return
            try:
                if self._keyboard is None:
                    keyboard = UniversalHIDServiceService(self.rsd)
                    await keyboard.connect()
                    self._keyboard = keyboard
                self._kb_id = await self._keyboard.create_keyboard_service()
                logger.info("虚拟键盘已注册")
            except Exception as exc:
                self._kb_failed = True
                logger.info("虚拟键盘未就绪: %s", exc)

    def begin_key(self, pygame_key, usage, pin_shift):
        """记下这个键，并把当前按住的全部键位发给手机。"""
        if pygame_key in self._held_keys:
            return
        owned = [usage]
        held_now = {item for group in self._held_keys.values() for item in group}
        if pin_shift and KEY_LEFT_SHIFT not in held_now and KEY_RIGHT_SHIFT not in held_now:
            owned.insert(0, KEY_LEFT_SHIFT)
        self._held_keys[pygame_key] = tuple(owned)
        self._flush_keys()

    def end_key(self, pygame_key):
        """松开一个键，重发剩下还按着的键位。"""
        if pygame_key not in self._held_keys:
            return
        del self._held_keys[pygame_key]
        self._flush_keys()

    def _flush_keys(self):
        """把当前按住的键位合成一份报告。空表示全部松开。"""
        seen = []
        for group in self._held_keys.values():
            for usage in group:
                if usage not in seen:
                    seen.append(usage)
        self.submit(self._send_keys(tuple(seen)))

    async def _send_keys(self, usages):
        """把一份完整的按键报告发给虚拟键盘。"""
        await self._open_keyboard()
        if self._keyboard is None or self._kb_id is None or self._kb_lock is None:
            return
        async with self._kb_lock:
            try:
                await self._keyboard.send_keyboard(self._kb_id, usages)
            except Exception as exc:
                logger.info("发送按键失败: %s", exc)

    def watch_cable(self):
        """后台盯着线。窗口线程卡住时，这里照样结束进程。"""
        while not self._quitting:
            if session_dead(self._unplugged, self.tunnel):
                force_exit("线已拔出，退出")
            time.sleep(0.2)

    async def watch_usb(self):
        """向 usbmux 确认这台手机还在。线拔了它会从列表里消失。"""
        if not self.udid:
            return
        try:
            devices = await list_devices()
            if not any(device.matches_udid(self.udid) for device in devices):
                logger.info("拔线检测没在 USB 上看到这台手机，改看隧道")
                return
            gone = await wait_for_device_detach(self.udid)
        except Exception as exc:
            logger.info("拔线检测中断: %s", exc)
            return
        if gone:
            self._unplugged = True
            logger.info("USB 上已经没有这台手机")

    def event_loop(self):
        """主线程：处理鼠标和键盘事件。"""
        running = True
        while running and not self.quit_requested:
            self.claim_quit_hook()
            # 线一拔就结束进程，程序坞才能再点开。不再等手机回话
            if session_dead(self._unplugged, self.tunnel):
                force_exit("线已拔出，退出")
            for event in pygame.event.get():
                if is_user_quit(event.type):
                    self.quit_app()
                elif event.type == pygame.VIDEORESIZE:
                    self._win_size = (max(int(event.w), WINDOW_MIN), max(int(event.h), WINDOW_MIN))
                    self.redraw = True
                    self.frame_event.set()
                elif event.type == pygame.KEYDOWN:
                    action, payload = key_action(event.key, event.mod, getattr(event, "unicode", ""))
                    if action == "quit":
                        self.quit_app()
                    elif action == "button":
                        self.press_button(payload[0])
                    elif action == "type":
                        usage, pin_shift = payload
                        self.begin_key(event.key, usage, pin_shift)
                elif event.type == pygame.KEYUP:
                    self.end_key(event.key)
                elif event.type == pygame.MOUSEWHEEL:
                    self.on_wheel(event)
                elif event.type == pygame.MOUSEBUTTONDOWN and event.button == 1:
                    if not self.view.collidepoint(event.pos):
                        continue
                    x, y = self.to_device(event.pos)
                    self.dragging = True
                    self.drag_edge = self.edge_of(y)
                    self.send_touch(x, y, DIGITIZER_EVENT_START, self.drag_edge)
                elif event.type == pygame.MOUSEMOTION and self.dragging:
                    x, y = self.to_device(event.pos)
                    self.send_touch(x, y, DIGITIZER_EVENT_POSITION, self.drag_edge)
                elif event.type == pygame.MOUSEBUTTONUP and event.button == 1 and self.dragging:
                    x, y = self.to_device(event.pos)
                    self.dragging = False
                    self.send_touch(x, y, DIGITIZER_EVENT_END, self.drag_edge)
                    self.drag_edge = DIGITIZER_EDGE_NONE
            self.show_frame()
            self.clock.tick(60)
        self.shutdown()

    def quit_app(self):
        """点退出就结束进程。放开上一次占用放到下次打开时再做。"""
        force_exit("已退出")

    def shutdown(self):
        """信号或循环结束时退出，和点关闭走同一条路。"""
        self.quit_app()

    async def async_close(self):
        """关闭视频、触控通道和隧道。"""
        for task in self._video_tasks:
            task.cancel()
        if self.transcoder is not None:
            self.transcoder.close()
            self.transcoder = None
        if self._video_transport is not None:
            self._video_transport.close()
        if self._video_svc is not None:
            try:
                await self._video_svc.stop_media_stream()
            except Exception as exc:
                logger.info("停止视频流: %s", exc)
            try:
                await self._video_svc.close()
            except Exception:
                pass
        if self._keyboard is not None and self._kb_id is not None:
            try:
                await self._keyboard.send_keyboard(self._kb_id, ())
            except Exception as exc:
                logger.info("松开键盘失败: %s", exc)
        if self._keyboard is not None:
            try:
                await self._keyboard.close()
            except Exception as exc:
                logger.info("关闭虚拟键盘失败: %s", exc)
        try:
            await self.hid.close()
        finally:
            await self.tunnel.aclose()


def main():
    """命令行入口。"""
    logging.basicConfig(level=logging.INFO, format=LOG_FMT)
    apply_dock_icon()
    app = MirrorApp()
    try:
        app.run()
    except KeyboardInterrupt:
        pass
    except Exception:
        logger.exception("运行出错")
        os.system(
            "osascript -e 'display alert \"Scrcpy-IOS 启动失败\" "
            "message \"详情在 个人目录/Library/Logs/Scrcpy-IOS.log\"'"
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
