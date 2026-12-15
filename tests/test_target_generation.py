"""Offline contract tests: never connect to ERP or save business records."""
import unittest
import copy
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx

from service.apm_client import business_error
from service.service_registry import ServiceRegistry, RegistryError, response_records, record_value, response_record
from service.apm_lookup import target_sql_settings, read_target_sql_record
from service import profiles_service
from service.target_generation import ConnectedRunner, UnknownSave, RunStopped, build_body, match_record
from service.target_run_cache import RunCache, RunScope
from service.job_store import Job
from service import run_store
from models import ResolvedFeature, ScreenResult


def session(client=1):
    return SimpleNamespace(target_id="target", api_host="https://erp.invalid", database="demo",
                           header={"ClientId": client, "UserId": 8}, header_text='{"ClientId":1}')


def operation(schema=None):
    return {"path": "/fms/Asset/SaveAsset", "method": "POST", "spec": {},
            "schema": schema or {"type": "object", "properties": {}},
            "parameters": [], "request_required": False}


class _AsyncContext:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *_):
        return False


class ContractTests(unittest.TestCase):
    def test_readback_unwraps_one_matching_id(self):
        record = {"DomainId": 7, "DomainName": "ERP name"}
        self.assertEqual(response_record({"Body": '{"DomainId":7,"DomainName":"ERP name"}'}, "DomainId", 7), record)
        self.assertEqual(response_record({"Body": record, "ResponseObject": record}, "DomainId", 7), record)
        with self.assertRaisesRegex(RegistryError, "exactly one"):
            response_record({"Body": {"DomainId": 8}}, "DomainId", 7)
        with self.assertRaises(RegistryError):
            response_record({"Body": record, "Data": {**record, "DomainName": "Conflicting"}}, "DomainId", 7)

    def test_sql_database_only_from_authenticated_target(self):
        config = {"ERP_SQL_ENABLED": "true", "ERP_SQL_APM_SERVER": "qcws", "ERP_SQL_HOST": "sqlhost",
                  "ERP_SQL_USER": "reader", "ERP_SQL_PASSWORD": "test-secret", "ERP_SQL_DATABASE": "WRONG"}
        s = session()
        s.api_host = "https://api-qcws.goodbookserp.in"
        with patch.dict(os.environ, config):
            self.assertEqual(target_sql_settings(s)["DATABASE"], "demo")
            s.database = "healthcare"
            self.assertEqual(target_sql_settings(s)["DATABASE"], "healthcare")
            s.header["DatabaseName"] = "other"
            with self.assertRaisesRegex(ValueError, "disagree"):
                target_sql_settings(s)
            s.api_host = "https://api-dev.goodbookserp.in"
            with self.assertRaisesRegex(ValueError, "environment"):
                target_sql_settings(s)

    def test_response_envelopes(self):
        self.assertEqual(response_records({"Body": '{"Data":[{"Id":7}]}'}), [{"Id": 7}])
        self.assertEqual(response_records({"Body": "", "ResponseObject": {"Data": [{"Id": 7}]}}), [{"Id": 7}])
        self.assertEqual(response_records({"Body": '[{"Id":7}]', "ResponseObject": [{"Id": 7}]}), [{"Id": 7}])
        with self.assertRaises(RegistryError):
            response_records({"Data": [], "Rows": []})
        with self.assertRaises(RegistryError):
            response_records({"Body": [{"Id": 7}], "ResponseObject": [{"Id": 8}]})

    def test_lookup_diagnostic_has_structure_but_no_values(self):
        source = "/fms/Asset/GetSelectListAsset"
        with self.assertRaises(RegistryError) as caught:
            response_records({"Body": {"AssetList": [{"Name": "private-record"}]},
                              "ResponseObject": {"Session": "private-token"}}, source=source)
        message = str(caught.exception)
        self.assertIn(source, message)
        self.assertIn("Body:object", message)
        self.assertIn("ResponseObject:object", message)
        self.assertNotIn("private-record", message)
        self.assertNotIn("private-token", message)

        with self.assertRaises(RegistryError) as nested:
            response_records({"Body": {"AssetList": [{"Name": "private-record"}]}}, source=source)
        self.assertIn("AssetList:array", str(nested.exception))
        self.assertNotIn("private-record", str(nested.exception))

    def test_record_field_diagnostic_does_not_guess_or_show_values(self):
        with self.assertRaises(RegistryError) as caught:
            record_value({"AssetTypeId": 12, "DepartmentId": 9, "Name": "private-record"}, "Id",
                         source="/fms/Asset/GetSelectListAsset")
        message = str(caught.exception)
        self.assertIn("AssetTypeId", message)
        self.assertIn("DepartmentId", message)
        self.assertIn("/fms/Asset/GetSelectListAsset", message)
        self.assertNotIn("private-record", message)
        self.assertNotIn("12", message)

    def test_party_branch_id_uses_controller_not_related_party_id(self):
        source = "/as/PartyBranch/GetSelectListPartyBranch"
        record = {"PartyBranchId": 42, "PartyId": 7, "Name": "Branch"}
        self.assertEqual(record_value(record, "Id", source=source), 42)
        with self.assertRaises(RegistryError):
            record_value(record, "Id")
        with self.assertRaisesRegex(RegistryError, "conflicting"):
            record_value({**record, "Id": 8}, "Id", source=source)

    def test_business_failures_and_domain_status(self):
        for value in ({"ok": False}, {"Status": "Failure"}, {"Body": {"Errors": ["invalid"]}}):
            self.assertIsNotNone(business_error(value))
        self.assertIsNone(business_error({"Status": "Success", "Body": {"Id": 4, "Status": 1}}))

    def test_cache_isolation_and_copy(self):
        scope = RunScope.from_session("healthcare", "run1", session())
        self.assertNotEqual(scope, RunScope.from_session("healthcare", "run1", session(2)))
        self.assertNotEqual(scope, RunScope.from_session("automotive", "run1", session()))
        cache = RunCache(scope)
        cache.put(("lookup", "asset"), [{"Id": 7}])
        cache.get(("lookup", "asset"))[0]["Id"] = 99
        self.assertEqual(cache.get(("lookup", "asset"))[0]["Id"], 7)
        cache.invalidate_lookups()
        self.assertIsNone(cache.get(("lookup", "asset")))
        cache.put("save", {"Id": 8})
        cache.clear()
        self.assertIsNone(cache.get("save"))

    def test_expired_cache(self):
        cache = RunCache(RunScope.from_session("p", "r", session()), ttl_seconds=0)
        cache.put("key", [])
        self.assertIsNone(cache.get("key"))

    def test_body_uses_real_fk_and_drops_unknown_fields(self):
        op = operation({"type": "object", "required": ["CategoryId"], "properties": {
            "CategoryId": {"type": "integer"}, "AssetName": {"type": "string"},
            "AssetId": {"type": "integer", "default": -1}}})
        fields = [{"field_name": "AssetId", "primary_key": True}]
        body = build_body(op, {"AssetId": 999, "AssetName": "Scanner", "Random": "x"}, fields, {}, {"CategoryId": 47}, set())
        self.assertEqual(body, {"CategoryId": 47, "AssetName": "Scanner", "AssetId": -1})
        with self.assertRaises(RegistryError):
            build_body(op, {}, fields, {}, {}, set())

    def test_fixed_options(self):
        op = operation({"type": "object", "properties": {"State": {"type": "integer", "enum": [1, 2]}}})
        fields = [{"field_name": "State", "options": [{"label": "Working", "value": 1}]}]
        self.assertEqual(build_body(op, {"State": "Working"}, fields, {}, {}, set()), {"State": 1})
        with self.assertRaises(RegistryError):
            build_body(op, {"State": "Invented"}, fields, {}, {}, set())

    def test_pie_options_enforced_without_swagger_enum(self):
        op = operation({"type": "object", "properties": {"State": {"type": "string"}}})
        fields = [{"field_name": "State", "options": [{"label": "Working", "value": "W"}]}]
        with self.assertRaisesRegex(RegistryError, "allowed ERP option"):
            build_body(op, {"State": "Running"}, fields, {}, {}, set())

    def test_exact_duplicate_match(self):
        fields = [{"field_name": "AssetCode"}, {"field_name": "AssetName"}]
        picker = {"columns": ["Code", "Name"]}
        record = {"Id": 42, "Code": "0007", "Name": "Scanner"}
        row = {"AssetCode": "0007", "AssetName": "Scanner"}
        self.assertEqual(match_record([record], row, fields, picker, "ASSET", {}), record)
        with self.assertRaises(RegistryError):
            match_record([record, record], row, fields, picker, "ASSET", {})
        with self.assertRaises(RegistryError):
            match_record([record], {**row, "AssetName": "Different"}, fields, picker, "ASSET", {})

    def test_exported_asset_route(self):
        registry = ServiceRegistry()
        self.assertEqual(registry.save_path("Asset", "Maintenance"), "/fms/Asset/SaveAsset")
        self.assertEqual(registry.path("Inventory.ItemCategory.Picklist"), "/mms/ItemCategory/GetSelectListItemCategory")

    def test_skill_domain_save_route_uses_controller_when_alias_is_short(self):
        registry = ServiceRegistry()
        self.assertEqual(registry.save_path("Skill Domain", "skillmanagement"),
                         "/sms/SkillDomain/SaveSkillDomain")

    def test_picker_layout_does_not_create_route_ambiguity(self):
        registry = ServiceRegistry()
        registry.aliases = {"Asset": "Inventory.Asset.SelectList"}
        registry.pickers = {
            "Asset": {"PicklistUrl": "Asset", "PicklistSelection": "Id", "PicklistDisplayText": "ThumbNail,Code,Name"},
            "AssetName": {"PicklistUrl": "Asset", "PicklistSelection": "Id", "PicklistDisplayText": "Code,Name,MachineName"},
        }
        self.assertEqual(registry.screen_picker("/fms/Asset/SaveAsset")["id"], "Id")

    def test_code_define_picker_respects_pie_display_column(self):
        registry = ServiceRegistry()
        registry.aliases = {"CodeDefine": "Framework.CodeDefine.Picklist"}
        registry.pickers = {"CodeCategory": {"PicklistUrl": "CodeDefine", "PicklistSelection": "Id",
                                             "PicklistDisplayText": "CategoryCode,CategoryName",
                                             "Params": "/?FirstNumber=-1&MaxResult=-1"}}
        field = {"field_name": "CodeDefineCategoryName", "lookup_source": "CodeDefine", "fk_column": "CATEGORYNAME"}
        picker = registry.picker(field)
        self.assertEqual((picker["path"], picker["display"]),
                         ("/fws/CodeDefine/GetSelectListCodeDefine", "CategoryName"))
        with self.assertRaisesRegex(RegistryError, "no PIE display column"):
            registry.picker({**field, "fk_column": "UNRELATEDCOLUMN"})

    def test_display_mapping_uses_pie_column_for_different_field_names(self):
        parent = {"screen_name": "Meter", "fields": [{"field_name": "MeterName", "db_column": "METERNAME"}]}
        self.assertEqual(ConnectedRunner.parent_display(
            {"field_name": "MeterShareName", "fk_column": "METERNAME"}, parent), "MeterName")
        with self.assertRaisesRegex(RegistryError, "display column"):
            ConnectedRunner.parent_display({"field_name": "MeterShareName", "fk_column": "UNKNOWNCOLUMN"}, parent)

    def test_bundle_orders_parents_and_detects_missing_versions(self):
        parent = {"screen_id": "TYPE", "rows": [{}], "row_manifest": [{"key": "p", "links": {}}]}
        child = {"screen_id": "ASSET", "rows": [{}], "row_manifest": [
            {"key": "c", "links": {"TypeId": {"screen_id": "TYPE", "key": "p"}}}]}
        ordered, valid = run_store.order_portable_screens([child, parent])
        self.assertTrue(valid)
        self.assertEqual([s["screen_id"] for s in ordered], ["TYPE", "ASSET"])
        self.assertFalse(run_store.order_portable_screens([child])[1])


class RunnerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Offline tests must never touch real profile or ERP databases.
        for name, replacement in (
            ("service.target_generation.run_store.connected_profile_lock", lambda p: _AsyncContext(None)),
            ("service.target_generation.profiles_service.bind_apm_target", AsyncMock()),
            ("service.target_generation.run_store.assert_no_uncertain_write", AsyncMock()),
            ("service.target_generation.reconcile.assert_clear", AsyncMock()),
            ("service.target_generation.reconcile.record_pending", AsyncMock()),
            ("service.target_generation.run_store.confirmed_screen_rows", AsyncMock(return_value=[])),
        ):
            patcher = patch(name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.dict(os.environ, {"ERP_SQL_ENABLED": "false"})
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_skill_own_picker_is_not_queried_and_domain_is_generated_first(self):
        skill_id = "SKILLMANAGEMENT_SKILL"
        domain_id = "SKILLMANAGEMENT_SKILL_DOMAIN"
        domain = {"ok": True, "screen_id": domain_id, "screen_name": "Skill Domain",
                  "module": "skillmanagement", "fields": [
                      {"field_name": "DomainCode", "lookup_source": "Skilldomain", "db_table": "MSKILLDOMAIN",
                       "link_field": "DomainId", "required": True},
                      {"field_name": "DomainName", "lookup_source": "Skilldomain", "db_table": "MSKILLDOMAIN",
                       "link_field": "DomainId", "required": True}]}
        group_id = "SKILLMANAGEMENT_SKILL_GROUP"
        group = {"ok": True, "screen_id": group_id, "screen_name": "Skill Group",
                 "module": "skillmanagement", "fields": [
                     {"field_name": "GroupCode", "lookup_source": "Skillgroup", "db_table": "MSKILLGROUP",
                      "link_field": "GroupId", "required": True},
                     {"field_name": "GroupName", "lookup_source": "Skillgroup", "db_table": "MSKILLGROUP",
                      "link_field": "GroupId", "required": True},
                     {"field_name": "DomainName", "lookup_source": "Skilldomain", "link_field": "DomainId",
                      "fk_table": "MSKILLDOMAIN", "required": True}]}
        skill = {"ok": True, "screen_id": skill_id, "screen_name": "Skill",
                 "module": "skillmanagement", "fields": [
                     {"field_name": "SkillCode", "lookup_source": "Skillmaster", "link_field": "SkillId", "required": True},
                     {"field_name": "SkillName", "lookup_source": "Skillmaster", "link_field": "SkillId", "required": True},
                     {"field_name": "DomainName", "lookup_source": "Skilldomain", "link_field": "DomainId", "required": True},
                     {"field_name": "GroupName", "lookup_source": "Skillgroup", "link_field": "GroupId", "required": True}]}
        registry = ServiceRegistry()
        registry.pickers = {
            "Skillmaster": {"PicklistUrl": "Skill", "PicklistSelection": "Id", "PicklistDisplayText": "Code,Name"},
            "Skilldomain": {"PicklistUrl": "SkillDomain", "PicklistSelection": "Id", "PicklistDisplayText": "Code,Name"},
            "Skillgroup": {"PicklistUrl": "SkillGroup", "PicklistSelection": "Id", "PicklistDisplayText": "Code,Name"}}
        registry.aliases = {"Skill": "Skill.Skill.picklist", "SkillDomain": "Skill.Domain.Picklist",
                            "SkillGroup": "Skill.Group.Picklist"}

        async def op(path, host, save=False):
            props = ({"SkillId": {}, "SkillCode": {}, "SkillName": {}, "DomainId": {}, "DomainName": {},
                      "GroupId": {}, "GroupName": {}}
                     if "/Skill/" in path else
                     ({"DomainId": {}, "DomainCode": {}, "DomainName": {}} if "/SkillDomain/" in path else
                      {"GroupId": {}, "GroupCode": {}, "GroupName": {}, "DomainId": {}, "DomainName": {}}))
            return {**operation({"type": "object", "properties": props}), "path": path}

        registry.operation = AsyncMock(side_effect=op)
        request = SimpleNamespace(profile=SimpleNamespace(id="p"), auto_add_parents=True)
        with patch("service.target_generation.apm_auth.get_session", return_value=session()):
            runner = ConnectedRunner(Job("p", "skill"), request, "token", AsyncMock(), AsyncMock(), registry)
            runner.owners = {"MSKILLDOMAIN": domain_id, "MSKILLGROUP": group_id}
            runner.contexts = {skill_id: skill, domain_id: domain, group_id: group}
            runner.selected, runner.selected_count = {skill_id}, 1
            runner.lookup = AsyncMock(side_effect=AssertionError("Own Skill lookup must not run"))
            await runner.plan_fresh([skill])
        self.assertEqual(runner.plan["order"], [domain_id, group_id, skill_id])
        self.assertEqual(runner.plan["screens"][skill_id]["bindings"]["DomainId"]["screen_id"], domain_id)
        self.assertEqual(runner.plan["screens"][skill_id]["bindings"]["GroupId"]["screen_id"], group_id)
        self.assertEqual(runner.plan["screens"][skill_id]["external"], {})
        self.assertNotIn("DomainCode", runner.plan["screens"][domain_id]["omitted"])
        self.assertNotIn("GroupCode", runner.plan["screens"][group_id]["omitted"])
        runner.lookup.assert_not_awaited()

    async def test_storage_keeps_manifest_separate_from_business_values(self):
        conn = AsyncMock()
        rows = [{"AssetName": "Scanner"}]
        manifests = [{"key": "asset1", "links": {"AssetTypeId": {"screen_id": "TYPE", "key": "type1"}}}]
        await run_store._insert_rows(conn, 1, 2, "Asset", 3, 0, rows, manifests)
        query, values = conn.executemany.call_args.args
        self.assertIn("replay_manifest", query)
        self.assertEqual(values[0][4], rows[0])
        self.assertEqual(values[0][6], manifests[0])

    async def test_replay_loader_rejects_missing_parent_before_execution(self):
        bundle = {"run_status": "completed", "dependency_plan": {
            "order": ["ASSET"], "screens": {"ASSET": {"bindings": {"TypeId": {"screen_id": "TYPE"}}}}},
            "screens": [{"screen_id": "ASSET", "screen": "Asset", "rows": [{}],
                         "row_manifest": [{"key": "a", "links": {"TypeId": {"screen_id": "TYPE", "key": "missing"}}}]}]}
        with patch("service.run_store.get_bundle", new=AsyncMock(return_value=bundle)):
            with self.assertRaisesRegex(ValueError, "dependency is missing"):
                await run_store.replay_dataset("healthcare", 5)

    async def test_replay_loader_rejects_legacy_and_partial_runs(self):
        for bundle in ({"run_status": "completed"}, {"run_status": "partial", "dependency_plan": {"order": []}}):
            with patch("service.run_store.get_bundle", new=AsyncMock(return_value=bundle)):
                with self.assertRaisesRegex(ValueError, "completed dependency-first"):
                    await run_store.replay_dataset("healthcare", 5)
    async def test_swagger_uses_docs_host_not_target_host(self):
        spec = {
            "paths": {
                "/Asset/SaveAsset": {
                    "post": {
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {"type": "object", "properties": {"AssetCode": {"type": "string"}}}
                                }
                            }
                        }
                    }
                }
            }
        }
        with patch("service.service_registry.get_swagger_spec", new_callable=AsyncMock, return_value=spec) as fetch:
            result = await ServiceRegistry().operation("/fms/Asset/SaveAsset", "https://api-qcws.goodbookserp.in", save=True)
        fetch.assert_awaited_once_with("fms", "FM")
        self.assertEqual(result["path"], "/fms/Asset/SaveAsset")

    async def test_read_service_uses_explicit_controller_and_id(self):
        registry = ServiceRegistry()
        registry.routes = {"Skill.Domain.Get": {"/sms/SkillDomain/GetSkillDomain"}}
        op = {**operation(), "method": "GET", "parameters": [
            {"in": "query", "name": "DomainId", "required": True}]}
        with patch.object(registry, "operation", new=AsyncMock(return_value=op)):
            self.assertEqual((await registry.read_operation("/sms/SkillDomain/SaveSkillDomain", "host"))[1], "DomainId")
            op["parameters"].append({"in": "query", "name": "OtherId"})
            with self.assertRaises(RegistryError):
                await registry.read_operation("/sms/SkillDomain/SaveSkillDomain", "host")

    async def test_connected_rows_returns_checkpointed_data(self):
        conn = AsyncMock()
        conn.fetch.return_value = [{"id": 31, "data": {"AssetCode": "A1"}}]
        pool = SimpleNamespace(acquire=lambda: _AsyncContext(conn))
        with patch("service.run_store._profile_pool", new_callable=AsyncMock, return_value=pool):
            rows = await run_store.connected_rows("profile", 7, "ASSET")
        self.assertEqual(rows, [{"id": 31, "data": {"AssetCode": "A1"}}])

    async def run_chain(self, parent_exists=False, lose_child=False, policy="reuse_existing", parent_id=73,
                        replay=None, capture=None, deep=False, cycle=False, missing_id=False, external=False,
                        external_id=17, local_failure=False, read_failure=False, changed_parent=False):
        """Exercise persistence/save/read-back ordering without a real network or DB."""
        contexts = {}
        for name in (("Asset", "AssetType", "ParameterSet") if deep else ("Asset", "AssetType")):
            fields = [{"field_name": name + "Code"}, {"field_name": name + "Name"}]
            if name == "Asset":
                fields.extend([
                    {"field_name": "AssetTypeCode", "lookup_source": "AssetType", "link_field": "AssetTypeId", "fk_table": "MASSETTYPE", "required": True},
                    {"field_name": "AssetTypeName", "lookup_source": "AssetType", "link_field": "AssetTypeId", "fk_table": "MASSETTYPE", "required": True},
                ])
            if deep and name == "AssetType":
                fields.append({"field_name": "ParameterSetName", "lookup_source": "ParameterSet",
                               "link_field": "ParameterSetId", "fk_table": "MPARAMETERSET", "required": True})
            if external and name == "AssetType":
                fields.append({"field_name": "CodeDefineCategoryName", "lookup_source": "CodeDefine",
                               "link_field": "CodeDefineId", "fk_table": "MCODEDEFINE", "fk_column": "CATEGORYNAME",
                               "required": True})
            if cycle and name == "AssetType":
                fields.append({"field_name": "AssetName", "lookup_source": "Asset",
                               "link_field": "AssetId", "fk_table": "MASSET", "required": True})
            contexts[name.upper()] = {"ok": True, "screen_id": name.upper(), "screen_name": name,
                "feature": ResolvedFeature(id=name, name=name, data_templates=[name]),
                "apm_module": "FM", "module": "Maintenance", "fields": fields,
                "fields_source": "kms", "resolved_via": "kms"}
        records = {"Asset": [], "AssetType": [{"Id": 73, "Code": "AT", "Name": "Machine",
                    "AssetTypeCode": "AT", "AssetTypeName": "Machine"}] if parent_exists else []}
        records["ParameterSet"] = []
        records["CodeDefine"] = [{"Id": external_id, "CategoryCode": "AT", "CategoryName": "Asset Type"}] if external else []
        events, statuses, checkpoint_rows = [], [], {}

        def picker(name):
            return {"path": name, "query": {}, "id": "Id", "display": "Name", "columns": ["Code", "Name"]}

        async def op(path, host, save=False):
            name = path.split("/")[-2] if "/" in path else path
            schema = {"type": "object", "properties": {name + "Code": {"type": "string"}, name + "Name": {"type": "string"}}}
            if name == "Asset":
                schema["properties"]["AssetTypeId"] = {"type": "integer"}
                schema["required"] = ["AssetTypeId"]
            if name == "AssetType" and (deep or cycle):
                linked = "ParameterSetId" if deep else "AssetId"
                schema["properties"][linked] = {"type": "integer"}
                schema["required"] = [linked]
            if name == "AssetType" and external:
                schema["properties"]["CodeDefineId"] = {"type": "integer"}
                schema["required"] = ["CodeDefineId"]
            return {**operation(schema), "path": name}

        registry = SimpleNamespace(load_pickers=AsyncMock(),
            pickers={"CodeDefine": {}} if external else {},
            save_path=lambda name, *args: "/fms/" + name + "/Save" + name,
            screen_picker=lambda path: picker(path.split("/")[-2]), operation=op,
            picker=lambda field: ({**picker("CodeDefine"), "display": "CategoryName", "columns": ["CategoryCode", "CategoryName"],
                                   "source": "CodeDefine"} if field["lookup_source"] == "CodeDefine" else
                                  {**picker("AssetType"), "display": "Code" if field["field_name"].endswith("Code") else "Name"}))
        async def read_operation(path, host):
            name = path.split("/")[-2]
            return {**operation(), "method": "GET", "path": name}, name + "Id"
        registry.read_operation = read_operation
        job = Job("p", "demo")
        request = SimpleNamespace(profile=SimpleNamespace(id="p", mode="partial"), row_count=1,
                                  auto_add_parents=True, domain=None, subdomain=None, geography=None, target_policy=policy,
                                  replay_run_id=1 if replay else None)

        async def generate(ctx, fields, pools, *args):
            name = ctx["screen_name"]
            events.append("generate:" + name)
            row = {name + "Code": "AT" if name == "AssetType" else "A", name + "Name": "Machine" if name == "AssetType" else "Lathe"}
            for field in fields:
                if field["field_name"] in pools:
                    row[field["field_name"]] = pools[field["field_name"]][0]
            return [row]

        async def persist(profile, meta, results):
            for result in results:
                if local_failure and result.rows and result.screen == "Asset":
                    return {"saved": False, "error": "local database unavailable"}
                events.append("checkpoint:" + result.screen)
                if result.rows and not result.reused:
                    self.assertTrue(all(p["status"] == "saved" and p.get("erp_id") for p in result.push_results))
                    statuses.append("saved")
                checkpoint_rows[result.screen_id] = [{"id": len(checkpoint_rows) + 1, "data": r} for r in result.rows]
            return {"saved": True, "run_id": 1, "screens": [], "rows_saved": sum(len(r.rows) for r in results)}

        async def call(op, body=None, **kwargs):
            name = op["path"]
            if op.get("method") == "GET":
                events.append("read:" + name)
                if read_failure and name == "Asset":
                    raise RegistryError("read-back unavailable")
                rid = kwargs["query"][name + "Id"]
                record = next(r for r in records[name] if r["Id"] == rid)
                return {"Body": {**record, name + "Id": rid,
                                 **({"AssetTypeName": "Changed"} if changed_parent and name == "AssetType" else {})}}
            events.append("save:" + name)
            if name == "Asset":
                self.assertEqual(body["AssetTypeId"], parent_id)
                if lose_child:
                    raise UnknownSave("lost response")
            if name == "AssetType" and deep:
                self.assertEqual(body["ParameterSetId"], 82)
            if name == "AssetType" and external:
                self.assertEqual(body["CodeDefineId"], external_id)
            records[name].append({**body, "Id": parent_id if name == "AssetType" else 82, "Code": body[name + "Code"], "Name": body[name + "Name"]})
            return {"ok": True} if missing_id else {"Id": records[name][-1]["Id"]}

        with patch("service.target_generation.apm_auth.get_session", return_value=session()), \
             patch("service.target_generation.relationship_planner.table_owners", new=AsyncMock(return_value={"MASSETTYPE": "ASSETTYPE", "MPARAMETERSET": "PARAMETERSET", "MASSET": "ASSET"})), \
             patch("service.target_generation.run_store.replay_dataset", new=AsyncMock(return_value=replay)), \
             patch("service.target_generation.run_store.save_run", new=AsyncMock(side_effect=persist)), \
             patch("service.target_generation.run_store.write_intent", new=AsyncMock(side_effect=lambda *a: statuses.append("pending") if len(a) == 4 else None)), \
             patch("service.target_generation.run_store.connected_rows", new=AsyncMock(side_effect=lambda p, r, sid: checkpoint_rows[sid])), \
             patch("service.target_generation.run_store.connected_push_state", new=AsyncMock(side_effect=lambda p, r, status, *args: statuses.append(status))), \
             patch("service.target_generation.run_store.finish_connected_run", new=AsyncMock()):
            resolver = AsyncMock(side_effect=lambda features: [contexts[f.id.upper()] for f in features])
            runner = ConnectedRunner(job, request, "token", resolver, generate, registry)
            if parent_exists:
                run_store.confirmed_screen_rows.return_value = [{"id": 5, "erp_id": 73,
                    "data": {"AssetTypeId": 73, "AssetTypeCode": "AT", "AssetTypeName": "Machine"},
                    "replay_manifest": {"key": "existing-type", "links": {}}, "version_no": 1}]
            runner.lookup = AsyncMock(side_effect=lambda p, **kw: list(records[p["path"]]))
            runner.call = AsyncMock(side_effect=call)
            await runner.run([contexts["ASSET"]])
        if capture is not None:
            capture.update({"plan": copy.deepcopy(runner.plan),
                            "screens": {s["screen_id"]: copy.deepcopy(s) for s in job.results},
                            "lookups": runner.lookup.await_count})
        self.assertEqual(runner.cache._entries, {})
        return job, events, statuses

    async def test_fresh_three_levels_no_initial_lookup(self):
        captured = {}
        job, events, _ = await self.run_chain(policy="fresh", deep=True, capture=captured)
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(captured["plan"]["order"], ["PARAMETERSET", "ASSETTYPE", "ASSET"])
        self.assertEqual(captured["lookups"], 0)
        self.assertLess(events.index("save:ParameterSet"), events.index("generate:AssetType"))
        self.assertLess(events.index("save:AssetType"), events.index("generate:Asset"))
        self.assertLess(events.index("save:Asset"), events.index("read:Asset"))
        self.assertLess(events.index("read:Asset"), events.index("checkpoint:Asset"))
        asset = captured["screens"]["ASSET"]
        self.assertEqual(asset["rows"][0]["AssetTypeId"], 73)
        self.assertEqual(asset["row_manifest"][0]["links"]["AssetTypeId"]["key"],
                         captured["screens"]["ASSETTYPE"]["row_manifest"][0]["key"])

    async def test_replay_uses_new_erp_ids_without_generation(self):
        captured = {}
        job, _, _ = await self.run_chain(policy="fresh", capture=captured)
        self.assertEqual(job.status, "completed", job.error)
        job, events, _ = await self.run_chain(policy="fresh", parent_id=901, replay=captured)
        self.assertEqual(job.status, "completed", job.error)
        self.assertFalse(any(e.startswith("generate:") for e in events))
        self.assertLess(events.index("save:AssetType"), events.index("save:Asset"))

    async def test_invalid_replay_child_is_rejected_before_parent_save(self):
        captured = {}
        await self.run_chain(policy="fresh", capture=captured)
        captured["screens"]["ASSET"]["rows"][0]["AssetName"] = {"invalid": "value"}
        job, events, _ = await self.run_chain(policy="fresh", replay=captured)
        self.assertEqual(job.status, "failed")
        self.assertIn("Request validation", job.error)
        self.assertFalse(any(e.startswith("save:") for e in events))

    async def test_fresh_required_cycle_fails_before_any_save(self):
        job, events, _ = await self.run_chain(policy="fresh", cycle=True)
        self.assertEqual(job.status, "failed")
        self.assertIn("cycle", job.error)
        self.assertFalse(any(e.startswith("save:") for e in events))

    async def test_fresh_missing_save_id_uses_readback(self):
        captured = {}
        job, _, _ = await self.run_chain(policy="fresh", missing_id=True, capture=captured)
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(captured["lookups"], 2)

    async def test_unowned_required_erp_lookup_uses_real_category_id(self):
        captured = {}
        job, events, _ = await self.run_chain(policy="fresh", external=True, capture=captured)
        self.assertEqual(job.status, "completed", job.error)
        self.assertEqual(captured["plan"]["order"], ["ASSETTYPE", "ASSET"])
        self.assertEqual(captured["lookups"], 1)
        manifest = captured["screens"]["ASSETTYPE"]["row_manifest"][0]
        self.assertEqual(manifest["external"]["CodeDefineId"], {"field": "CategoryCode", "value": "AT"})
        self.assertEqual(captured["screens"]["ASSETTYPE"]["rows"][0]["CodeDefineId"], 17)
        self.assertLess(events.index("save:AssetType"), events.index("save:Asset"))
        replay_job, replay_events, _ = await self.run_chain(policy="fresh", external=True, external_id=901,
                                                             replay=captured)
        self.assertEqual(replay_job.status, "completed", replay_job.error)
        self.assertFalse(any(e.startswith("generate:") for e in replay_events))

    async def test_fresh_lost_response_does_not_retry(self):
        job, events, statuses = await self.run_chain(policy="fresh", lose_child=True)
        self.assertEqual(job.status, "failed")
        self.assertEqual(statuses, ["pending", "saved", "pending"])
        self.assertIn("reconcile", job.error.lower())
        self.assertEqual(events.count("save:Asset"), 1)

    async def test_missing_parent_saved_before_child(self):
        job, events, statuses = await self.run_chain()
        self.assertEqual(job.status, "completed", job.error)
        self.assertLess(events.index("save:AssetType"), events.index("checkpoint:AssetType"))
        self.assertLess(events.index("save:AssetType"), events.index("generate:Asset"))
        self.assertEqual(statuses, ["pending", "saved", "pending", "saved"])
        self.assertEqual(job.results[-1]["rows"][0]["AssetTypeId"], 73)

    async def test_existing_parent_reused_without_generation(self):
        job, events, _ = await self.run_chain(parent_exists=True)
        self.assertEqual(job.status, "completed", job.error)
        self.assertNotIn("generate:AssetType", events)
        self.assertNotIn("save:AssetType", events)

    async def test_partial_save_retains_parent_and_unknown_child(self):
        job, events, statuses = await self.run_chain(lose_child=True)
        self.assertEqual(job.status, "failed")
        self.assertEqual(statuses, ["pending", "saved", "pending"])
        self.assertEqual(events.count("save:Asset"), 1)

    async def test_readback_failure_never_stores_generated_child(self):
        job, events, statuses = await self.run_chain(policy="fresh", read_failure=True)
        self.assertEqual(job.status, "failed")
        self.assertIn("reconcil", job.error.lower())
        self.assertEqual(statuses, ["pending", "saved", "pending"])
        self.assertEqual(job.results[-1]["rows"], [])
        self.assertEqual(events.count("save:Asset"), 1)

    async def test_local_failure_after_erp_success_stops_without_retry(self):
        job, events, statuses = await self.run_chain(policy="fresh", local_failure=True)
        self.assertEqual(job.status, "failed")
        self.assertIn("local", job.error.lower())
        self.assertEqual(events.count("save:Asset"), 1)
        self.assertEqual(statuses, ["pending", "saved", "pending"])

    async def test_changed_local_parent_blocks_child(self):
        job, events, _ = await self.run_chain(parent_exists=True, changed_parent=True)
        self.assertEqual(job.status, "failed")
        self.assertNotIn("save:Asset", events)
        self.assertNotIn("save:AssetType", events)

    async def test_storage_confirmation_columns_are_atomic(self):
        conn = AsyncMock()
        context = RunScope.from_session("p", "r", session()).durable_context()
        await run_store._insert_rows(conn, 1, 2, "Asset", 3, 0, [{"AssetId": 7}],
                                     [{"key": "a"}], [{"erp_id": 7, "status": "saved"}], context)
        query, values = conn.executemany.call_args.args
        self.assertIn("erp_id, push_status, push_context", query)
        self.assertEqual(values[0][7:11], (7, "saved", context, "demo"))

    def runner(self):
        job = SimpleNamespace(id="run", cancel_requested=False)
        request = SimpleNamespace(profile=SimpleNamespace(id="profile"))
        with patch("service.target_generation.apm_auth.get_session", return_value=session()):
            return ConnectedRunner(job, request, "token", AsyncMock(), AsyncMock(), registry=SimpleNamespace())

    async def test_expired_session_stops(self):
        runner = self.runner()
        with patch("service.target_generation.apm_auth.get_session", return_value=None):
            with self.assertRaises(RunStopped):
                runner.session()

    async def test_save_timeout_is_unknown_not_retry(self):
        runner = self.runner()
        client = AsyncMock()
        client.request.side_effect = httpx.ReadTimeout("lost")
        with patch("service.target_generation.apm_auth.get_session", return_value=session()), \
             patch("service.target_generation.httpx.AsyncClient") as factory:
            factory.return_value.__aenter__.return_value = client
            with self.assertRaises(UnknownSave):
                await runner.call(operation(), body={}, save=True)
        self.assertEqual(client.request.await_count, 1)

    async def test_http_200_failure_rejected(self):
        runner = self.runner()
        client = AsyncMock()
        client.request.return_value = httpx.Response(200, json={"ok": False})
        with patch("service.target_generation.apm_auth.get_session", return_value=session()), \
             patch("service.target_generation.httpx.AsyncClient") as factory:
            factory.return_value.__aenter__.return_value = client
            with self.assertRaises(RegistryError):
                await runner.call(operation(), body={}, save=True)

    async def test_required_cycle_is_blocked(self):
        runner = self.runner()
        runner.stack = ["ASSET", "METER"]
        with self.assertRaisesRegex(RegistryError, "Circular dependency"):
            await runner.ensure({"screen_id": "ASSET", "screen_name": "Asset"})

    async def test_lookup_pages_and_caches(self):
        runner = self.runner()
        op = operation()
        op["method"] = "GET"
        op["parameters"] = [{"name": n, "in": "query", "schema": {"type": "integer"}} for n in ("skip", "take")]
        runner.registry.operation = AsyncMock(return_value=op)
        runner.call = AsyncMock(side_effect=[[{"Id": 1, "Name": "A"}, {"Id": 2, "Name": "B"}], []])
        picker = {"path": "/lookup", "query": {"take": "2"}, "id": "Id", "display": "Name"}
        with patch("service.target_generation.apm_auth.get_session", return_value=session()):
            self.assertEqual(len(await runner.lookup(picker)), 2)
            self.assertEqual(len(await runner.lookup(picker)), 2)
        self.assertEqual(runner.call.await_count, 2)

    async def test_repeated_page_blocks(self):
        runner = self.runner()
        op = operation()
        op["method"] = "GET"
        op["parameters"] = [{"name": n, "in": "query", "schema": {"type": "integer"}} for n in ("skip", "take")]
        runner.registry.operation = AsyncMock(return_value=op)
        runner.call = AsyncMock(return_value=[{"Id": 1, "Name": "A"}])
        with patch("service.target_generation.apm_auth.get_session", return_value=session()):
            with self.assertRaisesRegex(RegistryError, "pagination repeated"):
                await runner.lookup({"path": "/lookup", "query": {"take": "1"}, "id": "Id", "display": "Name"})


class ProfileTargetTests(unittest.IsolatedAsyncioTestCase):
    async def test_storage_rejects_unconfirmed_rows(self):
        conn = AsyncMock()
        conn.transaction = lambda: _AsyncContext(None)
        conn.fetchrow.return_value = {"seq_no": 1, "params": {"connected_job_id": "job"}}
        result = ScreenResult(status="ok", screen="Asset", screen_id="ASSET", rows=[{"AssetName": "Unsaved"}])
        with self.assertRaisesRegex(ValueError, "Only ERP-confirmed"):
            await run_store._save(conn, {"erp_first": True, "checkpoint_run_id": 1, "connected_job_id": "job"}, [result])
        conn.executemany.assert_not_awaited()

    async def test_second_confirmed_row_reuses_same_screen_version_and_link(self):
        conn = AsyncMock()
        conn.transaction = lambda: _AsyncContext(None)
        conn.fetchrow.side_effect = [
            {"seq_no": 1, "params": {"connected_job_id": "job"}},
            {"id": 8, "version_no": 1}, {"id": 9, "action": "new_version"}]
        conn.fetchval.side_effect = [1, 2]  # next row index and total rows
        result = ScreenResult(status="ok", screen="Asset", screen_id="ASSET", rows=[{"AssetId": 7}],
                              row_manifest=[{"key": "r2", "links": {}}],
                              push_results=[{"status": "saved", "erp_id": 7}])
        context = RunScope.from_session("p", "r", session()).durable_context()
        saved = await run_store._save(conn, {"erp_first": True, "checkpoint_run_id": 1,
                                            "connected_job_id": "job", "target_context": context}, [result])
        self.assertEqual(saved["rows_saved"], 1)
        inserted = conn.executemany.call_args.args[1][0]
        self.assertEqual(inserted[0], 9)
        self.assertEqual(inserted[3], 1)
        self.assertEqual(inserted[5], 8)
        queries = [call.args[0] for call in conn.execute.await_args_list]
        self.assertTrue(any("rows_added=rows_added" in q for q in queries))
        self.assertTrue(any("params=params - 'pending_write'" in q for q in queries))

    async def test_any_profile_can_use_any_target_database(self):
        context = {"api_host": "https://ERP.invalid/", "database": "HealthCare"}
        target = {"api_host": "https://erp.invalid", "database": "healthcare"}
        conn = AsyncMock()
        conn.fetchval.return_value = 1
        pool = SimpleNamespace(acquire=lambda: _AsyncContext(conn))
        with patch("service.profiles_service.get_pool", return_value=pool):
            # same database for two different profiles
            self.assertEqual(await profiles_service.bind_apm_target("health", context), target)
            self.assertEqual(await profiles_service.bind_apm_target("auto", context), target)
            # the same profile switching to another database, and to another server
            self.assertEqual((await profiles_service.bind_apm_target("health", {**context, "database": "auto"}))["database"], "auto")
            self.assertEqual((await profiles_service.bind_apm_target("health", {**context, "api_host": "https://other.invalid"}))["api_host"],
                             "https://other.invalid")
            # nothing is written: the profile is never bound to a target
            conn.execute.assert_not_called()
            # still required: a named database, and a saved profile
            with self.assertRaisesRegex(ValueError, "named APM database"):
                await profiles_service.bind_apm_target("health", {"api_host": "https://erp.invalid", "database": ""})
            conn.fetchval.return_value = None
            with self.assertRaisesRegex(ValueError, "Save the profile"):
                await profiles_service.bind_apm_target("missing", context)

    async def test_uncertain_write_blocks_new_generation(self):
        conn = AsyncMock()
        conn.fetchval.return_value = 12
        pool = SimpleNamespace(acquire=lambda: _AsyncContext(conn))
        with patch("service.run_store._profile_pool", new=AsyncMock(return_value=pool)):
            with self.assertRaisesRegex(ValueError, "Run 12"):
                await run_store.assert_no_uncertain_write("p")
            conn.fetchval.return_value = None
            await run_store.assert_no_uncertain_write("p")

    async def test_reuse_query_scopes_profile_target_and_identity(self):
        conn = AsyncMock()
        conn.fetch.return_value = []
        pool = SimpleNamespace(acquire=lambda: _AsyncContext(conn))
        context = RunScope.from_session("p", "r", session()).durable_context()
        with patch("service.run_store._profile_pool", new=AsyncMock(return_value=pool)):
            self.assertEqual(await run_store.confirmed_screen_rows("p", "asset", context), [])
        query, *args = conn.fetch.call_args.args
        self.assertIn("r.push_status='saved'", query)
        self.assertIn("r.erp_id IS NOT NULL", query)
        self.assertEqual(args, ["ASSET", "p", context["api_host"], "demo", context["identity"]])


class TargetSQLTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.s = session()
        self.s.api_host = "https://api-qcws.goodbookserp.in"
        self.env = {"ERP_SQL_ENABLED": "true", "ERP_SQL_APM_SERVER": "qcws", "ERP_SQL_HOST": "sqlhost",
                    "ERP_SQL_USER": "reader", "ERP_SQL_PASSWORD": "test;secret}value"}
        self.cursor = Mock()
        self.connection = Mock()
        self.connection.cursor.return_value = self.cursor
        self.driver = SimpleNamespace(connect=Mock(return_value=self.connection), Error=type("DriverError", (Exception,), {}))

    async def test_sql_uses_session_database_and_parameterized_verified_key(self):
        db = Mock()
        db.fetchone.return_value = ("demo",)
        pk = Mock()
        pk.fetchall.return_value = [("DOMAINID",)]
        record = Mock()
        record.fetchall.return_value = [("Actual domain",)]
        self.cursor.execute.side_effect = [db, pk, record]
        with patch.dict(os.environ, self.env), patch.dict(sys.modules, {"pyodbc": self.driver}):
            row = await read_target_sql_record(self.s, "MSKILLDOMAIN", {"DomainName": "DOMAINNAME"}, 7)
        self.assertEqual(row, {"DomainName": "Actual domain"})
        cs = self.driver.connect.call_args.args[0]
        self.assertIn("DATABASE={demo}", cs)
        self.assertIn("PWD={test;secret}}value}", cs)
        self.assertIn("ApplicationIntent={ReadOnly}", cs)
        query, value = self.cursor.execute.call_args.args
        self.assertTrue(query.startswith("SELECT TOP (2)"))
        self.assertIn("[DOMAINID]=?", query)
        self.assertEqual(value, 7)
        self.connection.close.assert_called_once()

    async def test_sql_rejects_cross_database_and_identifier_injection(self):
        with patch.dict(os.environ, self.env), patch.dict(sys.modules, {"pyodbc": self.driver}):
            for table in ("other.dbo.Master", "Master; DROP TABLE x"):
                with self.assertRaises(ValueError):
                    await read_target_sql_record(self.s, table, {"Name": "NAME"}, 7)
        self.driver.connect.assert_not_called()

    async def test_sql_actual_database_mismatch_stops_before_table_read(self):
        self.cursor.execute.return_value.fetchone.return_value = ("wrong",)
        with patch.dict(os.environ, self.env), patch.dict(sys.modules, {"pyodbc": self.driver}):
            with self.assertRaisesRegex(ValueError, "different database"):
                await read_target_sql_record(self.s, "Master", {"Name": "NAME"}, 7)
        self.assertEqual(self.cursor.execute.call_count, 1)
        self.connection.close.assert_called_once()

    async def test_sql_driver_error_never_exposes_credentials(self):
        self.driver.connect.side_effect = self.driver.Error("password=test-secret;server=private")
        with patch.dict(os.environ, self.env), patch.dict(sys.modules, {"pyodbc": self.driver}):
            with self.assertRaisesRegex(ValueError, "Target SQL read failed") as caught:
                await read_target_sql_record(self.s, None, None, None, verify_only=True)
        self.assertNotIn("test-secret", str(caught.exception))
        self.assertNotIn("private", str(caught.exception))


if __name__ == "__main__":
    unittest.main()