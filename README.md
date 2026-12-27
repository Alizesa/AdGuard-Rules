# AdGuard-Rules

将第三方过滤器 **anti-AD** 与 AdGuard 官方内置过滤器做**去重**后的订阅列表，通过 GitHub Actions 每日自动更新。

## 订阅地址（在 AdGuard App 中添加自定义过滤器时填写）

**首选（GitHub Pages，更新即时，国内访问一般可用）：**

```
https://alizesa.github.io/AdGuard-Rules/antiad-deduped.txt
```

**备用（GitHub raw，永远实时）：**

```
https://raw.githubusercontent.com/Alizesa/AdGuard-Rules/main/antiad-deduped.txt
```

细化订阅（`refined/core.txt` 等）同样有 Pages 与 raw 两种地址，见下文「细化订阅」。

> GitHub Pages 由 workflow 在每次更新后**自动部署**，CDN 约 10 分钟内自动刷新，
> 无需手动操作。
>
> ⚠️ 不推荐 jsDelivr CDN（`cdn.jsdelivr.net/gh/...@main/...`）：实测其对 `@main`
> 分支 URL 的 purge 刷新不可靠，更新后可能长时间停留在旧内容。

> 在 AdGuard App 里：请先**停用**原始的 `anti-ad.net/adguard.txt`（或 easylist）订阅，
> 改为订阅上面这个生成列表，避免重复叠加。

## 这是什么

`anti-AD`（[anti-ad.net](https://anti-ad.net/)）本质上是一个域名黑名单（全部是 `||域名^`
无修饰符规则）。如果你同时启用了 AdGuard 官方过滤器（基础、防跟踪、移动广告、中文等），
其中约 **74%** 的域名其实已经被 AdGuard 官方过滤器覆盖了（含 AdGuard DNS 过滤器），
属于冗余规则。

本项目通过 GitHub Actions 每天自动：

1. 拉取最新 `https://anti-ad.net/adguard.txt`（anti-AD 的 AdGuard 专用版本）；
2. 拉取 7 个 AdGuard 官方优化过滤器 + AdGuard DNS 过滤器（与 App 内启用集保持一致）；
3. 保守去重，生成 `antiad-deduped.txt`；
4. 把去重后的规则拆成 3 个细化订阅（`refined/*.txt`，见下文「细化订阅」），
   并维护首见状态 `first-seen.json`；
5. 有变化时自动提交回本仓库并部署到 GitHub Pages。

去重后列表从 ~104,000 条降到 ~27,000 条，下载 / 编译 / 内存占用明显减小。
另有一个每周运行一次的 workflow（`prune-dead.yml`）做死域名裁剪，见下文。

## ⚠️ 重要：必须保持这些 AdGuard 官方过滤器启用

去重是基于"AdGuard 官方已拦截该域名"的前提。请在你的 AdGuard App 中**始终启用**以下过滤器，
否则生成列表里被去掉的规则会失去覆盖、出现漏拦：

| ID | 过滤器 |
|----|--------|
| 2  | AdGuard 基础过滤器 |
| 3  | AdGuard 防跟踪保护过滤器 |
| 11 | AdGuard 移动广告过滤器 |
| 15 | AdGuard DNS 过滤器（App：DNS 过滤 → DNS 过滤器，需开启 DNS 过滤模块） |
| 19 | AdGuard 弹窗过滤器 |
| 20 | AdGuard 移动拦截程序横幅广告过滤器 |
| 21 | AdGuard 其他恼人广告过滤器 |
| 224 | AdGuard 中文过滤器 |

如果你想调整去重基准集，修改 `scripts/dedupe.py` 里的 `ADGUARD_FILTERS` 列表，并同步更新
`.github/workflows/dedupe.yml` 的下载循环。

## 去重逻辑（保守，保证不漏拦）

- 只对**无修饰符**的 `||域名^` 规则做去重（有 `$domain=`、`$third-party` 等修饰符的规则
  覆盖范围不完整，一律视为不可覆盖）；
- 先处理官方过滤器中的 `$badfilter`，再按域名去重。移除 `badfilter` 修饰符后，
  仅撤销匹配的完整规则，不影响同域的其他路径、修饰符或例外。普通正向 `$domain=` 列表
  按站点分别撤销；只要还有站点适用，例外就仍然有效。
  7 个网页过滤器可跨列表撤销规则，DNS 过滤器（ID 15）独立处理；
- 父域名覆盖（如 AdGuard 拦截 `||example.com^` 时，去掉 anti-AD 的 `||sub.example.com^`）
  仅在该域名及其父域名都没有生效的 `@@||` 例外时成立，带路径或修饰符的例外也会阻止去重；
- anti-AD 自身的 `@@` 放行规则与含通配符的规则**原样保留**，去重不会丢失 anti-AD 明确添加的行为。

### 更新保护

- 去重和分层前分别核对输入文件的 `!Total lines` / `! Total lines` 与实际规则数。
  空行和 `!` 注释不计，例外、通配符和重复规则在去重前逐条计数。
  声明缺失、重复、格式错误或条数不符均会停止构建。
- 官方基准过滤器解析不到可用拦截域名、已下载的分层参考列表解析为空，
  或去重裁剪后不剩普通拦截规则时，停止发布。分层成功后才更新首见状态。
- 主订阅的最终规则数比已有输出**减少超过 20%** 时，不替换原文件，不提交也不部署。
  先检查下载内容和 `dead-domains.json`。确认是预期变化（例如首次批量裁剪）后，
  可在 GitHub Actions 手动运行 `Deduplicate anti-AD` 并勾选 `allow_large_drop`，
  或本地运行 `python scripts/dedupe.py --allow-large-drop`。该选项仅放行本次降幅，
  不跳过完整性检查；定时任务不会自动放行。

## 死域名裁剪（保守版）

anti-AD 是多年积累的列表，其中一部分域名早已失效（NXDOMAIN，域名不存在），
拦了也白拦，只增加 AdGuard 的内存与编译负担。2026-12-25 抽样检测
（Google DoH，n=1000）显示去重后列表约 17% 为 NXDOMAIN。

本项目每周自动扫描一次（`.github/workflows/prune-dead.yml` +
`scripts/prune_dead.py`），判定标准刻意保守：

- 域名必须在 **Google、Cloudflare、AliDNS 三个解析器上同时返回
  NXDOMAIN**，且**连续两次周扫描**都如此，才会被剔除；
- 两次有效全量扫描的 UTC 日期至少相隔 **7 天**。提前重跑会直接跳过，
  不查询 DNS、不累计次数，也不推迟下次扫描。失败后可立即重试；
  `--limit` 抽样不受间隔限制。已有计数但 `updated` 日期缺失、无效或晚于今天时，
  全量扫描会中止，请先核对状态文件和系统日期；
- 每周同时扫描当前列表和 `dead-domains.json` 中已确认死亡的域名。
  被裁剪的域名仍会复查，不会仅因从订阅中消失就被判为复活；
- NODATA（域名存在但无地址记录）、SERVFAIL、超时一律保留，不剔除；
- 状态保存在 `dead-domains.json`（域名 → 连续 NXDOMAIN 次数）；
  域名哪天恢复解析，次数清零为 0，规则随之回来；复活日期另记在
  `revived` 字段里保留 30 天便于观察，之后自动清理；
- Google 首轮 NXDOMAIN 比例超过 **40%**，或任一解析器在自己实际查询的域名中
  错误率超过 **20%**，均中止整轮扫描，保留原状态文件。后两轮只复查前一轮的
  NXDOMAIN 候选，不套用 40% 上限；没有候选时跳过后续查询。
- 超时、无效响应、SERVFAIL、REFUSED 等计为错误。未超过阈值时，个别查询失败
  会中断对应域名的连续死亡计数，但不会被记作已复活。

剔除在每日去重时生效（`dedupe.py` 读取 `dead-domains.json`）。
不想启用裁剪的话，停用 prune-dead workflow 并删除 `dead-domains.json`
即可，列表恢复为纯去重结果。

## 细化订阅（可选，按需加载）

原订阅不变。另有一组细化订阅，把去重后的规则拆开按需订——大部分规则
在单台设备上从未命中，却全部被加载，拆开可以减少 AdGuard 的内存与
编译负担。拆分是无重叠、全覆盖的：四个细化文件合并后与原订阅**逐条
一致**（父域名合并默认关闭）。

| 订阅 | 内容 | 约条数 |
| --- | --- | --- |
| [core](https://alizesa.github.io/AdGuard-Rules/refined/core.txt) | 能认出归属的规则：广告 SDK、归因、统计追踪、网站广告子域名、大厂子域名、CDN 托管，及 @@ 例外 | 4,300 |
| [longtail-new](https://alizesa.github.io/AdGuard-Rules/refined/longtail-new.txt) | 首见日期晚于 bootstrap（2026-08-12）的未知归属域名，大概率是新增投放；单调分层，不会随年龄掉出 | 2,200 |
| [longtail-warm](https://alizesa.github.io/AdGuard-Rules/refined/longtail-warm.txt) | 老长尾里带正向信号的域名：同一根下 ≥5 条、根或品牌在 core 出现过、域名含广告/追踪词、或被 OISD small / HaGeZi multi 覆盖 | 5,200 |
| [longtail-cold](https://alizesa.github.io/AdGuard-Rules/refined/longtail-cold.txt) | 其余没有任何信号的老长尾 | 15,100 |

推荐的最小组合是 **core + longtail-new + longtail-warm**（约 1.17 万条，
比原订阅少约 56%）；有广告漏出再补订 longtail-cold。四个全订等于原订阅。

### 订阅地址（在 AdGuard App 中添加自定义过滤器时填写）

**首选（GitHub Pages，更新即时，国内访问一般可用）：**

core：

```
https://alizesa.github.io/AdGuard-Rules/refined/core.txt
```

longtail-new：

```
https://alizesa.github.io/AdGuard-Rules/refined/longtail-new.txt
```

longtail-warm：

```
https://alizesa.github.io/AdGuard-Rules/refined/longtail-warm.txt
```

longtail-cold：

```
https://alizesa.github.io/AdGuard-Rules/refined/longtail-cold.txt
```

**备用（GitHub raw，永远实时）：**

core：

```
https://raw.githubusercontent.com/Alizesa/AdGuard-Rules/main/refined/core.txt
```

longtail-new：

```
https://raw.githubusercontent.com/Alizesa/AdGuard-Rules/main/refined/longtail-new.txt
```

longtail-warm：

```
https://raw.githubusercontent.com/Alizesa/AdGuard-Rules/main/refined/longtail-warm.txt
```

longtail-cold：

```
https://raw.githubusercontent.com/Alizesa/AdGuard-Rules/main/refined/longtail-cold.txt
```

> 在 AdGuard App 里：细化订阅与原订阅**二选一**——不要同时订阅原订阅和细化订阅，
> 否则规则会重复叠加。推荐先只订 core + longtail-new + longtail-warm，有广告漏出再补订 longtail-cold。

说明：

- 分类靠词典加启发式（`scripts/classify.py`）。加入 AdGuard DNS 过滤器
  作为去重基准后，原本占比最大的廉价 TLD（.site/.online/.space/.website）
  几乎全部被覆盖，因此取消了 cheap-tld 桶；剩余长尾按首见日期分成 new / legacy，
  再把 legacy 按确定性信号拆成 warm / cold（信号不依赖 AdGuard 日志，
  每天自动重算，不会漂移）。
- `first-seen.json` 只记录当前主订阅中的普通拦截域名。首见日期指本次**连续出现**
  的起始日（UTC）：持续在列就保留原日期，移出即删除，重新出现则从当天算起。
  首见日期晚于基准日的未知归属域名进入 `longtail-new`，不会随时间推移自动退出。
- 默认**不做父域名合并**，细化文件是原订阅的精确拆分。需要更紧凑时
  可手动加 `--merge-threshold 5`：只合并分类为 sdk/tracking 的根域名下
  ≥5 条子域名规则（未知归属、大厂、CDN、归因根域名一律不合并），
  这时细化版覆盖会略宽于原订阅。当前列表中符合条件的根只有
  `tanx.com`、`alimama.com` 等少数几个。

## 补充订阅（supplement，core + new 的缺口补丁）

`supplement.txt` 是作者 AdGuard 活动日志中命中的 legacy 规则的手工补充，
由 Muse 按需维护；现在 legacy 已拆成 `longtail-warm`（自动覆盖了首版日志
命中的 4 条）和 `longtail-cold`，推荐直接订 core + new + warm，supplement
仅在 warm 仍有漏拦时作为额外补丁使用。

订阅地址：

```
https://raw.githubusercontent.com/Alizesa/AdGuard-Rules/main/supplement.txt
```

说明：

- 本文件**不包含**作者手动添加的严格规则（那些只留在作者自己的
  AdGuard 里）；内容全部来自原订阅的 legacy 分档，是其子集。
- 首版 4 条（2026-12-25 约 12 小时日志中命中的 legacy 规则）；
  这 4 条现在都已落入 `longtail-warm`。维护方式：作者需要时把 AdGuard
  日志发给 Muse，Muse 从日志中提取新的 cold 命中并入、长期未命中的提出
  移除，不改动任何代码与流水线。
- 缺口大小取决于个人使用习惯，本文件按作者设备命中情况维护，
  其他人参考意义有限。

## 手动运行

```bash
# 需要 Python 3.8+
set -e  # 任一步失败即停止，避免继续处理旧文件或不完整的下载
mkdir -p lists
curl -fsSL -o lists/anti-ad.txt https://anti-ad.net/adguard.txt
for id in 2 3 11 19 20 21 224; do
  curl -fsSL -o "lists/adguard_${id}.txt" \
    "https://filters.adtidy.org/android/filters/${id}_optimized.txt"
done
curl -fsSL -o lists/adguard_15.txt https://adguardteam.github.io/AdGuardSDNSFilter/Filters/filter.txt
# 可选：warm/cold 拆分用的公开列表（缺省时跳过对应信号）
curl -fsSL -o lists/oisd-small.txt https://small.oisd.nl/
curl -fsSL -o lists/hagezi-multi.txt https://raw.githubusercontent.com/hagezi/dns-blocklists/main/adblock/multi.txt
python scripts/dedupe.py
# 首次运行或迁移旧版首见状态时需要完整的 Git 历史
python scripts/build_refined.py --bootstrap-if-needed
```

离线回归测试：在仓库根目录执行 `python -m unittest discover -v`，不访问 DNS，也不改写仓库中的订阅或状态。

`build_refined.py` 默认读取 `antiad-deduped.txt`，生成 `refined/*.txt`，并维护
`first-seen.json`。细化文件头沿用主订阅的 `Version` / `TimeUpdated`。

日常工作流使用 `--bootstrap-if-needed`。状态缺失或仍是旧版时，先按主线提交顺序
回放已提交的主订阅，再处理工作区中的新列表。分层成功后才写入状态和 `history_version`；
后续构建直接增量更新，状态未变时不重写。回放需要完整历史，浅克隆或历史列表校验失败
时会停止，不覆盖原状态。

需要强制重建时可运行 `python scripts/build_refined.py --bootstrap`。它只根据已提交的
主订阅重建状态并退出，不包含未提交的改动，也不生成细化文件。

脚本选项：

```bash
python scripts/dedupe.py --no-parent   # 关闭父域名覆盖，只做精确匹配去重（更保守）
python scripts/build_refined.py        # 生成细化订阅（默认不合并父域名，精确拆分）
python scripts/build_refined.py --merge-threshold 5  # 可选紧凑模式（仅合并 sdk/tracking 根）
```

死域名扫描（可选手动跑，workflow 每周日自动运行）：

```bash
python scripts/prune_dead.py                 # 全量扫描，写入 dead-domains.json
python scripts/prune_dead.py --limit 300     # 只读抽样，检查前 300 个域名
```

`--limit N` 只接受正整数。指定后仅输出检测统计，不创建或修改状态文件，
也不累计死亡次数。即使 N 大于域名总数、或使用 `--state` 指定了其他文件，仍是只读模式。

## 许可

- anti-AD：MIT（[privacy-protection-tools/anti-AD](https://github.com/privacy-protection-tools/anti-AD)）
- AdGuard 官方过滤器：GPLv3（[adguard.com](https://adguard.com/)）

本仓库生成的列表是上述两者的派生数据，仅供个人使用，请保留相应出处。
