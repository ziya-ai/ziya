"""Credentials a command printed are removed from what the model reads and
from job journals.

A tool result enters the conversation, the saved transcript and the
retained-result store through ``normalize_for_context``; a managed job's
output is written to its journal by ``app/jobs/wrap.py``.  Neither removed
a credential: ``pip config list`` put a package-index token into the
transcript, and ``env`` an AWS secret key.  Both now run the redactor the
shadow journals use (app/shadow/redaction.py) in its strict form: the shape
rules as they are, and a ``password=`` / ``token:`` value only when it
looks like a credential, so program text a tool printed is kept.  Tools
whose output is a project file's content are not redacted: the model edits
those files against that text.
"""
import json

import pytest

from app.shadow.redaction import redact_text
from app.utils.tool_result_sanitizer import normalize_for_context, sanitize_for_context

TOKEN = "DUMMYTOKEN0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJ"
PIP = f"global.index-url='https://aws:{TOKEN}@dummy-1.d.codeartifact.us-west-2.amazonaws.com/simple/'"
SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
CODE = "\n".join([
    'password = request.form.get("password")',
    "api_key=self.api_key",
    "token: str = Field(...)",
    "max_tokens=100000",
    "secret_name = config.secret_v2_name",
])


@pytest.mark.parametrize("tool", ["run_shell_command", "mcp_run_shell_command", "job_read",
                                  "some_remote_tool"])
def test_a_printed_credential_is_removed_from_what_the_model_reads(tool):
    out = sanitize_for_context(PIP, tool, {"command": "pip config list"})   # under 200 chars
    assert TOKEN not in out and "@dummy-1.d.codeartifact" in out
    env = f"PATH=/usr/bin\nAWS_SECRET_ACCESS_KEY={SECRET}\nHOME=/Users/x\n" + "x\n" * 150
    out = sanitize_for_context(env, tool, {})
    assert SECRET not in out and "PATH=/usr/bin" in out and "HOME=/Users/x" in out
    assert normalize_for_context(PIP, tool, {}) == sanitize_for_context(PIP, tool, {})  # retained text too


def test_program_text_is_kept():
    assert sanitize_for_context(CODE, "run_shell_command", {}) == CODE
    # Control: the shadow journals' (non-strict) form does rewrite it.
    assert redact_text('password = request.form.get("password")') != \
        'password = request.form.get("password")'


@pytest.mark.parametrize("tool", ["file_read", "mcp_file_read", "file_search", "show_document"])
def test_a_project_files_content_is_not_rewritten(tool):
    assert TOKEN in sanitize_for_context(PIP, tool, {"path": "pip.conf"})


def test_a_job_journal_does_not_keep_a_credential(tmp_path):
    from app.jobs.wrap import _Journal
    j = _Journal(str(tmp_path))
    seq = j.cmd(f"curl https://u:{TOKEN}@host.example/x")
    j.output(f"key AKIAIOSFODNN7EXAMPLE\n{PIP}\n", seq)
    j.output("-----BEGIN RSA PRIVATE KEY-----\nQUJDREVGSElKS0xN\n", seq)   # split across chunks
    j.output("UVJTVFVWV1hZWg==\n-----END RSA PRIVATE KEY-----\nafter\n", seq)
    j.output(CODE + "\n", seq)
    text = "".join(json.loads(l).get("text", "")
                   for l in (tmp_path / "journal.jsonl").read_text().splitlines())
    for secret in (TOKEN, "AKIAIOSFODNN7EXAMPLE", "QUJDREVGSElKS0xN", "UVJTVFVWV1hZWg"):
        assert secret not in text
    assert "host.example/x" in text and "after" in text and CODE in text
