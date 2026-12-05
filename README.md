# course bot

学习通（超星）课程自动化工具：**扫任务点 → 采讲义 → 答题 / 回帖 → 提交 → 记进度**。
纯本地 Python，无服务端；仅首次需扫码登录，之后复用 Playwright `storage_state`。

> **仅供个人学习与技术研究。** 本项目通过浏览器自动化操作第三方教学平台，使用前请自行确认所在学校 / 平台的用户协议与学术规范，风险自负。作者不对账号封禁、成绩认定或任何连带后果负责。

> 本文档是面向使用者的说明。需求、规格、架构、页面调研与开发复盘等过程文档属于开发者内部资料，不随仓库发布。

---

## 1. 能做什么

| 任务类型 | 能力 |
|---|---|
| 作业 / 测验 | 抽题 → 字体解密 → 搜题 + 多模型独立作答 → 投票 → 逐题回填 → 提交 → 抓成绩页 |
| 视频 | 真播放（静音、≤2x 倍速）、暂停唤回、内嵌弹窗题、只看平台完成标记 |
| 文档 / PPT / PDF | 渐进滚动到底 + 停留计时，同样只认平台完成标记 |
| 讨论答疑 | 读话题 → 生成回答 → 回帖 → 用「回复数变化」确认 |
| 讲义采集 | 任务点页图 → OCR → 抽知识条目 → 按课程落库，供后续答题参考 |
| 章节遍历 | 三级跳过已完成节，`--loop` 连跑整门课 |

题型覆盖：单选、多选、判断、**填空**（UEditor 富文本，逐空写入并读回校验）。

---

## 2. 快速开始

```bash
# 1. 环境（Python 3.12）
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt
.venv/Scripts/python -m playwright install msedge   # 或直接用系统 Edge

# 2. 配置密钥（源码零硬编码）
export ALIYUN_API_KEY=你的百炼Key      # Windows: set ALIYUN_API_KEY=...
# 可选：走私有部署时覆盖端点（默认用百炼公共端点）
# export ALIYUN_BASE_URL=https://你的工作区.cn-beijing.maas.aliyuncs.com/compatible-mode/v1

# 3. 登录（首次扫码，之后复用）
.venv/Scripts/python main.py           # GUI：扫码 → 选课 → 同步章节 → 跑

# 4. 命令行（先只读确认，再实跑）
.venv/Scripts/python tools/run_quiz_once.py --list-courses
.venv/Scripts/python tools/run_quiz_once.py --course <课程id> --chapter <节id> --dry-run
```

`--course` 没有默认值，源码不写死任何课程 id；不带就报错退出，避免「忘了带参数就默默跑了某门课」。

---

## 3. 技术栈

| 项 | 内容 |
|---|---|
| 语言 | Python 3.12（`.venv`） |
| 浏览器 | Playwright + **系统 Edge**（`channel="msedge"`；自带 Chromium 国内下载不通） |
| GUI | PySide6-Essentials（界面原型 `GUI原型图.html`，按当前实现绘制） |
| 其他 | requests / PyYAML / fonttools / pytest |
| 入口 | `main.py`（GUI）、`tools/run_quiz_once.py`（命令行） |

**路径坑**：项目根有 `config/`，`src/` 下也有 `config.py`；`main.py` 与测试必须先把 `src/` 插进 `sys.path`。

---

## 4. 目录地图

| 路径 | 作用 |
|---|---|
| `src/scanner.py` | 课程 / 章节 / 任务点扫描，节标题 |
| `src/progress.py` | **进度唯一门面**：SQLite 读写、旧 JSON 迁移、节完成判定 |
| `src/db.py` | 建表 / 补列迁移 / 课程章节任务读写 |
| `src/quiz.py` | 作业页：抽题 → 并发查询 → 边算边填 → 提交；含填空回填 |
| `src/answer_query.py` | 搜题 + 双路 LLM + 仲裁 + 讲义复查 + 讨论题生成 |
| `src/course_notes.py` | 知识库：加载 / 检索 / 选项匹配 / 上下文拼装 |
| `src/course_docs.py` | 讲义采集：页图 → OCR → 抽条目 → 落库 |
| `src/ocr.py` | 图片识别（模型池 + 坐标哨兵 + 下载重试） |
| `src/model_pool.py` | 免费额度模型池：失败分类、切换、状态落盘 |
| `src/discussion.py` | 讨论答疑：找话题 → 读题 → 回帖 |
| `src/font_decrypt.py` | `font-cxsecret` 字体加密解密 |
| `src/verifier.py` | 答案归一化与一致性判定 |
| `src/video.py` | 视频任务：播放、倍速、弹窗题、完成标记复核 |
| `src/document.py` | 文档任务：渐进滚动、停留计时、可滚动容器探测 |
| `src/media.py` | 视频 / 文档公共操作：切卡片、点任务点、标记回查 |
| `src/scheduler.py` / `worker.py` | 调度器（节级入口）与 QThread 工作线程 |
| `src/ui/` | 主窗口、选课窗口、设置 / 报告对话框、日志控件 |
| `tools/run_quiz_once.py` | 单节端到端入口，同时被 GUI 当节执行库复用 |
| `tools/section_runner.py` | GUI 节执行器：管浏览器会话、分拣待跑节、延迟回查 |
| `tools/collect_course_docs.py` | 只采讲义 / 重抽条目 |
| `config/config.yaml` | 全部可调参数 |
| `config/course_notes.yaml` | 手工课程约定（不入库） |
| `GUI原型图.html` | 界面原型（单文件 HTML，5 个页签，按当前实现绘制） |
| `_scratch/` | 临时排查脚本，已在 `.gitignore` |

**项目记忆**：`.workbuddy/memory/MEMORY.md`（长期结论）＋ 当日流水（只追加），已在 `.gitignore`。

---

## 5. 全链路

```
登录态 → 课程列表 → 章节树 → 任务点扫描
        ├─ 作业   ：抽题 → 字体解密 → 并发查询 + 多路投票 → 边算边填 → 提交 → 抓成绩
        ├─ 讨论答疑：话题页 → 生成 → textarea → 回帖
        ├─ 视频   ：播放 → 2x → 到线 → 等完成标记（超时挂起，回头复核）
        └─ 文档   ：滚到底 → 停留 → 完成标记
进度：data/progress.db（SQLite 唯一真相源）
```

---

## 6. 硬约束与已知坑（改代码前必读）

### 页面与流程
- 章节树一级 `div.posCatalog_select.firstLayer[id=<纯数字>]`、二级 `#cur<id>`；**纯数字 id 必须用 `[id="..."]`**，`#123456` 是非法选择器。
- 进章节必须点 `chapter_item` 的 `toOld()` 生成 `enc`，**禁止手拼 studentstudy URL**。
- `/mycourse/stu` 是课程**门户**（无 `chapter_item`），章节内容在 `/mycourse/studentcourse`，跳转时要保住 query 与 `enc`。
- 章节内容按卡片分页 `.prev_list li`：第 1 卡常是 video+pdf，第 2 卡才是 quiz；不翻页会漏作业。
- 任务类型只看 iframe `src` 的 `/ananas/modules/{video,pdf,work,insertbbs}/`；`data` 属性是 JSON。
- 作业页 URL **不能直连**（「长时间没有操作 [3004]」），必须 课程页 → 章节 → 点任务点。
- 风控：同账号只开 1 个 studentstudy 标签；倍速上限 2x（窗口被遮挡会掉到 0.3x）；不要用 urllib 直连平台接口。

### 作业页
- 题干与选项被 `font-cxsecret` 加密，DOM 是乱码。链路：CSS base64 → fontTools `cmap/glyf` → `glyphToPath` → MD5[24:] → `data/cxsecret/table.json`（对照表按 `__file__` 绝对定位，不依赖 cwd）。
- 题型：`0` 单选 / `1` 多选 / `2` 填空 / `3` 判断。
- 填空没有 `input[type=text]`，是 UEditor 富文本：`UE.getEditor(id).setContent(text)` + `sync()`，写完必须读回 `textarea` / `#inpDiv` / `getContent()` 三处校验。
- 选中状态写在隐藏域 `#answer<qid>`，**点完必须核对它**，不能只看 class。
- `is_submitted()` 不能只看「提交按钮不存在」——页面没渲染完时按钮还没出来，会误判成已提交并放弃整节。要等题目渲染出来再判定。
- 提交：`btnBlueSubmit()` → `/work/validate`（正常 `status=3`）→ `toadd()` → 顶层文档弹 `#workpop` → `#popok`；`status=2` 是验证码分支。

### 讨论答疑
- 编辑框 `textarea[placeholder="回复话题"]`；提交必须 `.replyEdit .addReply`（顶部 `.replyBtn` 只是滚动定位）。
- 读题必须等 `.topicDetail_title`；**读不到就放弃**，绝不能退回 `document.title`（会拿到「话题详情」，模型据此发公开废帖）。
- 同节多话题：先一次性解析全部 URL 再发帖，否则第一帖后卡片刷新，第二个帧就找不到了。
- 讨论生成 token 要单独放大（reasoning 会吃光 800 tokens）。

### 线程与运行时
- Qt 控件只能主线程碰。日志 sink 走 `LogBridge(QObject).message.emit` 排队，直接 `widget.append` 会 access violation（exit 139）。
- SQLite 连接必须 `threading.local()`，跨线程复用会报 `SQLite objects created in a thread can only be used in that same thread`。
- Playwright sync API 在同一线程二次 `start()` 前必须先 `close()`，否则抛「inside the asyncio loop」。
- 平台完成标记有几十秒延迟（长视频更慢）：播完只等 8 秒，未出现就挂起跑下一节，回头用章节树 `.icon_Completed` 回查补记。

---

## 7. 模型与配置

| 项 | 关键词 |
|---|---|
| 接口 | 百炼 OpenAI 兼容端点，默认公共域 `https://dashscope.aliyuncs.com/compatible-mode/v1`；私有部署用 `ALIYUN_BASE_URL` 覆盖（源码不写死任何工作区端点，否则他人克隆必然 401） |
| Key | `ALIYUN_API_KEY` 环境变量，源码零硬编码 |
| 主 / 备 | `qwen4-max` / `kimi-k3.1-pro`（不同厂商，错误不相关） |
| temperature | 按模型跳过：`kimi-k3` 系不接受该字段，静态名单前缀匹配 + 运行时记忆，首发就不下发 |
| 投票 | 搜题 + LLM 首次 + LLM 独立复核；两票一致即定，单路可用也采用；全失败按题型兜底（单选 A / 判断 true / 多选全选 / 填空不猜）；`VoteResult.values` 永不为空 |
| 跨模型第三票 | 两票一致但同源时，再让备用模型独立投一票；异议则先看讲义弱证据、再看讲义复查，两次都指向第三票才改判 |
| 搜题 | `study.jszkk.com/api/open/seek`，无鉴权；未收录题会返回**最相似无关题**，必须用题干实词覆盖率（阈值 0.7）校验 |
| 填空分隔 | 多空答案按 `#`（含全角 `＃`、`||`）切分；段数与空数不符判该路不可用，**不猜** |
| 并发作答 | `answer_concurrency`（默认 6），单题内部另有 3 路并发，峰值请求 ≈ 本值 × 3 |
| 边算边填 | 按完成顺序逐题产出，主线程拿到一题立刻点一题；工作线程只做 HTTP，不碰 frame |
| 额度熔断 | 撞上额度耗尽即置全局事件，在途与排队题不再发请求，按兜底填完再提交 |
| OCR 池 | `qwen3.8-omni-flash → qwen3.5-ocr → qwen-vl-ocr`（末位是文本检测模型，会返回坐标而非正文，有 `looks_like_layout()` 哨兵拦截） |

**知识库**：`config/course_notes.yaml`（手工，同分优先）+ `data/knowledge/course_<id>.yaml`（讲义自动）。本节隔离——本节无专属条目时只用通用条目，不退回全量。证据两级：赋值形式（`=` / `配置为` / `设为`）为一级，独立词出现为二级。

---

## 8. 命令速查

```bash
# 只读
python tools/run_quiz_once.py --list-courses                    # 列课程，拿 --course
python tools/run_quiz_once.py --course <id> --list              # 列章节（务必带 --list）
python tools/run_quiz_once.py --course <id> --chapter <节id> --status

# 实跑（会提交）
python tools/run_quiz_once.py --course <id> --chapter <节id>
python tools/run_quiz_once.py --course <id> --start N           # 自动选节，跑一节
python tools/run_quiz_once.py --course <id> --loop --max-sections 5

# 不提交 / 只抓现场
--dry-run / --trace-submit

# 开关
--no-collect / --reset-quota / --max-pages N / --skip-video / --skip-doc

# 讲义
python tools/collect_course_docs.py --course <id> --list-docs   # 零成本
python tools/collect_course_docs.py --course <id> --chapter <节id>
```

⚠️ 只传 `--start N` 不带 `--list` 会直接实跑并提交。

---

## 9. 测试

```bash
.venv/Scripts/python.exe -m pytest tests/ -q      # 498 passed
```

覆盖：投票与降级、填空切分与回填、temperature 按模型跳过、端点默认与 `ALIYUN_BASE_URL` 覆盖、讲义检索与证据分级、OCR 哨兵与模型池、字体解密、章节上下文、选节跳过与连跑、进度库迁移、讨论链路、跨线程日志、Playwright 生命周期、延迟回查、滚动节奏。

测试全部离线（HTTP 与页面均为桩），不碰真实账号与计费接口。

---

## 10. 现状与限制

**已验证**：作业全自动（含填空）→ 提交 → 抓成绩；讨论答疑回帖；视频真播放到完成标记；文档几秒滚到底；GUI 选课 → 同步章节 → 执行闭环；连跑与三级跳过。

**明确限制**：
- 视频是实时消耗，单节耗时 = 视频时长 ÷ 2，无法加速突破平台 2x 上限。
- 完成标记有延迟，只能先挂起后回查；平台始终不认的节不会自己写「完成」。
- 答案质量取决于讲义采集覆盖度；课程特定操作细节（版本号、配置数值）失分主要来自这里。
- 依赖页面结构，平台改版即失效，需要重新调研选择器。
- 只有 Windows + Edge 路径经过实测。

---

## 11. 隐私与安全

- **不入库**：`data/`（登录态、知识库、进度库、讲义页图）、`logs/`（含成绩截图）、`.workbuddy/`（项目记忆）、`_scratch/`（临时脚本）、`config/course_notes.yaml`（含真实节 id）、开发过程文档（`PRD.md` / `SPEC.md` / `概要设计文档.md` / `调研报告_D1-D4.md` / `项目报告.md`）、`progress.db.bak_*`、`.env*`、`.venv/`。
- **源码零硬编码**：课程 id / 节 id 全部命令行传入，示例一律写 `<课程id>` / `<节id>`；密钥只走环境变量。
- **讲义与成绩页**含教师姓名与个人成绩，绝不提交。
- 校验方式：`git init` → `git ls-files -o --exclude-standard` 核对清单 → `git check-ignore -v <path>` → `rm -rf .git`。

---

## 12. 变更摘要

详细过程见 `.workbuddy/memory/`（不入库）；这里只记结论。

| 日期 | 改动 | 关键点 |
|---|---|---|
| 12-03 | 章节连跑 | 单节抽 `run_one_section()`，去留由纯函数判定 |
| 12-03 | 选节三级跳过 | 进度库 → 树图标 → 讨论节轻量判定；选节耗时由 5 分半降到 17 秒 |
| 12-03 | 作答模型纳入额度池 | 全链耗尽抛 `QuotaExhaustedError`，连跑退出码 2 |
| 12-03 | 课程 id 去硬编码 | `--list-courses` 运行时取，源码不写死 |
| 12-03 | 进度存储统一 | SQLite 唯一真相源，修掉同名节被合并 |
| 12-03 | handlers 装配 | 执行单元定为「节」，`Scheduler.run_section` |
| 12-04 | 连跑前按页面状态分拣 | 95 pending → 32 节执行 |
| 12-04 | 选课屏 | 扫码 → 列课程 → 全量登记 → 同步章节 |
| 12-04 | 视频 / 文档接入 | 只认 `.ans-job-finished`，查不到不写进度 |
| 12-04 | 跨模型第三票 | 补「双票同源」缺口 |
| 12-04 | 并发作答 + 边算边填 | 6 路并发，逐题产出 |
| 12-04 | 视频「刚播放就跳」 | 开播预热，忽略本地记忆位置 |
| 12-04 | 登录改真·重新登录 | 不注入旧 Cookie，比 `_uid` 后注销旧号 |
| 12-04 | exit 139 崩溃 | 子线程直接刷 QWidget → 改 `LogBridge` 信号排队 |
| 12-05 | 课程门户无目录 / asyncio 误报 | 改走 `studentcourse`；Playwright 泄漏导致二次 `start()` |
| 12-05 | 进度库跨线程 | `progress_conn` 改 `threading.local()` |
| 12-05 | 完成标记延迟 | 播完等 8 秒 → 挂起 → 下节开始前回查补记 |
| 12-05 | 文档滚动提速 | 60 秒摊 20 步 → 12 步 × 0.4 秒，约 8 秒到底 |
| 12-05 | 填空题型接入 | `qtype=2` 走 UEditor `setContent + sync`；多空按 `#` 切分，段数不符判该路不可用、不猜 |
| 12-05 | temperature 按模型跳过 | `kimi-k3` 系首发就不下发，静态前缀 + 运行时记忆，省掉每题一次白烧的 400 |
| 12-05 | 端点改为公共默认 | 私有工作区端点从源码移除，改 `ALIYUN_BASE_URL` 覆盖；他人克隆用自己的 Key 即可跑 |
| 12-05 | 填空题支持 | 读 `blankItemDiv`、UEditor 写入 + 读回校验、`is_submitted` 加等待 |
| 12-05 | temperature 按模型跳过 | `kimi-k3` 前缀名单 + 运行时记忆；顺手收紧「任何 400 都当参数不兼容」的旧漏洞 |

---

## 许可证与致谢

本项目以 **MIT** 许可发布，全文见 `LICENSE`。

第三方组件与数据（字体对照表、字体样本、思源黑体）的来源、作者与许可见
`THIRD_PARTY_NOTICES.md`。其中 `data/cxsecret/table.json` 为 wyn665817 的 MIT 作品
（version 20220515.1），按 MIT 要求保留其署名；如需不含第三方数据自行生成，
运行 `tools/generate_table.py`。

代码实现参考了以下公开资料：学习通 font-cxsecret 解密思路、Playwright 官方文档、
Qt for Python 文档。
