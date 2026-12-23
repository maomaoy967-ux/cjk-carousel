# cjk-carousel · 中文六页图文卡片渲染器（1080×1440）

把一份结构化的 JSON（标题、副标题、条目、品牌信息、可选配图）渲染成 **6 张固定尺寸的 1080×1440 RGB PNG 图文卡片**（常见小红书 / 社媒轮播图比例 3:4），附带 **3×2 总览拼图** 和 **JSON 排版体检报告**。

特点是把“排版翻车点”交给代码兜底，而不是靠肉眼看缩略图：

- **中英文混排断行 + 中文标点行首禁则**：逗号、句号、右括号等不会孤零零挂在下一行开头（触发禁则时把上一行最后一个字一起带到下一行）；超长英文单词/链接会自动拆开，不会撑破卡片。
- **自动缩字号 + 截断显式标记**：所有文字都走 `TextEngine.fit_text()`，先在区域内自动换行、放不下就逐步缩字号，到了最小字号仍放不下就截断加省略号，并把 `truncated: true` 写进 JSON 报告——**截断绝不悄悄发生**。
- **每页渲染后强制几何自检（0 重叠）**：检查每个文字盒/图片盒都在画布内，且文字与图片、文字与文字之间零重叠，一旦重叠直接抛 `LayoutError`（退出码 `3`）。
- **配图缺失自动回退纯文字版**：`spec` 里写了图片名但素材目录里不存在时，标记 `image_missing: true` 并自动回退 `image_mode: "none"`，不会让整套图崩掉。
- **纯本地确定性渲染**：只用 Pillow 在本地画图，**无随机数、无时间戳、不调外部 AI 绘图 API**，同一 JSON 跑两遍得到的 PNG 文件字节完全一致。

> 仓库内文案均为自拟的合成演示文案，不含任何品牌方名称或第三方账号信息。

## 6 页版式结构

页序固定（保证一套图的节奏是：抓眼球 → 给证据 → 列要点 → 扫标签 → 讲步骤 → 收尾互动）：

| 页码 | role | 版式定位 | 默认输出文件名 |
|---|---|---|---|
| 01 | `cover` | 封面（大标题 + 关键词标签 + 可选配图） | `01_cover.png` |
| 02 | `case` | 案例拆解（前后对比 / 论点 + 论据条目） | `02_case.png` |
| 03 | `standard` | 要点清单（编号卡片列表） | `03_standard.png` |
| 04 | `scope` | 关键词标签（标签流 / 网格词卡） | `04_scope.png` |
| 05 | `process` | 步骤流程（1→N 步骤条） | `05_process.png` |
| 06 | `company` | 总结行动（要点收束 + CTA 卡片，字段名沿用） | `06_company.png` |

> `role` 键名保留 `cover/case/standard/scope/process/company` 是为了兼容已有脚本习惯；它们只是 6 个版式插槽的 ID，内容题材完全由你自己的 `title / sub / items` 决定，写美食、健身、读书笔记都可以。

## 安装

只需要 **Python 3.10+** 和 **Pillow**。

- **免安装直接跑**：克隆仓库后根目录有便捷脚本 `render.py`（内部会把 `src` 加入导入路径）：
  ```bash
  git clone https://github.com/maomaoy967-ux/cjk-carousel.git
  cd cjk-carousel
  python render.py --spec examples/demo_spec.json --out output/demo --sheet --report output/demo/report.json
  ```
- **标准安装（带 `cjk-carousel` 命令）**：
  ```bash
  python -m venv .venv
  # Windows: .venv\Scripts\activate
  # macOS/Linux: source .venv/bin/activate
  pip install -e .[test]
  cjk-carousel --spec examples/demo_spec.json --out output/demo --sheet --report output/demo/report.json
  ```

### 中文字体说明

渲染器按顺序自动寻找中文字体：

1. `--font /path/to/font.ttf` 显式指定（推荐，跨机器最可控）；
2. `--assets` 或 `spec` 同目录下的 `assets/fonts/NotoSansSC-VF.ttf`（可变字重，支持 100~900 字重）；
3. 系统自带中文字体：Windows 微软雅黑（`msyh.ttc`）、macOS 苹方（`PingFang.ttc`）、Linux 思源黑体 / Noto Sans CJK / 文泉驿微米黑。

**找不到任何中文字体时**会给出清晰提示并以退出码 `2` 结束，而不是输出一堆方框乱码。如果你用英文-only 字库指定 `--font`，中文会显示为缺字方框，请务必选支持 CJK 的字体。

## 命令行参数与退出码

| 参数 | 说明 |
|---|---|
| `--spec PATH` | 必填，spec JSON 路径 |
| `--out DIR` | 必填，输出目录（不存在自动创建） |
| `--assets DIR` | 可选，配图素材目录。**不传时**自动找 `spec` 同目录的 `assets/`（存在则用，不存在就纯文字渲染，不报错）；**显式传了但不存在的目录**才报错退出 `2` |
| `--font PATH` | 可选，覆盖字体文件路径 |
| `--sheet` | 额外生成 3×2 拼图 `overview.png` |
| `--report PATH` | 把每页字号/行数/是否截断/配图状态/尺寸校验写成 JSON |
| `--debug-boxes` | 在成图上画出文字盒（青框）和图片盒（紫框），排查布局用 |
| `--quiet` | 不打印控制台排版报告 |

退出码：`0` 成功；`2` `SpecError`（JSON 不合法 / role 顺序错 / 路径穿越 / 显式 `--assets` 不存在 / 找不到字体）；`3` `LayoutError`（几何自检发现重叠或超画布）；`4` `OSError`（文件读写失败）。

## `spec.json` 怎么写

最小结构（直接参考仓库自带的 [`examples/demo_spec.json`](examples/demo_spec.json)）：

```jsonc
{
  "brand": {
    "name": "我的栏目名",          // 封面/总结页做成动态圆角文字牌，内页显示在左上角
    "studio": "我的栏目名",
    "descriptor": "一句话栏目简介",  // 页眉品牌旁边的简介（自动限宽，不会撞到右上角页码）
    "footer": "示例文案 · 仅作排版演示" // 页脚默认左下角文字（每页可用 note 覆盖）
  },
  "pages": [
    {
      "role": "cover",             // 必须按 cover, case, standard, scope, process, company 顺序各出现一次
      "kicker": "可选小标签（不写则用默认）",
      "title": "大标题（不能为空）",
      "sub": "副标题，可选",
      "items": ["条目 1", "条目 2"], // 字符串数组，最多 6 条
      "accent": "#2563EB",         // 可选：强调色 #RRGGBB 或 #RGB
      "image": "photo1.jpg",       // 可选：assets 目录下的相对文件名（拒绝绝对路径和 ..）
      "image_mode": "right",       // 可选：full（底部整宽带）/ right（右侧面板）/ none（纯文字）
      "image_focus": [0.5, 0.38],  // 可选：等比裁切焦点 [x, y] 0~1，不会拉伸变形
      "cta": "最后一页的 CTA 文案（仅 company 页用到）",
      "cta_note": "最后一页的补充说明（仅 company 页用到）",
      "note": "覆盖本页页脚文字（可选）"
    }
  ]
}
```

所有 6 页的 `items` 每页 **≤ 6 条**，`title` 非空；写 `image` 时即使没建 `assets/` 目录，也会自动回退为纯文字卡片并在报告的 `image_missing` 字段告诉你。

## 运行测试

```bash
pytest
```

测试覆盖：演示 spec 输出 6 张 1080×1440 RGB PNG + `overview.png` + JSON 报告（且 **0 截断**）、无 `assets/` 目录纯文字开箱即跑、超长品牌名不撞右上角页码、临时 JPG 配图渲染、缺失图片自动回退、行首标点禁则与长英文断词、超长文本截断标记、非法 spec（错 role 顺序 / 超 6 条 items / `../` 路径穿越 / 非法 hex 颜色 / 空 title / 不存在 `--assets`）退出码 `2`、同 spec 重复渲染字节完全一致。

## 已知边界与开发说明

- **只支持固定 6 页、每页 1 张主图**：这是刻意收窄的范围，换取排版规则可控、自检 100% 覆盖；想做任意页数或复杂拼图请改 `LAYOUTS`。
- **不是所见即所得编辑器**：文案写得太长时，`fit_text` 虽然会缩字号并保证不重叠，但字号过小会影响阅读；建议看 JSON 报告里的 `size` 字段，`truncated: true` 的页主动精简文案。
- **开发方式说明**：核心 `TextEngine`（换行/缩字号/截断）与 `Page.validate()` 几何自检及 6 套版式骨架源于作者工作流中沉淀的 Pillow 渲染脚本；开源版剥离了原品牌名称、Logo 图片依赖与固定配色，改为中性蓝青主题、动态文字品牌牌、跨平台字体自动探测、可空素材目录与无资产纯文字回退，并补充了 pytest 测试套件。重构与测试编写使用了 AI 编程助手辅助，所有测试均在本机真实执行通过。
