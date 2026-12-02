import pytest
import ai.convoexport as mod

CASES = [
    ("cex_syntax_escape", (1,)),
    ("cex_image_archive", (1,)),
    ("cex_table_fit", (1,)),
    ("cex_full_range", (1,)),
    ("cex_filename_sanitize", (1,)),
    ("cex_retryable", (1,)),
    ("load_convoexport", (1,)),
    ("build_convoexport", (1,)),
    ("render_convoexport", (1,)),
    ("validate_convoexport", (1,)),
    ("metrics_convoexport", (1,)),
    ("audit_convoexport", (1,)),
    ("fallback_convoexport", (1,)),
    ("determinism_convoexport", (1,)),
    ("replay_convoexport", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
