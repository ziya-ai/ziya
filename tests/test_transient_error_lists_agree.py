"""The streaming executor and infra_errors agree on what a server error looks like.

``StreamingToolExecutor._classify_and_handle_error`` keeps an inline list of
message fragments that mean "the service failed, try again"
(``is_transient``).  ``app.utils.infra_errors.retryable_kind`` decides the
same thing for the invoke and stream retry loops in app/agents/agent.py and
was written from that list.  A fragment added to one and not the other makes
the two paths retry different failures, so this reads the executor's list
from its source and checks every fragment against the shared classifier.
"""
import ast
from pathlib import Path

from app.utils.infra_errors import retryable_kind

SOURCE = Path(__file__).resolve().parent.parent / "app" / "streaming_tool_executor.py"


def _executor_fragments():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "is_transient"
                and isinstance(node.value, ast.Call) and getattr(node.value.func, "id", "") == "any"):
            comp = node.value.args[0]
            return [e.value for e in comp.generators[0].iter.elts if isinstance(e, ast.Constant)]
    return []


def test_the_executors_list_is_found():
    frags = _executor_fragments()
    assert "ServiceUnavailableException" in frags and len(frags) >= 5, frags


def test_every_fragment_the_executor_retries_is_retryable_for_the_agent_loops():
    missing = [f for f in _executor_fragments()
               if retryable_kind(RuntimeError(f"upstream said: {f} (request id 1)")) != "transient_service_error"]
    assert missing == [], f"infra_errors does not treat these as server errors: {missing}"


def test_a_rejected_request_is_not_retryable():
    assert retryable_kind(RuntimeError("ValidationException: Input is too long")) == ""
