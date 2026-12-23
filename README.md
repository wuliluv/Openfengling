# Openfengling
没有经过字节码反编译或反混淆的[溜溜梅](https://www.liuliumei.com/ "溜溜梅")产出物
不知道这个作者是不是在使用[苏诺](https://www.suno.com/ "suno - Hear your vision like never before")的时候想疯狂上传**自己**的高品质音乐作品时被苏诺的版权检测直接一马当先拦下, 随后与[溜溜梅](https://www.liuliumei.com/ "溜溜梅")聊天产出了这么一坨没啥用的狗屎, 你继续[收费](https://zh.wikipedia.org/wiki/%E6%94%B6%E8%B2%BB/ "收费").

## 来源与提取方式

- 来源安装包：`fengling-studio-5.0.3-setup.exe`
- 安装包大小：73,970,453 字节
- 安装包 SHA-256：`4b9ea6d679fde5726b62c0e0023b55926345d646ad58fc6281a83e501afe6c86`
- 安装包格式：Inno Setup；用 `innoextract 1.10-dev` 解出安装负载。
- 应用本身是**随 CPython 3.12.10 运行时一起打包的明文 Python 项目**，`app\app.py` 和 `app\engine\*.py` 都是可读源码，没有经过字节码反编译或反混淆。

## 目录结构

```text
source_dump/
├─ README.md
├─ MANIFEST.sha256
└─ app/
   ├─ app.py                    # 桌面入口：pywebview 窗口、进程/端口与启动流程（2,264 行）
   ├─ fengling-edition.id       # 版本/实例标识
   ├─ fengling-install.json     # 安装版本元数据
   └─ engine/
      ├─ web_app.py             # 本地 HTTP 后端 + 内嵌前端主逻辑（约 726 KB）
      ├─ dev_backend.py         # 开发后端（约 221 KB）
      ├─ stem_*.py / *.js / *.css / *.html   # 分轨/伴奏分离模块及其独立面板 UI
      ├─ suno_*.py / *.js       # Suno 会话、上传、下载、曲库模块
      ├─ login_*.py             # 登录引导、探测与本地安全
      ├─ license_client.py      # 原版卡密/授权校验（未打补丁）
      ├─ license_guard.py       # 运行期授权检查点
      ├─ manual_upgrade.py / auto_updater.py # 升级逻辑
      ├─ browser-extension/     # 随包的浏览器扩展（MV3）
      ├─ evidence/              # 界面证据模板 JSON
      └─ vendor/pypinyin/       # 随包第三方依赖 pypinyin 0.55.0，原样保留，不属于第一方代码
```

## 规模

- 第一方文件：67 个（含配置、图标与扩展清单）
- 随包第三方 `pypinyin` 文件：88 个
- 总文件：155 个
- 第一方 Python：46 个文件，共 41,398 行
- 第一方前端 JS/CSS/HTML：2,413 行

## 完整性说明

- `app/engine/license_client.py` 取自原版安装负载，是**未修改的原版**。其 SHA-256：
  `dc3f6aea9784b73e070a1a9c77cbb1d3056eb7df2ca2cfd17a8e014cb1eafd1f`
- 所有 Python 文件均已通过 `ast.parse` 语法解析（87/87）。
- `MANIFEST.sha256` 记录本目录 `app/` 下全部 155 个文件的 SHA-256，可用 `sha256sum -c MANIFEST.sha256` 校验。
- 此目录是原版源码留档；已破解的可运行版本在上一层的 `build/FenglingStudio-Cracked` 与 `out/` 中，两者互不覆盖。

## 未纳入的文件

CPython 解释器、第三方 site-packages、ffmpeg/ffprobe、AV 编解码 DLL、应用图标和许可证文本属于运行库或资源文件，没有混进源码目录。

## 价目表(2612223)

<img width="1203" height="349" alt="image" src="https://github.com/user-attachments/assets/33f600df-7b10-4754-9a14-6409bba933de" />
授权
授权价格
下载免费，使用需要授权激活；一个卡密绑定一台电脑。
天卡¥5
1天
周卡¥14.9
7天
月卡¥49
30天
加送 2 样
季卡¥129
90天
年卡¥399
365天

