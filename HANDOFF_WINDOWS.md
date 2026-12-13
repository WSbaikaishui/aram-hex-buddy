# HexHelper 自用增强版 (`WSbaikaishui/aram-hex-buddy`) · Windows 交接文档

> 本文件整理自 Mac 端前期调研与开发线程，供你在 **Windows 电脑** 上直接接力使用、实测和二次开发。

---

## 1. 项目定位与仓库信息

- **目标**：面向《英雄联盟》海克斯大乱斗（ARAM: Mayhem）的自用与亲友增强版悬浮窗助手（纯只读 LCU / 2999 / WinRT OCR，不注入内存）。
- **本仓库（公有独立库，非 GitHub Fork）**：`https://github.com/WSbaikaishui/aram-hex-buddy`
- **技术底座**：Python 3.12 + PySide6 + dxcam + WinRT OCR，基于开源 MIT 项目 `lanyard724/hex-helper`（`v1.5.8`，commit `aa946d4`）二次定制，并融合吸收了 `mik-myp/hex-aram-assistant`（HexBuddy）的实用功能。
- **大数据源**：`czgreat/aramhex-data`（CC BY-NC 4.0，仅非商业自用，当前国服最新 `16.24`，含 476 万+ 场有效对局统计）。

---

## 2. 已完成的全部改造清单

### A. 去商业化 & 隐私安全
- [src/hex_helper/config.py](src/hex_helper/config.py)：默认 `telemetry_enabled=False`、`proxy_url=""`（去掉原版 `127.0.0.1:7900` 硬编码）、`bridge_enabled=False`；无登录墙、无积分扣费、无启动静默强更。
- 保留原版 MIT `LICENSE`。

### B. 国服大数据免代理自动更新
- [src/hex_helper/data/aramhex_sync.py](src/hex_helper/data/aramhex_sync.py)：内置 `cdn.jsdelivr.net` → `fastly.jsdelivr.net` → `raw.githubusercontent.com` 自动镜像回退与 SHA-256 校验，国内裸连可自动同步后续新补丁（无需重新打包 exe）。
- [scripts/prepare_bundled_seed.py](scripts/prepare_bundled_seed.py)：CI 打包时自动拉取最新 `16.24+` 离线种子库（含静态英雄/装备/海克斯库）打入压缩包，首次打开断网也可秒开。

### C. 多后端 AI 实时参谋（不配也能用纯本地 5ms 引擎）
- [src/hex_helper/coach/external_providers.py](src/hex_helper/coach/external_providers.py) & [src/hex_helper/coach/gemini_coach.py](src/hex_helper/coach/gemini_coach.py)：
  1. **Gemini API 直连**：官方 `google-genai` SDK + 可选自定义 `Gemini 接口地址（base_url / GEMINI_BASE_URL）`。
  2. **Antigravity CLI（`agy` 官方无头模式）**：复用本机 `agy` 登录态，走 `-p ... --output-format json --json-schema <file> --disable-slash-commands --effort low/medium`，Windows 下启用 `CREATE_NO_WINDOW` 静默无黑框、不抢游戏焦点。
  3. **OpenAI 兼容接口（`/v1/chat/completions`）**：支持 DeepSeek / OpenRouter / 硅基流动 / OneAPI / 本地 Ollama（`127.0.0.1` 免 Key），自动清理 `<think>` 标签与 Markdown 围栏，不支持 `response_format=json_object` 时自动降级重试。
- [src/hex_helper/ui/lookup_window.py](src/hex_helper/ui/lookup_window.py) & [src/hex_helper/app.py](src/hex_helper/app.py)：「对局与参谋」页支持切换参谋模式、动态显示对应配置项与一键「测试连通性」。

### D. 融合 HexBuddy 实用增强
- **14 词条属性铁砧专项引擎** [src/hex_helper/scoring/stat_anvil.py](src/hex_helper/scoring/stat_anvil.py)：
  - 支持 6 种流派基线、敌方阵容（硬控拉高韧性、叠甲/魔抗拉高穿透、单系伤害拉高单抗）、已选海克斯联动（技能暴击/生命成长/攻速特效/治疗护盾/属性转化）。
  - 实时暴击 ≥90% 防溢出避坑，**并已豁免 `升级：无尽之刃（1336）`、亚索（`157`）、永恩（`777`）和赛娜（`235`）** 的满暴溢转机制。
  - 前期自动隐藏不挡眼；拿了 `属性！` 海克斯、5~6 件装、或 ≥16 级且金币 ≥750 时在右侧抽屉自动亮出 `⚒ 铁砧首选` 胶囊。
- **国服商店拼音首字母速搜码** [src/hex_helper/ui/pinyin_match.py](src/hex_helper/ui/pinyin_match.py) & [src/hex_helper/ui/edge_drawer.py](src/hex_helper/ui/edge_drawer.py)：仅 `zh_cn` 下在推荐装备后追加首字母（如 `莫雷洛秘典 · mllmd`）。
- *(队友重伤/破盾去重原版 `matchup_optimizer.py` 已内置。)*

### E. Windows 打包与 CI 真机自检
- [packaging/hex_helper.spec](packaging/hex_helper.spec)：自用版（`HEX_BUILD_EDITION=dev`）正确打入 `google.genai`、`hex_helper.bridge.agent_bridge`、`hex_helper.coach.external_providers`、`hex_helper.scoring.stat_anvil`。
- [src/hex_helper/main.py](src/hex_helper/main.py) & [.github/workflows/build-windows-portable.yml](.github/workflows/build-windows-portable.yml)：CI 跑完 Windows 单测、拉取最新种子库、打包便携 zip 后，会**真实启动冻结版 `HexHelper.exe --no-wizard --minimized --smoke-boot-check`** 验证完整启动与模块加载零报错。

---

## 3. Windows 端快速接手步骤

### 方式一：直接下载已验证绿色便携包（推荐先试玩）
- 最新已过 Windows 真机启动自检的 CI 构建：
  - Run：`https://github.com/WSbaikaishui/aram-hex-buddy/actions/runs/49069700571`
  - Artifact：`HexHelper-win64-portable-1.6.0-personal`（约 134 MB）
  - SHA-256：`570f29e9387a8a09214df75a37069c58dc040f87d51108d5d3d571c6050a0a70`
- 使用说明详见 [USAGE_GUIDE.md](USAGE_GUIDE.md)（游戏视频设置需改**无边框模式**）。

### 方式二：在 Windows 克隆源码直接调试 / 二次开发
```powershell
git clone https://github.com/WSbaikaishui/aram-hex-buddy.git
cd aram-hex-buddy
git remote add upstream https://github.com/lanyard724/hex-helper.git

python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"

# 运行自用增强与客户端核心测试
pytest tests/test_personal_edition_enhancements.py tests/test_config.py tests/test_gemini_coach.py -q

# 直接源码启动桌面端
python -m hex_helper.main
```

### 上游同步方法（不公开 Fork）
- **主底座 `lanyard724/hex-helper` 更新时**：
  ```powershell
  git fetch upstream
  git log HEAD..upstream/main --oneline
  git merge upstream/main
  git push origin main   # 推送后自动触发 GitHub Actions 打新 Windows 绿色包
  ```
- **大数据 `czgreat/aramhex-data` 更新时**：客户端开机自动走 jsDelivr 镜像更新，无需改代码。
- **`mik-myp/hex-aram-assistant`（HexBuddy）更新时**：技术栈不同（TS/Electron vs Python），看更新日志按需移植想法即可。

---

## 4. 下一步待办（Windows 实机验证清单）

1. **双击启动与常规流程验证**：确认无报错弹窗、LCU 自动连上、底部显示国服 `16.24`（或最新）数据。
2. **AI 参谋连通性实测**：按需测试 `Antigravity CLI (agy)`（需先在 Windows 终端登录 `agy`）、`OpenAI 兼容接口` 或 `Gemini API`。
3. **海克斯大乱斗实机对局观察**：
   - 检查 3 卡 / 4 卡 OCR 识别准度（若偏位在选卡界面按 `F8` 校准）。
   - 检查右侧抽屉的克制出装、商店拼音速搜码、以及中后期 / 拿到 `属性！` 时的铁砧推荐胶囊。
   - 检查 `agy` 无头模式局内延迟体感，以及是否需要升级为 `--input-format stream-json` 常驻提速。
4. **后续可选扩展（按实测反馈决定）**：
   - 属性铁砧弹出卡面直接 OCR 叠加评分；
   - `agy` 常驻长连接会话提速；
   - 常用 OpenAI 兼容站点一键预设按钮；
   - 定时检查两边上游仓库新版本的 GitHub Action。

---

## 5. 给 Windows 新对话直接粘贴的开场白

> 我刚在 Mac 上完成了 `https://github.com/WSbaikaishui/aram-hex-buddy`（海克斯大乱斗自用增强版）的改造和 Windows 打包，现在切到 Windows 机器上继续实测和迭代。请先阅读仓库根目录的 `HANDOFF_WINDOWS.md` 和 `USAGE_GUIDE.md` 了解全部背景，然后帮我准备 Windows 本地环境 / 下载最新包 / 跟进我接下来的实战测试反馈。
