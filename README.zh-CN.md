# Local Photo Search · Windows 本地 AI 照片搜索与查重

[![最新版本](https://img.shields.io/github/v/release/zkwi/local-photo-search)](https://github.com/zkwi/local-photo-search/releases/latest)
[![CI](https://github.com/zkwi/local-photo-search/actions/workflows/ci.yml/badge.svg)](https://github.com/zkwi/local-photo-search/actions/workflows/ci.yml)
![平台：Windows 10/11](https://img.shields.io/badge/platform-Windows%2010%2F11-0078D6)
![模型：EmbeddingGemma 2](https://img.shields.io/badge/model-EmbeddingGemma%202-4285F4)
[![许可证：MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

[English](README.md) | 简体中文

**Local Photo Search（照片搜索）** 是一款免费开源的 Windows 离线搜图工具。可以用一句话搜索电脑、移动硬盘和 NAS 里的照片，也可以粘贴图片找原图，或把重复照片放在一起比较。

试试输入“海边的日落”或“2025年5月 生日蛋糕”。[Google 的 EmbeddingGemma 2](https://huggingface.co/google/embeddinggemma-2) 在电脑上运行，首次配置完成后即可离线搜索，无需注册，照片不会上传。

**[下载 Windows 10/11 64 位版](https://github.com/zkwi/local-photo-search/releases/latest)** · [安装步骤](#下载与运行) · [系统要求](#系统要求) · [常见问题](#常见问题) · [更新记录](CHANGELOG.md)

![在 Local Photo Search 中输入“湖光山色”后找到的本地照片](docs/screenshot-zh-CN.webp)

## 下载与运行

1. 从[最新版本](https://github.com/zkwi/local-photo-search/releases/latest)下载 `LocalPhotoSearch-<版本>-windows-x64.zip`。
2. 解压到普通文件夹，例如 `D:\Apps` 或个人文件夹（不要放在 `Program Files`，那里不能写入）。
3. 双击 **Local Photo Search.exe**。国内网络首次启动请改为双击 **Start with China mirrors.cmd**。
4. 把照片文件夹拖进窗口，或在“图库设置”中添加。首批照片入库后就可以开始搜索。

首次启动会自动准备好一切：先下载 Python 和 PyTorch（约 3 GB），再下载 EmbeddingGemma 2 模型（约 1.5 GB），全程显示进度。只需这一次，我们实测约 6 分钟；下载模型期间就可以先添加照片文件夹。
之后再打开，约 2 秒就能浏览照片，约 15 秒就能搜索。

程序没有代码签名，Windows 可能提示“Windows 已保护你的电脑”，点 **更多信息 → 仍要运行** 即可。

**升级**：关掉程序，把新版 zip 解压到原来的位置并覆盖旧文件。索引、设置和 Python 环境都会保留；新版需要的 Python 组件有变化时，首次启动会自动更新。

## 能做什么

### 以文搜图，按画面和日期找照片

用中文、英文等模型支持的语言描述场景、物体或颜色。结果按画面相关度排序，还可以只看照片或截图。

- 输入 **“2025年5月 海边”**，找当年 5 月在海边拍的照片。
- 输入 **“最近一个月 猫”**，只找近期拍的猫。
- 只输入 **“2025年5月”**，按拍摄时间浏览整个月的照片。

### 本地以图搜图，找原图和相似照片

把图片拖进窗口、按 Ctrl+V 粘贴，或点搜索框里的图片按钮选文件。比如把微信里收到的压缩图粘贴进来，就能在自己的图库里找原图。“同一张”表示画面非常接近。要确认文件内容是否完全一致，请打开“重复照片”。

### 查找重复照片，对比相似图和连拍

按组查看完全相同的文件、缩小或调色后的照片和连拍。对比分辨率、文件大小和所在文件夹，再决定保留哪一张。“完全相同”会核对原文件内容，截图也只有文件内容相同时才算重复。点“在文件夹中显示”后可在资源管理器里自行处理，程序不会删除照片。

![重复照片按组显示，标出建议保留的照片和其他副本](docs/duplicates-zh-CN.webp)

### 浏览和整理图库

- **图库支持** JPEG、PNG、WebP、BMP、HEIC/HEIF 和 JPEG XL（`.jxl`）。启动时自动发现文件变化，首次建库时边处理边显示。
- 点击月份或打开“看当天的照片”，即可**按月或按天浏览**。连拍和重复照片在列表中折叠显示，预览时可以逐张查看，也能从任意一张照片出发找相似图。
- **预览时**可以点击或按 Ctrl+滚轮放大原图，播放幻灯片、切换全屏、按 `X` 勾选或按 Ctrl+C 复制图片。右键照片可查看更多操作。
- **批量整理时**，用 Ctrl/Shift+点击或 Ctrl+A 多选，可复制路径、在资源管理器中显示或导出副本，原图留在原处。
- **界面语言**支持简体中文和英文，默认跟随系统。按 `?` 查看快捷键。

## 为什么用 EmbeddingGemma 2

以文搜图需要一个能把照片和句子放进同一个向量空间的模型。很多工具用 CLIP，这里选用 Google 的 EmbeddingGemma 2，因为它：

- **一个多模态模型同时编码图片和文字**，一句话可以直接和每张照片比较；
- **支持多语言**，中文搜索和英文一样好用；
- **普通电脑就能跑**：7.44 亿参数，下载约 1.5 GB，运行约占 1.5 GB 显存，没有显卡也能用 CPU；
- 采用 **Apache 2.0** 许可。

## 系统要求

- **Windows 10 或 11**，64 位，需要 WebView2（Windows 11 自带，Windows 10 会随系统更新安装），以及 PyTorch 需要的 [Microsoft Visual C++ 运行库](https://aka.ms/vs/17/release/vc_redist.x64.exe)（大多数电脑已经装过；缺的话程序会提示）。
- **显卡（可选）**：推荐 GTX 16 / RTX 20 系列或更新、显存 3 GB 以上的 NVIDIA 显卡，驱动 R580 或更新（实测加载后约占 1.5 GB，建索引时峰值约 2.4 GB）。更老的 NVIDIA 显卡和其他显卡会自动跳过，改用 CPU。
  实测首次建索引时，RTX 4080 SUPER 每张约 0.05 秒，Core Ultra 7 265K（纯 CPU）每张约 2 秒。
- **磁盘**：装在 C 盘总共约需 8 GB（Python 环境约 3.3 GB、uv 组件缓存约 3 GB、模型约 1.5 GB），索引和缩略图每千张另需约 30 MB。即使程序放在其他盘，模型和 uv 的组件缓存仍会占用 C 盘用户目录约 4.5 GB。
- **首次启动需要联网**下载组件和模型。之后可以离线搜索，升级时可能需要下载新组件。

## 常见问题

**不上传照片，能离线搜图吗？** 可以。首次配置时会下载运行组件和模型，之后在本机搜索，缩略图和索引保存在电脑上。

**能搜索 NAS 或移动硬盘上的照片吗？** 可以。添加 Windows 资源管理器能打开的文件夹。磁盘断开后，已入库的照片仍能搜索和查看缓存缩略图。要看原图或核对重复照片，请先重新连接，再点“立即重新扫描”。

**一定要 NVIDIA 显卡吗？** 不需要。没有显卡、或者是比 GTX 16 系列更老的 NVIDIA 显卡时用 CPU 运行，搜索照样很快，只是第一次建索引更慢（见上）。

**支持哪些语言搜索？** EmbeddingGemma 2 能理解的语言都可以，中文和英文测试得最多。界面本身支持简体中文和英文。

**国内网络首次启动很慢或失败怎么办？** 用 **Start with China mirrors.cmd** 启动。它会从 npmmirror 下载 Python，从 hf-mirror.com 下载模型。Python 组件来自 files.pythonhosted.org 和 download.pytorch.org（download-r2.pytorch.org）。如果无法访问，可用环境变量 `HTTPS_PROXY` 设置代理。

**提示“准备 Python 环境失败”**：通常是网络问题。处理好之后点提示条里的“重新启动后台服务”，已经下载过的组件不会重复下载。

**能按文字或人名找截图吗？** 模型能读出截图里的部分文字，但精确查找某个名字或数字效果有限，因为没有做 OCR。

**连拍为什么只显示一张？** 画面非常接近、拍摄时间相差 10 分钟内的照片会合并成一组，列表里每组只显示一张，点开预览可以看整组。

**有些照片没搜到，怎么排查？** 打开“图库设置”，在“未加入索引”下展开“查看文件路径”。检查原图能否打开，再点“立即重新扫描”。这会重试上次读取失败的文件，即使文件大小和修改时间没变也能重试。启动时不会反复读取没变的坏图。

**会帮我删掉重复照片吗？** 不会。程序从不删除、移动或修改照片。“完全相同”页只会一键选中核对过文件内容的多余副本。“几乎相同”按画面判断，细节可能不同。请逐组确认，在资源管理器里自行处理。网络共享或移动硬盘上的文件删除后可能无法从回收站恢复。

**以图搜图支持哪些图片？** 可用 50 MB 以内的 JPEG、PNG、WebP、BMP、HEIC/HEIF、JPEG XL、GIF 或 TIFF 文件。GIF 和 TIFF 仅可用作查询图。查询图可以来自图库之外，只在内存中用于本次搜索。

**界面语言不对**：默认跟随 Windows 的显示语言。Windows 显示语言是英文时界面也是英文，在“图库设置 → 语言”里改成简体中文即可，会记住。

## 隐私

- 原图留在你选择的文件夹中，不会上传。缩略图和搜索索引默认保存在本机程序目录下的 `index` 文件夹里。
- 最近搜索只记录在本机的应用数据里，可在搜索框下拉中逐条删除，或点“清除”一键清空。
- 程序不会自己检查更新。“图库设置 → 检查更新”只是用浏览器打开发布页。
- `index` 里的缩略图相当于照片的低清副本，`config.json` 里有照片文件夹路径，分享时不要带上这两项。
- 后台服务只接受本机的请求，程序窗口也只能加载本地内容。详情和漏洞报告方式见 [SECURITY.md](SECURITY.md)。

## 卸载

关掉程序，删除它所在的文件夹。如果还想清理共用的下载内容：删除模型缓存 `%USERPROFILE%\.cache\huggingface\hub\models--google--embeddinggemma-2` 和应用数据 `%LOCALAPPDATA%\io.github.zkwi.local-photo-search`、`%APPDATA%\io.github.zkwi.local-photo-search`；如果别的地方不用 uv，再删除它的组件缓存（`%LOCALAPPDATA%\uv`）和它安装的 Python（`%APPDATA%\uv`）。

## 从源码编译

需要 [uv](https://docs.astral.sh/uv/)、Node.js 22 或更新、Rust，以及 Tauri 需要的系统组件（Windows 上是 Microsoft C++ 生成工具和 WebView2），见 [Tauri 前置条件](https://tauri.app/start/prerequisites/)。

```powershell
git clone https://github.com/zkwi/local-photo-search.git
cd local-photo-search
cd app
npm ci
npx tauri build         # 第一次编译要几分钟
.\src-tauri\target\release\local-photo-search.exe
```

和发布包一样，程序首次启动时会用 uv 自动准备 Python 环境（也可以自己先运行 `uv sync`）。要打出和发布页一样的 zip，用 PowerShell 7 运行 `pwsh scripts/build_release.ps1`；推送 `v*` 标签时 GitHub Actions 也用它打包。

程序会从自身位置向上查找项目目录，所以整个文件夹搬到别处也能用；如果把 exe 单独复制出去，需要设置环境变量 `PHOTO_SEARCH_ROOT` 指向项目目录。

## 配置

`config.json` 在界面里修改文件夹时自动生成，也可以参照 `config.example.json` 手写：

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `photo_dirs` | `[]` | 照片文件夹，相对路径按程序文件夹解析 |
| `index_dir` | `"index"` | 索引、缩略图和日志的位置 |
| `model` | `"google/embeddinggemma-2"` | 一般不用改；改了会重新编码全部照片 |

## 开发

```powershell
uv sync                 # 带测试工具的 Python 环境
uv run pytest           # 后端测试：不需要模型，几秒跑完
uv run ruff check       # 代码检查
npm --prefix app test   # 界面文案、语法、日期、搜索和勾选测试
```

- 不经 Tauri 调试：运行 `uv run python -m backend.server`，用浏览器打开输出里 `READY` 后面的地址。
- 只建索引：`uv run python -m backend.indexer`。
- 界面文件编译在 exe 里，改了 `app/src/` 要重新 `npx tauri build`。
- 环境变量 `PHOTO_SEARCH_CONFIG` 可以指向另一份配置，例如在索引副本上测试，不影响正在用的索引。
- 新增界面语言见 [CONTRIBUTING.md](CONTRIBUTING.md)。

### 原理与取舍

- **检索**：EmbeddingGemma 2 把每张照片编码成一个 768 维向量，只做一次。搜索时把搜索词用同样的方式编码，再和所有照片的向量比较；向量常驻显存或内存，一次矩阵乘法就能给全部照片打分。
- **去偏**（`backend/calibration.py`）：截图、文档这类文字多的图片，对任何查询的分数都偏高。排序时减掉每张图对约 100 条通用描述的平均分；
  画面类查询里截图还会靠字面“蹭”上来，所以截图并不比照片更贴近时再给截图减一点分。
  在 2000 张手机照片上实测，这两步明显减少了截图对画面类查询的干扰，找截图类内容基本不受影响，具体数字见代码注释。
- **连拍分组**（`backend/grouping.py`）：相似度 ≥ 0.93 且拍摄时间相差 10 分钟内，或相似度 ≥ 0.98（同一张图的多份拷贝）。
- **重复照片**（`backend/duplicates.py`）按组核对同大小原图的 SHA-256，只有内容一致才标为“完全相同”。“几乎相同”要求相似度 ≥ 0.80，缩略图的 64 位差值哈希（dHash）最多相差 4 位。当前源码还会在勾选多余副本前复核相关组的原图，读取 NAS 上的文件可能较慢。
- **以图搜图**：查询图片和图库照片用同样的方式编码，再和所有照片的向量比较（直接用余弦相似度，不做去偏）；图片只在内存里留到翻页用完。同一场景不同日子拍的照片相似度也在 0.9 以上，所以“同一张”沿用上面的“几乎相同”规则（截图要求相似度 ≥ 0.995 且最多相差 2 位）。
- **启动**：先读索引库，约 2 秒就能浏览；模型加载和扫描新照片并行进行，加载完成前提交的搜索会排队，就绪后自动执行。
- **建索引**：后台流式预取解码，每 8 张（CPU 下每 2 张）编码、写库一次；每完成 1000 张或每过 20 秒刷新一次列表，没处理完也能先看到已经处理好的照片。

### 目录结构

| 路径 | 内容 |
| --- | --- |
| `backend/server.py` | FastAPI 后端：状态、浏览、搜索、以图搜图、找相似、重复照片、导出、图库设置、预览图 |
| `backend/indexer.py` | 扫描文件夹、生成缩略图、编码、dHash、写入 SQLite |
| `backend/calibration.py` | 文本搜图的去偏与截图减分 |
| `backend/grouping.py` | 连拍与重复照片分组 |
| `backend/duplicates.py` | “重复照片”：完全相同、几乎相同、建议保留哪张 |
| `backend/common.py` | 配置、模型加载、索引库 |
| `app/src/` | 界面（原生 HTML/CSS/JS），`locales/` 是各语言文案，`time.js` 解析搜索词里的时间 |
| `app/src-tauri/` | Tauri 外壳：首次运行用 uv 准备环境、启动和重启后端、单实例、记住窗口 |
| `scripts/` | 打包脚本（`build_release.ps1`，GitHub Actions 也用它）、国内镜像启动脚本（`start-with-china-mirrors.cmd`）与照片抽样脚本（`sample_photos.py`） |
| `tests/`、`app/tests/` | 后端与界面测试 |

## 致谢

- [EmbeddingGemma 2](https://huggingface.co/google/embeddinggemma-2)：Google DeepMind，Apache 2.0
- [uv](https://github.com/astral-sh/uv)、[sentence-transformers](https://www.sbert.net/)、[Tauri](https://tauri.app/)、[FastAPI](https://fastapi.tiangolo.com/)、[pillow-heif](https://github.com/bigcat88/pillow_heif)、[pillow-jxl-plugin](https://github.com/Isotr0py/pillow-jpegxl-plugin)
- 截图里的演示照片来自 [Unsplash](https://unsplash.com/)（经 [Lorem Picsum](https://picsum.photos/)），Unsplash 许可

## 许可证

[MIT](LICENSE)。发布包用到的第三方许可见 zip 里的 `THIRD_PARTY_NOTICES.txt`。
