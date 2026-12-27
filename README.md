# 二游畅销榜

从 GitHub 下载源码后，先按下方步骤配置环境和数据源。已有 Windows 本地启动器的用户也可双击 `启动二游流水榜.bat`。终端会打印实际监听的本机地址。再次启动时会复用相同模式下的实例。

## 环境

使用 Python 3.11 或 3.12。实时更新和完整静态构建还需要 Node.js、项目原有的数据源脚本及其依赖文件。迁移到另一台电脑后，在项目目录运行以下 PowerShell 命令创建独立环境。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

凭据从环境变量 `QIMAI_COOKIE` 或项目目录下的 `cookie.txt` 读取。请勿将凭据写入代码、静态站点或发布包。

## 本地使用

| 用途 | PowerShell 命令 |
| --- | --- |
| 打开榜单 | `.\.venv\Scripts\python.exe serve.py` |
| 只看已有快照，关闭联网刷新 | `.\.venv\Scripts\python.exe serve.py --offline` |
| 启动本地测试服务 | `.\.venv\Scripts\python.exe serve.py --offline --no-browser` |
| 同步静态页面和图片，保留原始数据 | `.\.venv\Scripts\python.exe static_build.py --frontend-only` |
| 从数据源完整构建到独立输出目录 | `.\.venv\Scripts\python.exe static_build.py dist_preview` |
| 预览静态站点 | `.\.venv\Scripts\python.exe -m http.server 8787 --bind 127.0.0.1 --directory dist_static` |

本地服务默认从 8788 端口开始寻找空闲端口。设置 `PORT` 会让普通服务按云端模式监听所有网卡。离线模式始终绑定本机。按 Ctrl+C 关闭当前服务。

榜单优先使用 `live_cache.json` 和 `dist_static/data.json` 中较新的有效快照。两者收录的游戏数量可能不同。页面按北京时间显示榜单抓取时间，历史图表以各自趋势文件的日期为准。缺少小时文件时，离线页面会提示无数据。完整构建才会从数据源生成小时记录。

## 修改与验证

- 修改根目录 `index.html` 和 `up_timeline.json`，再同步静态页面。服务端会在启动后首次访问时生成并缓存页面，修改后重启本地服务。
- 静态站点通过 HTTP 访问，发布目录仅使用 `dist_static` 或指定的构建输出目录。完整构建先在临时目录运行，成功后逐个替换趋势文件，最后替换榜单。
- `refresh_once.py`、`refresh_daemon.py` 和 `cloud_refresh_loop.py` 用于实际构建和上传，离线测试不需要运行这些脚本。

运行离线 Python 测试。外部数据和上传响应均使用模拟数据。

```powershell
.\.venv\Scripts\python.exe -W error -m unittest discover -v
```

浏览器检查需要 Node.js 和 Chromium 系浏览器。首次配置时运行 `npm install` 安装测试依赖。脚本会查找 Windows 常用安装位置的 Chrome 或 Edge，也可将环境变量 `CHROME_BIN` 设为浏览器可执行文件路径。先启动本地测试服务或静态预览，然后在另一终端运行对应命令。测试只允许本机地址，使用独立浏览器上下文，小时曲线使用模拟点位。

```powershell
node tests/browser.cjs http://127.0.0.1:8788/
node tests/browser.cjs http://127.0.0.1:8787/
```
