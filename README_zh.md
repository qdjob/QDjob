# 起点阅读自动化任务  

## 简介
本项目支持自动化完成起点的签到、激励任务、抽奖等日常操作，支持多用户和多种推送方式。每天50点章节卡，追一两本书不是问题。为避免恶意利用本程序，目前最大仅支持配置3个账号。

配置编辑器目前仅维护 **网页版（WebUI）**：在浏览器中完成全部配置，特别适合 Docker 部署与远程/手机访问。

> ⚠️ **重要通知**：桌面版 GUI（`QDjob_editor.exe` / `GUI.py`）自 **v1.4.3** 起不再维护，功能不再更新。请统一使用网页版 **WebUI**（`QDjob_editor_web.exe`）。

**您所有的账号数据均储存在本地，不会收集您的任何信息。**

## 主要功能
1. **主要实现的功能**  
   目前实现以下功能  
   - 手机验证码登录 (可使用随机生成设备，但可能触发账号风险并限制任务执行；推荐先准备真实设备)
   - 账号密码登录 (同上，推荐先选择真实设备并准备登录设备)
   - 真实设备管理 (从真机抓包数据一键导入设备指纹，登录时选用真实设备可降低风控；也支持从 HAR 抓包文件一键建号并导入凭据)
   - 自动签到（每日签到）
   - 激励视频任务 10点+10点+20点=40点章节卡
   - 额外章节卡任务 (额外3次小视频) 10点章节卡
   - 每日抽奖任务
   - 游戏中心任务
   - 每周自动兑换章节卡(仅周日执行本任务)
   - 阅读时长上报(支持配置每日任务和手动在 WebUI 中单次上报)
   - 章节卡信息推送(章节卡过期提醒)
   - 验证码处理(需要配置tokenid)

3. **多平台推送支持**  
   目前仅支持以下推送服务，如果有想要更多支持的推送服务，欢迎提issue。
   - 飞书群聊机器人(`webhookurl`, `secret`)，创建一个群，然后就可以为群内添加机器人
   - Server酱(`SCKEY`)
   - 企业微信推送
   - pushplus推送
   - Qmsg酱推送(`key`，可选 `group` 群号)，QQ 消息通知

4. **智能重试机制**  
   - 自动重试失败任务，默认最大重试3次（可配置重试次数）
   - 有一定概率遇到图形验证码，如果拥有tokenid，则会自动处理图形验证码，否则停止执行。

5. **完整日志系统**  
   - 支持按天分割日志
   - 可配置日志保留周期，默认是7天
   - 多级别日志记录（`DEBUG/INFO/ERROR`，默认`INFO`）

6. **自动处理验证码**
    - 通过补环境，算法加解密实现了tx的点选式验证码和滑块验证码的处理
    - 通过Yolo训练模型进行识别
    - 所有数据均在本地，远程仅做算法计算，服务器不会收集您的任何信息

7. **网页版配置编辑器（WebUI，推荐）**
    - 网页版：`QDjob_editor_web.exe`（单文件），浏览器访问，适合 Docker 与远程/手机配置，默认端口 `33989`
    - 网页版支持：概览（全局配置/访问口令）、用户管理（含「从 HAR 导入」一键建号）、真实设备（含抓包 curl 导入）、任务执行（手动执行 + 定时方案）、日志查看、关于
    - 后台常驻增强：单实例防多开、托盘图标丢失自动恢复、HTTP 服务看门狗、页面静态资源内存化（长时间运行不丢 CSS），并新增 `logs/webui.log` 运行日志
    - 在线更新：侧边栏「更新」页检查 GitHub Release，自动测速选择镜像，下载校验后替换程序并重启；默认每天自动检查更新（可在更新页关闭），发现正式版更新时在打开 WebUI 时显示红点与弹窗提示（每个版本只弹窗一次），预发布版不主动提示、可手动选择更新；Docker 容器内也可直接更新
    - **桌面版 GUI**：`QDjob_editor.exe` / `GUI.py` 自 **v1.4.3** 起不再维护，功能不再更新，仅保留历史代码，请使用 WebUI。

## 项目架构
```bash
📦 项目根目录
├── 📄 config.json               # 用户配置文件
├── 📄 README.md                 # 项目说明
├── 📄 usage.md                  # 使用方法说明
├── 📂 cookies                   # 用户cookies储存文件夹
│   └── 📄 username.json         # 用户cookies文件
├── 📂 QDjob                     # QDjob程序
│   ├── 🐍 Captcha.py            # 图形验证码处理模块
│   ├── 🐍 logger.py             # 日志模块
│   ├── 🐍 main.py               # 程序入口
│   ├── 🐍 push.py               # 推送服务模块
│   ├── 🐍 enctrypt_qidian.py    # 核心加密模块(不公开，避免项目寄掉)
│   └── 🐍 QDjob.py              # QDjob主体模块
└── 📂 QDjob_editor              # 配置编辑器（WebUI）
    ├── 🐍 webui.py              # 网页版(WebUI)启动入口
    ├── 🐍 GUI.py                # 旧版桌面 GUI（自 v1.4.3 起不再维护）
    ├── 📂 core                  # 配置/登录/加密/设备/日志等基础模块
    │   ├── 🐍 web_config.py
    │   ├── 🐍 device_manager.py
    │   ├── 🐍 Login.py          # 登录协议模块(不公开，避免被针对)
    │   ├── 🐍 enctrypt_qidian.py# 核心加密模块(不公开，避免项目寄掉)
    │   ├── 🐍 utils.py
    │   ├── 🐍 logger.py
    │   └── 🐍 captcha_verifier.py
    ├── 📂 runtime               # 进程/托盘/调度/服务看门狗
    │   ├── 🐍 instance.py       # 单实例锁/健康检查/HTTP 服务看门狗
    │   ├── 🐍 lifecycle.py      # 重启/打开浏览器/环境判断
    │   ├── 🐍 tray.py           # 系统托盘入口（失败自动重建）
    │   ├── 🐍 tray_win.py       # Windows 原生托盘（TaskbarCreated 自动恢复）
    │   ├── 🐍 scheduler.py      # 定时调度(进程内)
    │   ├── 🐍 run_manager.py    # 手动执行与日志读取
    │   └── 🐍 webui_log.py      # WebUI 运行日志 logs/webui.log
    ├── 📂 webapp                # Flask 页面/API/静态资源/在线更新
    │   ├── 🐍 web_editor.py     # 路由与 API
    │   ├── 🐍 web_service.py    # 业务复用层
    │   ├── 🐍 web_auth.py
    │   ├── 🐍 web_assets.py     # 静态资源/模板内存化（防长时间运行后丢 CSS）
    │   └── 🐍 update_manager.py # 检查更新/镜像测速/下载替换/重启
    ├── 📂 web_templates         # 网页版页面模板
    ├── 📂 web_static            # 网页版静态资源(css/js)
    ├── 📄 versions.json         # 软件版本表(version/versioncode/sdkversion)
    ├── 📄 login_data.json       # 模拟设备信息数据(不公开，避免被针对)
    └── 📂 template              # 旧版 GUI 验证码模板（不再维护）
        └── 📄 template.html     # 图形验证码渲染html
```

## 使用方法
[使用方法](https://github.com/JaniQuiz/QDjob/blob/main/usage.md)  

[网页版(WebUI)使用说明](./WEBUI.md)

[常见错误与解决方案](error_resolution.md)

 * 程序本体**免费使用**，仅自动过图形验证码功能需要获取tokenid(验证码指任务执行过程中的图形验证码，并非登录用到的手机验证码)  
 * 由于验证码的接口开发难度较大，且需要服务器支持，因此自动处理验证码并不免费，不过你仍然可以选择手动处理验证码。
 * 如何获取tokenid: 
    - [闲鱼](https://m.tb.cn/h.jHTf3v6?tk=Fn666kAeqS0)(手动发货，发货时间不定)
    - [我的网站](https://shop.janiquiz.dpdns.org)(自动发货)
 * 售后问题请进入下方的TG群组或者邮箱联系

### 配置日常运行  
请在完成了上面的配置后，选择以下任一方式实现每日自动托管运行。
1. **程序内定时（推荐，尤其是 Docker）**  
在网页版（WebUI）的「任务执行」页设置定时方案，支持图形化（每天/每周/每月/每隔N分钟/每隔N小时）与自定义 cron 表达式。  
该方式由程序自身在运行期间按计划执行，**需要程序保持运行**；Docker 容器保持运行即天然满足（建议加 `--restart unless-stopped`）。
2. **windows任务计划程序**  
若不想让程序常驻，可将`QDjob.exe`程序放入计划任务中，并设置计划任务执行时间。详细请自行搜索相关教程。  
3. **`ztasker`(不想常驻时推荐)**  
配合上一方案使用`ztasker`来配置每日执行，比任务计划程序更加稳定。点这里：[官网网址](https://www.everauto.net/cn/index.html)

## 关于`issue`
* 如果发现任何问题，欢迎在`issue`中提出来，在提`issue`时请将日志等级改为`DEBUG`，并在日志内容中包含你所遇到的问题。

## TODO
 *  添加更多推送服务
 *  自动更新cookies来保持登录状态
 ······

## Contact
[点此加入Telegram群组](https://t.me/+6xMW_7YK0o1jMDE1)  
联系邮箱：janiquiz@126.com

## 叠甲
    本项目为个人项目，仅供学习交流使用，请勿用于非法用途，请于下载后24小时内删除。
    如有侵权，请联系删除。


<div align="center">
  Made with ❤️ by <a href="https://github.com/qdjob">qdjob</a>
  <br>
  如果这个项目对你有帮助，请考虑给一个 ⭐️
</div>
























