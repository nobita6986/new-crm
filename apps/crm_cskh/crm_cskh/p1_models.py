"""P1 domain model: validation, state machines and DB constraints.

Every P1 invariant that can be expressed as a DB constraint lives in the DocType
JSON (unique flags) and is re-asserted here as an application-level check so a
misuse fails closed with a readable message instead of a raw IntegrityError.

Naming follows the app convention chosen at P0: `p1_*` modules hold the domain
logic for the P1 layer, `services/` holds the controlled service layer.
"""

import json

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import get_datetime, now_datetime

from crm_cskh.services.phone_identity import InvalidPhone, normalize_vn_phone

# P2 (`ADR-P2-01`, `docs/state-machine.md`): active work items include `queued`,
# `assigned`, `in_progress`, and `on_hold`. Owned active states (`assigned`,
# `in_progress`, `on_hold`) require `assigned_to` + `assigned_at` and count
# toward assignee capacity.
OWNED_ACTIVE_WORK_ITEM_STATES = ("assigned", "in_progress", "on_hold")
ACTIVE_WORK_ITEM_STATES = ("queued", "assigned", "in_progress", "on_hold")
TERMINAL_WORK_ITEM_STATES = ("revoked", "closed")
MIN_TARGET_WORKDAYS = 8

IMPORT_STATUS_TRANSITIONS = {
	"DRY_RUN": ("CONFIRMED", "FAILED"),
	"CONFIRMED": ("QUEUED", "FAILED"),
	"QUEUED": ("RUNNING", "FAILED"),
	"RUNNING": ("COMPLETED", "COMPLETED_WITH_ERRORS", "FAILED"),
	"COMPLETED": (),
	"COMPLETED_WITH_ERRORS": ("QUEUED",),
	"FAILED": ("QUEUED",),
}

RUN_STATUS_TRANSITIONS = {
	"planned": ("queued", "running", "failed"),
	"queued": ("running", "failed"),
	"running": ("queued", "completed", "completed_with_errors", "failed"),
	"completed": (),
	"completed_with_errors": ("planned", "queued"),
	"failed": ("planned", "queued"),
}


def ensure_indexes(doctype):
	"""Create the P1 constraints that Frappe's DocType sync cannot express.

	`unique: 1` on a DocField already produces a unique index; the composite
	uniqueness rules of P1 §5.6 need `frappe.db.add_unique` and therefore live
	here. Every call is idempotent (Frappe checks the constraint name first),
	which is what makes `bench migrate` safe to run twice.

	Important: `frappe.db.has_column("CSKH Work Item", ...)` must only be
	called when `doctype == "CSKH Work Item"`.  During a fresh `bench migrate`
	the DocTypes are synced in alphabetical order; if this function is called
	for `CSKH Distribution Run` before `CSKH Work Item`'s table has been
	created, the `has_column` probe issues a `SHOW COLUMNS FROM tabCSKH Work
	Item` query that raises `pymysql.err.ProgrammingError` because the table
	does not exist yet.
	"""
	# Resolve the CSKH Work Item unique key lazily — only when we are actually
	# processing that doctype so that the has_column probe never fires for an
	# unrelated doctype whose table may already exist.
	if doctype == "CSKH Work Item":
		work_item_unique_cols = (
			("campaign", "lead", "cycle_number")
			if frappe.db.has_column("CSKH Work Item", "cycle_number")
			else ("campaign", "lead")
		)
	else:
		work_item_unique_cols = None

	unique = {
		"CSKH Work Item": work_item_unique_cols,
		"CSKH Assignment Rule": ("campaign", "user", "version"),
		"CSKH Import Batch Lead": ("import_batch", "lead"),
	}
	if doctype in unique and unique[doctype] is not None:
		frappe.db.add_unique(doctype, unique[doctype], "cskh_domain_unique")
	indexes = {
		"CSKH Work Item": (
			("assigned_to", "status", "assigned_at"),
			("campaign", "status"),
			("lead", "status"),
		),
		"CSKH Assignment History": (
			("work_item", "event_at"),
			("to_user", "ownership_start", "ownership_end"),
		),
		"CSKH Distribution Run": (("campaign", "status"),),
		"CSKH Import Batch Lead": (
			("lead", "import_batch"),
			("import_batch", "outcome"),
		),
	}
	for i, fields in enumerate(indexes.get(doctype, ())):
		frappe.db.add_index(doctype, fields, f"cskh_lookup_{i}")


def _reject_status_change(doc, transitions, label):
	status = doc.status
	if doc.is_new():
		return
	previous = doc.get_doc_before_save()
	if not previous or previous.status == status:
		return
	if status not in transitions.get(previous.status, ()):
		frappe.throw(
			_("{0} cannot move from {1} to {2}.").format(label, previous.status, status),
			frappe.ValidationError,
		)


def _validate_target_workdays(doc, *, prev=None, is_legacy: bool = False) -> None:
	"""Enforce `target_workdays >= 8` on new/modified records while preserving untouched legacy `< 8` rows."""
	if not hasattr(doc, "target_workdays"):
		return
	raw_tw = getattr(doc, "target_workdays", None)
	if raw_tw is None or str(raw_tw).strip() == "":
		doc.target_workdays = 7 if is_legacy else MIN_TARGET_WORKDAYS
		return
	try:
		tw = int(raw_tw)
	except (TypeError, ValueError):
		frappe.throw(
			_("Số ngày công mục tiêu (target_workdays) phải là số nguyên >= {0}.").format(
				MIN_TARGET_WORKDAYS
			),
			frappe.ValidationError,
		)
	doc.target_workdays = tw
	in_mig = bool(getattr(frappe.flags, "in_migrate", False) or getattr(frappe.flags, "in_install", False))
	if tw < MIN_TARGET_WORKDAYS and not is_legacy and not in_mig:
		prev_doc = prev if prev is not None else (doc.get_doc_before_save() if not doc.is_new() else None)
		unchanged_legacy = (
			not doc.is_new()
			and not getattr(doc.flags, "_explicit_target_workdays_set", False)
			and prev_doc is not None
			and getattr(prev_doc, "target_workdays", None) is not None
			and int(getattr(prev_doc, "target_workdays", 0) or 0) == tw
		)
		if not unchanged_legacy:
			frappe.throw(
				_("Số ngày công mục tiêu (target_workdays) phải >= {0}.").format(MIN_TARGET_WORKDAYS),
				frappe.ValidationError,
			)


def assert_campaign_allows_new_cycle(campaign_id: str | None, *, allow_empty: bool = False) -> int:
	"""Verify `campaign_id` exists, is not `Closed`, and meets `target_workdays >= 8` before opening a new cycle."""
	from crm_cskh.services.errors import Conflict, InvalidRequest, NotFound

	camp_key = str(campaign_id or "").strip()
	if not camp_key:
		if allow_empty:
			return MIN_TARGET_WORKDAYS
		raise InvalidRequest("Mã chiến dịch chăm sóc là bắt buộc.")
	cols = ["name", "status"]
	has_tw = frappe.db.has_column("CSKH Campaign", "target_workdays")
	if has_tw:
		cols.append("target_workdays")
	camp_doc = frappe.db.get_value("CSKH Campaign", camp_key, cols, as_dict=True)
	if not camp_doc:
		camp_doc = frappe.db.get_value("CSKH Campaign", {"code": camp_key}, cols, as_dict=True)
	if not camp_doc:
		raise NotFound("Không tìm thấy chiến dịch chăm sóc.")
	if camp_doc.status == "Closed":
		raise Conflict(
			"Chiến dịch đã đóng (Closed); không thể tạo hoặc mở chu kỳ chăm sóc mới.",
			code="CONFLICT",
		)
	if has_tw:
		raw_tw = camp_doc.get("target_workdays")
		if raw_tw is not None and str(raw_tw).strip() != "":
			try:
				tw = int(raw_tw)
			except (TypeError, ValueError) as exc:
				raise InvalidRequest(
					f"Số ngày công mục tiêu của chiến dịch phải >= {MIN_TARGET_WORKDAYS}."
				) from exc
			if tw > 0 and tw < MIN_TARGET_WORKDAYS:
				raise InvalidRequest(
					f"Chiến dịch '{camp_doc.name}' đang giữ cấu hình legacy ({tw} ngày công < {MIN_TARGET_WORKDAYS}); "
					f"vui lòng nâng mốc ngày công lên >= {MIN_TARGET_WORKDAYS} trước khi tạo hoặc mở chu kỳ mới."
				)
			if tw >= MIN_TARGET_WORKDAYS:
				return tw
	return MIN_TARGET_WORKDAYS


class Campaign(Document):
	def validate(self):
		prev = None
		if not self.is_new():
			prev = self.get_doc_before_save()
			self.flags._prev_campaign_status = prev.status if prev else None
		else:
			self.flags._prev_campaign_status = None

		_validate_target_workdays(self, prev=prev, is_legacy=False)

		if self.started_at and self.ended_at and get_datetime(self.ended_at) < get_datetime(self.started_at):
			frappe.throw(_("The end date must not precede the start date."))
		if self.rule_version is not None and self.rule_version < 1:
			frappe.throw(_("The rule version must be positive."))
		if self.selection_json:
			try:
				selection = json.loads(self.selection_json)
			except (ValueError, TypeError):
				frappe.throw(_("The selection must be a JSON object."))
			if not isinstance(selection, dict):
				frappe.throw(_("The selection must be a JSON object."))
		if self.status == "Closed" and frappe.db.exists(
			"CSKH Work Item", {"campaign": self.name, "status": ["in", ACTIVE_WORK_ITEM_STATES]}
		):
			frappe.throw(
				_(
					"Resolve the active work items before closing the campaign; nothing is released implicitly."
				)
			)

	def on_update(self):
		prev_status = getattr(self.flags, "_prev_campaign_status", None)
		if prev_status and prev_status != self.status:
			from crm_cskh.services import sla_engine

			sla_engine.on_campaign_status_changed_in_tx(
				campaign=self.name,
				previous_status=prev_status,
				new_status=self.status,
				actor=frappe.session.user,
			)


class AssignmentRule(Document):
	def validate(self):
		if self.weight is None or self.weight <= 0 or self.capacity_limit < 0 or self.version < 1:
			frappe.throw(_("Weight and version must be positive; capacity must not be negative."))
		if not frappe.db.get_value("User", self.user, "enabled") or "Sales User" not in frappe.get_roles(
			self.user
		):
			frappe.throw(_("The assignee must be an enabled Sales User."))
		if self.effective_from and self.effective_to:
			if get_datetime(self.effective_to) < get_datetime(self.effective_from):
				frappe.throw(_("The end date must not precede the start date."))
		if frappe.db.exists(
			"CSKH Assignment Rule",
			{
				"campaign": self.campaign,
				"user": self.user,
				"version": self.version,
				"name": ["!=", self.name],
			},
		):
			frappe.throw(_("This campaign, assignee and version already has a rule."))


class WorkItem(Document):
	def validate(self):
		if not getattr(self, "revision", None) or int(self.revision or 0) < 1:
			self.revision = 1
		if hasattr(self, "cycle_number") and (
			not getattr(self, "cycle_number", None) or int(self.cycle_number or 0) < 1
		):
			self.cycle_number = 1
		is_legacy_item = bool(int(getattr(self, "legacy_7d_rule", 0) or 0))
		_validate_target_workdays(
			self,
			is_legacy=is_legacy_item,
		)
		in_mig = bool(
			getattr(frappe.flags, "in_migrate", False) or getattr(frappe.flags, "in_install", False)
		)
		if (
			self.is_new()
			and not is_legacy_item
			and not in_mig
			and getattr(self, "campaign", None)
			and frappe.db.has_column("CSKH Campaign", "target_workdays")
		):
			camp_tw = frappe.db.get_value("CSKH Campaign", self.campaign, "target_workdays")
			if camp_tw is not None and str(camp_tw).strip() != "":
				try:
					parsed_camp_tw = int(camp_tw)
				except (TypeError, ValueError):
					parsed_camp_tw = 0
				if 0 < parsed_camp_tw < MIN_TARGET_WORKDAYS:
					frappe.throw(
						_(
							"Chiến dịch đang giữ cấu hình legacy dưới {0} ngày công; "
							"vui lòng nâng mốc ngày công lên >= {0} trước khi tạo chu kỳ mới."
						).format(MIN_TARGET_WORKDAYS),
						frappe.ValidationError,
					)
		if hasattr(self, "active_lead_lock"):
			if self.status in OWNED_ACTIVE_WORK_ITEM_STATES:
				self.active_lead_lock = self.lead
			elif self.status == "queued" and getattr(self, "active_lead_lock", None):
				self.active_lead_lock = self.lead
			else:
				self.active_lead_lock = None
		if self.status in OWNED_ACTIVE_WORK_ITEM_STATES and not self.assigned_to:
			frappe.throw(_("An assigned work item requires an assignee."))
		if self.status in ("queued", "revoked", "closed") and self.assigned_to:
			frappe.throw(_("A queued, revoked or closed work item must not have an assignee."))
		if self.status in OWNED_ACTIVE_WORK_ITEM_STATES and not self.assigned_at:
			frappe.throw(_("An assigned work item requires an assignment timestamp."))
		if self.status == "on_hold" and not getattr(self, "open_callback_task", None):
			frappe.throw(_("An on-hold work item requires an open callback task."))
		if self.status in ("queued", "revoked", "closed") and getattr(self, "open_callback_task", None):
			frappe.throw(_("A queued, revoked or closed work item must not hold an open callback task."))


class ActiveClaim(Document):
	def validate(self):
		item = frappe.db.get_value(
			"CSKH Work Item", self.work_item, ["lead", "campaign", "status"], as_dict=True
		)
		if not item or item.lead != self.lead or (item.campaign or None) != (self.campaign or None):
			frappe.throw(_("The active claim must reference the same lead and campaign as its work item."))
		if item.status not in ACTIVE_WORK_ITEM_STATES:
			frappe.throw(_("Only an active work item may hold an active claim."))


class IdentityIndex(Document):
	def validate(self):
		try:
			self.normalized_phone = normalize_vn_phone(self.normalized_phone)
		except InvalidPhone:
			frappe.throw(_("The phone identity must be a canonical Vietnamese mobile number."))
		lead_phone = frappe.db.get_value("CRM Lead", self.canonical_lead, "mobile_no")
		if not lead_phone:
			frappe.throw(_("The canonical lead must have a mobile number."))
		try:
			if normalize_vn_phone(lead_phone) != self.normalized_phone:
				raise InvalidPhone("Identity mismatch")
		except InvalidPhone:
			frappe.throw(_("The phone identity must match the canonical lead mobile number."))


class ImportBatch(Document):
	def validate(self):
		if not frappe.db.get_value("File", self.source_file, "is_private"):
			frappe.throw(_("Import source files must be private."))
		for field in ("total_rows", "valid_rows", "new_rows", "duplicate_rows", "error_rows"):
			if self.get(field, 0) < 0:
				frappe.throw(_("Import counters must not be negative."))
		if self.mapping_json:
			try:
				mapping = json.loads(self.mapping_json)
			except (ValueError, TypeError):
				frappe.throw(_("Column mapping must be a JSON object."))
			if not isinstance(mapping, dict):
				frappe.throw(_("Column mapping must be a JSON object."))
		_reject_status_change(self, IMPORT_STATUS_TRANSITIONS, _("The import batch"))


class ImportBatchLead(Document):
	def validate(self):
		if self.outcome not in ("created", "reused"):
			frappe.throw(_("Import batch lead outcome must be created or reused."))
		if int(self.row_number or 0) < 0:
			frappe.throw(_("Import batch lead row number must not be negative."))
		if frappe.db.exists(
			"CSKH Import Batch Lead",
			{
				"import_batch": self.import_batch,
				"lead": self.lead,
				"name": ["!=", self.name],
			},
		):
			frappe.throw(_("This import batch and lead link already exists."))


class DistributionRun(Document):
	def validate(self):
		if self.rule_version < 1:
			frappe.throw(_("The rule version must be positive."))
		if not self.selection_fingerprint:
			frappe.throw(_("The selection fingerprint is required."))
		if self.preview_json:
			try:
				json.loads(self.preview_json)
			except (ValueError, TypeError):
				frappe.throw(_("The preview payload must be valid JSON."))
		if self.actual_json:
			try:
				json.loads(self.actual_json)
			except (ValueError, TypeError):
				frappe.throw(_("The actual payload must be valid JSON."))
		if self.state_json:
			try:
				state = json.loads(self.state_json)
			except (ValueError, TypeError):
				frappe.throw(_("The allocator state must be valid JSON."))
			if not isinstance(state, dict):
				frappe.throw(_("The allocator state must be a JSON object."))
		_reject_status_change(self, RUN_STATUS_TRANSITIONS, _("The distribution run"))


class AssignmentHistory(Document):
	def before_insert(self):
		if not self.actor:
			self.actor = frappe.session.user
		if not self.event_at:
			self.event_at = now_datetime()
		if not self.event_id:
			frappe.throw(_("The event id is required so the event stays idempotent."))
		if (
			self.action in ("assign", "reassign", "reopen")
			and self.to_user
			and frappe.db.has_column("CSKH Assignment History", "attribution_status")
			and not getattr(self, "attribution_status", None)
		):
			from crm_cskh.services.attribution import resolve_team_for_user_at

			team_node, attr_status = resolve_team_for_user_at(
				self.to_user,
				self.ownership_start or self.event_at,
				allow_live_capture_for_current_tx=True,
			)
			self.team_at_assignment = team_node
			self.attribution_status = attr_status

	def before_save(self):
		if not self.is_new():
			frappe.throw(_("Assignment history is append-only; use a compensating event."))
		if self.ownership_start and self.ownership_end:
			if get_datetime(self.ownership_end) < get_datetime(self.ownership_start):
				frappe.throw(_("The end date must not precede the start date."))
		if self.action in ("assign", "reassign", "reopen") and not self.to_user:
			frappe.throw(_("An assignment event requires a target user."))
		if self.action in ("revoke", "close") and self.to_user:
			frappe.throw(_("A revocation event must not have a target user."))

	def on_trash(self):
		frappe.throw(_("Assignment history is append-only; use a compensating event."))
