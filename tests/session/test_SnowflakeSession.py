from __future__ import annotations

import hashlib
from collections import defaultdict
from pathlib import Path
from unittest import mock

import pytest
import snowflake.connector.errors
import structlog

from schemachange.config.ChangeHistoryTable import ChangeHistoryTable
from schemachange.ScriptExecutionError import ScriptExecutionError
from schemachange.session.Script import RepeatableScript, VersionedScript
from schemachange.session.SnowflakeSession import SnowflakeSession


@pytest.fixture
def session() -> SnowflakeSession:
    change_history_table = ChangeHistoryTable()
    logger = structlog.testing.CapturingLogger()

    with mock.patch("snowflake.connector.connect") as mock_connect:
        # Mock the connection object
        mock_conn = mock.Mock()
        mock_conn.account = "account"
        mock_conn.user = "user"
        mock_conn.role = "role"
        mock_conn.warehouse = "warehouse"
        mock_conn.database = None
        mock_conn.schema = None
        mock_conn.session_id = "session_123"
        mock_connect.return_value = mock_conn

        with mock.patch("schemachange.session.SnowflakeSession.get_snowflake_identifier_string"):
            # noinspection PyTypeChecker
            return SnowflakeSession(
                user="user",
                account="account",
                role="role",
                warehouse="warehouse",
                schemachange_version="3.6.1.dev",
                application="schemachange",
                change_history_table=change_history_table,
                logger=logger,
            )


def cursor_returning(rows: list) -> mock.MagicMock:
    """A mock cursor that is iterable over `rows` and records execute() calls."""
    cursor = mock.MagicMock()
    cursor.__iter__.return_value = iter(rows)
    return cursor


class TestSnowflakeSession:
    def test_fetch_versioned_scripts_keeps_latest_success_across_cursors(self, session: SnowflakeSession):
        # Rows arrive newest first, even when the result spans multiple cursors.
        with mock.patch.object(session, "execute_snowflake_query") as query:
            query.return_value = [
                [("1.2.0", "V1.2.0__example.sql", "new-checksum")],
                [
                    ("1.10.0", "V1.10.0__later.sql", "later-checksum"),
                    ("1.2.0", "V1.2.0__example.sql", "old-checksum"),
                ],
            ]
            history, maximum = session.fetch_versioned_scripts()

        assert history["V1.2.0__example.sql"]["checksum"] == "new-checksum"
        assert history["V1.10.0__later.sql"]["checksum"] == "later-checksum"
        assert maximum == "1.10.0"
        # Failed re-executions must not replace the last successful checksum.
        assert "STATUS = 'Success'" in query.call_args.args[0]
        assert "ORDER BY INSTALLED_ON DESC" in query.call_args.args[0]

    @pytest.mark.parametrize(
        "block",
        [
            "DECLARE\n    a INTEGER DEFAULT 1;\nBEGIN\n    a := a + 1;\n    RETURN a;\nEND;",
            (
                "CREATE OR REPLACE PROCEDURE p()\nRETURNS VARCHAR\nLANGUAGE SQL\nAS\n"
                "BEGIN\n    TRUNCATE TABLE t;\n    INSERT INTO t VALUES (1);\n    RETURN 'ok';\nEND;"
            ),
            (
                "CREATE OR REPLACE TASK tk WAREHOUSE = wh SCHEDULE = '5 MINUTE'\nAS\n"
                "BEGIN\n    CALL p();\n    INSERT INTO log VALUES (1);\nEND;"
            ),
        ],
    )
    def test_execute_snowflake_query_sends_begin_end_block_unsplit(self, session: SnowflakeSession, block):
        """Regression (#421): a BEGIN...END fragment must reach Snowflake as ONE command.

        connection.execute_string() re-splits its input on every ';' with the connector's
        own splitter, which cut the block at its first inner semicolon (001003 syntax error).
        """
        session.con.reset_mock()

        session.execute_snowflake_query(block, logger=session.logger)

        session.con.execute_string.assert_not_called()
        executed = [call.args[0] for call in session.con.cursor.return_value.execute.call_args_list]
        assert executed == [block]

    def test_execute_snowflake_query_one_cursor_per_statement_in_order(self, session: SnowflakeSession):
        """Ordinary multi-statement SQL still runs one statement per execute, in order."""
        session.con.reset_mock()
        cursors = [mock.MagicMock(name=f"cursor_{i}") for i in range(3)]
        session.con.cursor.side_effect = cursors

        results = session.execute_snowflake_query(
            "CREATE TABLE a (id INT);\nINSERT INTO a VALUES (1);\nSELECT * FROM a;",
            logger=session.logger,
        )

        assert results == cursors
        assert [c.execute.call_args.args[0] for c in cursors] == [
            "CREATE TABLE a (id INT);",
            "INSERT INTO a VALUES (1);",
            "SELECT * FROM a;",
        ]

    def test_execute_snowflake_query_keeps_cursors_open_for_callers(self, session: SnowflakeSession):
        """Callers iterate the returned cursors after the call, so they must not be closed."""
        session.con.reset_mock()
        cursor = cursor_returning([("row",)])
        session.con.cursor.return_value = cursor

        results = session.execute_snowflake_query("SELECT 1;", logger=session.logger)

        cursor.close.assert_not_called()
        assert [list(c) for c in results] == [[("row",)]]

    def test_execute_snowflake_query_commits_once_after_all_statements(self, session: SnowflakeSession):
        session.con.reset_mock()

        session.execute_snowflake_query("SELECT 1;\nSELECT 2;", logger=session.logger)

        assert session.con.cursor.return_value.execute.call_count == 2
        session.con.commit.assert_called_once()
        session.con.rollback.assert_not_called()

    def test_execute_snowflake_query_rolls_back_when_a_statement_fails(self, session: SnowflakeSession):
        session.con.reset_mock()
        session.con.cursor.return_value.execute.side_effect = [
            None,
            snowflake.connector.errors.ProgrammingError(msg="boom", errno=1003, sqlstate="42000"),
        ]

        with pytest.raises(snowflake.connector.errors.ProgrammingError):
            session.execute_snowflake_query("SELECT 1;\nSELECT BAD;", logger=session.logger)

        session.con.rollback.assert_called_once()
        session.con.commit.assert_not_called()

    @pytest.mark.parametrize("has_query_tag", [False, True])
    def test_fetch_change_history_metadata_exists(self, session: SnowflakeSession, has_query_tag: bool):
        # Initialization runs its USE commands through execute_string; queries run through cursor.execute
        cursor = cursor_returning([["created", "last_altered", has_query_tag]])
        session.con.cursor.return_value = cursor

        result = session.fetch_change_history_metadata()

        assert result == {
            "created": "created",
            "last_altered": "last_altered",
            "has_query_tag": has_query_tag,
        }
        assert cursor.execute.call_count == 1

    def test_fetch_change_history_metadata_does_not_exist(self, session: SnowflakeSession):
        cursor = cursor_returning([])
        session.con.cursor.return_value = cursor

        result = session.fetch_change_history_metadata()

        assert result == {}
        assert cursor.execute.call_count == 1

    def test_snowflake_session_with_additional_params_from_yaml_v2(self):
        """Test that additional_snowflake_params from YAML v2 are passed to connector."""
        change_history_table = ChangeHistoryTable()
        logger = structlog.testing.CapturingLogger()

        additional_params = {
            "client-session-keep-alive": True,
            "login-timeout": 60,
            "network-timeout": 120,
        }

        with mock.patch("snowflake.connector.connect") as mock_connect:
            with mock.patch("schemachange.session.SnowflakeSession.get_snowflake_identifier_string"):
                # noinspection PyTypeChecker
                SnowflakeSession(
                    user="user",
                    account="account",
                    role="role",
                    warehouse="warehouse",
                    schemachange_version="3.6.1.dev",
                    application="schemachange",
                    change_history_table=change_history_table,
                    logger=logger,
                    additional_snowflake_params=additional_params,
                )

                # Verify snowflake.connector.connect was called with additional params
                call_kwargs = mock_connect.call_args.kwargs
                assert call_kwargs["client_session_keep_alive"] is True
                assert call_kwargs["login_timeout"] == 60
                assert call_kwargs["network_timeout"] == 120

    def test_snowflake_session_with_additional_params_from_env(self):
        """Test that additional_snowflake_params from env vars are passed to connector."""
        change_history_table = ChangeHistoryTable()
        logger = structlog.testing.CapturingLogger()

        additional_params = {
            "client_session_keep_alive": True,
            "login_timeout": 60,
        }

        with mock.patch("snowflake.connector.connect") as mock_connect:
            with mock.patch("schemachange.session.SnowflakeSession.get_snowflake_identifier_string"):
                # noinspection PyTypeChecker
                SnowflakeSession(
                    user="user",
                    account="account",
                    role="role",
                    warehouse="warehouse",
                    schemachange_version="3.6.1.dev",
                    application="schemachange",
                    change_history_table=change_history_table,
                    logger=logger,
                    additional_snowflake_params=additional_params,
                )

                # Verify snowflake.connector.connect was called with additional params
                call_kwargs = mock_connect.call_args.kwargs
                assert call_kwargs["client_session_keep_alive"] is True
                assert call_kwargs["login_timeout"] == 60

    def test_snowflake_session_explicit_params_override_additional_params(self):
        """Test that explicit params override additional_snowflake_params."""
        change_history_table = ChangeHistoryTable()
        logger = structlog.testing.CapturingLogger()

        # additional_params has account, but explicit param should win
        additional_params = {
            "account": "additional_account",
            "client_session_keep_alive": True,
        }

        with mock.patch("snowflake.connector.connect") as mock_connect:
            with mock.patch("schemachange.session.SnowflakeSession.get_snowflake_identifier_string"):
                # noinspection PyTypeChecker
                SnowflakeSession(
                    user="explicit_user",
                    account="explicit_account",  # Explicit param should override
                    role="explicit_role",
                    warehouse="warehouse",
                    schemachange_version="3.6.1.dev",
                    application="schemachange",
                    change_history_table=change_history_table,
                    logger=logger,
                    additional_snowflake_params=additional_params,
                )

                # Verify explicit params win
                call_kwargs = mock_connect.call_args.kwargs
                assert call_kwargs["account"] == "explicit_account"
                assert call_kwargs["user"] == "explicit_user"
                assert call_kwargs["role"] == "explicit_role"
                # But additional param still passes through
                assert call_kwargs["client_session_keep_alive"] is True

    def test_snowflake_session_no_additional_params(self):
        """Test that SnowflakeSession works without additional_snowflake_params."""
        change_history_table = ChangeHistoryTable()
        logger = structlog.testing.CapturingLogger()

        with mock.patch("snowflake.connector.connect") as mock_connect:
            with mock.patch("schemachange.session.SnowflakeSession.get_snowflake_identifier_string"):
                # noinspection PyTypeChecker
                SnowflakeSession(
                    user="user",
                    account="account",
                    role="role",
                    warehouse="warehouse",
                    schemachange_version="3.6.1.dev",
                    application="schemachange",
                    change_history_table=change_history_table,
                    logger=logger,
                    additional_snowflake_params=None,  # Explicit None
                )

                # Verify connector was called with basic params
                call_kwargs = mock_connect.call_args.kwargs
                assert call_kwargs["account"] == "account"
                assert call_kwargs["user"] == "user"
                # No additional params should be present
                assert "client_session_keep_alive" not in call_kwargs
                assert "login_timeout" not in call_kwargs

    def test_get_script_metadata_with_missing_change_history_table_dry_run(self, session: SnowflakeSession):
        """
        Test that get_script_metadata returns empty defaultdict when table doesn't exist during dry-run.

        This enables first-time deployments with --dry-run --create-change-history-table
        to preview changes without requiring the change history table to exist yet.
        """
        # Mock that table doesn't exist (returns empty dict)
        with mock.patch.object(session, "fetch_change_history_metadata", return_value={}):
            with mock.patch.object(session, "change_history_schema_exists", return_value=True):
                with mock.patch.object(session, "create_change_history_schema"):
                    with mock.patch.object(session, "create_change_history_table"):
                        versioned_scripts, r_scripts_checksum, max_published_version = session.get_script_metadata(
                            create_change_history_table=True, dry_run=True
                        )

        # Should return defaultdict(dict) for versioned_scripts to avoid AttributeError
        assert isinstance(versioned_scripts, defaultdict)
        assert versioned_scripts.default_factory is dict
        assert r_scripts_checksum is None
        assert max_published_version is None

    def test_get_script_metadata_defaultdict_get_returns_none(self, session: SnowflakeSession):
        """
        Test that defaultdict(dict).get(key) returns None for missing keys.

        This is critical because deploy.py uses versioned_scripts.get(script_name) and expects
        None for scripts that haven't been applied yet when change history table doesn't exist.
        """
        # Mock that table doesn't exist (returns empty dict)
        with mock.patch.object(session, "fetch_change_history_metadata", return_value={}):
            with mock.patch.object(session, "change_history_schema_exists", return_value=True):
                with mock.patch.object(session, "create_change_history_schema"):
                    with mock.patch.object(session, "create_change_history_table"):
                        versioned_scripts, _, _ = session.get_script_metadata(
                            create_change_history_table=True, dry_run=True
                        )

        # .get() should return None (standard dict behavior, doesn't trigger default factory)
        result = versioned_scripts.get("V1.0.0__test_script.sql")
        assert result is None

        # Verify __getitem__ would trigger factory (not used by deploy.py)
        result2 = versioned_scripts["V1.0.0__new_script.sql"]
        assert result2 == {}  # Default factory returns empty dict

    def test_get_script_metadata_error_when_table_missing_without_create_flag(self, session: SnowflakeSession):
        """
        Test that get_script_metadata raises clear error when table doesn't exist and create flag is False.

        Regression test for bug: fetch_change_history_metadata returns {} (empty dict), not None.
        """
        with mock.patch.object(session, "fetch_change_history_metadata", return_value={}):
            with pytest.raises(ValueError, match="Unable to find change history table"):
                session.get_script_metadata(create_change_history_table=False, dry_run=True)

    @pytest.mark.parametrize(
        "create_flag,dry_run_flag,table_exists,should_error,error_match",
        [
            # Normal operations - simple 4.1.0 behavior
            (False, False, True, False, None),  # Normal deploy, table exists
            (
                False,
                False,
                False,
                True,
                "Unable to find change history table",
            ),  # Normal deploy, no table, no create → ERROR
            (False, True, True, False, None),  # Dry-run, table exists
            (
                False,
                True,
                False,
                True,
                "Unable to find change history table",
            ),  # Dry-run, no table, no create → ERROR
            (True, False, True, False, None),  # Normal deploy with create flag, table exists
            (
                True,
                False,
                False,
                False,
                None,
            ),  # Table missing, create=true → CREATE (4.1.0 behavior)
            (True, True, True, False, None),  # Dry-run with create flag, table exists
            (
                True,
                True,
                False,
                False,
                None,
            ),  # Dry-run, create=true, no table → CREATE (4.1.0 behavior)
        ],
    )
    def test_get_script_metadata_flag_combinations(
        self,
        session: SnowflakeSession,
        create_flag,
        dry_run_flag,
        table_exists,
        should_error,
        error_match,
    ):
        """Test all combinations of create_change_history_table and dry_run flags."""
        metadata = {"last_altered": "2025-11-14"} if table_exists else {}

        with mock.patch.object(session, "fetch_change_history_metadata", return_value=metadata):
            with mock.patch.object(session, "change_history_schema_exists", return_value=True):
                with mock.patch.object(session, "create_change_history_schema"):
                    with mock.patch.object(session, "create_change_history_table"):
                        with mock.patch.object(session, "fetch_versioned_scripts", return_value=({}, None)):
                            with mock.patch.object(session, "fetch_repeatable_scripts", return_value={}):
                                if should_error:
                                    with pytest.raises(ValueError, match=error_match):
                                        session.get_script_metadata(
                                            create_change_history_table=create_flag,
                                            dry_run=dry_run_flag,
                                        )
                                else:
                                    versioned_scripts, _, _ = session.get_script_metadata(
                                        create_change_history_table=create_flag,
                                        dry_run=dry_run_flag,
                                    )
                                    assert versioned_scripts is not None

    def test_missing_table_with_create_flag_creates_table(self, session: SnowflakeSession):
        """Test that missing table with create=true creates table and returns empty metadata (4.1.0 behavior)."""
        with mock.patch.object(session, "fetch_change_history_metadata", return_value={}):
            with mock.patch.object(session, "change_history_schema_exists", return_value=True):
                with mock.patch.object(session, "create_change_history_schema"):
                    with mock.patch.object(session, "create_change_history_table") as mock_create_table:
                        versioned_scripts, r_scripts, max_version = session.get_script_metadata(
                            create_change_history_table=True,
                            dry_run=False,
                        )

                        # Should create the table
                        mock_create_table.assert_called_once_with(dry_run=False)
                        # Should return empty metadata (all scripts are new)
                        assert len(versioned_scripts) == 0
                        assert r_scripts is None
                        assert max_version is None

    def test_missing_table_with_create_flag_dry_run(self, session: SnowflakeSession):
        """Test that missing table with create=true and dry_run logs correctly."""
        with mock.patch.object(session, "fetch_change_history_metadata", return_value={}):
            with mock.patch.object(session, "change_history_schema_exists", return_value=True):
                with mock.patch.object(session, "create_change_history_schema"):
                    with mock.patch.object(session, "create_change_history_table") as mock_create_table:
                        versioned_scripts, _, _ = session.get_script_metadata(
                            create_change_history_table=True,
                            dry_run=True,
                        )

                        # Should still call create_change_history_table (it will log but not execute)
                        mock_create_table.assert_called_once_with(dry_run=True)
                        # Should return empty metadata
                        assert len(versioned_scripts) == 0

    def test_initialize_session_context_all_parameters(self):
        """Test session initialization with all context parameters (role, warehouse, database, schema)."""
        change_history_table = ChangeHistoryTable()
        logger = structlog.testing.CapturingLogger()

        with mock.patch("snowflake.connector.connect") as mock_connect:
            mock_conn = mock.Mock()
            mock_conn.account = "test_account"
            mock_conn.user = "test_user"
            mock_conn.role = "TEST_ROLE"
            mock_conn.warehouse = "TEST_WH"
            mock_conn.database = "TEST_DB"
            mock_conn.schema = "TEST_SCHEMA"
            mock_conn.session_id = "session_123"
            mock_connect.return_value = mock_conn

            session = SnowflakeSession(
                user="test_user",
                account="test_account",
                role="TEST_ROLE",
                warehouse="TEST_WH",
                database="TEST_DB",
                schema="TEST_SCHEMA",
                schemachange_version="4.3.0",
                application="schemachange",
                change_history_table=change_history_table,
                logger=logger,
            )

            # Verify session object was created successfully
            assert session is not None
            assert session.warehouse == "TEST_WH"
            assert session.role == "TEST_ROLE"

            # Verify execute_string was called for session initialization
            assert mock_conn.execute_string.call_count == 1

            # Verify all USE commands were executed
            executed_query = mock_conn.execute_string.call_args[0][0]
            assert "USE ROLE IDENTIFIER('TEST_ROLE');" in executed_query
            assert "USE WAREHOUSE IDENTIFIER('TEST_WH');" in executed_query
            assert "USE DATABASE IDENTIFIER('TEST_DB');" in executed_query
            assert "USE SCHEMA IDENTIFIER('TEST_SCHEMA');" in executed_query

    def test_initialize_session_context_warehouse_only(self):
        """Test session initialization with only warehouse parameter (issue #233, #235)."""
        change_history_table = ChangeHistoryTable()
        logger = structlog.testing.CapturingLogger()

        with mock.patch("snowflake.connector.connect") as mock_connect:
            mock_conn = mock.Mock()
            mock_conn.account = "test_account"
            mock_conn.user = "test_user"
            mock_conn.role = None
            mock_conn.warehouse = "DEPLOY_WH"
            mock_conn.database = None
            mock_conn.schema = None
            mock_conn.session_id = "session_123"
            mock_connect.return_value = mock_conn

            session = SnowflakeSession(
                user="test_user",
                account="test_account",
                warehouse="DEPLOY_WH",
                schemachange_version="4.3.0",
                application="schemachange",
                change_history_table=change_history_table,
                logger=logger,
            )

            # Verify session object was created successfully
            assert session is not None
            assert session.warehouse == "DEPLOY_WH"
            assert session.role is None

            # Verify execute_string was called for warehouse initialization
            assert mock_conn.execute_string.call_count == 1

            # Verify only USE WAREHOUSE was executed
            executed_query = mock_conn.execute_string.call_args[0][0]
            assert "USE WAREHOUSE IDENTIFIER('DEPLOY_WH');" in executed_query
            assert "USE ROLE" not in executed_query
            assert "USE DATABASE" not in executed_query
            assert "USE SCHEMA" not in executed_query

    def test_initialize_session_context_no_parameters(self):
        """Test session initialization with no context parameters doesn't execute USE commands."""
        change_history_table = ChangeHistoryTable()
        logger = structlog.testing.CapturingLogger()

        with mock.patch("snowflake.connector.connect") as mock_connect:
            mock_conn = mock.Mock()
            mock_conn.account = "test_account"
            mock_conn.user = "test_user"
            mock_conn.role = None
            mock_conn.warehouse = None
            mock_conn.database = None
            mock_conn.schema = None
            mock_conn.session_id = "session_123"
            mock_connect.return_value = mock_conn

            session = SnowflakeSession(
                user="test_user",
                account="test_account",
                schemachange_version="4.3.0",
                application="schemachange",
                change_history_table=change_history_table,
                logger=logger,
            )

            # Verify session object was created successfully
            assert session is not None

            # Verify execute_string was NOT called (no USE commands needed)
            assert mock_conn.execute_string.call_count == 0

    def test_initialize_session_context_handles_errors(self):
        """Test session initialization handles errors gracefully with helpful message."""
        change_history_table = ChangeHistoryTable()
        logger = structlog.testing.CapturingLogger()

        with mock.patch("snowflake.connector.connect") as mock_connect:
            mock_conn = mock.Mock()
            mock_conn.account = "test_account"
            mock_conn.user = "test_user"
            mock_conn.role = "INVALID_ROLE"
            mock_conn.warehouse = "TEST_WH"
            mock_conn.database = "TEST_DB"
            mock_conn.schema = "TEST_SCHEMA"
            mock_conn.session_id = "session_123"

            # Simulate error when executing USE commands
            mock_conn.execute_string.side_effect = Exception("Insufficient privileges")
            mock_connect.return_value = mock_conn

            with pytest.raises(ValueError, match="Failed to initialize Snowflake session context"):
                _ = SnowflakeSession(
                    user="test_user",
                    account="test_account",
                    role="INVALID_ROLE",
                    warehouse="TEST_WH",
                    database="TEST_DB",
                    schema="TEST_SCHEMA",
                    schemachange_version="4.3.0",
                    application="schemachange",
                    change_history_table=change_history_table,
                    logger=logger,
                )

    def test_missing_warehouse_connects_but_queries_will_fail(self):
        """Test that connection succeeds without warehouse, but operations requiring warehouse will fail."""
        change_history_table = ChangeHistoryTable()
        logger = structlog.testing.CapturingLogger()

        with mock.patch("snowflake.connector.connect") as mock_connect:
            mock_conn = mock.Mock()
            mock_conn.account = "test_account"
            mock_conn.user = "test_user"
            mock_conn.role = "TEST_ROLE"
            mock_conn.warehouse = None  # No warehouse specified
            mock_conn.database = "TEST_DB"
            mock_conn.schema = "TEST_SCHEMA"
            mock_conn.session_id = "session_123"
            mock_connect.return_value = mock_conn

            # Connection should succeed
            session = SnowflakeSession(
                user="test_user",
                account="test_account",
                role="TEST_ROLE",
                warehouse=None,  # No warehouse
                database="TEST_DB",
                schema="TEST_SCHEMA",
                schemachange_version="4.3.0",
                application="schemachange",
                change_history_table=change_history_table,
                logger=logger,
            )

            # Verify execute_string was called (for role, database, schema - but not warehouse)
            assert mock_conn.execute_string.call_count == 1
            executed_query = mock_conn.execute_string.call_args[0][0]
            assert "USE ROLE IDENTIFIER('TEST_ROLE');" in executed_query
            assert "USE DATABASE IDENTIFIER('TEST_DB');" in executed_query
            assert "USE SCHEMA IDENTIFIER('TEST_SCHEMA');" in executed_query
            assert "USE WAREHOUSE" not in executed_query  # Warehouse should NOT be in query

            # Now simulate a query that requires warehouse (like fetching change history)
            mock_conn.cursor.return_value.execute.side_effect = Exception(
                "000606 (57P03): No active warehouse selected in the current session. "
                "Select an active warehouse with the 'use warehouse' command."
            )

            # This would fail with warehouse error
            with pytest.raises(Exception, match="No active warehouse selected"):
                session.fetch_change_history_metadata()

    def test_missing_all_context_parameters_allows_connection(self):
        """Test that connection can be established without any context parameters."""
        change_history_table = ChangeHistoryTable()
        logger = structlog.testing.CapturingLogger()

        with mock.patch("snowflake.connector.connect") as mock_connect:
            mock_conn = mock.Mock()
            mock_conn.account = "test_account"
            mock_conn.user = "test_user"
            mock_conn.role = None
            mock_conn.warehouse = None
            mock_conn.database = None
            mock_conn.schema = None
            mock_conn.session_id = "session_123"
            mock_connect.return_value = mock_conn

            # Connection should succeed
            session = SnowflakeSession(
                user="test_user",
                account="test_account",
                schemachange_version="4.3.0",
                application="schemachange",
                change_history_table=change_history_table,
                logger=logger,
            )

            # Verify session object was created successfully
            assert session is not None

            # No USE commands should be executed
            assert mock_conn.execute_string.call_count == 0

            # Session object should have None for context parameters
            assert session.role is None
            assert session.warehouse is None
            assert session.database is None
            assert session.schema is None

    def test_warehouse_required_for_schemachange_operations(self):
        """
        Document that warehouse is effectively required for schemachange operations.

        While Snowflake allows connection without a warehouse, schemachange needs one for:
        - Querying INFORMATION_SCHEMA.TABLES (change history lookup)
        - Creating change history table
        - Executing SQL scripts

        This test documents the expected behavior and error message users will see.
        """
        change_history_table = ChangeHistoryTable()
        logger = structlog.testing.CapturingLogger()

        with mock.patch("snowflake.connector.connect") as mock_connect:
            mock_conn = mock.Mock()
            mock_conn.account = "test_account"
            mock_conn.user = "test_user"
            mock_conn.role = None
            mock_conn.warehouse = None  # No warehouse
            mock_conn.database = None
            mock_conn.schema = None
            mock_conn.session_id = "session_123"

            # No USE commands run at init (no context), then the query hits a warehouse error
            mock_conn.cursor.return_value.execute.side_effect = Exception(
                "000606 (57P03): No active warehouse selected in the current session. "
                "Select an active warehouse with the 'use warehouse' command."
            )
            mock_connect.return_value = mock_conn

            session = SnowflakeSession(
                user="test_user",
                account="test_account",
                schemachange_version="4.3.0",
                application="schemachange",
                change_history_table=change_history_table,
                logger=logger,
            )

            # Attempting any schemachange operation will fail
            with pytest.raises(Exception, match="No active warehouse selected"):
                session.fetch_change_history_metadata()

    def test_apply_change_script_programming_error_raises_script_execution_error(self):
        """Test that ProgrammingError in apply_change_script raises ScriptExecutionError."""
        change_history_table = ChangeHistoryTable()
        logger = structlog.testing.CapturingLogger()

        with mock.patch("snowflake.connector.connect") as mock_connect:
            mock_conn = mock.Mock()
            mock_conn.account = "test_account"
            mock_conn.user = "test_user"
            mock_conn.role = "test_role"
            mock_conn.warehouse = "test_warehouse"
            mock_conn.database = "test_db"
            mock_conn.schema = "test_schema"
            mock_conn.session_id = "session_123"

            # Simulate SQL syntax error
            sql_error = snowflake.connector.errors.ProgrammingError(
                msg="SQL compilation error: syntax error line 1 at position 7 unexpected 'BAD'",
                errno=1003,
                sqlstate="42000",
            )

            def side_effect_func(query, *args, **kwargs):
                # Allow reset_query_tag calls to succeed; fail on actual script content
                if "SELECT BAD SYNTAX" in query:
                    raise sql_error
                return None

            mock_conn.cursor.return_value.execute.side_effect = side_effect_func
            mock_cursor = mock.Mock()
            mock_conn.cursor.return_value.__enter__ = mock.Mock(return_value=mock_cursor)
            mock_conn.cursor.return_value.__exit__ = mock.Mock(return_value=False)
            mock_connect.return_value = mock_conn

            with mock.patch("schemachange.session.SnowflakeSession.get_snowflake_identifier_string"):
                session = SnowflakeSession(
                    user="test_user",
                    account="test_account",
                    role="test_role",
                    warehouse="test_warehouse",
                    database="test_db",
                    schema_name="test_schema",
                    schemachange_version="4.3.0",
                    application="schemachange",
                    change_history_table=change_history_table,
                    logger=logger,
                )

                script = VersionedScript(
                    version="1.0.0",
                    description="test",
                    name="V1.0.0__test.sql",
                    file_path=Path("/scripts/V1.0.0__test.sql"),
                )

                with pytest.raises(ScriptExecutionError) as exc_info:
                    session.apply_change_script(
                        script=script,
                        script_content="SELECT BAD SYNTAX",
                        dry_run=False,
                        logger=logger,
                    )

                error = exc_info.value
                assert error.script_name == "V1.0.0__test.sql"
                assert error.script_type == "V"
                assert error.sql_error_code == 1003
                assert error.sql_state == "42000"
                assert "syntax error" in error.error_message

    def test_apply_change_script_database_error_raises_script_execution_error(self):
        """Test that DatabaseError in apply_change_script raises ScriptExecutionError."""
        change_history_table = ChangeHistoryTable()
        logger = structlog.testing.CapturingLogger()

        with mock.patch("snowflake.connector.connect") as mock_connect:
            mock_conn = mock.Mock()
            mock_conn.account = "test_account"
            mock_conn.user = "test_user"
            mock_conn.role = "test_role"
            mock_conn.warehouse = "test_warehouse"
            mock_conn.database = "test_db"
            mock_conn.schema = "test_schema"
            mock_conn.session_id = "session_123"

            # Simulate database/permission error
            db_error = snowflake.connector.errors.DatabaseError("Insufficient privileges to operate on table")

            def side_effect_func(query, *args, **kwargs):
                # Allow reset_query_tag calls to succeed; fail on actual script content
                if "CREATE TABLE test" in query:
                    raise db_error
                return None

            mock_conn.cursor.return_value.execute.side_effect = side_effect_func
            mock_cursor = mock.Mock()
            mock_conn.cursor.return_value.__enter__ = mock.Mock(return_value=mock_cursor)
            mock_conn.cursor.return_value.__exit__ = mock.Mock(return_value=False)
            mock_connect.return_value = mock_conn

            with mock.patch("schemachange.session.SnowflakeSession.get_snowflake_identifier_string"):
                session = SnowflakeSession(
                    user="test_user",
                    account="test_account",
                    role="test_role",
                    warehouse="test_warehouse",
                    database="test_db",
                    schema_name="test_schema",
                    schemachange_version="4.3.0",
                    application="schemachange",
                    change_history_table=change_history_table,
                    logger=logger,
                )

                script = VersionedScript(
                    version="1.0.0",
                    description="test",
                    name="V1.0.0__test.sql",
                    file_path=Path("/scripts/V1.0.0__test.sql"),
                )

                with pytest.raises(ScriptExecutionError) as exc_info:
                    session.apply_change_script(
                        script=script,
                        script_content="CREATE TABLE test (id INT)",
                        dry_run=False,
                        logger=logger,
                    )

                error = exc_info.value
                assert error.script_name == "V1.0.0__test.sql"
                assert error.script_type == "V"
                assert "Insufficient privileges" in error.error_message

    def test_apply_change_script_dry_run_skips_execution(self):
        """Test that dry-run mode skips script execution."""
        change_history_table = ChangeHistoryTable()
        logger = structlog.testing.CapturingLogger()

        with mock.patch("snowflake.connector.connect") as mock_connect:
            mock_conn = mock.Mock()
            mock_conn.account = "test_account"
            mock_conn.user = "test_user"
            mock_conn.role = "test_role"
            mock_conn.warehouse = "test_warehouse"
            mock_conn.database = "test_db"
            mock_conn.schema = "test_schema"
            mock_conn.session_id = "session_123"
            mock_connect.return_value = mock_conn

            with mock.patch("schemachange.session.SnowflakeSession.get_snowflake_identifier_string"):
                session = SnowflakeSession(
                    user="test_user",
                    account="test_account",
                    role="test_role",
                    warehouse="test_warehouse",
                    database="test_db",
                    schema_name="test_schema",
                    schemachange_version="4.3.0",
                    application="schemachange",
                    change_history_table=change_history_table,
                    logger=logger,
                )

                script = VersionedScript(
                    version="1.0.0",
                    description="test",
                    name="V1.0.0__test.sql",
                    file_path=Path("/scripts/V1.0.0__test.sql"),
                )

                # Should not raise any errors or execute anything
                session.apply_change_script(
                    script=script,
                    script_content="SELECT * FROM test",
                    dry_run=True,
                    logger=logger,
                )

                # Verify execute_string was only called during initialization
                # _initialize_session_context makes 1 call with all 4 USE commands
                assert mock_conn.execute_string.call_count == 1

    def test_apply_change_script_uses_provided_checksum(self):
        """apply_change_script should store the caller-supplied checksum, not recompute from script_content.

        Regression test for #435: R scripts with trailing comments were reapplied
        every deployment because apply_change_script recomputed the checksum on
        post-transformation content (with appended SELECT 1) instead of using the
        pre-transformation checksum passed by deploy.py.
        """
        change_history_table = ChangeHistoryTable()
        logger = structlog.testing.CapturingLogger()

        with mock.patch("snowflake.connector.connect") as mock_connect:
            mock_conn = mock.Mock()
            mock_conn.account = "test_account"
            mock_conn.user = "test_user"
            mock_conn.role = "test_role"
            mock_conn.warehouse = "test_warehouse"
            mock_conn.database = "test_db"
            mock_conn.schema = "test_schema"
            mock_conn.session_id = "session_123"
            mock_connect.return_value = mock_conn

            with mock.patch("schemachange.session.SnowflakeSession.get_snowflake_identifier_string"):
                session = SnowflakeSession(
                    user="test_user",
                    account="test_account",
                    role="test_role",
                    warehouse="test_warehouse",
                    database="test_db",
                    schema_name="test_schema",
                    schemachange_version="4.3.0",
                    application="schemachange",
                    change_history_table=change_history_table,
                    logger=logger,
                )

                # Simulate an R script with a trailing comment
                original_content = "CREATE OR REPLACE VIEW my_view AS SELECT 1;\n-- trailing comment"
                # This is what prepare_for_execution() would produce
                post_transform_content = (
                    "CREATE OR REPLACE VIEW my_view AS SELECT 1;\n"
                    "-- trailing comment\n"
                    "-- schemachange: trailing comment fix\n"
                    "SELECT 1;"
                )

                # The checksum deploy.py computes BEFORE transformation
                pre_transform_checksum = hashlib.sha224(original_content.encode("utf-8")).hexdigest()
                # The (wrong) checksum that would be computed on post-transform content
                post_transform_checksum = hashlib.sha224(post_transform_content.encode("utf-8")).hexdigest()

                assert pre_transform_checksum != post_transform_checksum, "Test setup: checksums must differ"

                script = RepeatableScript(
                    description="Create view",
                    name="R__create_view.sql",
                    file_path=Path("/scripts/R__create_view.sql"),
                )

                with mock.patch.object(session, "record_change_history") as mock_record:
                    session.apply_change_script(
                        script=script,
                        script_content=post_transform_content,
                        dry_run=False,
                        logger=logger,
                        checksum=pre_transform_checksum,
                    )

                # The stored checksum must be the pre-transform one passed by the caller
                mock_record.assert_called_once()
                assert mock_record.call_args.kwargs["checksum"] == pre_transform_checksum

    def test_apply_change_script_falls_back_to_computed_checksum_when_none(self):
        """When checksum is not provided, apply_change_script should compute it from script_content.

        This preserves backward compatibility for callers that don't pass a checksum.
        """
        change_history_table = ChangeHistoryTable()
        logger = structlog.testing.CapturingLogger()

        with mock.patch("snowflake.connector.connect") as mock_connect:
            mock_conn = mock.Mock()
            mock_conn.account = "test_account"
            mock_conn.user = "test_user"
            mock_conn.role = "test_role"
            mock_conn.warehouse = "test_warehouse"
            mock_conn.database = "test_db"
            mock_conn.schema = "test_schema"
            mock_conn.session_id = "session_123"
            mock_connect.return_value = mock_conn

            with mock.patch("schemachange.session.SnowflakeSession.get_snowflake_identifier_string"):
                session = SnowflakeSession(
                    user="test_user",
                    account="test_account",
                    role="test_role",
                    warehouse="test_warehouse",
                    database="test_db",
                    schema_name="test_schema",
                    schemachange_version="4.3.0",
                    application="schemachange",
                    change_history_table=change_history_table,
                    logger=logger,
                )

                script_content = "SELECT 1"
                expected_checksum = hashlib.sha224(script_content.encode("utf-8")).hexdigest()

                script = RepeatableScript(
                    description="Test script",
                    name="R__test.sql",
                    file_path=Path("/scripts/R__test.sql"),
                )

                with mock.patch.object(session, "record_change_history") as mock_record:
                    session.apply_change_script(
                        script=script,
                        script_content=script_content,
                        dry_run=False,
                        logger=logger,
                        # checksum intentionally not provided
                    )

                mock_record.assert_called_once()
                assert mock_record.call_args.kwargs["checksum"] == expected_checksum

    @pytest.mark.parametrize(
        "has_query_tag,query_tag",
        [
            (False, "deployment;script"),
            (True, "deployment;script's-name"),
            (True, None),
        ],
    )
    def test_record_change_history_optional_query_tag(
        self, session: SnowflakeSession, monkeypatch, has_query_tag, query_tag
    ):
        from types import SimpleNamespace

        session._change_history_has_query_tag = has_query_tag

        script = SimpleNamespace(
            version="1.0.0",
            description="Synthetic migration",
            name="V1.0.0__migration.sql",
            type="V",
        )

        captured = []

        def capture(query, params, logger):
            captured.append((query, params))

        monkeypatch.setattr(session, "_execute_parameterized", capture)

        session.record_change_history(
            script=script,
            checksum="synthetic_checksum",
            execution_time=1,
            status="Success",
            logger=session.logger,
            query_tag=query_tag,
        )

        assert len(captured) == 1

        query, params = captured[0]

        if has_query_tag:
            assert "QUERY_TAG" in query
            assert query.count("%s") == 9
            assert len(params) == 9
            assert params[-1] == query_tag
        else:
            assert "QUERY_TAG" not in query
            assert query.count("%s") == 8
            assert len(params) == 8

        if query_tag is not None:
            assert query_tag not in query

    @pytest.mark.parametrize("has_query_tag", [False, True])
    @pytest.mark.parametrize(
        "outcome",
        [
            "success",
            "programming_error",
            "database_error",
            "operational_error",
            "unexpected_error",
            "empty",
            "dry_run",
        ],
    )
    def test_apply_change_script_records_query_tag(
        self, session: SnowflakeSession, monkeypatch, has_query_tag, outcome
    ):
        from pathlib import Path
        from types import SimpleNamespace

        from snowflake.connector.errors import (
            DatabaseError,
            OperationalError,
            ProgrammingError,
        )

        from schemachange.ScriptExecutionError import ScriptExecutionError

        base_tag = "existing;schemachange 4.4.0;deployment"

        session.session_parameters["QUERY_TAG"] = base_tag
        session._change_history_has_query_tag = has_query_tag

        script = SimpleNamespace(
            version="1.0.0",
            description="Synthetic SQL migration",
            name="V1.0.0__script's_name.sql",
            type="V",
            type_desc="versioned",
            file_path=Path("V1.0.0__migration.sql"),
        )

        statements = []
        history = []

        errors = {
            "programming_error": ProgrammingError("synthetic SQL error"),
            "database_error": DatabaseError("synthetic database error"),
            "operational_error": OperationalError("synthetic connection error"),
            "unexpected_error": RuntimeError("synthetic unexpected error"),
        }

        def execute(query, logger):
            statements.append(query)

            if query == "SELECT 1" and outcome in errors:
                raise errors[outcome]

            return []

        def capture(query, params, logger):
            history.append((query, params))

        monkeypatch.setattr(session, "reset_session", lambda logger: None)
        monkeypatch.setattr(session, "execute_snowflake_query", execute)
        monkeypatch.setattr(session, "_execute_parameterized", capture)

        kwargs = {
            "script": script,
            "script_content": "" if outcome == "empty" else "SELECT 1",
            "dry_run": outcome == "dry_run",
            "logger": session.logger,
        }

        if outcome in errors:
            with pytest.raises(ScriptExecutionError):
                session.apply_change_script(**kwargs)
        else:
            session.apply_change_script(**kwargs)

        if outcome == "dry_run":
            assert statements == []
            assert history == []
            return

        assert len(history) == 1

        query, params = history[0]

        expected_status = "Failed" if outcome in errors else "Success"

        assert params[6] == expected_status

        expected_tag = None if outcome == "empty" else f"{base_tag};{script.name}"

        if has_query_tag:
            assert "QUERY_TAG" in query
            assert len(params) == 9
            assert params[-1] == expected_tag
        else:
            assert "QUERY_TAG" not in query
            assert len(params) == 8

        if outcome == "empty":
            assert statements == []
        else:
            escaped_tag = expected_tag.replace("'", "''")
            assert statements[0] == f"ALTER SESSION SET QUERY_TAG = '{escaped_tag}'"

        if outcome == "success":
            assert statements[-1] == f"ALTER SESSION SET QUERY_TAG = '{base_tag}'"

        assert session.session_parameters["QUERY_TAG"] == base_tag

    @pytest.mark.parametrize("has_query_tag", [False, True])
    def test_existing_history_table_query_tag_support(self, session: SnowflakeSession, monkeypatch, has_query_tag):
        monkeypatch.setattr(
            session,
            "fetch_change_history_metadata",
            lambda: {
                "created": "created",
                "last_altered": "last_altered",
                "has_query_tag": has_query_tag,
            },
        )

        monkeypatch.setattr(session, "fetch_versioned_scripts", lambda: ({}, None))
        monkeypatch.setattr(session, "fetch_repeatable_scripts", lambda: {})

        session._change_history_has_query_tag = not has_query_tag

        session.get_script_metadata(
            create_change_history_table=False,
            dry_run=False,
        )

        assert session._change_history_has_query_tag is has_query_tag

    @pytest.mark.parametrize(
        "dry_run,has_query_tag",
        [
            (False, True),
            (False, False),
            (True, False),
        ],
    )
    def test_new_history_table_query_tag_support(self, session: SnowflakeSession, monkeypatch, dry_run, has_query_tag):
        responses = iter(
            [
                {},
                {},
                {"has_query_tag": has_query_tag},
            ]
        )

        metadata_calls = []
        statements = []

        def fetch_metadata():
            metadata_calls.append(True)
            return next(responses)

        def execute(query, logger):
            statements.append(query)
            return []

        monkeypatch.setattr(session, "fetch_change_history_metadata", fetch_metadata)
        monkeypatch.setattr(session, "change_history_schema_exists", lambda: True)
        monkeypatch.setattr(session, "execute_snowflake_query", execute)

        session.get_script_metadata(
            create_change_history_table=True,
            dry_run=dry_run,
        )

        assert session._change_history_has_query_tag is has_query_tag

        if dry_run:
            assert statements == []
            assert len(metadata_calls) == 2
        else:
            assert len(statements) == 1
            assert "QUERY_TAG VARCHAR" in statements[0]
            assert len(metadata_calls) == 3

    @pytest.mark.parametrize(
        "tag,escaped",
        [
            (r"native\new\tag", r"native\\new\\tag"),
            ("owner's-tag", "owner''s-tag"),
            (r"owner's\new", r"owner''s\\new"),
            ("trailing\\", "trailing\\\\"),
        ],
    )
    def test_reset_query_tag_preserves_literal_characters(self, session: SnowflakeSession, monkeypatch, tag, escaped):
        session.session_parameters["QUERY_TAG"] = tag

        statements = []

        def execute(query, logger):
            statements.append(query)

        monkeypatch.setattr(session, "execute_snowflake_query", execute)

        assigned = session.reset_query_tag(
            logger=session.logger,
            extra_tag="script",
        )

        assert assigned == f"{tag};script"
        assert statements == [f"ALTER SESSION SET QUERY_TAG = '{escaped};script'"]
        assert session.session_parameters["QUERY_TAG"] == tag

    def test_record_change_history_logs_params_at_debug(self):
        """Verify record_change_history emits a debug log with bind params for debuggability."""
        change_history_table = ChangeHistoryTable()
        logger = structlog.testing.CapturingLogger()

        with mock.patch("snowflake.connector.connect") as mock_connect:
            mock_conn = mock.Mock()
            mock_conn.account = "test_account"
            mock_conn.user = "test_user"
            mock_conn.role = "test_role"
            mock_conn.warehouse = "test_warehouse"
            mock_conn.database = "test_db"
            mock_conn.schema = "test_schema"
            mock_conn.session_id = "session_123"

            mock_cursor = mock.Mock()
            mock_conn.cursor.return_value.__enter__ = mock.Mock(return_value=mock_cursor)
            mock_conn.cursor.return_value.__exit__ = mock.Mock(return_value=False)
            mock_connect.return_value = mock_conn

            with mock.patch("schemachange.session.SnowflakeSession.get_snowflake_identifier_string"):
                session = SnowflakeSession(
                    user="test_user",
                    account="test_account",
                    role="test_role",
                    warehouse="test_warehouse",
                    database="test_db",
                    schema_name="test_schema",
                    schemachange_version="4.3.0",
                    application="schemachange",
                    change_history_table=change_history_table,
                    logger=logger,
                )

                script = VersionedScript(
                    version="1.0.0",
                    description="test migration",
                    name="V1.0.0__test_migration.sql",
                    file_path=Path("/scripts/V1.0.0__test_migration.sql"),
                )

                session.record_change_history(
                    script=script,
                    checksum="abc123",
                    execution_time=5,
                    status="Success",
                    logger=logger,
                )

                # Find the debug log entry for record_change_history
                debug_calls = [
                    call
                    for call in logger.calls
                    if call.method_name == "debug" and "Recording change history" in str(call.args)
                ]
                assert len(debug_calls) == 1, f"Expected 1 debug log, got {len(debug_calls)}"

                logged_kwargs = debug_calls[0].kwargs
                assert "params" in logged_kwargs, "Debug log should include params for debuggability"
                assert logged_kwargs["params"][0] == "1.0.0"  # version
                assert logged_kwargs["params"][1] == "test migration"  # description
                assert logged_kwargs["params"][2] == "V1.0.0__test_migration.sql"  # script name
                assert logged_kwargs["params"][5] == 5  # execution_time
                assert logged_kwargs["params"][6] == "Success"  # status

    def test_record_change_history_uses_parameterized_query(self):
        """Verify record_change_history passes values as bind params, not interpolated SQL.

        Regression test for CWE-89: a malicious script description containing SQL
        injection payload must be passed as a bind parameter to cursor.execute(),
        never spliced into the SQL string itself.
        """
        change_history_table = ChangeHistoryTable()
        logger = structlog.testing.CapturingLogger()

        with mock.patch("snowflake.connector.connect") as mock_connect:
            mock_conn = mock.Mock()
            mock_conn.account = "test_account"
            mock_conn.user = "test_user"
            mock_conn.role = "test_role"
            mock_conn.warehouse = "test_warehouse"
            mock_conn.database = "test_db"
            mock_conn.schema = "test_schema"
            mock_conn.session_id = "session_123"

            mock_cursor = mock.Mock()
            mock_conn.cursor.return_value.__enter__ = mock.Mock(return_value=mock_cursor)
            mock_conn.cursor.return_value.__exit__ = mock.Mock(return_value=False)
            mock_connect.return_value = mock_conn

            with mock.patch("schemachange.session.SnowflakeSession.get_snowflake_identifier_string"):
                session = SnowflakeSession(
                    user="test_user",
                    account="test_account",
                    role="test_role",
                    warehouse="test_warehouse",
                    database="test_db",
                    schema_name="test_schema",
                    schemachange_version="4.3.0",
                    application="schemachange",
                    change_history_table=change_history_table,
                    logger=logger,
                )

                # Malicious payload in description (derived from filename in real usage)
                injection_payload = "x'; DROP TABLE important_data; --"

                script = VersionedScript(
                    version="1.0.0",
                    description=injection_payload,
                    name="V1.0.0__x.sql",
                    file_path=Path("/scripts/V1.0.0__x.sql"),
                )

                session.record_change_history(
                    script=script,
                    checksum="abc123",
                    execution_time=5,
                    status="Success",
                    logger=logger,
                )

                # cursor.execute must have been called with template + params
                mock_cursor.execute.assert_called_once()
                call_args = mock_cursor.execute.call_args

                executed_sql = call_args[0][0]
                bind_params = call_args[0][1]

                # The SQL template must use %s placeholders, not contain the payload
                assert "%s" in executed_sql, "Query must use bind parameter placeholders"
                assert injection_payload not in executed_sql, "Injection payload must NOT appear in SQL template"

                # The payload must be safely contained in the params tuple
                assert injection_payload in bind_params, "Injection payload must be passed as a bind parameter"

    def test_execute_snowflake_query_logs_programming_error_details(self):
        """Test that execute_snowflake_query logs ProgrammingError details and re-raises."""
        change_history_table = ChangeHistoryTable()

        with mock.patch("snowflake.connector.connect") as mock_connect:
            mock_conn = mock.Mock()
            mock_conn.account = "test_account"
            mock_conn.user = "test_user"
            mock_conn.role = "test_role"
            mock_conn.warehouse = "test_warehouse"
            mock_conn.database = "test_db"
            mock_conn.schema = "test_schema"
            mock_conn.session_id = "session_123"
            mock_connect.return_value = mock_conn

            with mock.patch("schemachange.session.SnowflakeSession.get_snowflake_identifier_string"):
                # Create a capturing logger
                logger = structlog.testing.CapturingLogger()

                session = SnowflakeSession(
                    user="test_user",
                    account="test_account",
                    role="test_role",
                    warehouse="test_warehouse",
                    database="test_db",
                    schema_name="test_schema",
                    schemachange_version="4.3.0",
                    application="schemachange",
                    change_history_table=change_history_table,
                    logger=logger,
                )

                # Simulate SQL syntax error
                sql_error = snowflake.connector.errors.ProgrammingError(
                    msg="SQL compilation error",
                    errno=1003,
                    sqlstate="42000",
                )

                def side_effect_func(query, *args, **kwargs):
                    if "SELECT BAD SYNTAX" in query:
                        raise sql_error
                    return None

                mock_conn.cursor.return_value.execute.side_effect = side_effect_func

                # Create a new logger for this specific test
                test_logger = structlog.testing.CapturingLogger()

                # Should re-raise the error
                with pytest.raises(snowflake.connector.errors.ProgrammingError):
                    session.execute_snowflake_query("SELECT BAD SYNTAX", logger=test_logger)

                # Verify that the method logged the error before re-raising
                # The error should be logged at error level with details
                assert any("error" in str(call).lower() for call in test_logger.calls)

    def test_private_key_file_pwd_passed_to_connector(self):
        """Test that private_key_file_pwd is correctly passed to snowflake.connector.connect (issue #388)."""
        logger = structlog.testing.CapturingLogger()

        with mock.patch("snowflake.connector.connect") as mock_connect:
            mock_conn = mock.Mock()
            mock_conn.account = "test_account"
            mock_conn.user = "test_user"
            mock_conn.role = "test_role"
            mock_conn.warehouse = "test_warehouse"
            mock_conn.database = None
            mock_conn.schema = None
            mock_conn.session_id = "session_123"
            mock_connect.return_value = mock_conn

            with mock.patch("schemachange.session.SnowflakeSession.get_snowflake_identifier_string"):
                # noinspection PyTypeChecker
                SnowflakeSession(
                    user="test_user",
                    account="test_account",
                    role="test_role",
                    warehouse="test_warehouse",
                    schemachange_version="4.3.0",
                    application="schemachange",
                    change_history_table=ChangeHistoryTable(),
                    logger=logger,
                    authenticator="snowflake_jwt",
                    private_key_file="~/.ssh/snowflake_key.p8",
                    private_key_file_pwd="my_secure_passphrase",
                )

                # Verify snowflake.connector.connect was called with private_key_file_pwd
                call_kwargs = mock_connect.call_args.kwargs
                assert call_kwargs["authenticator"] == "snowflake_jwt"
                assert call_kwargs["private_key_file"] == "~/.ssh/snowflake_key.p8"
                assert call_kwargs["private_key_file_pwd"] == "my_secure_passphrase"

    def test_snowflake_session_without_change_history_table(self):
        """Test that SnowflakeSession can be created without change_history_table (for verify command)."""
        logger = structlog.testing.CapturingLogger()

        with mock.patch("snowflake.connector.connect") as mock_connect:
            mock_conn = mock.Mock()
            mock_conn.account = "test_account"
            mock_conn.user = "test_user"
            mock_conn.role = "test_role"
            mock_conn.warehouse = "test_warehouse"
            mock_conn.database = "test_db"
            mock_conn.schema = "test_schema"
            mock_conn.session_id = "session_123"
            mock_connect.return_value = mock_conn

            # Create session without change_history_table (for verify)
            session = SnowflakeSession(
                user="test_user",
                account="test_account",
                role="test_role",
                warehouse="test_warehouse",
                database="test_db",
                schema="test_schema",
                schemachange_version="4.3.0",
                application="schemachange",
                logger=logger,
                change_history_table=None,  # This is what verify command does
            )

            # Verify session was created successfully
            assert session is not None
            assert session.change_history_table is None
            assert session.account == "test_account"

            # Attempting to call deployment methods should raise clear error
            with pytest.raises(ValueError, match="change_history_table is required for deployment operations"):
                session.fetch_change_history_metadata()
