"""
Shared environment setup for all Ziya entry points (server, CLI).

This is the single source of truth for translating parsed CLI arguments into
environment variables.  Entry-point-specific code (server's AST/MCP flags,
CLI's debug/logger reconfiguration) stays in the respective caller —
everything else lives here.
"""

import os
import sys
from typing import Any

from app.utils.logging_utils import logger
from app.config.env_registry import ziya_env
import app.config.models_config as config


# ---------------------------------------------------------------------------
# Helpers (moved from main.py so both entry points can use them)
# ---------------------------------------------------------------------------

def find_endpoint_for_model(model: str):
    """Find which endpoint contains the specified model."""
    for endpoint, models in config.MODEL_CONFIGS.items():
        if model in models:
            return endpoint
    return None


def validate_model_and_endpoint(endpoint, model, explicit_endpoint=False):
    """
    Validate that the specified endpoint and model are compatible.

    Returns:
        tuple: (is_valid, error_message, corrected_endpoint)
    """
    # Auto-detect endpoint for the model when user didn't explicitly pick one
    if (model and endpoint in config.MODEL_CONFIGS
            and model not in config.MODEL_CONFIGS[endpoint]
            and not explicit_endpoint):
        correct_endpoint = find_endpoint_for_model(model)
        if correct_endpoint:
            return True, None, correct_endpoint

    if endpoint not in config.MODEL_CONFIGS:
        valid_endpoints = ", ".join(config.MODEL_CONFIGS.keys())
        return False, (f"Invalid endpoint: '{endpoint}'. "
                       f"Valid endpoints are: {valid_endpoints}"), None

    if model is None:
        model = config.DEFAULT_MODELS.get(endpoint)

    if model not in config.MODEL_CONFIGS[endpoint]:
        valid_models = ", ".join(config.MODEL_CONFIGS[endpoint].keys())
        return False, (f"Invalid model: '{model}' for endpoint '{endpoint}'. "
                       f"Valid models are: {valid_models}"), None

    return True, None, endpoint


def _was_flag_explicit(flag_name: str) -> bool:
    """Return True if *--flag_name* appeared explicitly on the command line."""
    return any(
        arg == f'--{flag_name}' or arg.startswith(f'--{flag_name}=')
        for arg in sys.argv[1:]
    )


# ---------------------------------------------------------------------------
# Core shared setup
# ---------------------------------------------------------------------------

def setup_environment(args: Any) -> None:
    """
    Translate parsed CLI arguments into environment variables.

    Handles every setting that is common to *all* Ziya entry points:
    root directory, file inclusion/exclusion, AWS profile & region
    (with model-specific defaults), endpoint + model validation &
    auto-detection, model parameter flags, model ID override, and
    ZIYA_TEMPLATES_DIR.

    Callers add entry-point-specific extras *after* this returns
    (e.g. AST/MCP/ephemeral for the server; debug logging for the CLI).
    """

    # .env is loaded here, once, at startup.  app/agents/models.py used to
    # load it at import time, so any import of that module rewrote the
    # process environment.  Loaded first: the settings below read variables
    # the file may define.  override=True is what the import-time load used.
    from dotenv import main as _dotenv
    _dotenv_path = _dotenv.find_dotenv()
    if _dotenv_path:
        _dotenv.load_dotenv(_dotenv_path, override=True)
        logger.debug(f"Loaded environment variables from {_dotenv_path}")


    # A TeX Live that ziya-install-extras installed under $HOME is on no PATH
    # until the user edits their shell startup. Find it the way the installer
    # does, so the startup banner, the renderer's probe and its latex/dvisvgm
    # subprocesses all see one toolchain -- ahead of any older distro TeX.
    from app.utils.optional_features import ensure_home_texlive_on_path
    ensure_home_texlive_on_path()

    # -- Root directory (always direct-assign; never setdefault) ------------
    root_arg = getattr(args, 'root', None)
    root_dir = root_arg or os.getcwd()
    # Canonicalize at this write boundary so every downstream reader
    # (~30 sites) sees one stable absolute form. This matches the other two
    # boundaries that already abspath: the /root command (cli.py) and the
    # per-request workspace path (mcp/manager.py). Without this, a raw `.`,
    # `~/proj`, trailing slash, or `../` leaks through and fails to match the
    # abspath'd values those paths are later compared against.
    root_dir = os.path.abspath(os.path.expanduser(root_dir))
    os.environ["ZIYA_USER_CODEBASE_DIR"] = root_dir
    # Record whether the root was explicitly supplied (--root/--directory) so
    # the frontend can give an explicit startup directory precedence over a
    # browser's remembered last project when opening new web sessions.
    if root_arg:
        os.environ["ZIYA_EXPLICIT_ROOT"] = "true"
    else:
        os.environ.pop("ZIYA_EXPLICIT_ROOT", None)

    # -- File inclusion / exclusion -----------------------------------------
    exclude = getattr(args, 'exclude', None)
    if exclude:
        os.environ["ZIYA_ADDITIONAL_EXCLUDE_DIRS"] = ','.join(exclude)

    include_only = getattr(args, 'include_only', None)
    if include_only:
        os.environ["ZIYA_INCLUDE_ONLY_DIRS"] = ','.join(include_only)
        logger.info(f"Only including specified directories/files: {','.join(include_only)}")

    include = getattr(args, 'include', None)
    if include:
        os.environ["ZIYA_INCLUDE_DIRS"] = ','.join(include)
        logger.info(f"Including external paths: {','.join(include)}")

    # -- Network: outbound proxy / corporate CA bundle -----------------------
    # Corporate environments often force AI-provider traffic through an
    # egress proxy (frequently TLS-intercepting).  One flag/env var fans out
    # to the variable each transport stack actually reads: botocore honors
    # HTTPS_PROXY + AWS_CA_BUNDLE, httpx (anthropic/openai SDKs) honors
    # HTTPS_PROXY + SSL_CERT_FILE, requests honors REQUESTS_CA_BUNDLE.
    proxy = getattr(args, 'proxy', None) or os.environ.get("ZIYA_PROXY")
    if proxy:
        os.environ["ZIYA_PROXY"] = proxy
        os.environ["HTTPS_PROXY"] = proxy
        os.environ["HTTP_PROXY"] = proxy
        logger.info(f"Routing outbound traffic via proxy: {proxy}")

    ca_bundle = getattr(args, 'ca_bundle', None) or os.environ.get("ZIYA_CA_BUNDLE")
    if ca_bundle:
        ca_path = os.path.abspath(os.path.expanduser(ca_bundle))
        if not os.path.isfile(ca_path):
            logger.error(f"CA bundle file not found: {ca_path}")
            logger.error("Provide a readable PEM file via --ca-bundle or ZIYA_CA_BUNDLE.")
            sys.exit(1)
        os.environ["ZIYA_CA_BUNDLE"] = ca_path
        os.environ["AWS_CA_BUNDLE"] = ca_path        # botocore (Bedrock)
        os.environ["SSL_CERT_FILE"] = ca_path        # httpx (anthropic/openai SDKs)
        os.environ["REQUESTS_CA_BUNDLE"] = ca_path   # requests
        logger.info(f"Using custom CA bundle for outbound TLS: {ca_path}")

    # -- AWS profile --------------------------------------------------------
    endpoint = getattr(args, 'endpoint', config.DEFAULT_ENDPOINT)
    profile = getattr(args, 'profile', None)

    if endpoint == "google" and profile:
        logger.error("--profile is for AWS Bedrock and cannot be used with --endpoint google.")
        logger.error("Please remove --profile or use --endpoint bedrock.")
        sys.exit(1)

    if profile:
        os.environ["ZIYA_AWS_PROFILE"] = profile
        os.environ["AWS_PROFILE"] = profile
        logger.info(f"Using AWS profile: {profile}")
    elif os.environ.get("ZIYA_AWS_PROFILE") and not os.environ.get("AWS_PROFILE"):
        os.environ["AWS_PROFILE"] = os.environ["ZIYA_AWS_PROFILE"]
        logger.info(f"Using AWS profile from ZIYA_AWS_PROFILE: {os.environ['ZIYA_AWS_PROFILE']}")
    elif endpoint == "bedrock":
        # No profile named anywhere.  If ~/.aws holds exactly one (or the
        # "ziya" convenience profile), run against it rather than failing
        # on boto3's empty default chain and telling the user to pass
        # --profile for the only profile they have.  Exported here, not
        # just resolved in create_fresh_boto3_session, so the provider
        # paths that build boto3 clients directly see the same choice.
        from app.utils.aws_utils import implicit_aws_profile
        implicit = implicit_aws_profile()
        if implicit:
            os.environ["ZIYA_AWS_PROFILE"] = implicit
            os.environ["AWS_PROFILE"] = implicit
            logger.info(f"No --profile given; using the only AWS profile found: {implicit}")

    # -- AWS region ---------------------------------------------------------
    # args.region is None when the user didn't pass --region (default changed
    # to None in common_args).  In that case we fall through to model-specific
    # or global defaults so MODEL_DEFAULT_REGIONS actually takes effect.
    explicit_region = getattr(args, 'region', None)
    model = getattr(args, 'model', None)

    # Resolve model aliases (e.g. --model fable → fable5) before the value is
    # used for region defaults, endpoint validation, or ZIYA_MODEL.  Without
    # this the startup --model flag only accepts canonical names, while the
    # interactive /model command resolves aliases — an inconsistency that made
    # "--model fable" fail.  Resolution is per-endpoint, matching /model.
    if model:
        _aliases = config.MODEL_ALIASES.get(endpoint, {})
        if model not in config.MODEL_CONFIGS.get(endpoint, {}) and model in _aliases:
            logger.info(f"Resolved model alias '{model}' → '{_aliases[model]}'")
            model = _aliases[model]

    if explicit_region:
        os.environ["AWS_REGION"] = explicit_region
        # Ziya-owned record of the user's explicit choice. AWS_REGION is
        # cleared by ModelManager._reset_state() on every model switch so a
        # model-default region can be re-selected; this lets the reset tell
        # an explicit --region apart from a default and restore it instead.
        os.environ["ZIYA_AWS_REGION"] = explicit_region
        logger.info(f"Using AWS region from command line: {explicit_region}")
    elif model and model in config.MODEL_DEFAULT_REGIONS:
        region = config.MODEL_DEFAULT_REGIONS[model]
        os.environ["AWS_REGION"] = region
        logger.info(f"Using model-specific default region for {model}: {region}")
    else:
        os.environ["AWS_REGION"] = config.DEFAULT_REGION
        logger.info(f"Using default region: {config.DEFAULT_REGION}")

    # -- Endpoint + model validation ----------------------------------------
    explicit_endpoint = _was_flag_explicit('endpoint')
    is_valid, error_message, corrected_endpoint = validate_model_and_endpoint(
        endpoint, model, explicit_endpoint=explicit_endpoint,
    )
    if not is_valid:
        logger.error(error_message)
        sys.exit(1)

    if corrected_endpoint and corrected_endpoint != endpoint:
        logger.info(f"Auto-detected endpoint '{corrected_endpoint}' for model '{model}'")
        endpoint = corrected_endpoint
        if hasattr(args, 'endpoint'):
            args.endpoint = corrected_endpoint

    # -- Credential-based endpoint auto-selection ---------------------------
    # First-run UX: if the user picked neither --endpoint nor --model, the
    # default is bedrock. When bedrock has no credentials but exactly one
    # other provider does, switch to it (and say so, once) rather than telling
    # a Google/OpenAI/Anthropic user to configure AWS.
    if not explicit_endpoint and not _was_flag_explicit('model'):
        from app.utils.provider_detection import (
            maybe_autoselect_endpoint, announce_autoselect,
        )
        chosen = maybe_autoselect_endpoint(endpoint, explicit_endpoint)
        if chosen and chosen != endpoint:
            announce_autoselect(chosen)
            endpoint = chosen
            model = model or config.DEFAULT_MODELS.get(endpoint, "")
            if hasattr(args, 'endpoint'):
                args.endpoint = chosen

    from app.utils.local_models import is_local_endpoint
    if is_local_endpoint(endpoint):
        # Every running local server becomes its own endpoint
        # (local-dwarfstar, local-ollama, ...); the bare alias pins to one of
        # them here so ZIYA_ENDPOINT names a concrete server and ZIYA_MODEL
        # below is a model that server actually has.
        try:
            from app.utils.local_models import register_local_endpoints, resolve_local_alias
            register_local_endpoints()
            endpoint = resolve_local_alias(endpoint)
            if hasattr(args, 'endpoint'):
                args.endpoint = endpoint
        except Exception as e:  # never block startup on discovery
            logger.warning(f"local model discovery failed: {e}")
    os.environ["ZIYA_ENDPOINT"] = endpoint
    # Always set ZIYA_MODEL so a stale value from a previous run or shell
    # export doesn't leak across endpoint switches.
    os.environ["ZIYA_MODEL"] = model or config.DEFAULT_MODELS.get(endpoint, "")

    # -- Model parameter flags ----------------------------------------------
    if getattr(args, 'temperature', None) is not None:
        os.environ["ZIYA_TEMPERATURE"] = str(args.temperature)
    if getattr(args, 'top_p', None) is not None:
        os.environ["ZIYA_TOP_P"] = str(args.top_p)
    if getattr(args, 'top_k', None) is not None:
        os.environ["ZIYA_TOP_K"] = str(args.top_k)
    if getattr(args, 'max_output_tokens', None) is not None:
        os.environ["ZIYA_MAX_OUTPUT_TOKENS"] = str(args.max_output_tokens)
    if getattr(args, 'thinking_level', None) is not None:
        os.environ["ZIYA_THINKING_LEVEL"] = args.thinking_level

    # -- Model ID override --------------------------------------------------
    if getattr(args, 'model_id', None) is not None:
        os.environ["ZIYA_MODEL_ID_OVERRIDE"] = args.model_id
        logger.info(f"Overriding model ID with: {args.model_id}")

    # -- Templates directory ------------------------------------------------
    current_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    templates_dir = os.path.join(current_dir, "templates")
    os.environ["ZIYA_TEMPLATES_DIR"] = templates_dir

    # -- Memory system (default-on; opt out via ZIYA_ENABLE_MEMORY=false) -----
    # Materialize the flag into os.environ so BOTH ziya_env() consumers
    # (server.py background init, system_jobs mind-map reorg) AND the call
    # sites that read os.environ.get("ZIYA_ENABLE_MEMORY") directly
    # (model_routes.py's memoryEnabled flag, is_builtin_category_enabled)
    # observe the same value.  An explicit env value — or the --memory
    # flag — still wins over the default.
    if getattr(args, 'memory', False):
        os.environ["ZIYA_ENABLE_MEMORY"] = "true"
        logger.info("Persistent memory system enabled (experimental)")
    else:
        os.environ.setdefault("ZIYA_ENABLE_MEMORY", "true")

    # -- Memory store location / reference-set mode ----------------------------
    # Resolved here, before any get_memory_storage() call, because the store
    # is a lazy singleton keyed on app.utils.paths.get_memory_dir().
    _setup_memory_store(args)


def _setup_memory_store(args: Any) -> None:
    """Apply --memory-dir / --memory-bundle / --memory-readonly.

    Seeding runs with writes allowed; the read-only flag is set afterwards
    so a reference run still gets its bundle on disk.
    """
    import json
    from pathlib import Path
    from app.utils.paths import MEMORY_DIR_ENV, MEMORY_READONLY_ENV

    mem_dir = getattr(args, 'memory_dir', None)
    bundle = getattr(args, 'memory_bundle', None)
    readonly = getattr(args, 'memory_readonly', False)

    if bundle and not mem_dir:
        import tempfile
        import atexit
        import shutil
        mem_dir = tempfile.mkdtemp(prefix="ziya-memory-")
        logger.info(f"Memory bundle given without --memory-dir; using {mem_dir} for this run")
        # The run owns this copy; nothing else will ever read it.  Remove it
        # at exit so repeated headless runs do not pile ziya-memory-* up in
        # $TMPDIR.  Pass --memory-dir to keep a store across runs.
        atexit.register(shutil.rmtree, mem_dir, ignore_errors=True)
    if mem_dir:
        os.environ[MEMORY_DIR_ENV] = str(Path(mem_dir).expanduser())
        logger.info(f"Memory store: {os.environ[MEMORY_DIR_ENV]}")
    if bundle:
        from app.utils.memory_import import seed_store
        try:
            with open(Path(bundle).expanduser(), "r", encoding="utf-8") as fh:
                obj = json.load(fh)
            result = seed_store(os.environ[MEMORY_DIR_ENV], obj, source=str(bundle))
        except (OSError, ValueError, json.JSONDecodeError) as e:
            logger.error(f"--memory-bundle {bundle}: {e}")
            sys.exit(2)
        logger.info(f"Memory bundle {bundle}: {result['imported']} imported, "
                    f"{result['counts'].get('identical', 0)} already present")
        if result["imported"]:
            logger.info("Semantic retrieval over imported memories needs an embedding "
                        "backfill (Memory Browser > Health, or POST /api/v1/memory/embeddings/backfill); "
                        "keyword search works immediately.")
    if readonly:
        os.environ[MEMORY_READONLY_ENV] = "1"
        logger.info("Memory store is read-only for this run: no extraction, no writes")
