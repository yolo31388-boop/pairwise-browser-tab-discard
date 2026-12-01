import pytest
import desktop.tabs as mod

CASES = [
    ("tab_restore_anchor", (1,)),
    ("tab_draft_safe_point", (1,)),
    ("tab_session_order", (1,)),
    ("tab_auth_broadcast", (1,)),
    ("tab_wake_schedule", (1,)),
    ("tab_sleep_policy", (1,)),
    ("load_tabs", (1,)),
    ("build_tabs", (1,)),
    ("render_tabs", (1,)),
    ("validate_tabs", (1,)),
    ("metrics_tabs", (1,)),
    ("audit_tabs", (1,)),
    ("fallback_tabs", (1,)),
    ("determinism_tabs", (1,)),
    ("replay_tabs", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
