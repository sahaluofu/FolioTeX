# `config.yaml` 参数演化对照与优化依据说明 (`config_diff_rationale.md`)

本文档对比 **四份配置版本** 的差异，并说明 `configs/config.optimized.yaml` 中每项调优的实证依据（所有密钥均已脱敏/占位化）。

## 1. 四版本配置对比矩阵

| 配置键路径 | 上游 `4ccb198/default.yaml` | `foliotex.exe` 内嵌默认 | 本地 `config.yaml`（脱敏） | 优化版 `config.optimized.yaml` | 变更原因与实证依据 |
|---|---|---|---|---|---|
| `config_version` | `25` | `25` | `25` | `25` | 保持 schema v25 兼容（含 `tool_aliases`） |
| `mineru.token` | `"YOUR-MINERU-TOKEN-HERE"` | `"YOUR-MINERU-TOKEN-HERE"` | `"sk-ecuF****Z3ol"` | `"YOUR-MINERU-TOKEN-HERE"` | 隔离配置禁止明文保存真实密钥 |
| `latex.level` | `2` | `2` | `1` | `1` | 保持档位 1 全书 LaTeX 重建模式 |
| `latex.figure_check.plateau_rounds` | *(缺失)* | `0` | `10` | `10` | 启用 `-plateau` 补丁：连续 10 轮新编译无 `>=0.5%` 增益时回退并采纳历史最佳 |
| `latex.figure_check.plateau_tolerance` | *(缺失)* | `0.03` | `0.03` | `0.03` | 允许平台期放宽下限至 `0.17 - 0.03 = 0.14` |
| `latex.figure_check.plateau_min_gain` | *(缺失)* | `0.005` | `0.005` | `0.005` | 单次显著增益门槛 `0.5%` |
| `latex.concurrency` | `3` | `3` | `5` | `5` | 维持基线 5 |
| `latex.convert_concurrency` | `0` | `0` | `0` (=5) | **`3`** | **消除模型槽位争用**：`0` 时 `convert(5)+checker(5)=10` 抢 `max_concurrency=5`；拆为 `3 + 2` 后可避免 `convert` 饿死 `checker` |
| `latex.checker_concurrency` | `0` | `0` | `0` (=5) | **`2`** | 配合 `convert_concurrency: 3` 对齐 `models.text.max_concurrency: 5`（若网关允许多并发也可将 `max_concurrency` 提至 `8-10`） |
| `latex.sessions.drawing.context_limit` | `0` | `0` | `98304` (12:18实跑为`32768`) | **`256000`** | **防止 `compact()` 误触发与 `outputBudget()` 抖动**：对齐 `feat/latex/luadraw` T340；`32768` 在 `121822` 导致 `a9181f46` 于 61K token 误压缩，且 `98304 + max_tokens=65536` 在 `>30,802` token 仍会触及削减线 |
| `latex.sessions.drawing.max_tokens` | `131072` | `131072` | `131072` (受 `heavy` 钳位至 `65536`) | **`16384`** | **配合 `256000` 留足余量**：TikZ 源码仅 1–5 KB，`16384` 完全够用；`256000 - 5120 - 16384 = 234,496` tokens 内 `outputBudget()` 永不改写 `max_tokens` |
| `tools.bash.sandbox` | `true` | `true` | `true` | **`false`** | **消除 Windows 噪音**：`bwrap` 仅支持 Linux，Windows 下始终回退普通 shell 并重复产生 40–46 次 `bwrap` 告警与 `LookPath` 调用 |
| `tools.python.interpreter` | `""` | `""` | `"python3"` | `"python3"` | 保留 Windows 本地系统 Python 路径 |
| `preview.enabled` | `false` | `false` | `true` | `true` | 保留只读 WebUI 实时监控（`127.0.0.1:8848`） |
| `models.text.api_key` | `"sk-YOUR-API-KEY-HERE"` | `"sk-YOUR-API-KEY-HERE"` | `"sk-c54d****4225"` | `"sk-YOUR-API-KEY-HERE"` | 隔离配置占位符脱敏 |
| `models.text.model` | `"Qwen/Qwen3.6-27B"` | `"Qwen/Qwen3.6-27B"` | `"gpt-6.2-sol"` | `"gpt-6.2-sol"` | 保持本地网关模型 |
| `models.text.max_concurrency` | `0` | `0` | `5` | `5` | 保持网关保护上限，并由 `convert=3`/`checker=2` 适配 |
| `models.text.reasoning_effort` | *(未设)* | *(未设)* | `low` | `low` | 保持 `low` 降低短工具轮思考延迟；建议配合 `ftx_cache_stabilizer_proxy.py` 或 `0001` 补丁消除 `injectRequestBody()` 键重排副作用 |

---

## 2. 关键计算验证（KV Cache `outputBudget()` 安全边界）

根据逆向确认的 `go/internal/session/session.go:1336-1353` `sessionOutputBudget(maxOut, limit, prompt)` 公式：
- `margin = max(limit / 50, 1024)`
- 触发 `max_tokens` 动态缩减（进而导致 `injectRequestBody` 改变请求 JSON 首字节与 `head_sha`）的临界输入长度为：
  $$\text{Threshold} = \text{limit} - \max(\lfloor\text{limit}/50\rfloor, 1024) - \min(\text{session.max\_tokens}, \text{model.max\_tokens})$$

各配置下的安全阈值对比：
1. **12:18 实跑现场**（`limit=32768`, `maxOut=min(131072, 65536)=65536`）：
   - `margin = 1024`；`avail = 32768 - prompt - 1024 < 65536` 恒成立 → **第 1 轮即触发缩减**（`84` 次矢量请求产生 `84` 个不同 `head_sha`）。
2. **当前工作区 `config.yaml`**（`limit=98304`, `maxOut=65536`）：
   - `margin = 1966`；`Threshold = 98304 - 1966 - 65536 = 30,802` tokens。
   - **隐患**：一旦单图迭代到中后期（或遇到 Channel B 2.5x 计费跳变），`prompt > 30,802` 就会重新触发 `max_tokens` 字节级抖动。
3. **优化版 `config.optimized.yaml`**（`limit=256000`, `maxOut=16384`）：
   - `margin = 5120`；`Threshold = 256000 - 5120 - 16384 = 234,496` tokens（已超过 `256000 * 0.85 = 217,600` 的 `compaction_at` 线）。
   - **结论**：在整个会话生命周期内 `outputBudget()` 均不会因窗口不足而改写 `max_tokens`。

---

## 3. 配套外围工具联动

- 使用 `tools/ftx_preflight_audit.py --config configs/config.optimized.yaml` 可自动校验上述并发、预算边界、工具链、`NO_PROXY` 与 NTFS 链接能力。
- 若需将全部模型请求转发至本地前缀稳定化代理，只需将 `models.text.base_url` 改为 `"htt./workspace"` 并启动 `tools/ftx_cache_stabilizer_proxy.py`。
