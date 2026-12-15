"""Stage 1: matcher shapes and reconcile outcomes. Offline."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from service import reconcile
from service.service_registry import RegistryError
from service.target_generation import match_record

PATH = "/sms/SkillDomain/GetSelectListSkillDomain"


def fields(*names, link=None, **extra):
    return [{"field_name": n, **({"link_field": link} if link else {}), **extra} for n in names]


class MatcherShapes(unittest.TestCase):
    def test_skill_domain_shape(self):
        f = fields("DomainCode", "DomainName", link="DomainId")
        picker = {"columns": ["DomainCode", "DomainName"], "path": PATH, "id": "DomainId"}
        rec = {"DomainId": 5, "DomainCode": "PRD", "DomainName": "Production"}
        row = {"DomainCode": "PRD", "DomainName": "Production"}
        self.assertEqual(match_record([rec], row, f, picker, "SD", {}), rec)
        self.assertIsNone(match_record([rec], {"DomainCode": "QLT", "DomainName": "Quality"}, f, picker, "SD", {}))

    def test_skill_domain_with_plain_code_name_columns(self):
        f = fields("DomainCode", "DomainName", link="DomainId")
        picker = {"columns": ["Code", "Name"], "path": PATH, "id": "DomainId"}
        rec = {"Code": "PRD", "Name": "Production"}
        self.assertEqual(match_record([rec], {"DomainCode": "PRD", "DomainName": "Production"}, f, picker, "SD", {}), rec)

    def test_matrix_code_title_linked_to_config_id(self):
        f = fields("MatrixCode", "MatrixTitle", link="ConfigId")
        picker = {"columns": ["MatrixCode", "MatrixTitle"], "path": "/sms/SkillMatrixConfig/GetSelectList", "id": "ConfigId"}
        rec = {"MatrixCode": "M1", "MatrixTitle": "Plant skills"}
        self.assertEqual(match_record([rec], {"MatrixCode": "M1", "MatrixTitle": "Plant skills"}, f, picker, "MC", {}), rec)

    def test_primary_key_marks_own_link(self):
        f = fields("WiCode", "WiTitle", link="WiId") + [{"field_name": "WiId", "primary_key": True}]
        picker = {"columns": ["WiCode", "WiTitle"], "path": "/wis/Wi/GetSelectListWi"}
        rec = {"WiCode": "WI-1", "WiTitle": "Assemble"}
        self.assertEqual(match_record([rec], {"WiCode": "WI-1", "WiTitle": "Assemble"}, f, picker, "WI", {}), rec)

    def test_parent_link_is_not_an_own_key(self):
        f = fields("DomainName", link="DomainId")
        picker = {"columns": ["SkillName"], "path": "/sms/Skill/GetSelectListSkill", "id": "SkillId"}
        with self.assertRaisesRegex(RegistryError, "Cannot identify"):
            match_record([], {"DomainName": "Production"}, f, picker, "SKILL", {})

    def test_ambiguous_duplicates_refused(self):
        f = fields("DomainCode", "DomainName", link="DomainId")
        picker = {"columns": ["DomainCode", "DomainName"], "path": PATH, "id": "DomainId"}
        rec = {"DomainCode": "PRD", "DomainName": "Production"}
        with self.assertRaisesRegex(RegistryError, "Multiple"):
            match_record([rec, dict(rec)], {"DomainCode": "PRD", "DomainName": "Production"}, f, picker, "SD", {})

    def test_same_code_different_name_refused(self):
        f = fields("DomainCode", "DomainName", link="DomainId")
        picker = {"columns": ["DomainCode", "DomainName"], "path": PATH, "id": "DomainId"}
        with self.assertRaisesRegex(RegistryError, "different"):
            match_record([{"DomainCode": "PRD", "DomainName": "Other"}], {"DomainCode": "PRD", "DomainName": "Production"},
                         f, picker, "SD", {})

    def test_erp_shortened_value_still_matches(self):
        f = fields("DomainCode", "DomainName", link="DomainId", max_length=10)
        picker = {"columns": ["DomainCode", "DomainName"], "path": PATH, "id": "DomainId"}
        rec = {"DomainCode": "PRD", "DomainName": "Production"}
        row = {"DomainCode": "PRD", "DomainName": "Production Line"}
        self.assertEqual(match_record([rec], row, f, picker, "SD", {}), rec)

    def test_composite_key_both_must_agree(self):
        f = fields("ItemCode", "ItemName")
        picker = {"columns": ["Code", "Name"], "path": "/x/Item/GetSelectListItem"}
        recs = [{"Code": "A", "Name": "One"}, {"Code": "B", "Name": "Two"}]
        self.assertEqual(match_record(recs, {"ItemCode": "B", "ItemName": "Two"}, f, picker, "I", {}), recs[1])


def pending_found(row=True):
    detail = {"screen_id": "SD", "key": "k1", "row": {"DomainCode": "PRD", "DomainName": "Production"},
              "manifest": {"key": "k1", "links": {}}, "ids": {}, "display_names": [], "save_path": "/sms/SkillDomain/SaveSkillDomain",
              "screen": "Skill Domain", "module": "sms", "kms_module": "skillmanagement", "feature_id": "F", "feature_name": "Skill Domain",
              "fields_source": "kms", "resolved_via": "kms",
              "fields": fields("DomainCode", "DomainName", link="DomainId")} if row else None
    return {"run_id": 9, "params": {"target_context": {"database": "demo"}, "connected_job_id": "j"},
            "write": {"screen_id": "SD", "key": "k1"}, "row": detail, "mode": "add", "domain": "d", "subdomain": "s", "geography": "g"}


class FakeRunner:
    def __init__(self, records):
        self.registry = SimpleNamespace(pickers={"x": 1}, screen_picker=lambda p: {
            "columns": ["DomainCode", "DomainName"], "path": PATH, "id": "DomainId"},
            read_operation=AsyncMock(return_value=({"parameters": [], "method": "GET"}, "DomainId")))
        self.lookup = AsyncMock(return_value=records)
        self.call = AsyncMock(return_value={"Body": {"DomainId": 5, "DomainCode": "PRD", "DomainName": "Production"}})


class ReconcileOutcomes(unittest.IsolatedAsyncioTestCase):
    def patches(self, found, runner):
        session = SimpleNamespace(database="demo", api_host="https://erp.invalid", header={})
        return [patch.object(reconcile, "pending", AsyncMock(return_value=found)),
                patch.object(reconcile.apm_auth, "get_session", return_value=session),
                patch.object(reconcile, "clear", AsyncMock()),
                patch("service.target_generation.ConnectedRunner", return_value=runner),
                patch.object(reconcile.run_store, "save_run", AsyncMock(return_value={"saved": True})),
                patch.object(reconcile.run_store, "finish_connected_run", AsyncMock())]

    async def run_case(self, found, records):
        runner = FakeRunner(records)
        ps = self.patches(found, runner)
        for p in ps:
            p.start()
        try:
            return await reconcile.reconcile("p", "tok"), ps, runner
        finally:
            for p in ps:
                p.stop()

    async def test_found_is_adopted_and_unlocked(self):
        out, _, runner = await self.run_case(pending_found(), [{"DomainId": 5, "DomainCode": "PRD", "DomainName": "Production"}])
        self.assertEqual((out["status"], out["erp_id"]), ("adopted", 5))
        self.assertTrue(runner.lookup.await_args.kwargs["include_inactive"])

    async def test_not_found_releases_lock(self):
        out, _, _ = await self.run_case(pending_found(), [])
        self.assertEqual(out["status"], "not_saved")

    async def test_ambiguous_stays_locked(self):
        rec = {"DomainId": 5, "DomainCode": "PRD", "DomainName": "Production"}
        with patch.object(reconcile, "clear", AsyncMock()) as clear:
            out, _, _ = await self.run_case(pending_found(), [rec, {**rec, "DomainId": 6}])
        self.assertEqual(out["status"], "blocked")
        clear.assert_not_awaited()

    async def test_old_pending_without_row_needs_discard(self):
        out, _, _ = await self.run_case(pending_found(row=False), [])
        self.assertEqual(out["status"], "blocked")
        self.assertIn("discard=true", out["message"])

    async def test_nothing_pending(self):
        with patch.object(reconcile, "pending", AsyncMock(return_value=None)):
            self.assertEqual((await reconcile.reconcile("p", "tok"))["status"], "nothing_pending")

    async def test_lock_message_names_screen_and_row(self):
        with patch.object(reconcile, "pending", AsyncMock(return_value=pending_found())):
            with self.assertRaisesRegex(ValueError, "Skill Domain.*k1|screen Skill Domain, row key k1"):
                await reconcile.assert_clear("p")


if __name__ == "__main__":
    unittest.main()