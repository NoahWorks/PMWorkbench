# PMWorkbench 代码规范

面向改这份代码的人（包括三个月后的自己）。目标：**看得懂、改得动、不留垃圾**。

改完代码跑 `python3 tools/code_audit.py --strict`，不通过不算完成。

## 一、分层

```
projects_core/     业务逻辑：数据、算法、文件读写。不 import PySide6，可单独测试
  ├── database.py      索引库（SQLite）
  ├── archiver.py      项目增删改（唯一的写入口）
  ├── scanner.py       磁盘扫描（增量）
  ├── shipping.py      发货台账
  ├── todos.py         手动待办
  ├── history.py       变更历史
  ├── dashboard.py     驾驶舱聚合
  ├── cpk/             CPK/PPK 生成（engine 算值、service 编排、form 申请单）
  └── srm/             Valeo 门户抓取与导出

projects_ui/       界面：只负责显示和转发事件
  ├── theme.py         设计 token（颜色、字号、样式表）
  ├── shell.py         外壳与页面栈
  ├── widgets.py       共用控件
  └── *_page.py        各页面

tools/             巡检与调试脚本，不打包进软件
```

**规矩**：`projects_core` 里不出现 `PySide6`。界面要数据就调服务层，不直接读文件。
这样服务层能写测试、能换界面。

## 二、命名

| 对象 | 规则 | 例子 |
|---|---|---|
| 模块 | 小写下划线 | `ship_dialog.py` |
| 类 | 大驼峰 | `ShippingPage`、`CpkEngine` |
| 函数 / 方法 | 小写下划线 | `create_project`、`_fill_parts` |
| 常量 | 大写下划线 | `LEFT_W`、`HISTORY_WIDTHS` |
| 私有 | 前缀下划线 | `_refresh_list`、`_stamp` |

**名字要说人话**：「`_fill_parts` 填充零件表」比「`_update` 更新」有用。
避免 `data`、`info`、`tmp`、`obj` 这类无信息量的名字。

## 三、注释

### 什么时候必须写

1. **每个模块开头**：一句话说这个文件负责什么。
2. **公开函数**（`projects_core` 里不带下划线的）：写 docstring，说明**做什么**和**边界条件**。
3. **不显然的决策**：为什么这样写、踩过什么坑。
4. **与直觉相反的规则**：比如「双边模板的 Cp 用整体标准差，单边用组内」这类。

### 什么时候不要写

- 复述代码在干什么（`# 遍历列表` 后面跟着 `for x in list:`）
- 更新日志（git 已经记了）
- 注释掉的旧代码（直接删，git 里有）

### 写法

```python
def create_project(self, name: str, ...) -> Project:
    """创建项目：只写数据库，不建文件夹。

    规则：项目名必填；零件号全局唯一。
    """
```

坑点用完整句子写清楚，不要只写「注意」：

```python
# QTreeWidget.clear() 清空含大量已展开节点的树要 8 秒，改用 takeChildren() 只要 18 毫秒
```

## 四、函数长度

- 一般不超过 **80 行**
- 超过就拆：把一段独立的逻辑提成私有方法，名字说明它干什么
- **例外**：Qt 布局构建函数（`_build_ui`、`build_qss`）天然长，允许超，
  但要分段加注释，每段之间空一行：

```python
def _build_ui(self):
    # ---------- 工具行 ----------
    ...
    # ---------- 表格 ----------
    ...
```

## 五、数据与状态

- **索引与实体分离**：文件夹是真实数据源，数据库只是可重建的索引
- **只有一个写入口**：项目改动一律走 `Archiver`，不要绕过它直接写库
- **先校验后写入**：所有 `ValueError` 在写入前抛，不留半截数据
- **字符串当数据传要当心**：界面控件读出来的值都是 `str`（`"1"` 不是 `1`），
  服务层统一用规范化后的字段，不要回头拿原始行数据比较

## 六、异常处理

- 用户输入错误 → 抛 `ValueError`，界面捕获后弹提示
- 外部环境问题（文件不存在、LibreOffice 没装）→ 返回 `None` / 空列表，让上层降级
- **不要吞异常**：`except Exception: pass` 会让问题藏起来。至少记日志或打印
- 后台线程的异常必须传回主线程显示，否则用户只看到「卡住了」

## 七、冗余代码清理

**每次发布前必须做**，不做就会越积越多。这是硬性要求，不是建议。

### 检查什么

| 类型 | 怎么查 | 处理 |
|---|---|---|
| 未使用的导入 | `pyflakes` | 删 |
| 未使用的局部变量 | `pyflakes` | 删 |
| 定义了没人调用的函数 | `tools/code_audit.py` | 删（除非是明确的扩展点，写进 KEEP 并注释说明） |
| 没人导入的模块文件 | 同上 | 删 |
| 注释掉的旧代码 | 人工 | 删（git 有记录） |
| 被新实现替代的旧类 | 人工 | 删（如文件树面板被数据库架构替代后整类删除） |

### 一条命令

```bash
python3 tools/code_audit.py          # 报告
python3 tools/code_audit.py --strict # 打包前跑，有问题直接失败
```

### 删代码的注意点

1. **删之前先确认没被动态调用**：`getattr`、信号连接的字符串名、Qt 的 `connect("xxx")`
2. **删函数时连它的装饰器一起删**（`@staticmethod` 漏删会粘到下一个函数上，
   导致 `self` 被当成普通参数，调用时报 `TypeError`）
3. **删完立刻跑测试**：`code_audit.py` 的「签名异常」检查就是为这个加的
4. **删类的连带项**：只给它用的 import、常量、辅助函数一起清

## 八、界面代码约定

- 颜色、字号、边距一律用 `theme.C` / `FS` / `SP` / `RAD`，不写死数值（见 `docs/DESIGN.md`）
- 控件的 `objectName` 一个控件只能有一个（QSS 的 `#a#b` 双名选择器永不匹配）
- 动态刷新要递归清子布局：`widgets.clear_layout()`，只删直接子控件会泄漏
- 后台任务用 `Worker`：子线程只算数据，不碰数据库和控件；结果回主线程再刷新

## 九、提交前检查清单

```
□ python3 -m pyflakes projects_core projects_ui     # 无输出
□ python3 tools/code_audit.py --strict              # 0 条
□ python3 tools/design_audit.py                     # 全部符合规范
□ python3 tools/ui_check.py                         # 无截断/重叠
□ python3 tools/interaction_audit.py                # 18 项通过
□ python3 tools/form_audit.py                       # 14 项通过
□ python3 tools/keys_audit.py                       # 9 项通过
□ python3 tools/ui_behavior.py                      # 15 项通过
```

## 十、已知的技术债

诚实记录，不要装作没有：

| 位置 | 问题 | 为什么先不处理 |
|---|---|---|
| `theme.build_qss()` 219 行 | 一个函数返回整份样式表 | QSS 是一整块字符串，拆开反而难维护 |
| `cpk/engine.py` 820 行 | 单个文件偏大 | 内聚度高（模板填充逻辑都在一起），拆分需要仔细验证 |
| `srm_page._build_ui()` 163 行 | UI 构建函数偏长 | 纯布局代码，已分段注释 |
| 服务层测试 | 目前只有界面巡检，没有独立的单元测试 | 需要先定测试数据目录的隔离方案 |
