import re
import sqlite3
import sys
from pathlib import Path
from typing import List
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lakehouse.src.pipelines.views import get_k_anonymity_view_sql


def _make_percentile_agg(percentile: float):
    """Linear-interpolated PERCENTILE_CONT aggregate for SQLite test execution."""

    class _PercentileContAgg:
        def __init__(self) -> None:
            self.values: List[float] = []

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


def _adapt_databricks_view_sql_for_sqlite(view_sql: str, catalog: str = "test_catalog") -> str:
    """Adapt only Databricks catalog/PERCENTILE_CONT syntax while leaving SELECT/JOIN/GROUP BY/HAVING intact."""
    sql = view_sql.strip().rstrip(";")
    sql = re.sub(
        rf"CREATE\s+OR\s+REPLACE\s+VIEW\s+{re.escape(catalog)}\.gold\.",
        "CREATE VIEW gold.",
        sql,
        flags=re.IGNORECASE,
    )
    sql = sql.replace(f"{catalog}.gold.", "gold.")
    sql = re.sub(
        r"PERCENTILE_CONT\s*\(\s*0\.50\s*\)\s+WITHIN\s+GROUP\s*\(\s*ORDER\s+BY\s+([^)]+)\)",
        r"percentile_cont_50(\1)",
        sql,
        flags=re.IGNORECASE,
    )
    sql = re.sub(
        r"PERCENTILE_CONT\s*\(\s*0\.25\s*\)\s+WITHIN\s+GROUP\s*\(\s*ORDER\s+BY\s+([^)]+)\)",
        r"percentile_cont_25(\1)",
        sql,
        flags=re.IGNORECASE,
    )
    sql = re.sub(
        r"PERCENTILE_CONT\s*\(\s*0\.75\s*\)\s+WITHIN\s+GROUP\s*\(\s*ORDER\s+BY\s+([^)]+)\)",
        r"percentile_cont_75(\1)",
        sql,
        flags=re.IGNORECASE,
    )
    return sql


class TestKAnonymity(unittest.TestCase):
    def _create_seeded_connection(self) -> sqlite3.Connection:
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
                ("31080", "Los Angeles-Long Beach-Anaheim, CA"),
                ("12060", "Atlanta-Sandy Springs-Alpharetta, GA"),
            ],
        )
        conn.executemany(
            "INSERT INTO gold.dim_program (cip_code, cip_family) VALUES (?, ?)",
            [
                ("11.0101", "11"),
                ("11.0701", "11"),
                ("14.0901", "14"),
                ("52.0201", "52"),
            ],
        )

        rows = []
        # 12-row cohort in 41860 / cip_family='11' (split across 11.0101 & 11.0701) -> passes k=5 and k=10
        for i in range(6):
            rows.append(("41860", "11.0101", 3, "OffCampus", 1000.0 + i * 100.0))
        for i in range(6):
            rows.append(("41860", "11.0701", 3, "OffCampus", 1600.0 + i * 100.0))

        # 5-row boundary cohort in 41860 / cip_family='14' -> passes k=5, suppressed at k=10
        for i in range(5):
            rows.append(("41860", "14.0901", 3, "OffCampus", 2000.0 + i * 50.0))

        # 4-row cohort in 31080 / cip_family='11' -> strictly suppressed (k=4 < 5)
        for i in range(4):
            rows.append(("31080", "11.0101", 3, "OffCampus", 1500.0 + i * 25.0))

        # 4-row cohort in 41860 / cip_family='11' with distinct housing_type -> suppressed (must not merge)
        for i in range(4):
            rows.append(("41860", "11.0101", 3, "WithFamily", 2500.0 + i * 25.0))

        # 1-row cohort in 12060 / cip_family='52' -> strictly suppressed
        rows.append(("12060", "52.0201", 3, "OffCampus", 3000.0))

        conn.executemany(
            """
            INSERT INTO gold.fact_scenario_outcomes
                (cbsa_code, cip_code, credential_level, housing_type, monthly_disposable)
            VALUES (?, ?, ?, ?, ?)
            """,
            rows,
        )
        return conn

    def _query_view(self, min_cohort_size: int):
        conn = self._create_seeded_connection()
        try:
            sql = get_k_anonymity_view_sql(catalog="test_catalog", min_cohort_size=min_cohort_size)
            sqlite_sql = _adapt_databricks_view_sql_for_sqlite(sql, catalog="test_catalog")
            conn.execute("DROP VIEW IF EXISTS gold.v_public_positive_finds;")
            conn.execute(sqlite_sql)
            return conn.execute(
                "SELECT * FROM gold.v_public_positive_finds ORDER BY sample_count DESC, cbsa_code ASC"
            ).fetchall()
        finally:
            conn.close()

    def test_view_sql_enforces_hard_k_anonymity_boundary(self):
        results = self._query_view(min_cohort_size=5)
        self.assertEqual(len(results), 2)

        top = results[0]
        self.assertEqual(top["cbsa_code"], "41860")
        self.assertEqual(top["cip_family"], "11")
        self.assertEqual(top["housing_type"], "OffCampus")
        self.assertEqual(top["sample_count"], 12)
        self.assertAlmostEqual(top["mean_monthly_disposable"], 1550.0, places=2)
        self.assertAlmostEqual(top["median_disposable"], 1550.0, places=2)

        boundary = results[1]
        self.assertEqual(boundary["cbsa_code"], "41860")
        self.assertEqual(boundary["cip_family"], "14")
        self.assertEqual(boundary["sample_count"], 5)

        # Verify no <5 cohort leaked (31080, 12060, or WithFamily 4-row slice)
        cbsas_leaked = {row["cbsa_code"] for row in results}
        self.assertNotIn("31080", cbsas_leaked)
        self.assertNotIn("12060", cbsas_leaked)
        self.assertNotIn("WithFamily", {row["housing_type"] for row in results})

    def test_view_sql_clamps_sub_five_cohort_sizes_to_five(self):
        # Even when caller passes min_cohort_size=2, SQL view MUST clamp to >= 5 and suppress 4-row cohorts
        results = self._query_view(min_cohort_size=2)
        self.assertEqual(len(results), 2)
        self.assertEqual({row["sample_count"] for row in results}, {12, 5})
        self.assertNotIn("31080", {row["cbsa_code"] for row in results})

    def test_view_sql_permits_stricter_cohort_sizes(self):
        # Stricter threshold k=10 suppresses the 5-row cohort and retains only the 12-row cohort
        results = self._query_view(min_cohort_size=10)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["cbsa_code"], "41860")
        self.assertEqual(results[0]["cip_family"], "11")
        self.assertEqual(results[0]["sample_count"], 12)


if __name__ == "__main__":
    unittest.main()
