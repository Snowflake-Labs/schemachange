from __future__ import annotations

import hashlib
import time
from collections import defaultdict
from textwrap import dedent, indent

import snowflake.connector
import structlog

from schemachange.config.ChangeHistoryTable import ChangeHistoryTable
from schemachange.config.utils import get_snowflake_identifier_string
from schemachange.ScriptExecutionError import ScriptExecutionError
from schemachange.session.Script import (
    AlwaysCLIScript,
    AlwaysScript,
    RepeatableCLIScript,
    RepeatableScript,
    VersionedCLIScript,
    VersionedScript,
)
from schemachange.sql_splitter import split_sql_statements
from schemachange.version import max_alphanumeric


class SnowflakeSession:
    account: str
    user: str | None
    role: str | None
    warehouse: str | None
    database: str | None
    schema: str | None
    autocommit: bool
    change_history_table: ChangeHistoryTable | None
    logger: structlog.BoundLogger
    session_parameters: dict[str, str]
    conn: snowflake.connector.SnowflakeConnection

    """
    Manages Snowflake Interactions and authentication
    """

    def __init__(
        self,
        schemachange_version: str,
        application: str,
        logger: structlog.BoundLogger,
        change_history_table: ChangeHistoryTable | None = None,
        # NOTE: connection_name and connections_file_path are no longer passed here
        # All parameters from connections.toml are merged in get_merged_config.py before creating SnowflakeSession
        account: str | None = None,  # Merged from CLI > ENV > YAML > connections.toml
        user: str | None = None,  # Merged from CLI > ENV > YAML > connections.toml
        role: str | None = None,  # Merged from CLI > ENV > YAML > connections.toml
        warehouse: str | None = None,  # Merged from CLI > ENV > YAML > connections.toml
        database: str | None = None,  # Merged from CLI > ENV > YAML > connections.toml
        schema: str | None = None,  # Merged from CLI > ENV > YAML > connections.toml
        query_tag: str | None = None,
        autocommit: bool = False,
        session_parameters: dict | None = None,  # Merged session params from CLI/ENV/YAML/connections.toml
        additional_snowflake_params: dict | None = None,
        **kwargs,  # password, authenticator, private_key_path, etc.
    ):
        self.change_history_table = change_history_table
        self.autocommit = autocommit
        self.logger = logger

        # Build schemachange's QUERY_TAG value
        # We'll apply this after connection is established to preserve any QUERY_TAG from connections.toml
        schemachange_query_tag = f"schemachange {schemachange_version}"
        if query_tag:
            schemachange_query_tag += f";{query_tag}"

        # Prepare session_parameters from CLI/ENV/YAML (already merged in get_merged_config)
        if session_parameters is None:
            session_parameters = {}

        # Start with additional_snowflake_params (lowest priority for these params)
        # These come from YAML v2 snowflake section or generic SNOWFLAKE_* env vars
        connect_kwargs = {}

        if additional_snowflake_params:
            # Convert kebab-case keys to snake_case for connector compatibility
            for key, value in additional_snowflake_params.items():
                snake_case_key = key.replace("-", "_")
                connect_kwargs[snake_case_key] = value
            self.logger.debug(
                "Using additional Snowflake parameters from YAML v2 or environment variables",
                additional_params=list(connect_kwargs.keys()),
            )

        # Explicit parameters override additional_snowflake_params
        # This ensures CLI > ENV > YAML precedence is maintained
        explicit_params = {
            "account": account,
            "user": user,
            "database": database,
            "schema": schema,
            "role": role,
            "warehouse": warehouse,
            "private_key_file": kwargs.get(
                "private_key_file"
            ),  # Already mapped from private_key_path in get_session_kwargs()
            "private_key_file_pwd": kwargs.get("private_key_file_pwd"),  # Passphrase for encrypted private keys
            "token": kwargs.get("token"),
            "password": kwargs.get("password"),
            "authenticator": kwargs.get("authenticator"),
            "application": application,
        }

        # Merge session_parameters (already merged from CLI/ENV/YAML/connections.toml) with schemachange's QUERY_TAG
        # session_parameters already contains merged params with precedence: CLI > ENV > YAML > connections.toml
        final_session_params = {**session_parameters}  # Start with already-merged params

        # Handle QUERY_TAG: append schemachange's tag to any existing QUERY_TAG
        # QUERY_TAG might come from connections.toml, CLI/ENV/YAML session_parameters, or query_tag argument
        if "QUERY_TAG" in final_session_params:
            final_session_params["QUERY_TAG"] += f";{schemachange_query_tag}"
        else:
            final_session_params["QUERY_TAG"] = schemachange_query_tag

        explicit_params["session_parameters"] = final_session_params

        # Merge explicit params, overriding any additional params
        connect_kwargs.update({k: v for k, v in explicit_params.items() if v is not None})

        # NOTE: We do NOT pass connection_name or connections_file_path to connect()
        # All parameters from connections.toml have already been read and merged in get_merged_config.py
        # This ensures proper precedence: CLI > ENV > YAML > connections.toml

        # Mask sensitive data for logging
        masked_connect_kwargs = {
            k: v
            for k, v in connect_kwargs.items()
            if k not in ["password", "token", "private_key_passphrase", "private_key_file_pwd"]
        }
        self.logger.debug("snowflake.connector.connect kwargs", **masked_connect_kwargs)
        self.con = snowflake.connector.connect(**connect_kwargs)
        self.logger.info("Snowflake connection established", session_id=self.con.session_id)
        self.account = self.con.account
        self.user = get_snowflake_identifier_string(self.con.user, "user")
        self.role = get_snowflake_identifier_string(self.con.role, "role")
        self.warehouse = get_snowflake_identifier_string(self.con.warehouse, "warehouse")
        self.database = get_snowflake_identifier_string(self.con.database, "database")
        self.schema = get_snowflake_identifier_string(self.con.schema, "schema")

        if not self.autocommit:
            self.con.autocommit(False)

        # Store final merged session parameters that were passed to connect()
        # (already merged in get_merged_config with CLI > ENV > YAML > connections.toml precedence)
        self.session_parameters = explicit_params.get("session_parameters", {})
        self._change_history_has_query_tag = False

        # Initialize session context by executing USE commands for role, warehouse, database, schema
        # This ensures the warehouse is active before any queries are executed
        # Fixes issue #233 and #235: "No active warehouse selected in the current session"
        self._initialize_session_context()

    def __del__(self):
        if hasattr(self, "con"):
            self.con.close()

    def _initialize_session_context(self):
        """
        Initialize Snowflake session context by executing USE commands.

        This must be called after connection establishment to ensure that role, warehouse,
        database, and schema are properly set in the session before any queries are executed.

        The Snowflake connector accepts these parameters but doesn't automatically execute
        USE commands, which can cause "No active warehouse selected" errors when querying
        INFORMATION_SCHEMA or executing other operations that require a warehouse.

        Fixes issue #233 and #235: Default warehouse ignored / not selected.
        """
        use_commands = []

        if self.role:
            use_commands.append(f"USE ROLE IDENTIFIER('{self.role}');")
            self.logger.debug("Setting session role", role=self.role)

        if self.warehouse:
            use_commands.append(f"USE WAREHOUSE IDENTIFIER('{self.warehouse}');")
            self.logger.debug("Setting session warehouse", warehouse=self.warehouse)

        if self.database:
            use_commands.append(f"USE DATABASE IDENTIFIER('{self.database}');")
            self.logger.debug("Setting session database", database=self.database)

        if self.schema:
            use_commands.append(f"USE SCHEMA IDENTIFIER('{self.schema}');")
            self.logger.debug("Setting session schema", schema=self.schema)

        if use_commands:
            query = "\n".join(use_commands)
            try:
                self.con.execute_string(query)
                self.logger.debug("Session context initialized successfully")
            except Exception as e:
                self.logger.error(
                    "Failed to initialize session context",
                    error=str(e),
                    role=self.role,
                    warehouse=self.warehouse,
                    database=self.database,
                    schema=self.schema,
                )
                raise ValueError(
                    f"Failed to initialize Snowflake session context. "
                    f"Please verify that the role '{self.role}' has access to "
                    f"warehouse '{self.warehouse}', database '{self.database}', and schema '{self.schema}'."
                ) from e

    def execute_snowflake_query(self, query: str, logger: structlog.BoundLogger):
        logger.debug(
            "Executing query", query_length=len(query), query_preview=query[:200] + "..." if len(query) > 200 else query
        )

        try:
            statements = split_sql_statements(query)
            res = []
            for stmt in statements:
                # cursor.execute() sends the fragment as-is. connection.execute_string() would
                # re-split it on every ';' and cut BEGIN...END blocks apart (issue #421).
                # The cursor stays open: callers iterate the returned cursors for rows.
                cursor = self.con.cursor()
                cursor.execute(stmt)
                res.append(cursor)
            if not self.autocommit:
                self.con.commit()
            logger.debug("Query executed", statement_count=len(statements))
            return res

        except snowflake.connector.errors.ProgrammingError as e:
            # SQL syntax/logic errors
            logger.error(
                "SQL execution error",
                error_code=getattr(e, "errno", None),
                sql_state=getattr(e, "sqlstate", None),
                error_msg=str(e),
            )
            logger.debug("Failed query", query=indent(query, prefix="\t"))
            if not self.autocommit:
                self.con.rollback()
            raise

        except snowflake.connector.errors.DatabaseError as e:
            # Connection, permission, warehouse errors
            logger.error("Database error", error_type=type(e).__name__, error_msg=str(e))
            logger.debug("Failed query", query=indent(query, prefix="\t"))
            if not self.autocommit:
                self.con.rollback()
            raise

        except Exception as e:
            # Unexpected errors
            logger.error("Unexpected query error", error_type=type(e).__name__, error_msg=str(e))
            logger.debug("Failed query", query=indent(query, prefix="\t"))
            if not self.autocommit:
                self.con.rollback()
            raise

    def _execute_parameterized(self, query: str, params: tuple, logger: structlog.BoundLogger):
        """Execute a single parameterized query with bind variables.

        Unlike execute_snowflake_query (which splits raw SQL with split_sql_statements and
        runs each fragment with cursor.execute), this method binds values as parameters
        to safely pass them without SQL injection risk.
        """
        logger.debug("Executing parameterized query", query_preview=query[:200])

        try:
            with self.con.cursor() as cur:
                cur.execute(query, params)
            if not self.autocommit:
                self.con.commit()

        except snowflake.connector.errors.ProgrammingError as e:
            logger.error(
                "SQL execution error",
                error_code=getattr(e, "errno", None),
                sql_state=getattr(e, "sqlstate", None),
                error_msg=str(e),
            )
            if not self.autocommit:
                self.con.rollback()
            raise

        except snowflake.connector.errors.DatabaseError as e:
            logger.error("Database error", error_type=type(e).__name__, error_msg=str(e))
            if not self.autocommit:
                self.con.rollback()
            raise

    def fetch_change_history_metadata(self) -> dict:
        if self.change_history_table is None:
            raise ValueError("change_history_table is required for deployment operations")
        # This should only ever return 0 or 1 rows
        query = f"""\
            SELECT
                T.CREATED,
                T.LAST_ALTERED,
                C.COLUMN_NAME IS NOT NULL AS HAS_QUERY_TAG
            FROM {self.change_history_table.database_name}.INFORMATION_SCHEMA.TABLES T
            LEFT JOIN {self.change_history_table.database_name}.INFORMATION_SCHEMA.COLUMNS C
                ON T.TABLE_CATALOG = C.TABLE_CATALOG
                AND T.TABLE_SCHEMA = C.TABLE_SCHEMA
                AND T.TABLE_NAME = C.TABLE_NAME
                AND C.COLUMN_NAME = 'QUERY_TAG'
            WHERE T.TABLE_SCHEMA = REPLACE('{self.change_history_table.schema_name}','\"','')
                AND T.TABLE_NAME = REPLACE('{self.change_history_table.table_name}','\"','')
        """
        results = self.execute_snowflake_query(query=dedent(query), logger=self.logger)

        # Collect all the results into a list
        change_history_metadata = {}
        for cursor in results:
            for row in cursor:
                change_history_metadata["created"] = row[0]
                change_history_metadata["last_altered"] = row[1]
                change_history_metadata["has_query_tag"] = bool(row[2])

        return change_history_metadata

    def change_history_schema_exists(self) -> bool:
        if self.change_history_table is None:
            raise ValueError("change_history_table is required for deployment operations")
        query = f"""\
            SELECT
                COUNT(1)
            FROM {self.change_history_table.database_name}.INFORMATION_SCHEMA.SCHEMATA
            WHERE SCHEMA_NAME = REPLACE('{self.change_history_table.schema_name}','\"','')
        """
        results = self.execute_snowflake_query(dedent(query), logger=self.logger)
        for cursor in results:
            for row in cursor:
                return row[0] > 0

    def create_change_history_schema(self, dry_run: bool) -> None:
        if self.change_history_table is None:
            raise ValueError("change_history_table is required for deployment operations")
        query = f"CREATE SCHEMA IF NOT EXISTS {self.change_history_table.fully_qualified_schema_name}"
        if dry_run:
            self.logger.info(
                "Running in dry-run mode. Skipping execution.",
                query=indent(dedent(query), prefix="\t"),
            )
        else:
            self.execute_snowflake_query(dedent(query), logger=self.logger)

    def create_change_history_table(self, dry_run: bool) -> None:
        if self.change_history_table is None:
            raise ValueError("change_history_table is required for deployment operations")
        query = f"""\
            CREATE TABLE IF NOT EXISTS {self.change_history_table.fully_qualified} (
                VERSION VARCHAR,
                DESCRIPTION VARCHAR,
                SCRIPT VARCHAR,
                SCRIPT_TYPE VARCHAR,
                CHECKSUM VARCHAR,
                EXECUTION_TIME NUMBER,
                STATUS VARCHAR,
                INSTALLED_BY VARCHAR,
                INSTALLED_ON TIMESTAMP_LTZ,
                QUERY_TAG VARCHAR
            )
        """
        if dry_run:
            self.logger.info(
                "Running in dry-run mode. Skipping execution.",
                query=indent(dedent(query), prefix="\t"),
            )
        else:
            self.execute_snowflake_query(dedent(query), logger=self.logger)
            self.logger.info(f"Created change history table {self.change_history_table.fully_qualified}")

    def change_history_table_exists(self, create_change_history_table: bool, dry_run: bool) -> bool:
        change_history_metadata = self.fetch_change_history_metadata()
        self._change_history_has_query_tag = change_history_metadata.get("has_query_tag", False)
        if change_history_metadata:
            self.logger.info(
                f"Using existing change history table {self.change_history_table.fully_qualified}",
                last_altered=change_history_metadata["last_altered"],
            )
            return True
        elif create_change_history_table:
            schema_exists = self.change_history_schema_exists()
            if not schema_exists:
                self.create_change_history_schema(dry_run=dry_run)
            self.create_change_history_table(dry_run=dry_run)
            if dry_run:
                return False
            # CREATE TABLE IF NOT EXISTS may find an existing table.
            self._change_history_has_query_tag = self.fetch_change_history_metadata().get("has_query_tag", False)
            self.logger.info("Created change history table")
            return True
        else:
            raise ValueError(f"Unable to find change history table {self.change_history_table.fully_qualified}")

    def get_script_metadata(
        self, create_change_history_table: bool, dry_run: bool
    ) -> tuple[
        dict[str, dict[str, str | int]] | None,
        dict[str, list[str]] | None,
        str | int | None,
    ]:
        if self.change_history_table is None:
            raise ValueError("change_history_table is required for deployment operations")
        # Check if change history table exists
        change_history_metadata = self.fetch_change_history_metadata()
        self._change_history_has_query_tag = change_history_metadata.get("has_query_tag", False)
        table_exists = bool(change_history_metadata)  # Empty dict {} is falsy, non-empty is truthy

        # If table doesn't exist, check if we should create it
        if not table_exists:
            if create_change_history_table:
                # Create the table (4.1.0 behavior - simple and works for all cases)
                self.change_history_table_exists(
                    create_change_history_table=create_change_history_table,
                    dry_run=dry_run,
                )
                # Return empty metadata (all scripts are new)
                return defaultdict(dict), None, None
            else:
                # create=false and table missing - error
                raise ValueError(f"Unable to find change history table {self.change_history_table.fully_qualified}")

        # Table exists, log and proceed normally
        self.logger.info(
            f"Using existing change history table {self.change_history_table.fully_qualified}",
            last_altered=change_history_metadata["last_altered"],
        )

        change_history, max_published_version = self.fetch_versioned_scripts()
        r_scripts_checksum = self.fetch_repeatable_scripts()

        self.logger.info(f"Max applied change script version {max_published_version}")
        return change_history, r_scripts_checksum, max_published_version

    def fetch_repeatable_scripts(self) -> dict[str, list[str]]:
        if self.change_history_table is None:
            raise ValueError("change_history_table is required for deployment operations")
        query = f"""\
        SELECT DISTINCT
            SCRIPT AS SCRIPT_NAME,
            FIRST_VALUE(CHECKSUM) OVER (
                PARTITION BY SCRIPT
                ORDER BY INSTALLED_ON DESC
            ) AS CHECKSUM
        FROM {self.change_history_table.fully_qualified}
        WHERE SCRIPT_TYPE = 'R'
            AND STATUS = 'Success'
        """
        results = self.execute_snowflake_query(dedent(query), logger=self.logger)

        # Collect all the results into a dict
        script_checksums: dict[str, list[str]] = defaultdict(list)
        for cursor in results:
            for script_name, checksum in cursor:
                script_checksums[script_name].append(checksum)
        return script_checksums

    def fetch_versioned_scripts(
        self,
    ) -> tuple[dict[str, dict[str, str | int]], str | int | None]:
        if self.change_history_table is None:
            raise ValueError("change_history_table is required for deployment operations")
        query = f"""\
        SELECT VERSION, SCRIPT, CHECKSUM
        FROM {self.change_history_table.fully_qualified}
        WHERE SCRIPT_TYPE = 'V'
            AND STATUS = 'Success'
        ORDER BY INSTALLED_ON DESC
        """
        results = self.execute_snowflake_query(dedent(query), logger=self.logger)

        # Collect all the results into a dict and track versions
        versioned_scripts: dict[str, dict[str, str | int]] = defaultdict(dict)
        versions: list[str | int | None] = []
        for cursor in results:
            for version, script, checksum in cursor:
                versions.append(version if version != "" else None)
                # Results are newest first. Keep the latest successful execution
                # when a versioned script has been re-executed after checksum drift.
                if script in versioned_scripts:
                    continue
                versioned_scripts[script] = {
                    "version": version,
                    "script": script,
                    "checksum": checksum,
                }

        # Find the maximum version using alphanumeric comparison
        # This correctly handles semantic versioning (1.0.10 > 1.0.2), timestamps, etc.
        # and works correctly with out-of-order script execution
        max_version = max_alphanumeric(versions)

        return versioned_scripts, max_version

    def reset_session(self, logger: structlog.BoundLogger):
        # These items are optional, so we can only reset the ones with values
        reset_query = []
        if self.role:
            reset_query.append(f"USE ROLE IDENTIFIER('{self.role}');")
        if self.warehouse:
            reset_query.append(f"USE WAREHOUSE IDENTIFIER('{self.warehouse}');")
        if self.database:
            reset_query.append(f"USE DATABASE IDENTIFIER('{self.database}');")
        if self.schema:
            reset_query.append(f"USE SCHEMA IDENTIFIER('{self.schema}');")

        self.execute_snowflake_query("\n".join(reset_query), logger=logger)

    def reset_query_tag(self, logger: structlog.BoundLogger, extra_tag=None) -> str:
        query_tag = self.session_parameters["QUERY_TAG"]
        if extra_tag:
            query_tag += f";{extra_tag}"

        # Escape backslashes and single quotes to preserve the literal query tag
        safe_query_tag = query_tag.replace("\\", "\\\\").replace("'", "''")
        self.execute_snowflake_query(f"ALTER SESSION SET QUERY_TAG = '{safe_query_tag}'", logger=logger)
        return query_tag

    def apply_change_script(
        self,
        script: VersionedScript
        | RepeatableScript
        | AlwaysScript
        | VersionedCLIScript
        | RepeatableCLIScript
        | AlwaysCLIScript,
        script_content: str,
        dry_run: bool,
        logger: structlog.BoundLogger,
        out_of_order: bool = False,
        checksum: str | None = None,
    ) -> None:
        if self.change_history_table is None:
            raise ValueError("change_history_table is required for deployment operations")
        if dry_run:
            logger.info("Running in dry-run mode. Skipping execution")
            return

        if out_of_order:
            logger.info(f"Applying {script.type_desc} change script (out-of-order)")
        else:
            logger.info(f"Applying {script.type_desc} change script")
        # Define a few other change related variables
        # noinspection PyTypeChecker
        if checksum is None:
            checksum = hashlib.sha224(script_content.encode("utf-8")).hexdigest()
        execution_time = 0
        script_query_tag: str | None = None

        # Execute the contents of the script
        if len(script_content) > 0:
            start = time.time()
            self.reset_session(logger=logger)
            script_query_tag = self.reset_query_tag(extra_tag=script.name, logger=logger)
            try:
                self.execute_snowflake_query(query=script_content, logger=logger)
            except snowflake.connector.errors.ProgrammingError as e:
                # SQL syntax/logic errors
                end = time.time()
                execution_time = round(end - start)
                logger.error(
                    "SQL execution failed",
                    script_name=script.name,
                    script_path=script.file_path.as_posix(),
                    script_type=script.type,
                    sql_error_code=getattr(e, "errno", None),
                    sql_state=getattr(e, "sqlstate", None),
                    error_message=str(e),
                )

                # Record the failed execution in change history
                self.record_change_history(
                    script=script,
                    checksum=checksum,
                    execution_time=execution_time,
                    status="Failed",
                    logger=logger,
                    query_tag=script_query_tag,
                )

                raise ScriptExecutionError(
                    script_name=script.name,
                    script_path=script.file_path,
                    script_type=script.type,
                    error_message=str(e),
                    sql_error_code=getattr(e, "errno", None),
                    sql_state=getattr(e, "sqlstate", None),
                    query=script_content,
                    original_exception=e,
                ) from e

            except snowflake.connector.errors.DatabaseError as e:
                # Connection, permission, warehouse errors
                end = time.time()
                execution_time = round(end - start)
                logger.error(
                    "Database error during script execution",
                    script_name=script.name,
                    script_path=script.file_path.as_posix(),
                    script_type=script.type,
                    error_message=str(e),
                )

                # Record the failed execution in change history
                self.record_change_history(
                    script=script,
                    checksum=checksum,
                    execution_time=execution_time,
                    status="Failed",
                    logger=logger,
                    query_tag=script_query_tag,
                )

                raise ScriptExecutionError(
                    script_name=script.name,
                    script_path=script.file_path,
                    script_type=script.type,
                    error_message=f"Database error: {str(e)}",
                    original_exception=e,
                ) from e

            except Exception as e:
                # Unexpected errors
                end = time.time()
                execution_time = round(end - start)
                logger.error(
                    "Unexpected error during script execution",
                    script_name=script.name,
                    script_path=script.file_path.as_posix(),
                    script_type=script.type,
                    error_message=str(e),
                    error_type=type(e).__name__,
                )

                # Record the failed execution in change history
                self.record_change_history(
                    script=script,
                    checksum=checksum,
                    execution_time=execution_time,
                    status="Failed",
                    logger=logger,
                    query_tag=script_query_tag,
                )

                raise ScriptExecutionError(
                    script_name=script.name,
                    script_path=script.file_path,
                    script_type=script.type,
                    error_message=f"Unexpected error: {str(e)}",
                    original_exception=e,
                ) from e
            self.reset_query_tag(logger=logger)
            self.reset_session(logger=logger)
            end = time.time()
            execution_time = round(end - start)

        # Record the successful script execution in change history
        self.record_change_history(
            script=script,
            checksum=checksum,
            execution_time=execution_time,
            status="Success",
            logger=logger,
            query_tag=script_query_tag,
        )

    def record_change_history(
        self,
        script: VersionedScript
        | RepeatableScript
        | AlwaysScript
        | VersionedCLIScript
        | RepeatableCLIScript
        | AlwaysCLIScript,
        checksum: str,
        execution_time: int,
        status: str,
        logger: structlog.BoundLogger,
        query_tag: str | None = None,
    ) -> None:
        """
        Record a script execution in the change history table.

        This method is used by both SQL scripts (via apply_change_script) and
        CLI scripts (called directly from deploy.py after CLI execution).

        Args:
            script: The script that was executed
            checksum: SHA-224 checksum of the rendered script content
            execution_time: Execution time in seconds
            status: Execution status (e.g., "Success")
            logger: Logger instance for this operation
            query_tag: Query tag assigned to the script execution
        """
        if self.change_history_table is None:
            raise ValueError("change_history_table is required for deployment operations")

        query_tag_column = ""
        query_tag_placeholder = ""
        if self._change_history_has_query_tag:
            query_tag_column = ",\n                QUERY_TAG"
            query_tag_placeholder = ", %s"

        query = f"""\
            INSERT INTO {self.change_history_table.fully_qualified} (
                VERSION,
                DESCRIPTION,
                SCRIPT,
                SCRIPT_TYPE,
                CHECKSUM,
                EXECUTION_TIME,
                STATUS,
                INSTALLED_BY,
                INSTALLED_ON{query_tag_column}
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP{query_tag_placeholder})
        """
        params = (
            getattr(script, "version", ""),
            script.description,
            script.name,
            script.type,
            checksum,
            execution_time,
            status,
            self.user,
        )
        if self._change_history_has_query_tag:
            params += (query_tag,)

        logger.debug("Recording change history", params=params)
        self._execute_parameterized(dedent(query), params, logger)
