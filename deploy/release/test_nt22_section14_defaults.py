#!/usr/bin/env python3
"""Unit tests for `deploy/ops/seed_nt22_section14_defaults.py` (§14 NT22 readiness)."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from types import ModuleType
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "deploy" / "ops" / "seed_nt22_section14_defaults.py"


def _load_seed_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "seed_nt22_section14_defaults", SCRIPT_PATH
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["seed_nt22_section14_defaults"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestNt22Section14Defaults(unittest.TestCase):
    def test_blueprint_enforces_workday_threshold_8_and_zero_pii(self) -> None:
        mod = _load_seed_module()
        res = mod.validate_section14_blueprint()
        self.assertTrue(res["passed"], res["errors"])
        self.assertGreaterEqual(res["lead_sources_count"], 4)
        self.assertEqual(res["receiving_units_count"], 2)
        self.assertEqual(res["default_campaign_target_workdays"], 8)
        self.assertEqual(mod.main(["--self-test"]), 0)

    def test_apply_defaults_is_idempotent_and_creates_zero_pilot_leads(self) -> None:
        mod = _load_seed_module()

        inserted_docs: list[dict[str, object]] = []
        existing_by_key: set[tuple[str, str]] = set()

        fake_frappe = ModuleType("frappe")

        class _FakeDoc:
            def __init__(self, payload: dict[str, object]) -> None:
                self.payload = dict(payload)
                self.flags = ModuleType("flags")
                dt = str(payload["doctype"])
                key = str(
                    payload.get("source_name")
                    or payload.get("unit_code")
                    or payload.get("referrer_code")
                    or payload.get("code")
                    or "doc-1"
                )
                self.name = key
                self._dt = dt

            def insert(self, ignore_permissions: bool = False) -> _FakeDoc:
                assert ignore_permissions is True
                inserted_docs.append(self.payload)
                existing_by_key.add((self._dt, self.name))
                return self

        class _FakeDB:
            def __init__(self) -> None:
                self.commits = 0

            def table_exists(self, dt: str) -> bool:
                return dt in {
                    "CRM Lead Source",
                    "CSKH Receiving Unit",
                    "CSKH Referrer",
                    "CSKH Campaign",
                    "Has Role",
                    "User",
                    "CRM Sales Hierarchy",
                }

            def exists(self, dt: str, name: str) -> bool:
                return (dt, name) in existing_by_key

            def get_value(
                self, dt: str, filters: dict[str, str], field: str
            ) -> str | None:
                assert field == "name"
                key = next(iter(filters.values()))
                return key if (dt, key) in existing_by_key else None

            def has_column(self, dt: str, col: str) -> bool:
                return dt == "CRM Sales Hierarchy" and col == "manager"

            def sql(
                self, query: str, params: tuple[object, ...] = (), as_dict: bool = False
            ):
                assert as_dict is True
                if "from `tabUser`" in query:
                    return [
                        {"user_id": "team1.leader@dev.local", "enabled": 1},
                        {"user_id": "unlinked.leader@dev.local", "enabled": 1},
                    ]
                if "from `tabCRM Sales Hierarchy`" in query:
                    uid = params[0]
                    return (
                        [{"name": "TEAM-A"}] if uid == "team1.leader@dev.local" else []
                    )
                return []

            def commit(self) -> None:
                self.commits += 1

        fake_frappe.db = _FakeDB()  # type: ignore[attr-defined]
        fake_frappe.get_doc = lambda payload: _FakeDoc(payload)  # type: ignore[attr-defined]

        fake_v6 = ModuleType("crm_cskh.v6_models")
        seed_calls = {"count": 0}

        from contextlib import contextmanager

        @contextmanager
        def _fake_auth():
            yield

        def _fake_seeds() -> None:
            seed_calls["count"] += 1

        fake_v6.authorized_v6_write = _fake_auth  # type: ignore[attr-defined]
        fake_v6.ensure_v6_seeds = _fake_seeds  # type: ignore[attr-defined]

        fake_pkg = ModuleType("crm_cskh")

        with mock.patch.dict(
            sys.modules,
            {
                "frappe": fake_frappe,
                "crm_cskh": fake_pkg,
                "crm_cskh.v6_models": fake_v6,
            },
        ):
            first = mod.apply_section14_defaults_in_frappe(dry_run=False)
            second = mod.apply_section14_defaults_in_frappe(dry_run=False)

        self.assertEqual(first["status"], "APPLIED")
        self.assertEqual(len(first["lead_sources"]["created"]), 5)
        self.assertEqual(len(first["receiving_units"]["created"]), 2)
        self.assertEqual(len(first["referrers"]["created"]), 1)
        self.assertEqual(first["pilot_campaign"]["action"], "created")
        self.assertEqual(first["pilot_campaign"]["target_workdays"], 8)

        # Second run is 100% idempotent (0 duplicate inserts)
        self.assertEqual(len(second["lead_sources"]["created"]), 0)
        self.assertEqual(len(second["receiving_units"]["created"]), 0)
        self.assertEqual(len(second["referrers"]["created"]), 0)
        self.assertEqual(second["pilot_campaign"]["action"], "existing_preserved")

        # Fail-closed hierarchy audit distinguishes linked vs unlinked Sales Manager
        audit_map = {r["user"]: r for r in first["sales_managers_hierarchy_audit"]}
        self.assertTrue(audit_map["team1.leader@dev.local"]["team_transfer_ready"])
        self.assertFalse(audit_map["unlinked.leader@dev.local"]["team_transfer_ready"])

        # Zero CRM Lead / Work Item / Placement documents ever inserted
        inserted_doctypes = {str(d["doctype"]) for d in inserted_docs}
        self.assertEqual(
            inserted_doctypes,
            {
                "CRM Lead Source",
                "CSKH Receiving Unit",
                "CSKH Referrer",
                "CSKH Campaign",
            },
        )


if __name__ == "__main__":
    unittest.main()
