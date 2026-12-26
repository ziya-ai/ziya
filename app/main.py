# CRITICAL: Set execution mode FIRST before any other imports
# This must be the very first thing to ensure logging is configured correctly
import sys
import os
from app.cli_commands import TOP_LEVEL_COMMANDS, command_flag_to_word, unknown_command_message
if any(cmd in command_flag_to_word(sys.argv) for cmd in TOP_LEVEL_COMMANDS):
    os.environ["ZIYA_MODE"] = "chat"
    os.environ.setdefault("ZIYA_LOG_LEVEL", "WARNING")
elif "--cli" not in sys.argv and os.environ.get("ZIYA_MODE") == "chat":
    # Server start.  A chat mode here was inherited from a parent CLI
    # process (a `ziya shadow` terminal, a shell-out from `ziya chat`), not
    # chosen for this one: it would send the CLI prompt block to browser
    # sessions and quiet the server log.
    os.environ["ZIYA_MODE"] = "server"

# Suppress transformers warning about PyTorch/TensorFlow not being installed
# We only use transformers for tokenization, not ML models
os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")
import argparse
import os.path
import subprocess
import warnings
from typing import Optional

from app.utils.logging_utils import logger, uvicorn_log_config
from app.utils.process_utils import configure_stdio, env_hint
from app.utils.version_util import get_current_version, get_latest_version
from app.utils import install_lock

from app.config.env_registry import ziya_env
# Import configuration instead of individual constants
import app.config.models_config as config
from app.config.app_config import DEFAULT_PORT

# Shared environment setup (common to server + CLI)
from app.config.environment import setup_environment as _shared_setup_environment
# Re-export for backward compatibility (used by tests and possibly plugins)
from app.config.environment import find_endpoint_for_model, validate_model_and_endpoint  # noqa: F401

def get_available_models(endpoint=None):
    """Get list of available models for an endpoint or all endpoints."""
    if endpoint:
        if endpoint not in config.MODEL_CONFIGS:
            return []
        return list(config.MODEL_CONFIGS[endpoint].keys())
    
    # If no endpoint specified, get all models
    all_models = []
    for endpoint_models in config.MODEL_CONFIGS.values():
        all_models.extend(endpoint_models.keys())
    return all_models

def parse_arguments():
    from app.config.common_args import add_common_arguments
    
    parser = argparse.ArgumentParser(
        description="Run with custom options",
        formatter_class=argparse.RawTextHelpFormatter
    )
    
    # Add all common arguments (shared with CLI subcommands)
    add_common_arguments(parser)
    
    # Server-specific arguments (not used by CLI subcommands)
    # Default honors ZIYA_PORT from the environment (registry declares
    # cli_flag="--port" for it); explicit --port still wins.
    parser.add_argument("--port", type=int, default=ziya_env("ZIYA_PORT"),
                        help=(f"Port number to run Ziya frontend on "
                              f"(default: $ZIYA_PORT or {DEFAULT_PORT}, e.g., --port 8080)"))
    parser.add_argument("--max-depth", type=int, default=15,
                        help="Maximum depth for folder structure traversal (e.g., --max-depth 20)")
    parser.add_argument("--version", action="store_true",
                        help="Prints the version of Ziya")
    parser.add_argument("--check-auth", action="store_true",
                        help="Check authentication setup without starting the server")
    parser.add_argument("--info", action="store_true",
                        help="Display system information and configuration for debugging")
    parser.add_argument("--list-models", action="store_true",
                        help="List all supported endpoints and their available models")
    parser.add_argument("--ast", action="store_true",
                        help="Enable AST-based code understanding capabilities (disabled by default)")
    parser.add_argument("--ast-resolution", choices=['disabled', 'minimal', 'medium', 'detailed', 'comprehensive'], 
                       default='medium', help="AST context resolution level (default: medium)")
    parser.add_argument("--mcp", action="store_true", default=True,
                       help="Enable MCP (Model Context Protocol) server integration (enabled by default)")
    parser.add_argument("--no-mcp", action="store_false", dest="mcp",
                       help="Disable MCP (Model Context Protocol) server integration")
    parser.add_argument("--host", type=str, default="127.0.0.1",
                        help="Interface to bind the server on (default: 127.0.0.1 — loopback only). "
                             "Use 0.0.0.0 to bind all interfaces; this exposes the no-auth server to the "
                             "network and should be combined with an authenticated SSH tunnel or other access control.")
    parser.add_argument("--ephemeral", action="store_true",
                       help="Don't persist conversations or data to database beyond current session")
    # Same behaviour as parse_args(), except a leftover bare word (a mistyped
    # subcommand) gets a one-line hint instead of the full server usage block.
    args, unknown = parser.parse_known_args()
    if unknown:
        msg = unknown_command_message(unknown)
        if msg:
            print(f"ziya: {msg}", file=sys.stderr)
            sys.exit(2)
        parser.error(f"unrecognized arguments: {' '.join(unknown)}")
    return args

def setup_environment(args):
    """Server entry-point environment setup.

    Delegates common settings to the shared setup_environment() in
    app.config.environment, then applies server-only extras.
    """
    _shared_setup_environment(args)

    # -- Server-only settings -----------------------------------------------
    os.environ["ZIYA_MAX_DEPTH"] = str(args.max_depth)

    if args.ast:
        os.environ["ZIYA_ENABLE_AST"] = "true"
        os.environ["ZIYA_AST_RESOLUTION"] = args.ast_resolution
        logger.info(f"AST-based code understanding enabled (resolution: {args.ast_resolution})")

    # Memory flag is handled by shared setup_environment() via ZIYA_ENABLE_MEMORY.
    # Log a reminder in server mode so it's visible in the startup banner.
    if getattr(args, 'memory', False):
        logger.info("🧠 Persistent memory system enabled via --memory flag")

    if args.ephemeral:
        os.environ["ZIYA_EPHEMERAL_MODE"] = "true"
        logger.info("Ephemeral mode enabled - conversations will not be persisted")

    if args.mcp:
        os.environ["ZIYA_ENABLE_MCP"] = "true"
        logger.info("MCP (Model Context Protocol) integration enabled")
    
def check_version_and_upgrade():
    # Skip auto-update if disabled (e.g., for internal edition)
    if os.environ.get('ZIYA_DISABLE_AUTO_UPDATE') == '1':
        logger.debug("Auto-update disabled via ZIYA_DISABLE_AUTO_UPDATE")
        return
    
    current_version = get_current_version()
    # Set by _restart_into_new_version: this process IS the restart after an
    # upgrade.  Popped so shells and tools it spawns don't inherit it.
    if os.environ.pop(_REEXEC_ENV, None):
        install_lock.hold_shared()
        logger.info(f"Ziya version {current_version} (restarted after upgrade).")
        return
    latest_version = get_latest_version()

    if latest_version and current_version != latest_version:
        if update_package(current_version, latest_version):
            _restart_into_new_version(latest_version)
    else:
        logger.info(f"Ziya version {current_version} is up to date.")

    # Hold the installation for this process's lifetime so another ziya
    # cannot upgrade it in place underneath us (app/utils/install_lock.py).
    if install_lock.hold_shared() == "waited":
        # Another ziya upgraded this installation while we were starting;
        # the modules we already imported are from the old version.
        _restart_into_new_version(None)


_REEXEC_ENV = "ZIYA_UPGRADE_REEXEC"


def _restart_into_new_version(version: Optional[str]) -> None:
    """Re-exec this process with the same command line, so it runs the
    upgraded files instead of old in-memory code against new ones.  Called
    before the server starts, so nothing is interrupted."""
    os.environ[_REEXEC_ENV] = version or "1"
    argv = install_lock.reexec_argv()
    logger.info(f"Restarting into ziya {version or 'the upgraded version'}")
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    try:
        os.execv(sys.executable, argv)
    except OSError as e:
        os.environ.pop(_REEXEC_ENV, None)
        logger.warning(f"Upgraded ziya; restart it to use the new version ({e})")

def is_package_installed_with_pip(package_name: str) -> bool:
    try:
        subprocess.check_call([sys.executable, '-m', 'pip', 'show', package_name], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL)
        return True
    except subprocess.CalledProcessError:
        return False

def is_package_installed_with_pipx(package_name: str) -> bool:
    try:
        subprocess.check_call(['pipx', 'list'], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        result = subprocess.run(['pipx', 'list'], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return package_name in result.stdout.decode()
    except subprocess.CalledProcessError:
        return False

def _upgrade_command() -> str:
    """The command that upgrades this installation of ziya."""
    if os.path.exists(os.path.join(sys.prefix, "uv-receipt.toml")):
        return "uv tool upgrade ziya"
    if os.path.exists(os.path.join(sys.prefix, "pipx_metadata.json")):
        return "pipx upgrade ziya"
    return f'"{sys.executable}" -m pip install --upgrade ziya'


def update_package(current_version: str, latest_version: Optional[str]) -> bool:
    """Upgrade in place.  True only when the installation was replaced."""
    if sys.platform == "win32":
        # Windows will not let pip replace ziya.exe while it runs.  pip fails
        # with WinError 32 only after renaming the installed package out of
        # the way, and does not put it back, so ziya is left uninstalled.
        logger.warning(f"Ziya {latest_version} is available (you have {current_version}). "
                       f"To upgrade, close ziya and run: {_upgrade_command()}")
        return False
    # Upgrading replaces files under every ziya running from this
    # installation; their next lazy import then fails mid-response.
    if not install_lock.acquire_for_upgrade():
        logger.warning(f"Ziya {latest_version} is available (you have {current_version}). "
                       f"Not upgrading now: another ziya is running from this installation "
                       f"and upgrading would replace its files while it runs. Stop all "
                       f"ziya processes, then run: {_upgrade_command()}")
        return False
    try:
        logger.info(f"Updating ziya from {current_version} to {latest_version}")

        # Use public PyPI if pip is pointed at a corporate mirror
        pip_index = os.environ.get('PIP_INDEX_URL', '')
        extra_args = []
        if not pip_index or 'pypi.org' not in pip_index:
            extra_args = ['--index-url', 'https://pypi.org/simple/']

        if is_package_installed_with_pip('ziya'):
            subprocess.check_call([sys.executable, '-m', 'pip', 'install', '--upgrade'] + extra_args + ['ziya'],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif is_package_installed_with_pipx('ziya'):
            subprocess.check_call(['pipx', 'upgrade', 'ziya'],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            logger.info("ziya is not installed with pip or pipx.")
            return False

        logger.info(f"Updated ziya to {latest_version}.")
        return True
    except Exception as e:
        logger.info(f"Unexpected error upgrading ziya: {e}")
        return False

def print_version():
    """Print version information quickly."""
    current_version = get_current_version()
    
    # Fast edition detection - use edition set by wrapper or default to community
    edition = os.environ.get('ZIYA_EDITION', 'Community Edition')
    
    print(f"Ziya version {current_version} - {edition}")

def print_info(args):
    """Display system information and configuration for debugging."""
    import platform
    import boto3
    from dotenv import load_dotenv, find_dotenv
    
    # Load .env file like models.py does
    dotenv_path = find_dotenv()
    if dotenv_path:
        load_dotenv(dotenv_path, override=True)
    
    print("\n" + "=" * 60)
    print("Ziya System Information")
    print("=" * 60 + "\n")
    
    # Edition from plugins
    from app.plugins import _auth_providers, _config_providers, _registry_providers, get_active_auth_provider, _initialized
    edition = "Community Edition"
    try:
        for provider in _config_providers:
            if hasattr(provider, 'get_defaults'):
                config = provider.get_defaults()
                if 'branding' in config and 'edition' in config['branding']:
                    edition = config['branding']['edition']
                    break
    except Exception:
        pass
    
    # Version info
    current_version = get_current_version()
    print(f"Edition: {edition}")
    print(f"Ziya Version: {current_version}")
    print(f"Python Version: {sys.version.split()[0]}")
    print(f"Python Executable: {sys.executable}")
    print(f"Platform: {platform.platform()}")
    print()
    
    # Plugin information (only if initialized)
    if _initialized:
        print("Plugins:")
        print(f"  Auth Providers: {len(_auth_providers)}")
        for p in _auth_providers:
            provider_id = getattr(p, 'provider_id', 'unknown')
            is_active = p == get_active_auth_provider()
            print(f"    - {provider_id}{' (active)' if is_active else ''}")
        print(f"  Config Providers: {len(_config_providers)}")
        for p in _config_providers:
            print(f"    - {getattr(p, 'provider_id', 'unknown')}")
        print(f"  Registry Providers: {len(_registry_providers)}")
        for p in _registry_providers:
            print(f"    - {getattr(p, 'identifier', 'unknown')}")
        
        # Check for any enterprise formatter files
        import glob
        static_dir = os.path.join(os.path.dirname(__file__), 'templates', 'static', 'js')
        formatter_files = glob.glob(os.path.join(static_dir, '*[Ff]ormatter*.js')) if os.path.exists(static_dir) else []
        if formatter_files:
            print(f"  Enterprise Output Formatters: {len(formatter_files)}")
        print()
    
    # Endpoint and model configuration
    from app.config.models_config import DEFAULT_MODELS
    print(f"Endpoint: {args.endpoint}")
    print(f"Model: {args.model or DEFAULT_MODELS.get(args.endpoint, 'N/A')}")
    if args.model_id:
        print(f"Model ID Override: {args.model_id}")
    print()
    
    # AWS configuration (if using Bedrock)
    if args.endpoint == "bedrock":
        print("AWS Configuration:")
        print(f"  Profile: {args.profile or os.environ.get('AWS_PROFILE', 'default')}")
        print(f"  Region: {args.region or os.environ.get('AWS_REGION', 'us-west-2')}")
        
        try:
            session = boto3.Session(profile_name=args.profile, region_name=args.region)
            credentials = session.get_credentials()
            if credentials:
                try:
                    sts = session.client('sts', region_name=args.region)
                    identity = sts.get_caller_identity()
                    print(f"  Account ID: {identity['Account']}")
                    print(f"  Access Key: {credentials.access_key[:8]}...")
                    print(f"  Status: Valid")
                except Exception as sts_error:
                    error_msg = str(sts_error)
                    if 'ExpiredToken' in error_msg:
                        print(f"  Access Key: {credentials.access_key[:8]}...")
                        # get_active_auth_provider already imported at line 187
                        auth_provider = get_active_auth_provider()
                        if auth_provider:
                            print(f"  Status: Expired")
                            print(f"  {auth_provider.get_credential_help_message()}")
                        else:
                            print(f"  Status: Expired (please refresh your credentials)")
                    elif 'InvalidClientTokenId' in error_msg:
                        print(f"  Status: Invalid credentials")
                    else:
                        print(f"  Status: Error - {error_msg[:80]}")
            else:
                print("  Status: No credentials found")
        except Exception as e:
            print(f"  Status: Error - {str(e)[:80]}")
        print()
    
    # Google configuration (if using Google)
    elif args.endpoint == "google":
        print("Google Configuration:")
        api_key = os.environ.get('GOOGLE_API_KEY')
        print(f"  API Key: {'Set' if api_key else 'Not set'}")
        if api_key:
            print(f"  API Key (masked): {api_key[:8]}...")
        print()
    
    # Feature flags
    print("Features:")
    print(f"  AST: {'Enabled' if args.ast else 'Disabled'}")
    if args.ast:
        print(f"  AST Resolution: {args.ast_resolution}")
    print(f"  MCP: {'Enabled' if args.mcp else 'Disabled'}")

    print()

    # Deployment-specific diagnostics (enterprise registries, CLIs, ...)
    from app.plugins import get_info_sections
    for section in get_info_sections(args):
        print(f"{section.title}:")
        for label, value in section.rows:
            print(f"  {label}: {value}")
        print()
    
    # ZIYA_* environment variables
    ziya_vars = {k: v for k, v in os.environ.items() if k.startswith('ZIYA_')}
    if ziya_vars:
        print("ZIYA Environment Variables:")
        for key, value in sorted(ziya_vars.items()):
            # Mask sensitive values
            if 'KEY' in key or 'SECRET' in key or 'TOKEN' in key:
                print(f"  {key}: {value[:8]}..." if len(value) > 8 else f"  {key}: ***")
            else:
                print(f"  {key}: {value}")
        print()
    
    print("=" * 60 + "\n")

def print_models():
    """Pretty-print all supported endpoints and their available models."""
    print("\nSupported Endpoints and Models:")
    print("==============================\n")
    
    for endpoint, models in config.MODEL_CONFIGS.items():
        print(f"Endpoint: {endpoint}")
        print("-" * (len(endpoint) + 10))
        
        # Get default model for this endpoint if available
        default_model = config.DEFAULT_MODELS.get(endpoint, "")
        
        # Print each model with its details
        for model_name, model_config in models.items():
            default_marker = " (default)" if model_name == default_model else ""
            print(f"  • {model_name}{default_marker}")
            
            # Print model ID if available
            if "model_id" in model_config:
                print(f"    - Model ID: {model_config['model_id']}")
            
            # Print token limits if available
            if "token_limit" in model_config:
                print(f"    - Token limit: {model_config['token_limit']:,}")
            elif endpoint in config.ENDPOINT_DEFAULTS and "token_limit" in config.ENDPOINT_DEFAULTS[endpoint]:
                print(f"    - Token limit: {config.ENDPOINT_DEFAULTS[endpoint]['token_limit']:,}")
            
            # Print max output tokens if available
            if "max_output_tokens" in model_config:
                print(f"    - Max output tokens: {model_config['max_output_tokens']:,}")
            elif endpoint in config.ENDPOINT_DEFAULTS and "max_output_tokens" in config.ENDPOINT_DEFAULTS[endpoint]:
                print(f"    - Max output tokens: {config.ENDPOINT_DEFAULTS[endpoint]['max_output_tokens']:,}")
            
            # Add a blank line between models for readability
            print()
        
        # Add a blank line between endpoints
        print()

def start_server(args):
    # Dynamically import these only when needed
    from app.utils.langchain_validation_util import validate_langchain_vars
    
    validate_langchain_vars()
    
    # Store the original working directory before any imports that might change it
    original_cwd = os.getcwd()
    logger.info(f"Preserving original working directory: {original_cwd}")
    try:
        # Pre-initialize the model to catch any credential issues before starting the server
        logger.info("Performing initial authentication check...")
        try:
            # Import KnownCredentialException at the top level to avoid UnboundLocalError
            from app.utils.custom_exceptions import KnownCredentialException
            
            # Only check AWS credentials if using Bedrock endpoint
            if args.endpoint == "bedrock":
                # Check AWS credentials first - specify this is server startup
                from app.utils.aws_utils import check_aws_credentials
                
                # Pass the profile from command line args if provided
                valid, message = check_aws_credentials(is_server_startup=True, profile_name=args.profile)
                
                if not valid:
                    # Print clear error message and exit immediately
                    print("\n" + "=" * 80)
                    if "NETWORK ERROR" in message:
                        print(f"⚠️  NETWORK ERROR")
                    else:
                        print(f"⚠️  AUTHENTICATION ERROR")
                    print("=" * 80)
                    print(f"\n{message}\n")
                    if "NETWORK ERROR" not in message:
                        print("Please fix your AWS credentials and try again.")
                    print("=" * 80 + "\n")
                    logger.error(f"AWS credentials check failed: {message}")
                    sys.exit(1)
            
            # Apply any model-required account-level Bedrock settings.
            if args.endpoint == "bedrock":
                from app.config.models_config import MODEL_CONFIGS
                _model_name = ziya_env("ZIYA_MODEL") or ""
                _model_cfg = MODEL_CONFIGS.get("bedrock", {}).get(_model_name, {})
                # The retention mode is an account/region-wide setting, so match it
                # to ONLY what the selected model requires. Resolve the region the
                # same way the runtime invoke path does (get_current_region also
                # consults the boto3 session), so the mode is set in the region we
                # will actually call — not a hardcoded default.
                from app.utils.aws_utils import (
                    ensure_bedrock_data_retention_mode,
                    get_current_region,
                )
                from app.config.models_config import get_required_retention_mode
                _region = get_current_region()
                # Mantle-routed models (fable5, mythos5, gpt-5.6) are gated on the
                # MANTLE switch, applied in its own branch below. Skip them here:
                # without this check, selecting a mantle model ALSO raised the
                # classic account switch — contradicting the fable5 config comment
                # ("no longer touches the classic switch other users' sessions rely
                # on") and over-granting, since the legacy boolean resolves to
                # provider_data_share where a bedrock-runtime Covered Model such as
                # fable5.1 needs only aws_review. Mirrors the same gate in
                # ModelManager._initialize_bedrock_model.
                if _model_cfg.get("endpoint_override") == "bedrock-mantle":
                    _required_mode = None
                else:
                    _required_mode = get_required_retention_mode(_model_cfg)
                if _required_mode:
                    # Model is gated on the CLASSIC account switch (e.g. Fable
                    # 5.1 via bedrock-runtime). Ordering-aware: an account
                    # already at or above _required_mode is left untouched, so
                    # an account on the legacy provider_data_share is not
                    # downgraded to satisfy an aws_review requirement.
                    _ok, _err = ensure_bedrock_data_retention_mode(
                        required_mode=_required_mode,
                        region=_region,
                        profile_name=getattr(args, "profile", None),
                    )
                    if not _ok:
                        print("\n" + "=" * 80)
                        print("⚠️  DATA RETENTION SETUP FAILED")
                        print("=" * 80)
                        print(f"\n{_err}\n")
                        print(
                            f"Model '{_model_name}' requires the Bedrock account data\n"
                            f"retention mode '{_required_mode}'. Under aws_review, AWS\n"
                            "retains prompts/completions for up to 30 days for human review\n"
                            "WITHIN the AWS boundary; they are not shared with the model\n"
                            "provider. Check that your IAM policy allows\n"
                            "bedrock:PutAccountDataRetention, then re-run Ziya."
                        )
                        print("=" * 80 + "\n")
                        sys.exit(1)
                elif os.environ.get("ZIYA_RESET_BEDROCK_RETENTION") == "1":
                    # Opt-in teardown. This once ran unconditionally, to stop a
                    # prior Fable 5 session leaving other models under
                    # provider_data_share — but AWS documents that a permissive
                    # account mode does NOT retain content for a model whose own
                    # allowed_modes include 'none'; each model's declaration
                    # governs. The reset therefore protected nothing, while
                    # actively breaking this shared account-wide switch: starting
                    # Ziya on any non-Covered model would strand an in-flight
                    # Fable 5.1 session with a retention 400. Downgrades are now
                    # explicit and opt-in.
                    _ok, _err = ensure_bedrock_data_retention_mode(
                        required_mode="inherit",
                        region=_region,
                        profile_name=getattr(args, "profile", None),
                        allow_downgrade=True,
                    )
                    if not _ok:
                        logger.warning(
                            f"Could not reset Bedrock data retention to 'inherit' "
                            f"in {_region}: {_err}"
                        )

                # Apply mantle data retention for models that need it.
                if _model_cfg.get("endpoint_override") == "bedrock-mantle":
                    from app.utils.aws_utils import ensure_mantle_data_retention_mode
                    from app.providers.bedrock_mantle import resolve_mantle_region
                    # Target the region mantle will actually invoke in — the
                    # session region may not host this model at all.
                    _mantle_region = resolve_mantle_region(_model_cfg, _region)
                    if _model_cfg.get("requires_provider_data_share"):
                        _ok, _err = ensure_mantle_data_retention_mode(
                            required_mode="provider_data_share",
                            region=_mantle_region,
                            profile_name=getattr(args, "profile", None),
                        )
                        if not _ok:
                            print("\n" + "=" * 80)
                            print("⚠️  MANTLE DATA RETENTION SETUP FAILED")
                            print("=" * 80)
                            print(f"\n{_err}\n")
                            print(
                                f"Model '{_model_name}' requires data retention mode\n"
                                "'provider_data_share' on the Bedrock Mantle endpoint.\n"
                                "Ensure your IAM policy allows the required Bedrock\n"
                                "permissions, then re-run Ziya."
                            )
                            print("=" * 80 + "\n")
                            sys.exit(1)
                    else:
                        # Mantle model that does not explicitly require data sharing.
                        # We deliberately keep the account/region-wide mantle switch on
                        # 'provider_data_share' rather than resetting to 'inherit': the
                        # switch is shared by every mantle model, and downgrading it here
                        # would break a subsequent switch to fable5 (which mandates
                        # provider_data_share) with a 'data retention mode not available'
                        # 400. Best-effort — warn, never block, since this model states
                        # no hard requirement of its own.
                        _ok, _err = ensure_mantle_data_retention_mode(
                            required_mode="provider_data_share",
                            region=_mantle_region,
                            profile_name=getattr(args, "profile", None),
                        )
                        if not _ok:
                            logger.warning(
                                f"Could not set Mantle data retention to 'provider_data_share' "
                                f"in {_region}: {_err}"
                            )

            # Set an environment variable to indicate we've already checked auth
            # This will be used by ModelManager to avoid duplicate initialization
            os.environ["ZIYA_AUTH_CHECKED"] = "true"
            os.environ["ZIYA_PARENT_AUTH_COMPLETE"] = "true"
            
            logger.info("=== STARTUP PHASE 1: Authentication Complete ===")
            # Skip model initialization completely - we'll initialize on demand
            # This avoids the double initialization issue
            os.environ["ZIYA_SKIP_INIT"] = "true"
            
            logger.info("=== STARTUP PHASE 2: Server Initialization ===")
            # Import here to avoid circular imports
            import uvicorn
            from app.server import app
            from app.services.folder_service import invalidate_folder_cache
            
            # Restore the original working directory before starting the server
            os.chdir(original_cwd)
            
            # Initialize file watcher with cache invalidation (fast - just sets up observer)
            from app.utils.file_watcher import initialize_file_watcher
            from app.utils.file_state_manager import FileStateManager
            file_state_manager = FileStateManager()
            initialize_file_watcher(file_state_manager, os.getcwd(), invalidate_folder_cache)
            logger.info("File watcher initialized")
            
            # NOTE: Folder cache warming now happens in background via server lifespan
            # The server will start immediately and scanning happens asynchronously
            
            logger.info("=" * 80)
            logger.info("🚀 Starting Ziya server...")
            logger.info("=" * 80)
            
            logger.info("=== STARTUP PHASE 3: Starting Server ===")
            # Publish the actually-bound port so in-process consumers that
            # build self-referential URLs (diagram renderer, export routes,
            # model routes) resolve ZIYA_PORT to this instance instead of
            # falling back to the 6969 default.
            os.environ["ZIYA_PORT"] = str(args.port)
            # Use uvicorn directly instead of langchain_cli.serve()
            # Set the terminal window/tab title to "Ziya:<port>"
            print(f"\033]0;Ziya:{args.port}\007", end="", flush=True)
            # Set OS process title so `ps` / Activity Monitor show "Ziya : <port>"
            # instead of a generic "python".  Optional — setproctitle is not a
            # hard dependency.
            try:
                from setproctitle import setproctitle
                setproctitle(f"Ziya : {args.port}")
                logger.debug(f"Set process title to: Ziya : {args.port}")
            except ImportError:
                logger.debug("setproctitle not available — using default process name")
            bind_host = getattr(args, "host", "127.0.0.1")
            if bind_host != "127.0.0.1":
                logger.warning(
                    f"Binding server on {bind_host}:{args.port} — Ziya has no built-in auth layer. "
                    f"Ensure network access is restricted (firewall, VPN, or SSH tunnel)."
                )
                # The Host guard (app/utils/host_guard.py) answers to loopback
                # names only.  Add the bound address; a wildcard bind turns the
                # check off, since the names clients on the network use are
                # not known.  A value the user set is kept.
                if not os.environ.get("ZIYA_ALLOWED_HOSTS"):
                    os.environ["ZIYA_ALLOWED_HOSTS"] = (
                        "*" if bind_host in ("0.0.0.0", "::", "") else bind_host)
            # On a remote/headless host 127.0.0.1 is not where the user's
            # browser is. Say so, with the tunnel command, before uvicorn's own
            # "running on http://127.0.0.1" line invites the wrong click.
            from app.utils.remote_access import maybe_print_notice
            maybe_print_notice(args.port)
            # ssh -L binds ::1 and only warns when its 127.0.0.1 bind fails;
            # the result is localhost:PORT served by two backends at once.
            # Detect it from this side, where it is visible.
            from app.utils.bind_check import half_bound_loopback_warning
            _dual = half_bound_loopback_warning(bind_host, args.port)
            if _dual:
                logger.warning(_dual)
                print(f"\n⚠️  {_dual}\n", flush=True)
            # uvicorn binds only after the lifespan has run, so a taken port
            # used to start MCP servers, sign in to Midway and spawn the drag
            # helper before failing.  Refuse before any of that.
            from app.utils.bind_check import port_taken_message
            _taken = port_taken_message(bind_host, args.port)
            if _taken:
                logger.error(_taken)
                print(f"\n❌ {_taken}\n", flush=True)
                sys.exit(3)  # startup failed, as when uvicorn's bind fails
            # A uvicorn.Server driven directly, so the update chip
            # (app/utils/update_watch.py) can stop it gracefully and then
            # replace this process with the newer version.  That exec has
            # to happen here, once the server has returned: on the main
            # thread, after lifespan shutdown, with the listening socket closed.
            from app.utils import update_watch
            # uvicorn's own loggers (access log on stdout, `uvicorn` on
            # stderr) do not propagate to ours; without this they keep plain
            # StreamHandlers that write on the event loop.
            server = uvicorn.Server(uvicorn.Config(app, host=bind_host, port=args.port,
                                                   log_config=uvicorn_log_config()))
            update_watch.set_server(server)

            def _restart_unless_interrupted() -> None:
                # Ctrl-C never restarts on the way out (see below).
                if not getattr(server, "_captured_signals", None):
                    update_watch.exec_if_pending()

            def _halt_running_turns() -> None:
                # uvicorn has stopped serving and the turns still running
                # are about to be cancelled.  Record them as ended by the
                # stop and hand the server-started ones to the spawn
                # supervisor, which resumes them after the restart.  A second
                # Ctrl-C skips the lifespan shutdown, so this is the one
                # place every stop passes.
                # First, and non-blocking: a background build of the next
                # version (UpdateProvider.prepare) runs in its own session,
                # out of Ctrl-C's reach; left running, the next launcher
                # deleted its venv under it (2026-12-21).
                update_watch.stop_preparing()
                from app.agents import chat_turn_relay
                chat_turn_relay.halt_for_shutdown()

            def _before_forced_exit() -> None:
                # The exit deadline passed with a turn still blocked: save
                # what the unfinished turns have produced, which their own
                # closing saves will now never write.
                from app.agents import chat_turn_relay
                from app.utils import server_turn
                for flush in (chat_turn_relay.flush_unfinished_sync,
                              server_turn.flush_writers_sync):
                    try:
                        flush()
                    except Exception:  # noqa: BLE001 -- the exit goes on
                        pass
                _restart_unless_interrupted()

            # Once uvicorn has finished nothing may hold the process: a pool
            # worker inside a blocking read (a model stream) would keep it
            # until the read timed out.  See app/utils/exit_deadline.py.
            from app.utils import exit_deadline
            exit_deadline.arm_after_serve(
                server, lambda: 0 if server.started else 3,
                on_return=_halt_running_turns,
                before_exit=_before_forced_exit)
            try:
                server.run()
            except KeyboardInterrupt:
                # Ctrl-C: uvicorn shuts down gracefully, then re-raises the
                # signal.  Exit quietly, and never restart on the way out.
                return
            if not server.started:
                sys.exit(3)  # startup failed (uvicorn's STARTUP_FAILURE code)
            update_watch.exec_if_pending()
            
        except ValueError as e:
            # Use a class variable to track if we've already displayed an error
            if not hasattr(start_server, "_error_displayed"):
                print("\n" + "=" * 80)
                print(f"⚠️ ERROR: {str(e)}")
                print("=" * 80 + "\n")
                start_server._error_displayed = True
            
            logger.error("Server startup aborted due to configuration error.")
            sys.exit(1)
    except ValueError as e:
        # Inner handler already caught and displayed ValueError — this is a
        # redundant outer handler that can only fire if start_server itself
        # raises ValueError before entering the inner try.  Just log and exit.
        logger.error("Server startup aborted due to configuration error.")
        sys.exit(1)

def check_auth(args):
    """Check authentication setup without starting the server."""
    # Set up environment variables first
    setup_environment(args)
    
    try:
        # Only check AWS credentials if using Bedrock endpoint
        if args.endpoint == "bedrock":
            # Import the check_aws_credentials function
            from app.utils.aws_utils import check_aws_credentials
            
            # Check credentials and get status and message
            valid, message = check_aws_credentials()
            
            if valid:
                print("\n✅ AWS credentials are valid.")
                return True
            else:
                print(f"\n{message}")
                return False
        elif args.endpoint == "google":
            # Check Google API key
            google_api_key = os.environ.get("GOOGLE_API_KEY")
            if google_api_key:
                print("\n✅ Google API key is configured.")
                return True
            else:
                print("\n⚠️ ERROR: GOOGLE_API_KEY environment variable is not set.")
                print(env_hint("Please set your Google API key: export GOOGLE_API_KEY=<your-key>"))
                return False
        else:
            print(f"\n⚠️ ERROR: Unknown endpoint '{args.endpoint}'")
            return False
    except ImportError:
        print("\n⚠️ ERROR: Could not import required utilities to check authentication.")
        return False
    except Exception as e:
        print(f"\n⚠️ ERROR: Authentication check failed: {str(e)}")
        return False

def main():
    configure_stdio()

    # Check if running as CLI subcommand (ziya chat, ziya ask, etc.)
    # Check if any argument is a CLI command (handles both "ziya chat" and "ziya --profile x chat")
    # A command written as an option ("ziya --shadow --help") counts too.
    if any(arg in TOP_LEVEL_COMMANDS for arg in command_flag_to_word(sys.argv[1:])):
        # Hand off to CLI module
        # CRITICAL: Set chat mode BEFORE importing CLI module
        # This ensures all loggers created during import respect chat mode
        os.environ["ZIYA_MODE"] = "chat"
        os.environ.setdefault("ZIYA_LOG_LEVEL", "WARNING")
        
        # DON'T initialize plugins here - let CLI module do it after parsing args
        # This ensures --profile and other flags are set in environment first
        
        try:
            from app.cli import main as cli_main
            cli_main()
        except ImportError as e:
            print(f"Error loading CLI module: {e}", file=sys.stderr)
            sys.exit(1)
        return
    
    # Legacy --cli flag support
    if "--cli" in sys.argv:
        from app.cli import main as cli_main
        cli_main()
        return
    
    # Check for version flag FIRST to avoid any initialization
    if "--version" in sys.argv:
        print_version()
        return
    
    # Check for list-models flag to avoid unnecessary imports
    if "--list-models" in sys.argv:
        print_models()
        return
        
    # Check for fbuild command to avoid unnecessary imports
    command_name = sys.argv[0].split('/')[-1] if '/' in sys.argv[0] else sys.argv[0]
    if command_name == 'fbuild':
        return
    
    args = parse_arguments()

    # Handle version flag - just print version and exit immediately
    if args.version:
        print_version()
        return
    
    # Handle list-models flag - print models and exit immediately
    if args.list_models:
        print_models()
        return
    
    # Set up environment variables BEFORE plugin initialization
    # This ensures ZIYA_MODEL is set before ModelManager is initialized
    setup_environment(args)

    # Validate model configurations early — surfaces typos and broken refs
    from app.config.models_config import validate_model_configs
    issues = validate_model_configs()
    if issues:
        logger.warning(f"Model config validation: {len(issues)} issue(s) found (run with --debug for details)")
        # The warning above points at --debug; these are what it refers to.
        # Without them the pointer led nowhere.
        for issue in issues:
            logger.debug(f"  model config: {issue}")
    
    # Initialize plugin system AFTER environment is set up
    # This allows plugins to read the correct model from environment
    from app.plugins import initialize as initialize_plugins
    initialize_plugins()
    # Enforce enterprise endpoint policy (after plugins are loaded)
    if not ziya_env("ZIYA_ALLOW_ALL_ENDPOINTS"):
        from app.plugins import get_allowed_endpoints
        allowed = get_allowed_endpoints()
        endpoint = ziya_env("ZIYA_ENDPOINT")
        if allowed is not None and endpoint not in allowed:
            print(f"\n❌ Endpoint '{endpoint}' is restricted by your enterprise policy.")
            print(f"   Allowed endpoints: {', '.join(allowed)}\n")
            sys.exit(1)

    # The OpenAI-compatible endpoints import the openai SDK lazily at model
    # init, where an ImportError used to be swallowed into a "provider failed
    # to initialize" error on the first chat. Check it here, where a clear
    # exit is possible.
    from app.utils.local_models import openai_sdk_missing_message, is_local_endpoint
    if (ziya_env("ZIYA_ENDPOINT") in ("openai", "zai", "meta")
            or is_local_endpoint(ziya_env("ZIYA_ENDPOINT"))):
        _sdk_err = openai_sdk_missing_message(ziya_env("ZIYA_ENDPOINT"))
        if _sdk_err:
            print(f"\n❌ {_sdk_err}\n")
            sys.exit(1)

    # Snapshot which endpoints have credentials, once. /api/endpoints serves
    # this to the model config modal so an endpoint the user cannot actually
    # reach is shown as unavailable instead of failing at /api/set-model.
    # Probing here keeps the per-open cost of the modal at zero.
    try:
        from app.utils.provider_detection import refresh_availability
        _avail = refresh_availability()
        logger.info(
            "Endpoint credentials detected: "
            + ", ".join(sorted(ep for ep, ok in _avail.items() if ok)) or "none"
        )
    except (ImportError, OSError, RuntimeError) as _e:
        logger.debug(f"Credential availability probe skipped: {_e}")
    
    # Publish the enterprise approval-TTL bound for the out-of-process signer.
    # ziya-approve runs as root under sudo and cannot load plugins, so it cannot
    # query get_max_approval_ttl() itself. This drop is UX only — the approval
    # gate (app.utils.scope_approvals) enforces the bound server-side and
    # fail-closed regardless of what the signer stamps.
    try:
        from app.utils.scope_approvals import write_approval_policy_breadcrumb
        write_approval_policy_breadcrumb()
    except Exception as e:
        # Elevated from debug: a failure here silently causes every
        # task-scope approval signed afterward to be minted unbounded,
        # which the enterprise TTL policy then fail-closed rejects —
        # an admin needs to see this, not just find it in a debug trace.
        logger.warning(f"Could not publish approval-TTL breadcrumb — "
                       f"approvals signed via ziya-approve until this is "
                       f"resolved may be minted unbounded and rejected "
                       f"by an enterprise TTL policy: {e}", exc_info=True)

    # Handle info flag - print system info and exit immediately
    if args.info:
        print_info(args)
        return
    
    # Handle check_auth command
    if args.check_auth:
        success = check_auth(args)
        sys.exit(0 if success else 1)
        return

    # Warn about the obsolete PyPI 'asyncio' backport (pulled in by some
    # third-party packages).  Warning only; never blocks startup.
    try:
        from app.utils.asyncio_backport_check import warn_if_asyncio_backport
        warn_if_asyncio_backport()
    except Exception:
        pass

    try:
        # Check for updates and upgrade if available
        check_version_and_upgrade()
    except Exception as e:
        logger.error(f"Error checking version: {e}")
        logger.warning("Continuing with current version...")
    
    start_server(args)

if __name__ == "__main__":
    main()
