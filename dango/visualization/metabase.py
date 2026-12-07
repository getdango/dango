"""dango/visualization/metabase.py

Creates and provisions "Data Pipeline Health" dashboard for monitoring data pipelines. Designed for demo projects and instant value demonstration.
"""

import logging
import secrets
import string
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
import yaml

from dango.security.metabase_config import (
    load_metabase_admin_credentials,
    update_metabase_metadata,
    write_metabase_metadata,
)
from dango.security.metabase_credentials import (
    MetabaseCredentialStore,
    MetabaseCredentialStoreError,
)
from dango.utils.atomic_files import write_text_atomic
from dango.utils.docker_hints import DOCKER_UNAVAILABLE_ERROR
from dango.visualization.metabase_connection_lock import apply_lock_catchup, locked_duckdb_details

logger = logging.getLogger(__name__)


# Dashboard SQL Queries
#
# These queries run against the `_dango_meta` schema of the DuckDB warehouse
# (sync_history, dbt_test_results, source_overview tables), NOT hardcoded
# constants. That schema is populated by
# `dango.utils.pipeline_health.materialize_pipeline_health()` — see that
# module's docstring for why materialization (rather than e.g. mounting the
# underlying JSON state files into Metabase's container) was chosen, and
# `dango/templates/docker-compose.yml.j2` for why the JSON files aren't
# directly reachable from Metabase in the first place (its container only
# mounts `./data:/data:ro`).
#
# 1.0.8-DASH-1: replaced the previous hardcoded placeholder SQL (health
# score always 100/"Excellent", tests always "All Tests Passing", etc. —
# see BUGS-FOUND.md's "Data Pipeline Health" entry) with the queries below.

DASHBOARD_QUERIES = {
    "source_overview": {
        "name": "Data Sources Overview",
        "description": "Overview of all configured data sources",
        "sql": """
        SELECT
            so.source_name,
            so.source_type,
            so.enabled,
            COALESCE(
                (
                    SELECT sh.status
                    FROM _dango_meta.sync_history sh
                    WHERE sh.source_name = so.source_name
                    ORDER BY sh.sync_timestamp DESC
                    LIMIT 1
                ),
                'never synced'
            ) AS status
        FROM _dango_meta.source_overview so
        ORDER BY so.source_name
        """,
        "visualization": "table",
    },
    "sync_history": {
        "name": "Sync History (Last 7 Days)",
        "description": "Source sync activity over the past week",
        "sql": """
        WITH sync_dates AS (
            SELECT
                date_trunc('day', CURRENT_DATE - INTERVAL (n) DAY) as sync_date
            FROM generate_series(0, 6) as t(n)
        )
        SELECT
            sd.sync_date::DATE as date,
            COUNT(sh.source_name) as syncs_completed
        FROM sync_dates sd
        LEFT JOIN _dango_meta.sync_history sh
            ON date_trunc('day', sh.sync_timestamp) = sd.sync_date
            AND sh.status = 'success'
        GROUP BY sd.sync_date
        ORDER BY sd.sync_date DESC
        """,
        "visualization": "line",
    },
    "data_freshness": {
        "name": "Data Freshness by Source",
        "description": "How recent is the data in each source",
        "sql": """
        SELECT
            so.source_name,
            (
                SELECT sh.rows_processed
                FROM _dango_meta.sync_history sh
                WHERE sh.source_name = so.source_name AND sh.status = 'success'
                ORDER BY sh.sync_timestamp DESC
                LIMIT 1
            ) AS last_sync_row_count,
            (
                SELECT MAX(sh2.sync_timestamp)
                FROM _dango_meta.sync_history sh2
                WHERE sh2.source_name = so.source_name AND sh2.status = 'success'
            ) AS last_updated
        FROM _dango_meta.source_overview so
        ORDER BY last_updated DESC NULLS LAST
        """,
        "visualization": "table",
    },
    "row_counts_trend": {
        "name": "Rows in Synced Tables by Day",
        "description": (
            "Size of the tables loaded that day, not rows added: each source's largest "
            "successful sync, summed across sources. 0 means no successful sync loaded rows."
        ),
        "sql": """
        -- sync_history.rows_processed is the number of rows held in the tables a sync
        -- loaded, not the rows that sync added. It must not be summed over syncs or
        -- over days: take the largest value per source per day, then add the sources.
        WITH dates AS (
            SELECT date_trunc('day', CURRENT_DATE - INTERVAL (n) DAY) as date
            FROM generate_series(0, 29) as t(n)
        ),
        source_days AS (
            SELECT
                date_trunc('day', sync_timestamp) as date,
                source_name,
                MAX(rows_processed) as source_rows
            FROM _dango_meta.sync_history
            WHERE status = 'success'
            GROUP BY 1, 2
        ),
        daily_rows AS (
            SELECT date, SUM(source_rows) as rows_that_day
            FROM source_days
            GROUP BY 1
        )
        SELECT
            d.date::DATE as date,
            COALESCE(dr.rows_that_day, 0) as rows_in_synced_tables
        FROM dates d
        LEFT JOIN daily_rows dr ON dr.date = d.date
        ORDER BY d.date
        """,
        "visualization": "area",
    },
    "dbt_test_results": {
        "name": "dbt Test Results",
        "description": "Data quality tests from dbt",
        "sql": """
        WITH latest_run AS (
            SELECT MAX(run_generated_at) as run_generated_at
            FROM _dango_meta.dbt_test_results
        ),
        latest_tests AS (
            SELECT dtr.*
            FROM _dango_meta.dbt_test_results dtr, latest_run lr
            WHERE dtr.run_generated_at = lr.run_generated_at
                AND dtr.passed IS NOT NULL  -- excludes skipped tests
        )
        SELECT
            CASE
                WHEN COUNT(*) = 0 THEN 'No tests run yet'
                WHEN SUM(CASE WHEN NOT passed THEN 1 ELSE 0 END) = 0 THEN 'All Tests Passing'
                ELSE 'Tests Failing'
            END as status,
            COALESCE(SUM(CASE WHEN NOT passed THEN 1 ELSE 0 END), 0) as failed_tests,
            COUNT(*) as total_tests
        FROM latest_tests
        """,
        "visualization": "scalar",
    },
    "pipeline_health_score": {
        "name": "Pipeline Health Score",
        "description": "Overall health of data pipeline (0-100)",
        "sql": """
        -- Health score definition: a 50/50 weighted average of
        --   (a) sync success rate — % of enabled sources whose most recent
        --       sync attempt succeeded (sources that have never synced are
        --       excluded from this rate, not counted as failures), and
        --   (b) dbt test pass rate — % of tests passing in the latest dbt run.
        -- If only one signal has data (e.g. sources synced but dbt has
        -- never run), that signal is used alone. If neither has data
        -- (fresh install), the score is 0 with an honest message instead of
        -- a fake "Excellent" — see BUGS-FOUND.md's "Data Pipeline Health"
        -- entry for why this matters.
        WITH sync_health AS (
            SELECT
                COUNT(*) as total_enabled,
                SUM(CASE WHEN latest_status = 'success' THEN 1 ELSE 0 END) as succeeded
            FROM (
                SELECT
                    so.source_name,
                    (
                        SELECT sh.status
                        FROM _dango_meta.sync_history sh
                        WHERE sh.source_name = so.source_name
                        ORDER BY sh.sync_timestamp DESC
                        LIMIT 1
                    ) as latest_status
                FROM _dango_meta.source_overview so
                WHERE so.enabled
            ) t
            WHERE latest_status IS NOT NULL
        ),
        test_health AS (
            SELECT
                COUNT(*) as total_tests,
                SUM(CASE WHEN passed THEN 1 ELSE 0 END) as passed_tests
            FROM _dango_meta.dbt_test_results dtr, (
                SELECT MAX(run_generated_at) as m FROM _dango_meta.dbt_test_results
            ) lr
            WHERE dtr.run_generated_at = lr.m AND dtr.passed IS NOT NULL
        )
        SELECT
            CASE
                WHEN sh.total_enabled = 0 AND th.total_tests = 0 THEN 0
                WHEN sh.total_enabled > 0 AND th.total_tests > 0 THEN
                    ROUND(
                        0.5 * (sh.succeeded::DOUBLE / sh.total_enabled) * 100
                        + 0.5 * (th.passed_tests::DOUBLE / th.total_tests) * 100
                    )
                WHEN sh.total_enabled > 0 THEN
                    ROUND((sh.succeeded::DOUBLE / sh.total_enabled) * 100)
                ELSE
                    ROUND((th.passed_tests::DOUBLE / th.total_tests) * 100)
            END as health_score,
            CASE
                WHEN sh.total_enabled = 0 AND th.total_tests = 0 THEN 'No data yet'
                WHEN sh.total_enabled = 0 OR sh.succeeded = sh.total_enabled THEN
                    CASE WHEN th.total_tests = 0 OR th.passed_tests = th.total_tests
                         THEN 'Excellent' ELSE 'Needs Attention' END
                WHEN (sh.succeeded::DOUBLE / sh.total_enabled) >= 0.8 THEN 'Good'
                ELSE 'Needs Attention'
            END as status,
            CASE
                WHEN sh.total_enabled = 0 AND th.total_tests = 0
                    THEN 'No sources have synced yet and no dbt tests have run'
                ELSE
                    COALESCE(sh.succeeded, 0) || '/' || COALESCE(sh.total_enabled, 0)
                    || ' sources synced successfully, '
                    || COALESCE(th.passed_tests, 0) || '/' || COALESCE(th.total_tests, 0)
                    || ' dbt tests passing'
            END as message
        FROM sync_health sh, test_health th
        """,
        "visualization": "gauge",
    },
}


def _metabase_login(
    session: requests.Session,
    metabase_url: str,
    email: str,
    password: str,
    timeout: int = 10,
) -> str | None:
    """POST /api/session and return the session id, or None if login failed (non-200).

    Shared by three of this module's simple (single-attempt) login call sites:
    ``MetabaseProvisioner.authenticate()``, ``sync_metabase_schema()``, and
    ``_apply_metabase_site_url_catchup()`` (added by 1.0.8-W's Site URL refresh — see
    there and ``_set_metabase_site_url()`` below). Does NOT raise — callers decide
    what a failed login means for their own contract (return False, swallow
    silently, etc). ``setup_metabase()`` has its own multi-path login/retry logic and
    does not use this helper — see BUGS-FOUND.md for why. ``set_metabase_telemetry()``
    also does its own inline login rather than using this helper, since it needs to
    distinguish a 401/403 (bad credentials) from other failures with a different
    user-facing error message.

    All four of the above (three real callers of this function, plus
    ``set_metabase_telemetry()``'s own inline copy) also independently repeat the
    "open .dango/metabase.yml, ``yaml.safe_load``, pull out ``admin.email``/
    ``admin.password``" step before calling this — a shape that's now been copied
    enough times that it's worth a shared loader, but each caller's error handling
    on top of that shape differs enough (raise vs. return False vs. swallow
    silently) that unifying it wasn't undertaken as part of this already-large PR;
    left as an explicit follow-up rather than fixed here or left unacknowledged.
    """
    response = session.post(
        f"{metabase_url}/api/session",
        json={"username": email, "password": password},
        timeout=timeout,
    )
    if response.status_code != 200:
        return None
    return response.json().get("id")


def _should_apply_local_site_url(project_root: Path, cloud_mode: bool) -> bool:
    """True only when the Site URL ``_set_metabase_site_url()`` computes
    (``http://localhost:{config.platform.port}/metabase/``) is actually correct
    for how this project is accessed.

    Two cases make it wrong, not just unhelpful — Site URL also governs
    Metabase's own password-reset/invite email links and other absolute URLs it
    generates, not just JS asset paths, so writing the wrong value is a real
    regression:

    - **Cloud deployments** — Caddy fronts Metabase there with the real public
      domain/HTTPS, not ``localhost:{port}``.
    - **Local shared-nginx-registered projects** — ``platform/local/network.py``'s
      shared nginx routing serves a registered project at its routing.json
      ``domain`` entry (``{project_name}.dango`` by default, or a custom domain),
      not ``localhost:{port}`` — *any* registration means this module's computed
      URL is wrong for that project, not just a non-default one. (An earlier
      version of this check compared the registered domain to
      ``f"{project_name}.dango"`` to detect a "custom" domain — but
      ``NetworkConfig.register_project()`` always registers under exactly that
      pattern for the current project name, so that comparison could never be
      true for the only real caller and silently never skipped anything. Fixed
      during review to treat any registration as disqualifying, regardless of
      what the domain string is.)

    This registration check is defense in depth rather than an active concern
    today: grepping the codebase confirmed ``NetworkConfig.register_project()``
    is currently only ever called from the ``dango rename`` CLI command,
    conditional on a routing.json entry that nothing else creates — there is no
    live registration path for a *fresh* project. A project actually using this
    feature already has the same JS-asset-path bug via a different Site URL
    mismatch (nothing set Site URL at all before this fix), so this check isn't
    closing a new gap for such projects — it's just making sure this PR doesn't
    start actively writing a wrong value where none was written before. Fully
    correct Site URL handling for locally-routed/custom-domain projects (e.g.
    writing ``http://{domain}/metabase/`` instead of skipping) is out of scope
    here.

    Fails open (returns True) if project name / routing lookup can't be
    completed, matching the common case (no registration exists) rather than
    silently disabling the fix for every project over an unrelated I/O hiccup.
    The failure is logged at debug level (not printed — this runs on every sync
    for a project that's never registered, so it must stay silent by default)
    so a persistent lookup failure (e.g. a corrupted ``~/.dango/routing.json``)
    is still traceable rather than invisibly swallowed.
    """
    if cloud_mode:
        return False
    try:
        # load_project_context() (not the full load_config()) is enough here —
        # only project.name is needed, and the full load also parses/validates
        # sources.yml for no benefit to this check. _set_metabase_site_url()
        # still does its own full load separately (it needs platform.port, a
        # different section of project.yml) — this doesn't eliminate that
        # second parse, just avoids a third, heavier one here.
        from dango.config import ConfigLoader
        from dango.platform.local.network import NetworkConfig

        project_name = ConfigLoader(project_root).load_project_context().name
        if NetworkConfig().get_project_info(project_name) is not None:
            return False
    except Exception as e:  # noqa: BLE001
        logger.debug(f"should_apply_local_site_url_check_failed: {e}")
    return True


def _safe_print(msg: str) -> None:
    """print() that can't itself violate a caller's "never raises" contract.

    A non-UTF-8 stdout (rare, but real: some CI runners, some Windows consoles)
    could otherwise turn a ``UnicodeEncodeError`` on one of ``_set_metabase_site_url()``'s
    own status glyphs (✓/⚠) into an uncaught exception escaping from what's supposed to
    be a best-effort, print-only status line — its plain ``print()`` fallback branch
    wasn't itself protected. Scoped to this PR's own new print calls only: the dozen-plus
    pre-existing ✓/⚠/✗ prints elsewhere in this module (``setup_metabase()``, etc.) are a
    pre-existing, unrelated risk this function does not attempt to cover.
    """
    try:
        print(msg)
    except Exception:  # noqa: BLE001
        try:
            print(msg.encode("ascii", "replace").decode("ascii"))
        except Exception:  # noqa: BLE001
            pass


def _set_metabase_site_url(
    session: requests.Session,
    metabase_url: str,
    headers: dict[str, str],
    project_root: Path,
) -> bool:
    """PUT /api/setting/site-url so the local /metabase/ proxy serves correctly-pathed
    JS assets — Metabase computes chunk-loading URLs from this setting, and the local
    proxy (metabase_proxy.py) does not rewrite response bodies to compensate.

    Shared by setup_metabase() (once, at initial setup) and refresh_metabase_connection()
    (a one-time catch-up on the first post-upgrade sync — see the "site_url_set" marker
    handling there — for a project whose .dango/metabase.yml was created before this fix
    shipped). The PUT is idempotent — setting the same value repeatedly is harmless — but
    callers should still gate on `_should_apply_local_site_url()` first: this function
    always computes a plain ``localhost:{port}`` URL and has no way to know if that's
    wrong for a cloud/custom-domain project. Never raises; failure is printed as a
    warning only.

    Returns:
        True if the PUT succeeded (2xx — Metabase's setting-PUT endpoints return 204 No
        Content on success, not 200; see the sibling anon-tracking-enabled PUT above,
        which already relies on this via raise_for_status()), False otherwise (including
        on any exception). Callers use this to decide whether it's safe to persist a
        "site_url_set" marker.
    """
    try:
        from dango.config import ConfigLoader

        config = ConfigLoader(project_root).load_config()
        web_port = config.platform.port
        site_url = f"http://localhost:{web_port}/metabase/"
        site_url_resp = session.put(
            f"{metabase_url}/api/setting/site-url",
            headers=headers,
            json={"value": site_url},
            timeout=10,
        )
        if site_url_resp.ok:
            _safe_print(f"  ✓ Metabase Site URL set to {site_url}")
            return True
        _safe_print(f"  ⚠ Could not set Metabase Site URL: {site_url_resp.status_code}")
        return False
    except Exception as e:  # noqa: BLE001
        _safe_print(f"  ⚠ Could not set Metabase Site URL: {e}")
        return False


def _apply_metabase_site_url_catchup(
    session: requests.Session,
    metabase_url: str,
    project_root: Path,
    session_id: str | None = None,
) -> None:
    """One-time catch-up for refresh_metabase_connection(): apply the Site URL fix to
    a project whose .dango/metabase.yml was created before this fix shipped —
    setup_metabase() only runs once per project and won't retroactively fix those.

    ``session_id``: an optional already-authenticated Metabase session token
    (1.0.8-Q17). When the caller already has a valid token from its own recent
    login (e.g. ``refresh_metabase_connection()``'s post-restart login), pass it
    here to skip this function's own ``_metabase_login()`` call — Metabase auth
    is header-based (``X-Metabase-Session``), not cookie-based, so the same token
    is valid for both requests regardless of which ``requests.Session`` object
    makes them. Falls back to logging in itself when ``None`` (or falsy), so this
    function remains standalone-callable exactly as before.

    Deliberately checks the "site_url_set" marker in metabase.yml (one cheap file
    read) *before* calling `_should_apply_local_site_url()`, which does heavier I/O
    (project.yml reparse + pydantic validation, a `NetworkConfig()` construction that
    touches ``~/.dango/``). Once a project is caught up, every subsequent sync pays for
    a single open()+yaml.safe_load() here and nothing else — not a repeated
    config/routing reparse forever, which an earlier ordering of these checks did.

    Two known, accepted asymmetries from that marker design, left as-is rather than
    fixed here (fixing either would mean re-doing the "one-time" work this ordering
    exists to avoid):

    - **Cloud/registered projects never get the "one-time" savings.**
      `_should_apply_local_site_url()` returning False means the marker is never
      written, so those projects *do* re-pay the project.yml/routing.json check on
      every sync, indefinitely. This is intentional, not an oversight: it's what lets
      a project whose topology later becomes plain-local (e.g. cloud deployment torn
      down) get caught up automatically on a later sync, instead of being stuck
      un-appliable forever. The cost is bounded to local file I/O (no network calls),
      not the ~20s login+PUT budget.
    - **The reverse direction has no correction path.** Once a project's marker is
      True, it's never re-validated — a project that becomes cloud/registered *after*
      already being marked keeps serving its earlier `localhost:{port}` Site URL
      indefinitely, with no automatic re-check. In the current codebase this is a
      narrow gap in practice: the only live path to local registration
      (`dango rename`, see `_should_apply_local_site_url()`) only *updates* an
      existing routing.json entry, it doesn't *create* one, so a project can't newly
      become registered without already having been registered (itself requiring a
      path this codebase doesn't currently expose either). Part of the same
      already-disclosed "local custom-domain Site URL handling is out of scope"
      follow-up gap, not a new one.

    Never raises: the whole body is wrapped in its own try/except, so this
    guarantee is self-contained rather than depending on the caller.
    refresh_metabase_connection() also wraps this call as defense in depth, not
    because this function relies on that wrapping to keep its own contract.
    """
    creds_file = project_root / ".dango" / "metabase.yml"
    if not creds_file.exists():
        return
    try:
        with open(creds_file, encoding="utf-8") as f:
            creds = yaml.safe_load(f) or {}
        if creds.get("site_url_set"):
            return

        from dango.config.helpers import is_cloud_mode

        if not _should_apply_local_site_url(project_root, is_cloud_mode(project_root)):
            return

        if not session_id:
            admin_credentials = load_metabase_admin_credentials(project_root)
            if admin_credentials is None:
                return
            email, password = admin_credentials
            session_id = _metabase_login(session, metabase_url, email, password)
        if not session_id:
            return

        applied = _set_metabase_site_url(
            session, metabase_url, {"X-Metabase-Session": session_id}, project_root
        )
        if applied:
            creds["site_url_set"] = True
            # Atomic (temporary file, then replace): a cut-off write must not leave an empty file
            update_metabase_metadata(project_root, creds)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"metabase_site_url_catchup_failed: {e}")


def _wait_for_metabase_log_ready(
    container_name: str,
    since: str,
    max_wait_seconds: int = 90,
    poll_interval: int = 2,
    project_root: Path | None = None,
) -> bool:
    """Poll ``docker logs <container_name> --since <since>`` for Metabase's own
    startup-complete banner line, instead of attempting a real login -- see
    ``refresh_metabase_connection()``'s call site for the restart-readiness race
    this closes (1.0.8-Q11/Q14/Q16 all tried a login-based version of this and
    either failed to close the race or tripped Metabase's own login-throttle
    lockout; see BUGS-FOUND.md). Metabase logs exactly one line, at real startup
    completion, that has nothing to do with auth:

        INFO core.core :: Metabase Initialization COMPLETE in X.Xs (JVM uptime: Y.Ys)

    Reading container logs costs Metabase nothing server-side and cannot trip any
    request-rate-based protection, unlike a login attempt -- so this can be polled
    as long and as often as needed without the tradeoffs every prior version of
    this function had to balance.

    Confirmed live (2026-09-15, against `beta-1`'s real container,
    `docker logs dango-59f02899-metabase-1`, read-only -- no restart/interference):
    the line is written to the container's **stdout**, never stderr (stdout capture
    had 20 matches; an isolated stderr-only capture of the full log had 0 lines at
    all). Checked here regardless, since Metabase's own logging config isn't a
    contract Dango controls and could change between versions.

    ``since`` MUST be captured (e.g. via ``datetime.now(timezone.utc).isoformat()``)
    immediately before the ``docker restart`` call this is polling for -- without
    it, a stale "Initialization COMPLETE" line from a PRIOR boot still sitting in
    the container's log buffer would cause an instant false-positive.

    Never raises. Returns False (not an exception) on any subprocess failure
    (docker not available, container gone, timeout) -- callers treat this the same
    as "readiness not confirmed" and fall back accordingly, matching this module's
    existing best-effort contract for restart-readiness checks.
    """
    from dango.platform import compose_exec

    deadline = time.monotonic() + max_wait_seconds
    while time.monotonic() < deadline:
        try:
            if compose_exec.uses_helper():  # server: the root-owned helper reads the logs
                result = compose_exec.run_compose(
                    project_root or Path.cwd(),
                    "logs",
                    "metabase",
                    "--since",
                    since,
                    timeout=5,
                    text=True,
                )
            else:
                result = subprocess.run(
                    ["docker", "logs", "--since", since, container_name],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    encoding="utf-8",
                    errors="replace",
                )
            if "Metabase Initialization COMPLETE" in result.stdout:
                return True
            if "Metabase Initialization COMPLETE" in result.stderr:
                return True
        except (
            subprocess.SubprocessError,
            OSError,
            compose_exec.ComposeBusy,
            compose_exec.ComposeInterrupted,
        ):
            pass
        time.sleep(poll_interval)

    return False


class MetabaseProvisioner:
    """
    Provisions Metabase dashboards via API

    Creates "Data Pipeline Health" dashboard with:
    - Source sync status and activity
    - Data freshness indicators
    - Row count trends
    - dbt test results
    - Overall pipeline health score
    """

    def __init__(
        self,
        metabase_url: str = "http://localhost:3000",
        username: str = "",
        password: str = "",
    ):
        """
        Initialize Metabase provisioner

        Args:
            metabase_url: Metabase instance URL
            username: Admin username. Defaults to "" — real callers must supply this
                explicitly; it previously defaulted to "admin@example.com", a
                hardcoded-credential-shaped trap for any future caller (see
                1.0.8-BUGS-FOUND.md)
            password: Admin password. Defaults to "", same reasoning as username
        """
        self.metabase_url = metabase_url.rstrip("/")
        self.username = username
        self.password = password
        self.session_token = None
        self.session = requests.Session()

    def authenticate(self) -> bool:
        """
        Authenticate with Metabase API

        Returns:
            True if authentication successful
        """
        try:
            self.session_token = _metabase_login(
                self.session, self.metabase_url, self.username, self.password
            )
            return bool(self.session_token)

        except Exception as e:
            print(f"Authentication failed: {e}")
            return False

    def get_database_id(self, database_name: str = "DuckDB") -> int | None:
        """
        Get database ID from Metabase

        Args:
            database_name: Name of database

        Returns:
            Database ID or None
        """
        if not self.session_token:
            return None

        try:
            headers = {"X-Metabase-Session": self.session_token}
            response = self.session.get(
                f"{self.metabase_url}/api/database", headers=headers, timeout=10
            )

            if response.status_code == 200:
                databases = response.json().get("data", [])
                for db in databases:
                    if database_name.lower() in db.get("name", "").lower():
                        return db.get("id")

        except Exception as e:
            print(f"Failed to get database ID: {e}")

        return None

    def create_card(
        self, query_key: str, database_id: int, collection_id: int | None = None
    ) -> int | None:
        """
        Create a Metabase card (question) from query definition

        Args:
            query_key: Key in DASHBOARD_QUERIES
            database_id: Metabase database ID
            collection_id: Optional collection ID

        Returns:
            Card ID or None
        """
        if not self.session_token or query_key not in DASHBOARD_QUERIES:
            return None

        query_def = DASHBOARD_QUERIES[query_key]

        card_data = {
            "name": query_def["name"],
            "description": query_def["description"],
            "dataset_query": {
                "type": "native",
                "native": {"query": query_def["sql"]},
                "database": database_id,
            },
            "display": query_def["visualization"],
            "visualization_settings": {},
        }

        if collection_id:
            card_data["collection_id"] = collection_id

        try:
            headers = {"X-Metabase-Session": self.session_token}
            response = self.session.post(
                f"{self.metabase_url}/api/card", headers=headers, json=card_data, timeout=10
            )

            if response.status_code == 200:
                return response.json().get("id")

        except Exception as e:
            print(f"Failed to create card '{query_def['name']}': {e}")

        return None

    def create_dashboard(
        self,
        name: str = "Data Pipeline Health",
        description: str = "Monitor your data pipeline health and sync status",
    ) -> int | None:
        """
        Create empty dashboard

        Args:
            name: Dashboard name
            description: Dashboard description

        Returns:
            Dashboard ID or None
        """
        if not self.session_token:
            return None

        dashboard_data = {"name": name, "description": description}

        try:
            headers = {"X-Metabase-Session": self.session_token}
            response = self.session.post(
                f"{self.metabase_url}/api/dashboard",
                headers=headers,
                json=dashboard_data,
                timeout=10,
            )

            if response.status_code == 200:
                return response.json().get("id")

        except Exception as e:
            print(f"Failed to create dashboard: {e}")

        return None

    def set_dashboard_cards(
        self,
        dashboard_id: int,
        cards: list[dict[str, Any]],
    ) -> bool:
        """
        Attach a set of cards to a dashboard in a single call.

        Metabase 0.62 removed `POST /api/dashboard/:id/cards` (it now 404s).
        Cards are attached via `PUT /api/dashboard/:id` with a full
        `dashcards` array instead -- Metabase replaces the dashboard's whole
        card layout on each PUT, so all cards must be sent together. Each
        new dashcard needs a unique negative placeholder `id`.

        Args:
            dashboard_id: Dashboard ID
            cards: List of dicts, each with card_id, row, col, size_x, size_y

        Returns:
            True if successful

        Raises:
            RuntimeError: if the Metabase API call fails. Raised (rather
                than silently returning False) so a future Metabase API
                change can't hide the same way this one did -- cards
                silently failing to attach while the dashboard reported
                success with zero cards.
        """
        if not self.session_token:
            return False

        dashcards = [
            {
                "id": -(i + 1),  # negative placeholder id required for new dashcards
                "card_id": card["card_id"],
                "row": card["row"],
                "col": card["col"],
                "size_x": card["size_x"],
                "size_y": card["size_y"],
            }
            for i, card in enumerate(cards)
        ]

        headers = {"X-Metabase-Session": self.session_token}
        try:
            response = self.session.put(
                f"{self.metabase_url}/api/dashboard/{dashboard_id}",
                headers=headers,
                json={"dashcards": dashcards},
                timeout=10,
            )
        except Exception as e:
            raise RuntimeError(f"Failed to attach cards to dashboard {dashboard_id}: {e}") from e

        if response.status_code != 200:
            raise RuntimeError(
                f"Failed to attach cards to dashboard {dashboard_id}: "
                f"{response.status_code} {response.text[:500]}"
            )

        return True

    def provision_pipeline_health_dashboard(self, database_id: int | None = None) -> dict[str, Any]:
        """
        Provision complete Data Pipeline Health dashboard

        Args:
            database_id: Known Metabase database ID to use directly, bypassing
                the name-search fallback below. `setup_metabase()` names the
                DuckDB connection ``f"{org_name} Analytics"`` and persists its
                ID in ``.dango/metabase.yml`` — passing that ID here avoids
                relying on `get_database_id()`'s default `"DuckDB"` substring
                search, which never matches that naming convention (found
                2026-09-04: every real project's database name is
                "<org> Analytics", never containing the literal word
                "DuckDB", so the search always failed).

        Returns:
            Summary of provisioning results
        """
        summary = {
            "success": False,
            "dashboard_id": None,
            "dashboard_url": None,
            "cards_created": [],
            "errors": [],
        }

        # Authenticate
        if not self.authenticate():
            summary["errors"].append("Authentication failed")
            return summary

        # Get database ID: prefer the caller-supplied known ID; fall back to
        # the name-search only when no ID was supplied (e.g. a caller that
        # doesn't have access to .dango/metabase.yml).
        if database_id is None:
            database_id = self.get_database_id()
        if not database_id:
            summary["errors"].append("DuckDB database not found in Metabase")
            return summary

        # Create dashboard
        dashboard_id = self.create_dashboard()
        if not dashboard_id:
            summary["errors"].append("Failed to create dashboard")
            return summary

        summary["dashboard_id"] = dashboard_id
        summary["dashboard_url"] = f"{self.metabase_url}/dashboard/{dashboard_id}"

        # Create and add cards in organized layout
        card_layout = [
            # Row 0: Header cards
            ("pipeline_health_score", 0, 0, 6, 4),  # Top left: Health score
            ("dbt_test_results", 0, 6, 6, 4),  # Top middle: Test results
            ("source_overview", 0, 12, 6, 4),  # Top right: Source overview
            # Row 1: Trends
            ("sync_history", 4, 0, 9, 6),  # Left: Sync history chart
            ("row_counts_trend", 4, 9, 9, 6),  # Right: Row counts chart
            # Row 2: Details
            ("data_freshness", 10, 0, 18, 4),  # Full width: Freshness table
        ]

        created_cards: list[dict[str, Any]] = []
        for query_key, row, col, size_x, size_y in card_layout:
            card_id = self.create_card(query_key, database_id)
            if card_id:
                created_cards.append(
                    {
                        "query_key": query_key,
                        "card_id": card_id,
                        "row": row,
                        "col": col,
                        "size_x": size_x,
                        "size_y": size_y,
                    }
                )
            else:
                summary["errors"].append(f"Failed to create card: {query_key}")

        # Attach all successfully-created cards to the dashboard in one call
        # (Metabase's PUT /api/dashboard/:id replaces the whole dashcards
        # array, so this can't be done incrementally per card).
        if created_cards:
            try:
                self.set_dashboard_cards(dashboard_id, created_cards)
                summary["cards_created"] = [
                    {"name": DASHBOARD_QUERIES[c["query_key"]]["name"], "card_id": c["card_id"]}
                    for c in created_cards
                ]
            except RuntimeError as e:
                summary["errors"].append(str(e))

        summary["success"] = len(summary["cards_created"]) > 0

        return summary


def provision_dashboard(
    metabase_url: str = "http://localhost:3000",
    *,
    username: str,
    password: str,
    database_id: int | None = None,
) -> dict[str, Any]:
    """
    Convenience function to provision Data Pipeline Health dashboard

    Args:
        metabase_url: Metabase instance URL
        username: Admin username
        password: Admin password
        database_id: Known Metabase database ID — see
            `MetabaseProvisioner.provision_pipeline_health_dashboard`'s docstring
            for why this should be supplied whenever the caller has it
            (e.g. from `.dango/metabase.yml`).

    Returns:
        Provisioning summary
    """
    provisioner = MetabaseProvisioner(metabase_url, username=username, password=password)
    return provisioner.provision_pipeline_health_dashboard(database_id=database_id)


def generate_secure_password(length: int = 20) -> str:
    """Generate a secure random password"""
    alphabet = string.ascii_letters + string.digits + string.punctuation
    return "".join(secrets.choice(alphabet) for _ in range(length))


def wait_for_metabase_ready(metabase_url: str = "http://localhost:3000", timeout: int = 60) -> bool:
    """
    Wait for Metabase to be ready

    Args:
        metabase_url: Metabase URL
        timeout: Timeout in seconds

    Returns:
        True if ready, False if timeout
    """
    session = requests.Session()
    start_time = time.time()
    while time.time() - start_time < timeout:
        try:
            response = session.get(f"{metabase_url}/api/health", timeout=5)
            if response.status_code == 200:
                return True
        except Exception:
            logger.debug("metabase_health_poll_error", exc_info=True)
        time.sleep(2)
    return False


def hide_internal_tables(metabase_url: str, headers: dict[str, str], db_id: int) -> dict[str, Any]:
    """
    Hide internal tables from Metabase UI (raw_* schemas, _dlt_* tables).

    Uses Metabase's PUT /api/table/:id with visibility_type="technical"
    to hide tables from normal users while keeping them accessible for advanced queries.

    Args:
        metabase_url: Metabase URL
        headers: Request headers with session token
        db_id: Database ID in Metabase

    Returns:
        Summary of hidden tables
    """
    result = {"hidden_count": 0, "errors": []}
    session = requests.Session()

    try:
        # First, trigger a sync to ensure tables are discovered
        session.post(
            f"{metabase_url}/api/database/{db_id}/sync_schema", headers=headers, timeout=10
        )

        # Wait briefly for sync to start discovering tables
        time.sleep(3)

        # Get all tables from this database
        metadata_response = session.get(
            f"{metabase_url}/api/database/{db_id}/metadata", headers=headers, timeout=30
        )

        if metadata_response.status_code != 200:
            result["errors"].append(
                f"Could not get database metadata: {metadata_response.status_code}"
            )
            return result

        metadata = metadata_response.json()
        tables = metadata.get("tables", [])

        # Hide tables from raw_* schemas or internal dlt tables
        for table in tables:
            table_id = table.get("id")
            table_name = table.get("name", "")
            schema = table.get("schema", "")

            # Skip if already hidden
            if table.get("visibility_type") in ("hidden", "technical"):
                continue

            # Hide if: raw_* schema, _dlt_* table, or metadata tables
            should_hide = (
                schema.startswith("raw_")
                or table_name.startswith("_dlt_")
                or table_name in ("spreadsheet", "spreadsheet_info")
                or schema == "main"  # main schema has dlt internal tables
            )

            if should_hide:
                try:
                    hide_response = session.put(
                        f"{metabase_url}/api/table/{table_id}",
                        headers=headers,
                        json={"visibility_type": "technical"},
                        timeout=10,
                    )
                    if hide_response.status_code == 200:
                        result["hidden_count"] += 1
                except Exception as e:
                    result["errors"].append(f"Failed to hide {schema}.{table_name}: {e}")

    except Exception as e:
        result["errors"].append(f"Error hiding tables: {e}")

    return result


_NO_ADMIN_ACCESS_ERROR = (
    "Metabase already has an administrator account that Dango cannot sign in to. "
    'Nothing was deleted. Run "dango start" again; if this persists run '
    '"dango metabase repair-admin".'
)


def setup_metabase(
    project_root: Path,
    project_name: str,
    admin_email: str,
    organization: str | None = None,
    metabase_url: str = "http://localhost:3000",
    cloud_mode: bool = False,
) -> dict[str, Any]:
    """
    Auto-setup Metabase on first start

    Creates admin user, connects DuckDB, hides H2, stores credentials.

    Args:
        project_root: Path to Dango project root
        project_name: Project name
        organization: Organization name (optional)
        metabase_url: Metabase URL
        cloud_mode: When True, generate a random admin password instead
            of the default local password. SSO session bridging handles
            user-facing access, so the random password is invisible.
        admin_email: Email address for the Metabase admin user.
            Resolved by caller from DANGO_ADMIN_EMAIL env var or auth DB.

    Returns:
        Setup summary with credentials
    """
    summary = {
        "success": False,
        "admin_created": False,
        "duckdb_connected": False,
        "h2_hidden": False,
        "credentials_saved": False,
        "errors": [],
    }

    metabase_url = metabase_url.rstrip("/")
    project_root / "data" / "warehouse.duckdb"
    credentials_file = project_root / ".dango" / "metabase.yml"
    session = requests.Session()

    # Check if already setup
    if credentials_file.exists():
        summary["errors"].append("Metabase already configured (credentials file exists)")
        return summary

    from dango.platform.docker import get_compose_project_name

    compose_name = get_compose_project_name(project_root)
    container_name = f"{compose_name}-metabase-1"

    # Wait for Metabase to be ready (longer timeout for cloud cold start).
    # Try the log-line-based check first (Q17's proven mechanism -- confirms
    # Metabase's own internal claim of readiness, not just that the container
    # is listening, and reading container logs is cheap enough it can't trip
    # any request-rate protection). Falls back to the original /api/health
    # poll, same budget, only if the log-based check doesn't confirm
    # readiness -- e.g. a Metabase version that logs the line differently, or
    # a docker-logs failure for an unrelated reason -- so this never
    # regresses below the previous behavior.
    #
    # Local-mode timeout (200s) is derived from 3 live cold-start
    # measurements (1.0.8-AG, 2026-09-18), not a guess: wall-clock elapsed
    # from this same `since` capture point to Metabase's "Initialization
    # COMPLETE ... (JVM uptime: Y.Ys)" log line was 127.8s / 94.5s / 82.2s
    # across 3 fresh cold starts (real Docker containers, real scratch
    # projects) -- max 127.8s, ~1.5x variance across just 3 samples on one
    # machine. 200s gives ~57% margin over the observed max while staying
    # well under the untouched 300s cloud-mode budget.
    ready_timeout = 300 if cloud_mode else 200
    since = datetime.now(timezone.utc).isoformat()
    print("  ⏳ Waiting for Metabase to be ready...")
    if not (
        _wait_for_metabase_log_ready(
            container_name, since, max_wait_seconds=ready_timeout, project_root=project_root
        )
        or wait_for_metabase_ready(metabase_url, timeout=ready_timeout)
    ):
        summary["errors"].append(f"Metabase not ready after {ready_timeout} seconds")
        return summary

    print("  ✓ Metabase is ready")

    try:
        # Get setup token
        response = session.get(f"{metabase_url}/api/session/properties", timeout=10)
        if response.status_code != 200:
            summary["errors"].append("Could not get setup token")
            return summary

        properties = response.json()
        setup_token = properties.get("setup-token")

        import secrets as _secrets

        credential_store = MetabaseCredentialStore(project_root)
        admin_password = _secrets.token_urlsafe(32)
        org_name = organization or project_name
        pending_staged = False

        if not setup_token:
            # Metabase already has admin user (likely from previous init with same volume)
            # A previous first-time setup may have created the remote user and
            # then stopped before metadata was written.  Its pending candidate
            # is the only safe credential to try: generating a replacement or
            # resetting the volume would destroy that recoverable state.
            pending_password = credential_store.load_pending()
            if pending_password is not None:
                admin_password = pending_password
                pending_staged = True
                print("  ⚠ Recovering interrupted Metabase setup")
                try:
                    login_response = session.post(
                        f"{metabase_url}/api/session",
                        json={"username": admin_email, "password": admin_password},
                        timeout=10,
                    )
                except Exception as e:
                    summary["errors"].append(
                        f"Could not verify pending Metabase setup credential: {e}"
                    )
                    return summary

                if login_response.status_code != 200:
                    summary["errors"].append(
                        "Pending Metabase setup credential was not accepted. "
                        "The recovery candidate was retained; retry without resetting the volume."
                    )
                    return summary

                session_token = login_response.json().get("id")
                if not session_token:
                    summary["errors"].append(
                        "Pending Metabase setup credential did not return a session. "
                        "The recovery candidate was retained; retry without resetting the volume."
                    )
                    return summary

                print("  ✓ Recovered pending Metabase setup credential")
                summary["admin_created"] = True
                headers = {"X-Metabase-Session": session_token}

            else:
                # Retain the existing initialized-volume/reset behavior when
                # there is no protected recovery candidate.
                #
                # A first setup that stopped after the verified password became active but
                # before metabase.yml was written has no candidate left, only the active
                # credential. Try that one (a freshly generated password cannot be the
                # administrator's): the rest of setup then finishes the interrupted save.
                try:
                    saved_password = credential_store.load()
                except (MetabaseCredentialStoreError, OSError):  # unreadable store: old path
                    saved_password = None
                if isinstance(saved_password, str) and saved_password:
                    admin_password = saved_password
                    print("  ⚠ Metabase already initialized, trying the saved admin credential")
                else:
                    print("  ⚠ Metabase already initialized, using default credentials")

                # Try to login with default credentials to verify they work
                try:
                    login_response = session.post(
                        f"{metabase_url}/api/session",
                        json={"username": admin_email, "password": admin_password},
                        timeout=10,
                    )

                    if login_response.status_code == 200:
                        session_token = login_response.json().get("id")
                        print(
                            "  ✓ Signed in to the existing Metabase with the saved admin credential"
                            if admin_password == saved_password
                            else "  ✓ Login successful with default credentials"
                        )

                        summary["admin_created"] = True  # Already existed

                        # Set headers for DuckDB connection below
                        headers = {"X-Metabase-Session": session_token}
                        # Credentials will be saved at the end with DuckDB info

                    else:
                        summary["errors"].append(_NO_ADMIN_ACCESS_ERROR)
                        return summary

                except Exception as e:
                    summary["errors"].append(f"Could not login to existing Metabase: {e}")
                    return summary

        if setup_token:
            # Persist the candidate before Metabase creates or accepts it.  A
            # process stop after /api/setup can then recover without resetting
            # the volume or writing a plaintext project-local password.
            try:
                credential_store.save_pending(admin_password)
                pending_staged = True
            except Exception as e:
                summary["errors"].append(
                    f"Could not protect Metabase setup credential before setup: {e}"
                )
                return summary

            # Fresh Metabase - create admin user with default credentials
            setup_data = {
                "token": setup_token,
                "user": {
                    "first_name": "Admin",
                    "last_name": "User",
                    "email": admin_email,
                    "password": admin_password,
                    "site_name": f"{org_name} Analytics",
                },
                "database": None,  # We'll add DuckDB separately
                "prefs": {
                    "site_name": f"{org_name} Analytics",
                    # Off unless the `dango init` prompt recorded an explicit "yes"
                    "allow_tracking": get_metabase_telemetry_intent(project_root),
                },
            }

            response = session.post(f"{metabase_url}/api/setup", json=setup_data, timeout=30)

            if response.status_code != 200:
                # Check if user already exists - fall back to login
                if "user currently exists" in response.text or "first user" in response.text:
                    print("  ⚠ User already exists, attempting login with default credentials...")
                    login_response = session.post(
                        f"{metabase_url}/api/session",
                        json={"username": admin_email, "password": admin_password},
                        timeout=10,
                    )

                    if login_response.status_code == 200:
                        session_token = login_response.json().get("id")
                        print("  ✓ Login successful with default credentials")
                        summary["admin_created"] = True
                        headers = {"X-Metabase-Session": session_token}
                    else:
                        try:
                            credential_store.discard_pending()
                        except Exception:  # noqa: BLE001 - preserve original setup failure
                            pass
                        summary["errors"].append(
                            f"Failed to create admin user: {response.text}\n"
                            f"{_NO_ADMIN_ACCESS_ERROR}"
                        )
                        return summary
                else:
                    try:
                        credential_store.discard_pending()
                    except Exception:  # noqa: BLE001 - preserve original setup failure
                        pass
                    summary["errors"].append(f"Failed to create admin user: {response.text}")
                    return summary
            else:
                summary["admin_created"] = True
                print(f"  ✓ Created admin user: {admin_email}")

                # Login to get session token
                login_response = session.post(
                    f"{metabase_url}/api/session",
                    json={"username": admin_email, "password": admin_password},
                    timeout=10,
                )

                if login_response.status_code != 200:
                    summary["errors"].append("Could not login after creating admin")
                    return summary

                session_token = login_response.json().get("id")
                headers = {"X-Metabase-Session": session_token}

        # At this point, we have headers with session token from either path

        # Set Site URL so the local /metabase/ proxy serves correctly-pathed JS assets.
        # Skipped for cloud deployments (cloud_mode) and local custom-domain projects,
        # where http://localhost:{port}/metabase/ would be the wrong Site URL to write
        # — see _should_apply_local_site_url(). site_url_set is persisted below so
        # refresh_metabase_connection() doesn't redundantly re-apply it on every sync.
        site_url_set = False
        if _should_apply_local_site_url(project_root, cloud_mode):
            site_url_set = _set_metabase_site_url(session, metabase_url, headers, project_root)

        # Check for existing DuckDB connection to prevent duplicates
        existing_db_id = None
        db_name = f"{org_name} Analytics"

        try:
            db_list = session.get(f"{metabase_url}/api/database", headers=headers, timeout=10)
            if db_list.status_code == 200:
                databases = db_list.json().get("data", [])
                for db in databases:
                    if db.get("engine") == "duckdb" and db.get("name") == db_name:
                        existing_db_id = db.get("id")
                        print(
                            f"  ℹ DuckDB connection already exists (ID: {existing_db_id}), will update it"
                        )
                        break
        except Exception:  # noqa: BLE001
            pass  # If check fails, proceed with creation

        # Add or update DuckDB connection
        # Note: Metabase runs in Docker with data mounted at /data (see docker-compose.yml)
        docker_duckdb_path = "/data/warehouse.duckdb"

        duckdb_config = {
            "name": db_name,
            "engine": "duckdb",
            "details": locked_duckdb_details(
                {
                    "database_file": docker_duckdb_path,
                    "old_implicit_casting": True,
                    "read_only": True,
                    # Note: DuckDB driver doesn't support schema-filters-type/patterns
                    # Users will see all schemas (raw_*, main, staging)
                    # This is a limitation of the DuckDB Metabase driver
                }
            ),
        }

        if existing_db_id:
            # Update existing connection
            db_response = session.put(
                f"{metabase_url}/api/database/{existing_db_id}",
                headers=headers,
                json=duckdb_config,
                timeout=10,
            )
        else:
            # Create new connection
            db_response = session.post(
                f"{metabase_url}/api/database", headers=headers, json=duckdb_config, timeout=10
            )

        if db_response.status_code == 200:
            response_data = db_response.json()
            # For updates, use existing_db_id; for creates, get from response
            duckdb_id = existing_db_id or response_data.get("id")

            # Verify we actually got a database ID (not just a 200 response)
            if duckdb_id:
                summary["duckdb_connected"] = True
                summary["duckdb_id"] = duckdb_id
                print(f"  ✓ Connected DuckDB (Database ID: {duckdb_id})")

                # Set as default database
                try:
                    session.put(
                        f"{metabase_url}/api/database/{duckdb_id}",
                        headers=headers,
                        json={"is_sample": False, "is_full_sync": True},
                        timeout=10,
                    )
                except Exception:  # noqa: BLE001
                    pass  # Not critical

                # NOTE: hide_internal_tables disabled - it breaks Metabase schema navigation
                # When tables are marked as "technical", Metabase collapses from schema-based
                # view to flat table list. Users will see all tables including internal ones,
                # but schema organization is preserved.
                # TODO: Find alternative approach that hides tables without breaking schema nav
                # hide_result = hide_internal_tables(metabase_url, headers, duckdb_id)
                # if hide_result["hidden_count"] > 0:
                #     print(f"  ✓ Hidden {hide_result['hidden_count']} internal table(s)")
                #     summary["tables_hidden"] = hide_result["hidden_count"]
            else:
                # Got 200 but no ID - connection validation failed
                error_msg = (
                    response_data.get("message")
                    or response_data.get("errors")
                    or str(response_data)
                )
                summary["errors"].append(f"Failed to connect DuckDB: {error_msg}")
                print(f"  ✗ Failed to connect DuckDB: {error_msg}")
        else:
            # DuckDB connection failed - log the error
            error_detail = (
                db_response.text if db_response.text else f"Status {db_response.status_code}"
            )
            summary["errors"].append(f"Failed to connect DuckDB: {error_detail}")
            print(f"  ✗ Failed to connect DuckDB: {error_detail}")

        # Hide H2 sample database and remove example content
        try:
            # Get all databases to find H2
            db_list_response = session.get(
                f"{metabase_url}/api/database", headers=headers, timeout=10
            )

            if db_list_response.status_code == 200:
                databases = db_list_response.json().get("data", [])
                for db in databases:
                    db_id = db.get("id")
                    db_engine = db.get("engine")

                    # Hide H2 databases
                    if db_engine == "h2":
                        try:
                            # Try to delete it entirely
                            delete_response = session.delete(
                                f"{metabase_url}/api/database/{db_id}", headers=headers, timeout=10
                            )
                            if delete_response.status_code == 204:
                                summary["h2_hidden"] = True
                                print(f"  ✓ Deleted H2 sample database (ID: {db_id})")
                            else:
                                # If delete fails, try to hide it
                                hide_response = session.put(
                                    f"{metabase_url}/api/database/{db_id}",
                                    headers=headers,
                                    json={"is_sample": True},
                                    timeout=10,
                                )
                                if hide_response.status_code == 200:
                                    summary["h2_hidden"] = True
                                    print(f"  ✓ Hidden H2 sample database (ID: {db_id})")
                        except Exception:  # noqa: BLE001
                            pass
        except Exception:  # noqa: BLE001
            pass  # Not critical

        # Remove example dashboards and collections
        live_collections: list[Any] | None = None
        try:
            # Get all collections
            collections_response = session.get(
                f"{metabase_url}/api/collection", headers=headers, timeout=10
            )

            if collections_response.status_code == 200:
                collections = collections_response.json()
                live_collections = collections if isinstance(collections, list) else None
                for collection in collections:
                    collection_id = collection.get("id")
                    collection_name = collection.get("name", "").lower()

                    # Skip our created collections and root collection
                    if collection_name in ["shared", "personal"] or collection_id == "root":
                        continue

                    # Archive example collections
                    try:
                        archive_response = session.put(
                            f"{metabase_url}/api/collection/{collection_id}",
                            headers=headers,
                            json={"archived": True},
                            timeout=10,
                        )
                        if archive_response.status_code == 200:
                            print(f"  ✓ Archived example collection: {collection.get('name')}")
                    except Exception:
                        pass
        except Exception:
            pass  # Not critical

        # Create "Shared" and "Personal" collections
        # A retried first setup must reuse root collections that already exist (K-34).
        from dango.visualization.collection_repair import index_live

        existing_paths = (
            index_live([c for c in live_collections if isinstance(c, dict)]).by_path
            if live_collections is not None
            else {}
        )
        collections_created = []
        for collection_name, description in [
            ("Shared", "Dashboards shared with the team (exported to git)"),
            ("Personal", "Personal dashboards and experiments (not exported)"),
        ]:
            if (collection_name,) in existing_paths:
                continue
            try:
                collection_data = {
                    "name": collection_name,
                    "description": description,
                    "color": "#509EE3" if collection_name == "Shared" else "#9AA0AF",
                }
                coll_response = session.post(
                    f"{metabase_url}/api/collection",
                    headers=headers,
                    json=collection_data,
                    timeout=10,
                )
                if coll_response.status_code == 200:
                    collections_created.append(collection_name)
                    print(f"  ✓ Created '{collection_name}' collection")
            except Exception:  # noqa: BLE001
                pass  # Not critical

        summary["collections_created"] = collections_created

        # CRITICAL: Only save credentials if DuckDB connection succeeded
        # Without DuckDB, Metabase is unusable - don't claim success
        if not summary.get("duckdb_connected"):
            # DuckDB connection failed - don't save credentials
            # This allows setup to retry on next `dango start`
            print("  ✗ Skipping credentials save (DuckDB connection required)")
            summary["success"] = False
            return summary

        # A fresh candidate must remain non-active until the remote password is
        # verified after the required DuckDB connection.  The initialized
        # volume path without a candidate stages the verified password here;
        # it did not perform a remote password mutation in this invocation.
        if not pending_staged:
            try:
                credential_store.save_pending(admin_password)
                pending_staged = True
            except Exception as e:
                summary["errors"].append(
                    f"Could not protect Metabase setup credential before saving metadata: {e}"
                )
                return summary

        try:
            verification_response = session.post(
                f"{metabase_url}/api/session",
                json={"username": admin_email, "password": admin_password},
                timeout=10,
            )
            if verification_response.status_code != 200 or not verification_response.json().get(
                "id"
            ):
                summary["errors"].append(
                    "Could not verify Metabase setup credential; the recovery candidate was retained."
                )
                return summary
            credential_store.promote_pending()
        except Exception as e:
            summary["errors"].append(f"Could not promote verified Metabase setup credential: {e}")
            return summary

        # Persist non-secret configuration only after the password is active.
        metadata = {
            "metabase_url": metabase_url,
            "admin": {"email": admin_email},
            "database": {"id": summary.get("duckdb_id"), "name": f"{org_name} Analytics"},
            "setup_completed_at": datetime.now(tz=timezone.utc).isoformat(),
            # 1.0.8-W: lets refresh_metabase_connection() skip its own login+PUT once
            # this is already True, instead of re-attempting it on every sync forever.
            "site_url_set": site_url_set,
        }

        try:
            write_metabase_metadata(project_root, metadata)
        except Exception as e:
            summary["errors"].append(f"Could not save Metabase metadata: {e}")
            return summary

        summary["credentials_saved"] = True
        summary["credentials_file"] = str(credentials_file)
        print(f"  ✓ Saved Metabase configuration to {credentials_file}")

        summary["success"] = True
        summary["admin_email"] = admin_email
        summary["metabase_url"] = f"{metabase_url}"

    except Exception as e:
        summary["errors"].append(f"Setup error: {str(e)}")

    return summary


def sync_metabase_schema(
    project_root: Path,
    metabase_url: str | None = None,
    existing_session_id: str | None = None,
) -> bool:
    """
    Trigger Metabase to re-sync database schema (table/column metadata).

    This is a lightweight operation that just queries information_schema
    to update Metabase's internal metadata cache.

    Args:
        project_root: Path to project root
        metabase_url: Metabase URL. If not given, read from the "metabase_url"
            key in .dango/metabase.yml (1.0.8-fix, same precedent as
            set_metabase_telemetry()/cli/commands/metabase_cmd.py), falling
            back to http://localhost:3000 if that key is absent too. The 6
            call sites that never passed this explicitly were previously
            silently hitting localhost:3000 regardless of a project's actual
            configured platform.metabase_port -- see BUGS-FOUND.md.
        existing_session_id: an optional already-authenticated Metabase session
            token (1.0.8-Q17). When the caller already has a valid token (e.g.
            from `refresh_metabase_connection()`'s post-restart login), pass it
            here to skip this function's own `_metabase_login()` call — Metabase
            auth is header-based (`X-Metabase-Session`), not cookie-based, so the
            same token is valid regardless of which `requests.Session` object
            makes the request. Falls back to logging in itself when `None` (or
            falsy) — the default, unchanged behavior for the 6 other call sites
            that don't pass this.

    Returns:
        True if sync triggered successfully, False otherwise
    """
    import yaml

    credentials_file = project_root / ".dango" / "metabase.yml"

    # Check if Metabase is configured
    if not credentials_file.exists():
        return False

    session = requests.Session()

    try:
        # Load credentials
        with open(credentials_file, encoding="utf-8") as f:
            credentials = yaml.safe_load(f)

        metabase_url = metabase_url or credentials.get("metabase_url", "http://localhost:3000")

        # Get database ID from nested structure
        database_id = credentials.get("database", {}).get("id")
        if not database_id:
            return False

        # Reuse a pre-authenticated token if the caller already has one
        # (1.0.8-Q17) -- otherwise log in ourselves, same as before.
        session_id = existing_session_id
        if not session_id:
            admin_credentials = load_metabase_admin_credentials(project_root)
            if admin_credentials is None:
                return False
            email, password = admin_credentials
            session_id = _metabase_login(session, metabase_url, email, password)
        if not session_id:
            return False

        # Capture a baseline task id before triggering the re-sync, so the poll
        # below can identify the specific "sync" task this call triggers (as
        # opposed to some earlier/unrelated sync task for the same database).
        # baseline_task_id is intentionally left as None (not 0) when this
        # lookup fails — defaulting to 0 would let ANY historical "sync" task
        # for this database (there's almost always one, for any database past
        # first setup) match "id > baseline" and be mistaken for the task this
        # call is about to trigger, breaking the poll loop instantly on an
        # already-finished, unrelated task. That's the same false-positive
        # failure mode this whole fix exists to remove, just reached via a
        # flaky baseline call instead of the old initial_sync_status field.
        baseline_task_id: int | None = None
        try:
            baseline_resp = session.get(
                f"{metabase_url}/api/task",
                headers={"X-Metabase-Session": session_id},
                params={"db_id": database_id, "limit": 1},
                timeout=5,
            )
            if baseline_resp.status_code == 200:
                baseline_tasks = baseline_resp.json().get("data", [])
                baseline_task_id = max((t.get("id", 0) for t in baseline_tasks), default=0)
        except Exception:
            baseline_task_id = None

        # Trigger sync
        response = session.post(
            f"{metabase_url}/api/database/{database_id}/sync_schema",
            headers={"X-Metabase-Session": session_id},
            timeout=10,
        )

        if response.status_code != 200:
            return False

        import time

        if baseline_task_id is None:
            # Couldn't establish a pre-trigger baseline — without one we can't
            # safely tell a newly-triggered "sync" task apart from an older,
            # already-finished one (see note above), so the task-status poll
            # below isn't safe to run. Fall back to a short fixed wait instead
            # of guessing, then fall through to the metadata fetch as usual.
            logger.warning(
                "sync_metabase_schema: could not establish a baseline task id "
                "before triggering the re-sync (GET /api/task failed) — "
                "falling back to a fixed wait instead of task-status polling. "
                "database_id=%s",
                database_id,
            )
            time.sleep(5)
        else:
            # Wait for the async re-sync to settle. initial_sync_status only
            # reflects the database's one-time initial onboarding sync, not
            # this re-scan — for any database past first setup that field is
            # already "complete" and this poll would otherwise exit instantly,
            # before the re-scan has actually found new tables. Instead, poll
            # Metabase's task log (GET /api/task) for the specific "sync" task
            # this sync_schema call triggered (its id is greater than the
            # baseline captured above) and wait for its status to leave
            # "started". Bounded at 30 iterations of 1s sleep + up to 5s per
            # request each — in the worst case (a consistently slow but not
            # outright failing API) this can run longer than a strict 30s,
            # up to roughly 30 * (1 + 5) = 180s.
            for _ in range(30):
                time.sleep(1)
                try:
                    task_resp = session.get(
                        f"{metabase_url}/api/task",
                        headers={"X-Metabase-Session": session_id},
                        params={"db_id": database_id, "limit": 20},
                        timeout=5,
                    )
                    if task_resp.status_code != 200:
                        continue
                    task_data = task_resp.json().get("data", [])
                except Exception:
                    continue

                sync_tasks = [
                    t
                    for t in task_data
                    if t.get("task") == "sync" and t.get("id", 0) > baseline_task_id
                ]
                if not sync_tasks:
                    continue

                latest_sync_task = max(sync_tasks, key=lambda t: t.get("id", 0))
                status = latest_sync_task.get("status")
                if status == "started":
                    continue
                if status != "success":
                    # Covers "failed"/other terminal states and a missing
                    # status field — still stop polling (the task is done,
                    # just not successfully), but make sure this is visible
                    # instead of silently reporting success below.
                    logger.warning(
                        "sync_metabase_schema: triggered re-sync task ended "
                        "with unexpected status %r (task_id=%s, database_id=%s)",
                        status,
                        latest_sync_task.get("id"),
                        database_id,
                    )
                break

        # Update table descriptions to guide users
        tables: list[dict[str, Any]] = []
        try:
            # Get all tables
            metadata_response = session.get(
                f"{metabase_url}/api/database/{database_id}/metadata",
                headers={"X-Metabase-Session": session_id},
                timeout=10,
            )

            if metadata_response.status_code == 200:
                tables = metadata_response.json().get("tables", [])

                for table in tables:
                    schema = table.get("schema")
                    table_id = table.get("id")
                    table_name = table.get("name")

                    # Set description and visibility based on schema
                    visibility_type = None  # Normal visibility by default

                    # Hide dlt internal staging schemas (e.g., raw_source_staging)
                    if schema and schema.endswith("_staging"):
                        description = "⚙️ **DLT INTERNAL** - Temporary staging data (do not use)"
                        visibility_type = "hidden"
                    elif schema == "raw" or (schema and schema.startswith("raw_")):
                        description = (
                            "⚠️ **RAW SOURCE DATA** - Do not use for dashboards\n\n"
                            "This is unprocessed data exactly as loaded from the source. "
                            f"Use `staging.stg_{table_name}` instead for analysis and visualizations."
                        )
                        visibility_type = "hidden"  # Hide from UI, still SQL-queryable
                    elif schema == "staging":
                        description = (
                            "✅ **READY FOR ANALYSIS**\n\n"
                            "Clean, typed data ready for dashboards and reports. "
                            "This is the recommended table for building visualizations."
                        )
                    elif schema == "intermediate":
                        description = (
                            "🔄 **INTERMEDIATE MODELS**\n\n"
                            "Reusable business logic and transformations. "
                            "Building blocks for marts. Not intended for direct analysis - use marts instead."
                        )
                    elif schema == "marts":
                        description = (
                            "📈 **BUSINESS METRICS**\n\n"
                            "Pre-built metrics and aggregates for common business questions. "
                            "Optimized for dashboard performance."
                        )
                    elif schema == "main" and table_name.startswith("_dango"):
                        description = "⚙️ **INTERNAL** - Dango metadata (do not use)"
                        visibility_type = "hidden"
                    else:
                        continue  # Skip tables without clear guidance

                    # Update table description and visibility
                    update_payload = {"description": description}
                    if visibility_type:
                        update_payload["visibility_type"] = visibility_type

                    response = session.put(
                        f"{metabase_url}/api/table/{table_id}",
                        headers={"X-Metabase-Session": session_id},
                        json=update_payload,
                        timeout=5,
                    )
                    if response.status_code != 200:
                        logger.warning(
                            f"Failed to update table {schema}.{table_name} (id={table_id}): "
                            f"status={response.status_code}, response={response.text[:200]}"
                        )

        except Exception as e:
            # Log but don't fail - descriptions are nice-to-have
            logger.warning(f"Error updating table metadata: {e}")

        if not tables:
            logger.warning(
                "sync_metabase_schema: no tables found after sync poll — "
                "Metabase may still be syncing. database_id=%s",
                database_id,
            )
            return False

        return True

    except Exception:
        # Silent failure - don't block sync if Metabase isn't running
        return False


def set_metabase_telemetry(
    project_root: Path, enabled: bool, metabase_url: str | None = None
) -> None:
    """
    Toggle Metabase's anonymous usage tracking via the admin Setting API.

    Loads admin credentials from .dango/metabase.yml (same pattern as
    sync_metabase_schema), logs in, then calls
    PUT /api/setting/anon-tracking-enabled — Metabase's runtime setting key
    for anonymous tracking (distinct from the one-time "allow_tracking" field
    used only in the /api/setup wizard payload in setup_metabase() above).

    On success, also writes a local last-known-state cache
    (.dango/metabase_telemetry_state) so `dango telemetry status` can report
    the real state without making a live API call every time — see
    dango/cli/commands/telemetry.py's `_get_metabase_telemetry_state()`.

    Args:
        project_root: Path to project root
        enabled: True to enable anonymous tracking, False to disable it
        metabase_url: Metabase URL. If not given, read from the
            "metabase_url" key in .dango/metabase.yml (same precedent as
            cli/commands/metabase_cmd.py), falling back to
            http://localhost:3000 if that key is absent too.

    Raises:
        click.ClickException: If Metabase credentials are missing/incomplete,
            or if the API call fails (e.g. Metabase not running), or if
            anything else in the credentials/login/API flow goes wrong.
    """
    import click

    credentials_file = project_root / ".dango" / "metabase.yml"
    if not credentials_file.exists():
        raise click.ClickException("Metabase not configured. Run dango start first.")

    try:
        with open(credentials_file, encoding="utf-8") as f:
            credentials = yaml.safe_load(f) or {}

        admin_credentials = load_metabase_admin_credentials(project_root)
        if admin_credentials is None:
            raise click.ClickException(
                "Metabase admin credentials are unavailable. Run dango start first."
            )
        email, password = admin_credentials

        resolved_url = metabase_url or credentials.get("metabase_url", "http://localhost:3000")

        session = requests.Session()
        login_response = session.post(
            f"{resolved_url}/api/session",
            json={"username": email, "password": password},
            timeout=10,
        )
        if login_response.status_code in (401, 403):
            # Distinguish "reachable but rejected the credentials" from
            # "unreachable" *before* raise_for_status() below would
            # otherwise turn this into a generic requests.HTTPError (a
            # RequestException subclass) and get mislabeled by the
            # "is it running?" branch further down — Metabase is running
            # fine here, the admin password in metabase.yml is just stale.
            raise click.ClickException(
                "Metabase login failed — check admin credentials in .dango/metabase.yml"
            )
        login_response.raise_for_status()
        session_id = login_response.json().get("id")
        if not session_id:
            raise click.ClickException("Metabase login did not return a session id")

        response = session.put(
            f"{resolved_url}/api/setting/anon-tracking-enabled",
            headers={"X-Metabase-Session": session_id},
            json={"value": enabled},
            timeout=10,
        )
        response.raise_for_status()

        # The real API call above already succeeded — enabled is now the
        # actual live Metabase state. A failure writing the local status
        # cache (disk full, permissions, read-only filesystem) is a
        # "dango telemetry status may show a stale value" problem, not a
        # "this command failed" problem, so it's caught and logged here,
        # inside its own try, rather than left to fall into the broad
        # `except Exception` below — that would misreport a successful
        # toggle as a failure just because a secondary, best-effort write
        # didn't land.
        try:
            state_file = project_root / ".dango" / "metabase_telemetry_state"
            state_file.parent.mkdir(parents=True, exist_ok=True)
            write_text_atomic(state_file, "true" if enabled else "false")
        except Exception:
            logger.warning(
                "Metabase telemetry set to %s via API, but failed to write "
                "local status cache at %s — `dango telemetry status` may "
                "show a stale value until the next successful toggle.",
                enabled,
                project_root / ".dango" / "metabase_telemetry_state",
                exc_info=True,
            )

    except click.ClickException:
        raise
    except requests.exceptions.RequestException as e:
        raise click.ClickException(
            f"Could not reach Metabase at {resolved_url} — is it running? ({e})"
        ) from e
    except Exception as e:
        # Broad fallback: credentials-load/login/API flow can also fail on
        # yaml.YAMLError (malformed metabase.yml) or a non-JSON 200 login
        # response (login_response.json() raising ValueError), neither of
        # which is a RequestException. Convert to the same clean-error
        # contract this function promises for every other failure mode.
        raise click.ClickException(f"Failed to set Metabase telemetry: {e}") from e


def get_metabase_telemetry_intent(project_root: Path) -> bool:
    """True only if telemetry consent recorded an explicit "yes" for Metabase."""
    state_file = project_root / ".dango" / "metabase_telemetry_state"
    try:
        return state_file.read_text(encoding="utf-8").strip() == "true"
    except OSError:
        return False


def get_metabase_telemetry_state(project_root: Path | None) -> bool:
    """Return Metabase's last-known opt-in state.

    Reads the local cache file `set_metabase_telemetry()` writes above after
    each successful live API call — this reports the real last-set state
    without requiring Metabase to be running just to print a status table.
    If telemetry was never toggled through this command (no cache file, or
    no project), defaults to "on": that's Metabase's own out-of-the-box
    default for anon-tracking-enabled.

    Relocated here (Level 2, same level as `web/`) from
    `cli/commands/telemetry.py`'s `_get_metabase_telemetry_state()`
    (1.0.8-U) — both the CLI and `web/routes/telemetry.py` call this same
    function so there is one real implementation, not two.
    """
    if project_root is None:
        return True
    state_file = project_root / ".dango" / "metabase_telemetry_state"
    if not state_file.exists():
        return True
    return state_file.read_text(encoding="utf-8").strip() == "true"


def refresh_metabase_connection(
    project_root: Path, metabase_url: str | None = None
) -> tuple[bool, str | None, str | None]:
    """
    Force Metabase to refresh its DuckDB connection to see latest data.

    This is needed because DuckDB connections hold a snapshot of the database.
    After loading new data, Metabase needs to restart to see the changes.

    Args:
        project_root: Path to project root
        metabase_url: Metabase URL. If not given, read from the "metabase_url"
            key in .dango/metabase.yml (1.0.8-fix, same precedent as
            set_metabase_telemetry()/sync_metabase_schema()), falling back to
            http://localhost:3000 if that key is absent too. The 4 real call
            sites (dlt_runner.py, platform/scheduling/jobs.py, web/routes/dbt.py,
            cli/commands/transform.py) never passed this explicitly, so were
            silently targeting localhost:3000 regardless of a project's actual
            configured platform.metabase_port -- see BUGS-FOUND.md.

    Returns:
        Tuple of (success, error_message, session_id). error_message is None on
        success. session_id (1.0.8-Q17) is the Metabase session token obtained by
        this function's own post-restart login, or None if that login was never
        attempted/reached or failed -- callers that also need to call Metabase
        (e.g. `sync_metabase_schema()`) can pass it through as
        `existing_session_id` to avoid a second real login, since Metabase auth is
        header-based (`X-Metabase-Session`), not cookie-based, so the token is
        valid regardless of which `requests.Session` object makes the request.
    """
    session = requests.Session()

    try:
        # Resolve the real configured Metabase URL before anything else uses
        # it below (the /api/health poll, the post-restart login) -- best
        # effort: a missing/malformed metabase.yml falls back to the same
        # localhost:3000 default this function always had, it just no longer
        # silently overrides an explicitly-configured non-default port.
        if metabase_url is None:
            metabase_url = "http://localhost:3000"
            try:
                creds_file = project_root / ".dango" / "metabase.yml"
                with open(creds_file, encoding="utf-8") as f:
                    _creds = yaml.safe_load(f) or {}
                metabase_url = _creds.get("metabase_url", metabase_url)
            except (OSError, yaml.YAMLError):
                pass

        # Get container name from DockerManager (uses hash-based naming)
        from dango.platform.docker import DockerManager

        dm = DockerManager(project_root)
        container_name = f"{dm.compose_project_name}-metabase-1"

        from dango.platform import compose_exec

        helper = compose_exec.uses_helper()
        # Check if container exists and is running
        if helper:
            from dango.platform.docker import ServiceStatus

            running = dm.get_service_status().get("metabase") in (
                ServiceStatus.RUNNING,
                ServiceStatus.STARTING,
                ServiceStatus.UNHEALTHY,
            )
        else:
            try:
                check_result = subprocess.run(
                    [
                        "docker",
                        "ps",
                        "--filter",
                        f"name={container_name}",
                        "--format",
                        "{{.Names}}",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    encoding="utf-8",
                    errors="replace",
                )
            except (OSError, subprocess.TimeoutExpired):
                # No docker binary, or a daemon that is hung or still starting: nothing to refresh, and nothing worth a stack trace.
                return (False, DOCKER_UNAVAILABLE_ERROR, None)
            if check_result.returncode != 0:  # daemon stopped or unreachable
                return (False, DOCKER_UNAVAILABLE_ERROR, None)
            running = container_name in check_result.stdout

        if not running:
            # Container not running
            return (False, "Metabase container not running", None)

        # Captured immediately before the restart -- _wait_for_metabase_log_ready()
        # depends on this being the real restart boundary, not an earlier point, to
        # avoid a false-positive match on an "Initialization COMPLETE" line left
        # over from a PRIOR boot still sitting in the container's log buffer.
        restart_time = datetime.now(timezone.utc).isoformat()

        # Restart Metabase container to force reconnection
        try:
            if helper:
                restart_result = compose_exec.run_compose(
                    project_root, "restart", "metabase", timeout=30, text=True
                )
            else:
                restart_result = subprocess.run(
                    ["docker", "restart", container_name],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    encoding="utf-8",
                    errors="replace",
                )
        except (compose_exec.ComposeBusy, compose_exec.ComposeInterrupted) as exc:
            return (False, f"Docker restart failed: {exc}"[:200], None)

        if restart_result.returncode != 0:
            return (False, f"Docker restart failed: {restart_result.stderr[:200]}", None)

        # Wait for Metabase to come back up. Try the log-line-based check
        # first (Q17's proven mechanism, same precedent as AG's setup_metabase()
        # fix, PR #514) -- confirms Metabase's own internal readiness claim,
        # not just that the container is listening. A still-shutting-down old
        # Metabase process can keep answering /api/health with 200 for several
        # seconds after `docker restart`'s SIGTERM (JVM graceful shutdown),
        # followed by a real gap where nothing is listening -- the log line is
        # immune to that race since it only appears once, at real startup
        # completion. Falls back to the original /api/health poll, same
        # overall budget, only if the log check doesn't confirm readiness.
        #
        # max_wait_seconds (1.0.8-AH, 2026-09-18) is derived from 4 live
        # *restart*-path measurements against an already-warm, already-set-up
        # container (not a cold first boot -- see AG's setup_metabase() fix
        # above for that separate, larger number): wall-clock elapsed from
        # this same `restart_time` capture point to Metabase's own
        # "Initialization COMPLETE ... (JVM uptime: Y.Ys)" log line was
        # 38.4s / 36.0s / 35.9s / 37.0s across 4 real `docker restart` cycles
        # (real Docker container, real scratch project) -- max 38.4s, a tight
        # ~7% spread (far tighter than AG's cold-boot 82.2-127.8s, consistent
        # with a warm restart skipping image build/pull and benefiting from
        # OS page cache). 60s gives ~56% margin over the observed max, the
        # same margin ratio AG's own 200s/127.8s local-mode value used, not a
        # guessed round number.
        max_wait_seconds = 60
        log_ready = _wait_for_metabase_log_ready(
            container_name,
            restart_time,
            max_wait_seconds=max_wait_seconds,
            project_root=project_root,
        )
        health_ready = False
        if not log_ready:
            deadline = time.monotonic() + max_wait_seconds
            while time.monotonic() < deadline:
                try:
                    response = session.get(f"{metabase_url}/api/health", timeout=1)
                    if response.status_code == 200:
                        health_ready = True
                        break
                except requests.exceptions.RequestException:  # noqa: BLE001
                    pass
                time.sleep(1)

        if log_ready or health_ready:
            if health_ready and not log_ready:
                # 1.0.8-AH: surfaces the same condition the old per-loop
                # warning did (Metabase answers /api/health but its own
                # "Initialization COMPLETE" log line never showed up within
                # the readiness budget) -- worth keeping visible given this
                # project's history needing exactly this signal to diagnose
                # the Q11/Q14/Q16/Q17 readiness-race saga, even though it no
                # longer implies a *downstream caller's* login is at risk
                # (this function now does its own login unconditionally
                # below, regardless of which check fired).
                logger.warning(
                    "refresh_metabase_connection: restart succeeded via the "
                    "/api/health fallback -- Metabase's own 'Initialization "
                    "COMPLETE' log line never appeared within the readiness "
                    "budget"
                )

            # 1.0.8-Q17: one real login here, reused by both the site-url
            # catch-up below and (via the return value) by callers'
            # subsequent sync_metabase_schema() calls, instead of each
            # independently re-logging in — drops real logins per
            # successful cycle from up to 3 down to at most 1. Best-effort:
            # a login failure here just means downstream callers fall back
            # to their own login, same as before this change.
            session_id: str | None = None
            try:
                admin_credentials = load_metabase_admin_credentials(project_root)
                if admin_credentials is not None:
                    email, password = admin_credentials
                    session_id = _metabase_login(session, metabase_url, email, password)
            except Exception:  # noqa: BLE001
                pass  # Best-effort — downstream callers fall back to their own login

            # See _apply_metabase_site_url_catchup()'s docstring for why this
            # is a bounded one-time catch-up (cheap on every call once done),
            # not a recurring cost paid on every sync forever. Best-effort:
            # never turns a successful restart into a reported failure.
            try:
                _apply_metabase_site_url_catchup(
                    session, metabase_url, project_root, session_id=session_id
                )
            except Exception:  # noqa: BLE001
                pass  # Not critical — site URL refresh is best-effort

            # Re-check the file-access restriction on every call (one GET, a PUT only when the
            # details differ): a restored Metabase database may be unlocked while the marker says
            # applied. Reuses this login; never raises.
            if session_id and (
                apply_lock_catchup(project_root, metabase_url, session_id=session_id, recheck=True)
                is False
            ):
                print("  ⚠ Could not confirm Metabase's file-access lock this time; will retry")

            return (True, None, session_id)

        return (False, "Metabase did not become healthy after restart", None)

    except Exception as e:
        # Pre-existing bug fixed in passing: `error=str(e)` isn't a valid stdlib
        # logging kwarg (logger here is `logging.getLogger`, not structlog) — it
        # raised TypeError instead of logging, replacing the real exception this
        # was supposed to report with an unrelated one. Caught while touching this
        # exact except block for 1.0.8-W; verified live (see PR description).
        logger.warning(f"refresh_metabase_connection_error: {e}", exc_info=True)
        return (False, str(e), None)
