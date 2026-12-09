webimg
======

这是 sapic 图床（v2）的**网页抓图钩子**：在上传页填一个网页地址，服务端抓取页面里的
图片并直接存进你的默认相册。模块名 ``webimg``，扩展类型是**纯界面钩子**（``kind: ui``），
不参与上传/存储主流程。

- 钩子名（模块名）：``webimg``
- 发行包名：``sapic-webimg``
- 扩展类型：纯界面钩子（插槽 + 动作）
- 适用版本：sapic 2.x（Python >= 3.10）

功能
----

- 上传页底部新增「从网页抓图」面板（``upload.after`` 插槽，仅登录用户可见）
- 填页面地址 → 点「抓取并上传」，服务端解析 ``<img>`` / ``srcset`` / ``data-src`` /
  ``og:image`` / ``twitter:image`` / ``<link rel="image_src">``，去重后逐张下载入库
- 直接粘贴图片地址（响应头是 ``image/*``）时按单张上传
- 完成后自动刷新面板，列出最近 30 分钟抓取的图片与 ``/raw/<sha>`` 链接
- 图片标题统一加 ``[webimg] <页面地址>`` 前缀，便于在图片列表里筛选

安装
----

- 正式版本

    `$ pip install -U sapic-webimg`

- 本地开发

    `$ cd webimg && pip install -U .`

然后在 **后台管理 → 钩子插件** 里导入模块名 ``webimg``（或 ``POST /api/v2/hooks/import``），
安装后默认是**未启用**（``__state__ = "disabled"``），需要手动启用才会渲染插槽。

依赖：只用 Python 标准库，不需要额外安装包。

配置
----

后台「钩子插件 → 配置」里的四个字段：

- ``max_images``\ ：单次最多上传几张，默认 5，范围 1~20。站点设置
  ``upload_count_limit``（单次批次限制）更小时以站点为准
- ``time_budget``\ ：整个动作的时间预算，默认 40 秒，范围 5~55。用完后停止下载后续图片，
  因为容器里的 gunicorn ``timeout`` 是 60 秒，超了 worker 会被杀掉
- ``timeout``\ ：抓页面与下载单张图片的超时，默认 10 秒，范围 3~30
- ``user_agent``\ ：抓页面用的 User-Agent。默认浏览器 UA；被反爬拦截时改成站点放行的值

「检查出网」按钮（管理员可见）会抓一次 ``https://example.com``，用来确认服务器能访问外网。

行为与限制
----------

**站点策略会被重新执行**：动作里先判断站点上传开关，再逐张走核心的
``check_upload_limits``（后缀白名单 / 图片与视频大小）与 ``check_upload_quota``（账号配额），
被禁用上传的账号直接拒绝。抓来的图走核心 ``create_image``，因此元数据剥离、流处理器、
存储后端、默认相册、有效期都与普通上传一致。

**地址安全**：用户给的页面地址必须是域名（不允许 IP 字面量），每一跳都只解析一次并
把连接钉在校验过的地址上（防 DNS rebinding）；私网/环回/链路本地/保留地址一律拒绝；
最多跟随 3 次重定向；页面正文最多读 2MB。图片下载复用核心 ``download_image``，
同样的地址校验再做一遍。**因此内网页面（10.x、192.168.x、内网域名）抓不了**，这是有意的。

**抓不到的情况**：

- 防盗链站点：核心的图片下载入口没有自定义 ``Referer`` 的能力，返回 403 的图片会逐张跳过，
  汇总里计入失败数
- 需要登录/Cookie 的页面：本钩子不带任何站点凭据，只能抓公开页面
- 懒加载图片：页面里只有占位图时，只能抓到 ``data-src`` 这类属性里真实存在的地址
- SVG：站点后缀白名单默认不含 ``.svg``，会被核心拒绝并计入失败
- 图片地址是 HTTP 但站点只允许 HTTPS 之类的情况由核心的策略决定

**兼容性**：钩子按 sapic 2.x 的 ``sapic.libs.images`` 公开函数工作
（``create_image`` / ``download_image`` / ``check_upload_limits`` / ``check_upload_quota`` /
``uploads_enabled`` / ``fetch_limit_mb`` / ``fetch_proxy_allowed`` / ``resolve_expire_seconds``）。
宿主大版本升级后如果这些函数改名，需要同步更新本包。

回显与多 worker
---------------

插槽不依赖进程内缓存：「最近抓取」按 ``title`` 前缀 ``[webimg] `` 与 ``created_at``
直接查库，所以多 worker 部署下任意进程渲染的插槽看到的是同一批数据。超过 30 分钟的记录
请到「我的图片」里查看。

测试
----

.. code-block:: bash

    $ cd webimg && pytest -q

测试不联网：网络入口 ``webimg._open`` 与宿主 API 都在用例里打桩。若想在装了 sapic 源码的
环境里额外验证「清单与插槽节点能通过宿主的清洗器」，把 ``server/`` 加进 ``PYTHONPATH``：

.. code-block:: bash

    $ PYTHONPATH=../sapic/server pytest -q

许可证
------

Apache 2.0，见 ``LICENSE``。
