# pairwise-conversation-export-md

## 领域

应用开发

## 主题

会话导出与图片归档

## 说明

结构按语法转义、图片按本地归档、范围按完整导出。

### 六个修复点

| 修复点 | 函数 | 行为 |
| --- | --- | --- |
| 结构按语法转义 | `cex_syntax_escape` | 围栏长度随内容中的反引号自动加长，语言标记做白名单过滤，闭合围栏独占一行 |
| 图片按本地归档 | `cex_image_archive` | 远程图片下载到本地目录并改写为相对路径；同 URL 只下载一次；失败登记到 manifest 且不阻断导出，可重试 |
| 表格按列宽适配 | `cex_table_fit` | 按页宽重新分配列宽（短内容保底、长内容单元格内换行），不再截断列 |
| 范围按完整导出 | `cex_full_range` | 遍历分页游标拉全量消息，兼容 dict/list/元组分页形态；游标不前进与页数超限时显式报错 |
| 文件名按非法字符替换 | `cex_filename_sanitize` | 替换 `<>:"/\|?*` 与控制字符，空标题回退、Windows 保留名处理、长度预算内保留后缀 |
| 失败按可重试 | `cex_retryable` | 瞬时错误（连接/超时/429/5xx）指数退避重试，终态错误（4xx、权限、参数）立即失败，耗尽抛 `RetryError` |

### 流水线阶段

`load_convoexport` → `build_convoexport` → `render_convoexport`，
配套 `validate_convoexport` / `metrics_convoexport` / `audit_convoexport`
校验与审计，`fallback_convoexport` 离线降级，`determinism_convoexport`
确定性校验，`replay_convoexport` 同配置重放比对；`export_conversation`
是串起整条流水线并落盘的集成入口。

## 目录

- `ai/__init__.py`
- `ai/convoexport.py`：15 个入口函数 + 端到端集成入口
- `tests/test_convoexport.py`：15 个参数化契约用例
- `tests/test_behavior.py`：六个修复点与流水线的行为用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

实现后：50 个用例全部通过（15 契约 + 35 行为）。

