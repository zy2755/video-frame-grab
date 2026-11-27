# -*- coding: utf-8 -*-
"""
build_exe.py —— 用 PyInstaller 打包成单文件 exe

为什么用 Python 脚本调 PyInstaller 而不是直接在 .bat 里写命令：
bat 文件的编码是 GBK，里面写中文（比如 exe 名「抽帧小工具」）很容易乱码，
打出来的 exe 名字就成了问号。Python 处理 UTF-8 没有这个问题。

打包要点：
- --onefile   单个 exe，方便拷来拷去
- --windowed  不要控制台黑窗。代价是 print 全丢，所以程序里
              用 MessageBoxW 弹致命错误（见 app.py）
- --add-data  把 web/ 前端一起塞进去，运行时用 sys._MEIPASS 找
- 排除用不到的库，能少几十 MB
"""
import os
import sys

try:
    import PyInstaller.__main__ as pyi
except ImportError:
    print("没装 PyInstaller。先运行：py -m pip install pyinstaller")
    sys.exit(1)

ROOT = os.path.dirname(os.path.abspath(__file__))
os.chdir(ROOT)

APP_NAME = "抽帧小工具"

# ---------------------------------------------------------------
# 打包模式：onefile / onedir
#
# 实测（本机，火绒开启实时防护）：
#   onefile  启动到能用 = 8.2 秒
#   onedir   启动到能用 = 0.4 秒（差 20 倍）
#
# 原因：onefile 每次启动都要把 109 个文件（36MB）解压到一个随机命名的
# 新目录（%TEMP%\_MEIxxxxx），然后才轮到 Python 跑起来。杀软实时防护
# 会逐个扫描这 109 个新建文件，所以真实开销远大于纯磁盘复制（实测只
# 要 141ms）。而 onedir 的文件早就躺在那里了，系统缓存和杀软白名单
# 都能直接命中。
#
# 所以默认用 onedir。要用回单文件就传参数：py build_exe.py onefile
# ---------------------------------------------------------------
MODE = (sys.argv[1] if len(sys.argv) > 1 else "onedir").lower()
if MODE not in ("onefile", "onedir"):
    print(f"未知模式 {MODE}，可用：onefile / onedir")
    sys.exit(1)

args = [
    os.path.join(ROOT, "app.py"),
    "--onefile" if MODE == "onefile" else "--onedir",
    "--windowed",
    "--noconfirm",
    "--clean",
    "--name", APP_NAME,
    # 这里必须用绝对路径：--specpath 把 spec 放到了 build/ 下，
    # 而 --add-data 的相对路径是相对 spec 所在目录解析的，
    # 写 "web;web" 会变成 build\web 然后报找不到
    "--add-data", f"{os.path.join(ROOT, 'web')}{os.pathsep}web",
    "--distpath", os.path.join(ROOT, "dist"),
    "--workpath", os.path.join(ROOT, "build"),
    "--specpath", os.path.join(ROOT, "build"),
]

icon = os.path.join(ROOT, "assets", "icon.ico")
if os.path.exists(icon):
    args += ["--icon", icon]

# 这些库本项目完全不用，排除掉能显著减小体积、也避免误收
for mod in ("numpy", "cv2", "PIL", "matplotlib", "pandas", "scipy",
            "PyQt5", "PySide2", "PySide6", "pytest", "setuptools"):
    args += ["--exclude-module", mod]

# 注意：绝对不能排除 tkinter —— 选目录/选文件用的是它
# 备注：onefile 的解压只占启动时间里很小一块（实测约 0.3 秒），
# 真正拖慢启动的是单实例检测里的端口探测，已在 app.py 的 _find_running 修掉。
# 现在 onefile 启动约 1.0 秒，onedir 约 0.67 秒，差距小到可以忽略。
print("开始打包，第一次会比较慢（1~2 分钟）…\n")
pyi.run(args)

out = (os.path.join(ROOT, "dist", APP_NAME + ".exe") if MODE == "onefile"
       else os.path.join(ROOT, "dist", APP_NAME, APP_NAME + ".exe"))
if os.path.exists(out):
    if MODE == "onefile":
        size = os.path.getsize(out) / 1024 / 1024
        print(f"\n打包完成：{out}")
        print(f"体积：{size:.1f} MB（单文件）")
        print("\n启动约 1.0 秒。够用了，推荐这个。")
    else:
        total = sum(os.path.getsize(os.path.join(dp, f))
                    for dp, _, fs in os.walk(os.path.dirname(out)) for f in fs)
        print(f"\n打包完成：{out}")
        print(f"目录体积：{total / 1024 / 1024:.1f} MB")
        print("\n启动约 0.67 秒（比单文件快 0.33 秒）。"
              "整个文件夹要一起拷，exe 不能单独拿出去。")
else:
    print("\n打包似乎没有产出 exe，请检查上面的日志。")
    sys.exit(1)
