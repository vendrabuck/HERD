CONFIG_SCHEMA = [
    # Database
    {
        "key": "POSTGRES_USER",
        "label": "Database User",
        "type": "string",
        "required": True,
        "group": "Database",
        "secret": False,
        "description": "PostgreSQL username",
    },
    {
        "key": "POSTGRES_PASSWORD",
        "label": "Database Password",
        "type": "password",
        "required": True,
        "group": "Database",
        "secret": True,
        "description": "PostgreSQL password",
    },
    {
        "key": "POSTGRES_DB",
        "label": "Database Name",
        "type": "string",
        "required": True,
        "group": "Database",
        "secret": False,
        "description": "PostgreSQL database name",
    },
    # Authentication
    {
        "key": "AUTH_SECRET_KEY",
        "label": "JWT Secret Key",
        "type": "password",
        "required": True,
        "group": "Authentication",
        "secret": True,
        "description": "Secret key used to sign JWT tokens; change invalidates all sessions",
    },
    {
        "key": "AUTH_ALGORITHM",
        "label": "JWT Algorithm",
        "type": "dropdown",
        "required": False,
        "group": "Authentication",
        "secret": False,
        "default": "HS256",
        "options": ["HS256", "HS384", "HS512"],
        "description": "Algorithm used to sign JWT tokens",
    },
    {
        "key": "AUTH_ACCESS_TOKEN_EXPIRE_MINUTES",
        "label": "Access Token Expiry (minutes)",
        "type": "number",
        "required": False,
        "group": "Authentication",
        "secret": False,
        "default": 30,
        "description": "Minutes before an access token expires",
    },
    {
        "key": "AUTH_REFRESH_TOKEN_EXPIRE_DAYS",
        "label": "Refresh Token Expiry (days)",
        "type": "number",
        "required": False,
        "group": "Authentication",
        "secret": False,
        "default": 7,
        "description": "Days before a refresh token expires",
    },
    {
        "key": "AUTH_METHOD",
        "label": "Authentication Method",
        "type": "dropdown",
        "required": False,
        "group": "Authentication",
        "secret": False,
        "default": "local",
        "options": ["local", "ldap", "oidc"],
        "description": (
            "Where user credentials are checked: 'local' uses bcrypt-hashed "
            "passwords in the HERD database; 'ldap' binds against the configured "
            "directory server; 'oidc' sends users to the OpenID Connect provider "
            "configured in the OIDC group. Only one method is active at a time."
        ),
    },
    # LDAP / Active Directory (used when AUTH_METHOD=ldap)
    {
        "key": "LDAP_SERVER_URL",
        "label": "LDAP Server URL",
        "type": "string",
        "required": False,
        "group": "LDAP",
        "secret": False,
        "description": (
            "Directory server URL, e.g. ldaps://ad.example.com:636 or ldap://ad.example.com:389"
        ),
    },
    {
        "key": "LDAP_BIND_DN",
        "label": "Service Account Bind DN",
        "type": "string",
        "required": False,
        "group": "LDAP",
        "secret": False,
        "description": (
            "DN used to bind for user lookups, "
            "e.g. CN=herd-svc,OU=ServiceAccounts,DC=example,DC=com. "
            "Leave blank for anonymous search."
        ),
    },
    {
        "key": "LDAP_BIND_PASSWORD",
        "label": "Service Account Password",
        "type": "password",
        "required": False,
        "group": "LDAP",
        "secret": True,
        "description": "Password for the service account used to search the directory",
    },
    {
        "key": "LDAP_USER_BASE_DN",
        "label": "User Search Base DN",
        "type": "string",
        "required": False,
        "group": "LDAP",
        "secret": False,
        "description": "Base DN to search under for users, e.g. OU=Users,DC=example,DC=com",
    },
    {
        "key": "LDAP_USER_FILTER",
        "label": "User Search Filter",
        "type": "string",
        "required": False,
        "group": "LDAP",
        "secret": False,
        "default": "(sAMAccountName={username})",
        "description": (
            "LDAP filter used to find a user by login name. "
            "'{username}' is substituted with the escaped login input."
        ),
    },
    {
        "key": "LDAP_EMAIL_ATTRIBUTE",
        "label": "Email Attribute",
        "type": "string",
        "required": False,
        "group": "LDAP",
        "secret": False,
        "default": "mail",
        "description": "Directory attribute that holds the user's email address",
    },
    {
        "key": "LDAP_USERNAME_ATTRIBUTE",
        "label": "Username Attribute",
        "type": "string",
        "required": False,
        "group": "LDAP",
        "secret": False,
        "default": "sAMAccountName",
        "description": "Directory attribute used as the HERD username",
    },
    {
        "key": "LDAP_USE_TLS",
        "label": "Use TLS",
        "type": "dropdown",
        "required": False,
        "group": "LDAP",
        "secret": False,
        "default": "true",
        "options": ["true", "false"],
        "description": (
            "Require TLS for the LDAP connection. ldaps:// URLs negotiate TLS "
            "implicitly; plain ldap:// URLs use STARTTLS when this is true."
        ),
    },
    {
        "key": "LDAP_TLS_VALIDATE",
        "label": "Validate TLS Certificate",
        "type": "dropdown",
        "required": False,
        "group": "LDAP",
        "secret": False,
        "default": "true",
        "options": ["true", "false"],
        "description": (
            "Verify the directory server's TLS certificate. Leave true: the bind "
            "transmits the service-account and every user's password, so an "
            "unvalidated certificate lets an active network attacker MITM the "
            "connection. Set false only for a lab directory behind a self-signed "
            "cert you cannot pin via LDAP_CA_CERT; this logs a startup warning."
        ),
    },
    {
        "key": "LDAP_CA_CERT",
        "label": "CA Certificate Path",
        "type": "string",
        "required": False,
        "group": "LDAP",
        "secret": False,
        "description": (
            "Path (inside the container) to a CA bundle to verify the directory "
            "server against, e.g. a pinned internal CA. Used when "
            "LDAP_TLS_VALIDATE=true; when blank the system trust store is used."
        ),
    },
    {
        "key": "LDAP_GROUP_MEMBER_ATTRIBUTE",
        "label": "Group Member Attribute",
        "type": "string",
        "required": False,
        "group": "LDAP",
        "secret": False,
        "default": "member",
        "description": (
            "Group entry attribute holding member DNs (Active Directory and "
            "groupOfNames use 'member'; posixGroup memberUid is out of scope). "
            "Consulted by the ADR 0011 group sync."
        ),
    },
    {
        "key": "LDAP_GROUP_NAME_ATTRIBUTE",
        "label": "Group Name Attribute",
        "type": "string",
        "required": False,
        "group": "LDAP",
        "secret": False,
        "default": "cn",
        "description": (
            "Group entry attribute cached as a mapping's display name. "
            "Consulted by the ADR 0011 group sync."
        ),
    },
    {
        "key": "LDAP_GROUP_SYNC_ENABLED",
        "label": "Enable Group Sync Interval Loop",
        "type": "dropdown",
        "required": False,
        "group": "LDAP",
        "secret": False,
        "default": "false",
        "options": ["true", "false"],
        "description": (
            "Start the background loop that runs the directory group reconcile "
            "on an interval (ADR 0011 phase 5). Also requires AUTH_METHOD=ldap; "
            "dark by default: admin-managed mappings and on-demand sync-now work "
            "regardless of this setting."
        ),
    },
    {
        "key": "LDAP_SYNC_INTERVAL_SECONDS",
        "label": "Group Sync Interval (seconds)",
        "type": "number",
        "required": False,
        "group": "LDAP",
        "secret": False,
        "default": 3600,
        "description": (
            "Seconds between interval-triggered LDAP group reconcile runs. "
            "Values below 60 are clamped to a 60-second floor (with a startup "
            "warning) rather than rejected, so a bad tuning value never blocks "
            "auth from booting."
        ),
    },
    {
        "key": "LDAP_SYNC_RUNS_RETENTION_DAYS",
        "label": "Sync Run Retention (days)",
        "type": "number",
        "required": False,
        "group": "LDAP",
        "secret": False,
        "default": 90,
        "description": (
            "Days to keep ldap_sync_runs audit rows before the interval loop "
            "prunes them. A running row is never pruned regardless of age."
        ),
    },
    {
        "key": "LDAP_SYNC_RUN_STALE_SECONDS",
        "label": "Stale Run Threshold (seconds)",
        "type": "number",
        "required": False,
        "group": "LDAP",
        "secret": False,
        "default": 7200,
        "description": (
            "Seconds an ldap_sync_runs row may sit at status running before the "
            "stale-run reaper flips it to failed, the backstop for a hard process "
            "death mid-run. Floored at the point of use (with a warning, never a "
            "boot failure) to the larger of 60 seconds and TWICE the effective "
            "sync interval, so a value at or below the interval cannot fail a run "
            "that is merely slow."
        ),
    },
    {
        "key": "LDAP_SYNC_DEACTIVATION_ENABLED",
        "label": "Enable Deactivation Sweep",
        "type": "dropdown",
        "required": False,
        "group": "LDAP",
        "secret": False,
        "default": "false",
        "options": ["true", "false"],
        "description": (
            "Opt-in for the deactivation/reactivation sweep. Independent of group "
            "mirroring: enabling mappings alone never deactivates anyone."
        ),
    },
    {
        "key": "LDAP_DISABLED_FILTER",
        "label": "Disabled Account Filter",
        "type": "string",
        "required": False,
        "group": "LDAP",
        "secret": False,
        "description": (
            "A complete LDAP filter expression (not a value) identifying disabled "
            "accounts, e.g. the AD userAccountControl lockout-bit filter "
            "(userAccountControl:1.2.840.113556.1.4.803:=2). Blank means "
            "absence-only detection."
        ),
    },
    {
        "key": "LDAP_SYNC_DEACTIVATION_MAX_PERCENT",
        "label": "Deactivation Breaker: Max Percent",
        "type": "number",
        "required": False,
        "group": "LDAP",
        "secret": False,
        "default": 20,
        "description": (
            "Circuit-breaker percent term: the sweep aborts, deactivating no one, "
            "only when the proven-absent-or-disabled count STRICTLY exceeds this "
            "percent of swept users AND the count floor below. Reactivations "
            "still apply on abort."
        ),
    },
    {
        "key": "LDAP_SYNC_DEACTIVATION_MIN_COUNT",
        "label": "Deactivation Breaker: Min Count",
        "type": "number",
        "required": False,
        "group": "LDAP",
        "secret": False,
        "default": 3,
        "description": (
            "Circuit-breaker count floor, strictly exceeded together with the "
            "percent term. Keeps small deployments functional: one leaver in a "
            "four-user shop is 25 percent but under the floor, so it deactivates."
        ),
    },
    # OpenID Connect single sign-on (used when AUTH_METHOD=oidc; ADR 0016). Every
    # OIDC_* field of auth's Settings, with its default; app/oidc_rules.py judges
    # the values the way auth does (OPS-CONFIG-35, IAM-OIDC-41).
    {
        "key": "OIDC_ISSUER",
        "label": "Issuer URL",
        "type": "string",
        "required": False,
        "group": "OIDC",
        "secret": False,
        "description": (
            "Issuer URL, exactly the 'issuer' value of the provider's discovery "
            "document, trailing slash included if it has one, e.g. "
            "https://idp.example.com/realms/herd. Every linked account is keyed by "
            "this string: read 'Changing the OIDC issuer' in docs/OPERATIONS.md "
            "before changing it."
        ),
    },
    {
        "key": "OIDC_CLIENT_ID",
        "label": "Client ID",
        "type": "string",
        "required": False,
        "group": "OIDC",
        "secret": False,
        "description": "Client id registered for HERD at the identity provider",
    },
    {
        "key": "OIDC_CLIENT_SECRET",
        "label": "Client Secret",
        "type": "password",
        "required": False,
        "group": "OIDC",
        "secret": True,
        "description": (
            "Confidential-client secret, sent to the provider's token endpoint "
            "with HTTP Basic authentication"
        ),
    },
    {
        "key": "OIDC_REDIRECT_URI",
        "label": "Redirect URI",
        "type": "string",
        "required": False,
        "group": "OIDC",
        "secret": False,
        "description": (
            "The public callback URL registered at the provider, normally "
            "https://<HERD address>/api/auth/oidc/callback; its path must end in "
            "/oidc/callback"
        ),
    },
    {
        "key": "OIDC_SCOPES",
        "label": "Scopes",
        "type": "string",
        "required": False,
        "group": "OIDC",
        "secret": False,
        "default": "openid email profile",
        "description": "Requested scopes, space separated; must include openid",
    },
    {
        "key": "OIDC_ID_TOKEN_ALGORITHM",
        "label": "ID Token Algorithm",
        "type": "dropdown",
        "required": False,
        "group": "OIDC",
        "secret": False,
        "default": "RS256",
        "options": [
            "RS256",
            "RS384",
            "RS512",
            "PS256",
            "PS384",
            "PS512",
            "ES256",
            "ES384",
            "ES512",
        ],
        "description": "The one ID-token signing algorithm accepted from the provider",
    },
    {
        "key": "OIDC_USERNAME_CLAIM",
        "label": "Username Claim",
        "type": "string",
        "required": False,
        "group": "OIDC",
        "secret": False,
        "default": "preferred_username",
        "description": "ID-token claim used as the HERD username on a person's first sign-in",
    },
    {
        "key": "OIDC_EMAIL_CLAIM",
        "label": "Email Claim",
        "type": "string",
        "required": False,
        "group": "OIDC",
        "secret": False,
        "default": "email",
        "description": "ID-token claim used as the HERD email on a person's first sign-in",
    },
    {
        "key": "OIDC_PROVIDER_NAME",
        "label": "Provider Name",
        "type": "string",
        "required": False,
        "group": "OIDC",
        "secret": False,
        "default": "single sign-on",
        "description": "Shown on the login button as 'Sign in with' followed by this name",
    },
    {
        "key": "OIDC_REQUIRE_HTTPS",
        "label": "Require HTTPS",
        "type": "dropdown",
        "required": False,
        "group": "OIDC",
        "secret": False,
        "default": "true",
        "options": ["true", "false"],
        "description": (
            "Refuse a non-https issuer, discovery endpoint, or redirect URI. Set "
            "false only for a lab provider served over plain HTTP; auth logs a "
            "startup warning."
        ),
    },
    {
        "key": "OIDC_CA_CERT",
        "label": "CA Certificate Path",
        "type": "string",
        "required": False,
        "group": "OIDC",
        "secret": False,
        "description": (
            "Path inside the auth container to a CA bundle for a provider with a "
            "private CA; blank uses the system trust store. This page cannot see "
            "the auth container's files: a path that is not a file there is "
            "reported in auth's startup warning."
        ),
    },
    {
        "key": "OIDC_BREAK_GLASS_LOCAL_SUPERADMIN",
        "label": "Break-Glass Local Superadmin Login",
        "type": "dropdown",
        "required": False,
        "group": "OIDC",
        "secret": False,
        "default": "false",
        "options": ["true", "false"],
        "description": (
            "When true, the password login in OIDC mode admits an active local "
            "superadmin and refuses every other account; auth logs a startup "
            "warning. When false, every password login in OIDC mode is refused."
        ),
    },
    # Superadmin
    {
        "key": "SUPERADMIN_EMAIL",
        "label": "Superadmin Email",
        "type": "string",
        "required": False,
        "group": "Superadmin",
        "secret": False,
        "description": (
            "Email for the initial superadmin account (only used on first startup). It "
            "must be an ASCII address registration accepts, or an ASCII address on a "
            "reserved or dotless domain such as admin@corp.local or admin@localhost; a "
            "value outside that creates no account"
        ),
    },
    {
        "key": "SUPERADMIN_USERNAME",
        "label": "Superadmin Username",
        "type": "string",
        "required": False,
        "group": "Superadmin",
        "secret": False,
        "description": "Username for the initial superadmin account",
    },
    {
        "key": "SUPERADMIN_PASSWORD",
        "label": "Superadmin Password",
        "type": "password",
        "required": False,
        "group": "Superadmin",
        "secret": True,
        "description": (
            "Password for the initial superadmin account. It must pass the registration "
            "rules (8 to 72 characters, no NUL character); a value outside them creates "
            "no account"
        ),
    },
    # Security
    {
        "key": "INTERNAL_API_TOKEN",
        "label": "Internal API Token",
        "type": "password",
        "required": True,
        "group": "Security",
        "secret": True,
        "description": "Token used for service-to-service authentication",
    },
    # CORS
    {
        "key": "CORS_ORIGINS",
        "label": "CORS Origins",
        "type": "string",
        "required": False,
        "group": "CORS",
        "secret": False,
        "default": "https://localhost",
        "description": "Comma-separated list of allowed origins",
    },
    # Messaging
    {
        "key": "NATS_URL",
        "label": "NATS URL",
        "type": "string",
        "required": False,
        "group": "Messaging",
        "secret": False,
        "default": "nats://nats:4222",
        "description": "NATS JetStream connection URL",
    },
    # AI Integration
    {
        "key": "AI_PROVIDER",
        "label": "AI Provider",
        "type": "dropdown",
        "required": False,
        "group": "AI Integration",
        "secret": False,
        "default": "anthropic",
        "options": ["anthropic", "openai_compat"],
        "description": (
            "Which LLM backend to use. 'anthropic' calls the Anthropic API directly. "
            "'openai_compat' speaks the OpenAI chat-completions wire format and works "
            "against vLLM, Ollama, LM Studio, OpenAI proper, Azure OpenAI, or any "
            "compatible gateway; set AI_BASE_URL to the endpoint."
        ),
    },
    {
        "key": "AI_BASE_URL",
        "label": "AI Base URL",
        "type": "string",
        "required": False,
        "group": "AI Integration",
        "secret": False,
        "description": (
            "Endpoint URL when AI_PROVIDER=openai_compat, e.g. "
            "http://vllm:8000/v1 or http://ollama:11434/v1. Ignored when "
            "AI_PROVIDER=anthropic."
        ),
    },
    {
        "key": "AI_API_KEY",
        "label": "AI API Key",
        "type": "password",
        "required": False,
        "group": "AI Integration",
        "secret": True,
        "description": (
            "API key for the configured AI provider. Local servers (vLLM, Ollama, "
            "LM Studio) typically accept any non-empty placeholder. Blank disables "
            "the AI features when AI_PROVIDER=anthropic."
        ),
    },
    {
        "key": "AI_MODEL",
        "label": "AI Model",
        "type": "string",
        "required": False,
        "group": "AI Integration",
        "secret": False,
        "default": "claude-sonnet-4-6",
        "description": (
            "Model identifier passed to the provider. Format is provider-specific: "
            "claude-* for anthropic; provider-and-deployment-specific for openai_compat "
            "(e.g. Qwen/Qwen3-35B-Instruct on vLLM, gpt-4o-mini on OpenAI proper)."
        ),
    },
    {
        "key": "AI_GENERATE_MAX_REPAIRS",
        "label": "AI Generate Max Repairs",
        "type": "number",
        "required": False,
        "group": "AI Integration",
        "secret": False,
        "default": 2,
        "min": 0,
        "max": 5,
        "description": (
            "How many times the topology generator re-prompts the model after a "
            "repairable proposal mistake (unknown template, over-count, duplicate "
            "role, dangling edge role, element_to_element edge, self-loop edge, "
            "duplicate device-to-device edge) before giving up. 0 disables repair. "
            "Range 0-5."
        ),
    },
    {
        "key": "AI_RESOLVER_CANDIDATES_PER_TEMPLATE",
        "label": "AI Resolver Candidates Per Template",
        "type": "number",
        "required": False,
        "group": "AI Integration",
        "secret": False,
        "default": 8,
        "min": 1,
        "max": 50,
        "description": (
            "How many AVAILABLE devices per proposed template the AI topology "
            "resolver considers when picking devices the cabling graph can "
            "actually connect. Never fewer than the number of roles of that "
            "template. Raise it for a sparsely cabled lab; each extra candidate "
            "costs more pathfind work. Range 1 to 50."
        ),
    },
    {
        "key": "AI_RESOLVER_MAX_SEARCH_STEPS",
        "label": "AI Resolver Max Search Steps",
        "type": "number",
        "required": False,
        "group": "AI Integration",
        "secret": False,
        "default": 5000,
        "min": 1,
        "description": (
            "Hard ceiling on candidate trials in the resolver's assignment "
            "search. On exhaustion the proposal is reported unconnectable "
            "rather than searched longer."
        ),
    },
    {
        "key": "ANTHROPIC_API_KEY",
        "label": "Anthropic API Key (deprecated)",
        "type": "password",
        "required": False,
        "group": "AI Integration",
        "secret": True,
        "description": (
            "Deprecated. Not honored as a fallback for AI_API_KEY; setting this "
            "alone does not enable AI features. Use AI_API_KEY instead. Leaving "
            "this set while AI_API_KEY is blank logs a startup warning from "
            "ai-orchestrator."
        ),
    },
    # Logging
    {
        "key": "LOG_LEVEL",
        "label": "Log Level",
        "type": "dropdown",
        "required": False,
        "group": "Logging",
        "secret": False,
        "default": "INFO",
        "options": ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        "description": "Log verbosity for all backend services",
    },
]

REQUIRED_KEYS = [f["key"] for f in CONFIG_SCHEMA if f["required"]]

# The only keys the config page may write (issue #1109): config.json outranks the
# environment in every service after the first save, so a key outside this set
# would let a save set a setting the page never offers.
SCHEMA_KEYS = frozenset(f["key"] for f in CONFIG_SCHEMA)
