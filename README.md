# Scrcpy-IOS

在 Mac 上把 iPhone 画面投到自己的窗口里，用鼠标点击和拖动。程序坞里的名字是 **Scrcpy-IOS**，双击就能开，不用打开 Xcode，也不用苹果自带的 iPhone 镜像。

手机可以保持解锁。画面走的是 iOS 27 的 HEVC 视频流，不是一张张截图。

## 支持的功能

- 实时画面：iOS 27 的 HEVC 视频，不是一张张截图。拖窗口边缘可以缩放
- 触摸：鼠标点击、拖动，对应手机上的手指。滚轮上下滑，方向和 Mac 自然滚动一致
- 系统手势：从画面顶边往下拖拉出通知，从底边往上拖回到桌面
- 打字：窗口里的字母、数字、空格、退格、回车会进手机当前输入框。Mac 输入法选出来的汉字不行
- 快捷键：按住 `Command` 再按 `H` 回桌面，`L` 锁屏，`↑` 或 `=` 音量加，`↓` 或 `-` 音量减。`Esc` 退出
- 手机可以保持解锁。不用打开 Xcode，也不用苹果自带的 iPhone 镜像

## 需要什么

- Mac
- 用数据线连着的 iPhone，系统是 **iOS 27 或更高**。iOS 26 没有这条视频流，这个工具打不开画面
- Python 3.12。系统自带的 Python 3.9 跑不了

手机正在用相机或麦克风时，系统可能不让投屏，先把前台的相机、通话关掉。

## 这台电脑上怎么开

程序坞里双击 **Scrcpy-IOS**。窗口出来之前会连一下手机，稍等几秒。

日志在 `~/Library/Logs/Scrcpy-IOS.log`。已经有一个在跑时，再双击不会开第二份。

## 从源码跑

虚拟环境没有放进仓库，克隆之后要自己装一次：

```bash
cd ios-mirror
python3.12 -m venv .venv
./.venv/bin/pip install pymobiledevice3 pygame-ce pillow pyobjc-framework-Cocoa
./.venv/bin/python ios_mirror.py
```

## 仓库里有什么

| 文件 | 作用 |
| --- | --- |
| `ios_mirror.py` | 投屏窗口。连手机、收视频、触摸、打字 |
| `scrcpy_ios_launcher.c` | 程序坞图标对应的启动程序，避免打开后图标变成 Python |
| `start.command` | 双击时打开已经装好的 Scrcpy-IOS |

`scrcpy_ios_launcher.c` 和 `start.command` 里写的是这台 Mac 的路径。换一台电脑要先改路径，再编译启动程序。投屏逻辑都在 `ios_mirror.py` 里。
