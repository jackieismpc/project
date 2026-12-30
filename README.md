# 凝胶智检系统（GelInspect）

用于凝胶法细菌内毒素检测的实验管理、视频采集、算法判读、人工复核和报告输出。采用Python 3.11与PySide6，面向Windows与macOS，运行时离线。

## 启动与构建

安装uv后，在仓库目录运行：

```bash
uv sync --frozen
uv run gelinspect
```

只有一种启动／发行路径。首次准备依赖需要联网；依赖准备完成后可离线运行。

- **正式发行版（0.4.0 起）**：默认使用正式生产配置（`packaging/config/production.yaml`，不含演示账号与演示耗材），首次启动自动进入“创建管理员”界面；登录页不提供任何快捷填入入口。
- **仓库开发测试**：源码直接运行默认配置时，仅在新数据目录按 `DemoAccounts` 初始化开发测试账号（仍需在登录页手动输入用户名和密码）：

| 账号 | 初始密码 | 能力 |
|---|---|---|
| `admin` | `Gel@1234` | 管理员 |
| `experimenter` | `Gel@1234` | 实验与结果处理 |
| `analyst` | `Gel@1234` | 查看、实验与结果处理、输出、审计 |
| `developer` | `Gel@1234` | 全部权限，包括版权方配置与审计链重建（不显示在普通用户管理列表中） |

- 创建或修改密码时须满足复杂度策略：至少 8 个字符，不能与用户名相同，且至少包含数字、字母、特殊符号（非空白）中的两种。
- 登录用户可在“设置 → 我的电子签名”或顶部用户菜单“我的电子签名”上传图片或手绘个人电子签名（统一规范化为透明底 PNG），用于实验报告签署与标准化插入；用户仅可管理自己的签名。

已有目录保留原账号及数据。普通用户按六组授权，实验操作、复核和签署属于同一组；服务层重新检查权限。“重建审计链”（`audit_rebuild`）不在普通用户六组授权中，仅 `developer` 具备。维护身份的受控初始化见待接入文档。

### 开发人员账号与权限测试

正式环境（0.4.0 起默认无 `DemoAccounts` 钩子）或旧数据目录中缺少 `developer` 账号时，可先关闭软件，再对**实际要登录的数据目录**执行一次受控创建工具：

```powershell
# 测试安装后的Windows程序：使用实际安装目录及当前数据目录
$gelinspectInstallDir = "$env:LOCALAPPDATA\Programs\GelInspect"
uv run python scripts/provision_developer.py --data-dir "$gelinspectInstallDir\data" --username developer
```

命令会要求两次输入自定密码，至少 8 位、不能与用户名相同，且至少包含数字、字母、特殊符号（非空白）中的两种；之后用`developer`和该密码在登录页登录。安装时选了其他位置，请修改`$gelinspectInstallDir`；如果已在设置中更改数据目录，`--data-dir`必须指向更改后的实际目录。源码运行默认数据目录是仓库的`data`，对应命令为`uv run python scripts/provision_developer.py --data-dir ./data --username developer`。macOS安装包默认目录对应`--data-dir "$HOME/Library/Application Support/GelInspect"`。账号只存在于指定目录中。已有开发人员账号时命令拒绝覆盖，请使用原先设定的密码。

| 测试身份 | 建议核查 |
|---|---|
| `developer` | 全权限；可修改版权方名称，普通账号管理不能查看或修改此身份 |
| `admin` | 可管理账号、模板和仪器设置；版权方配置受限 |
| `experimenter` | 可查看、运行、复核和签署；默认不可管理模板、配置仪器或导出打印 |
| `analyst` | 具备实验、输出和审计能力；默认不可管理模板或配置仪器 |
| 管理员另建的普通用户 | 分别只授予查看、实验、模板、输出、审计、维护六组之一，再测试组合；无授权时应无业务能力 |

重点检查菜单可见性、按钮可用性和实际提交时的拒绝行为；已登录账号被撤权／停用后，后续操作也应受限。个人配色和字号是账号偏好，不因缺少仪器维护权限而禁用。

### 自定义启动与构建入口

```bash
uv run gelinspect --config /absolute/config.yaml
uv run gelinspect --data-dir /absolute/data
uv run python scripts/build.py
uv run python scripts/build.py --demo-data-dir demo-data
uv run python scripts/build_demo_data.py
```

自定义配置为完整配置，不与默认替代后端隐式合并。发行构建及产物验证须在目标交付平台执行。构建采用Nuitka目录模式：Windows输出EXE目录及ZIP，macOS输出APP及DMG（无hdiutil时为ZIP）；构建报告为`dist/build-report.json`。配置样例在`simulation/config.example.yaml`、`packaging/config/production.yaml`（海康相机 + `yolo_onnx` 真实推理生产配置）、`packaging/config/manual_test.yaml`（开发/手动翻转联调配置）、`packaging/config/analyzer.yolo_onnx.yaml` 和 `packaging/config/release.yaml`。生产权重文件需手动放置在运行目录的 `ckpt/gel-seg-v1.onnx`（仓库不跟踪 `ckpt/`；Windows GPU 环境如使用 CUDA 需自行安装 `onnxruntime-gpu`）。`--diagnose` 同时输出海康 MVS SDK 跨平台自动发现状态（`hikvision_sdk`）及 ONNX Runtime / 模型状态（`onnxruntime`、`analysis_backend`、`analysis_model`）。目标平台验证和正式签名状态以未完成任务文档为准。

默认后端的接入边界、正式算法／设备／试剂接口需求见[待接入文档](docs/internal-integration-checklist.md)，不能用合成测试证明真实检测准确率和整机节拍。

### 使用海康相机与 YOLOv8-Seg ONNX 算法运行与打包

该模式使用海康威视 MVS 工业相机取流，默认启用 `video.snapshot.trigger_mode: "video_algorithm"`（每排先录完翻转前静止 → 翻转 → 翻转后静止整段 MP4 再进入复位，避免复位动作混入录像；排间支持 `engine.inter_row_buffer_s` 换排缓冲，并在右侧实时视频窗口显示分阶段操作引导与倒计时），由 `YoloOnnxAnalyzer` 调用 vendored `gel_inspection` 执行视频切帧（`t_pre`/`t0`/`t2`，并在 `t0`/`t2` 阶段执行亮帧选择）、多排并行分析（默认 `AnalysisWorker(max_workers=2)`）、ONNX 实例分割（默认 `segment.conf: 0.65`）、按编号/孔位映射（`slot_mapping: position | grid | order`）与三特征判读。离线实拍视频切帧核验与 8 孔中心标定可使用 `uv run python scripts/verify_flip_split.py --video <录像路径>`。

1. **前置准备（目标机 / 开发机）**：
   - Windows 优先使用项目内 `sdk/Win64_x64/` 的海康 MVS 运行库，准备方法见 [SDK 说明](sdk/README.md)；Windows 构建自动将其带入发布包。macOS 使用本机 `/Library/Frameworks/MvCameraControl.framework`（已适配 LP64 64 位 `MvGvspPixelType` ABI）；
   - 将模型权重手动拷贝至仓库根目录 `ckpt/gel-seg-v1.onnx`（`ckpt/` 不纳入 Git 版本控制）；
   - 同步依赖 `uv sync --frozen`（默认锁定 CPU 版 `onnxruntime`；若 Windows 目标机具备 NVIDIA GPU 并需 CUDA 加速，可额外安装 `onnxruntime-gpu`）。

2. **源码直接运行与环境自检**：

   ```bash
   # 先自检海康 SDK、ONNX Runtime 与权重路径（确认 found / available / exists 均为 true）
   uv run gelinspect --diagnose --config packaging/config/production.yaml

   # 生产配置启动（孵育 60 分钟，排间缓冲 5 秒）
   uv run gelinspect --config packaging/config/production.yaml

   # 开发/现场手动翻转快速联调配置（启动后 6 秒开录，翻转 2.5s / 观察 4.0s / 排间缓冲 8.0s）
   uv run gelinspect --config packaging/config/manual_test.yaml --data-dir data
   ```

   > 联调提示：`packaging/config/production.yaml` 按真实实验设了 `engine.incubation_minutes: 60` 与 `time_scale: 1`。开发/联调阶段可直接用 `packaging/config/manual_test.yaml`；若已打包为发行包，请勿直接修改安装目录下的配置文件，以免触发完整性校验。单管详情页不显示读图告警与 `count_mismatch` 等诊断提示，这些细节只写入运行日志（日志位置见“数据与维护”）。

3. **目标机打包与切换生产配置**：
   - 建议**先放置好 `ckpt/gel-seg-v1.onnx`** 再执行构建。要把演示记录内置到 Windows ZIP，使用 `--demo-data-dir` 指向准备好的 `data/` 目录；构建会复制数据库、图片和视频，在 ZIP 生成前完成。数据库媒体路径必须是相对 `data/` 的路径，构建时会校验路径与文件；运行时默认直接使用 `GelInspect/data/`，无需额外运行路径脚本。未指定该选项时仍生成空数据目录；
   - 切换或确认运行配置可进入 **设置 → 启动配置与数据目录 → 运行模式**，选择 **生产模式**（或选择 **其他（导入自定义配置）** 并导入自定义 YAML），点击顶部 **保存设置** 后重启；也可命令行直接指定：

   ```powershell
   & "C:\...\GelInspect.exe" --config "C:\...\config\production.yaml"
   ```

### 将可移植演示数据内置到 Windows 发布包

演示数据就在仓库的 `demo-data/`（`gelinspect.db`、`images/`、`videos/`，媒体路径全部相对数据目录）。内容是用真实引擎从既有录像重建出来的两条灵敏度复核记录：`scripts/build_demo_data.py` 先通过当前模板服务把灵敏度复核起始配置保存为可复用的自定义模板，再把录像当成相机回放（`scripts/demo_replay.py`），走真实向导之外的服务层入口创建试验、由引擎自己抓帧与判读，再把结果导出成相对路径的演示包。因此数据结构、媒体命名和判读口径始终跟当前代码一致，不需要手工改库：

```powershell
uv run python scripts/build_demo_data.py --sources dist/GelInspect/data   # 从既有录像再生成一遍
uv run python scripts/build.py --demo-data-dir demo-data
```

每次重建都会生成新的实验标识与当前时间，`demo-data/` 被整体替换。`--sources` 可指向任意数据目录（取其 `videos/<实验>/row_*.mp4`）或只含录像的目录，因此用 `--sources demo-data` 也能再重建一次。数据库里只保留演示记录所需的表（审计事件、审计链分段与重建记录、报告、结论由 `scripts/export_demo_data.py` 清掉，自定义模板保留），媒体路径必须是相对 `data/` 的路径，构建时会逐个校验文件是否存在。

构建完成后，`dist/GelInspect/data/` 和生成的 ZIP 都包含该演示数据库及媒体。Windows 发布版默认以程序旁的 `data/` 作为数据目录，解压后直接启动即可；运行中的数据库、日志和新密钥仍保存在该目录。**编译前必须先把上一版 `dist/GelInspect/data/` 里的运行数据移走或删掉**，`scripts/build.py` 发现旧发布目录里已有数据会主动中止构建。

## 当前操作约定

- 侧栏顺序为工作台、模板管理、试剂记录（含耗材库）、实验记录、设置、审计追踪、用户管理（按权限显隐）和关于。点击左上角菜单按钮（或 `Ctrl+B` / `⌘B`）自动展开并固定侧栏，再次点击收起。顶部快捷栏提供模板管理、实验记录、运行中的“返回当前实验”、设置，以及用户菜单（含**切换用户**、我的电子签名、修改密码、锁定屏幕、退出登录）。
- 所有界面的日期输入（实验记录筛选、审计筛选、诊断包日期范围、新建实验试剂有效期、耗材库有效期）均统一采用只读日历选择控件，支持一键清除。
- 签署报告弹窗展示电子签名法律约束力声明，并支持填写可选签署注释（写入签署审计记录）；报告详情页提供**安装签名证书…**（Windows 支持一键安装到当前用户受信任的根证书颁发机构，并保留另存为 `.cer` 文件以供跨电脑导入）。
- 单管详情页提供 8 孔排内位置条与原始高清翻转视频回放（不做 640px 降采样，支持高分屏物理像素渲染）；实验运行期间跳帧、卡帧、瞬态数据库占用等用户无法干预的底层事件仅记入后台日志，不弹前端提示打扰操作。
- 实验记录已合并原“历史记录”与“报告中心”列表视图（去重展示试剂批号与报告状态，支持样品/试剂四类批号筛选、批量导出实验报告（支持已签署与未签署试验）及外部 PDF 验签；表格采用标准 `ExtendedSelection` 多选，单击单选，拖动或 Ctrl/Shift 多选）；点开单次实验报告进入完整报告详情页，支持一键返回实验记录。
- 新建实验已合并入模板管理：在模板管理中选择模板点击“运行”或点击“空白配置运行”即可进入 3 步向导（校验试剂 → 录入样品和管位 → 确认启动）。试剂校验支持扫码与手动录入，并可从“耗材库”快捷填入有效耗材；样品管位支持点击孔板增删、右键删除及“序号／管号”排序。
- 模板可保存向导第 1–3 步完整配置（含试剂预设、样品批号、MVD、内毒素限值、**孵育时间（分钟）**、**目标温度（℃）**及管位布局），加载时会自动按当前日期重新校验试剂；温度允许偏差与越限告警持续时间由后台配置管理，无需用户填写。确认页提供三个独立操作按钮：**保存模板**（仅保存，不启动）、**复制模板**（另存为新模板，不启动）和**启动**（若当前使用可编辑的自定义模板且有改动，先自动保存再启动）。96管按12排×8支编号。
- 实验监控“报告打印预览”（0.3.0 起）：提供**查看完整报告**、**导出PDF**（无论是否已签署均可导出；已签署导出带数字签名的正式原件，未签署按当前预览实时渲染）与**打印**按键；模板管理与复制统一在“模板管理”及新建实验向导中完成。
- 审计追踪（0.3.0 起）：界面默认仅展示用户操作记录，隐藏系统后台事件、原始输入载荷与内部技术字段，增加“事件类型”列，并支持双击行或点击“查看详情”弹出只读窗口查看完整记录；底层哈希链保留全部历史记录并支持完整性校验。
- 重建审计链（0.3.1 起收紧为仅 `developer`）：仅在当前校验未通过且无试验运行时，具备 `audit_rebuild` 权限的 `developer` 可在审计追踪页填写原因并输入登录密码执行“重建审计链…”。已存在的历史记录原样封存保留，从当前最后一条记录之后启用新 HMAC 密钥建立新锚点；后续校验针对当前生效纪元，界面同时显示历史重建次数与最近一条重建记录，重建前的失败位置、原因、操作者和时间写入 `audit_chain_rebuilt` 审计记录。
- 用户管理（0.3.0 起）：移除页面底部的静态“权限组说明”表格，改为在权限选择弹窗内增加悬停说明框，鼠标悬停在各权限项上实时展示该权限组的职责说明。
- 模板全部由用户自行新建或通过“空白配置运行”发起，不再预置内置模板，模板列表移除“来源”列与“隐藏”按钮；自定义模板记录创建人和创建时间，后续编辑保留原创建信息。
- 单实例保护与登录锁定隔离（0.3.1 起）：同一数据目录同时只允许运行一个程序实例；登录失败锁定按账号独立计时，不互相影响。
- 判读与复核口径：部分凝固默认判读为阳性（可在配置中覆写）；状态属于可信集合（`ok`/`gel_missing`/`tube_not_found`）且 `state` 非空、未标记 `review_required` 时直接按映射规则判读，而 `low_quality`/`failed`/`review_required=True` 或 `state` 为空时一律标为待复核。界面中阴性采用实心绿色样式，待人工复核孔位叠加黄色三角角标；复核弹窗预选当前判读并支持“无需复核”。单管详情页提供 8 孔排内位置条与异步翻转视频回放；监控页支持内联编辑实验数据记录（写入 `experiment_edited` 审计）。未人工复核时界面与报告展示机器判读结果，人工复核后展示人工判读结果并在界面表格、单管详情、PDF 报告与 Excel 导出中统一标注 `阳性（人工）` / `阴性（人工）`。
- 已签署的实验禁止修改任何内容、禁止人工复核，须先由具备签署权限的用户在“实验记录”打开该实验的报告详情页，输入登录密码并填写原因取消签署（全程记入审计追踪，历史版本保留为已撤销）后方可重新复核并生成修订版签署。
- 三种界面语言为简体中文、繁体中文和英文；报告／导出采用操作开始时的界面语言。历史原文和已签署文件不随语言切换改写。
- 界面所有角色统一使用内置Noto Sans SC；设置页提供三套个人配色（石青 / 沉静蓝 / 石墨灰）、字号、仪器与数据、**软件安全策略**（自动锁屏时间、密码错误最大尝试次数、密码有效期及过期强制改密）、运行配置（生产模式 / 自定义配置，已移除模拟模式）和视频输入配置（进入页面自动实时预览摄像头画面，支持海康相机多模式曝光热调整、手动默认 `10000 µs`，离开页面或实验运行期间自动释放/避让摄像头句柄避免冲突），需点击顶部“保存设置”按钮才会校验并保存（支持“放弃修改”未保存改动）；下拉框等选择控件已禁用滚轮误触切换。
- 实验运行期间禁止切换用户、退出登录、打开/保存设置或发起新实验，顶部快捷栏提供高亮的“返回当前实验”按钮。
- 空闲默认15分钟锁屏（可在设置页调整为 1–1440 分钟，0 表示关闭），实验继续运行；账号切换、撤权及停用会影响后续人工操作。

## 数据与维护

仓库运行默认使用`data/`；Windows发行包首次默认使用**实际安装目录下的`data/`**（便携ZIP为EXE所在目录下的`data/`），macOS仍使用`~/Library/Application Support/GelInspect`。Windows安装向导允许更改安装位置，默认位置为当前用户的`%LOCALAPPDATA%\Programs\GelInspect`。

安装后在“设置 → 启动配置与数据目录”选择可写的数据目录，点击“保存设置”校验通过后保存，关闭并重新启动软件后使用新位置；实验运行中不能切换。切换位置不会自动搬移、合并或删除原数据，新空目录会初始化为独立数据集。需要保留原历史时，先关闭软件，按备份恢复方案复制完整数据（包括密钥、媒体及报告），再切换并验证。也可用`--data-dir`或`GELINSPECT_DATA_DIR`显式指定目录。

安装目录和默认`data/`须允许当前用户写入，不要求日常以管理员身份启动。若用户选择受保护的安装位置，须先配置目录权限，或安装到用户可写的位置；无法写入时程序应明确报错，不静默换用另一个数据目录。Windows的启动路径记忆文件独立保存在`%LOCALAPPDATA%\GelInspect\runtime-selection.json`，用于重启后定位已选择的数据目录。

首启因默认目录不可写而无法进入设置时，可临时指定另一个可写目录启动，再在设置中选定该目录以保存下次启动位置：

```powershell
# 替换为自己的安装路径和数据路径
& "$gelinspectInstallDir\GelInspect.exe" --data-dir "D:\GelInspectData"
```

数据目录可放在程序目录外，或安装目录的`data/`内；不允许把程序目录本身、字体／翻译／模块等资源目录混作业务数据目录。

签署报告采用原子不覆盖保存；报告目录需可写并支持同目录硬链接（默认本机APFS／NTFS满足这一要求）。不支持的目录会明确拒绝签署，不覆盖原件或偷偷回退。

数据库、媒体、签署报告、日志及密钥均属于业务数据。诊断日志按本地日期保存；默认全部保留，设置有限保留天数后仅按受控规则清理。维护人员可按日期导出带校验清单的诊断包，详见 [诊断与数据保留](docs/diagnostics.md)。关闭软件后备份完整数据目录（含`keys/`）；默认密钥保护模式为 `file`（`keys/install.secret` 随数据目录保存），可直接拷贝完整 `data/` 目录到其他电脑继续使用并校验审计与签名（不能只拷贝数据库，且不要把同一份 `data/` 同时在两台电脑上继续生产新数据）。若旧目录此前使用 `auto`／`os`（DPAPI／钥匙串），须先在**原电脑**升级并启动一次完成自动重加密后，再拷贝到新电脑。

启动故障记录到数据目录的`logs/gelinspect.log`。发行包可用`--diagnose`检查配置与完整性，`--smoke-test --data-dir 临时目录`检查隔离首次启动。不要把现有业务目录当作测试清理目录。

## 开发与验证

日常开发可执行以下检查与测试；目标机完整验收与构建流程见下一节。

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run python scripts/update_translations.py --check
uv run pytest -m "not perf" -q
```

新增界面文字须用显式翻译标记并补齐三语，详见[贡献指南](CONTRIBUTING.md)。

架构分为`ui → services → interfaces/domain`，基础设施和替代后端实现接口，组装根负责创建和注入。领域规则不依赖Qt或数据库；设备、视频各有专用工作线程，算法运行在专用工作线程池上（默认 2 个并行线程，`engine-analysis-*`），Qt对象只在主线程操作。架构规则由`tests/test_architecture.py`及契约测试约束。报告渲染单独使用Qt打印设施。

## 目标机器：全量测试、构建与安装

以下步骤在实际交付平台、架构的测试机器上执行。Windows命令使用PowerShell；构建不能跨平台替代目标机验证。准备Git、uv、Python 3.11及可供Nuitka使用的C编译工具链（Windows可准备MSVC C++构建工具，macOS需Xcode命令行工具）。首次下载依赖及构建工具需要联网。正式报告还需目标系统具备合法可用的SimSun和Times New Roman字体。

### 1. 准备源码和依赖

在单独测试目录检出待验版本。发布验收应固定提交，不要一边测试一边更新分支：

```powershell
git clone --branch main https://github.com/jackieismpc/project.git GelInspect-source
cd GelInspect-source
git rev-parse HEAD
git status --short
uv python install 3.11
uv sync --frozen --python 3.11
New-Item -ItemType Directory -Force artifacts
```

已有测试检出可直接使用，先确认提交正确且工作区干净；不要覆盖其他人的未提交改动。测试使用临时目录，不使用业务数据目录。保留提交号、系统／架构、依赖安装结果和后续测试日志。

### 2. 运行完整自动化与覆盖率

在有桌面会话的Windows目标机执行，不强制设置Qt离屏模式。`GELINSPECT_PERF_VIDEO=1`将默认跳过的12MP视频压力项纳入全量运行；普通性能测试本来就在全量测试中。

```powershell
Remove-Item Env:QT_QPA_PLATFORM -ErrorAction SilentlyContinue
$env:GELINSPECT_PERF_VIDEO = "1"
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run python scripts/update_translations.py --check
uv run --with coverage coverage run --branch --source=gelinspect,simulation -m pytest -ra --junitxml=artifacts/pytest.xml
uv run --with coverage coverage report -m
uv run --with coverage coverage html -d artifacts/coverage
Remove-Item Env:GELINSPECT_PERF_VIDEO -ErrorAction SilentlyContinue
```

每条检查都应成功退出；有失败先修复再复验，不继续将该源码作为已验收版本构建。`-ra`会列出失败及跳过项，需逐项记录原因；“全量运行”不表示平台专属、真实硬件或凭据测试已全部通过。覆盖率报告在`artifacts/coverage/index.html`，JUnit结果在`artifacts/pytest.xml`，不要把未执行分支写成已覆盖。

macOS目标机使用同一套检查和覆盖率命令；准备目录使用`mkdir -p artifacts`，视频压力环境变量使用`export GELINSPECT_PERF_VIDEO=1`，结束后`unset GELINSPECT_PERF_VIDEO`。仓库测试在macOS默认离屏运行，因此还须在目标桌面环境做下文的人工验收。自动化默认使用测试文件密钥保护，不替代真实DPAPI／钥匙串验收。

### 3. 在目标机生成发行包

自动化及必要人工验收通过后，从同一份干净源码构建（若发行包需内置真实 ONNX 权重，请先将 `ckpt/gel-seg-v1.onnx` 放到源码根目录后再构建）：

```powershell
uv run python scripts/build.py
Get-Content dist/build-report.json
```

Windows生成`dist/GelInspect/GelInspect.exe`及完整目录ZIP；macOS生成`dist/GelInspect.app`及DMG，无法生成DMG时使用ZIP。具体压缩包名称、构建ID和SHA-256记录在`dist/build-report.json`。构建会生成翻译和完整性清单；不要只拷贝EXE，也不要手改构建后的文件。最终用户使用完整发行包，无需再安装Python或uv。

不要一边运行`dist/`里的程序一边重新构建。若曾在旧Windows产物旁生成`data/`，构建会拒绝覆盖非空数据目录；先关闭旧程序，备份并移出数据，再重新构建，不能用删除整个`dist/`的方式绕过保护。

在Windows上检查产物，使用全新临时数据目录：

```powershell
$gelinspectCheckDir = Join-Path $env:TEMP ("GelInspect-check-" + [guid]::NewGuid())
New-Item -ItemType Directory -Force $gelinspectCheckDir
& .\dist\GelInspect\GelInspect.exe --diagnose --data-dir (Join-Path $gelinspectCheckDir "diagnose")
& .\dist\GelInspect\GelInspect.exe --smoke-test --data-dir (Join-Path $gelinspectCheckDir "smoke")
```

两项均须成功退出。macOS对应程序路径是`dist/GelInspect.app/Contents/MacOS/gelinspect-app`，可用`mktemp -d`建立临时目录后执行同样的`--diagnose`和`--smoke-test`。这些检查仅验证配置、完整性及隔离启动，不能替代实际操作和硬件验收。

### 4. 安装并以普通用户启动

Windows可直接将整个ZIP解压到独立程序目录，运行其中的`GelInspect.exe`。如需开始菜单和卸载入口，在构建机安装Inno Setup 6，再生成安装程序：

```powershell
$gelinspectVersion = uv run python -c "import gelinspect; print(gelinspect.__version__)"
& "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe" "/DAppVersion=$gelinspectVersion" packaging\windows\gelinspect.iss
```

运行`dist/GelInspect-<版本>-windows-setup.exe`，在“选择安装位置”页保留默认目录或选择自己的目录，再从开始菜单以普通用户启动。首次默认数据保存在所选安装位置下的`data/`，随后可在设置中改数据存储位置；已保存的明确路径选择优先。安装器支持当前用户安装，升级和卸载均保留业务数据，切勿手动把含`data/`的整个程序目录删除。macOS打开DMG，将完整`GelInspect.app`复制到“应用程序”后启动；当前脚本仅做ad-hoc签名，正式交付仍需Developer ID签名与公证，不将关闭系统安全检查作为安装步骤。

首次使用在“创建管理员”页创建首个管理员账号，按交付方案配置用户权限。核对仪器编号、数据目录、外观、报告版权方和视频源。设置修改后需点击“保存设置”才会保存；启动路径变更须重启生效。正式使用前关闭软件并备份完整数据目录，确认报告、密钥及日志均可写。

### 5. 安装后的真实使用验收

在实际安装的产物上完成一次从模板管理运行、耗材库录入与快捷填入、管位调整、运行、逐管复核、配置个人电子签名、签署、取消签署再复核、安装签名证书、导出和打印；退出重启后核对历史、权限、模板完整配置和已签署原件。Windows还需分别测试默认安装位置、自选路径（含空格和中文）、默认`data/`创建、改数据位置并重启、不可写目录报错及升级／卸载后数据保留。检查三语、三套配色（石青 / 沉静蓝 / 石墨灰）、各字号及Windows系统缩放；工作台卡片内部滚动、设置实时预览与显式保存/离开提示、切换用户弹窗、确认页三按钮间距也需实机确认。用独立验收数据验证断流、设备异常、停止／恢复、长时运行以及完整备份恢复。

**0.4.0 发行包默认采用生产配置（海康工业相机 + YOLOv8-Seg ONNX 真实算法，`engine.time_scale: 1`），机械下位机控制器仍由占位适配器承接。** 下位机协议与试剂备案接口到位后按[待接入文档](docs/internal-integration-checklist.md)接入正式适配器并重新执行契约测试、目标机全量测试、构建和安装验收。系统密钥保护、真实打印与检测准确率须分别验收。

将最终提交、测试结果／跳过原因、覆盖率、构建报告和哈希、安装平台、真实适配器／算法版本及验收记录登记到[未完成任务](docs/remaining-work.md)。只有目标机实际执行并通过的项目才能标记完成。

## 文档

`docs/`仅保留三份当前文档，旧阶段计划、截图和设计稿由Git历史留存：

- [待接入文档](docs/internal-integration-checklist.md)：外部资料、适配器约定、算法可执行示例及交付依赖。
- [未完成任务](docs/remaining-work.md)：尚未完成的工作、目标机器跳过项、复查范围和最终验证结果。
- [诊断包说明](docs/diagnostics.md)：诊断包采集内容、导出与安全边界说明。
