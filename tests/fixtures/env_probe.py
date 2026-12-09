"""AC 4 probe (design/data-reuse-spec.md §10.2 row 4 as amended by §0.4.3).

Usage: python3 env_probe.py <R> [<private_prefix>]

R is Ziya's package root, computed by the TEST process and passed here; it is
never read from this process's environment.  The script performs no sys.path
scrub: it only inspects what the job runner handed it.

Exit 0 when R is not on sys.path and, if ``import app`` succeeds, app.__file__
is not under R.  When a Ziya-private prefix is given (dedicated venv install),
also asserts sys.prefix differs from it and VIRTUAL_ENV is not under it.
"""
import json
import os
import sys


def _real(p):
    return os.path.realpath(p) if p else p


def _under(path, root):
    path, root = _real(path), _real(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def main(argv):
    r = _real(argv[1])
    prefix = argv[2] if len(argv) > 2 and argv[2] else None
    problems = []
    on_path = [p for p in sys.path if p and _real(p) == r]
    if on_path:
        problems.append("package root on sys.path: %r" % on_path)
    app_file = None
    try:
        import app  # noqa: F401
        app_file = getattr(app, "__file__", None) or str(list(getattr(app, "__path__", [])))
        if app_file and _under(app_file, r):
            problems.append("import app resolved under the package root: %s" % app_file)
    except ImportError:
        pass
    if prefix:
        if _real(sys.prefix) == _real(prefix):
            problems.append("sys.prefix is Ziya's private prefix")
        ve = os.environ.get("VIRTUAL_ENV")
        if ve and _under(ve, prefix):
            problems.append("VIRTUAL_ENV under Ziya's private prefix")
    print("ENV_PROBE=" + json.dumps({"ok": not problems, "problems": problems, "app_file": app_file}))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
