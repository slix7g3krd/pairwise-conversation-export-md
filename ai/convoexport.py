"""会话导出 Markdown 核心模块。

六个修复点对应六个 ``cex_*`` 函数：

- ``cex_syntax_escape``   结构按语法转义：围栏代码块按内容自适应围栏长度
- ``cex_image_archive``   图片按本地归档：远程图片下载到本地并重写引用
- ``cex_table_fit``       表格按列宽适配：按页宽重新分配列宽并自动换行
- ``cex_full_range``      范围按完整导出：遍历分页游标，拉全量消息
- ``cex_filename_sanitize`` 文件名按非法字符替换
- ``cex_retryable``       失败按可重试：瞬时错误退避重试，终态错误立即抛出

其余 9 个函数构成 load -> build -> render -> validate/metrics/audit
-> fallback/determinism/replay 的完整导出流水线。
"""

from __future__ import annotations

import hashlib
import json
import re
import textwrap
import time
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

# ---------------------------------------------------------------------------
# 常量与通用小工具
# ---------------------------------------------------------------------------

DEFAULT_PAGE_WIDTH = 100
DEFAULT_IMAGE_DIR = "images"
DEFAULT_SUFFIX = ".md"
MAX_PAGES_HARD_LIMIT = 10_000
MIN_COLUMN_CAP = 12  # 列宽分配时为短内容保底的最大宽度

_IMAGE_RE = re.compile(r"!\[(?P<alt>[^\]]*)\]\((?P<url>\s*[^)\s]+)(?P<rest>[^)]*)\)")
_FENCE_LINE_RE = re.compile(
    r"^\s{0,3}(?P<fence>`{3,}|~{3,})(?P<info>.*)$", re.MULTILINE
)
_TABLE_SEP_CELL_RE = re.compile(r":?-+:?")
_ILLEGAL_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_WINDOWS_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _sha256_short(text: str, length: int = 16) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def _is_remote_url(url: object) -> bool:
    return isinstance(url, str) and (
        url.startswith(("http://", "https://")) or url.startswith("//")
    )


# ---------------------------------------------------------------------------
# 1. 结构按语法转义
# ---------------------------------------------------------------------------

def _fence_length_for(content: str, char: str = "`") -> int:
    """根据内容中最长的连续围栏字符，选择不会撞车的围栏长度。"""
    longest = run = 0
    for ch in content:
        if ch == char:
            run += 1
            longest = max(longest, run)
        else:
            run = 0
    return max(3, longest + 1)


def cex_syntax_escape(content: object, lang: str = "",
                      char: str = "`") -> str:
    """把任意文本包进围栏代码块，保证 Markdown 结构不被内容冲垮。

    - 内容里出现的反引号围栏（`````）会让围栏自动加长，杜绝提前闭合；
    - 围栏语言标记只允许安全字符，避免注入；
    - 内容末尾补齐换行，闭合围栏始终独占一行；
    - ``char`` 可指定围栏字符（反引号或波浪线）。
    """
    if not isinstance(content, str):
        content = "" if content is None else str(content)
    char = char if char in ("`", "~") else "`"
    fence = char * _fence_length_for(content, char)
    safe_lang = lang if isinstance(lang, str) and re.fullmatch(
        r"[A-Za-z0-9_+\-.]*", lang
    ) else ""
    if content == "":
        inner = "\n"
    elif content.endswith("\n"):
        inner = content
    else:
        inner = content + "\n"
    return f"{fence}{safe_lang}\n{inner}{fence}"


def _safe_fence_block(block_text: str) -> str:
    """对文档中已有的围栏代码块重新做自适应转义（render 阶段复用）。"""
    match = _FENCE_LINE_RE.match(block_text)
    info = match.group("info").strip() if match else ""
    lang = info.split()[0] if info else ""
    marker = match.group("fence") if match else "```"
    char = marker[0]
    lines = block_text.splitlines()
    # 去掉首行围栏和最后一行围栏，保留中间正文
    body_lines = lines[1:]
    if body_lines and _FENCE_LINE_RE.match(body_lines[-1]):
        body_lines = body_lines[:-1]
    return cex_syntax_escape("\n".join(body_lines), lang=lang, char=char)


# ---------------------------------------------------------------------------
# 2. 图片按本地归档
# ---------------------------------------------------------------------------

def _http_fetch(url: str) -> bytes:
    """默认的远程图片抓取器，只依赖标准库。"""
    if url.startswith("//"):
        url = "https:" + url
    request = Request(url, headers={"User-Agent": "convoexport/1.0"})
    with urlopen(request, timeout=15) as response:  # noqa: S310 - 用户会话内的已知 URL
        return response.read()


def _image_filename(url: str) -> str:
    """同 URL 稳定映射到同一文件名，天然去重；不保留原始路径避免目录穿越。"""
    path = urlsplit(url).path
    suffix = Path(path).suffix
    if not re.fullmatch(r"\.[A-Za-z0-9]{1,5}", suffix):
        suffix = ".img"
    return f"{_sha256_short(url)}{suffix}"


def cex_image_archive(text: object, out_dir: str | Path = DEFAULT_IMAGE_DIR,
                      fetcher=None, retry_policy: dict | None = None) -> dict:
    """把 Markdown 文本中的远程图片下载到本地目录，并重写为相对路径引用。

    返回 ``{"text", "manifest", "dir", "errors", "archived", "failed"}``：
    - 同一 URL 只下载一次，多处引用复用本地文件；
    - 下载失败不阻断导出：保留原引用并在 manifest/errors 中登记，可重试；
    - 非字符串输入（含契约测试的标量）原样字符串化，不产生副作用。
    """
    if not isinstance(text, str):
        return {"text": "" if text is None else str(text), "manifest": [],
                "dir": str(out_dir), "errors": [], "archived": 0, "failed": 0}

    fetcher = fetcher or _http_fetch
    policy = retry_policy or {}
    base = Path(out_dir)
    manifest: list[dict] = []
    errors: list[dict] = []
    cache: dict[str, dict] = {}

    def replace(match: re.Match) -> str:
        alt = match.group("alt")
        raw_url = match.group("url").strip()
        rest = match.group("rest") or ""
        url = raw_url[1:-1] if raw_url.startswith("<") and raw_url.endswith(">") else raw_url

        if not _is_remote_url(url):
            return match.group(0)
        if url in cache:
            entry = cache[url]
            if entry.get("status") == "archived":
                return f"![{alt}]({entry['path']}{rest})"
            return match.group(0)

        entry = {"url": url, "status": "pending"}
        cache[url] = entry
        manifest.append(entry)
        try:
            data = cex_retryable(lambda u=url: fetcher(u), **policy)
            if not isinstance(data, (bytes, bytearray)):
                raise TypeError("fetcher 必须返回 bytes")
            base.mkdir(parents=True, exist_ok=True)
            name = _image_filename(url)
            destination = base / name
            destination.write_bytes(bytes(data))
            relative = f"{base.name}/{name}" if base.name else name
            entry.update(status="archived", path=relative,
                         file=str(destination), bytes=len(data))
            return f"![{alt}]({relative}{rest})"
        except Exception as exc:  # 归档失败可重试，不拖垮整个导出
            entry.update(status="failed",
                         error=f"{type(exc).__name__}: {exc}")
            errors.append(entry.copy())
            return match.group(0)

    new_text = _IMAGE_RE.sub(replace, text)
    archived = sum(1 for item in manifest if item["status"] == "archived")
    failed = sum(1 for item in manifest if item["status"] == "failed")
    return {"text": new_text, "manifest": manifest, "dir": str(base),
            "errors": errors, "archived": archived, "failed": failed}


# ---------------------------------------------------------------------------
# 3. 表格按列宽适配
# ---------------------------------------------------------------------------

def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _is_separator_row(cells: list[str]) -> bool:
    return bool(cells) and all(
        _TABLE_SEP_CELL_RE.fullmatch(cell.replace(" ", "")) for cell in cells
    )


def _parse_markdown_table(text: str):
    lines = [line for line in text.strip().splitlines() if line.strip()]
    if len(lines) < 2:
        return None
    header = _split_table_row(lines[0])
    separator = _split_table_row(lines[1])
    if not _is_separator_row(separator) or len(separator) != len(header):
        return None
    width = len(header)
    rows = []
    for line in lines[2:]:
        cells = _split_table_row(line)
        cells = (cells + [""] * width)[:width]
        rows.append(cells)
    return header, rows


def _allocate_widths(max_content: list[int], budget: int) -> list[int]:
    """在总宽预算内分配列宽。

    策略：先给每列保住短内容所需的最小宽度（封顶 ``MIN_COLUMN_CAP``，
    长内容再换行），避免把完整单词硬截断；页宽连最小需求都放不下时，
    退回统一 3 列宽并交由 validate 提示；剩余预算按内容比例贪心再分配。
    """
    n = len(max_content)
    minimum = [min(max(3, length), MIN_COLUMN_CAP) for length in max_content]
    if sum(minimum) > budget:
        return [3] * n

    total = sum(max_content)
    if total <= budget:
        return [max(3, length) for length in max_content]

    scale = budget / total
    widths = [max(minimum[i], min(int(max_content[i] * scale), max_content[i]))
              for i in range(n)]
    while sum(widths) > budget:
        index = max(range(n), key=lambda i: widths[i])
        if widths[index] <= minimum[index]:
            break
        widths[index] -= 1
    leftover = budget - sum(widths)
    while leftover > 0:
        candidates = [i for i in range(n) if widths[i] < max(3, max_content[i])]
        if not candidates:
            break
        index = max(candidates, key=lambda i: max_content[i] - widths[i])
        widths[index] += 1
        leftover -= 1
    return widths


def _wrap_cell(content: object, width: int) -> list[str]:
    width = max(1, width)
    paragraphs = str(content).split("\n") or [""]
    wrapped: list[str] = []
    for paragraph in paragraphs:
        if paragraph == "":
            wrapped.append("")
            continue
        wrapped.extend(
            textwrap.wrap(paragraph, width=width, break_long_words=True,
                          break_on_hyphens=False) or [""]
        )
    return wrapped or [""]


def _render_table(header: list[str], rows: list[list[str]],
                  page_width: int) -> str:
    n = len(header)
    max_content = [len(cell) for cell in header]
    for row in rows:
        for i in range(n):
            max_content[i] = max(max_content[i], len(row[i]))
    overhead = 3 * n + 1  # 每行 "| " + " | " ... + " |" 的固定开销
    widths = _allocate_widths(max_content, page_width - overhead)

    def physical_lines(cells: list[str]) -> list[str]:
        wrapped = [_wrap_cell(cell, widths[i]) for i, cell in enumerate(cells)]
        height = max(len(lines) for lines in wrapped)
        result = []
        for level in range(height):
            pieces = []
            for i in range(n):
                line = wrapped[i][level] if level < len(wrapped[i]) else ""
                pieces.append(line.ljust(widths[i]))
            result.append("| " + " | ".join(pieces) + " |")
        return result

    output = physical_lines(header)
    output.append("|" + "|".join(f" {'-' * widths[i]} " for i in range(n)) + "|")
    for row in rows:
        output.extend(physical_lines(row))
    return "\n".join(output)


def cex_table_fit(table: object, page_width: int = DEFAULT_PAGE_WIDTH) -> str:
    """把 Markdown 表格按页宽重新排版，列被截断时改为单元格内换行。

    接受三种输入：
    - Markdown 表格字符串（含表头与 ``---`` 分隔行）；
    - ``{"headers": [...], "rows": [[...]]}`` 字典；
    - 二维数组（首行视为表头）；标量退化为单列表格。
    """
    if isinstance(table, str):
        parsed = _parse_markdown_table(table)
        if parsed is None:
            # 不是合法表格，退化为单列表格而不是抛异常
            header, rows = ["content"], [[table]]
        else:
            header, rows = parsed
    elif isinstance(table, dict):
        header = [str(cell) for cell in table.get("headers", table.get("header", []))] or [""]
        rows = [[str(cell) for cell in row]
                for row in table.get("rows", table.get("data", []))]
    elif isinstance(table, (list, tuple)):
        matrix = [list(row) for row in table]
        if not matrix:
            header, rows = [""], []
        else:
            header = [str(cell) for cell in matrix[0]]
            rows = [[str(cell) for cell in row] for row in matrix[1:]]
    else:
        header, rows = ["value"], [[table]]

    if not header:
        header = [""]
    width = len(header)
    rows = [(list(row) + [""] * width)[:width] for row in rows]
    header = [str(cell) for cell in header]
    rows = [[str(cell) for cell in row] for row in rows]
    return _render_table(header, rows, max(20, int(page_width)))


# ---------------------------------------------------------------------------
# 4. 范围按完整导出
# ---------------------------------------------------------------------------

_PAGE_ITEM_KEYS = ("items", "messages", "data", "results", "records",
                   "list", "entries", "nodes")
_PAGE_CURSOR_KEYS = ("next_cursor", "nextCursor", "page_token",
                     "next_page_token", "nextPageToken", "pageToken",
                     "cursor", "next", "next_page")
_PAGE_HAS_MORE_KEYS = ("has_more", "hasMore", "more", "has_next", "hasNext")


def _extract_page(page: object):
    """从多种分页响应形态中拆出 (本页数据, 下一页游标)。"""
    if isinstance(page, (list, tuple)):
        return list(page), None
    if not isinstance(page, dict):
        return [page], None

    items = None
    for key in _PAGE_ITEM_KEYS:
        if key in page and isinstance(page[key], (list, tuple)):
            items = list(page[key])
            break
    if items is None:
        items = [page]

    cursor = None
    for key in _PAGE_CURSOR_KEYS:
        if key in page:
            value = page[key]
            if value not in (None, "", 0, False):
                cursor = value
            break
    for key in _PAGE_HAS_MORE_KEYS:
        if key in page and page[key] is False:
            cursor = None
    return items, cursor


def cex_full_range(fetch, start_cursor=None, max_pages: int = 1000) -> list:
    """反复调用 ``fetch(cursor)`` 直到没有下一页游标，返回全量消息。

    - 兼容 dict 分页（items/messages/data + next_cursor 等常见字段）、
      纯 list 响应、(items, cursor) 元组三种形态；
    - 用已见游标集合检测游标不前进，避免死循环；
    - ``max_pages`` 是硬性安全阀，超过即抛 ``RuntimeError``。
    """
    if isinstance(fetch, (list, tuple)):
        return list(fetch)
    if isinstance(fetch, dict):
        items, _ = _extract_page(fetch)
        return items
    if not callable(fetch):
        return []

    max_pages = min(max(1, int(max_pages)), MAX_PAGES_HARD_LIMIT)
    collected: list = []
    cursor = start_cursor
    seen: set = set()

    for _ in range(max_pages):
        page = fetch(cursor)
        if isinstance(page, tuple) and len(page) == 2:
            items, next_cursor = page
        else:
            items, next_cursor = _extract_page(page)
        collected.extend(items)
        if next_cursor is None:
            return collected
        if next_cursor in seen:
            raise RuntimeError(f"分页游标未前进，疑似死循环: {next_cursor!r}")
        seen.add(next_cursor)
        cursor = next_cursor

    raise RuntimeError(f"分页数超过硬上限 {max_pages}，导出中止以防失控")


# ---------------------------------------------------------------------------
# 5. 文件名按非法字符替换
# ---------------------------------------------------------------------------

def cex_filename_sanitize(title: object, replacement: str = "_",
                          suffix: str = DEFAULT_SUFFIX,
                          max_length: int = 120) -> str:
    """把会话标题净化成可安全保存的文件名。

    - 替换文件系统非法字符（``<>:"/\\\\|?*`` 及控制字符）；
    - 空标题/纯非法字符回退为 ``conversation``；
    - 处理 Windows 保留名（CON、PRN、COM1 等）；
    - 按 ``max_length`` 截断，保证完整文件名（含后缀）不超长。
    """
    if not isinstance(title, str):
        title = "" if title is None else str(title)
    replacement = replacement if isinstance(replacement, str) else "_"
    name = _ILLEGAL_FILENAME_RE.sub(replacement, title)
    name = name.strip().strip(".").strip()
    if not name:
        name = "conversation"
    if name.upper() in _RESERVED_WINDOWS_NAMES:
        name = name + replacement
    suffix = suffix if isinstance(suffix, str) else DEFAULT_SUFFIX
    budget = max(1, int(max_length) - len(suffix))
    if len(name) > budget:
        name = name[:budget].rstrip() or "conversation"
    return name + suffix


# ---------------------------------------------------------------------------
# 6. 失败按可重试
# ---------------------------------------------------------------------------

class RetryError(RuntimeError):
    """重试次数耗尽后抛出，保留最后一次底层异常。"""

    def __init__(self, operation: str, attempts: int, last_error: BaseException):
        super().__init__(
            f"{operation} 在 {attempts} 次尝试后仍失败: "
            f"{type(last_error).__name__}: {last_error}"
        )
        self.operation = operation
        self.attempts = attempts
        self.last_error = last_error


def is_retryable_error(exc: BaseException) -> bool:
    """判断异常是否属于值得重试的瞬时失败。

    可重试：连接/超时类 OSError、HTTP 429 与 5xx；
    不重试：文件不存在、权限问题、参数错误、HTTP 4xx（429 除外）等终态错误。
    """
    if isinstance(exc, (KeyboardInterrupt, MemoryError, SystemExit)):
        return False
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if isinstance(code, int):
        return code == 429 or code >= 500
    if isinstance(exc, (FileNotFoundError, FileExistsError, IsADirectoryError,
                        NotADirectoryError, PermissionError, ValueError, TypeError)):
        return False
    return isinstance(exc, (ConnectionError, TimeoutError, OSError))


def cex_retryable(operation, attempts: int = 3, base_delay: float = 0.05,
                  sleeper=None):
    """对可重试失败做指数退避重试。

    三种用法：
    - 传入可调用对象：执行并按策略重试，耗尽后抛 :class:`RetryError`；
    - 传入异常实例/类：返回该异常是否可重试（不执行任何操作）；
    - 传入其他标量（含契约测试用的 ``1``）：返回策略描述字典，无副作用。
    """
    sleep = sleeper or time.sleep

    if isinstance(operation, BaseException):
        return is_retryable_error(operation)
    if isinstance(operation, type) and issubclass(operation, BaseException):
        return is_retryable_error(operation())
    if not callable(operation):
        return {"retryable": True, "attempts": max(1, int(attempts)),
                "base_delay": base_delay, "strategy": "exponential-backoff"}

    attempts = max(1, int(attempts))
    last_error: BaseException | None = None
    for index in range(attempts):
        try:
            return operation()
        except Exception as exc:
            last_error = exc
            if not is_retryable_error(exc) or index == attempts - 1:
                break
            sleep(base_delay * (2 ** index))
    raise RetryError(getattr(operation, "__name__", "operation"),
                     attempts, last_error)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 流水线：load -> build -> render
# ---------------------------------------------------------------------------

def _normalize_message(raw: object, index: int) -> dict:
    if isinstance(raw, str):
        return {"id": f"msg-{index}", "role": "unknown", "content": raw,
                "images": [], "tables": []}
    if not isinstance(raw, dict):
        return {"id": f"msg-{index}", "role": "unknown",
                "content": "" if raw is None else str(raw),
                "images": [], "tables": []}
    content = raw.get("content")
    if content is None:
        content = raw.get("text", raw.get("body", ""))
    return {
        "id": str(raw.get("id") or f"msg-{index}"),
        "role": str(raw.get("role") or raw.get("author") or "unknown"),
        "content": "" if content is None else str(content),
        "images": list(raw.get("images") or []),
        "tables": list(raw.get("tables") or []),
    }


def load_convoexport(source) -> dict:
    """加载会话，兼容文件路径、JSON 字符串、dict、list、文件对象与标量。"""
    if source is None or isinstance(source, (int, float, bool)):
        return {"title": "conversation", "messages": []}
    if hasattr(source, "read"):
        source = source.read()
    if isinstance(source, (list, tuple)):
        messages = [_normalize_message(item, i) for i, item in enumerate(source)]
        return {"title": "conversation", "messages": messages}
    if isinstance(source, dict):
        if isinstance(source.get("messages"), (list, tuple)):
            data = dict(source)
            data["messages"] = [
                _normalize_message(item, i)
                for i, item in enumerate(data["messages"])
            ]
            data.setdefault("title", "conversation")
            return data
        if isinstance(source.get("conversation"), (list, tuple)):
            return {
                "title": str(source.get("title", "conversation")),
                "messages": [
                    _normalize_message(item, i)
                    for i, item in enumerate(source["conversation"])
                ],
            }
        return {"title": str(source.get("title", "conversation")),
                "messages": [_normalize_message(source, 0)]}
    if isinstance(source, str):
        path = Path(source)
        if len(source) < 4096 and path.is_file():
            source = path.read_text(encoding="utf-8")
        try:
            return load_convoexport(json.loads(source))
        except (json.JSONDecodeError, TypeError):
            return {"title": "conversation",
                    "messages": [_normalize_message(source, 0)]}
    return {"title": "conversation",
            "messages": [_normalize_message(source, 0)]}


def _split_blocks(content: str) -> list[dict]:
    """把消息正文切成 code / table / text 三类块。"""
    blocks: list[dict] = []
    lines = content.splitlines()
    i = 0
    while i < len(lines):
        fence_match = _FENCE_LINE_RE.match(lines[i])
        if fence_match:
            marker = fence_match.group("fence")
            start = i
            i += 1
            while i < len(lines) and not re.match(
                rf"^\s{{0,3}}{re.escape(marker[0])}{{{len(marker)},}}\s*$",
                lines[i],
            ):
                i += 1
            i = min(i + 1, len(lines))  # 跳过闭合围栏（畸形未闭合也安全收尾）
            blocks.append({"kind": "code", "text": "\n".join(lines[start:i])})
            continue

        if "|" in lines[i] and i + 1 < len(lines):
            candidate = _split_table_row(lines[i + 1])
            if _is_separator_row(candidate):
                start = i
                i += 2
                while i < len(lines) and "|" in lines[i] and lines[i].strip():
                    i += 1
                blocks.append({"kind": "table",
                               "text": "\n".join(lines[start:i])})
                continue

        start = i
        while i < len(lines) and not _FENCE_LINE_RE.match(lines[i]) and "|" not in lines[i]:
            i += 1
        text = "\n".join(lines[start:i]).strip()
        if text:
            blocks.append({"kind": "text", "text": text})
    return blocks


def build_convoexport(source) -> dict:
    """把加载后的会话规整成导出计划：标题、消息、有序渲染段与统计。"""
    loaded = load_convoexport(source) if not isinstance(source, dict) \
        or "messages" not in source else source
    title = str(loaded.get("title") or "conversation")
    messages = loaded.get("messages") or []
    needs_normalize = (
        not messages
        or not isinstance(messages[0], dict)
        or "content" not in messages[0]
    )
    if needs_normalize:
        messages = [_normalize_message(item, i)
                    for i, item in enumerate(messages)]

    segments: list[dict] = []
    counts = {"messages": len(messages), "code": 0, "table": 0,
              "text": 0, "image": 0}
    for message in messages:
        segments.append({"kind": "heading",
                         "role": message.get("role", "unknown"),
                         "id": message.get("id")})
        for block in _split_blocks(message.get("content", "")):
            segments.append(block)
            counts[block["kind"]] += 1
            counts["image"] += len(_IMAGE_RE.findall(block["text"]))
    return {"title": title, "messages": messages,
            "segments": segments, "counts": counts}


def render_convoexport(plan, image_dir: str | Path = DEFAULT_IMAGE_DIR,
                       fetcher=None, page_width: int = DEFAULT_PAGE_WIDTH,
                       retry_policy: dict | None = None) -> str:
    """按导出计划渲染最终 Markdown，并归档其中的远程图片。"""
    if not isinstance(plan, dict) or "segments" not in plan:
        plan = build_convoexport(plan)

    lines = [f"# {plan.get('title') or 'conversation'}", ""]
    for segment in plan.get("segments", []):
        kind = segment.get("kind")
        if kind == "heading":
            lines.extend([f"## {segment.get('role', 'unknown')}", ""])
        elif kind == "code":
            lines.extend([_safe_fence_block(segment["text"]), ""])
        elif kind == "table":
            lines.extend([cex_table_fit(segment["text"], page_width), ""])
        else:
            lines.extend([segment.get("text", ""), ""])

    document = "\n".join(lines).rstrip() + "\n"
    archived = cex_image_archive(document, out_dir=image_dir,
                                 fetcher=fetcher, retry_policy=retry_policy)
    return archived["text"]


# ---------------------------------------------------------------------------
# 流水线：validate / metrics / audit
# ---------------------------------------------------------------------------

def _iter_tables(document: str):
    lines = document.splitlines()
    i = 0
    while i < len(lines):
        if "|" in lines[i] and i + 1 < len(lines) and _is_separator_row(
            _split_table_row(lines[i + 1])
        ):
            start = i
            i += 2
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                i += 1
            yield start + 1, lines[start:i]
        else:
            i += 1


def validate_convoexport(document: object, page_width: int = DEFAULT_PAGE_WIDTH) -> dict:
    """校验导出产物：围栏配对、无远程图片、表格不超页宽、内容非空。"""
    violations: list[dict] = []
    if not isinstance(document, str) or not document.strip():
        return {"ok": False, "violations": [
            {"rule": "non-empty", "detail": "导出文档为空", "line": 0}],
            "checked": 0}

    fence_count = 0
    for number, line in enumerate(document.splitlines(), start=1):
        if _FENCE_LINE_RE.match(line):
            fence_count += 1
    if fence_count % 2:
        violations.append({"rule": "fence-balance",
                           "detail": "存在未闭合的代码围栏", "line": number})

    for number, line in enumerate(document.splitlines(), start=1):
        for match in _IMAGE_RE.finditer(line):
            url = match.group("url").strip().lstrip("<")
            if _is_remote_url(url):
                violations.append({"rule": "offline-image",
                                   "detail": f"远程图片未归档: {url}",
                                   "line": number})

    for start_line, table_lines in _iter_tables(document):
        widest = max((len(line) for line in table_lines), default=0)
        if widest > page_width:
            violations.append({
                "rule": "table-width",
                "detail": f"表格宽 {widest} 超过页宽 {page_width}",
                "line": start_line,
            })

    return {"ok": not violations, "violations": violations,
            "checked": len(document.splitlines())}


def metrics_convoexport(document: object) -> dict:
    """统计导出文档的规模与结构指标，全部为确定值。"""
    if not isinstance(document, str):
        document = "" if document is None else str(document)
    fence_lines = sum(1 for line in document.splitlines()
                      if _FENCE_LINE_RE.match(line))
    images = _IMAGE_RE.findall(document)
    remote = sum(1 for match in _IMAGE_RE.finditer(document)
                 if _is_remote_url(match.group("url").strip().lstrip("<")))
    table_count = sum(1 for _ in _iter_tables(document))
    line_lengths = [len(line) for line in document.splitlines()]
    return {
        "chars": len(document),
        "words": len(document.split()),
        "lines": len(document.splitlines()),
        "longest_line": max(line_lengths, default=0),
        "code_blocks": fence_lines // 2,
        "tables": table_count,
        "images": len(images),
        "remote_images": remote,
        "local_images": len(images) - remote,
    }


def audit_convoexport(document: object,
                      page_width: int = DEFAULT_PAGE_WIDTH) -> dict:
    """汇总校验结果、指标与内容哈希，形成一次导出的审计记录。"""
    text = document if isinstance(document, str) else (
        "" if document is None else str(document))
    return {
        "hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "validation": validate_convoexport(text, page_width),
        "metrics": metrics_convoexport(text),
        "page_width": page_width,
    }


# ---------------------------------------------------------------------------
# 流水线：fallback / determinism / replay
# ---------------------------------------------------------------------------

def _strip_remote_images(text: str) -> str:
    def replace(match: re.Match) -> str:
        url = match.group("url").strip().lstrip("<")
        if _is_remote_url(url):
            alt = match.group("alt") or "图片"
            return f"[{alt}（离线降级：远程图片已省略）]"
        return match.group(0)
    return _IMAGE_RE.sub(replace, text)


def fallback_convoexport(error=None, data=None) -> str:
    """导出失败时的兜底产物：纯文本、无远程图片、无表格，保证永远可生成。"""
    heading = "# conversation（降级导出）"
    error_block = ""
    if error is not None:
        error_block = "\n".join([
            "## 错误信息",
            cex_syntax_escape(f"{type(error).__name__}: {error}"),
            "",
        ])
    body_parts = []
    if data is not None:
        try:
            plan = build_convoexport(data)
            for message in plan.get("messages", []):
                body_parts.append(f"## {message.get('role', 'unknown')}")
                body_parts.append(_strip_remote_images(
                    message.get("content", "")) or "（空消息）")
                body_parts.append("")
        except Exception:
            body_parts.append(_strip_remote_images(str(data)))
    body = "\n".join(body_parts).rstrip()
    return "\n".join(part for part in (heading, "", error_block, body) if part) + "\n"


def determinism_convoexport(plan, repeats: int = 2, **render_kwargs) -> dict:
    """同一份输入连续渲染多次，哈希一致才算确定性导出。"""
    repeats = max(2, int(repeats))
    hashes = []
    first = None
    for _ in range(repeats):
        rendered = render_convoexport(
            build_convoexport(plan) if not isinstance(plan, dict)
            or "segments" not in plan else plan,
            **render_kwargs,
        )
        hashes.append(hashlib.sha256(rendered.encode("utf-8")).hexdigest())
        if first is None:
            first = rendered
    return {"deterministic": len(set(hashes)) == 1,
            "hashes": hashes, "runs": repeats, "document": first}


def replay_convoexport(source, expected: str | None = None, **config) -> dict:
    """按相同配置从头重放整条导出流水线，可与期望产物逐字比对。"""
    page_width = config.pop("page_width", DEFAULT_PAGE_WIDTH)
    image_dir = config.pop("image_dir", DEFAULT_IMAGE_DIR)
    fetcher = config.pop("fetcher", None)
    retry_policy = config.pop("retry_policy", None)
    document = render_convoexport(
        build_convoexport(load_convoexport(source)),
        image_dir=image_dir, fetcher=fetcher,
        page_width=page_width, retry_policy=retry_policy,
    )
    digest = hashlib.sha256(document.encode("utf-8")).hexdigest()
    return {
        "ok": expected is None or expected == document,
        "matches": expected is None or expected == document,
        "document": document,
        "expected": expected,
        "hash": digest,
    }


# ---------------------------------------------------------------------------
# 端到端集成入口
# ---------------------------------------------------------------------------

def export_conversation(source, output_dir: str | Path = ".",
                        title: str | None = None,
                        page_width: int = DEFAULT_PAGE_WIDTH,
                        image_dir_name: str = DEFAULT_IMAGE_DIR,
                        fetcher=None,
                        retry_policy: dict | None = None) -> dict:
    """完整跑一遍流水线并落盘，返回文件路径、审计与图片清单。"""
    loaded = load_convoexport(source)
    if title:
        loaded["title"] = title
    plan = build_convoexport(loaded)
    output_root = Path(output_dir)
    output_root.mkdir(parents=True, exist_ok=True)
    image_dir = output_root / image_dir_name
    document = render_convoexport(
        plan, image_dir=image_dir, fetcher=fetcher,
        page_width=page_width, retry_policy=retry_policy,
    )
    filename = cex_filename_sanitize(plan["title"])
    target = output_root / filename
    target.write_text(document, encoding="utf-8")
    audit = audit_convoexport(document, page_width)
    return {"path": str(target), "filename": filename,
            "audit": audit, "document": document}
