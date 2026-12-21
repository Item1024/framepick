# 映目个人作品库实施计划

在本机浏览指定目录，搜索演员和作品，并将网上的作品资料与本地副本合并显示。使用 Python 标准库、SQLite 和浏览器原生界面。

1. 在 `test_catalog.py` 写入扫描及匹配用例，再实现 `catalog.py`。用临时目录验证扫描、精确匹配、候选确认和离线硬盘保留。
2. 在 `test_providers.py` 写入来源契约测试，再实现 `providers.py`。按真实接口核对人物、片单、作品搜索、分页和鉴权错误。
3. 在 `test_app.py` 写入本机 HTTP 测试，再实现 `app.py`。验证目录操作、搜索、合并、凭据保存和文件打开边界。
4. 在 `static/` 完成中文界面，使用临时媒体库走查添加目录、搜索、筛选和来源设置。
5. 提供 `启动映目.cmd` 和使用说明，通过 `python -m unittest discover -v` 后从实际入口启动。

## Windows 桌面入口

验证阶段使用现有启动脚本和浏览器。需要先做桌面快捷入口时，可让 Windows 快捷方式指向启动脚本，点击后同时启动本机服务和页面。Edge 的网站应用可以提供独立窗口，但本机服务仍须先启动。

桌面版优先在现有 Python 进程中用 pywebview 的 WebView2 渲染器打开同一界面。窗口与本机服务由一个入口启动和关闭，继续使用同一份 SQLite 数据。打包后提供桌面快捷方式，不要求手动开命令行。发布前在普通 Windows 用户环境验证启动、重复打开、关闭、目录选择、外链和默认播放器。

- [Edge 网站应用与快捷方式](https://support.microsoft.com/en-US/edge/install-manage-or-uninstall-apps-in-microsoft-edge)
- [pywebview 的 Windows 渲染器](https://pywebview.flowrl.com/guide/web_engine.html) · [打包说明](https://pywebview.flowrl.com/guide/freezing.html)
