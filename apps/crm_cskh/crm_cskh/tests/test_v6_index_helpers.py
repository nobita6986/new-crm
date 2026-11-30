"""Standalone unit tests for crm_cskh.v6_models index-helper functions.

These tests do NOT require a live Frappe site.  They patch ``frappe`` and all
crm_cskh submodules in ``sys.modules`` before importing ``v6_models`` so that
``_safe_add_unique`` and ``_safe_add_index`` can be exercised with a mock DB
object.

Run directly::

    python apps/crm_cskh/crm_cskh/tests/test_v6_index_helpers.py

or via unittest discovery (no site required)::

    python -m unittest crm_cskh.tests.test_v6_index_helpers -v

Regression target
-----------------
Run #46425767891 failed with::

    pymysql.err.ProgrammingError: (1064, "... syntax near 'row_number)'")

Root cause: ``frappe.db.add_unique()`` generates SQL without backtick-quoting
column names.  ``row_number`` is a MariaDB 10.3+ reserved window-function
keyword, so the generated SQL was rejected.  ``_safe_add_unique`` was fixed to
bypass ``frappe.db.add_unique`` and always emit backtick-quoted ALTER TABLE.
"""

from __future__ import annotations

import sys
import types
import unittest
from unittest.mock import MagicMock, patch

# ---------------------------------------------------------------------------
# Inject stub modules into sys.modules BEFORE any crm_cskh import so that
# v6_models can be loaded without a live Frappe site, bench, or MariaDB.
# ---------------------------------------------------------------------------

def _make_stub(name: str, **attrs) -> types.ModuleType:
    m = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    sys.modules.setdefault(name, m)
    return sys.modules[name]

# frappe core
_frappe = _make_stub("frappe",
    db=MagicMock(name="frappe.db"),
    _=lambda s: s,
    ValidationError=Exception,
    DoesNotExistError=Exception,
    PermissionError=Exception,
)

# frappe submodules referenced by v6_models top-level imports
_frappe_model    = _make_stub("frappe.model")
_frappe_document = _make_stub("frappe.model.document", Document=object)
_frappe_utils    = _make_stub("frappe.utils",
    cint=int, get_datetime=lambda x: x,
    getdate=lambda x: x, now_datetime=lambda: None,
)
_frappe.model    = _frappe_model
_frappe.utils    = _frappe_utils

# crm_cskh package stubs (phone_identity is imported at module level by v6_models)
_crm_cskh         = _make_stub("crm_cskh")
_phone_id         = _make_stub("crm_cskh.services.phone_identity",
    InvalidPhone=Exception,
    normalize_vn_phone=lambda x: x,
)
_crm_cskh_svc     = _make_stub("crm_cskh.services")
_crm_cskh_svc.phone_identity = _phone_id
_crm_cskh.services = _crm_cskh_svc

# ---------------------------------------------------------------------------
# Now import v6_models using importlib so we control the module namespace.
# We use spec_from_file_location so the test file can live anywhere.
# ---------------------------------------------------------------------------
import importlib.util as _ilu
import os as _os

_v6_path = _os.path.normpath(
    _os.path.join(_os.path.dirname(__file__), "..", "v6_models.py")
)
_spec = _ilu.spec_from_file_location("crm_cskh._v6_models_isolated", _v6_path)
_v6_mod = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(_v6_mod)

_safe_add_unique = _v6_mod._safe_add_unique
_safe_add_index  = _v6_mod._safe_add_index

# ---------------------------------------------------------------------------
# Constants shared across test cases
# ---------------------------------------------------------------------------
_DT_U      = "CSKH Import Row"
_FIELDS_U  = ("import_batch", "row_number")
_IDX_U     = "cskh_import_row_uq"

_DT_I      = "CSKH Work Item"
_FIELDS_I  = ("campaign", "lead", "cycle_number")
_IDX_I     = "cskh_work_item_cycle_uq"


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------
class TestSafeAddUniqueBacktickQuoting(unittest.TestCase):
	"""Regression: ``_safe_add_unique`` must backtick-quote every column name.

	``frappe.db.add_unique`` does NOT quote column names, which causes
	MariaDB 10.3+ to reject reserved words (e.g. ``row_number``) with
	error 1064.  ``_safe_add_unique`` must NEVER delegate to
	``frappe.db.add_unique``; it must always emit raw
	``ALTER TABLE ... ADD UNIQUE IF NOT EXISTS`` with backtick-quoted column
	names.
	"""

	def _capture_sql(self, dt: str, fields: tuple, idx_name: str) -> str:
		"""Call ``_safe_add_unique`` with a mock DB and return the SQL emitted."""
		calls: list = []
		mock_db = MagicMock(name="frappe.db")
		mock_db.sql.side_effect = lambda s, *a, **kw: calls.append(s)
		mock_db.add_unique.side_effect = AssertionError(
			"_safe_add_unique must NOT call frappe.db.add_unique"
		)
		with patch.object(_v6_mod, "frappe") as mf:
			mf.db = mock_db
			_safe_add_unique(dt, fields, idx_name)
		self.assertTrue(calls, "frappe.db.sql was never called")
		return calls[0]

	# --- 5 required test methods ---

	def test_no_frappe_db_add_unique_call(self) -> None:
		"""_safe_add_unique must NOT delegate to frappe.db.add_unique."""
		calls: list = []
		mock_db = MagicMock(name="frappe.db")
		mock_db.sql.side_effect = lambda s, *a, **kw: calls.append(s)
		mock_db.add_unique.side_effect = AssertionError(
			"_safe_add_unique must NOT call frappe.db.add_unique"
		)
		with patch.object(_v6_mod, "frappe") as mf:
			mf.db = mock_db
			_safe_add_unique(_DT_U, _FIELDS_U, _IDX_U)
		# add_unique must never have been touched
		self.assertEqual(mock_db.add_unique.call_count, 0,
			"add_unique was called — this would generate unquoted SQL on MariaDB 10.3+")
		self.assertTrue(calls, "frappe.db.sql was never called")

	def test_reserved_word_column_backtick_quoted(self) -> None:
		"""row_number (MariaDB 10.3+ reserved keyword) must be wrapped in backticks."""
		sql = self._capture_sql(_DT_U, _FIELDS_U, _IDX_U)
		self.assertIn("`row_number`", sql,
			f"column `row_number` not backtick-quoted.\nSQL: {sql!r}")
		self.assertIn("`import_batch`", sql,
			f"column `import_batch` not backtick-quoted.\nSQL: {sql!r}")

	def test_alter_table_add_unique_if_not_exists(self) -> None:
		"""SQL must use CREATE UNIQUE INDEX IF NOT EXISTS (idempotent, MariaDB+SQLite)."""
		sql = self._capture_sql(_DT_U, _FIELDS_U, _IDX_U)
		lo = sql.lower()
		self.assertIn("create unique index", lo,
			f"CREATE UNIQUE INDEX missing.\nSQL: {sql!r}")
		self.assertIn("if not exists", lo,
			f"IF NOT EXISTS missing (required for idempotency).\nSQL: {sql!r}")
		self.assertIn("on", lo,
			f"ON missing.\nSQL: {sql!r}")

	def test_duplicate_key_error_swallowed(self) -> None:
		"""errno 1061 (Duplicate key name) must be silently swallowed — idempotency."""
		import pymysql.err as _pe
		dup = _pe.OperationalError(1061, "Duplicate key name")
		mock_db = MagicMock(name="frappe.db")
		mock_db.sql.side_effect = dup
		mock_db.add_unique.side_effect = AssertionError("must not call add_unique")
		with patch.object(_v6_mod, "frappe") as mf:
			mf.db = mock_db
			# Must NOT raise
			_safe_add_unique(_DT_U, _FIELDS_U, _IDX_U)

	def test_other_exceptions_propagated(self) -> None:
		"""Non-1061 DB errors (e.g. syntax errors) must propagate to the caller."""
		import pymysql.err as _pe
		syntax_err = _pe.OperationalError(1064, "You have an error in your SQL syntax")
		mock_db = MagicMock(name="frappe.db")
		mock_db.sql.side_effect = syntax_err
		mock_db.add_unique.side_effect = AssertionError("must not call add_unique")
		with patch.object(_v6_mod, "frappe") as mf:
			mf.db = mock_db
			with self.assertRaises(_pe.OperationalError) as ctx:
				_safe_add_unique(_DT_U, _FIELDS_U, _IDX_U)
		self.assertEqual(ctx.exception.args[0], 1064)


class TestSafeAddIndexBacktickQuoting(unittest.TestCase):
	"""Regression: ``_safe_add_index`` must backtick-quote every column name."""

	def _capture_sql(self, dt: str, fields: tuple, idx_name: str) -> str:
		calls: list = []
		mock_db = MagicMock(name="frappe.db")
		mock_db.sql.side_effect = lambda s, *a, **kw: calls.append(s)
		mock_db.add_index.side_effect = AssertionError("must not call frappe.db.add_index")
		with patch.object(_v6_mod, "frappe") as mf:
			mf.db = mock_db
			_safe_add_index(dt, fields, idx_name)
		self.assertTrue(calls, "frappe.db.sql was never called")
		return calls[0]

	def test_no_frappe_db_add_index_call(self) -> None:
		"""_safe_add_index must NOT delegate to frappe.db.add_index."""
		calls: list = []
		mock_db = MagicMock(name="frappe.db")
		mock_db.sql.side_effect = lambda s, *a, **kw: calls.append(s)
		mock_db.add_index.side_effect = AssertionError("must not call frappe.db.add_index")
		with patch.object(_v6_mod, "frappe") as mf:
			mf.db = mock_db
			_safe_add_index(_DT_I, _FIELDS_I, _IDX_I)
		self.assertEqual(mock_db.add_index.call_count, 0)
		self.assertTrue(calls)

	def test_columns_backtick_quoted(self) -> None:
		"""Every column in the index must be wrapped in backticks."""
		sql = self._capture_sql(_DT_I, _FIELDS_I, _IDX_I)
		for col in _FIELDS_I:
			self.assertIn(f"`{col}`", sql,
				f"column `{col}` not backtick-quoted.\nSQL: {sql!r}")

	def test_create_index_if_not_exists(self) -> None:
		"""SQL must use CREATE INDEX IF NOT EXISTS (idempotent form)."""
		sql = self._capture_sql(_DT_I, _FIELDS_I, _IDX_I)
		lo = sql.lower()
		self.assertIn("create index", lo)
		self.assertIn("if not exists", lo)

	def test_duplicate_key_error_swallowed(self) -> None:
		"""errno 1061 must be silently swallowed."""
		import pymysql.err as _pe
		dup = _pe.OperationalError(1061, "Duplicate key name")
		mock_db = MagicMock(name="frappe.db")
		mock_db.sql.side_effect = dup
		with patch.object(_v6_mod, "frappe") as mf:
			mf.db = mock_db
			_safe_add_index(_DT_I, _FIELDS_I, _IDX_I)

	def test_other_exceptions_propagated(self) -> None:
		"""Non-1061 errors must propagate."""
		import pymysql.err as _pe
		err = _pe.OperationalError(1064, "syntax error")
		mock_db = MagicMock(name="frappe.db")
		mock_db.sql.side_effect = err
		with patch.object(_v6_mod, "frappe") as mf:
			mf.db = mock_db
			with self.assertRaises(_pe.OperationalError):
				_safe_add_index(_DT_I, _FIELDS_I, _IDX_I)


if __name__ == "__main__":
	unittest.main(verbosity=2)
