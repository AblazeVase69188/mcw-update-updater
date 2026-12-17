# mcwfix —— 中文 Minecraft Wiki 开发版标记批量处理工具

把「即将到来 / 即将移除 / 实验性」标记所在的页面源码一次性抓到本地，你自己改；
改完先检查有没有被别人抢先编辑；正式版发布后一键回写，**只要有人动过就直接跳过**。

只用 Python 标准库，不需要 `pip install`，Python 3.9+ 即可。

---

## 0. 安装与配置

```bash
git clone <repo-url> mcw-update-updater && cd mcw-update-updater
cp config.example.json config.json          # Windows: copy config.example.json config.json
```

然后改 `config.json` 里这三处：

| 键 | 要改成什么 |
| --- | --- |
| `accounts.live` | 你的**机器人密码**，写成 `用户名@机器人名`。不想写进文件就用环境变量 `MCW_USER` / `MCW_PASS` |
| `user_agent` | 用户代理，请按[MediaWiki文档要求](https://www.mediawiki.org/wiki/API:Etiquette#The_User-Agent_header)填写 |
| `sandbox_target` | 沙盒试验页标题，`{user}` 会换成你的账号名。默认 `User:{user}/沙盒` |
| `categories` | 这一轮要处理的更新分类，见第 1 节 |

确认能连通、身份正确：

```bash
python mcwfix.py probe
```

> **提交前先 `git status`。** `config.json` 和 `session.cookies.txt` 等价于你的账号密码，
> 已经写进 `.gitignore`；仓库里只应该有 `config.example.json`。

---

## 1. 工作流

```bash
# ① 抓主站数据（只保存「源码里真的有标记」的页面）
python mcwfix.py fetch --name 26.4-26.70

# ② 看清单，然后只改 batches/26.4-26.70/pages/*.txt 里的这些文件
python mcwfix.py report --name 26.4-26.70

# ③ 改完先自检
#    lint   = 语法检查：括号 / 标签是否配对
python mcwfix.py lint   --name 26.4-26.70 --changed
#    review = 内容检查：对照发布前基线查有没有改错
#             --local 只比对本地 base/ → pages/（离线）；不加则在线检查 wiki 最新修订（发布后复核也用它）
python mcwfix.py review --name 26.4-26.70 --local
python mcwfix.py review --name 26.4-26.70 --since 2026-12-08T16:00:00Z

# ③' 再确认「有没有人抢先编辑」；被抢先了就三方合并进本地（不写 wiki）
python mcwfix.py check --name 26.4-26.70
python mcwfix.py rebase --name 26.4-26.70

# ④ 正式版发布后：先看自己改了什么
python mcwfix.py diff --name 26.4-26.70

# ⑤ 真写：先逐页确认跑几笔，看过 wiki 上的 diff 没问题再放手
#    --sort 选提交顺序：default / unicode / pageid / random / markers
python mcwfix.py apply --name 26.4-26.70 --site live --yes --confirm
python mcwfix.py apply --name 26.4-26.70 --site live --yes --confirm --sort markers

# ⑥ 心里有底之后，全自动跑完
python mcwfix.py apply --name 26.4-26.70 --site live --yes
python mcwfix.py apply --name 26.4-26.70 --site live --yes --sort markers --reverse
```

默认分类（`config.json` 可改）：

```
Category:Java版即将到来/26.4
Category:基岩版即将到来/26.70
Category:Java版即将移除/26.4
Category:基岩版即将移除/26.70
Category:实验性内容/2026 年第 4 次更新
```

26.70 和 27.0 同时在开发，所以 **27.0 的分类故意没有放进去**；需要处理时用
`--cat "Category:基岩版即将到来/27.0"` 单独抓一个批次即可。

### 读写哪一边

| 命令 | 行为 |
| --- | --- |
| `fetch` / `check` / `rebase` | 读主站，默认登录；加 `--anon` 完全匿名 |
| `report` / `lint` / `diff` | 完全不联网，只读本地文件 |
| `rescan` | 不联网；指定 `--template` 时会联网解析别名（默认登录，`--anon` 可匿名） |
| `apply --site live` | 写主站，**必须登录** |
| `sandbox --site live` | 写主站的试验页，**必须登录** |
| `review` | 在线模式读主站，默认登录（`--anon` 可匿名）；加 `--local` 只比对本地 `base/` → `pages/`，完全不联网 |
| `probe` | 默认登录并报告身份；`--anon` 看匿名视角 |
| `login` | 手动登录并缓存 cookie |

写操作没有默认站点：`--site` 是必填项，`apply` / `sandbox` 不写就报错退出。这是故意的，
免得某天手滑把一整批改动推进主站。

### 想先试一次写入？用 sandbox

`sandbox` 把批次里某一页的本地内容写进 `config.json` 里 `sandbox_target` 指定的页面
（默认是你自己的用户子页 `User:你的用户名/沙盒`），走完整个「取源码 → 改 → 带基线提交」。
因为是主站上的真实编辑，它和 `apply` 一样要求登录；写坏了也只是你自己的子页，不影响正文。

```bash
python mcwfix.py sandbox --name 26.4-26.70 --page 亡灵生物 --site live        # 先看 dry-run
python mcwfix.py sandbox --name 26.4-26.70 --page 亡灵生物 --site live --yes  # 真写
```

### 关于「1232 页里只存 305 页」

分类成员里绝大多数只是「模板把分类带过来了」，页面自己的源码里根本没有标记
（例如 `Java版数据值` 只是引用了带标记的子页）。默认策略：

- **源码里有标记的页 → 存成 `.txt` 给你改**；
- 源码里没有标记的 → 不落盘，标题记在 `manifest.json` 的 `no_marker_pages` 里备查；
- 想连它们一起存：`fetch --keep-all`。

所以 `pages/` 里的文件数 == 报告里的「命中页面」数，**文件数就是要处理的页面数**。
文件名 `页码-标题.txt`（例：`5778-下界.txt`），前缀页码保证改标题也不会撞名。

---

## 2. 批次目录里都是什么

`batches/26.4-26.70/`：

| 路径 | 用途 | 你需要动吗 |
| --- | --- | --- |
| `pages/`（305 个 `.txt`） | **你要编辑的页面源码**，按 `页码-标题.txt` 命名 | ✅ 只改这里 |
| `base/`（305 个 `.txt`） | 抓取时的原始副本，用来 diff、判断「你改没改」 | ❌ 只读参考 |
| `manifest.json` | 每页的基线修订号、编辑者、标记位置、模板别名表、未标记页面名单 | ❌ 别手改 |
| `state.json` | 哪些页已经提交成功（防重复提交） | ❌ 别手改 |
| `report.md` | 标记清单：按模板汇总 + 按页面明细（行号、章节、完整调用、版本号） | 看 |
| `report.tsv` | 同一份清单的表格版，可直接拖进 Excel/表格软件筛选 | 看 |
| `report-v27.0.md` / `.tsv` | `report --version 27.0` 的筛选结果（这轮不该动的 6 处），可随时重生成 | 看 |
| `check-<时间>.md` / `.json` | 每次 `check` 的快照：哪页没变、哪页被别人改了、谁改的 | 存档 |

写操作只会落在 `pages/` 和你提交的 wiki 页面上；`base/`、`manifest.json` 由工具维护。

---

## 3. 冲突保护

| 时刻 | 手段 |
| --- | --- |
| 抓取时 | 每页记录 `revid`（基线）与源码，`pages/` 存可编辑副本、`base/` 存原始副本 |
| **提交前** | 先批量查当前 `revid`，与基线不同 → **直接跳过，不提交**（这是主锁） |
| 提交时 | `action=edit` 带 `baserevid=<基线>`，服务器侧再挡一次 |
| **保存后** | 回读新修订，若存下来的内容 ≠ 本地内容 → 报「已保存但被自动合并」，提示人工核对 |

关于第三道：MediaWiki 对**不重叠**的改动会做三方合并，可能带着过期 `baserevid` 也保存成功
（实测确实发生过）。所以 `baserevid` 不是绝对否决，真正保证「有人编辑过就跳过」的是
提交前的 revid 比对；保存后的回读是最后兜底。想省掉回读开销用 `apply --no-verify`。

保存后工具会把该页基线推进到新修订、并记进 `state.json`，重复跑 `apply` 不会重复提交。

---

## 4. 命令

### fetch —— 抓取并生成清单

```bash
python mcwfix.py fetch --name <批次名> [--cat 分类 ...] [--template 模板 ...]
                       [--ns 0] [--extra 页面标题 ...] [--limit N]
                       [--keep-all] [--force [--force-discard-edits]]
```

- 只收 `--ns`（默认 `0`，主命名空间）里的页面。
- 模板名先解析重定向再收别名：`Snapshot`/`In development`/`Preview` → `Added in development`，
  `INUpcoming`→`InUpcoming`，`Removed in snapshot`→`Removed in development`，
  大小写混写（`in update`/`inUntil`/`upcoming`）都能认。
- `--force` 重抓会清掉不再引用的旧文件；若批次里已有本地改动，会拒绝并要求再加
  `--force-discard-edits`，避免手滑丢改动。

### report —— 只看清单

```bash
python mcwfix.py report --name 26.4-26.70 [--template "In update"] [--version 26.70]
                       [--sort pageid|markers|title] [--limit 20]
```

- `--sort`：`pageid`（默认，和 `pages/` 里的文件名顺序一致）/ `markers`（按标记数量，最该先改的排前面）/ `title`。
- `--version`：只看参数里版本号匹配的标记（`26.70`、`27.0`、`26.4` 都行）。
- 带筛选时另存为 `report-<筛选>.md`，不覆盖总报告。

### rescan —— 不联网重扫

```bash
python mcwfix.py rescan --name 26.4-26.70 [--template "In update" --template "Until"]
```

只重读本地 `pages/*.txt` 重新统计标记与版本分布；改了模板清单或手改过文件之后用它。

### lint —— 语法自检

```bash
python mcwfix.py lint --name 26.4-26.70 [--changed] [--only 页面A 页面B] [--fail-on-issue]
```

改完页面后跑一次，检查**括号与标签有没有配错**：

| 检查项 | 说明 |
| --- | --- |
| `{{ }}` | 模板括号数与嵌套；少写或多写一个 `}`、删模板时带走半个括号，都会被抓到 |
| `[[ ]]` | 链接方括号 |
| `{\| \|}` | 表格起止（先遮掉模板再数，避开 `{{pipe escape\|{\|…}}` 这类字面量） |
| `<ref>` `<gallery>` `<nowiki>` 等 | 成对标签（`<ref name=x/>` 这种自闭合不算） |

- 会先屏蔽 `<!-- -->`、`<nowiki>`、`<pre>`、`<syntaxhighlight>`、`<code>` 里的内容，
  这些地方出现不配对符号是正常的，不误报。
- `--changed`：只检查你改过的页面（快速自检）。
- 有问题时打印行号、问题类型和那一行原文，并写 `lint-<时间>.md`；`--fail-on-issue` 退出码 3。

实测：305 页**未修改**的正式站源码全部通过（0 误报）；故意删一个 `}`、删 `{{`、少一个 `]`、
表格不关、`<ref>` 不关，都能准确指到行。

**`apply` 默认会跑这一步**：某页没通过语法检查就跳过，不提交（`--no-lint` 关闭）。

### check —— 有没有被人编辑过

```bash
python mcwfix.py check --name 26.4-26.70 [--max-print 40] [--rebase-clean] [--fail-on-conflict]
```

- 逐页对比基线/当前修订号，输出「未变动 / 被他人编辑 / 页面已不存在 / 标题已更改」，
  并标出哪些页你本地也改过；当前编辑者、时间、编辑摘要一并列出。
- `--rebase-clean`：**你本地没改**但被别人改过的页，直接刷新到最新基线。
- `--fail-on-conflict`：有冲突时退出码 3。

### rebase —— 别人抢先编辑了怎么办

```bash
python mcwfix.py rebase --name 26.4-26.70 [--only 页面A 页面B] [--yes]
python mcwfix.py rebase --name 26.4-26.70 --resolved [--only 页面A] [--yes]
```

把线上新版本合进本地，**由本地做三方合并，不碰 wiki**（写操作仍然只走 `apply`）。
分三种情况：

| 情况 | 处理 |
| --- | --- |
| 你本地没改过 | 直接刷新：源码和基线都换成线上最新版 |
| 你改了、别人也改了，但**改的地方不重叠** | 自动合并：两边的改动都保留 |
| 双方改了同一处且结果不同 | 写入 git 风格冲突标记，交给你手工解决 |

同为「改同一处」但**两边改成完全一样**的（很常见：都删了同一个 `{{In update}}`），
会直接采用，不算冲突。

冲突标记长这样，解决完删掉三行标记即可：

```
 <<<<<<< 本地（基于 r1537507）
 | {{In update|26d4|for=[[冰晶]]}}
 =======
 | [[冰晶]]
 >>>>>>> 线上 r1552579
```

解决流程：

1. `rebase --yes` → 冲突页的文件里出现标记，`merge/` 下同时存了线上版本备用
2. 手工改 `pages/*.txt`，删干净 `<<<<<<<` / `=======` / `>>>>>>>`
3. `lint --changed` 确认括号没坏
4. `rebase --resolved --only <页面> --yes` → 把基线推进到线上版本，**保留你的内容**
5. 再 `check` 应显示「未变动」，`apply` 就不会跳过它了

`--resolved` 会核对线上版本有没有又变（变了就让你重跑 rebase），也会拒绝仍带冲突标记的文件。

> 老命令 `check --rebase-clean` 仍然可用，它只处理「本地没改」的那一类，等价于 `rebase` 的子集。

### diff —— 我改了哪些（分屏翻页）

```bash
python mcwfix.py diff --name 26.4-26.70 [--only 页面A 页面B] [--sort pageid|markers|title]
                      [--per-page 8] [--page N] [--no-pager] [--max-lines 200]
```

逐页 unified diff（基线 → 本地），默认按页面 ID 排序，和文件名一致。

- 在终端里跑会自动分屏：每屏 `--per-page` 页（默认 8），**回车下一屏 / b 上一屏 / q 退出**。
- `--page N`：只打印第 N 页，直接跳到你想看的那一条。
- `--no-pager`：不分屏，一次全打印（重定向到文件时自动这样）。

```
─── [3/25] 雪（475）  6 行差异，3 处标记 ───
--- 雪（基线 r1544926）
+++ 雪（本地）
@@ -9,5 +9,5 @@
-雪会自然生成于…{{In update|26d4|for=雪还会在[[冰封洞穴]]…生成。}}
+雪会自然生成于…雪还会在[[冰封洞穴]]生物群系自然生成。
第 1/4 屏：回车下一屏 / b 上一屏 / q 退出 >
```

### apply —— 回写

```bash
python mcwfix.py apply --name 26.4-26.70 --site live [--only ...] [--limit N]
                       [--sort default|unicode|pageid|random|markers] [--reverse] [--seed S]
                       [--confirm] [--summary "摘要，支持 {batch} {title}"] [--yes]
                       [--allow-create] [--bot] [--interval 1.0]
                       [--no-verify] [--no-lint]
```

- `--site` 是**必填**，目前只有 `live`。写操作不留默认值，忘了写就直接报错，不会替你选。
- 只提交「本地内容 ≠ 基线」的页；成功过的记在 `state.json`，不重复提交。
- 不加 `--yes` 一律 dry-run。
- `--confirm`：**逐页确认模式**（配合 `--yes` 使用）。每页先打印标记位置和改动摘要，然后：

  ```
  [3/57] 下界   r1549016   标记 1 处
          第 71 行 {{In update|26d4|for=…}}
       +对于除基部外的[[冰锥]]…
       合计 +1 / -1 行
  提交？[y] 提交 / [n] 跳过 / [d] 看完整 diff / [a] 之后全自动 / [q] 退出 >
  ```

  提交成功后会打印这一笔的对比链接，你打开 wiki 看完再按回车继续：
  `https://zh.minecraft.wiki/w/下界?diff=1552870`

  `a` 之后不再逐页确认（等于普通自动模式），`q` 立刻停手，剩下的页保持未处理。
- `--interval`：每次编辑**完成后**再停多久，默认 **1.0 秒**；实际节奏还要加上本次 edit 请求的耗时（约 0.35 秒）。登录账号可以更短，但不建议低于 0.5 秒。
- **必须登录。** 启动时发现没有账号、cookie 也无效、或登录失败，会立刻退出并提示怎么配，
  一个编辑请求都不会发；若 `accounts` 全空且没有 cookie 文件，连网络都不碰。
- 页面被移动时自动按当前标题提交，并打印提示。
- 提交前逐页跑 `lint` 语法检查，不通过就跳过（`--no-lint` 关闭）。
- 结果写 `apply-<时间>.md`。

#### 提交顺序（`--sort` / `--reverse` / `--seed`）

不传 `--sort` 时保持默认：`manifest.json` 里 `pages` 的插入顺序（= `fetch` 时按分类分块、块内按 wiki 分类成员序）。可用值：

| `--sort` | 顺序 |
| --- | --- |
| `default` | manifest 插入顺序（默认） |
| `unicode` | 全批按标题 Unicode 码点升序（跨分类，不再分块） |
| `pageid` | 按 pageid 升序 |
| `markers` | 按标记数从多到少；数量相同按 pageid 升序 |
| `random` | 固定种子打散（见下） |

```bash
python mcwfix.py apply --name 26.4-26.70 --site live --sort markers --yes
python mcwfix.py apply --name 26.4-26.70 --site live --sort unicode --reverse --yes   # 码点降序
python mcwfix.py apply --name 26.4-26.70 --site live --sort random --limit 20 --yes   # 固定种子前 20 页
python mcwfix.py apply --name 26.4-26.70 --site live --sort random --seed 2026 --yes  # 换个种子
```

- `--reverse` 把上面任一结果整体倒序；`--sort markers --reverse` 即标记数从少到多。
- 排序位置：在「本地已改 → `--only` → 去掉 `state.json` 已提交 → **排序** → `--limit` → revid 冲突检查」之后才提交。所以 `--limit N` 取的是排序后的前 N 页，冲突跳过的页不影响剩余相对顺序；dry-run 的 `[待提交]` 清单、`--confirm` 逐页提示和 `apply-<时间>.md` 都按该顺序，日志里会记一行「提交顺序」。
- `random` 不是对当前列表 shuffle，而是按 `sha1("种子:pageid")` 升序：默认种子固定为 `mcwfix`，所以同一批次反复跑、或中断后重跑（部分页已在 `state.json` 里记为已提交而被过滤）、或加 `--limit` 截子集，剩余页面的相对顺序都不变，每次结果完全可复现。要另一种随机顺序就传 `--seed 任意字符串`。
- `report` / `diff` / `lint` 的 `--sort` 不变（仍是 `pageid` / `markers` / `title`）。

#### 每次编辑会发哪些请求（会不会拖慢节奏）

305 页的一次 `apply --site live`：

| 阶段 | 请求 | 次数 |
| --- | --- | --- |
| 启动 | 取登录 token / 登录 / 查身份 | 3（一次性） |
| 基线核对 | `action=query&prop=revisions&pageids=…`（50 页/次） | 7 |
| 取 CSRF | `meta=tokens&type=csrf` | 1 |
| **每页** | `action=edit`（POST，带 `baserevid`） | 305 |
| 保存后回读 | `prop=revisions&revids=…`（50 页/次，可 `--no-verify` 关掉） | 7 |
| 收尾 | 无，只写本地文件 | 0 |

合计约 **323 次请求 / 305 次编辑 ≈ 1.06 次/页**。原来的「每页回读一次」已经改成每 50 页合并一次。

耗时（本机实测，经代理）：

| | 单次请求 |
| --- | --- |
| 旧的每次新建连接（`Connection: close`） | 中位 **754 ms** |
| 现在复用 keep-alive 连接 | 中位 **349 ms** |

所以单页节奏 ≈ `--interval`（默认 1.0 s，每次编辑后固定 sleep）+ 本次 edit 请求（约 0.35 s）
+ 回读摊销（约 7 ms）≈ **1.4 秒/页**，305 页约 7 分钟。
想更快就 `--interval 0.3`，但不建议低于 0.5 s。

不确定某次跑会发什么请求？加 `--trace`，每次调用都会打印动作和耗时：

```
[req] GET query  349ms
[req] POST edit  512ms
```

### sandbox —— 在主站试验页验证链路

```bash
python mcwfix.py sandbox --name 26.4-26.70 --page 亡灵生物 --site live            # dry-run
python mcwfix.py sandbox --name 26.4-26.70 --page 亡灵生物 --site live --yes
python mcwfix.py sandbox --name 26.4-26.70 --page 亡灵生物 --site live --text "一小段话" --yes
```

- `--site` 必填（只有 `live`），和 `apply` 一样要求登录。
- 目标页取自 `config.json` 的 `sandbox_target`，`{user}` 换成你的账号名，默认
  `User:你的用户名/沙盒`；目标不存在会自动创建。`--target` 可临时指定别的页面。
- 默认 `append`：只在末尾追加一节；`--mode replace` 替换整页（若页面顶部有
  `{{Sandbox heading}}` 说明模板会原样保留）；`--text` 用一段临时文字代替整页内容，
  适合只想验证「写得进去」的场景，别拿 40 KB 的正文去试。

### login / probe

```bash
python mcwfix.py login                 # 优先用 config.json 的 accounts，缺了才问
python mcwfix.py probe                 # 连通性、身份、通道、CSRF
```

也支持 `--user/--password` 或环境变量 `MCW_USER_LIVE` / `MCW_PASS_LIVE`（`_TEST` 同理）。

---

## 5. 配置项说明（`config.json`）

| 键 | 作用 |
| --- | --- |
| `live_api` | 主站的 `api.php` 地址 |
| `user_agent` | 请求头，**必须是 ASCII**（写你的 Wiki 用户名就行） |
| `templates` | 要识别的标记模板名（会自动展开重定向别名） |
| `categories` | 默认抓取的分类 |
| `namespaces` | 默认命名空间，`[0]` 即主条目 |
| `edit_summary` | 编辑摘要。**留空 `""` 就是不带摘要**（提交时连 `summary` 参数都不发）；可用 `{batch}`、`{title}` 占位 |
| `sandbox_target` | `sandbox` 的目标页标题，`{user}` 换成账号名（`用户名@机器人名` 取 `@` 前那段） |
| `batch_size` / `delay` | 读接口的批大小（20）与间隔（0.3 秒） |
| `maxlag` | 传给 MediaWiki 的 `maxlag`，服务器忙就自动等待重试 |
| `accounts.live` | 登录账号（机器人密码写成 `用户名@机器人名`），配了自动登录 |
| `auto_login` | 读命令是否自动登录（默认 `true`）。写命令（`apply` / `sandbox`）不受这一项影响，始终要求登录成功 |
| `proxy` | `auto`（跟环境变量/系统代理）/ `none`（直连）/ `http://host:port` |

`config.json` 只存在于本地，仓库里提交的是 `config.example.json`（`accounts` 留空）。
少写某个键就用内置默认值；整个文件不存在时也能跑，只是没有账号、只能匿名读。

---

## 6. 代理设置

工具**不会把任何代理地址写死在代码里**。默认 `"proxy": "auto"`，含义是：

1. 先看环境变量 `HTTPS_PROXY` / `HTTP_PROXY` / `ALL_PROXY`（含小写形式）；
2. Windows 上再看「Internet 选项」里的系统代理（注册表 `ProxyEnable=1` 时才生效）；
3. 都没有 → 直连。

实测三种情况都能正常出网：

| 场景 | `probe` 显示 | 结果 |
| --- | --- | --- |
| 环境变量里有代理（Clash 等，`HTTPS_PROXY=http://127.0.0.1:7890`） | `代理：127.0.0.1:7890` | 通 |
| 没有任何代理设置 | `代理：无（直连）` | 通 |
| 显式指向一个不存在的代理 `--proxy http://127.0.0.1:9` | 先报一句「连不上，改为直连重试」 | 自动回退，通 |

需要手动控制时：

```bash
python mcwfix.py --proxy none probe                 # 强制直连
python mcwfix.py --proxy http://127.0.0.1:7890 probe   # 指定代理（如 Clash）
```

也可以写进 `config.json` 的 `"proxy"`：`auto` / `none` / `http://host:port`。
只支持 HTTP/HTTPS 代理（不支持 SOCKS）；代理连不上会自动降级直连，不会把整批任务卡死。

`probe` 的第一行就会告诉你有没有走代理，排查网络问题时先跑它。

## 7. 访问方式与站点限制

只有一条通道：纯 urllib 的 HTTP/HTTPS，一条 keep-alive 连接复用。工具**不驱动浏览器**，
也不依赖 Chrome 或 Edge。

`zh.minecraft.wiki` 对普通 HTTP 客户端放行（它挂在 Cloudflare 后面，但没开挑战），
所以日常不用关心这一节。

如果哪天站点开始对机器客户端弹 Cloudflare 的 JS 挑战（换网络、IP 声誉、地区限制都可能
触发），表现是 `403` + `Cf-Mitigated: challenge` + 一个 `Please wait` 的 HTML 页。
**这种情况本工具没办法**，它会明确报错，而不是偷偷起个浏览器。最后的挣扎是把浏览器里
已通过的 cookie 导出成 Netscape 格式用 `--cookie-file cookies.txt`——但 `cf_clearance`
是绑 UA 的，成功率看运气，别指望。

> 工具早期有一条 Chrome + CDP 的备用通道，专门为了够到 `zh_mcwiki.dev.weirdgloop.org`
> 那个测试站（整个域名都在挑战后面，纯 HTTP 一律 403）。已经删掉了：主站不需要它，
> 而它让整个工具多依赖一个浏览器、多 250 行手写 WebSocket，还要处理端口分配、
> 临时 profile 和子进程清理。

**为什么写操作必须登录（实测）**：

| | 匿名 | 登录（机器人密码） |
| --- | --- | --- |
| 编辑 | 走临时账号，创建节流「每 IP 每 10 分钟 1 个」，临时账号还是 session cookie，关浏览器就没 | 无节流 |
| 大段写入 | 被防滥用过滤器「禁止超大字节可疑更改」拦（11 KB 直接拒） | 11 KB 正常 |
| 署名 | 临时账号名（`~2026-xxx`） | 你的账号 |

所以匿名被限制成「只能读」：

| 用途 | 命令 | 是否用账号 |
| --- | --- | --- |
| 读 | `fetch` `check` `rebase` | 默认用（复用已有 cookie，没有会话就登录一次）。`--anon` 则完全不读账号、不碰 cookie 文件 |
| 离线 | `report` `lint` `diff` `rescan` | 不用（`rescan --template` 要联网解析别名，那时同「读」） |
| 写 | `apply` `sandbox` `login` | 必须。登录失败直接退出 |
| 诊断 | `probe` | 默认登录以报告身份；`--anon` 切到匿名视角 |

**读为什么也默认登录。** 两个实际好处：请求按账号计限流，不和代理 IP 上的匿名请求挤
同一个桶；登录一旦坏掉，`fetch` 阶段就暴露，不用等到第一次编辑才发现。代价是读命令会
写 `session.cookies.txt`——`--anon` 就是给这个准备的后门，它一个字节都不碰那个文件。
本账号实测没有 `apihighlimits`，所以拿不到更大的单次查询上限，收益只在这两点上。

> 因此别让两个命令同时共用一个 cookie 文件（比如一边 `apply` 一边 `check`）。真要并行，
> 给读的那个加 `--anon`。

顺带一个实测结论：**账号密码打不开 Cloudflare 挑战。** 挑战发生在 MediaWiki 之前，
`action=login` 这一步连 `logintoken` 都取不到（403 `Cf-Mitigated: challenge`），
所以别指望「登录了就不会被拦」。

---

## 8. 目录

```
mcw-update-updater/
├── mcwfix.py              主程序
├── mcwfix_review.py       review 的规则层（版本/标记解析、对照表、作用域、正文匹配）
├── mcwfix_net.py          传输层（纯 HTTP，keep-alive 复用 + 代理探测）
├── config.example.json    配置模板（提交进仓库）
├── config.json            你自己的配置，含账号密码（gitignored）
├── .gitignore
├── session.cookies.txt    登录 cookie 缓存（自动生成，gitignored）
└── batches/<批次名>/       见第 2 节（gitignored）
```

---

## 9. 两个已知限制

1. **范围由分类决定。** 有页面用了 `{{In update}}` 却没被打进这些分类，就不会被抓到。
   补救：`fetch --extra "页面A" --extra "页面B"`，或 `--cat` 再加分类。
2. **不做自动改写。** 工具只负责「找出来 + 存下来 + 检查冲突 + 回写」，`{{In update}}` 该删
   还是该改成正文，由你逐页判断。

## 10. 常用参数速查

| 参数 | 说明 |
| --- | --- |
| `--site live` | 写操作**必填**（`apply` / `sandbox`），表示主站 |
| `--anon` | 读命令按匿名运行（默认登录），不读账号、不碰 cookie 文件 |
| `--cookie-file` | 浏览器导出的 cookies.txt |
| `--proxy auto\|none\|URL` | 代理模式，默认 auto |
| `--keep-all` | 连无标记页面也保存 |
| `--confirm` | 逐页确认后提交 |
| `--no-verify` | 保存后不回读校验 |
| `--no-lint` | 提交前不跑语法检查 |
| `--sort` | 排序：pageid（默认）/ markers / title；`apply` 另有 default / unicode / pageid / random / markers |
| `--reverse` / `--seed` | `apply` 排序反向 / random 排序种子（默认固定 `mcwfix`） |
| `rebase` | 把线上新版本三方合并进本地（不写 wiki） |
| `rebase --resolved` | 解决冲突后推进基线 |
| `--page N` / `--per-page N` / `--no-pager` | diff 定位与分屏 |
| `--verbose` | 打印更多过程信息 |

---

## 11. review —— 发布后改动保守检查

正式版发布后，对照发布前基线检查本批次所有有标记的页面有没有改错。
不自动改写、不写 wiki，只输出「硬报 / 软提示 / 人工复核」清单；**误报可接受，尽量不漏报**。

```bash
# 在线：发布前基线 → wiki 当前最新修订（不限定改动人）
python mcwfix.py review --name 26.4-26.70 --since 2026-12-08T16:00:00Z

# 指定基线快照（check-*.json 里的 cur_revid or base_revid，按 revids 50 个/批取内容）
python mcwfix.py review --name 26.4-26.70 --baseline-from-check check-20261208-235828.json

# 离线：只比较本地 base/ → pages/（不联网；已 apply 的页 base 已推进，diff 为空）
python mcwfix.py review --name 26.4-26.70 --local

# 常用选项
[--only 页面A 页面B] [--limit N] [--released "2026-d4" | "JE 26.4,BE 26.70"]
[--content-threshold 0.65] [--show-suppressed] [--json] [--fail-on-issue]
```

- 在线读默认登录，`--anon` 可匿名；结果写 `batches/<批次>/review-<时间>.md` 与 `.json`，`--fail-on-issue` 有硬报时退出码 3。
- 基线来源优先级：`--baseline-from-check` > `--since`（自动选批次目录里文件名时间 ≤ 发布时点的最近 `check-*.json`；没有快照时逐页按 `rvstart` 回取）> 本地 `base/`。
- 基线内容按 `revids` 批量取（50 个/次），缓存到 `batches/<批次>/baseline/revids-<哈希>.json`；305 页 7 次请求约 6 秒。
- `config.json` 需要 `drops`（各次 drop 的 JE/BE 版本号）和 `released`（已发布的 drop 或 `JE 26.4`/`BE 26.70`），可由 `--released` 覆盖。
- 版本写法 `26d4`、`26d4 2`、`drop 4 2026`、`drop 4 2026 2` 统一折叠为 `2026-d4`（JE 26.4 + BE 26.70）；年份 ≥26、第 1–4 次 drop。

### 规则

| 编号 | 说明 | 级别 |
| --- | --- | --- |
| R1 | 残留已发布版本标记 | 硬报 |
| R2 | 未发布版本标记丢失（如 `be 27.0`、`future`） | 硬报 |
| R3 | 应保留的正文疑似丢失（归一化 + bigram 覆盖率） | 硬报（歧义形态为软提示） |
| R4 | 失效内容疑似残留（`Until` / `In update\|t=unt`） | 硬报 |
| R5 | 疑似缺少 `only/in/exclusive` 平台限定，或正文被改写无法确认 | 软提示（确定性形态硬报） |
| R6 | 疑似误加 `only`（两版都有的内容） | 软提示 |
| M1 | 涉及 `Experimental` / `In exp` / `Experimental in development` | 人工复核 |

平台作用域判定（只在明确匹配同一平台时豁免）：
- `only` 无 `for` 只看正文**后面**的 `X{{only|be}}`；带 `for=` 认模板内包裹；
- `in` 只在**同一行**往前找最近一个 `{{in|...}}`；
- `exclusive`：`section=1` 只在正文所在**同一标题段落**（`== ... ==` 到下一个标题）内往前找（允许夹 `{{main|...}}` 等 hatnote）；跨标题后只认导言里不带 `section` 的页面级 `exclusive`；
- 页面标题含「Java版」/「基岩版」整页有效；不匹配裸 `JE`/`BE`。

已知局限：作用域与正文匹配是启发式的；`Until` 仅单版本无 `o=`、`Upcoming` 仅单版本无 `o=` 等形态语义有歧义，只给软提示；`Experimental` 家族不做自动判定。
