# pairwise-conversation-export-md

## 领域

应用开发

## 主题

会话导出与图片归档

## 说明

结构按语法转义、图片按本地归档、范围按完整导出。

## 目录

- `ai/__init__.py`
- `ai/convoexport.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_convoexport.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
