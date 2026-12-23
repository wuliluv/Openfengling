# -*- coding: utf-8 -*-
"""build_config — 风聆上传器 Mac 版编译水印
========================================
移植自 Win 2.3.2 的 build_config 机制（scripts/build_config.py）。

作用：
  * 给可执行体一个固定的发布水印（BUILD_RELEASE_ID / BUILD_TIMESTAMP）。
  * 提供构建水印 BUILD_SIGNATURE —— license_guard 用它派生进程内 token 密钥，
    license_client 也会把它原样放进授权请求。正式包里本文件是明文 .py（没有
    PyArmor 或字节码加密），谁都读得到，所以它不是机密，绝不能当服务端认证用。
  * 提供硬编码的授权服务器地址 BUILD_API_URL —— license_client.license_api_url()
    会优先读这里，防止客户改 env / license_config.json 骗过校验。

⚠️ 注意：BUILD_API_URL 必须与真实授权服务器一致，否则会导致已激活用户校验失败。
        其它模块只能通过 channel_config 读取本文件，禁止再各自硬编码授权地址。
"""

# 固定发布水印（Mac 客户分发版）
BUILD_RELEASE_ID = "friend-win-5.0.3"

# 编译时间（UTC 时间戳）
BUILD_TIMESTAMP = 1797923458

# 构建水印种子：源码只保留不可用于正式发布的占位值；正式构建时由打包脚本
# 按渠道注入，真值不进入 Git，但会随包明文发出（不是机密，见文件头说明）。
BUILD_SIGNATURE = "1ea018e6d8061074601ce97591898370c4073413356dd1e7fcfcb34c81c5d51c"

# 硬编码授权服务器
BUILD_API_URL = "https://www.fenglingmusic.com/license"
BUILD_UPDATE_API_URL = "https://gnmusic.cn/fengling-updates/mac"

# 2026-10-07 商店公开详情页已发布 0.7.5，客户正常安装使用商店入口。
# 2.6 随包助手与商店同为 0.7.5，不再附带手动安装包与图解教程。
BUILD_BROWSER_HELPER_MODE = "store"

# Chrome Web Store 正式详情页。使用稳定英文 slug，Google 会自动跳转到中文商品页。
# 客户端只读取本配置，禁止在页面或脚本里硬编码猜测地址。
BUILD_BROWSER_HELPER_STORE_URL = "https://chromewebstore.google.com/detail/fengling-studio-login-helper/dmedfhdejdgipmeoepbnioakmmfhhgce"

# 公开客服入口。正式构建脚本按分发系列注入；空值时客户端只提供
# “复制诊断信息”和“导出完整报告”，不显示无效链接。
BUILD_CUSTOMER_SUPPORT_URL = ""

# 构建隔离身份。正式打包脚本按分发系列注入，客户界面与诊断报告不得展示。
BUILD_INSTALL_FAMILY = "90231ec73f4d487991ea45ad6fe4a2c6"
BUILD_DATA_SCOPE = "90231ec73f4d487991ea45ad6fe4a2c6"
BUILD_BUNDLE_ID = "com.fengling.studio.uploader.b90231"
BUILD_LEGACY_BUNDLE_IDS = ()
BUILD_RUNTIME_FINGERPRINT = "2d1ac4ad60ccd6c86fb976f9"
# 授权服务的不透明身份摘要。正式构建根据唯一授权端点注入，
# 客户端与 HTTPS 服务响应双向核对，防止误接另一套卡密库。
BUILD_AUTH_SERVICE_FINGERPRINT = "5a75fbd70bd1fe54f10a5acc5f1341fd"
BUILD_LEGACY_PORTS = ()

# 自动更新总开关：正式版必须为 False；体验版/内测版打包后在包内置 True，
# 使 start_update_check 直接返回，既不请求更新服务器，也不会被正式版覆盖。
BUILD_DISABLE_AUTO_UPDATE = True

# [2026-07-20 正式直切] 唯一上传策略固定在 fast_restore_mac 内部；
# 不再保留可误导维护者的构建开关，也不能由环境变量切回旧路径。
# [2026-07-20 端口固化] 默认监听端口：正式版 23940；体验版/测试包由构建脚本注入
# 其它端口（如 23950），避免与正式版同机并存时抢端口。JINYIN_PORT 环境变量仍优先。
BUILD_DEFAULT_PORT = 24040
