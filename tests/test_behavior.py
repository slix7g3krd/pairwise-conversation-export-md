"""六个修复点与端到端流水线的行为测试（不访问真实网络）。"""

import json

import pytest

import ai.convoexport as mod


# --- 1. 结构按语法转义 -------------------------------------------------------

class TestSyntaxEscape:
    def test_plain_content_gets_fenced(self):
        out = mod.cex_syntax_escape("print('hi')", lang="python")
        assert out.startswith("```python\n")
        assert out.endswith("\n```")
        # 闭合围栏独占一行
        assert out.splitlines()[-1] == "```"

    def test_content_with_fence_uses_longer_fence(self):
        content = "bad line\n```\nstill inside\n```\n"
        out = mod.cex_syntax_escape(content)
        lines = out.splitlines()
        # 外层围栏必须比内容里的三反引号更长
        assert lines[0].startswith("````")
        # 把首尾两行去掉后，内容原样保留
        assert "\n".join(lines[1:-1]) == content.rstrip("\n")

    def test_non_string_input_is_stringified(self):
        assert mod.cex_syntax_escape(123).endswith("```")

    def test_unsafe_lang_is_stripped(self):
        out = mod.cex_syntax_escape("x", lang="bad lang!\n")
        assert out.splitlines()[0] == "```"

    def test_empty_content_still_balanced(self):
        out = mod.cex_syntax_escape("")
        assert out.count("```") == 2

    def test_tilde_fence_character_preserved(self):
        out = mod.cex_syntax_escape("~~~\nx", char="~")
        # 内容含 3 个波浪线，围栏必须加长到 4 个
        assert out.splitlines()[0] == "~~~~"
        assert "`" not in out

    def test_render_preserves_tilde_fences(self):
        source = {"messages": [
            {"role": "user", "content": "~~~\ncode line\n~~~"}]}
        doc = mod.render_convoexport(mod.build_convoexport(source))
        assert "~~~" in doc and "code line" in doc
        assert "```" not in doc


# --- 2. 图片按本地归档 -------------------------------------------------------

class TestImageArchive:
    def test_remote_image_downloaded_and_rewritten(self, tmp_path):
        calls = []

        def fake_fetcher(url):
            calls.append(url)
            return b"PNGDATA"

        text = "看图：![示意](https://cdn.example.com/a/b.png) 结束"
        result = mod.cex_image_archive(text, out_dir=tmp_path / "images",
                                       fetcher=fake_fetcher)
        assert result["archived"] == 1
        assert result["failed"] == 0
        assert calls == ["https://cdn.example.com/a/b.png"]
        # 引用被改写为相对路径，且文件真实落盘
        assert "](images/" in result["text"]
        assert "https://" not in result["text"]
        written = list((tmp_path / "images").iterdir())
        assert len(written) == 1 and written[0].read_bytes() == b"PNGDATA"

    def test_duplicate_url_downloaded_once(self, tmp_path):
        count = {"n": 0}

        def fake_fetcher(url):
            count["n"] += 1
            return b"x"

        text = ("![a](http://x/y.png) and ![b](http://x/y.png)")
        result = mod.cex_image_archive(text, out_dir=tmp_path / "img",
                                       fetcher=fake_fetcher)
        assert count["n"] == 1
        assert result["archived"] == 1
        assert result["text"].count("](img/") == 2

    def test_failed_download_is_recorded_and_keeps_original(self, tmp_path):
        def boom(url):
            raise ConnectionError("network down")

        text = "![x](https://x/y.png)"
        result = mod.cex_image_archive(text, out_dir=tmp_path / "img",
                                       fetcher=boom,
                                       retry_policy={"attempts": 2,
                                                     "base_delay": 0})
        assert result["failed"] == 1
        assert result["errors"][0]["status"] == "failed"
        assert "https://x/y.png" in result["text"]

    def test_local_and_data_urls_untouched(self, tmp_path):
        text = ("![a](images/local.png) "
                "![b](data:image/png;base64,AAAA)")
        result = mod.cex_image_archive(text, out_dir=tmp_path / "img",
                                       fetcher=lambda u: b"z")
        assert result["archived"] == 0
        assert result["text"] == text

    def test_scalar_input_has_no_side_effect(self, tmp_path):
        result = mod.cex_image_archive(1, out_dir=tmp_path / "img")
        assert result["text"] == "1"
        assert not (tmp_path / "img").exists()


# --- 3. 表格按列宽适配 -------------------------------------------------------

class TestTableFit:
    def test_wide_table_fits_page_width(self):
        header = ["列" + str(i) for i in range(6)]
        rows = [["很长的单元格内容" * 3 for _ in range(6)] for _ in range(3)]
        table = "| " + " | ".join(header) + " |\n"
        table += "| " + " | ".join(["---"] * 6) + " |\n"
        for row in rows:
            table += "| " + " | ".join(row) + " |\n"

        fitted = mod.cex_table_fit(table, page_width=80)
        assert all(len(line) <= 80 for line in fitted.splitlines())
        # 表头与数据没有丢：把所有物理行的第 N 列片段拼回（3 个数据行内容
        # 完全相同），结果应是原文重复 3 次
        body = [line for line in fitted.splitlines()[2:] if line.strip()]
        columns = list(zip(*(
            [cell.strip() for cell in line.strip("|").split("|")]
            for line in body
        )))
        for column in columns:
            assert "".join(column) == "很长的单元格内容" * 3 * 3
        assert all(f"列{i}" in fitted for i in range(6))

    def test_dict_and_list_inputs(self):
        out = mod.cex_table_fit({"headers": ["a", "b"],
                                 "rows": [["1", "2"]]}, page_width=60)
        assert " a " in out and " b " in out and " 1 " in out
        out2 = mod.cex_table_fit([["h1", "h2"], ["v", "w" * 40]],
                                 page_width=50)
        assert all(len(line) <= 50 for line in out2.splitlines())

    def test_scalar_degrades_to_single_column(self):
        out = mod.cex_table_fit(7)
        assert "value" in out and " 7 " in out


# --- 4. 范围按完整导出 -------------------------------------------------------

class TestFullRange:
    def test_dict_pagination_collects_everything(self):
        pages = [
            {"items": [1, 2], "next_cursor": "c1"},
            {"items": [3], "next_cursor": "c2"},
            {"items": [4, 5], "next_cursor": None},
        ]
        sequence = iter(pages)
        result = mod.cex_full_range(lambda cursor: next(sequence))
        assert result == [1, 2, 3, 4, 5]

    def test_tuple_pages(self):
        pages = iter([([1], "a"), ([2], None)])
        assert mod.cex_full_range(lambda c: next(pages)) == [1, 2]

    def test_has_more_false_terminates(self):
        result = mod.cex_full_range(
            lambda c: {"messages": [9], "has_more": False, "next_cursor": "x"})
        assert result == [9]

    def test_stuck_cursor_raises(self):
        def fetch(cursor):
            return {"items": [1], "next_cursor": "same"}

        with pytest.raises(RuntimeError):
            mod.cex_full_range(fetch)

    def test_max_pages_hard_cap(self):
        def fetch(cursor):
            return {"items": [], "next_cursor": (cursor or 0) + 1}

        with pytest.raises(RuntimeError):
            mod.cex_full_range(fetch, max_pages=5)

    def test_plain_list_passthrough(self):
        assert mod.cex_full_range([1, 2, 3]) == [1, 2, 3]


# --- 5. 文件名按非法字符替换 --------------------------------------------------

class TestFilenameSanitize:
    def test_slash_and_illegal_chars_replaced(self):
        name = mod.cex_filename_sanitize('a/b:c?"d*')
        assert "/" not in name and ":" not in name
        assert "?" not in name and "*" not in name
        assert name.endswith(".md")

    def test_empty_title_fallback(self):
        assert mod.cex_filename_sanitize("   ") == "conversation.md"
        assert mod.cex_filename_sanitize(None) == "conversation.md"

    def test_reserved_windows_name(self):
        assert mod.cex_filename_sanitize("CON").startswith("CON_")

    def test_length_budget_keeps_suffix(self):
        name = mod.cex_filename_sanitize("x" * 300, max_length=50)
        assert len(name) <= 50
        assert name.endswith(".md")


# --- 6. 失败按可重试 ---------------------------------------------------------

class TestRetryable:
    def test_retry_succeeds_after_transient_failures(self):
        state = {"n": 0}

        def flaky():
            state["n"] += 1
            if state["n"] < 3:
                raise ConnectionError("reset")
            return "ok"

        assert mod.cex_retryable(flaky, attempts=3, base_delay=0) == "ok"
        assert state["n"] == 3

    def test_terminal_error_not_retried(self):
        state = {"n": 0}

        def always_bad():
            state["n"] += 1
            raise ValueError("bad input")

        with pytest.raises(mod.RetryError):
            mod.cex_retryable(always_bad, attempts=5, base_delay=0)
        assert state["n"] == 1

    def test_exhaustion_raises_retry_error(self):
        def boom():
            raise TimeoutError("slow")

        with pytest.raises(mod.RetryError):
            mod.cex_retryable(boom, attempts=2, base_delay=0)

    def test_error_classification(self):
        assert mod.cex_retryable(TimeoutError()) is True
        assert mod.cex_retryable(ConnectionError()) is True
        assert mod.cex_retryable(FileNotFoundError()) is False
        assert mod.cex_retryable(ValueError()) is False

    def test_scalar_returns_policy_descriptor(self):
        descriptor = mod.cex_retryable(1)
        assert descriptor["retryable"] is True
        assert descriptor["attempts"] >= 1


# --- 端到端流水线 ------------------------------------------------------------

class TestPipeline:
    def _source(self):
        return {
            "title": "项目/复盘:第一轮?",
            "messages": [
                {"id": "m1", "role": "user",
                 "content": "帮我看下这段代码：\n"
                            + mod.cex_syntax_escape("```\nx = 1\n```",
                                                    lang="python")},
                {"id": "m2", "role": "assistant",
                 "content": "结果如下：\n"
                            "| 指标 | 数值 |\n|---|---|\n"
                            "| 延迟 | " + "很长" * 30 + " |\n\n"
                            "![截图](https://cdn.example.com/shot.png)"},
            ],
        }

    def test_end_to_end_export(self, tmp_path):
        def fake_fetcher(url):
            assert url == "https://cdn.example.com/shot.png"
            return b"IMAGE"

        result = mod.export_conversation(
            self._source(), output_dir=tmp_path,
            fetcher=fake_fetcher, page_width=80,
            retry_policy={"attempts": 2, "base_delay": 0})

        # 文件名净化：斜杠已被替换，文件可保存
        assert "/" not in result["filename"]
        assert (tmp_path / result["filename"]).is_file()

        document = result["document"]
        audit = result["audit"]
        # 远程图片已本地化
        assert "https://" not in document
        assert "images/" in document
        # 表格适配：没有超宽行
        assert audit["validation"]["ok"] is True
        assert audit["metrics"]["code_blocks"] >= 1
        assert audit["metrics"]["tables"] == 1
        assert audit["metrics"]["local_images"] == 1

    def test_validate_detects_remote_image_and_bad_fence(self):
        bad = "# t\n![x](https://x/y.png)\n```\nunclosed"
        report = mod.validate_convoexport(bad)
        rules = {v["rule"] for v in report["violations"]}
        assert "offline-image" in rules
        assert "fence-balance" in rules
        assert report["ok"] is False

    def test_fallback_export_never_contains_remote_images(self):
        text = mod.fallback_convoexport(
            error=RuntimeError("boom"),
            data={"messages": [{"role": "user",
                                "content": "![x](https://x/y.png) 请看"}]})
        assert "https://" not in text
        assert "降级" in text

    def test_determinism(self):
        plan = mod.build_convoexport(self._source())
        report = mod.determinism_convoexport(plan, repeats=3,
                                             fetcher=lambda u: b"x")
        assert report["deterministic"] is True
        assert len(set(report["hashes"])) == 1

    def test_replay_matches_expected(self):
        source = {"title": "t", "messages": [
            {"role": "user", "content": "hello"}]}
        first = mod.replay_convoexport(source, fetcher=lambda u: b"x")
        again = mod.replay_convoexport(source, expected=first["document"],
                                       fetcher=lambda u: b"x")
        assert again["ok"] is True
        mismatch = mod.replay_convoexport(source, expected="different",
                                          fetcher=lambda u: b"x")
        assert mismatch["ok"] is False

    def test_load_accepts_json_string_and_file(self, tmp_path):
        payload = {"title": "f", "messages": [{"role": "user",
                                               "content": "hi"}]}
        path = tmp_path / "convo.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        loaded = mod.load_convoexport(str(path))
        assert loaded["title"] == "f"
        assert loaded["messages"][0]["content"] == "hi"
        loaded2 = mod.load_convoexport(json.dumps(payload))
        assert loaded2["messages"][0]["id"] == loaded["messages"][0]["id"]

    def test_metrics_shape(self):
        doc = mod.render_convoexport(
            mod.build_convoexport([{"role": "user", "content": "hi"}]))
        metrics = mod.metrics_convoexport(doc)
        for key in ("chars", "words", "lines", "code_blocks", "tables",
                    "images", "remote_images", "local_images",
                    "longest_line"):
            assert key in metrics
        assert metrics["chars"] > 0
