"""v6_0 domain models, controller guards, custom fields, indexes & seeds for CRM Marketing & Worker Care.

Enforces:
- Controlled service-only write lock (`authorized_v6_write`) so Desk/REST direct writes cannot
  bypass server-side RBAC, chronology, workday upper-bounds, or >=8-day milestone rules.
- Append-only immutability on `CSKH Workday Confirmation` and `CSKH Audit Event`.
- Single effective milestone per `CSKH Placement` (`active_placement_lock` unique) and
  minimum `confirmed_days_at_milestone >= 8` (`7` days never creates a milestone — NT13).
- Single actual `CSKH Placement` per `CSKH Work Item` (`work_item` unique — §4.2, §5.5).
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, get_datetime, getdate, now_datetime

from crm_cskh.services.phone_identity import InvalidPhone, normalize_vn_phone

_V6_WRITE_AUTHORIZED: ContextVar[bool] = ContextVar("cskh_v6_write_authorized", default=False)

V6_DOCTYPES = (
	"CSKH Referrer",
	"CSKH Receiving Unit",
	"CSKH Worker Phone",
	"CSKH Import Row",
	"CSKH Phone Conflict",
	"CSKH Interview Appointment",
	"CSKH Joining Appointment",
	"CSKH Placement",
	"CSKH Workday Confirmation",
	"CSKH Milestone Event",
	"CSKH Audit Event",
)

MIN_MILESTONE_CONFIRMED_WORKDAYS = 8

LEGACY_DISABLED_MANUAL_OUTCOME_CODES = (
	"completed_7_days",
	"onboarded_working",
	"workday_checkin",
	"dropped_before_7_days",
	"interview_scheduled",
	"interview_no_show",
	"interview_failed_switch",
)


@contextmanager
def authorized_v6_write():
	token = _V6_WRITE_AUTHORIZED.set(True)
	try:
		yield
	finally:
		_V6_WRITE_AUTHORIZED.reset(token)


def is_v6_write_authorized() -> bool:
	if _V6_WRITE_AUTHORIZED.get():
		return True
	flags = getattr(frappe, "flags", None)
	return bool(flags and (getattr(flags, "in_migrate", False) or getattr(flags, "in_install", False)))


def _require_v6_write_guard(label: str) -> None:
	if not is_v6_write_authorized():
		frappe.throw(
			_("{0} chỉ được ghi qua dịch vụ nghiệp vụ được kiểm soát quyền.").format(label),
			frappe.PermissionError,
		)


class Referrer(Document):
	def validate(self):
		_require_v6_write_guard("CSKH Referrer")
		self.referrer_code = str(self.referrer_code or "").strip().upper()
		self.full_name = str(self.full_name or "").strip()
		if not self.referrer_code or not self.full_name:
			frappe.throw(_("Mã và họ tên CTV là bắt buộc."))
		if self.phone:
			try:
				self.normalized_phone = normalize_vn_phone(str(self.phone))
			except InvalidPhone:
				frappe.throw(_("Số điện thoại CTV không hợp lệ."))

	def on_trash(self):
		frappe.throw(_("Không xóa danh mục CTV đã lưu; hãy chuyển sang trạng thái Inactive."))


class ReceivingUnit(Document):
	def validate(self):
		_require_v6_write_guard("CSKH Receiving Unit")
		self.unit_code = str(self.unit_code or "").strip().upper()
		self.unit_name = str(self.unit_name or "").strip()
		if not self.unit_code or not self.unit_name:
			frappe.throw(_("Mã và tên đơn vị tiếp nhận là bắt buộc."))
		offset = cint(self.milestone_check_offset_days or 8)
		if offset < MIN_MILESTONE_CONFIRMED_WORKDAYS:
			frappe.throw(_("Ngày dự kiến kiểm tra mốc phải tối thiểu 8 ngày kể từ khi nhận việc."))
		self.milestone_check_offset_days = offset

	def on_trash(self):
		frappe.throw(_("Không xóa đơn vị tiếp nhận đã lưu; hãy chuyển sang trạng thái Inactive."))


class WorkerPhone(Document):
	def validate(self):
		_require_v6_write_guard("CSKH Worker Phone")
		self.normalized_phone = normalize_vn_phone(str(self.normalized_phone or self.raw_phone or ""))
		if cint(self.allow_shared_identity) and not str(self.shared_approval_reason or "").strip():
			frappe.throw(_("Bắt buộc có lý do của Quản lý khi cho phép dùng chung số điện thoại."))

	def on_trash(self):
		frappe.throw(_("Lịch sử số điện thoại người lao động không được xóa."))


class ImportRow(Document):
	def validate(self):
		_require_v6_write_guard("CSKH Import Row")
		if cint(self.row_number) < 1:
			frappe.throw(_("Số thứ tự dòng nhập phải >= 1."))
		if self.row_outcome not in ("new_created", "matched_existing", "pending_conflict", "error"):
			frappe.throw(_("Kết quả dòng nhập không hợp lệ."))

	def on_trash(self):
		frappe.throw(_("Đối soát dòng nhập không được xóa."))


class PhoneConflict(Document):
	def validate(self):
		_require_v6_write_guard("CSKH Phone Conflict")
		if self.status == "created_shared_phone_worker" and not str(self.resolution_reason or "").strip():
			frappe.throw(_("Tạo hồ sơ mới dùng chung SĐT bắt buộc phải có lý do của Quản lý."))

	def on_trash(self):
		frappe.throw(_("Hàng chờ xử lý xung đột SĐT không được xóa."))


class InterviewAppointment(Document):
	def validate(self):
		_require_v6_write_guard("CSKH Interview Appointment")
		if self.status in ("passed", "failed") and not self.attended_at:
			frappe.throw(_("Kết quả phỏng vấn đạt/không đạt bắt buộc có thời điểm tham dự thực tế."))
		if self.status in ("no_show", "canceled") and self.attended_at:
			frappe.throw(_("Lịch phỏng vấn không đến hoặc đã hủy không được ghi thời điểm đã phỏng vấn."))

	def on_trash(self):
		frappe.throw(_("Lịch sử phỏng vấn không được xóa; hãy dùng trạng thái Đã hủy có lý do."))


class JoiningAppointment(Document):
	def validate(self):
		_require_v6_write_guard("CSKH Joining Appointment")
		if self.status == "joined" and not self.placement:
			frappe.throw(_("Lịch hẹn chỉ chuyển sang Đã đến nhận việc khi gắn với lần nhận việc thực tế."))

	def on_trash(self):
		frappe.throw(_("Lịch hẹn nhận việc không được xóa; hãy dùng trạng thái Đã hủy có lý do."))


class Placement(Document):
	def validate(self):
		_require_v6_write_guard("CSKH Placement")
		start_d = getdate(self.actual_start_date)
		today_d = getdate()
		if start_d > today_d:
			frappe.throw(_("Ngày bắt đầu nhận việc thực tế không được ở tương lai."))
		if self.resigned_date:
			res_d = getdate(self.resigned_date)
			if res_d < start_d:
				frappe.throw(_("Ngày nghỉ việc không được trước ngày bắt đầu thực tế."))
			if res_d > today_d:
				frappe.throw(_("Ngày nghỉ việc thực tế không được ở tương lai."))
		if not self.is_new():
			prev = self.get_doc_before_save()
			if prev and prev.owner_at_placement and self.owner_at_placement != prev.owner_at_placement:
				frappe.throw(_("Người phụ trách tại thời điểm nhận việc (owner_at_placement) là bất biến."))

	def on_trash(self):
		frappe.throw(_("Bản ghi lần nhận việc thực tế không được xóa."))


class WorkdayConfirmation(Document):
	def before_insert(self):
		if not self.verified_at:
			self.verified_at = now_datetime()

	def before_save(self):
		_require_v6_write_guard("CSKH Workday Confirmation")
		if not self.is_new():
			frappe.throw(
				_("Bản ghi xác nhận ngày đi làm là bất biến (append-only); hãy tạo xác nhận đính chính mới.")
			)

	def validate(self):
		_require_v6_write_guard("CSKH Workday Confirmation")
		chk_d = getdate(self.check_date)
		today_d = getdate()
		if chk_d > today_d:
			frappe.throw(_("Ngày kiểm tra đi làm không được ở tương lai."))
		days = cint(self.confirmed_days)
		if days < 0:
			frappe.throw(_("Số ngày đi làm xác nhận không được âm."))
		if not str(self.basis_note or "").strip():
			frappe.throw(_("Bắt buộc phải ghi rõ căn cứ xác nhận ngày đi làm."))
		if cint(self.is_decrease_correction) and not str(self.correction_reason or "").strip():
			frappe.throw(
				_("Giảm số ngày đi làm so với lần xác nhận trước bắt buộc phải có lý do đính chính.")
			)

	def on_trash(self):
		frappe.throw(_("Bản ghi xác nhận ngày đi làm không được xóa."))


class MilestoneEvent(Document):
	def validate(self):
		_require_v6_write_guard("CSKH Milestone Event")
		days = cint(self.confirmed_days_at_milestone)
		if days < MIN_MILESTONE_CONFIRMED_WORKDAYS:
			frappe.throw(
				_(
					"Mốc trên 7 ngày yêu cầu tối thiểu 8 ngày đi làm thực tế được xác nhận (hiện tại: {0})."
				).format(days)
			)
		if self.status == "effective":
			self.active_placement_lock = self.placement
		elif self.status == "voided":
			if not str(self.void_or_adjust_reason or "").strip():
				frappe.throw(_("Hủy hoặc điều chỉnh mốc bắt buộc phải có lý do."))
			self.active_placement_lock = None
		else:
			frappe.throw(_("Trạng thái mốc không hợp lệ."))

		if cint(self.is_late_post_resignation) and not str(self.late_basis_note or "").strip():
			frappe.throw(
				_("Xác nhận mốc muộn sau khi đã nghỉ bắt buộc phải có căn cứ vượt mốc trong thời gian làm.")
			)

	def on_trash(self):
		frappe.throw(_("Mốc trên 7 ngày không được xóa; Quản lý chỉ được đính chính/void có lý do."))


class AuditEvent(Document):
	def before_insert(self):
		if not self.occurred_at:
			self.occurred_at = now_datetime()

	def before_save(self):
		_require_v6_write_guard("CSKH Audit Event")
		if not self.is_new():
			frappe.throw(_("Nhật ký kiểm toán (CSKH Audit Event) là bất biến (append-only)."))
		if not str(self.reason or "").strip():
			frappe.throw(_("Sự kiện kiểm toán bắt buộc có lý do."))

	def on_trash(self):
		frappe.throw(_("Nhật ký kiểm toán không được xóa."))


V6_CUSTOM_FIELDS: list[dict[str, object]] = [
	{
		"dt": "CRM Lead",
		"fieldname": "cskh_worker_code",
		"label": "CSKH Worker Code",
		"fieldtype": "Data",
		"insert_after": "cskh_zalo_phone",
		"read_only": 1,
		"unique": 1,
		"print_hide": 1,
		"no_copy": 1,
	},
	{
		"dt": "CRM Lead",
		"fieldname": "cskh_raw_phone_initial",
		"label": "CSKH Initial Raw Phone",
		"fieldtype": "Data",
		"insert_after": "cskh_worker_code",
		"read_only": 1,
		"print_hide": 1,
		"no_copy": 1,
	},
	{
		"dt": "CRM Lead",
		"fieldname": "cskh_initial_source_group",
		"label": "CSKH Initial Source Group",
		"fieldtype": "Data",
		"insert_after": "cskh_raw_phone_initial",
		"read_only": 1,
		"print_hide": 1,
		"no_copy": 1,
	},
	{
		"dt": "CRM Lead",
		"fieldname": "cskh_initial_source_detail",
		"label": "CSKH Initial Source Detail",
		"fieldtype": "Data",
		"insert_after": "cskh_initial_source_group",
		"read_only": 1,
		"print_hide": 1,
		"no_copy": 1,
	},
	{
		"dt": "CRM Lead",
		"fieldname": "cskh_initial_referrer",
		"label": "CSKH Initial Referrer",
		"fieldtype": "Link",
		"options": "CSKH Referrer",
		"insert_after": "cskh_initial_source_detail",
		"read_only": 1,
		"print_hide": 1,
		"no_copy": 1,
	},
	{
		"dt": "CRM Lead",
		"fieldname": "cskh_lifecycle_state",
		"label": "CSKH Lifecycle State",
		"fieldtype": "Select",
		"options": "\nidle_pool\nactive_care\nworking\nresigned\ndo_not_contact",
		"insert_after": "cskh_initial_referrer",
		"read_only": 1,
		"print_hide": 1,
		"no_copy": 1,
	},
	{
		"dt": "CRM Lead",
		"fieldname": "cskh_recare_eligible_from",
		"label": "CSKH Recare Eligible From",
		"fieldtype": "Date",
		"insert_after": "cskh_lifecycle_state",
		"read_only": 1,
		"print_hide": 1,
		"no_copy": 1,
	},
	{
		"dt": "CRM Task",
		"fieldname": "cskh_task_type",
		"label": "CSKH Task Type",
		"fieldtype": "Data",
		"insert_after": "cskh_task_history_json",
		"print_hide": 1,
		"no_copy": 1,
	},
	{
		"dt": "CRM Task",
		"fieldname": "cskh_placement",
		"label": "CSKH Placement",
		"fieldtype": "Link",
		"options": "CSKH Placement",
		"insert_after": "cskh_task_type",
		"print_hide": 1,
		"no_copy": 1,
	},
	{
		"dt": "CRM Task",
		"fieldname": "cskh_dedup_key",
		"label": "CSKH Dedup Key",
		"fieldtype": "Data",
		"insert_after": "cskh_placement",
		"unique": 1,
		"print_hide": 1,
		"no_copy": 1,
	},
	{
		"dt": "CRM Lead Source",
		"fieldname": "cskh_source_group",
		"label": "CSKH Reporting Source Group",
		"fieldtype": "Select",
		"options": "\nfacebook_ads\ntiktok_ads\nctv_referral\nresigned_recare\nself_sourced\nother",
		"insert_after": "source_name",
		"no_copy": 1,
	},
	{
		"dt": "CRM Lead Source",
		"fieldname": "cskh_normalized_name_key",
		"label": "CSKH Normalized Source Key",
		"fieldtype": "Data",
		"insert_after": "cskh_source_group",
		"read_only": 1,
		"unique": 1,
		"print_hide": 1,
		"no_copy": 1,
	},
]


def validate_crm_lead_source(doc, method: str | None = None) -> None:
	"""Enforce `can_manage_catalog` write guard, whitespace normalization, and duplicate prevention on `CRM Lead Source`."""
	from crm_cskh.p1_permissions import ROLE_ADMIN, _is_system, _roles
	from crm_cskh.services.lead_sources import (
		infer_default_source_group,
		lead_source_dedup_key,
		normalize_lead_source_name,
		validate_source_group,
	)

	user = getattr(getattr(frappe, "session", None), "user", None)
	is_admin = bool(user and (_is_system(user) or ROLE_ADMIN in _roles(user)))
	if not (is_v6_write_authorized() or is_admin):
		frappe.throw(
			_("Chỉ Quản trị viên (can_manage_catalog) mới được thêm hoặc sửa danh mục Nguồn khai thác."),
			frappe.PermissionError,
		)

	raw_name = getattr(doc, "source_name", None) or getattr(doc, "name", None)
	clean_name = normalize_lead_source_name(raw_name, required=True)
	doc.source_name = clean_name
	dedup_key = lead_source_dedup_key(clean_name)

	if hasattr(doc, "cskh_normalized_name_key") or frappe.db.has_column(
		"CRM Lead Source", "cskh_normalized_name_key"
	):
		doc.cskh_normalized_name_key = dedup_key

	if hasattr(doc, "cskh_source_group") or frappe.db.has_column("CRM Lead Source", "cskh_source_group"):
		raw_grp = getattr(doc, "cskh_source_group", None)
		if raw_grp is not None and str(raw_grp).strip():
			doc.cskh_source_group = validate_source_group(raw_grp, allow_empty=False)
		else:
			doc.cskh_source_group = infer_default_source_group(clean_name)

	# Guard against case-insensitive / whitespace-normalized duplicates even via Desk or REST
	if frappe.db.table_exists("CRM Lead Source"):
		cur_name = None if doc.is_new() else getattr(doc, "name", None)
		if frappe.db.has_column("CRM Lead Source", "cskh_normalized_name_key"):
			existing_rows = frappe.db.sql(
				"""
				select `name`, `source_name`
				from `tabCRM Lead Source`
				where `cskh_normalized_name_key` = %s
				  and (%s is null or `name` != %s)
				limit 1
				""",
				(dedup_key, cur_name, cur_name),
				as_dict=True,
			)
		else:
			existing_rows = [
				r
				for r in (
					frappe.db.sql("select `name`, `source_name` from `tabCRM Lead Source`", as_dict=True)
					or []
				)
				if (not cur_name or r.get("name") != cur_name)
				and lead_source_dedup_key(str(r.get("source_name") or r.get("name") or "")) == dedup_key
			]
		if existing_rows:
			ex_label = str(existing_rows[0].get("source_name") or existing_rows[0].get("name") or clean_name)
			frappe.throw(
				_("Nguồn khai thác '{0}' đã tồn tại (trùng với '{1}').").format(clean_name, ex_label),
				frappe.DuplicateEntryError,
			)


def ensure_v6_custom_fields() -> None:
	if not frappe.db.table_exists("Custom Field"):
		return
	from frappe.custom.doctype.custom_field.custom_field import create_custom_field

	for spec in V6_CUSTOM_FIELDS:
		dt = str(spec["dt"])
		fname = str(spec["fieldname"])
		if not frappe.db.table_exists(dt):
			continue
		cf_name = f"{dt}-{fname}"
		if not frappe.db.exists("Custom Field", cf_name):
			create_custom_field(dt, dict(spec), ignore_validate=True)


_INDEX_EXISTS_ERRNOS = frozenset({1061})  # ER_DUP_KEYNAME
_INDEX_MISSING_ERRNOS = frozenset({1082, 1091})  # ER_NO_SUCH_INDEX, ER_CANT_DROP_FIELD_OR_KEY


def _mysql_errno(exc: BaseException) -> int | None:
	"""Return numeric MariaDB/MySQL errno if ``exc`` is a PyMySQL error."""
	try:
		import pymysql.err as _pe
	except ImportError:
		return None
	if isinstance(exc, _pe.MySQLError):
		args = getattr(exc, "args", ())
		if args and isinstance(args[0], int):
			return args[0]
	return None


def _exec_ddl(query: str, *, ignored_errnos: frozenset[int] = frozenset()) -> None:
	"""Execute DDL through Frappe's transaction-safe ``sql_ddl`` path.

	Direct ``frappe.db.sql()`` calls for DDL (``CREATE``, ``ALTER``, ``DROP``)
	raise ``frappe.ImplicitCommitError`` whenever ``transaction_writes > 0``.
	``frappe.db.sql_ddl()`` commits pending writes first before running DDL.
	"""
	try:
		sql_ddl = getattr(frappe.db, "sql_ddl", None)
		if callable(sql_ddl):
			sql_ddl(query)
		else:
			commit = getattr(frappe.db, "commit", None)
			if callable(commit):
				commit()
			frappe.db.sql(query)
	except Exception as exc:
		if _mysql_errno(exc) in ignored_errnos:
			return
		raise


def _get_sqlite_index_columns(idx_name: str) -> list[str]:
	rows = frappe.db.sql(f"PRAGMA index_info(`{idx_name}`)", as_dict=True)
	return [str(r.get("name") or "") for r in (rows or []) if r.get("name")]


def _get_index_columns(dt: str, idx_name: str) -> tuple[list[str], bool]:
	"""Return ``(ordered_columns, is_sqlite)`` for ``idx_name`` on ``tab{dt}``."""
	if getattr(frappe.db, "db_type", None) == "sqlite":
		return _get_sqlite_index_columns(idx_name), True
	try:
		idx_rows = frappe.db.sql(
			"""
			select Column_name
			from information_schema.statistics
			where table_schema = database()
			  and table_name = %s
			  and index_name = %s
			order by seq_in_index asc
			""",
			(f"tab{dt}", idx_name),
			as_dict=True,
		)
	except Exception as exc:
		import sqlite3

		if isinstance(exc, sqlite3.OperationalError):
			return _get_sqlite_index_columns(idx_name), True
		raise
	cols = [
		str(r.get("Column_name") or r.get("column_name") or r.get("COLUMN_NAME") or "")
		for r in (idx_rows or [])
	]
	return cols, False


def _safe_drop_index(dt: str, idx_name: str, *, is_sqlite: bool = False) -> None:
	"""Drop an index through Frappe's ``sql_ddl`` path, ignoring only missing-index errnos."""
	query = (
		f"drop index if exists `{idx_name}`"
		if is_sqlite
		else f"alter table `tab{dt}` drop index `{idx_name}`"
	)
	_exec_ddl(query, ignored_errnos=_INDEX_MISSING_ERRNOS)


def _safe_add_unique(dt: str, fields: tuple[str, ...], idx_name: str) -> None:
	"""Add a composite unique index idempotently, quoting every column name.

	``frappe.db.add_unique`` does NOT quote column names with backticks, causing
	a MariaDB 10.3+ SQL syntax error when a column name is a reserved word
	(e.g. ``row_number`` became a window-function keyword in MariaDB 10.3).

	We bypass ``frappe.db.add_unique`` and execute
	``CREATE UNIQUE INDEX IF NOT EXISTS`` via Frappe's ``sql_ddl`` path with
	explicit backtick-quoted column names so uncommitted transaction writes are
	committed safely and repeated ``bench migrate`` runs remain idempotent.
	"""
	cols_sql = ", ".join(f"`{c}`" for c in fields)
	_exec_ddl(
		f"create unique index if not exists `{idx_name}` on `tab{dt}` ({cols_sql})",
		ignored_errnos=_INDEX_EXISTS_ERRNOS,
	)


def _safe_add_index(dt: str, fields: tuple[str, ...], idx_name: str) -> None:
	"""Add a composite index idempotently, quoting every column name.

	``frappe.db.add_index`` does NOT quote column names with backticks.
	Executes ``CREATE INDEX IF NOT EXISTS`` via Frappe's ``sql_ddl`` path with
	explicit backtick-quoted column names so uncommitted transaction writes are
	committed safely and repeated ``bench migrate`` runs remain idempotent.
	"""
	cols_sql = ", ".join(f"`{c}`" for c in fields)
	_exec_ddl(
		f"create index if not exists `{idx_name}` on `tab{dt}` ({cols_sql})",
		ignored_errnos=_INDEX_EXISTS_ERRNOS,
	)


def ensure_v6_indexes() -> None:
	"""Idempotently evolve `CSKH Work Item` composite uniqueness & add v6 composite indexes."""
	if frappe.db.table_exists("CSKH Work Item") and frappe.db.has_column("CSKH Work Item", "cycle_number"):
		cols, is_sqlite = _get_index_columns("CSKH Work Item", "cskh_domain_unique")
		if cols == ["campaign", "lead"]:
			_safe_drop_index("CSKH Work Item", "cskh_domain_unique", is_sqlite=is_sqlite)
		_safe_add_unique("CSKH Work Item", ("campaign", "lead", "cycle_number"), "cskh_domain_unique")

	composite_uniques = {
		"CSKH Import Row": (("import_batch", "row_number"), "cskh_import_row_uq"),
		"CSKH Interview Appointment": (("work_item", "idempotency_key"), "cskh_iv_appt_idem_uq"),
		"CSKH Joining Appointment": (("work_item", "idempotency_key"), "cskh_join_appt_idem_uq"),
		"CSKH Workday Confirmation": (("placement", "idempotency_key"), "cskh_wd_conf_idem_uq"),
		"CSKH Milestone Event": (("placement", "idempotency_key"), "cskh_ms_evt_idem_uq"),
	}
	for dt, (fields, idx_name) in composite_uniques.items():
		if frappe.db.table_exists(dt):
			_safe_add_unique(dt, fields, idx_name)

	lookups = {
		"CSKH Work Item": (
			(("status", "assigned_to", "next_action_due"), "cskh_wi_status_owner_due_idx"),
			(("status", "assigned_to", "attempt_count"), "cskh_wi_active_cov_idx"),
			(("assigned_at", "cycle_source_group"), "cskh_wi_opened_src_idx"),
			(("lead", "assigned_at", "creation"), "cskh_wi_lead_opened_idx"),
			(
				("assigned_at", "assigned_to", "owner_at_close", "closed_by", "status", "cycle_source_group"),
				"cskh_wi_opened_cov_idx",
			),
			(("assigned_at", "creation", "assigned_to", "owner_at_close"), "cskh_wi_create_null_idx"),
			(("has_gt7d_milestone", "assigned_to"), "cskh_wi_gt7d_idx"),
			(("cycle_source_group",), "cskh_wi_cyc_src_idx"),
			(("assigned_to",), "cskh_wi_assg_idx"),
			(("owner_at_close",), "cskh_wi_oac_idx"),
			(("campaign",), "cskh_wi_camp_idx"),
			(("referrer",), "cskh_wi_ref_idx"),
			(("target_factory",), "cskh_wi_factory_idx"),
		),
		"CSKH Contact Attempt": (
			(
				(
					"occurred_at",
					"performed_by",
					"work_item",
					"lead",
					"connected_snapshot",
					"contact_attempt_snapshot",
				),
				"cskh_att_occ_cov_idx",
			),
			(
				(
					"performed_by",
					"occurred_at",
					"work_item",
					"lead",
					"connected_snapshot",
					"contact_attempt_snapshot",
				),
				"cskh_att_perf_occ_cov_idx",
			),
		),
		"CSKH Attempt Correction": ((("attempt", "action", "status"), "cskh_ac_att_act_idx"),),
		"CSKH Worker Phone": (
			(("lead", "is_active"), "cskh_wp_lead_active_idx"),
			(("normalized_phone", "is_active"), "cskh_wp_phone_active_idx"),
		),
		"CSKH Interview Appointment": (
			(("creation", "owner_user"), "cskh_iv_cre_owner_idx"),
			(("scheduled_at", "status", "owner_user"), "cskh_iv_sched_owner_idx"),
			(("attended_at", "status", "result_owner"), "cskh_iv_att_owner_idx"),
		),
		"CSKH Joining Appointment": (
			(("expected_start_date", "status", "owner_user"), "cskh_ja_exp_owner_idx"),
		),
		"CSKH Placement": (
			(("work_item", "has_effective_milestone", "employment_status"), "cskh_plc_wi_cov_idx"),
			(("actual_start_date", "owner_at_placement", "employment_status"), "cskh_plc_cohort_idx"),
			(("employment_status", "expected_milestone_check_date"), "cskh_plc_verdue_idx"),
			(("closure_type", "resigned_date", "owner_at_placement"), "cskh_plc_res_idx"),
			(("receiving_company",), "cskh_plc_comp_idx"),
			(("owner_at_placement", "receiving_company"), "cskh_plc_own_comp_idx"),
		),
		"CSKH Workday Confirmation": ((("placement", "check_date"), "cskh_wdc_plc_chk_idx"),),
		"CSKH Milestone Event": (
			(("status", "confirmed_at", "credited_owner"), "cskh_mse_period_idx"),
			(("placement", "status", "credited_owner"), "cskh_mse_plc_st_idx"),
		),
		"CSKH Phone Conflict": ((("status", "normalized_phone"), "cskh_pc_status_phone_idx"),),
	}
	for dt, specs in lookups.items():
		if frappe.db.table_exists(dt):
			for fields, idx_name in specs:
				_safe_add_index(dt, fields, idx_name)

	if frappe.db.table_exists("CRM Lead") and frappe.db.has_column("CRM Lead", "creation"):
		_safe_add_index("CRM Lead", ("creation",), "cskh_lead_creation_idx")
	if frappe.db.table_exists("CRM Lead Source"):
		if frappe.db.has_column("CRM Lead Source", "cskh_normalized_name_key"):
			_safe_add_unique("CRM Lead Source", ("cskh_normalized_name_key",), "cskh_lead_source_norm_key_uq")
		if frappe.db.has_column("CRM Lead Source", "cskh_source_group"):
			_safe_add_index("CRM Lead Source", ("cskh_source_group",), "cskh_lead_source_group_idx")
	if (
		frappe.db.table_exists("CRM Task")
		and frappe.db.has_column("CRM Task", "cskh_is_followup")
		and frappe.db.has_column("CRM Task", "cskh_work_item")
	):
		_safe_add_index(
			"CRM Task",
			("cskh_is_followup", "due_date", "status", "assigned_to", "cskh_work_item"),
			"cskh_task_due_cov_idx",
		)


def ensure_v6_seeds() -> None:
	"""Seed missing Plan §5.3 contact outcome codes & disable legacy manual milestone/stage outcomes."""
	if not frappe.db.table_exists("CSKH Outcome Code"):
		return

	new_outcomes = [
		{
			"code": "working_elsewhere",
			"label_vi": "Đang làm nơi khác",
			"result_group": "negative",
			"is_connected": 1,
			"is_interested": 0,
			"is_conversion": 0,
			"is_terminal": 0,
			"is_do_not_contact": 0,
			"requires_followup": 0,
			"requires_note": 0,
			"enabled": 1,
			"sort_order": 55,
		},
		{
			"code": "not_suitable",
			"label_vi": "Không phù hợp",
			"result_group": "negative",
			"is_connected": 1,
			"is_interested": 0,
			"is_conversion": 0,
			"is_terminal": 0,
			"is_do_not_contact": 0,
			"requires_followup": 0,
			"requires_note": 1,
			"enabled": 1,
			"sort_order": 65,
		},
	]
	prev_flag = getattr(frappe.flags, "cskh_in_settings_service", False)
	frappe.flags.cskh_in_settings_service = True
	try:
		for spec in new_outcomes:
			if not frappe.db.exists("CSKH Outcome Code", spec["code"]):
				doc_payload = {"doctype": "CSKH Outcome Code", **spec}
				if frappe.db.has_column("CSKH Outcome Code", "allows_followup"):
					doc_payload["allows_followup"] = 1
				if frappe.db.has_column("CSKH Outcome Code", "is_contact_attempt"):
					doc_payload["is_contact_attempt"] = 1
				frappe.get_doc(doc_payload).insert(ignore_permissions=True)

		# Disable legacy synthetic stage/7-day outcomes from manual contact logging while keeping history readable
		for legacy_code in LEGACY_DISABLED_MANUAL_OUTCOME_CODES:
			if frappe.db.exists("CSKH Outcome Code", legacy_code):
				frappe.db.set_value("CSKH Outcome Code", legacy_code, "enabled", 0, update_modified=False)
	finally:
		frappe.flags.cskh_in_settings_service = prev_flag
