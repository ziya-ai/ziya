"""
Plugin interfaces for Ziya.

These define the contracts that plugin providers must implement.
"""

from abc import ABC, abstractmethod
from typing import Tuple, Optional, Any, Dict, List, Set
from dataclasses import dataclass, field
from datetime import timedelta

class AuthProvider(ABC):
    """
    Authentication provider interface.
    
    Plugins implement this to provide environment-specific authentication
    (e.g., Midway for Amazon, SSO for other enterprises).
    """
    
    provider_id: str = "default"
    priority: int = 0  # Higher priority providers are checked first
    
    def detect_environment(self) -> bool:
        """
        Return True if this provider should handle authentication.
        Called in priority order during startup.
        """
        return False
    
    @abstractmethod
    def check_credentials(
        self, 
        profile_name: Optional[str] = None,
        region: Optional[str] = None
    ) -> Tuple[bool, str]:
        """
        Check if credentials are valid.
        
        Returns:
            (is_valid, message) - message explains status
        """
        pass
    
    @abstractmethod
    def get_credential_help_message(self, error_context: Optional[str] = None) -> str:
        """Return help text for credential issues."""
        pass

    def get_authorization_help_message(self, denial: Dict[str, Any]) -> Optional[str]:
        """Help text when the identity was accepted but refused a role.

        ``denial`` is app.utils.infra_errors.authorization_denial()'s
        record (principal, role_arn, role, account, request_id, notes).
        Return None (the default) for the generic text.  The text must
        not tell the user to sign in again: that cannot fix a grant.
        """
        return None

    def get_first_run_setup_help(self) -> Optional[str]:
        """AWS setup guidance for a FIRST RUN with no credentials at all.

        Distinct from get_credential_help_message(), which assumes credentials
        exist but are expired or invalid ("run mwinit"). On a brand-new machine
        there is nothing to refresh, so that text is actively misleading: the
        user has to create a profile before anything can be refreshed.

        Return None (the default) to use the generic "aws configure" text.
        A returned string REPLACES the AWS Bedrock body of
        app.utils.provider_detection.build_setup_help(); it is indented for
        display there, so return unindented lines.
        """
        return None
    
    def is_auth_error(self, error_str: str) -> bool:
        """Detect if error string indicates authentication failure."""
        from app.utils.infra_errors import authorization_denial
        if authorization_denial(error_str):
            return False
        lowered = error_str.lower()
        # Network/DNS failures during credential *retrieval* are wrapped by
        # botocore in a CredentialRetrievalError whose message contains the
        # word "credentials" but describes a transient outage, not an expired
        # credential.  The exclusion list lives in app.utils.infra_errors and
        # is ALSO applied by the core call sites (is_auth_failure), because a
        # provider subclass that overrides this method without it (the
        # enterprise auth plugin did) otherwise turns every network
        # blip into a "run mwinit" banner.
        from app.utils.infra_errors import is_network_failure_text
        if is_network_failure_text(lowered):
            return False
        indicators = ['credential', 'authentication', 'unauthorized', 'expired', 'token']
        return any(ind in lowered for ind in indicators)


class ConfigProvider(ABC):
    """
    Configuration provider interface.
    
    Plugins implement this to provide environment-specific defaults.
    """
    
    provider_id: str = "default"
    priority: int = 0
    
    @abstractmethod
    def get_defaults(self) -> Dict[str, Any]:
        """
        Return default configuration dictionary.
        
        User config and CLI args override these defaults.
        """
        pass
    
    def should_apply(self) -> bool:
        """Return True if this config should be applied."""
        return True

    def get_allowed_endpoints(self) -> Optional[List[str]]:
        """
        Return the list of permitted endpoints for this deployment.

        Return None (default) to allow all endpoints.
        Return ['bedrock'] to restrict to Bedrock only.
        When multiple providers declare restrictions, the intersection is used.

        Local endpoints (``local``, ``local-<runtime>``) whose server is on
        the loopback interface are exempt while allows_loopback_local() is
        True; list a local id here only to permit a server on another host.
        """
        return None

    def allows_loopback_local(self) -> bool:
        """
        Whether local endpoints may be used against a server on this machine
        even when get_allowed_endpoints() omits them.

        Default True: an inference server on the loopback interface sends no
        source off the machine, so an allowlist that exists to control where
        code is sent has nothing to protect against. Return False to make
        local endpoints subject to the allowlist unconditionally. When
        multiple providers are active, any False wins.
        """
        return True

    def should_capture_audit_context(self) -> bool:
        """Whether tool-audit entries should include a co-presence context
        snapshot (active memory ids + recent tool-result ids) for forensic
        incident reconstruction (ASR NF-006/008).

        Default False (community edition — off, no forensic overhead).  An
        enterprise provider returns True to enable capture by policy without
        requiring the ZIYA_AUDIT_CONTEXT_SNAPSHOT env var.  The env var, when
        explicitly set, overrides this either way (see
        app.utils.audit_context.is_context_capture_enabled).
        """
        return False

    def get_max_approval_ttl(self) -> Optional[int]:
        """
        Return the maximum lifetime, in seconds, of a signed task-scope
        approval record in this deployment.

        Return None (default) for no policy bound — approvals may be unbounded
        (the open-source default). Return a positive integer to require every
        approval to expire within that many seconds of being signed; the
        runtime gate then rejects any approval that is unbounded or whose
        granted lifetime exceeds the bound. When multiple providers declare a
        bound, the most restrictive (smallest) value wins.
        """
        return None


class ShellConfigProvider(ABC):
    """
    Shell configuration provider interface.

    Plugins implement this to register additional shell commands, git
    operations, and interpreters that should be allowed by default in
    their environment.  Additions are merged on top of the base
    ``DEFAULT_SHELL_CONFIG`` so enterprise plugins can extend the
    command allowlist without modifying core code.
    """

    provider_id: str = "default"
    priority: int = 0

    @abstractmethod
    def get_additional_commands(self) -> List[str]:
        """
        Return shell commands to add to the default allowlist.

        These are merged (union) with ``DEFAULT_SHELL_CONFIG["allowedCommands"]``.
        """
        pass

    def get_additional_git_operations(self) -> List[str]:
        """
        Return git sub-commands to add to the safe git operations list.

        Default returns empty (no extra git ops).
        """
        return []

    def get_additional_interpreters(self) -> List[str]:
        """Return interpreter commands to add to the allowed interpreters."""
        return []

    def get_additional_write_patterns(self) -> List[str]:
        """Return file-path glob patterns to add to allowed write patterns."""
        return []

    def get_additional_sensitive_paths(self) -> List[str]:
        """Return path fragments that name credential material.

        A ``curl`` ``@file`` upload (``-d @path``, ``-F x=@path``) whose
        expanded, lower-cased path contains any fragment is refused, on top of
        the built-in set (``/.aws/``, ``/.ssh/``, ``id_rsa``, ...).  Use it for
        deployment-specific secrets such as an SSO cookie directory.
        """
        return []

    def should_apply(self) -> bool:
        """Return True if this provider's additions should be applied."""
        return True


class FormatterProvider(ABC):
    """
    Formatter provider interface.
    
    Plugins implement this to provide custom tool output formatters
    that enhance the display of tool results in the UI.
    """
    
    formatter_id: str = "default"
    priority: int = 0
    
    @abstractmethod
    def get_formatter_code(self) -> str:
        """Return JavaScript module code that exports a ToolFormatter."""
        pass


class ToolResultFilterProvider(ABC):
    """
    Tool result filter provider interface.

    Plugins implement this to sanitize tool results before they enter
    conversation context.  Filters strip metadata bloat, extract text
    from binary blobs, and enforce size limits — reducing token waste
    without losing semantic content.

    Multiple providers can register.  They are applied in priority order
    (highest first).  Each filter receives the output of the previous one.
    """

    provider_id: str = "default"
    priority: int = 0

    def should_filter(self, tool_name: str) -> bool:
        """Return True if this provider wants to filter the given tool's results.

        Default returns True (filter all tools).  Override to target
        specific tools, e.g. only 'QuipEditor'.
        """
        return True

    @abstractmethod
    def filter_result(self, tool_name: str, result_text: str, args: dict) -> str:
        """Filter a tool result string before it enters conversation context.

        Args:
            tool_name: Normalized tool name (e.g. 'QuipEditor', 'run_shell_command').
            result_text: The raw result text from tool execution.
            args: The arguments that were passed to the tool.

        Returns:
            The filtered result text.
        """
        pass


@dataclass
class DataRetentionPolicy:
    """
    Expiration policy for stored information across the system.

    Each field specifies the maximum time-to-live for a category of data.
    A value of None means "use the system default" (no override).
    A value of timedelta(0) means "do not persist at all" (ephemeral only).

    If default_ttl is set, it applies to all categories that don't have
    an explicit per-category override. This is the simplest way for an
    enterprise to say "all data expires after N days".

    When multiple providers register policies, the most restrictive
    (shortest non-None) TTL for each category wins.
    """

    # Chat history and conversation state
    conversation_data_ttl: Optional[timedelta] = None

    # Blanket TTL applied to all categories unless overridden.
    # Set this to e.g. timedelta(days=90) to expire all data after 90 days.
    default_ttl: Optional[timedelta] = None

    # Bedrock context cache entries
    context_cache_ttl: Optional[timedelta] = None

    # On-disk prompt structure cache
    prompt_cache_ttl: Optional[timedelta] = None

    # MCP tool result validity window
    tool_result_ttl: Optional[timedelta] = None

    # File change tracking state
    file_state_ttl: Optional[timedelta] = None

    # Overall session maximum lifetime
    session_max_ttl: Optional[timedelta] = None

    # Human-readable reason for this policy (for audit logging)
    policy_reason: str = ""

    # Additional category TTLs for enterprise-specific data types.
    # Keys are category names, values are timedelta TTLs.
    custom_ttls: Dict[str, timedelta] = field(default_factory=dict)

    def get_ttl_seconds(self, category: str) -> Optional[float]:
        """
        Get TTL in seconds for a named category.

        Checks the typed fields first, then falls back to custom_ttls.
        Returns None if no TTL is set for this category.
        """
        attr_name = f"{category}_ttl" if not category.endswith("_ttl") else category
        # Check explicit per-category field first
        value = getattr(self, attr_name, None)
        if value is not None:
            return value.total_seconds()
        # Then custom_ttls
        custom = self.custom_ttls.get(category)
        if custom is not None:
            return custom.total_seconds()
        # Fall back to blanket default_ttl
        if self.default_ttl is not None:
            return self.default_ttl.total_seconds()
        return None


class DataRetentionProvider(ABC):
    """
    Data retention / expiration policy provider.

    Plugins implement this to enforce organization-specific data retention
    requirements. For example, a security team may require that all
    conversation data expires after 8 hours, or that tool results are
    never cached to disk.

    When multiple providers register, the most restrictive (shortest)
    TTL for each category is used.
    """

    provider_id: str = "default"
    priority: int = 0

    @abstractmethod
    def get_retention_policy(self) -> DataRetentionPolicy:
        """Return the data retention policy for this provider."""
        pass

    def should_apply(self) -> bool:
        """Return True if this retention policy should be applied."""
        return True


class RatePlanProvider(ABC):
    """
    Supplies the RatePlan used to turn list prices into effective prices.

    The open core ships PublicPlan / OverridePlan / ZeroPlan /
    DiscountTablePlan (app/cost/rate_plans.py).  A closed plugin typically
    returns a DiscountTablePlan populated with a proprietary table.  The
    highest-priority provider whose ``should_apply()`` is true wins; when
    none applies, the ``plan`` object in ~/.ziya/pricing.json is used, then
    PublicPlan.
    """
    provider_id: str = "unknown"
    priority: int = 0

    @abstractmethod
    def get_rate_plan(self):
        """Return an app.cost.rate_plans.RatePlan instance."""
        pass

    def should_apply(self) -> bool:
        return True


class ServiceModelProvider(ABC):
    """
    Service model provider interface.

    Plugins implement this to configure small specialized models that
    augment the primary model with specific capabilities (web search,
    code execution, knowledge base retrieval, etc.).

    The canonical example is Nova Web Grounding: a lightweight Nova
    model that performs web searches and returns cited results, exposed
    as a tool that the primary model can call.

    Providers can enable builtin tool categories by default and supply
    custom configuration for the underlying service models.
    """

    provider_id: str = "default"
    priority: int = 0

    @abstractmethod
    def get_enabled_service_tools(self) -> Set[str]:
        """
        Return builtin tool category names that should be enabled.

        Example: {'nova_grounding'} to auto-enable web search.
        """
        pass

    def get_service_model_config(self) -> Dict[str, Any]:
        """
        Return configuration overrides for service models.

        Keys are category names, values are config dicts.  For example:
            {'nova_grounding': {'model': 'nova-premier', 'region': 'us-west-2'}}
        """
        return {}

    def should_apply(self) -> bool:
        """Return True if this provider should be applied."""
        return True


class ExportProvider(ABC):
    """
    Export target provider interface.

    Plugins implement this to add export targets (Slack, Quip, wiki, etc.)
    that receive fully-rendered conversation exports with diagrams inlined
    as images.

    The framework calls ``export()`` with the rendered content after all
    diagrams have been server-side rendered via the headless Playwright
    pipeline.  The provider is responsible for uploading/posting to the
    target service.
    """

    provider_id: str = "default"
    priority: int = 0

    @abstractmethod
    def get_target_info(self) -> Dict[str, Any]:
        """
        Return metadata about this export target for the UI.

        Expected keys:
            id, name, icon, description, url
        Optional keys:
            supports_images: bool  (default True)
            preferred_format: str  'markdown' | 'html' (default 'markdown')
            max_size: int          max content size in bytes (0 = unlimited)
        """
        pass

    @abstractmethod
    async def export(
        self,
        content: str,
        format_type: str,
        metadata: Dict[str, Any],
        images: Optional[Dict[str, bytes]] = None,
    ) -> Dict[str, Any]:
        """
        Export rendered content to the target service.

        Args:
            content: Fully rendered markdown or HTML with images inlined.
            format_type: 'markdown' or 'html'.
            metadata: Export metadata (conversation_id, model, version, etc.).
            images: Dict of {filename: image_bytes} for targets that need
                    images uploaded separately (e.g. Slack file uploads).

        Returns:
            Dict with at least: success (bool), url (Optional[str]), message (str).
        """
        pass

    def should_apply(self) -> bool:
        """Return True if this export target should be available."""
        return True


@dataclass
class EncryptionPolicy:
    """
    Encryption-at-rest policy for stored data.

    Controls whether Application Level Encryption (ALE) is required,
    which key source to use, and rotation schedules.

    When multiple providers register policies, the most restrictive
    settings win (encryption enabled beats disabled, shortest rotation
    interval wins).
    """

    # Master switch.  When False, no ALE is applied.
    enabled: bool = False

    # With ``enabled``: whether encryption is required.  True (what a
    # provider's policy is unless it says otherwise): data that cannot be
    # encrypted (KEK unavailable, self-test failed, no DEK) is not written at
    # all.  False (the ZIYA_ENCRYPTION_KEY opt-in): a warning is logged and
    # the data is written in plaintext.  Merged across providers as "any".
    required: bool = True

    # Where the Key Encryption Key comes from.
    # "none"       — encryption disabled (default for community)
    # "midway"     — derive from Midway certificate
    # "kms"        — AWS KMS GenerateDataKey
    # "passphrase" — PBKDF2 from ZIYA_ENCRYPTION_KEY env var
    # "env"        — raw 32-byte key from ZIYA_ENCRYPTION_KEY_RAW (hex)
    kek_source: str = "none"

    # Source-specific config (e.g. KMS key ARN, HKDF salt, etc.)
    kek_config: Dict[str, Any] = field(default_factory=dict)

    # Symmetric cipher for Data Encryption Keys
    dek_algorithm: str = "AES-256-GCM"

    # How often DEKs should be rotated.  None = no automatic rotation.
    dek_rotation_interval: Optional[timedelta] = None

    # Expected KEK rotation interval, used for audit logging.
    kek_rotation_interval: Optional[timedelta] = None

    # Which data categories MUST be encrypted.  Storage layers check
    # membership before deciding whether to call the encryptor.
    categories_requiring_encryption: Set[str] = field(default_factory=lambda: set())

    # Categories that must NEVER be encrypted, checked BEFORE the
    # empty-set "encrypt everything" rule below.  This is the opt-out
    # for authored configuration that isn't sensitive — task card
    # *definitions* (block trees, instructions, counts) are the
    # canonical case: they're the same character as a tasks.yaml or CI
    # config, and keeping them plaintext lets agents and humans read,
    # diff, and version them directly.  Task *run artifacts* are NOT in
    # this set — they can contain model output about the codebase and
    # stay encrypted under their own (session_data) category.  A
    # security-conscious provider can drop a category from its
    # never-encrypt set to force encryption; the merge intersects across
    # providers, so encryption wins if any provider demands it.
    never_encrypted_categories: Set[str] = field(
        default_factory=lambda: {"task_definition"})

    # Whether developer mode (ZIYA_DEVELOPER_MODE; app/utils/developer_mode.py)
    # may hand decrypted state to the model.  False forbids it for the
    # installation, whatever the environment says.  Merged across providers
    # as "all must allow".
    allow_developer_read: bool = True

    # Human-readable explanation (appears in audit logs / ASR docs).
    policy_reason: str = ""

    def requires_encryption(self, category: str) -> bool:
        """Check if a specific data category requires encryption."""
        if not self.enabled:
            return False
        # Explicit never-encrypt opt-out wins over the catch-all below.
        if category in self.never_encrypted_categories:
            return False
        # Empty set means "encrypt everything"
        if not self.categories_requiring_encryption:
            return True
        return category in self.categories_requiring_encryption


class EncryptionProvider(ABC):
    """
    Encryption provider interface.

    Enterprise plugins implement this to declare encryption requirements
    and supply the Key Encryption Key (KEK).  The KEK is used to wrap
    per-project Data Encryption Keys (DEKs) — an envelope encryption
    model that allows KEK rotation without re-encrypting all data.

    Community users who want encryption can either:
    1. Set ``ZIYA_ENCRYPTION_KEY`` env var (passphrase-based, no plugin needed)
    2. Implement a minimal EncryptionProvider

    When no provider is registered and no env var is set, encryption is
    OFF — community users are never forced into it.
    """

    provider_id: str = "default"
    priority: int = 0

    @abstractmethod
    def get_encryption_policy(self) -> EncryptionPolicy:
        """Return the encryption policy for this provider."""
        pass

    @abstractmethod
    def derive_kek(self) -> Optional[bytes]:
        """
        Derive or retrieve the 32-byte Key Encryption Key.

        Returns None if the KEK source is temporarily unavailable
        (e.g. expired Midway cookie).  For that session the framework then
        refuses to write data the policy requires to be encrypted
        (``EncryptionUnavailableError``); it writes plaintext only under a
        policy with ``required=False``.

        Never return a newly generated key because the stored one is
        missing while a keyring exists: the framework detects that the key
        no longer unwraps the keyring's DEKs, reports the KEK as replaced
        and refuses to write, and everything already encrypted stays
        unreadable until the previous key is restored or supplied through
        ``previous_keks()``.
        """
        pass

    def previous_keks(self) -> List[bytes]:
        """
        KEKs this provider used before the current one (32 bytes each), for
        rotation: supply the old key here alongside the new one from
        ``derive_kek()``.  At startup every DEK the current KEK does not
        unwrap is tried against these and re-wrapped under the current KEK
        (the keyring is backed up first).  Once the keyring has been
        re-wrapped the old key is no longer needed.
        """
        return []

    def get_kek_identifier(self) -> str:
        """
        Return a stable identifier for the *current* KEK material.

        A label, recorded with each wrapped DEK and shown in messages
        (e.g. Midway cert fingerprint, KMS key version ARN).  Whether the
        KEK has changed is decided by whether it still unwraps the DEKs,
        not by this value.  DEKs are re-wrapped under a new KEK only when
        the previous one is supplied (``previous_keks()``); the framework
        cannot re-wrap with a key it no longer has.
        """
        return "default"

    def should_apply(self) -> bool:
        """Return True if this encryption policy should be applied."""
        return True


@dataclass
class ScanCustomization:
    """
    Per-directory scan customization returned by DirectoryScanProvider.

    Controls which children are visited and how deep the scanner
    recurses into each one.
    """

    # Max depth applied to children not listed in overrides.
    # None means use the global default.
    default_child_max_depth: Optional[int] = None

    # Per-child-name depth overrides.  Keys are directory basenames.
    # None value means "use the global default max_depth".
    child_max_depth_overrides: Dict[str, Optional[int]] = field(default_factory=dict)

    # Children to skip entirely (blocklist).
    exclude_children: Set[str] = field(default_factory=set)

    # If non-empty, ONLY scan children in this set (allowlist).
    # None means "scan everything not excluded".
    include_only_children: Optional[Set[str]] = None


class DirectoryScanProvider(ABC):
    """
    Directory scan customization provider.

    Plugins implement this to alter scanning behaviour for specific
    workspace layouts.  A Brazil workspace plugin can detect
    ``packageInfo`` marker files and limit recursion on non-source
    directories; users can author rules in ``.ziya/scan.yaml``.
    """

    provider_id: str = "default"
    priority: int = 0

    @abstractmethod
    def customize_scan(
        self, dir_path: str, current_depth: int, global_max_depth: int
    ) -> Optional[ScanCustomization]:
        """
        Called when the scanner enters a directory.

        Return a ScanCustomization to override child depth limits or
        inclusion/exclusion masks, or None for default behaviour.
        """
        pass

    def should_apply(self) -> bool:
        """Return True if this provider should be consulted."""
        return True


@dataclass
class InfoSection:
    """One titled block of ``ziya --info`` output: ``title:`` then one
    ``  label: value`` line per row."""
    title: str
    rows: List[Tuple[str, str]] = field(default_factory=list)


class InfoProvider(ABC):
    """
    Contributes a section to ``ziya --info``.

    For diagnostics that only make sense in one deployment (an enterprise
    service endpoint, a company CLI on PATH).  The core prints whatever
    sections are registered and knows nothing about their contents.

    ``args`` is the parsed CLI namespace (profile, region, endpoint, ...).
    Return None to contribute nothing.  Keep it fast: ``--info`` runs
    every provider in turn, so bound any network call with a short timeout.
    An exception is reported as a one-line error in place of the section.
    """

    provider_id: str = "base"
    priority: int = 0

    @abstractmethod
    def get_info_section(self, args: Any) -> Optional[InfoSection]:
        pass


@dataclass
class UpdateInfo:
    """A newer installed version of Ziya this server can restart into.

    The restart is ``os.execve(exec_path, argv, env)`` with ``argv[0]``
    included in ``argv`` and ``env`` merged over the current environment.
    ``ready`` is False while the new version still needs work before it can
    start quickly (its venv not built yet); the watcher calls
    ``UpdateProvider.prepare`` first.
    """
    installed_version: str
    running_version: str
    exec_path: str
    argv: List[str]
    env: Dict[str, str] = field(default_factory=dict)
    ready: bool = True
    notes_url: Optional[str] = None


class UpdateProvider(ABC):
    """
    Reports a newer installed version of Ziya and how to restart into it.

    Polled by app/utils/update_watch.py every few seconds to a minute, so
    ``check`` must be cheap: local file reads, no network.  Return None when
    nothing newer is installed or this provider does not match how Ziya was
    installed; the next provider, and finally the built-in check of this
    environment's installed distribution, is tried.  An exception skips
    this provider for that poll.

    ``prepare`` runs off the event loop and may take minutes.
    ``stop_prepare`` is called when the server stops while ``prepare`` is
    still running; a provider whose ``prepare`` starts a process must stop
    it there, since nothing else will (it outlived the server and broke the
    next start, 2026-12-21).
    """

    provider_id: str = "base"
    priority: int = 0

    @abstractmethod
    def check(self) -> Optional[UpdateInfo]:
        pass

    def prepare(self, info: UpdateInfo) -> bool:
        """Make ``info`` ready to restart into.  True on success."""
        return True

    def stop_prepare(self) -> None:
        """The server is stopping while ``prepare`` runs in another thread.
        Stop what it started and leave nothing half-built for the next
        start.  Must not block: it runs as the server exits, with seconds
        left.  ``prepare`` may then return False.
        """
        return None


class RemoteAuthError(RuntimeError):
    """A remote-MCP authentication handler could not establish a session.

    Raised by RemoteAuthProvider.build_http_client for DIAGNOSED failures
    (expired SSO session, missing authorization grant, refused redirect).
    The message names the cause; ``hint`` names the remedy. MCPClient turns
    it into a ``startup_failure`` record rather than a traceback.
    """

    def __init__(self, message: str, *, hint: Optional[str] = None):
        super().__init__(message)
        self.hint = hint


class RemoteAuthProvider(ABC):
    """
    Authentication handler for remote (HTTP) MCP servers.

    A remote server's config selects a handler with ``"auth": {"type": X}``.
    ``bearer`` is engine-native (a static header); every other type is
    delegated to the provider registered for it, which builds the
    HTTP client the MCP SDK transport will send requests through.
    That gives the plugin full control over cookies, redirects, signing,
    and any pre-connection handshake (e.g. an SSO cookie exchange).

    The client type follows the installed SDK: ``httpx.AsyncClient`` for
    mcp 1.x, ``httpx2.AsyncClient`` for mcp 2.x. Build it with
    ``app.utils.mcp_sdk_compat.http_module().AsyncClient(...)`` and list
    every library the provider can build in ``http_libraries``; the engine
    refuses a provider that cannot build the type the installed SDK needs.

    The engine owns the returned client's lifetime and closes it on
    disconnect. The provider must close it itself only when it raises.
    """

    provider_id: str = "default"
    auth_type: str = ""
    # HTTP client libraries this provider can build ("httpx", "httpx2").
    http_libraries: Tuple[str, ...] = ("httpx",)

    @abstractmethod
    async def build_http_client(
        self,
        url: str,
        server_config: Dict[str, Any],
        *,
        headers: Optional[Dict[str, str]] = None,
        timeout: Any = None,
    ):
        """Return an authenticated AsyncClient (see class docstring) for ``url``.

        ``headers`` are the server's configured static headers; ``timeout``
        is the ``Timeout`` (of the same library) the engine would otherwise
        have used. Raise
        RemoteAuthError for any failure the user can act on.
        """
        pass