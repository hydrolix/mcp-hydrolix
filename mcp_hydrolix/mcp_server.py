import asyncio
import base64
import logging
import time
from importlib.metadata import PackageNotFoundError, version as _pkg_version
from pathlib import Path
from typing import (
    Any,
    Dict,
    Final,
    List,
    Optional,
    cast,
)

import clickhouse_connect
import fastmcp
import sqlglot
import sqlglot.errors as sqlglot_errors
import sqlglot.expressions as sqlglot_exp
import urllib3
from clickhouse_connect import common
from clickhouse_connect.driver import httputil
from clickhouse_connect.driver.asyncclient import AsyncClient
from clickhouse_connect.driver.binding import format_query_value
from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware, MiddlewareContext
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response

from mcp_hydrolix import metrics
from mcp_hydrolix.auth import (
    HydrolixCredential,
    HydrolixCredentialChain,
    ServiceAccountToken,
    UsernamePassword,
    get_request_credential,
)
from mcp_hydrolix.attribution import build_admin_comment, render_admin_comment
from mcp_hydrolix.middlewares.request_attribution import (
    RequestAttributionMiddleware,
    current_attribution,
)
from mcp_hydrolix.sa_attribution import ServiceAccountAttributionMiddleware
from mcp_hydrolix.statement import find_unquoted_view, normalize_statement
from mcp_hydrolix import mcp_env
from mcp_hydrolix.mcp_env import (
    HydrolixConfig,
    _external_deprecation_instructions,
    _internal_deprecation_log,
    get_config,
)
from mcp_hydrolix.column_analysis import (
    _enrich_column_metadata,
    result_to_table,
    summary_tips_for_columns,
)
from mcp_hydrolix.models import (
    ColumnType,
    DatabaseList,
    HdxQueryResult,
    RunSelectQueryResult,
    SummaryColumn,
    Table,
    TableList,
)
from mcp_hydrolix.utils import (
    coerce_rows,
    inject_limit,
    sanitize_purpose,
    strip_conflicting_settings,
)


# Brand identity is baked at build time into mcp_hydrolix/_brand.py by the
# Hatchling hook (hatch_build.py); at runtime we source the distribution name
# from there and NOWHERE else, so every customer-visible identifier reflects the
# wheel that was actually published rather than a fragile runtime signal.
from mcp_hydrolix._brand import __brand__, __dist_name__

MCP_SERVER_NAME = __dist_name__
logger = logging.getLogger(MCP_SERVER_NAME)

load_dotenv()

HYDROLIX_CONFIG: Final[HydrolixConfig] = get_config()


def _resolve_server_version() -> str:
    # Both brands are the same source at the same version, so the version number
    # is brand-independent. Prefer this brand's own distribution; fall back to
    # the base mcp-hydrolix distribution, which is the one actually installed in
    # the Docker image (it copies source rather than installing the brand wheel,
    # so a TrafficPeak image has no mcp-trafficpeak dist metadata to read). The
    # fallback surfaces only the version *number*, never the distribution name,
    # so it does not leak the Hydrolix brand into TrafficPeak output.
    for dist in (MCP_SERVER_NAME, "mcp-hydrolix"):
        try:
            return _pkg_version(dist)
        except PackageNotFoundError:
            continue
    logger.warning(
        "Could not resolve package version for %s; using 'unknown' in admin comment",
        MCP_SERVER_NAME,
    )
    return "unknown"


SERVER_VERSION: Final[str] = _resolve_server_version()

# The static half of hdx_query_admin_comment: which server, at which version, on
# which transport. execute_query appends the per-request half (sub, agent, model,
# session, trace); mcp_hydrolix.attribution owns the vocabulary (HDX-12008).
_APP_IDENTITY: Final[dict[str, str]] = {
    "User": MCP_SERVER_NAME,
    "version": SERVER_VERSION,
    "transport": HYDROLIX_CONFIG.mcp_server_transport,
}
HDX_ADMIN_COMMENT: Final[str] = build_admin_comment(_APP_IDENTITY)

# Leading token of the outbound User-Agent on every HTTP request the server
# makes to the configured cluster (e.g. the /version probe). Sourced from the
# baked distribution name so a TP wheel never advertises "mcp-hydrolix".
USER_AGENT: Final[str] = f"{__dist_name__}/{SERVER_VERSION}"


def startup_banner() -> str:
    """One-line startup banner naming the baked brand and distribution.

    Built exclusively from the ``_brand.py`` constants so the reported brand
    reflects the published wheel, not ``sys.argv[0]`` or the env-var namespace.
    """
    return (
        f"Starting {__dist_name__} (brand: {__brand__}) "
        f"version {SERVER_VERSION} "
        f"transport {HYDROLIX_CONFIG.mcp_server_transport}"
    )


# The tools never change while the server runs, so there is nothing to subscribe to,
# and each open subscription would hold one of the worker's connection slots.
# FastMCP reads this when the server is created.
fastmcp.settings.enable_subscriptions_listen = False

mcp = FastMCP(
    name=MCP_SERVER_NAME,
    # Without this, clients are told FastMCP's version instead of ours.
    version=SERVER_VERSION,
    auth=HydrolixCredentialChain(
        None, allow_token_query_param=HYDROLIX_CONFIG.allow_token_query_param
    ),
    # External deployments with deprecated config get an LLM-visible nudge via the
    # MCP ``instructions`` channel; internal/clean configs advertise no instructions.
    instructions=(
        _external_deprecation_instructions(HYDROLIX_CONFIG.deprecated_aliases)
        if HYDROLIX_CONFIG.deprecation_audience == "external"
        else None
    ),
)

# Startup banner. Emitted once at import (after logging is configured by
# main()/webapp) so operators see which brand/version is actually running.
logger.info(startup_banner())


def _close_without_waiting(client: AsyncClient) -> None:
    """Make closing the client return at once, even while a query is still running.

    FastMCP cancels a tool whose request ends early, but the query keeps running in the
    client's own thread. The driver's ``close`` waits for that thread, and does so in the
    event loop's small default thread pool, which every new client also needs. A few
    abandoned slow queries would therefore stall every other request in the worker.
    """

    async def close() -> None:
        client.client.close()
        client.executor.shutdown(wait=False)

    client.close = close


async def create_hydrolix_client(pool_mgr, request_credential: Optional[HydrolixCredential]):
    """
    Create a client for operations against query-head. Note that this eagerly issues requests for initialization
    of properties like `server_version`, and so may throw exceptions.
    INV: clients returned by this method MUST NOT be reused across sessions, because they can close over per-session
    credentials.
    ``request_credential`` may be the request's own credential, an already resolved one
    (``creds_with`` is idempotent on it), or None for the environment default.
    """
    creds = HYDROLIX_CONFIG.creds_with(request_credential)
    auth_info = (
        f"as {creds.username}"
        if isinstance(creds, UsernamePassword)
        else f"using service account {cast(ServiceAccountToken, creds).service_account_id}"
    )
    logger.info(
        f"Creating Hydrolix client connection to {HYDROLIX_CONFIG.host}:{HYDROLIX_CONFIG.port} "
        f"{auth_info} "
        f"(connect_timeout={HYDROLIX_CONFIG.connect_timeout}s, "
        f"send_receive_timeout={HYDROLIX_CONFIG.send_receive_timeout}s)"
    )

    try:
        client = await clickhouse_connect.get_async_client(
            pool_mgr=pool_mgr, **HYDROLIX_CONFIG.get_client_config(request_credential)
        )
        _close_without_waiting(client)
        # Test the connection
        version = client.client.server_version
        logger.info(f"Successfully connected to Hydrolix compatible with ClickHouse {version}")
        return client
    except Exception as e:
        logger.error(f"Failed to connect to Hydrolix: {str(e)}")
        raise


# allow custom hydrolix settings in CH client
common.set_setting("invalid_setting_action", "send")
common.set_setting("autogenerate_session_id", False)


def client_pool_kwargs(config: HydrolixConfig) -> dict[str, Any]:
    """Kwargs for the shared ``get_pool_manager`` call that backs every client.

    Single source of truth for how the shared urllib3 pool is built, so the proxy
    wiring (``config.proxy_pool_kwargs``) cannot silently drop out of the real
    connection path without a test noticing.
    """
    return {
        "maxsize": config.query_pool_size,
        "num_pools": 1,
        "verify": config.verify,
        # Outbound proxy when configured; empty -> plain PoolManager (direct).
        **config.proxy_pool_kwargs(),
    }


pool_kwargs: dict[str, Any] = client_pool_kwargs(HYDROLIX_CONFIG)

if HYDROLIX_CONFIG.verify:
    import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

client_shared_pool = httputil.get_pool_manager(**pool_kwargs)


# Cached per-process result of the /version preflight check.
# None = not yet checked; True/False = supported/not supported.
_parameterized_queries_supported: Optional[bool] = None
_parameterized_queries_lock = asyncio.Lock()


def _maybe_emit_internal_deprecation_log(parsed_version: tuple[int, int]) -> None:
    """Emit an ERROR log for in-cluster operators on Hydrolix >= 6.1, exactly once.

    Internal (o6r-managed) deployments don't see the LLM-visible advisory; the
    `/version` probe is the only place we can know the cluster supports the new
    env var names. Gated by version (6.1 is the first release whose o6r emits
    the new names) and a process-level sentinel.
    """
    if HYDROLIX_CONFIG.deprecation_audience != "internal":
        return
    if parsed_version < (6, 1):
        return
    if mcp_env._internal_deprecation_warned:
        return
    logger.error(_internal_deprecation_log(HYDROLIX_CONFIG.deprecated_aliases))
    mcp_env._internal_deprecation_warned = True


def _parse_hydrolix_version(version_str: str) -> Optional[tuple[int, int]]:
    """Parse a Hydrolix version string into a (major, minor) tuple.

    Accepts formats like "v5.12.0", "v5.12.0-2-gc1398c65", or "5.12.0".
    Returns None if the string cannot be parsed.
    """
    try:
        v = version_str.lstrip("v").split("-")[0]
        parts = v.split(".")
        return int(parts[0]), int(parts[1])
    except (ValueError, IndexError, AttributeError):
        return None


# Each probe holds a thread of the event loop's default pool until it returns, so an
# endpoint that accepts the connection and never answers must not hold it for long.
_VERSION_TIMEOUT: Final[urllib3.Timeout] = urllib3.Timeout(connect=5, read=5)
_VERSION_RETRIES: Final[urllib3.Retry] = urllib3.Retry(connect=0, read=0)


async def _check_parameterized_query_support() -> bool:
    """Return True if this Hydrolix instance supports parameterized queries (>= v5.12).

    The result is cached for the lifetime of the process after the first successful check.
    On failure the function returns False without caching, so the next call will retry.
    """
    global _parameterized_queries_supported
    if _parameterized_queries_supported is not None:
        return _parameterized_queries_supported

    async with _parameterized_queries_lock:
        # Re-check after acquiring the lock — another coroutine may have set it while we waited.
        if _parameterized_queries_supported is not None:
            return _parameterized_queries_supported

        # Credential errors are configuration/auth problems and must not be swallowed.
        creds = HYDROLIX_CONFIG.creds_with(get_request_credential())
        if isinstance(creds, UsernamePassword):
            encoded = base64.b64encode(f"{creds.username}:{creds.password}".encode()).decode()
            headers = {"Authorization": f"Basic {encoded}"}
        else:
            headers = {"Authorization": f"Bearer {cast(ServiceAccountToken, creds).token}"}
        # Identify ourselves by the baked distribution name on every outbound
        # cluster request (task 1.6a). A TP wheel sends "mcp-trafficpeak/<v>".
        headers["User-Agent"] = USER_AGENT

        scheme = "https" if HYDROLIX_CONFIG.version_api_secure else "http"
        url = (
            f"{scheme}://{HYDROLIX_CONFIG.version_api_host}:"
            f"{HYDROLIX_CONFIG.version_api_port}/version"
        )

        try:
            response = await asyncio.to_thread(
                client_shared_pool.request,
                "GET",
                url,
                headers=headers,
                timeout=_VERSION_TIMEOUT,
                retries=_VERSION_RETRIES,
            )
        except Exception as e:
            logger.warning(
                f"Failed to reach Hydrolix /version endpoint: {e}. Falling back to interpolated queries.",
                exc_info=True,
            )
            return False

        if response.status != 200:
            logger.warning(
                f"Unexpected HTTP {response.status} from {url}. Falling back to interpolated queries."
            )
            return False

        version_str = response.data.decode("utf-8").strip()
        parsed = _parse_hydrolix_version(version_str)
        if parsed is None:
            logger.warning(
                f"Could not parse Hydrolix version {version_str!r}. Falling back to interpolated queries."
            )
            return False

        _parameterized_queries_supported = parsed >= (5, 12)
        logger.info(
            f"Hydrolix version {version_str!r}: parameterized queries "
            f"{'supported' if _parameterized_queries_supported else 'not supported'}"
        )
        _maybe_emit_internal_deprecation_log(parsed)

    return _parameterized_queries_supported


def _pool_settings() -> dict[str, Any]:
    """Return the query-pool routing setting, or an empty dict when unconfigured.

    Applied to every query/command the server issues so all traffic honors the
    HYDROLIX_QUERY_POOL setting. When no pool is configured the dict is empty,
    leaving the cluster's default pool selection untouched.
    """
    pool = HYDROLIX_CONFIG.query_pool
    return {"hdx_query_pool_name": pool} if pool else {}


async def execute_query(
    query: str,
    parameters: Optional[Dict[str, Any]] = None,
    extra_settings: Optional[Dict[str, Any]] = None,
    comment: Optional[str] = None,
) -> HdxQueryResult:
    """Run a query with the server's guardrail settings and attribution attached."""
    start = time.perf_counter()
    status = "success"
    try:
        credential = HYDROLIX_CONFIG.creds_with(get_request_credential())
        async with await create_hydrolix_client(client_shared_pool, credential) as client:
            purpose = sanitize_purpose(comment)
            # The agent half was resolved once by RequestAttributionMiddleware; sub is the
            # subject of the credential this very query authenticates with, so the comment
            # and the query head cannot disagree about who ran it.
            settings: dict[str, Any] = (
                {
                    "readonly": 1,
                    "hdx_query_max_execution_time": HYDROLIX_CONFIG.query_timeout_sec,
                    "hdx_query_max_attempts": HYDROLIX_CONFIG.query_max_attempts,
                    "hdx_query_max_result_rows": HYDROLIX_CONFIG.query_max_result_rows,
                    "hdx_query_max_result_bytes": HYDROLIX_CONFIG.query_max_result_bytes,
                    "hdx_query_max_memory_usage": HYDROLIX_CONFIG.query_max_memory_usage,
                    "hdx_query_admin_comment": render_admin_comment(
                        HDX_ADMIN_COMMENT, credential.subject, current_attribution()
                    ),
                }
                | ({"hdx_query_comment": purpose} if purpose else {})
                | _pool_settings()
                | (extra_settings or {})
            )
            # Inline `SETTINGS` in the query text currently outrank the transport-level
            # settings above on the Hydrolix HTTP path, which would let a caller override
            # our guardrails. Strip any inline setting that collides with one we declare so
            # our value wins de facto (HDX-11717). This is a temporary measure until the
            # query head inverts that precedence.
            query = strip_conflicting_settings(query, settings.keys())
            res = await client.query(
                query,
                parameters=parameters,
                settings=settings,
            )
            logger.info(f"Query returned {len(res.result_rows)} rows")
            return HdxQueryResult(
                columns=list(res.column_names), rows=[list(row) for row in res.result_rows]
            )
    except asyncio.CancelledError:
        # Not an Exception. FastMCP cancels the tool when its request ends early.
        logger.warning(
            "Stopped waiting for a query: the request timed out, or the client disconnected or "
            "cancelled it. The query may still be running on the cluster."
        )
        status = "cancelled"
        raise
    except Exception as err:
        logger.error(f"Error executing query: {err}")
        status = "error"
        raise ToolError(f"Query execution failed: {_with_result_limit_hint(err)}")
    finally:
        metrics.METRICS.queries_total.labels(status=status).inc()
        metrics.METRICS.query_duration_seconds.observe(time.perf_counter() - start)


# The query head raises TOO_MANY_ROWS_OR_BYTES (code 396) when a result exceeds the
# server-set hdx_query_max_result_rows or hdx_query_max_result_bytes. The query is
# cancelled, not truncated, and these limits are not tool arguments, so the remedy
# belongs in this error rather than in the tool description.
_RESULT_LIMIT_HINT: Final[str] = (
    " The result exceeded a server-side size limit and the query was cancelled rather than "
    "truncated; select fewer columns, add a LIMIT, or narrow the time range."
)


def _with_result_limit_hint(err: Exception) -> str:
    text = str(err)
    if "TOO_MANY_ROWS_OR_BYTES" in text or "Limit for result exceeded" in text:
        return text + _RESULT_LIMIT_HINT
    return text


async def execute_cmd(query: str):
    start = time.perf_counter()
    status = "success"
    try:
        async with await create_hydrolix_client(
            client_shared_pool, get_request_credential()
        ) as client:
            res = await client.command(query, settings=_pool_settings())
            logger.info("Command executed successfully.")
            return res
    except asyncio.CancelledError:
        # Not an Exception. FastMCP cancels the tool when its request ends early.
        logger.warning(
            "Stopped waiting for a command: the request timed out, or the client disconnected or "
            "cancelled it. The command may still be running on the cluster."
        )
        status = "cancelled"
        raise
    except Exception as err:
        logger.error(f"Error executing command: {err}")
        status = "error"
        raise ToolError(f"Command execution failed: {str(err)}")
    finally:
        metrics.METRICS.queries_total.labels(status=status).inc()
        metrics.METRICS.query_duration_seconds.observe(time.perf_counter() - start)


# only relevant when running in a Hydrolix cluster
_K8S_SERVICE_TOKEN_DIR = Path("/var/run/secrets/service-tokens")
_K8S_SERVICE_TOKEN_NAMES = ("SA_READONLY_TOKEN", "SA_ADMIN_TOKEN")


def _load_k8s_service_credential() -> Optional[HydrolixCredential]:
    """Load a service account credential from the k8s secret mount, if available.

    Tries SA_READONLY_TOKEN first, then SA_ADMIN_TOKEN. Returns None if neither
    can be read or parsed (e.g. running outside k8s).
    """
    for name in _K8S_SERVICE_TOKEN_NAMES:
        try:
            token = (_K8S_SERVICE_TOKEN_DIR / name).read_text().strip()
            if token:
                return ServiceAccountToken(token, None)
        except Exception:
            continue
    return None


@mcp.custom_route("/healthz", methods=["GET"])
async def liveness_check(request: Request) -> PlainTextResponse:
    """Liveness endpoint: returns 200 if the process is alive."""
    return PlainTextResponse("OK")


@mcp.custom_route("/health", methods=["GET"])
async def readiness_check(request: Request) -> PlainTextResponse:
    """Readiness endpoint: returns 200 only when able to connect to Hydrolix."""
    credential = get_request_credential()
    if credential is None:
        if mcp.auth.sent_token(request):
            # Never answer for a rejected token with the server's own credential.
            return PlainTextResponse(
                "ERROR - The provided access token is invalid or has expired", status_code=401
            )
        credential = _load_k8s_service_credential()
    try:
        async with await create_hydrolix_client(client_shared_pool, credential) as client:
            version = client.client.server_version
        return PlainTextResponse(f"OK - Connected to Hydrolix compatible with ClickHouse {version}")
    except Exception as e:
        return PlainTextResponse(f"ERROR - Cannot connect to Hydrolix: {str(e)}", status_code=503)


if HYDROLIX_CONFIG.metrics_enabled:

    @mcp.custom_route("/metrics", methods=["GET"])
    async def metrics_endpoint(_request: Request) -> Response:
        data, content_type = metrics.generate_metrics()
        return Response(content=data, media_type=content_type)

    class MetricsMiddleware(Middleware):
        # on_call_tool, not on_request: the latter also sees malformed tools/call
        # requests, whose message is a raw dict with no usable tool name.
        async def on_call_tool(self, context: MiddlewareContext, call_next) -> Any:
            tool_name = context.message.name
            metrics.METRICS.active_requests.inc()
            start = time.perf_counter()
            status = "success"
            try:
                result = await call_next(context)
                return result
            except asyncio.CancelledError:
                status = "cancelled"
                raise
            except Exception:
                status = "error"
                raise
            finally:
                metrics.METRICS.tool_calls_total.labels(tool=tool_name, status=status).inc()
                metrics.METRICS.tool_call_duration_seconds.labels(tool=tool_name).observe(
                    time.perf_counter() - start
                )
                metrics.METRICS.active_requests.dec()

    mcp.add_middleware(MetricsMiddleware())


# Per-request SA attribution logging (HDX-11151). Unconditional; see
# mcp_hydrolix.sa_attribution for the temporary-stopgap rationale.
mcp.add_middleware(ServiceAccountAttributionMiddleware())

# Resolves the request half of hdx_query_admin_comment once per MCP request; the
# queries a request issues read it from the context (HDX-12008).
mcp.add_middleware(RequestAttributionMiddleware())


async def _query_targets_summary_table(query: str) -> bool:
    """Return True if any table referenced in the query is a summary table.

    Fetches column metadata via DESCRIBE TABLE for each referenced table and
    checks for SummaryColumn instances.
    """
    try:
        parsed = sqlglot.parse_one(query, dialect="clickhouse")
    except sqlglot_errors.SqlglotError:
        return False
    for table_node in parsed.find_all(sqlglot_exp.Table):
        if not table_node.db or not table_node.name:
            continue
        try:
            columns = await _describe_columns(table_node.db, table_node.name)
            if any(isinstance(c, SummaryColumn) for c in columns):
                return True
        except Exception:
            logger.warning(
                "Could not describe columns for %s.%s during summary table check",
                table_node.db,
                table_node.name,
                exc_info=True,
            )
            continue
    return False


async def _describe_columns(database: str, table_name: str) -> list[ColumnType]:
    """Fetch and classify columns for a table via DESCRIBE TABLE.

    Uses DESCRIBE TABLE to get full AggregateFunction types.
    """
    if await _check_parameterized_query_support():
        query = "DESCRIBE TABLE {db:Identifier}.{table:Identifier}"
        query_params = {"db": database, "table": table_name}
    else:
        query = f"DESCRIBE TABLE `{database}`.`{table_name}`"
        query_params = None
    result = await execute_query(query, parameters=query_params)
    col_names = result["columns"]
    rows = [dict(zip(col_names, row)) for row in result["rows"]]
    return _enrich_column_metadata(rows)


@mcp.tool(
    annotations=ToolAnnotations(
        title="List Databases",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    )
)
async def list_databases() -> DatabaseList:
    """List available Hydrolix databases"""
    logger.info("Listing all databases")
    result = await execute_cmd("SHOW DATABASES")

    # Convert newline-separated string to list and trim whitespace
    if isinstance(result, str):
        databases = [db.strip() for db in result.strip().split("\n")]
    else:
        databases = [result]

    logger.info(f"Found {len(databases)} databases")
    return DatabaseList(databases=databases)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Get Table Info",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    )
)
async def get_table_info(database: str, table: str) -> Table:
    """Get detailed metadata for a specific table including columns and summary table detection.

    REQUIRED USAGE: Call this tool BEFORE querying ANY table to check if it's a summary
    table and get column metadata. This is mandatory to avoid query errors.

    This tool provides:
    - is_summary_table: Boolean indicating if table has pre-aggregated data
    - columns: List of column objects, each with a column_category field:
      - column_category='Column': plain dimension column
      - column_category='AliasColumn': non-aggregate ALIAS column, has default_expr
      - column_category='AggregateColumn': AggregateFunction/SimpleAggregateFunction type, has base_function and merge_function
      - column_category='SummaryColumn': ALIAS column that transitively depends on aggregates, has default_expr
    - summary_table_info: Human-readable description for summary tables
    - total_rows, total_bytes: Table statistics

    WORKFLOW for querying tables:
    1. Call get_table_info('database', 'table_name')
    2. Check is_summary_table field
    3. If is_summary_table=True:
       - Read column_category and merge_function for each column
       - Use merge_function to wrap aggregate columns in queries
       - Example: SELECT countMerge(`count(vendor_id)`) FROM table
    4. If is_summary_table=False:
       - Use standard SQL (SELECT count(*), sum(col), etc.)
    5. Execute query with run_select_query

    For summary tables, aggregate columns MUST be wrapped with their corresponding -Merge functions
    from the merge_function field. Querying without checking this metadata first will cause errors.
    """
    # Fetch table metadata (row counts, sizes, etc.)
    sql_fields_for_table: List[str] = Table.sql_fields()
    if await _check_parameterized_query_support():
        query = f"""
        SELECT {", ".join(sql_fields_for_table)}
        FROM system.tables
        WHERE database = {{db:String}} AND name = {{table:String}}"""
        query_params = {"db": database, "table": table}
    else:
        query = f"""
        SELECT {", ".join(sql_fields_for_table)}
        FROM system.tables
        WHERE database = {format_query_value(database)} AND name = {format_query_value(table)}"""
        query_params = None

    result = await execute_query(query, parameters=query_params)

    if not result["rows"]:
        raise ToolError(f"Table {database}.{table} not found")

    params_from_metadata_table = {
        k: v for k, v in zip(result["columns"], result["rows"][0]) if k in sql_fields_for_table
    }
    columns = await _describe_columns(database, table)
    usage_guide = summary_tips_for_columns(columns)
    return Table(
        **params_from_metadata_table,
        columns=columns,
        is_summary_table=any(isinstance(c, SummaryColumn) for c in columns),
        summary_table_info=usage_guide,
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="List Tables",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    )
)
async def list_tables(
    database: str, like: Optional[str] = None, not_like: Optional[str] = None
) -> TableList:
    """List all tables in a database for exploration and discovery.

    Use this tool to:
    - Discover what tables exist in a database
    - Filter tables by name pattern (like/not_like)
    - Get basic table metadata (name, engine, row counts, sizes, primary keys)

    Custom views are listed as their own rows named table#view. Query one as
    database.`table#view`, quoting the table and view together.

    Returns basic table information WITHOUT column details for performance.
    Tables are returned with empty columns lists and is_summary_table not set.

    IMPORTANT: Always call get_table_info(database, table) before querying a specific table.
    Column metadata (types, categories, merge functions) is required to build correct queries,
    especially for summary tables which need special -Merge function syntax.
    list_tables() is intentionally lightweight to avoid loading schema for all tables at once.
    """
    logger.info(f"Listing tables in database '{database}'")
    if await _check_parameterized_query_support():
        query = f"""
        SELECT {", ".join(Table.sql_fields())}
        FROM system.tables WHERE database = {{db:String}}"""
        query_params = {"db": database}
        if like:
            query += " AND name LIKE {like:String}"
            query_params["like"] = like
        if not_like:
            query += " AND name NOT LIKE {not_like:String}"
            query_params["not_like"] = not_like
    else:
        query = f"""
        SELECT {", ".join(Table.sql_fields())}
        FROM system.tables WHERE database = {format_query_value(database)}"""
        query_params = None
        if like:
            query += f" AND name LIKE {format_query_value(like)}"
        if not_like:
            query += f" AND name NOT LIKE {format_query_value(not_like)}"

    result = await execute_query(query, parameters=query_params)

    # Deserialize result as Table dataclass instances (without column metadata)
    tables = result_to_table(result["columns"], result["rows"])

    # DO NOT populate columns here - this makes list_tables() fast and token-efficient
    # LLM will call get_table_info() for specific tables when needed
    # This optimization reduces token usage by 90%+ for typical workflows

    logger.info(
        f"Found {len(tables)} tables (columns not populated - use get_table_info for schema)"
    )
    return TableList(tables=tables)


def _resolve_cell_limit(max_cells: Optional[int]) -> tuple[int, bool]:
    """Validate max_cells and resolve the effective cell limit and operator-cap flag."""
    if max_cells is not None and max_cells < 0:
        raise ToolError("max_cells must be 0 (to disable truncation) or a positive integer.")

    cell_limit = max_cells if max_cells is not None else HYDROLIX_CONFIG.max_result_cells

    upper_limit = HYDROLIX_CONFIG.max_result_cells_limit
    capped_by_operator = False
    if upper_limit > 0 and (cell_limit == 0 or cell_limit > upper_limit):
        cell_limit = upper_limit
        capped_by_operator = True

    return cell_limit, capped_by_operator


def _build_truncation_response(
    columns: list,
    rows: list,
    cell_limit: int,
    capped_by_operator: bool,
) -> RunSelectQueryResult:
    """Build the truncated response, logging the truncation event.

    Precondition: len(columns) > 0 (caller already guards this).
    """
    num_rows = len(rows)
    num_cols = len(columns)
    max_rows = cell_limit // num_cols
    total_cells = num_rows * num_cols

    logger.info(
        f"Truncating result from {num_rows} to {max_rows} rows "
        f"(cell limit: {cell_limit}, columns: {num_cols})"
    )

    if capped_by_operator:
        retrieve_more = (
            f"This limit is enforced by the server (max_cells capped at {cell_limit:,}). "
            f"Contact your administrator to adjust HYDROLIX_MAX_RESULT_CELLS_LIMIT, "
            f"or refine your query with LIMIT, WHERE filters, or GROUP BY."
        )
    else:
        retrieve_more = (
            "Consider refining your query with LIMIT, WHERE filters, or GROUP BY. "
            "To retrieve more data, call run_select_query with a larger max_cells value, "
            "up to the server's cap."
        )

    return RunSelectQueryResult(
        columns=columns,
        rows=coerce_rows(rows[:max_rows]),
        truncated=True,
        row_count=max_rows,
        total_row_count=num_rows,
        message=(
            f"Result truncated: showing {max_rows:,} of {num_rows:,} fetched rows "
            f"({num_cols} columns). "
            f"Exceeded the cell limit of {cell_limit:,} "
            f"({total_cells:,} cells in full result). "
            + (
                "Note: total_row_count reflects rows fetched from the server "
                "(capped at 100,000) — the actual table may contain more rows. "
                if num_rows >= 100_000
                else ""
            )
            + retrieve_more
        ),
    )


@mcp.tool(
    annotations=ToolAnnotations(
        title="Run SELECT Query",
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    )
)
async def run_select_query(
    query: str,
    purpose: str,
    max_cells: Optional[int] = None,
) -> RunSelectQueryResult:
    """Run a SELECT query in a Hydrolix time-series database using the Clickhouse SQL dialect.
    Queries run using this tool will timeout after 120 seconds.

    PURPOSE:

    `purpose` is required: one short sentence on why the query is being run (for example
    "top error codes in the last hour for the incident review"). It is recorded with the
    query so operators can see what an agent was doing.

    FULLY-QUALIFIED TABLE NAMES:

    Every table reference MUST be fully qualified as `database.table` (e.g. FROM
    my_db.my_table). The connection has no default database, so an unqualified table
    name will fail to resolve.

    VIEWS:

    A custom view is queried as project.`table#view`, with the table and view quoted
    together and the project outside the quotes (e.g. FROM my_db.`my_table#my_view`).
    An unquoted # starts a comment, so such a query is rejected.

    RESULT TRUNCATION:

    Query results are automatically truncated when the total cell count (rows * columns)
    exceeds the configured limit.

    Response shape:
        - Always present: columns, rows, truncated (bool), row_count
        - Only when truncated=true: total_row_count, message
        Note: total_row_count is the number of rows fetched from the server, which is
        capped at 100,000. The actual table may contain more rows than this value suggests.

    Note: if the cell limit is smaller than the number of columns, row_count will be 0 —
    in that case you must either refine the query (fewer columns, stricter filters) or
    increase max_cells.

    MANDATORY PRE-QUERY CHECK:

    Before running ANY query, call get_table_info(database, table_name) if you haven't already.
    Check is_summary_table and read column metadata (column_category, merge_function per column).
    If is_summary_table=True: follow summary_table_info from get_table_info response and rules below.
    If is_summary_table=False: use standard SQL (count, sum, avg, etc.).

    The primary key on tables queried this way is always a timestamp. Queries should include either
    a LIMIT clause or a filter based on the primary key as a performance guard to ensure they return
    in a reasonable amount of time. Queries should select specific fields and avoid the use of
    SELECT * to avoid performance issues. The performance guard used for the query should be clearly
    communicated with the user, and the user should be informed that the query may take a long time
    to run if the performance guard is not used. When choosing a performance guard, the user's
    preference should be requested and used if available. When using aggregations, the performance
    guard should take form of a primary key filter, or else the LIMIT should be applied in a
    subquery before applying the aggregations.

    When matching columns based on substrings, prefix or suffix matches should be used instead of
    full-text search whenever possible. When searching for substrings, the syntax `column LIKE
    '%suffix'` or `column LIKE 'prefix%'` should be used.

    SUMMARY TABLE RULES (if is_summary_table=True):

    Use column_category from get_table_info to determine column usage — do NOT infer from names.

    1. column_category='AggregateColumn': MUST be wrapped in its merge_function
       - Stores binary AggregateFunction state — direct SELECT causes deserialization errors
       - Use exact merge_function from column metadata (do NOT infer from column name)
       - count(vendor_id) → countMerge(`count(vendor_id)`), countIf(c) → countIfMerge(`countIf(c)`)
       - Always use backticks for column names with special characters

    2. column_category='SummaryColumn': select directly, no wrapping
       - ALIAS that wraps -Merge internally — NEVER wrap in sum()/count()/avg() (ILLEGAL_AGGREGATION)
       - Per-row value — for grand totals use the corresponding AggregateColumn + merge_function

    3. column_category='Column'/'AliasColumn': dimension columns, use as-is
       - Many have function-like names (e.g., `toStartOfMinute(dt)`) — LITERAL names, not expressions
       - WRONG: SELECT toStartOfMinute(dt)  RIGHT: SELECT `toStartOfMinute(dt)`
       - For time filters: use '2022-06-01' or '2022-06-01 00:00:00' — NOT partial '2022-06-01 00:00'
       - Use >= and < for ranges: WHERE col >= '2022-06-01' AND col < '2022-06-02'

    4. GROUP BY: required when SELECT mixes dimension columns with aggregates
       - Only Column/AliasColumn go in GROUP BY — never AggregateColumn or SummaryColumn

    5. NEVER use SELECT * on summary tables (causes deserialization errors)

    Summary table query patterns (after calling get_table_info first):

    Pattern 1: Aggregate entire table
    -- First: get_table_info('database', 'summary_table')
    -- Read column.merge_function for count(column_name) = "countMerge"
    SELECT countMerge(`count(column_name)`) as total FROM database.summary_table

    Pattern 2: Aggregate with grouping by dimension and optional time range filter
    -- First: get_table_info('database', 'summary_table')
    -- Read merge_function for each aggregate column
    SELECT `toStartOfMinute(datetime_field)` as time_bucket,
           countMerge(`count(column_name)`) as total,
           avgMerge(`avg(other_column)`) as avg_value
    FROM database.summary_table
    WHERE `toStartOfMinute(datetime_field)` >= '2022-06-01'
      AND `toStartOfMinute(datetime_field)` < '2022-06-02'
    GROUP BY `toStartOfMinute(datetime_field)`
    ORDER BY time_bucket DESC

    Pattern 3: Multiple aggregates (no dimensions, no GROUP BY)
    -- First: get_table_info('database', 'summary_table')
    SELECT countMerge(`count(column_name)`) as count_result,
           sumMerge(`sum(other_column)`) as sum_result
    FROM database.summary_table

    Pattern 4: Using column_category='SummaryColumn'
    -- First: get_table_info('database', 'summary_table')
    -- SummaryColumns are per-row values — use with GROUP BY to break down by dimension
    SELECT cdn, cnt_all, sum_bytes FROM database.summary_table GROUP BY cdn
    -- No -Merge needed, these are pre-defined aliases
    -- For a grand total across all rows, use AggregateColumn + merge_function instead:
    SELECT countMerge(`count()`) AS grand_total FROM database.summary_table

    Pattern 5: Using dimensions with function-like names (common pattern)
    -- First: get_table_info('database', 'summary_table')
    -- Dimension column named: toStartOfMinute(primary_datetime) — LITERAL name, not an expression
    -- WRONG: SELECT toStartOfMinute(primary_datetime) ... (tries to call function)
    -- RIGHT: Use the literal column name with backticks
    SELECT `toStartOfMinute(primary_datetime)` as time_bucket,
           countMerge(`count()`) as cnt,
           maxMerge(`max(value)`) as max_val
    FROM database.summary_table
    GROUP BY `toStartOfMinute(primary_datetime)`
    ORDER BY time_bucket DESC
    LIMIT 10

    Regular table examples (non-summary):

    Example query. Purpose: get logs from the `application.logs` table. Primary key: `timestamp`.
    Performance guard: 10 minute recency filter.

    `SELECT message, timestamp FROM application.logs WHERE timestamp > now() - INTERVAL 10 MINUTES`

    Example query. Purpose: get the median humidity from the `weather.measurements` table. Primary
    key: `date`. Performance guard: 1000 row limit, applied before aggregation.

     `SELECT median(humidity) FROM (SELECT humidity FROM weather.measurements LIMIT 1000)`

    Example query. Purpose: get the lowest temperature from the `weather.measurements` table over
    the last 10 years. Primary key: `date`. Performance guard: date range filter.

    `SELECT min(temperature) FROM weather.measurements WHERE date > now() - INTERVAL 10 YEARS`

    Example query. Purpose: get the app name with the most log messages from the `application.logs`
    table in the window between new year and valentine's day of 2024. Primary key: `timestamp`.
    Performance guard: date range filter.
     `SELECT app, count(*) FROM application.logs WHERE timestamp > '2024-01-01' AND timestamp < '2024-02-14' GROUP BY app ORDER BY count(*) DESC LIMIT 1`
    """
    # Checked on the raw text: normalizing and inject_limit both drop the #view comment.
    view_form = find_unquoted_view(query)
    if view_form is not None:
        raise ToolError(
            "An unquoted '#' after a table name starts a comment, so the view would be "
            f"ignored and the base table queried. Quote the table and view together: {view_form}"
        )

    # The driver appends its own FORMAT Native; a FORMAT clause the agent left in
    # would make two and fail the statement (ClickHouse code 62).
    normalized = normalize_statement(query)
    if normalized.format_removed:
        logger.info("run_select_query: removed a trailing FORMAT clause from the statement")
    query = normalized.sql

    cell_limit, capped_by_operator = _resolve_cell_limit(max_cells)

    # Rewrite the query to add a server-side LIMIT before hitting the DB, so we don't
    # materialise more rows than needed. inject_limit takes the min of any existing LIMIT
    # and our budget. We pass cell_limit as a loose upper bound on rows — the exact
    # column count is only known after execution, so we can't be precise here;
    # post-fetch cell-based truncation below handles the final slice.
    effective_query = inject_limit(query, cell_limit) if cell_limit > 0 else query

    logger.info(f"Executing SELECT query: {effective_query}")
    try:
        extra_settings: dict[str, Any] = {
            "hdx_query_timerange_required": HYDROLIX_CONFIG.query_timerange_required
        }
        if not await _query_targets_summary_table(query):
            extra_settings["hdx_query_max_timerange_sec"] = HYDROLIX_CONFIG.max_raw_timerange
        result = await execute_query(
            query=effective_query, extra_settings=extra_settings, comment=purpose
        )
    except ToolError:
        raise
    except Exception as e:
        logger.exception(f"Unexpected error in run_select_query: {str(e)}")
        raise ToolError(f"Unexpected error during query execution: {str(e)}")

    columns, rows = result["columns"], result["rows"]
    num_rows, num_cols = len(rows), len(columns)

    if cell_limit > 0 and num_cols > 0 and num_rows * num_cols > cell_limit:
        return _build_truncation_response(columns, rows, cell_limit, capped_by_operator)

    return RunSelectQueryResult(
        columns=columns,
        rows=coerce_rows(rows),
        truncated=False,
        row_count=num_rows,
    )
