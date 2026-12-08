"""Opt-in tests against Snowflake for multi-statement execution."""

import os
from pathlib import Path

import pytest
import snowflake.connector.errors
import structlog
from jinja2 import DictLoader

from schemachange.JinjaTemplateProcessor import JinjaTemplateProcessor
from schemachange.session.SnowflakeSession import SnowflakeSession

pytestmark = pytest.mark.skipif(
    os.environ.get("SCHEMACHANGE_SNOWFLAKE_INTEGRATION") != "1",
    reason="set SCHEMACHANGE_SNOWFLAKE_INTEGRATION=1 to run against Snowflake",
)


@pytest.fixture
def session():
    session = SnowflakeSession(
        account=os.environ["SNOWFLAKE_ACCOUNT"],
        user=os.environ["SNOWFLAKE_USER"],
        password=os.environ["SNOWFLAKE_PASSWORD"],
        role=os.environ["SNOWFLAKE_ROLE"],
        warehouse=os.environ["SNOWFLAKE_WAREHOUSE"],
        database=os.environ["SNOWFLAKE_DATABASE"],
        schema="PUBLIC",
        schemachange_version="integration-test",
        application="schemachange",
        logger=structlog.get_logger(),
    )
    yield session
    session.con.close()


def execute(session, sql):
    return session.execute_snowflake_query(sql, logger=session.logger, fetch_results=True)


def test_multiple_results_and_session_changes(session):
    results = execute(session, "SET SCHEMACHANGE_TEST_VAR = 41; SELECT $SCHEMACHANGE_TEST_VAR + 1; SELECT 'a;b'")
    assert results[1:] == [[(42,)], [("a;b",)]]
    assert execute(session, "SELECT $SCHEMACHANGE_TEST_VAR") == [[(41,)]]
    assert execute(session, "USE SCHEMA PUBLIC; SELECT CURRENT_SCHEMA()")[1] == [("PUBLIC",)]


@pytest.mark.parametrize(
    "sql",
    [
        "BEGIN RETURN 42; END;",
        "SELECT 1; BEGIN RETURN 42; END; SELECT 3;",
        "EXECUTE IMMEDIATE $$ BEGIN RETURN 42; END; $$;",
    ],
)
def test_scripting_blocks(session, sql):
    processor = JinjaTemplateProcessor(Path("."))
    processor.override_loader(DictLoader({"test.sql": sql}))
    results = execute(session, processor.render("test.sql", {}, preserve_final_semicolon=True))
    assert [(42,)] in results


@pytest.mark.parametrize("tail", ["-- trailing comment", "/* trailing; comment */", "-- first\n/* second */"])
def test_rendered_trailing_comments(session, tail):
    processor = JinjaTemplateProcessor(Path("."))
    processor.override_loader(DictLoader({"test.sql": f"SELECT 1; {tail}"}))
    content = processor.render("test.sql", {}, preserve_final_semicolon=True)
    assert execute(session, content) == [[(1,)]]


def test_empty_and_comment_only_scripts(session):
    processor = JinjaTemplateProcessor(Path("."))
    for sql in ("", " \n ", "-- comment only", "/* comment only */;"):
        processor.override_loader(DictLoader({"test.sql": sql}))
        with pytest.raises(ValueError):
            processor.render("test.sql", {})
    assert execute(session, " \n ") == []


def test_failure_rolls_back_dml_and_stops_later_statements(session):
    execute(session, "CREATE TEMPORARY TABLE SCHEMACHANGE_MULTI_TEST (id INTEGER)")
    with pytest.raises(snowflake.connector.errors.ProgrammingError):
        execute(
            session,
            "INSERT INTO SCHEMACHANGE_MULTI_TEST VALUES (1); "
            "INSERT INTO SCHEMACHANGE_MULTI_TEST VALUES ('not an integer'); "
            "INSERT INTO SCHEMACHANGE_MULTI_TEST VALUES (2)",
        )
    assert execute(session, "SELECT id FROM SCHEMACHANGE_MULTI_TEST") == [[]]


def test_explicit_transaction_and_ddl_commit(session):
    execute(session, "CREATE TEMPORARY TABLE SCHEMACHANGE_MULTI_TEST (id INTEGER)")
    execute(
        session,
        "BEGIN TRANSACTION; INSERT INTO SCHEMACHANGE_MULTI_TEST VALUES (1); ROLLBACK;",
    )
    assert execute(session, "SELECT id FROM SCHEMACHANGE_MULTI_TEST") == [[]]

    with pytest.raises(snowflake.connector.errors.ProgrammingError):
        execute(
            session,
            "CREATE TEMPORARY TABLE SCHEMACHANGE_DDL_TEST (id INTEGER); SELECT * FROM SCHEMACHANGE_NONEXISTENT_TABLE",
        )
    assert execute(session, "SELECT COUNT(*) FROM SCHEMACHANGE_DDL_TEST") == [[(0,)]]
