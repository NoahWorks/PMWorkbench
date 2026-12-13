# PMWorkbench 界面设计规范

> 适用范围：`projects_ui/` 下所有页面、对话框、通用控件。
> 依据：ui-ux-pro-max v2.15.0 的准则库（88 种风格 / 192 套配色 / 119 条 UX 规则）
> 结合 Windows 11 Fluent 视觉语言与桌面高密度数据界面习惯。
> 代码实现：`projects_ui/theme.py`。**改视觉只改 token，不要在页面里写死色值和字号。**

---

## 1. 设计原则

| 原则 | 具体做法 | 反例 |
|---|---|---|
| 信息密度优先 | 13px 正文、32px 行高、8/12px 内边距，一屏尽量多放数据 | 为了「呼吸感」把行高拉到 48px |
| 靠边框分层，不靠投影 | 卡片 1px `border_strong` 描边 + 白底 | 给每张卡片加阴影，页面显脏 |
| 一个视图一个主操作 | 同一容器内只允许一个 `#accent` 实心按钮 | 「保存」和「确定」都做成主色 |
| 状态靠颜色 + 文字双通道 | 徽章同时有底色和文字，不单靠颜色区分 | 只用红/绿小圆点表示状态 |
| 对齐到 4 的倍数 | 所有间距、高度、圆角取 4 的倍数 | 13px、17px、23px 这类零散值 |
| 控件高度只有三档 | 26 / 32 / 36 | 同一行里 28、30、34 混用 |

---

## 2. 颜色

### 2.1 表面

| Token | 值 | 用途 |
|---|---|---|
| `bg` | `#f3f3f3` | 窗口底 |
| `card` | `#ffffff` | 卡片、输入框、表格底 |
| `card_alt` | `#fafafa` | 斑马纹、禁用态底 |
| `bg_alt` | `#f7f7f9` | 表头底、时间轴顶栏 |

### 2.2 文字（括号内为白底对比度，WCAG AA 要求 4.5:1）

| Token | 值 | 对比度 | 用途 |
|---|---|---|---|
| `text` | `#1b1b1f` | 17.2 | 正文、表格主内容 |
| `text_sub` | `#5c5c66` | 6.6 | 次文字、表头、标签 |
| `text_faint` | `#6a6a72` | 5.4 | 辅助说明、空态提示、单位 |

> ⚠️ `text_faint` 原来是 `#8a8a94`，对 `#f3f3f3` 只有 **3.08:1**，不达标，已调深。
> 调浅前先用 `CONTRAST_ON_WHITE` 里的公式核对。

### 2.3 边框与分隔

| Token | 值 | 用途 |
|---|---|---|
| `border` | `#e5e5ea` | 弱分隔（表格行线） |
| `border_strong` | `#dcdce2` | 卡片描边、控件边框 |
| `border_soft` | `#ededf1` | 极弱网格线 |

### 2.4 强调与语义

| Token | 值 | 浅底 | 用途 |
|---|---|---|---|
| `accent` | `#0067c0` | `accent_soft` `#e8f1fb` | 主操作、选中态、链接 |
| `accent_hover` | `#0078d4` | — | 悬停 |
| `accent_pressed` | `#005a9e` | — | 按下 |
| `success` | `#107c10` | `#eaf6ea` | 已完成、合格 |
| `warn` | `#9a6100` | `#fff4ce` | 逾期、待处理 |
| `danger` | `#c42b1c` | `#fdecea` | 删除、失败、超差 |

> 语义色**必须配文字**，不能只靠色块传递含义（色盲可达性）。

### 2.5 状态徽章

`STATUS_COLORS` 里每个状态是 `(文字色, 底色)` 一对，通过 `status_colors(name)` 取。
新增状态必须同时给出对比度 ≥ 4.5 的组合。

---

## 3. 字号（`FS`）

| Token | px | 用途 |
|---|---|---|
| `micro` | 11 | 角标、极窄处的单位（少用） |
| `caption` | 12 | 表头、徽章、辅助说明 |
| `body` | 13 | 正文、表格、按钮、输入框（默认） |
| `subtitle` | 14 | 区块标题（「零件」「特性规格」） |
| `title` | 17 | 页面标题、项目详情主标题 |
| `display` | 20 | 对话框主标题、空态主文案 |
| `metric` | 26 | KPI 数字 |

**只允许这 7 个值。** 行高按字号的 1.5 倍留（13px 正文 → 行高 20px）。

---

## 4. 间距（`SP`）

`xxs 2 / xs 4 / sm 8 / md 12 / lg 16 / xl 20 / xxl 24 / xxxl 32`

- 控件内边距：`sm`（8px）
- 同一行控件间距：`sm`（8px）
- 卡片内边距：`md ~ lg`（12~16px）
- 区块之间：`lg ~ xl`（16~20px）
- 页面边距：`lg`（16px）

**只允许这 8 个值。**

---

## 5. 圆角与高度

| 类别 | Token | 值 |
|---|---|---|
| 圆角 | `xs` | 4px（表格内小标签、树节点） |
| | `control` | 6px（按钮、输入框、下拉） |
| | `card` | 8px（卡片、列表项） |
| | `pill` | 999px（徽章、搜索框） |
| 高度 | `sm` | 26px（次要控件） |
| | `md` | 32px（默认：按钮、输入框、下拉） |
| | `lg` | 36px（主操作、对话框主按钮） |
| 表格 | 行高 | 32px |
| | 表头 | 36px |
| | 编辑表格行高 | 36px（要放下 34px 的下拉） |

---

## 6. 组件规范

### 6.1 按钮（三档 + 两档危险）

| objectName | 外观 | 使用场景 |
|---|---|---|
| `accent` | 实心 accent 底、白字 600 | **每个视图只能有一个**：主操作 |
| （默认） | 白底 + `border_strong` 描边 | 次要操作 |
| `quiet` | 透明底、`text_sub` 字，悬停显底 | 工具条内联、卡片右上角 |
| `danger` | 实心红底白字 | 确认框里的「删除」 |
| `dangerText` | 描边按钮 + 红字，悬停淡红底 | 页面里的删除入口 |

- 最小高度 32px，左右内边距 12px
- 禁用：`text_faint` 字 + `card_alt` 底
- 所有按钮由 `ClickStyle` 自动设手型光标，不用逐个 `setCursor`

### 6.2 输入

- 高度 32px，圆角 6px，1px `border_strong`
- 悬停边框 `#c8c8d2`，聚焦 **2px accent 边框**（用 padding 补偿，避免文字跳动）
- 必须有一个可见标签；占位符不能替代标签（`setAccessibleName` 也算）
- 搜索框：`#search`，胶囊圆角，左侧留 36px 图标位

### 6.3 表格

- 行高 32，表头 36，表头 12px 600 `text_sub`，底色 `bg_alt`
- 斑马纹用 `card_alt`，选中 `accent_soft`
- 无网格线，靠留白分行
- 单元格左右内边距 8px → **列宽必须按「文字宽 + 16」留**，否则中文会被截成「…」
- 窄窗口下按优先级 `setColumnHidden` 收起低频列，不要出横向滚动条
- 空表时在 `viewport` 上盖居中提示（`WA_TransparentForMouseEvents`）

### 6.4 卡片

- 白底 + 1px `border_strong` + 8px 圆角，**不加阴影**
- 内边距 16/10（上下/左右）或 16/12
- 内容型卡片设 `SizePolicy(Preferred, Maximum)`，否则会被纵向布局拉高、下方空一大片

### 6.5 徽章

- 胶囊圆角，12px 字，`(文字色, 底色)` 成对出现
- 高度不超过 22px，与所在行垂直居中

### 6.6 空态

- 居中一句说明 + 一个可执行的动作（如「＋ 新建项目」）
- 文案说明「为什么空」和「下一步做什么」，不要只写「暂无数据」
- 高度至少 68px（13px 文字 + 上下留白 24px）

### 6.7 导航

- 左侧 220px，底色 `#e9e9ee`
- 选中项：白底 + 左侧 3px accent 竖条 + accent 字 600
- 文字 14px，行高 40px

---

## 7. 交互态

| 状态 | 表现 | 时长 |
|---|---|---|
| 悬停 | 底色 `hover`，边框加深一档 | 150ms |
| 按下 | 底色再深一档 | 即时 |
| 聚焦 | 2px accent 边框 | 即时 |
| 禁用 | `text_faint` + `card_alt` | — |
| 选中 | `accent_soft` 底 | — |

Qt 的 QSS 没有 `transition`，需要过渡动画时用 `QPropertyAnimation`，时长取 `MOTION` 里的值。

---

## 8. 无障碍

1. 所有正文文字对比度 ≥ 4.5:1（大字 ≥ 3:1）
2. 所有可交互控件必须能获得键盘焦点（`focusPolicy != NoFocus`），除非有等价替代操作
3. 每个输入控件要有标签、占位符或 `setAccessibleName`
4. 删除类操作必须用危险色，并与主操作分开
5. 不用 emoji 当图标（字体缺字形会显示空白）
6. 状态不能只靠颜色，必须有文字

---

## 9. 交付前检查清单

改完界面按顺序跑：

```bash
export LD_LIBRARY_PATH=.libs QT_QPA_PLATFORM=offscreen

python3 tools/design_audit.py        # token 与写死值
python3 tools/ui_check.py            # 布局：截断/重叠/溢出/压扁/泄漏
python3 tools/interaction_audit.py   # 真实点击行为
rm -rf /tmp/pm_form && python3 tools/form_audit.py   # 表单校验
python3 tools/ux_inventory.py        # 全量控件取证（约 4 分钟）
python3 tools/ux_rules.py            # 按 UX 准则判定
```

`ux_rules.py` 输出应只剩「表格隐藏列」这类确认项，不应有 high 级问题。

---

## 10. 已知坑

- **表格列宽**：单元格左右各 8px 内边距，列宽要比文字宽多 16px
- **小字号像素采样不可靠**：12px 文字抗锯齿后没有纯色像素，测对比度要读 QSS 声明值
- **QSS 选择器**：`#a#b` 双 objectName 永不匹配；一个控件只能有一个 objectName
- **父链样式表会串色**：取控件文字色只能看它自己的 `styleSheet()`
- **`setParent(None)` 会造顶层窗口**：清控件用 `hide()` + `deleteLater()`
- **纵向布局会拉高卡片**：内容型卡片要设 `SizePolicy(Preferred, Maximum)`
- **QSplitter 在纵向布局里会填满**：需要按内容分配高度时，`addWidget(split, 0)` + `addStretch(1)`
- **resizeEvent 里读到的是旧尺寸**：布局相关计算延后一帧（`QTimer.singleShot(0, ...)`）
