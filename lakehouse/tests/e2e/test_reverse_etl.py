"""
End-to-end integration tests for Reverse-ETL SQLite compiler.
Verifies compiled SQLite database validity, index creation, and query performance.
"""

import os
import re
import sqlite3
import tempfile
import unittest
import unittest.mock


import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lakehouse.src.pipelines.export_sqlite import SQLITE_BENCHMARK_SCHEMA_DDL, export_gold_to_sqlite
from lakehouse.src.pipelines.views import get_k_anonymity_view_sql


def _make_percentile_agg(percentile: float):
    """Linear-interpolated PERCENTILE_CONT aggregate for SQLite test execution."""

    class _PercentileContAgg:
        def __init__(self) -> None:
            self.values: list[float] = []

        def step(self, value) -> None:
            if value is not None:
                self.values.append(float(value))

        def finalize(self):
            if not self.values:
                return None
            sorted_vals = sorted(self.values)
            if len(sorted_vals) == 1:
                return sorted_vals[0]
            idx = (len(sorted_vals) - 1) * percentile
            lo = int(idx)
            hi = min(lo + 1, len(sorted_vals) - 1)
            frac = idx - lo
            return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * frac

    return _PercentileContAgg


def _adapt_view_sql_for_sqlite(view_sql: str, catalog: str) -> str:
    sql = view_sql.strip().rstrip(";")
    sql = re.sub(
        rf"CREATE\s+OR\s+REPLACE\s+VIEW\s+{re.escape(catalog)}\.gold\.",
        "CREATE VIEW gold.",
        sql,
        flags=re.IGNORECASE,
    )
    sql = sql.replace(f"{catalog}.gold.", "gold.")
    for pct, fn in (("0.50", "percentile_cont_50"), ("0.25", "percentile_cont_25"), ("0.75", "percentile_cont_75")):
        sql = re.sub(
            rf"PERCENTILE_CONT\s*\(\s*{pct}\s*\)\s+WITHIN\s+GROUP\s*\(\s*ORDER\s+BY\s+([^)]+)\)",
            rf"{fn}(\1)",
            sql,
            flags=re.IGNORECASE,
        )
    return sql


def _adapt_export_query_for_sqlite(query: str, catalog: str) -> str:
    sql = query.replace(f"{catalog}.gold.v_public_positive_finds", "gold.v_public_positive_finds")
    sql = re.sub(
        r"""DATE_FORMAT\s*\(\s*TO_UTC_TIMESTAMP\s*\(\s*CURRENT_TIMESTAMP\s*\(\s*\)\s*,\s*CURRENT_TIMEZONE\s*\(\s*\)\s*\)\s*,\s*(?:"[^"]+"|'[^']+')\s*\)""",
        "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')",
        sql,
        flags=re.IGNORECASE,
    )
    return sql


class SqliteBackedDataFrame:
    def __init__(self, rows):
        self._rows = rows

    def collect(self):
        return self._rows


class SqliteBackedSparkSession:
    """Executes export_gold_to_sqlite's SQL against a real SQLite-hosted Gold view."""

    def __init__(self, conn: sqlite3.Connection, catalog: str = "test_catalog"):
        self._conn = conn
        self._catalog = catalog
        self.executed_queries: list[str] = []

    def sql(self, query: str):
        self.executed_queries.append(query)
        adapted = _adapt_export_query_for_sqlite(query, self._catalog)
        rows = self._conn.execute(adapted).fetchall()
        return SqliteBackedDataFrame([dict(r) for r in rows])


class TestReverseEtlSqlite(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "test_benchmarks.db")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_sqlite_benchmark_table_creation_and_querying(self):
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.cursor()
            cursor.executescript(SQLITE_BENCHMARK_SCHEMA_DDL)

            # Insert sample compiled benchmark
            cursor.execute("""
                INSERT INTO community_scenario_benchmarks (
                    cip_family, cbsa_code, credential_level, housing_type, sample_count,
                    p25_monthly_disposable, median_monthly_disposable, p75_monthly_disposable,
                    top_contributing_school_id, last_updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """, ("11", "41860", 3, "alone", 25, 3200, 4500, 5800, 101, "2026-10-14 12:00:00"))

            conn.commit()

            # Query via covering index
            cursor.execute("""
                SELECT sample_count, median_monthly_disposable
                FROM community_scenario_benchmarks
                WHERE cbsa_code = ? AND cip_family = ?;
            """, ("41860", "11"))

            row = cursor.fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row[0], 25)
            self.assertEqual(row[1], 4500)

            # Verify index exists
            cursor.execute("""
                SELECT name FROM sqlite_master 
                WHERE type='index' AND name='IX_community_scenario_benchmarks_cbsa_cip';
            """)
            index_row = cursor.fetchone()
            self.assertIsNotNone(index_row)

            # Verify query plan utilizes the covering index
            cursor.execute("""
                EXPLAIN QUERY PLAN
                SELECT sample_count, median_monthly_disposable
                FROM community_scenario_benchmarks
                WHERE cbsa_code = ? AND cip_family = ?;
            """, ("41860", "11"))
            plan_rows = cursor.fetchall()
            plan_str = " ".join([str(col) for r in plan_rows for col in r])
            self.assertIn("IX_community_scenario_benchmarks_cbsa_cip", plan_str)

    def _create_seeded_gold_connection(self, catalog: str = "test_catalog") -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.create_aggregate("percentile_cont_25", 1, _make_percentile_agg(0.25))
        conn.create_aggregate("percentile_cont_50", 1, _make_percentile_agg(0.50))
        conn.create_aggregate("percentile_cont_75", 1, _make_percentile_agg(0.75))

        conn.execute("ATTACH DATABASE ':memory:' AS gold;")
        conn.executescript(
            """
            CREATE TABLE gold.dim_metro (
                cbsa_code TEXT PRIMARY KEY,
                metro_name TEXT NOT NULL
            );
            CREATE TABLE gold.dim_program (
                cip_code TEXT PRIMARY KEY,
                cip_family TEXT NOT NULL
            );
            CREATE TABLE gold.fact_scenario_outcomes (
                cbsa_code TEXT NOT NULL,
                cip_code TEXT NOT NULL,
                credential_level INTEGER NOT NULL,
                housing_type TEXT NOT NULL,
                monthly_disposable REAL NOT NULL
            );
            """
        )
        conn.executemany(
            "INSERT INTO gold.dim_metro (cbsa_code, metro_name) VALUES (?, ?)",
            [
                ("41860", "San Francisco-Oakland-Berkeley, CA"),
                ("12420", "Austin-Round Rock-Georgetown, TX"),
                ("31080", "Los Angeles-Long Beach-Anaheim, CA"),
            ],
        )
        conn.executemany(
            "INSERT INTO gold.dim_program (cip_code, cip_family) VALUES (?, ?)",
            [
                ("11.0701", "11"),
                ("14.0101", "14"),
                ("52.0201", "52"),
            ],
        )

        # k >= 5 cohorts (6 rows for 41860/11/alone, 5 rows for 12420/14/roommate)
        # k < 5 cohorts (4 rows for 31080/52/alone, 2 rows for 41860/11/roommate)
        fact_rows = [
            ("41860", "11.0701", 3, "alone", 3000.0),
            ("41860", "11.0701", 3, "alone", 3400.0),
            ("41860", "11.0701", 3, "alone", 3800.0),
            ("41860", "11.0701", 3, "alone", 4200.0),
            ("41860", "11.0701", 3, "alone", 4600.0),
            ("41860", "11.0701", 3, "alone", 5000.0),
            ("12420", "14.0101", 3, "roommate", 2000.0),
            ("12420", "14.0101", 3, "roommate", 2200.0),
            ("12420", "14.0101", 3, "roommate", 2400.0),
            ("12420", "14.0101", 3, "roommate", 2600.0),
            ("12420", "14.0101", 3, "roommate", 2800.0),
            ("31080", "52.0201", 3, "alone", 1500.0),
            ("31080", "52.0201", 3, "alone", 1600.0),
            ("31080", "52.0201", 3, "alone", 1700.0),
            ("31080", "52.0201", 3, "alone", 1800.0),
            ("41860", "11.0701", 3, "roommate", 5500.0),
            ("41860", "11.0701", 3, "roommate", 5700.0),
        ]
        conn.executemany(
            """
            INSERT INTO gold.fact_scenario_outcomes
                (cbsa_code, cip_code, credential_level, housing_type, monthly_disposable)
            VALUES (?, ?, ?, ?, ?)
            """,
            fact_rows,
        )

        view_sql = get_k_anonymity_view_sql(catalog=catalog, min_cohort_size=5)
        conn.execute(_adapt_view_sql_for_sqlite(view_sql, catalog=catalog))
        return conn

    def test_export_gold_to_sqlite_full_pipeline(self):
        gold_conn = self._create_seeded_gold_connection(catalog="test_catalog")
        self.addCleanup(gold_conn.close)
        spark = SqliteBackedSparkSession(gold_conn, catalog="test_catalog")

        executed_sql: list[str] = []
        real_connect = sqlite3.connect

        class _TrackingCursor(sqlite3.Cursor):
            def execute(self, sql, parameters=()):
                executed_sql.append(sql)
                return super().execute(sql, parameters)

        class _TrackingConnection(sqlite3.Connection):
            def cursor(self, factory=None):
                return super().cursor(_TrackingCursor)

        def _tracking_connect(*args, **kwargs):
            kwargs.setdefault("factory", _TrackingConnection)
            return real_connect(*args, **kwargs)

        with (
            unittest.mock.patch(
                "lakehouse.src.pipelines.export_sqlite.sqlite3.connect",
                side_effect=_tracking_connect,
            ),
            unittest.mock.patch(
                "lakehouse.src.pipelines.export_sqlite.os.replace",
                wraps=os.replace,
            ) as replace_spy,
        ):
            exported_count = export_gold_to_sqlite(spark, self.db_path, catalog="test_catalog")

        self.assertEqual(exported_count, 2)
        self.assertEqual(len(spark.executed_queries), 1)
        self.assertIn("test_catalog.gold.v_public_positive_finds", spark.executed_queries[0])

        # Verify atomic publish via os.replace and zero leftover .tmp_* files
        expected_tmp_path = os.path.join(
            os.path.dirname(os.path.abspath(self.db_path)),
            f".tmp_{os.path.basename(self.db_path)}",
        )
        replace_spy.assert_called_once_with(expected_tmp_path, self.db_path)
        leftover_tmps = [f for f in os.listdir(self.temp_dir.name) if f.startswith(".tmp_")]
        self.assertEqual(leftover_tmps, [])

        # Verify VACUUM executed during compilation
        self.assertTrue(any(sql.strip().rstrip(";").upper() == "VACUUM" for sql in executed_sql))

        # Verify output SQLite schema, all 10 columns, freelist_count == 0, and k < 5 suppression
        self.assertTrue(os.path.isfile(self.db_path))
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            freelist_count = conn.execute("PRAGMA freelist_count;").fetchone()[0]
            self.assertEqual(freelist_count, 0)

            columns = [r["name"] for r in conn.execute("PRAGMA table_info(community_scenario_benchmarks);").fetchall()]
            self.assertEqual(
                columns,
                [
                    "cip_family",
                    "cbsa_code",
                    "credential_level",
                    "housing_type",
                    "sample_count",
                    "p25_monthly_disposable",
                    "median_monthly_disposable",
                    "p75_monthly_disposable",
                    "top_contributing_school_id",
                    "last_updated_at",
                ],
            )

            rows = conn.execute(
                "SELECT * FROM community_scenario_benchmarks ORDER BY cbsa_code ASC, housing_type ASC;"
            ).fetchall()
            self.assertEqual(len(rows), 2)

            austin = dict(rows[0])
            self.assertEqual(austin["cip_family"], "14")
            self.assertEqual(austin["cbsa_code"], "12420")
            self.assertEqual(austin["credential_level"], 3)
            self.assertEqual(austin["housing_type"], "roommate")
            self.assertEqual(austin["sample_count"], 5)
            self.assertEqual(austin["p25_monthly_disposable"], 2200)
            self.assertEqual(austin["median_monthly_disposable"], 2400)
            self.assertEqual(austin["p75_monthly_disposable"], 2600)
            self.assertIsNone(austin["top_contributing_school_id"])
            self.assertRegex(austin["last_updated_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

            sf = dict(rows[1])
            self.assertEqual(sf["cip_family"], "11")
            self.assertEqual(sf["cbsa_code"], "41860")
            self.assertEqual(sf["credential_level"], 3)
            self.assertEqual(sf["housing_type"], "alone")
            self.assertEqual(sf["sample_count"], 6)
            self.assertEqual(sf["p25_monthly_disposable"], 3500)
            self.assertEqual(sf["median_monthly_disposable"], 4000)
            self.assertEqual(sf["p75_monthly_disposable"], 4500)
            self.assertIsNone(sf["top_contributing_school_id"])
            self.assertRegex(sf["last_updated_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

            # Verify k < 5 cohorts (31080 and 41860/roommate) were excluded
            exported_keys = {(r["cbsa_code"], r["housing_type"]) for r in rows}
            self.assertNotIn(("31080", "alone"), exported_keys)
            self.assertNotIn(("41860", "roommate"), exported_keys)


if __name__ == "__main__":
    unittest.main()
