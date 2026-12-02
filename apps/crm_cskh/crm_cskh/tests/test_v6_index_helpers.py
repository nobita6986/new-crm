"""Unit tests for ``crm_cskh.v6_models`` index-helper & DDL migration helpers.

Works both inside a live ``bench`` / Frappe site AND standalone outside a site
without polluting ``sys.modules`` or overwriting real ``frappe`` / ``crm_cskh``
modules when executed in the same process as other test suites.

Run standalone::

    python -m unittest crm_cskh.tests.test_v6_index_helpers -v

or alongside the Marketing E2E suite in a single process::

    python -m unittest crm_cskh.tests.test_v6_index_helpers crm_cskh.tests.test_marketing_crm_plan -v

Regression targets
------------------
1. Run #46425767891 failed with::

       pymysql.err.ProgrammingError: (1064, "... syntax near 'row_number)'")

   ``frappe.db.add_unique()`` / ``add_index()`` omit backtick quoting on column
   names; ``row_number`` became a reserved window-function keyword in MariaDB
   10.3+.  ``_safe_add_unique`` and ``_safe_add_index`` now bypass them and emit
   ``CREATE UNIQUE INDEX IF NOT EXISTS`` / ``CREATE INDEX IF NOT EXISTS`` with
   backtick-quoted column names.

2. F-CI-18: All DDL operations (``_safe_add_unique``, ``_safe_add_index``, and
   dropping legacy ``cskh_domain_unique`` in ``ensure_v6_indexes``) run via
   Frappe's ``sql_ddl`` path so pending ``transaction_writes`` are committed
   before DDL executes (avoiding ``frappe.ImplicitCommitError``), and only
   expected index-exists (1061) / missing-index (1082, 1091) errnos are ignored.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

import pymysql.err as _pe

_APP_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _APP_ROOT not in sys.path:
	sys.path.insert(0, _APP_ROOT)


class _FallbackImplicitCommitError(Exception):
	pass


def _load_v6_models():
	"""Import ``crm_cskh.v6_models`` cleanly without clobbering real modules."""
	try:
		import frappe as _real_frappe
		import frappe.model.document as _real_doc
		import frappe.utils as _real_utils

		return importlib.import_module("crm_cskh.v6_models")
	except ImportError:
		pass

	# Minimal in-memory Frappe stub scoped strictly to importing v6_models when
	# `frappe` is genuinely absent; sys.modules is restored immediately on exit
	# and real `crm_cskh` packages are never overwritten.
	frappe_stub = types.ModuleType("frappe")
	frappe_stub.db = MagicMock(name="frappe.db")
	frappe_stub._ = lambda s: s
	frappe_stub.ValidationError = Exception
	frappe_stub.DoesNotExistError = Exception
	frappe_stub.PermissionError = Exception
	frappe_stub.ImplicitCommitError = _FallbackImplicitCommitError

	model_stub = types.ModuleType("frappe.model")
	doc_stub = types.ModuleType("frappe.model.document")
	doc_stub.Document = object
	model_stub.document = doc_stub
	utils_stub = types.ModuleType("frappe.utils")
	utils_stub.cint = int
	utils_stub.get_datetime = lambda x: x
	utils_stub.getdate = lambda x: x
	utils_stub.now_datetime = lambda: None
	frappe_stub.model = model_stub
	frappe_stub.utils = utils_stub

	stub_map = {
		"frappe": frappe_stub,
		"frappe.model": model_stub,
		"frappe.model.document": doc_stub,
		"frappe.utils": utils_stub,
	}
	v6_path = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "v6_models.py"))
	with patch.dict(sys.modules, stub_map):
		spec = importlib.util.spec_from_file_location("crm_cskh._v6_models_isolated", v6_path)
		assert spec is not None and spec.loader is not None
		mod = importlib.util.module_from_spec(spec)
		spec.loader.exec_module(mod)
		return mod


_v6_mod = _load_v6_models()
_safe_add_unique = _v6_mod._safe_add_unique
_safe_add_index = _v6_mod._safe_add_index
_safe_drop_index = _v6_mod._safe_drop_index
ensure_v6_indexes = _v6_mod.ensure_v6_indexes
ImplicitCommitError = getattr(_v6_mod.frappe, "ImplicitCommitError", _FallbackImplicitCommitError)

_DT_U = "CSKH Import Row"
_FIELDS_U = ("import_batch", "row_number")
_IDX_U = "cskh_import_row_uq"

_DT_I = "CSKH Work Item"
_FIELDS_I = ("campaign", "lead", "cycle_number")
_IDX_I = "cskh_work_item_cycle_uq"


def _patch_frappe_db(mock_db):
	"""Patch ``frappe.db`` without replacing the real ``frappe`` module."""
	return patch.object(_v6_mod.frappe, "db", mock_db, create=True)


class _StatefulFrappeDb:
	"""Minimal Frappe Database double enforcing ``ImplicitCommitError`` on raw DDL."""

	db_type = "mariadb"

	def __init__(self, *, initial_unique_cols: list[str] | None = None, existing_tables=None):
		self.transaction_writes = 1  # Simulate prior DML in same migrate/install tx
		self.commits = 0
		self.sql_calls: list[tuple[str, tuple]] = []
		self.ddl_calls: list[str] = []
		self.unique_cols_by_index: dict[str, list[str]] = {}
		if initial_unique_cols is not None:
			self.unique_cols_by_index["cskh_domain_unique"] = list(initial_unique_cols)
		self.existing_tables = set(existing_tables or {"CSKH Work Item", "CSKH Import Row"})
		self.drop_side_effect = None

	def table_exists(self, dt: str) -> bool:
		return dt in self.existing_tables

	def has_column(self, dt: str, col: str) -> bool:
		return dt == "CSKH Work Item" and col == "cycle_number"

	def commit(self) -> None:
		self.commits += 1
		self.transaction_writes = 0

	def sql_ddl(self, query: str, debug: bool = False) -> None:
		self.commit()
		self.ddl_calls.append(query)
		self.sql(query)

	def sql(self, query: str, params=(), as_dict: bool = False):
		q_low = query.lstrip().lower()
		is_ddl = q_low.startswith(("start", "alter", "drop", "create", "begin", "truncate"))
		if is_ddl and self.transaction_writes > 0:
			raise ImplicitCommitError("This statement can cause implicit commit")
		self.sql_calls.append((query, tuple(params) if isinstance(params, (list, tuple)) else ()))
		if "information_schema.statistics" in q_low:
			idx_name = params[1] if len(params) >= 2 else "cskh_domain_unique"
			cols = self.unique_cols_by_index.get(idx_name, [])
			return [{"Column_name": c} for c in cols] if as_dict else [(c,) for c in cols]
		if q_low.startswith("alter table") and "drop index" in q_low:
			self.unique_cols_by_index.pop("cskh_domain_unique", None)
			if self.drop_side_effect is not None:
				raise self.drop_side_effect
			return ()
		if q_low.startswith("create unique index"):
			if "`cskh_domain_unique`" in query:
				self.unique_cols_by_index.setdefault(
					"cskh_domain_unique", ["campaign", "lead", "cycle_number"]
				)
			return ()
		return ()


class TestSafeAddUniqueBacktickQuoting(unittest.TestCase):
	"""Regression: ``_safe_add_unique`` must backtick-quote every column name.

	``frappe.db.add_unique`` does NOT quote column names, which causes
	MariaDB 10.3+ to reject reserved words (e.g. ``row_number``) with
	error 1064. ``_safe_add_unique`` must NEVER delegate to
	``frappe.db.add_unique``; it must emit
	``CREATE UNIQUE INDEX IF NOT EXISTS ... ON`` via Frappe's ``sql_ddl`` path
	with backtick-quoted column names.
	"""

	def _capture_ddl(self, dt: str, fields: tuple[str, ...], idx_name: str) -> str:
		calls: list[str] = []
		mock_db = MagicMock(name="frappe.db")
		mock_db.sql_ddl.side_effect = lambda s, *a, **kw: calls.append(s)
		mock_db.sql.side_effect = AssertionError("_safe_add_unique must execute DDL via sql_ddl")
		mock_db.add_unique.side_effect = AssertionError("_safe_add_unique must NOT call frappe.db.add_unique")
		with _patch_frappe_db(mock_db):
			_safe_add_unique(dt, fields, idx_name)
		self.assertEqual(len(calls), 1, "frappe.db.sql_ddl was not called exactly once")
		return calls[0]

	def test_no_frappe_db_add_unique_call(self) -> None:
		"""_safe_add_unique must bypass frappe.db.add_unique and use sql_ddl."""
		sql = self._capture_ddl(_DT_U, _FIELDS_U, _IDX_U)
		self.assertIn("`cskh_import_row_uq`", sql)

	def test_reserved_word_column_backtick_quoted(self) -> None:
		"""row_number (MariaDB 10.3+ reserved keyword) must be wrapped in backticks."""
		sql = self._capture_ddl(_DT_U, _FIELDS_U, _IDX_U)
		self.assertIn("`row_number`", sql, f"column `row_number` not backtick-quoted.\nSQL: {sql!r}")
		self.assertIn("`import_batch`", sql, f"column `import_batch` not backtick-quoted.\nSQL: {sql!r}")

	def test_create_unique_index_if_not_exists(self) -> None:
		"""SQL must use CREATE UNIQUE INDEX IF NOT EXISTS (idempotent, MariaDB+SQLite)."""
		sql = self._capture_ddl(_DT_U, _FIELDS_U, _IDX_U)
		lo = sql.lower()
		self.assertIn("create unique index if not exists", lo, f"Unexpected SQL: {sql!r}")
		self.assertIn(f"`tab{_DT_U}`", sql, f"Table name missing/unquoted: {sql!r}")
		self.assertIn(f"`{_IDX_U}`", sql, f"Index name missing/unquoted: {sql!r}")

	def test_duplicate_key_error_swallowed(self) -> None:
		"""errno 1061 (ER_DUP_KEYNAME) must be silently swallowed for idempotency."""
		dup_idx = _pe.OperationalError(1061, "Duplicate key name")
		mock_db = MagicMock(name="frappe.db")
		mock_db.sql_ddl.side_effect = dup_idx
		mock_db.add_unique.side_effect = AssertionError("must not call add_unique")
		with _patch_frappe_db(mock_db):
			_safe_add_unique(_DT_U, _FIELDS_U, _IDX_U)

	def test_other_exceptions_propagated(self) -> None:
		"""Non-1061 DB errors (including 1062 DUP_ENTRY and 1064 syntax) must propagate."""
		for err in (
			_pe.OperationalError(1064, "You have an error in your SQL syntax"),
			_pe.IntegrityError(1062, "Duplicate entry 'x' for key 'cskh_import_row_uq'"),
		):
			mock_db = MagicMock(name="frappe.db")
			mock_db.sql_ddl.side_effect = err
			with _patch_frappe_db(mock_db):
				with self.assertRaises(type(err)):
					_safe_add_unique(_DT_U, _FIELDS_U, _IDX_U)


class TestSafeAddIndexBacktickQuoting(unittest.TestCase):
	"""Regression: ``_safe_add_index`` must backtick-quote columns and use ``sql_ddl``."""

	def _capture_ddl(self, dt: str, fields: tuple[str, ...], idx_name: str) -> str:
		calls: list[str] = []
		mock_db = MagicMock(name="frappe.db")
		mock_db.sql_ddl.side_effect = lambda s, *a, **kw: calls.append(s)
		mock_db.sql.side_effect = AssertionError("_safe_add_index must execute DDL via sql_ddl")
		mock_db.add_index.side_effect = AssertionError("must not call frappe.db.add_index")
		with _patch_frappe_db(mock_db):
			_safe_add_index(dt, fields, idx_name)
		self.assertEqual(len(calls), 1, "frappe.db.sql_ddl was not called exactly once")
		return calls[0]

	def test_no_frappe_db_add_index_call(self) -> None:
		"""_safe_add_index must NOT delegate to frappe.db.add_index."""
		sql = self._capture_ddl(_DT_I, _FIELDS_I, _IDX_I)
		self.assertIn(f"`{_IDX_I}`", sql)

	def test_columns_backtick_quoted(self) -> None:
		"""Every column in the index must be wrapped in backticks."""
		sql = self._capture_ddl(_DT_I, _FIELDS_I, _IDX_I)
		for col in _FIELDS_I:
			self.assertIn(f"`{col}`", sql, f"column `{col}` not backtick-quoted.\nSQL: {sql!r}")

	def test_create_index_if_not_exists(self) -> None:
		"""SQL must use CREATE INDEX IF NOT EXISTS (idempotent form)."""
		sql = self._capture_ddl(_DT_I, _FIELDS_I, _IDX_I)
		self.assertIn("create index if not exists", sql.lower())

	def test_duplicate_key_error_swallowed(self) -> None:
		"""errno 1061 must be silently swallowed."""
		dup = _pe.OperationalError(1061, "Duplicate key name")
		mock_db = MagicMock(name="frappe.db")
		mock_db.sql_ddl.side_effect = dup
		with _patch_frappe_db(mock_db):
			_safe_add_index(_DT_I, _FIELDS_I, _IDX_I)

	def test_other_exceptions_propagated(self) -> None:
		"""Non-1061 errors must propagate."""
		err = _pe.OperationalError(1064, "syntax error")
		mock_db = MagicMock(name="frappe.db")
		mock_db.sql_ddl.side_effect = err
		with _patch_frappe_db(mock_db):
			with self.assertRaises(_pe.OperationalError):
				_safe_add_index(_DT_I, _FIELDS_I, _IDX_I)


class TestEnsureV6IndexesDdlAndEvolution(unittest.TestCase):
	"""F-CI-18: transaction-safe DDL path, legacy/v6 evolution & strict drop errors."""

	def test_ddl_with_uncommitted_writes_commits_before_sql(self) -> None:
		"""Pending transaction_writes must never cause ImplicitCommitError in ensure_v6_indexes."""
		db = _StatefulFrappeDb(initial_unique_cols=["campaign", "lead"])
		with _patch_frappe_db(db):
			ensure_v6_indexes()
			# Idempotent repeat run with new pending transaction writes
			db.transaction_writes = 3
			ensure_v6_indexes()

		self.assertGreaterEqual(db.commits, 2)
		self.assertEqual(db.unique_cols_by_index["cskh_domain_unique"], ["campaign", "lead", "cycle_number"])
		drop_ddls = [q for q in db.ddl_calls if "drop index `cskh_domain_unique`" in q.lower()]
		self.assertEqual(len(drop_ddls), 1, f"Expected single legacy drop, got: {drop_ddls}")

	def test_legacy_vs_v6_schema_evolution_and_idempotency(self) -> None:
		"""v6 (3-col) schema must NOT trigger drop; repeated runs stay idempotent."""
		db = _StatefulFrappeDb(initial_unique_cols=["campaign", "lead", "cycle_number"])
		with _patch_frappe_db(db):
			ensure_v6_indexes()
			ensure_v6_indexes()

		drop_ddls = [q for q in db.ddl_calls if "drop index" in q.lower()]
		self.assertEqual(drop_ddls, [])
		self.assertEqual(db.unique_cols_by_index["cskh_domain_unique"], ["campaign", "lead", "cycle_number"])

	def test_drop_index_ignores_only_missing_index_errnos(self) -> None:
		"""_safe_drop_index ignores ER_CANT_DROP_FIELD_OR_KEY (1091) and ER_NO_SUCH_INDEX (1082)."""
		for errno_code in (1082, 1091):
			db = _StatefulFrappeDb(initial_unique_cols=["campaign", "lead"])
			db.drop_side_effect = _pe.OperationalError(errno_code, "missing index")
			with _patch_frappe_db(db):
				ensure_v6_indexes()
			self.assertEqual(
				db.unique_cols_by_index["cskh_domain_unique"], ["campaign", "lead", "cycle_number"]
			)

	def test_drop_index_and_probe_do_not_swallow_real_errors(self) -> None:
		"""Unexpected DB errors on index drop or information_schema lookup must propagate."""
		db_drop_err = _StatefulFrappeDb(initial_unique_cols=["campaign", "lead"])
		db_drop_err.drop_side_effect = _pe.OperationalError(1205, "Lock wait timeout exceeded")
		with _patch_frappe_db(db_drop_err):
			with self.assertRaises(_pe.OperationalError) as ctx:
				ensure_v6_indexes()
		self.assertEqual(ctx.exception.args[0], 1205)

		mock_db = MagicMock(name="frappe.db")
		mock_db.db_type = "mariadb"
		mock_db.table_exists.return_value = True
		mock_db.has_column.return_value = True
		mock_db.sql.side_effect = _pe.OperationalError(1045, "Access denied")
		with _patch_frappe_db(mock_db):
			with self.assertRaises(_pe.OperationalError) as ctx2:
				ensure_v6_indexes()
		self.assertEqual(ctx2.exception.args[0], 1045)

	def test_f_ci_23_reporting_performance_indexes_and_idempotency(self) -> None:
		"""F-CI-23: Verify all reporting/covering indexes, NULL-leading order, and utf8mb4 width safety."""
		created_indexes: dict[str, tuple[str, list[str]]] = {}
		ddl_log: list[str] = []

		mock_db = MagicMock(name="frappe.db")
		mock_db.db_type = "mariadb"
		mock_db.transaction_writes = 0
		mock_db.table_exists.return_value = True
		mock_db.has_column.return_value = True

		def _fake_sql(q: str, params=None, as_dict: bool = False):
			if "information_schema.statistics" in q.lower():
				cols = ("campaign", "lead", "cycle_number")
				return [{"column_name": c} for c in cols] if as_dict else [(c,) for c in cols]
			return []

		def _fake_ddl(sql: str) -> None:
			ddl_log.append(sql)
			low = sql.lower()
			if "create index if not exists `" in low:
				after_idx = sql.split("`", 1)[1]
				idx_name = after_idx.split("`", 1)[0]
				after_on = sql.split(" on `", 1)[1]
				tbl_name = after_on.split("`", 1)[0]
				cols_raw = after_on.split("(", 1)[1].rsplit(")", 1)[0]
				cols = [c.strip().strip("`") for c in cols_raw.split(",")]
				created_indexes[idx_name] = (tbl_name, cols)

		mock_db.sql.side_effect = _fake_sql
		mock_db.sql_ddl.side_effect = _fake_ddl

		with _patch_frappe_db(mock_db):
			ensure_v6_indexes()
			ddl_first = len(ddl_log)
			ensure_v6_indexes()
			ddl_second = len(ddl_log)

		self.assertGreater(ddl_first, 20)
		self.assertEqual(ddl_second, ddl_first * 2)

		expected = {
			"cskh_wi_active_cov_idx": ("tabCSKH Work Item", ["status", "assigned_to", "attempt_count"]),
			"cskh_wi_lead_opened_idx": ("tabCSKH Work Item", ["lead", "assigned_at", "creation"]),
			"cskh_wi_opened_cov_idx": (
				"tabCSKH Work Item",
				["assigned_at", "assigned_to", "owner_at_close", "closed_by", "status", "cycle_source_group"],
			),
			"cskh_wi_create_null_idx": (
				"tabCSKH Work Item",
				["assigned_at", "creation", "assigned_to", "owner_at_close"],
			),
			"cskh_wi_gt7d_idx": ("tabCSKH Work Item", ["has_gt7d_milestone", "assigned_to"]),
			"cskh_wi_cyc_src_idx": ("tabCSKH Work Item", ["cycle_source_group"]),
			"cskh_wi_assg_idx": ("tabCSKH Work Item", ["assigned_to"]),
			"cskh_wi_oac_idx": ("tabCSKH Work Item", ["owner_at_close"]),
			"cskh_wi_camp_idx": ("tabCSKH Work Item", ["campaign"]),
			"cskh_wi_ref_idx": ("tabCSKH Work Item", ["referrer"]),
			"cskh_wi_factory_idx": ("tabCSKH Work Item", ["target_factory"]),
			"cskh_att_occ_cov_idx": (
				"tabCSKH Contact Attempt",
				[
					"occurred_at",
					"performed_by",
					"work_item",
					"lead",
					"connected_snapshot",
					"contact_attempt_snapshot",
				],
			),
			"cskh_att_perf_occ_cov_idx": (
				"tabCSKH Contact Attempt",
				[
					"performed_by",
					"occurred_at",
					"work_item",
					"lead",
					"connected_snapshot",
					"contact_attempt_snapshot",
				],
			),
			"cskh_ac_att_act_idx": ("tabCSKH Attempt Correction", ["attempt", "action", "status"]),
			"cskh_iv_cre_owner_idx": ("tabCSKH Interview Appointment", ["creation", "owner_user"]),
			"cskh_plc_wi_cov_idx": (
				"tabCSKH Placement",
				["work_item", "has_effective_milestone", "employment_status"],
			),
			"cskh_plc_res_idx": (
				"tabCSKH Placement",
				["closure_type", "resigned_date", "owner_at_placement"],
			),
			"cskh_plc_comp_idx": ("tabCSKH Placement", ["receiving_company"]),
			"cskh_plc_own_comp_idx": ("tabCSKH Placement", ["owner_at_placement", "receiving_company"]),
			"cskh_mse_plc_st_idx": ("tabCSKH Milestone Event", ["placement", "status", "credited_owner"]),
			"cskh_lead_creation_idx": ("tabCRM Lead", ["creation"]),
			"cskh_task_due_cov_idx": (
				"tabCRM Task",
				["cskh_is_followup", "due_date", "status", "assigned_to", "cskh_work_item"],
			),
		}
		for idx_name, (tbl_name, cols) in expected.items():
			self.assertIn(idx_name, created_indexes)
			self.assertEqual(created_indexes[idx_name], (tbl_name, cols))

		# Guard utf8mb4 InnoDB 3072-byte key limit: at most 5 VARCHAR(140) Data/Link columns per index.
		non_string_cols = {
			"assigned_at",
			"creation",
			"attempt_count",
			"has_gt7d_milestone",
			"occurred_at",
			"connected_snapshot",
			"contact_attempt_snapshot",
			"has_effective_milestone",
			"actual_start_date",
			"expected_milestone_check_date",
			"resigned_date",
			"scheduled_at",
			"attended_at",
			"expected_start_date",
			"confirmed_at",
			"check_date",
			"is_active",
			"cskh_is_followup",
			"due_date",
		}
		for idx_name, (_tbl, cols) in created_indexes.items():
			str_cols = [c for c in cols if c not in non_string_cols]
			self.assertLessEqual(
				len(str_cols),
				5,
				f"Index {idx_name} has {len(str_cols)} Data/Link columns exceeding 3072B utf8mb4 limit: {cols}",
			)


if __name__ == "__main__":
	unittest.main(verbosity=2)
