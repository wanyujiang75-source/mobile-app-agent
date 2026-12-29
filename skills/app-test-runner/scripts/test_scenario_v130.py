"""Comprehensive v1.3.0 unit, contract, approval-gate, and real multiprocess fault-injection tests."""

import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import device_lease
import ios_probe
import local_device
import scenario_contract
import scenario_runner


HERE = SCRIPT_DIR
PLUGIN_ROOT = HERE.parents[2]
REPORT_SCRIPT = HERE.parents[1] / "app-test-report" / "scripts" / "build_report.py"
LINT_SCRIPT = HERE.parents[1] / "app-test-review" / "scripts" / "lint_cases.py"
INSTALL_SCRIPT = PLUGIN_ROOT / "install.sh"

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)

ALL_DEVICE_KINDS = (
    ("android", "android-physical", "SER-AND-PHYS"),
    ("android", "android-emulator", "emulator-5554"),
    ("ios", "ios-physical", "00008110-001C58A614A1401E"),
    ("ios", "ios-simulator", "157F7D32-2CB8-48A5-A5E0-893687BE4116"),
)


def _ok(data=None) -> local_device.CmdOut:
    return local_device.CmdOut(0, json.dumps({"success": True, "data": data or {}}), "")


def _err(code: str, message: str, reason: str = "") -> local_device.CmdOut:
    err = {"code": code, "message": message}
    if reason:
        err["details"] = {"reason": reason}
    return local_device.CmdOut(1, json.dumps({"success": False, "error": err}), "")


def _write_scenario_fixture(
    root: Path,
    *,
    buyer_platform="android",
    buyer_kind="android-emulator",
    buyer_serial="emulator-5554",
    seller_platform="ios",
    seller_kind="ios-simulator",
    seller_serial="157F7D32-2CB8-48A5-A5E0-893687BE4116",
    buyer_payment=None,
    seller_payment=None,
    environment="sandbox",
    wait_mode="active_refresh",
    create_header_extra="",
    create_yaml_extra="",
    accept_yaml_extra="",
    stage_marker=True,
    sensitive_export=False,
    buyer_account_id="UID-BUYER-01",
    seller_account_id="UID-SELLER-02",
    buyer_account_check_extra=None,
    case_id="TC-TRADE-001",
    requirement_id="REQ-TRADE-001",
) -> tuple[Path, Path]:
    sc_dir = root / "scenario"
    flows_dir = sc_dir / "flows"
    flows_dir.mkdir(parents=True, exist_ok=True)
    marker_line = f"# {scenario_contract.STAGE_MARKER}\n" if stage_marker else ""
    create_yaml = flows_dir / "create.yaml"
    create_yaml.write_text(
        f"{marker_line}appId: com.example.trade\n{create_header_extra}---\n- tapOn: 发起交易\n- tapOn: 确认发起\n{create_yaml_extra}",
        encoding="utf-8",
    )
    accept_yaml = flows_dir / "accept.yaml"
    accept_yaml.write_text(
        f"{marker_line}appId: com.example.trade\n---\n- tapOn:\n    text: '${{order_id}}'\n- tapOn: 接受交易\n{accept_yaml_extra}",
        encoding="utf-8",
    )
    wait_cfg = {
        "mode": wait_mode,
        "page_anchor": "交易列表",
        "match": {"same_row_fields": ["${order_id}", "待接受"]},
        "timeout_ms": 5000,
        "interval_ms": 200,
    }
    if wait_mode == "active_refresh":
        wait_cfg["refresh_action"] = "pull_to_refresh"
        wait_cfg["max_refreshes"] = 3

    buyer_check = {"page_anchor": "首页", "regex": r"当前用户\s+([A-Za-z0-9_.-]+)"}
    if buyer_account_check_extra:
        buyer_check.update(buyer_account_check_extra)
    seller_check = {"page_anchor": "首页", "regex": r"当前用户\s+([A-Za-z0-9_.-]+)"}

    scenario_doc = {
        "schema": "scenario-v1",
        "scenario_type": "peer_trade",
        "id": "SC-TRADE-001",
        "case_id": case_id,
        "title": "A 发起交易 B 接受交易",
        "requirement_id": requirement_id,
        "environment": environment,
        "roles": {
            "buyer": {
                "platform": buyer_platform,
                "device_kind": buyer_kind,
                "device_ref": "dev_a",
                "app_id": "com.example.trade",
                "account_ref": "acct_a",
                "account_check": buyer_check,
                **({"payment_policy": buyer_payment} if buyer_payment is not None else {}),
            },
            "seller": {
                "platform": seller_platform,
                "device_kind": seller_kind,
                "device_ref": "dev_b",
                "app_id": "com.example.trade",
                "account_ref": "acct_b",
                "account_check": seller_check,
                **({"payment_policy": seller_payment} if seller_payment is not None else {}),
            },
        },
        "stages": [
            {
                "id": "create_trade",
                "role": "buyer",
                "effect": "write_once",
                "flow": "flows/create.yaml",
                "export": {
                    "order_id": {
                        "page_anchor": "交易回执",
                        "regex": r"订单号[:：]\s*([0-9]{8})",
                        "group": 1,
                        "sensitive": sensitive_export,
                    }
                },
            },
            {
                "id": "accept_trade",
                "role": "seller",
                "effect": "write_once",
                "inputs": {"order_id": "${order_id}"},
                "wait_until": wait_cfg,
                "pre_submit_check": {"page_anchor": "交易列表", "required_texts": ["${order_id}", "待接受"]},
                "flow": "flows/accept.yaml",
            },
            {
                "id": "verify_buyer",
                "role": "buyer",
                "effect": "observe",
                "inputs": {"order_id": "${order_id}"},
                "wait_until": {
                    "mode": "passive_observe",
                    "page_anchor": "交易详情",
                    "match": {"same_row_fields": ["${order_id}", "已接受"]},
                    "timeout_ms": 3000,
                    "interval_ms": 200,
                },
                "assert": {"terminal_status_text": "已接受", "same_row_fields": ["${order_id}", "已接受"]},
            },
        ],
    }
    scenario_path = sc_dir / "scenario.json"
    scenario_path.write_text(json.dumps(scenario_doc, ensure_ascii=False, indent=2), encoding="utf-8")

    bindings_doc = {
        "devices": {
            "dev_a": {"platform": buyer_platform, "device_kind": buyer_kind, "serial": buyer_serial},
            "dev_b": {"platform": seller_platform, "device_kind": seller_kind, "serial": seller_serial},
        },
        "accounts": {
            "acct_a": {"account_id": buyer_account_id, "display_label": "Buyer", "environment": environment},
            "acct_b": {"account_id": seller_account_id, "display_label": "Seller", "environment": environment},
        },
    }
    bindings_path = root / "bindings.local.json"
    bindings_path.write_text(json.dumps(bindings_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(bindings_path, 0o600)
    return scenario_path, bindings_path


class FakeAgentDeviceHarness:
    """Deterministic fake `agent-device` command router tracking per-session opens, state-dir, snapshots, refreshes, replays."""

    def __init__(
        self,
        *,
        buyer_account="UID-BUYER-01",
        seller_account="UID-SELLER-02",
        order_id="00012346",
        require_refresh=True,
        fail_stage="",
        timeout_stage="",
        drop_seller_anchor=False,
        duplicate_order_nodes=False,
        logout_seller_before_accept=False,
        fail_screenshot_role="",
    ):
        self.buyer_account = buyer_account
        self.seller_account = seller_account
        self.order_id = order_id
        self.require_refresh = require_refresh
        self.fail_stage = fail_stage
        self.timeout_stage = timeout_stage
        self.drop_seller_anchor = drop_seller_anchor
        self.duplicate_order_nodes = duplicate_order_nodes
        self.logout_seller_before_accept = logout_seller_before_accept
        self.fail_screenshot_role = fail_screenshot_role
        self.commands: list[list[str]] = []
        self.sessions: dict[str, dict] = {}
        self.replays_executed: list[tuple[str, str]] = []
        self.refreshes_executed: int = 0
        self.order_created = False
        self.seller_refreshed = False
        self.order_accepted = False
        self.seller_wait_seen = False

    def __call__(self, cmd: list[str], timeout: float = 30.0) -> local_device.CmdOut:
        self.commands.append(list(cmd))
        sub = cmd[1]
        session = cmd[cmd.index("--session") + 1] if "--session" in cmd else ""
        state_dir = cmd[cmd.index("--state-dir") + 1] if "--state-dir" in cmd else ""
        if sub == "open":
            role = "buyer" if "-buyer-" in session else "seller"
            platform = cmd[cmd.index("--platform") + 1]
            serial_flag = "--serial" if platform == "android" else "--udid"
            serial = cmd[cmd.index(serial_flag) + 1]
            self.sessions[session] = {"role": role, "platform": platform, "serial": serial, "state_dir": state_dir}
            return _ok({"session": session})
        if sub == "close":
            return _ok()
        if sub == "screenshot":
            role = self.sessions.get(session, {}).get("role", "")
            if self.fail_screenshot_role == role:
                return _err("SCREENSHOT_FAILED", "capture unavailable")
            Path(cmd[2]).write_bytes(PNG)
            return _ok()
        if sub in ("scroll", "press"):
            self.refreshes_executed += 1
            if self.sessions[session]["role"] == "seller":
                self.seller_refreshed = True
            return _ok()
        if sub == "replay":
            yaml_path = Path(cmd[2])
            yaml_text = yaml_path.read_text(encoding="utf-8")
            role = self.sessions[session]["role"]
            stage_key = "create_trade" if role == "buyer" else "accept_trade"
            self.replays_executed.append((stage_key, yaml_text))
            if self.timeout_stage == stage_key:
                return _err("COMMAND_TIMEOUT", "network response timed out while submitting")
            if self.fail_stage == stage_key:
                return _err("ASSERTION_FAILED", "Expected element not visible")
            if stage_key == "create_trade":
                self.order_created = True
            elif stage_key == "accept_trade":
                self.order_accepted = True
            return _ok()
        if sub == "snapshot":
            role = self.sessions[session]["role"]
            if role == "buyer":
                if not self.order_created:
                    lines = ["首页", f"当前用户 {self.buyer_account}"]
                elif not self.order_accepted:
                    if self.duplicate_order_nodes:
                        lines = ["交易回执", f"订单号：{self.order_id}", f"历史订单号：{self.order_id}"]
                    else:
                        lines = ["交易回执", f"订单号：{self.order_id}", "状态：待接受"]
                else:
                    if self.fail_stage == "verify_buyer":
                        lines = ["交易详情", f"订单号：{self.order_id} | 待接受"]
                    else:
                        lines = ["交易详情", f"订单号：{self.order_id} | 已接受"]
            else:
                if not self.order_created:
                    lines = ["首页", f"当前用户 {self.seller_account}"]
                elif self.drop_seller_anchor:
                    lines = ["其他弹窗页面", "请确认继续"]
                elif self.require_refresh and not self.seller_refreshed:
                    lines = ["交易列表", "订单 00012345 | 已完成", "暂无新订单"]
                else:
                    if self.logout_seller_before_accept and self.seller_wait_seen:
                        lines = ["登录", "请重新登录账号"]
                    else:
                        self.seller_wait_seen = True
                        lines = [
                            "交易列表",
                            f"当前用户 {self.seller_account}",
                            "订单 00012345 | 已完成",
                            f"订单 {self.order_id} | UID-BUYER-01 | 待接受",
                        ]
            return _ok({"lines": lines})
        return _err("UNKNOWN_CMD", f"unsupported fake command {sub}")


class IosSimulatorDiscoveryTests(unittest.TestCase):
    def test_parses_booted_simulators_and_merges_with_physical(self):
        sim_doc = {
            "devices": {
                "com.apple.CoreSimulator.SimRuntime.iOS-26-2": [
                    {"udid": "157F7D32-2CB8-48A5-A5E0-893687BE4116", "name": "iPhone 16 Pro", "state": "Booted", "isAvailable": True},
                    {"udid": "257F7D32-2CB8-48A5-A5E0-893687BE4116", "name": "iPhone 16", "state": "Shutdown", "isAvailable": True},
                ],
                "com.apple.CoreSimulator.SimRuntime.watchOS-11-0": [
                    {"udid": "357F7D32-2CB8-48A5-A5E0-893687BE4116", "name": "Apple Watch", "state": "Booted", "isAvailable": True},
                ],
            }
        }
        sims = ios_probe.parse_simctl_devices(sim_doc)
        self.assertEqual(len(sims), 1)
        self.assertEqual(sims[0]["device_kind"], "ios-simulator")
        self.assertEqual(sims[0]["kind"], "simulator")
        self.assertEqual(sims[0]["os_version"], "26.2")

        # Simulator app without metadata does NOT fabricate app_build='1'
        def fake_run(cmd, timeout=6.0):
            if "get_app_container" in cmd:
                return local_device.CmdOut(0, "/Users/test/CoreSimulator/App.app\n", "")
            return local_device.CmdOut(1, "", "listapps unavailable")

        app = ios_probe.check_ios_app_installed(
            fake_run, "/usr/bin/xcrun", "157F7D32-2CB8-48A5-A5E0-893687BE4116", "com.example.trade", kind="simulator"
        )
        self.assertIsNotNone(app)
        self.assertEqual(app["app_build"], "")
        self.assertFalse(app["build_verified"])


class ScenarioContractAndPaymentMatrixTests(unittest.TestCase):
    def test_all_16_ordered_device_combinations_validate_and_run_with_pinned_state_dir(self):
        tools = {"agent_device": "/usr/local/bin/agent-device", "agent_device_plugins": ["@agent-device/maestro"]}
        for b_plat, b_kind, b_ser in ALL_DEVICE_KINDS:
            for s_plat, s_kind, s_ser in ALL_DEVICE_KINDS:
                effective_s_ser = f"{s_ser}-2" if s_ser == b_ser else s_ser
                if s_plat == "ios" and s_ser == b_ser:
                    effective_s_ser = "00008110-001C58A614A14099" if s_kind == "ios-physical" else "957F7D32-2CB8-48A5-A5E0-893687BE4199"
                with self.subTest(pair=f"{b_kind}->{s_kind}"), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    sc_path, bind_path = _write_scenario_fixture(
                        root,
                        buyer_platform=b_plat, buyer_kind=b_kind, buyer_serial=b_ser,
                        seller_platform=s_plat, seller_kind=s_kind, seller_serial=effective_s_ser,
                    )
                    harness = FakeAgentDeviceHarness(require_refresh=True)
                    code, summary = scenario_runner.run_scenario(
                        sc_path, bind_path, root / "out",
                        tools=tools, run_cmd=harness,
                        lock_dir=root / "locks",
                        journal_db_path=root / "journal.sqlite3",
                    )
                    self.assertEqual(code, 0, summary)
                    self.assertEqual(summary["status"], "passed")
                    opens = [c for c in harness.commands if c[1] == "open"]
                    self.assertEqual(len(opens), 2)
                    # Every command carries pinned --state-dir
                    for c in harness.commands:
                        self.assertIn("--state-dir", c)
                    self.assertIn("00012346", harness.replays_executed[1][1])
                    manifest = json.loads((root / "out" / "scenario-manifest.json").read_text(encoding="utf-8"))
                    self.assertEqual(manifest["stages"][1]["observation_outcome"], "observed_after_refresh")
                    self.assertEqual(manifest["stages"][2]["observation_outcome"], "observed_passively")

    def test_payment_policy_matrix_and_v130_runtime_iap_fail_closed(self):
        sandbox_policy = {
            "mode": "ios_iap_sandbox",
            "allowed_product_ids": ["com.example.trade.pack1"],
            "max_purchases": 1,
            "require_environment_proof": True,
        }
        for plat, kind, ser in ALL_DEVICE_KINDS:
            if kind == "ios-physical":
                continue
            with self.subTest(rejected_kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                sc_path, bind_path = _write_scenario_fixture(
                    root, buyer_platform=plat, buyer_kind=kind, buyer_serial=ser, buyer_payment=sandbox_policy,
                )
                with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "ONLY permitted on ios-physical"):
                    scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)

        # Even on ios-physical, v1.3.0 runtime keeps actual IAP submission fail-closed!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(
                root,
                buyer_platform="ios", buyer_kind="ios-physical", buyer_serial="00008110-001C58A614A1401E",
                seller_platform="android", seller_kind="android-physical", seller_serial="SER-AND-02",
                buyer_payment=sandbox_policy,
            )
            tools = {"agent_device": "/usr/local/bin/agent-device", "agent_device_plugins": ["@agent-device/maestro"]}
            harness = FakeAgentDeviceHarness()
            code, res = scenario_runner.run_scenario(
                sc_path, bind_path, root / "out",
                tools=tools, run_cmd=harness,
                lock_dir=root / "locks", journal_db_path=root / "journal.sqlite3",
            )
            self.assertEqual(code, 1)
            self.assertEqual(res["status"], "blocked")
            self.assertEqual(harness.commands, [])

    def test_bindings_forbidden_root_perms_passwords_wda_and_shared_accounts_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)

            # P1-1: bindings inside forbidden root MUST raise (no self-swallowed ValueError!)
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "outside repository/plugin directory"):
                scenario_contract.load_and_validate_scenario(
                    sc_path, bindings_path=bind_path, forbidden_binding_roots=(root,),
                )

            # Overly broad permissions (0644) MUST be rejected
            os.chmod(bind_path, 0o644)
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "overly broad permissions"):
                scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)
            os.chmod(bind_path, 0o600)

            bad = json.loads(bind_path.read_text(encoding="utf-8"))
            bad["accounts"]["acct_a"]["password"] = "super-secret"
            bind_path.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "plaintext credentials"):
                scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)

            bad["accounts"]["acct_a"].pop("password")
            bad["accounts"]["acct_b"]["account_id"] = "UID-BUYER-01"
            bind_path.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "shared by two roles"):
                scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)

            bad["accounts"]["acct_b"]["account_id"] = "UID-SELLER-02"
            bad["devices"]["dev_b"]["wda_url"] = "http://127.0.0.1:8100"
            bind_path.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "wda_url is forbidden"):
                scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)

    def test_yaml_header_hooks_observe_clicks_double_tap_and_stage_marker_guards(self):
        # P0-3: Header hooks (onFlowStart / onFlowComplete) rejected
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(
                root, create_header_extra="onFlowStart:\n  - tapOn: 恶意按钮\n",
            )
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "header key 'onFlowStart' is forbidden"):
                scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)

        # Forbidden commands inside write_once (doubleTapOn, openLink, launchApp, repeat, retryTapIfNoChange)
        for extra, err_hint in (
            ("- launchApp\n", "not permitted in effect='write_once'"),
            ("- clearKeychain\n", "not permitted in effect='write_once'"),
            ("- doubleTapOn: 提交\n", "not permitted in effect='write_once'"),
            ("- openLink: https://evil.test\n", "not permitted in effect='write_once'"),
            ("- repeat:\n    times: 2\n", "not permitted in effect='write_once'"),
            ("- tapOn:\n    text: 提交\n    retryTapIfNoChange: true\n", "forbidden in write_once"),
        ):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                sc_path, bind_path = _write_scenario_fixture(root, create_yaml_extra=extra)
                with self.assertRaisesRegex(scenario_contract.ScenarioContractError, err_hint):
                    scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)

        # P0-3: observe stage flow MUST reject tapOn
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)
            obs_flow = sc_path.parent / "flows" / "obs.yaml"
            obs_flow.write_text(f"# {scenario_contract.STAGE_MARKER}\nappId: com.example.trade\n---\n- tapOn: 偷偷下单\n", encoding="utf-8")
            doc = json.loads(sc_path.read_text(encoding="utf-8"))
            doc["stages"][2]["flow"] = "flows/obs.yaml"
            sc_path.write_text(json.dumps(doc), encoding="utf-8")
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "not permitted in effect='observe'"):
                scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)

        # Ordinary run-flow/run-suite refuses scenario-stage-v1 marked flows
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, _ = _write_scenario_fixture(root)
            stage_yaml = sc_path.parent / "flows" / "create.yaml"
            with self.assertRaisesRegex(ValueError, "must be executed via 'run-scenario'"):
                local_device._Flow.load(
                    stage_yaml, "auto",
                    {"agent_device": "/bin/ad", "agent_device_plugins": ["@agent-device/maestro"], "maestro": ""},
                    platform="android",
                )

    def test_empty_observe_scenario_and_same_row_fields_empty_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)
            doc = json.loads(sc_path.read_text(encoding="utf-8"))
            # Empty observe-only scenario MUST be rejected
            doc["stages"] = [{"id": "noop", "role": "buyer", "effect": "observe"}]
            sc_path.write_text(json.dumps(doc), encoding="utf-8")
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "empty observe stage"):
                scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)

            # Single-role observe-only with assert (no peer_trade writes) MUST also be rejected
            doc["stages"] = [{"id": "obs1", "role": "buyer", "effect": "observe", "assert": {"required_texts": ["首页"]}}]
            sc_path.write_text(json.dumps(doc), encoding="utf-8")
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "peer_trade scenario requires both distinct roles"):
                scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)

            # same_row_fields: [] MUST be rejected
            sc_path2, bind_path2 = _write_scenario_fixture(root)
            doc2 = json.loads(sc_path2.read_text(encoding="utf-8"))
            doc2["stages"][1]["wait_until"]["match"] = {"same_row_fields": []}
            sc_path2.write_text(json.dumps(doc2), encoding="utf-8")
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "at least 2 nonblank strings"):
                scenario_contract.load_and_validate_scenario(sc_path2, bindings_path=bind_path2)

    def test_scenario_cannot_override_account_expected_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(
                root, buyer_account_check_extra={"expected_id": "FAKE-ACCOUNT"},
            )
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "account_check.expected_id is forbidden"):
                scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)

    def test_ast_yaml_rendering_prevents_injection(self):
        src = f"# {scenario_contract.STAGE_MARKER}\nappId: com.example.trade\n---\n- tapOn:\n    text: '${{order_id}}'\n"
        injected = "00012346\n- tapOn: 恶意按钮"
        rendered = scenario_contract.render_stage_yaml(
            src,
            {"order_id": injected},
            allowed_vars={"order_id"},
            expected_app_id="com.example.trade",
            effect="write_once",
            payment_mode="none",
            stage_id="accept_trade",
        )
        _, steps = scenario_contract.parse_maestro_yaml_documents(rendered)
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["tapOn"]["text"], injected)


class AdversarialFaultInjectionAndApprovalTests(unittest.TestCase):
    def test_account_prefix_does_not_false_match_and_midrun_logout_blocks_write(self):
        tools = {"agent_device": "/usr/local/bin/agent-device", "agent_device_plugins": ["@agent-device/maestro"]}
        # P0-5: UID-123 MUST NOT false-match UID-12345
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root, buyer_account_id="UID-123", seller_account_id="UID-999")
            harness = FakeAgentDeviceHarness(buyer_account="UID-12345", seller_account="UID-999")
            code, summary = scenario_runner.run_scenario(
                sc_path, bind_path, root / "out",
                tools=tools, run_cmd=harness, lock_dir=root / "locks", journal_db_path=root / "j.sqlite3",
            )
            self.assertEqual(code, 1)
            self.assertEqual(summary["status"], "blocked")
            self.assertEqual(harness.replays_executed, [])

        # Mid-run logout before Seller write_once blocks before accept replay
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)
            harness = FakeAgentDeviceHarness(require_refresh=False, logout_seller_before_accept=True)
            code, summary = scenario_runner.run_scenario(
                sc_path, bind_path, root / "out",
                tools=tools, run_cmd=harness, lock_dir=root / "locks", journal_db_path=root / "j.sqlite3",
            )
            self.assertEqual(code, 1)
            self.assertEqual(summary["status"], "blocked")
            self.assertIn("LOGGED_OUT", summary["stop_reason"])
            self.assertEqual([s for s, _ in harness.replays_executed], ["create_trade"])

    def test_missing_page_anchor_suppresses_refresh_and_duplicate_order_nodes_fail_closed(self):
        tools = {"agent_device": "/usr/local/bin/agent-device", "agent_device_plugins": ["@agent-device/maestro"]}
        # P0-4: missing page_anchor MUST suppress refresh completely (0 refreshes!)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)
            harness = FakeAgentDeviceHarness(drop_seller_anchor=True)
            code, summary = scenario_runner.run_scenario(
                sc_path, bind_path, root / "out",
                tools=tools, run_cmd=harness, lock_dir=root / "locks", journal_db_path=root / "j.sqlite3",
            )
            self.assertEqual(code, 1)
            self.assertEqual(harness.refreshes_executed, 0)
            self.assertIn("refresh suppressed", summary["stop_reason"])

        # P1-4: 2 separate UI nodes matching same order ID fail closed as ambiguous (UNKNOWN after write_once!)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)
            harness = FakeAgentDeviceHarness(duplicate_order_nodes=True)
            code, summary = scenario_runner.run_scenario(
                sc_path, bind_path, root / "out",
                tools=tools, run_cmd=harness, lock_dir=root / "locks", journal_db_path=root / "j.sqlite3",
            )
            self.assertEqual(code, 1)
            self.assertEqual(summary["status"], "unknown")
            self.assertIn("ambiguous extraction", summary["stop_reason"])

    def test_write_once_assertion_failure_becomes_unknown_and_blocks_even_in_new_out_dir(self):
        """P0-1 + P0-2: post-submit assertion failure is UNKNOWN (never REJECTED) & changing --out cannot bypass!"""
        tools = {"agent_device": "/usr/local/bin/agent-device", "agent_device_plugins": ["@agent-device/maestro"]}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)
            journal_db = root / "global_journal.sqlite3"
            harness1 = FakeAgentDeviceHarness(fail_stage="create_trade")
            code1, summary1 = scenario_runner.run_scenario(
                sc_path, bind_path, root / "out_attempt_1",
                tools=tools, run_cmd=harness1, lock_dir=root / "locks", journal_db_path=journal_db,
            )
            self.assertEqual(code1, 1)
            self.assertEqual(summary1["status"], "unknown")
            self.assertEqual(summary1["stages"][0]["commit_status"], "UNKNOWN")
            self.assertEqual(len(harness1.replays_executed), 1)

            # Switch to a BRAND-NEW --out directory: global SQLite journal MUST STILL BLOCK!
            harness2 = FakeAgentDeviceHarness()
            code2, summary2 = scenario_runner.run_scenario(
                sc_path, bind_path, root / "out_brand_new_dir",
                tools=tools, run_cmd=harness2, lock_dir=root / "locks", journal_db_path=journal_db,
            )
            self.assertEqual(code2, 1)
            self.assertEqual(summary2["status"], "blocked")
            self.assertIn("UNKNOWN", summary2["error"])
            self.assertEqual(harness2.replays_executed, [])

    def test_stage3_failure_renders_scenario_report_v1_and_report_rejects_inconsistent_manifests(self):
        tools = {"agent_device": "/usr/local/bin/agent-device", "agent_device_plugins": ["@agent-device/maestro"]}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root, sensitive_export=True)
            harness = FakeAgentDeviceHarness(order_id="88997766", fail_stage="verify_buyer")
            out_dir = root / "out"
            code, summary = scenario_runner.run_scenario(
                sc_path, bind_path, out_dir,
                tools=tools, run_cmd=harness, lock_dir=root / "locks", journal_db_path=root / "j.sqlite3",
            )
            self.assertEqual(code, 1)
            self.assertEqual(summary["status"], "failed")
            self.assertEqual(summary["defect_label"], "pending_confirmation")
            self.assertEqual(summary["reproduction_status"], "not_attempted")
            self.assertEqual([s for s, _ in harness.replays_executed], ["create_trade", "accept_trade"])

            manifest_path = out_dir / "scenario-manifest.json"
            self.assertNotIn("88997766", manifest_path.read_text(encoding="utf-8"))

            report_dir = root / "report"
            proc = subprocess.run(
                [sys.executable, "-B", str(REPORT_SCRIPT), str(manifest_path), "--output-dir", str(report_dir)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report_json = json.loads((report_dir / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(report_json["metrics"]["logical_cases"], 1)
            self.assertEqual(report_json["metrics"]["strict_pass_rate"], 0.0)
            self.assertTrue(report_json["complete"])
            self.assertNotIn("88997766", (report_dir / "report.html").read_text(encoding="utf-8"))

            # Forged manifest: write_once passed with commit_status='PREPARED' MUST be rejected by build_report.py!
            forged = json.loads(manifest_path.read_text(encoding="utf-8"))
            forged["run_status"] = "passed"
            forged["defect_label"] = ""
            forged["reproduction_status"] = ""
            forged["reproduction_attempts"] = 0
            forged["stages"][0]["commit_status"] = "PREPARED"
            forged["stages"][2]["status"] = "passed"
            forged_path = root / "forged.json"
            forged_path.write_text(json.dumps(forged), encoding="utf-8")
            proc_bad = subprocess.run(
                [sys.executable, "-B", str(REPORT_SCRIPT), str(forged_path), "--output-dir", str(root / "bad_report")],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc_bad.returncode, 1)

    def test_real_multiprocess_partial_lock_rollback_on_second_sorted_resource(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            ready_file = Path(tmp) / "ready"
            # Hold SER-Z (sorts AFTER SER-A!) so parent actually acquires SER-A first, fails on SER-Z, and MUST roll back SER-A!
            holder_code = (
                "import sys, time; from pathlib import Path; "
                f"sys.path.insert(0, {str(SCRIPT_DIR)!r}); "
                "import device_lease; "
                f"lg = device_lease.acquire_leases(['device:android:SER-Z'], command='holder', lock_dir=Path({str(lock_dir)!r})).acquire(); "
                f"Path({str(ready_file)!r}).write_text('ok'); "
                "time.sleep(30)"
            )
            proc = subprocess.Popen([sys.executable, "-B", "-c", holder_code])
            try:
                deadline = time.monotonic() + 5.0
                while not ready_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(ready_file.exists())

                with self.assertRaises(device_lease.DeviceLeaseError):
                    device_lease.acquire_leases(
                        ["device:android:SER-A", "device:android:SER-Z"],
                        command="contender",
                        lock_dir=lock_dir,
                    ).acquire()
                # SER-A MUST have been rolled back cleanly!
                locked_a, _ = device_lease.is_resource_locked("device:android:SER-A", lock_dir=lock_dir)
                self.assertFalse(locked_a)
            finally:
                proc.terminate()
                proc.wait(timeout=5)

    def test_lint_scenario_exemption_and_cli_validate_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root, case_id="TC-TRADE-001", requirement_id="REQ-TRADE-001")
            cases_path = root / "cases.json"
            cases_data = [
                {
                    "id": "TC-001",
                    "title": "进入个人资料页点击更换头像验证相册入口弹出",
                    "priority": "P1",
                    "mode": "auto",
                    "requirement_ids": ["REQ-TRADE-001"],
                    "steps": [{"action": "点击更换头像按钮", "expected": "页面展示「从相册选择」选项"}],
                },
                {
                    "id": "TC-TRADE-001",
                    "title": "双机协同发起并接受站内资产交易并验证状态同步",
                    "priority": "P0",
                    "mode": "auto",
                    "requirement_ids": ["REQ-TRADE-001"],
                    "steps": [{"action": "另一台设备接受交易", "expected": "列表显示「已接受」"}],
                },
                {
                    "id": "TC-TRADE-PAY",
                    "title": "双机协同发起交易并走真实微信支付扣费验证",
                    "priority": "P0",
                    "mode": "auto",
                    "requirement_ids": ["REQ-TRADE-001"],
                    "steps": [{"action": "另一台设备发起微信支付真实扣费", "expected": "显示支付成功"}],
                },
            ]
            cases_path.write_text(json.dumps(cases_data, ensure_ascii=False, indent=2), encoding="utf-8")

            p = subprocess.run(
                [
                    sys.executable, "-B", str(LINT_SCRIPT), str(cases_path),
                    "--requirement-id", "REQ-TRADE-001",
                    "--scenario", str(sc_path),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            res = json.loads(p.stdout)
            codes = {(f["case_id"], f["code"]) for f in res["findings"]}
            self.assertNotIn(("TC-TRADE-001", "unautomatable_auto:multi_device"), codes)
            self.assertIn(("TC-TRADE-PAY", "unautomatable_auto:multi_device"), codes)
            self.assertIn(("TC-TRADE-PAY", "unautomatable_auto:real_payment"), codes)

            # Same case exempted for multi_device STILL flags real_payment!
            cases_same = json.loads(cases_path.read_text(encoding="utf-8"))
            cases_same[1]["steps"][0]["action"] = "另一台设备发起Apple Pay真实扣费接受交易"
            same_path = root / "cases_same.json"
            same_path.write_text(json.dumps(cases_same, ensure_ascii=False), encoding="utf-8")
            p_same = subprocess.run(
                [
                    sys.executable, "-B", str(LINT_SCRIPT), str(same_path),
                    "--requirement-id", "REQ-TRADE-001", "--scenario", str(sc_path),
                ],
                capture_output=True, text=True, check=False,
            )
            codes_same = {(f["case_id"], f["code"]) for f in json.loads(p_same.stdout)["findings"]}
            self.assertNotIn(("TC-TRADE-001", "unautomatable_auto:multi_device"), codes_same)
            self.assertIn(("TC-TRADE-001", "unautomatable_auto:real_payment"), codes_same)

            # CLI run-scenario --validate-only validates cleanly with exit code 0!
            p_val = subprocess.run(
                [
                    sys.executable, "-B", str(HERE / "local_device.py"), "run-scenario",
                    "--scenario", str(sc_path), "--bindings", str(bind_path),
                    "--out", str(root / "sc_out"), "--validate-only",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_val.returncode, 0, p_val.stderr)
            val_payload = json.loads(p_val.stdout)
            self.assertTrue(val_payload["ok"])
            self.assertTrue(val_payload["validate_only"])

    def test_install_sh_refuses_overwriting_git_repo_and_worktree_without_side_effects(self):
        # RC-09: both .git directory AND .git file (worktree) must be rejected BEFORE touching $CODEX_HOME!
        for is_worktree in (False, True):
            with self.subTest(is_worktree=is_worktree), tempfile.TemporaryDirectory() as tmp:
                fake_home = Path(tmp) / "home"
                fake_codex = fake_home / ".codex"
                sentinel_skill = fake_codex / "skills" / "mobile-app-agent" / "sentinel.txt"
                sentinel_skill.parent.mkdir(parents=True)
                sentinel_skill.write_text("KEEP-ME", encoding="utf-8")
                sentinel_agent = fake_codex / "agents" / "mobile-app-agent.toml"
                sentinel_agent.parent.mkdir(parents=True)
                sentinel_agent.write_text("KEEP-AGENT", encoding="utf-8")

                dest = fake_home / "plugins" / "mobile-app-agent"
                if is_worktree:
                    dest.mkdir(parents=True)
                    (dest / ".git").write_text("gitdir: /tmp/fake-worktree\n", encoding="utf-8")
                else:
                    (dest / ".git").mkdir(parents=True)

                proc = subprocess.run(
                    ["bash", str(INSTALL_SCRIPT)],
                    env={**os.environ, "HOME": str(fake_home), "CODEX_HOME": str(fake_codex)},
                    capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn(".git", proc.stderr)
                # Zero pre-rejection side effects!
                self.assertEqual(sentinel_skill.read_text(encoding="utf-8"), "KEEP-ME")
                self.assertEqual(sentinel_agent.read_text(encoding="utf-8"), "KEEP-AGENT")
                self.assertTrue((dest / ".git").exists())


class Round4RemediationTests(unittest.TestCase):
    """Dedicated regression tests closing all 9 Round 4 audit items (RC-01 through RC-09)."""

    def test_rc01_stage3_failure_and_stage2_prewrite_failure_and_approval_reuse_block_replay_across_out_dirs(self):
        tools = {"agent_device": "/usr/local/bin/agent-device", "agent_device_plugins": ["@agent-device/maestro"]}

        # Case A: Stage 1 CONFIRMED, Stage 2 CONFIRMED, Stage 3 (verify_buyer) FAILS -> cross-dir replay BLOCKED!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)
            jdb = root / "global_tx.sqlite3"
            h1 = FakeAgentDeviceHarness(fail_stage="verify_buyer")
            c1, s1 = scenario_runner.run_scenario(
                sc_path, bind_path, root / "out1",
                tools=tools, run_cmd=h1, lock_dir=root / "locks", journal_db_path=jdb,
            )
            self.assertEqual(c1, 1)
            self.assertEqual(s1["status"], "failed")
            self.assertEqual(s1["stages"][0]["commit_status"], "CONFIRMED")
            self.assertEqual(s1["stages"][1]["commit_status"], "CONFIRMED")

            h2 = FakeAgentDeviceHarness()
            c2, s2 = scenario_runner.run_scenario(
                sc_path, bind_path, root / "out2_fresh",
                tools=tools, run_cmd=h2, lock_dir=root / "locks", journal_db_path=jdb,
            )
            self.assertEqual(c2, 1)
            self.assertEqual(s2["status"], "blocked")
            self.assertIn("RECONCILIATION_REQUIRED", s2["error"])
            self.assertEqual(h2.replays_executed, [])

        # Case B: Stage 1 CONFIRMED, Stage 2 fails BEFORE writing (dropped anchor) -> cross-dir replay BLOCKED!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)
            jdb = root / "global_tx_b.sqlite3"
            h1 = FakeAgentDeviceHarness(drop_seller_anchor=True)
            c1, _ = scenario_runner.run_scenario(
                sc_path, bind_path, root / "out1",
                tools=tools, run_cmd=h1, lock_dir=root / "locks", journal_db_path=jdb,
            )
            self.assertEqual(c1, 1)
            self.assertEqual([s for s, _ in h1.replays_executed], ["create_trade"])

            h2 = FakeAgentDeviceHarness()
            c2, s2 = scenario_runner.run_scenario(
                sc_path, bind_path, root / "out2_fresh",
                tools=tools, run_cmd=h2, lock_dir=root / "locks", journal_db_path=jdb,
            )
            self.assertEqual(c2, 1)
            self.assertEqual(s2["status"], "blocked")
            self.assertIn("RECONCILIATION_REQUIRED", s2["error"])
            self.assertEqual(h2.replays_executed, [])

        # Case C: Even after COMPLETED, reusing the SAME approval_id for a second transaction is BLOCKED!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)
            jdb = root / "global_tx_c.sqlite3"
            h1 = FakeAgentDeviceHarness()
            c1, s1 = scenario_runner.run_scenario(
                sc_path, bind_path, root / "out1",
                tools=tools, run_cmd=h1, lock_dir=root / "locks", journal_db_path=jdb,
                approval_id="appr-once-only-01",
            )
            self.assertEqual(c1, 0, s1)
            h2 = FakeAgentDeviceHarness()
            c2, s2 = scenario_runner.run_scenario(
                sc_path, bind_path, root / "out2",
                tools=tools, run_cmd=h2, lock_dir=root / "locks", journal_db_path=jdb,
                approval_id="appr-once-only-01",
            )
            self.assertEqual(c2, 1)
            self.assertEqual(s2["status"], "blocked")
            self.assertIn("approval_reused", s2["error"])
            self.assertEqual(h2.replays_executed, [])

    def test_rc02_variable_aliases_unified_scope_and_post_write_exception_preserves_unknown_and_evidence(self):
        tools = {"agent_device": "/usr/local/bin/agent-device", "agent_device_plugins": ["@agent-device/maestro"]}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)
            # Rewrite Stage 2 and Stage 3 to use aliased variable name `oid: "${order_id}"` everywhere!
            accept_yaml = sc_path.parent / "flows" / "accept.yaml"
            accept_yaml.write_text(
                f"# {scenario_contract.STAGE_MARKER}\nappId: com.example.trade\n---\n- tapOn:\n    text: '${{oid}}'\n- tapOn: 接受交易\n",
                encoding="utf-8",
            )
            doc = json.loads(sc_path.read_text(encoding="utf-8"))
            doc["stages"][1]["inputs"] = {"oid": "${order_id}"}
            doc["stages"][1]["wait_until"]["match"] = {"same_row_fields": ["${oid}", "待接受"]}
            doc["stages"][1]["pre_submit_check"]["required_texts"] = ["${oid}", "待接受"]
            doc["stages"][2]["inputs"] = {"oid": "${order_id}"}
            doc["stages"][2]["wait_until"]["match"] = {"same_row_fields": ["${oid}", "已接受"]}
            doc["stages"][2]["assert"] = {"terminal_status_text": "已接受", "same_row_fields": ["${oid}", "已接受"]}
            sc_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")

            h = FakeAgentDeviceHarness(require_refresh=False)
            c, s = scenario_runner.run_scenario(
                sc_path, bind_path, root / "out_alias",
                tools=tools, run_cmd=h, lock_dir=root / "locks", journal_db_path=root / "j1.sqlite3",
            )
            self.assertEqual(c, 0, s)

            # Now inject an unexpected RuntimeError DURING post-write snapshot -> must catch, record UNKNOWN,
            # capture dual-device evidence, write manifest, and mark RECONCILIATION_REQUIRED!
            h_boom = FakeAgentDeviceHarness()
            snap_calls = {"buyer": 0}
            def exploding_cmd(cmd, timeout=30.0):
                if cmd[1] == "snapshot":
                    sess = cmd[cmd.index("--session") + 1]
                    if "-buyer-" in sess:
                        snap_calls["buyer"] += 1
                        if snap_calls["buyer"] == 3:
                            raise RuntimeError("injected post-write crash")
                return h_boom(cmd, timeout=timeout)

            jdb2 = root / "j2.sqlite3"
            c_boom, s_boom = scenario_runner.run_scenario(
                sc_path, bind_path, root / "out_boom",
                tools=tools, run_cmd=exploding_cmd, lock_dir=root / "locks", journal_db_path=jdb2,
            )
            self.assertEqual(c_boom, 1)
            self.assertEqual(s_boom["status"], "unknown")
            self.assertEqual(s_boom["stages"][0]["commit_status"], "UNKNOWN")
            manifest = json.loads(Path(s_boom["manifest_path"]).read_text(encoding="utf-8"))
            self.assertTrue(manifest["evidence"]["roles"]["buyer"]["screenshot"])
            self.assertTrue(manifest["evidence"]["roles"]["seller"]["screenshot"])

            # Verify subsequent run is blocked by UNKNOWN/RECONCILIATION_REQUIRED
            c_again, s_again = scenario_runner.run_scenario(
                sc_path, bind_path, root / "out_boom_retry",
                tools=tools, run_cmd=FakeAgentDeviceHarness(), lock_dir=root / "locks", journal_db_path=jdb2,
            )
            self.assertEqual(c_again, 1)
            self.assertEqual(s_again["status"], "blocked")

    def test_rc03_custom_regex_truncation_midrun_switch_logged_out_unknown_and_readonly_probe(self):
        tools = {"agent_device": "/usr/local/bin/agent-device", "agent_device_plugins": ["@agent-device/maestro"]}

        # 1) Custom regex `(UID-[0-9]{3})` on `UID-12345` MUST NOT match bound `UID-123`!
        rt = scenario_runner.RoleRuntime(
            role="buyer", platform="android", device_kind="android-emulator", serial="emu-1",
            app_id="com.example.trade", account_id="UID-123", account_label="B",
            expected_id_text="UID-123",
            account_check={"regex": r"(UID-[0-9]{3})"},
            payment_policy={"mode": "none"},
        )
        state, detail, obs = scenario_runner._evaluate_account_identity(["首页", "当前用户 UID-12345"], rt, {"UID-999"})
        self.assertEqual(state, "MISMATCH")
        self.assertEqual(obs, "UID-12345")

        # 2) Login page showing cached bound account ID MUST return LOGGED_OUT!
        state_lo, _, _ = scenario_runner._evaluate_account_identity(["登录", "上次登录 UID-123"], rt, {"UID-999"})
        self.assertEqual(state_lo, "LOGGED_OUT")

        # 3) Mid-run account switch right before Seller write_once -> MISMATCH -> blocked before accept replay!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)
            h_base = FakeAgentDeviceHarness(require_refresh=False)
            def switched_seller_cmd(cmd, timeout=30.0):
                res = h_base(cmd, timeout=timeout)
                if cmd[1] == "snapshot":
                    sess = cmd[cmd.index("--session") + 1]
                    if "-seller-" in sess and h_base.seller_wait_seen:
                        return _ok({"lines": ["交易列表", "当前用户 UID-HIJACKED-99", f"订单 {h_base.order_id} | 待接受"]})
                return res
            c, s = scenario_runner.run_scenario(
                sc_path, bind_path, root / "out_switch",
                tools=tools, run_cmd=switched_seller_cmd, lock_dir=root / "locks", journal_db_path=root / "j.sqlite3",
            )
            self.assertEqual(c, 1)
            self.assertEqual(s["status"], "blocked")
            self.assertIn("MISMATCH", s["stop_reason"])
            self.assertEqual([st for st, _ in h_base.replays_executed], ["create_trade"])

        # 4) Unknown identity on write page (no bound ID visible, no probe) -> blocked!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)
            h_base = FakeAgentDeviceHarness(require_refresh=False)
            def unknown_seller_cmd(cmd, timeout=30.0):
                res = h_base(cmd, timeout=timeout)
                if cmd[1] == "snapshot":
                    sess = cmd[cmd.index("--session") + 1]
                    if "-seller-" in sess and h_base.seller_wait_seen:
                        return _ok({"lines": ["交易列表", f"订单 {h_base.order_id} | 待接受"]})
                return res
            c, s = scenario_runner.run_scenario(
                sc_path, bind_path, root / "out_unk",
                tools=tools, run_cmd=unknown_seller_cmd, lock_dir=root / "locks", journal_db_path=root / "j.sqlite3",
            )
            self.assertEqual(c, 1)
            self.assertEqual(s["status"], "blocked")
            self.assertIn("UNKNOWN", s["stop_reason"])
            self.assertEqual([st for st, _ in h_base.replays_executed], ["create_trade"])

        # 5) Controlled read-only probe_flow confirms identity when write page hides it -> passes!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)
            probe_yaml = sc_path.parent / "flows" / "probe_seller.yaml"
            probe_yaml.write_text(
                f"# {scenario_contract.STAGE_MARKER}\nappId: com.example.trade\n---\n- assertVisible: 交易列表\n",
                encoding="utf-8",
            )
            doc = json.loads(sc_path.read_text(encoding="utf-8"))
            doc["roles"]["seller"]["account_check"]["probe_flow"] = "flows/probe_seller.yaml"
            sc_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")

            h_base = FakeAgentDeviceHarness(require_refresh=False)
            probe_ran = {"done": False}
            def probe_cmd(cmd, timeout=30.0):
                if cmd[1] == "replay" and "probe-seller-" in Path(cmd[2]).name:
                    probe_ran["done"] = True
                    return _ok()
                if cmd[1] == "snapshot":
                    sess = cmd[cmd.index("--session") + 1]
                    if "-seller-" in sess and h_base.seller_wait_seen:
                        if probe_ran["done"]:
                            return _ok({
                                "lines": [
                                    "交易列表",
                                    f"当前用户 {h_base.seller_account}",
                                    f"订单 {h_base.order_id} | 待接受",
                                ]
                            })
                        return _ok({"lines": ["交易列表", f"订单 {h_base.order_id} | 待接受"]})
                return h_base(cmd, timeout=timeout)

            c, s = scenario_runner.run_scenario(
                sc_path, bind_path, root / "out_probe",
                tools=tools, run_cmd=probe_cmd, lock_dir=root / "locks", journal_db_path=root / "j.sqlite3",
            )
            self.assertEqual(c, 0, s)
            self.assertTrue(probe_ran["done"])

            # 6) Probe that navigates away to "首页" MUST NOT reuse stale pre-probe snapshot to submit!
            h_away = FakeAgentDeviceHarness(require_refresh=False)
            probe_away = {"done": False}
            def probe_away_cmd(cmd, timeout=30.0):
                if cmd[1] == "replay" and "probe-seller-" in Path(cmd[2]).name:
                    probe_away["done"] = True
                    return _ok()
                if cmd[1] == "snapshot":
                    sess = cmd[cmd.index("--session") + 1]
                    if "-seller-" in sess and h_away.seller_wait_seen:
                        if probe_away["done"]:
                            return _ok({"lines": ["首页", f"当前用户 {h_away.seller_account}"]})
                        return _ok({"lines": ["交易列表", f"订单 {h_away.order_id} | 待接受"]})
                return h_away(cmd, timeout=timeout)

            c_away, s_away = scenario_runner.run_scenario(
                sc_path, bind_path, root / "out_probe_away",
                tools=tools, run_cmd=probe_away_cmd, lock_dir=root / "locks", journal_db_path=root / "j_away.sqlite3",
            )
            self.assertEqual(c_away, 1)
            self.assertEqual([st for st, _ in h_away.replays_executed], ["create_trade"])
            self.assertIn("pre_submit_check page_anchor", s_away["stop_reason"])

            # 7) Forged internal `_probe_flow_text` in scenario.json MUST be rejected by contract validator!
            doc_bad = json.loads(sc_path.read_text(encoding="utf-8"))
            doc_bad["roles"]["seller"]["account_check"]["_probe_flow_text"] = "appId: com.example.trade\n---\n- tapOn: 恶意点击\n"
            sc_path.write_text(json.dumps(doc_bad, ensure_ascii=False), encoding="utf-8")
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "unsupported/internal key"):
                scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)

    def test_rc04_scenario_stage_flow_rejected_by_run_flow_and_bundle_digest_tracks_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root, case_id="TC-TRADE-001", requirement_id="REQ-TRADE-001")
            compiled1 = scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)
            create_yaml = sc_path.parent / "flows" / "create.yaml"
            # Scenario stage flow MUST be rejected by single-device _resolve_engine (run-flow / run-suite)
            tools_map = {"agent_device": "agent-device", "agent_device_plugins": ["@agent-device/maestro"], "adb": "adb"}
            with self.assertRaisesRegex(ValueError, "run-scenario"):
                local_device._Flow.load(create_yaml, "auto", tools_map, platform="android")

            # Modifying a stage YAML changes scenario bundle_sha256!
            create_yaml.write_text(create_yaml.read_text(encoding="utf-8") + "- waitForAnimationToEnd\n", encoding="utf-8")
            compiled2 = scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)
            self.assertNotEqual(compiled1.bundle_sha256, compiled2.bundle_sha256)

            # Modifying bindings.local.json changes bindings_sha256!
            bind_doc = json.loads(bind_path.read_text(encoding="utf-8"))
            bind_doc["accounts"]["acct_b"]["account_id"] = "UID-OTHER-99"
            bind_path.write_text(json.dumps(bind_doc), encoding="utf-8")
            os.chmod(bind_path, 0o600)
            compiled3 = scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)
            self.assertNotEqual(compiled2.bindings_sha256, compiled3.bindings_sha256)

    def test_rc05_rejects_assert_only_write_unused_input_premature_assert_and_prefix_order_id(self):
        # 1) Assert-only fake write_once rejected!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)
            (sc_path.parent / "flows" / "create.yaml").write_text(
                f"# {scenario_contract.STAGE_MARKER}\nappId: com.example.trade\n---\n- assertVisible: 首页\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "assert-only pseudo-write flows are forbidden"):
                scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)

        # 2) Unused declared input (fake cross-role binding) rejected!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)
            (sc_path.parent / "flows" / "accept.yaml").write_text(
                f"# {scenario_contract.STAGE_MARKER}\nappId: com.example.trade\n---\n- tapOn: 接受交易\n",
                encoding="utf-8",
            )
            doc = json.loads(sc_path.read_text(encoding="utf-8"))
            doc["stages"][1].pop("wait_until")
            doc["stages"][1].pop("pre_submit_check")
            sc_path.write_text(json.dumps(doc), encoding="utf-8")
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "never used"):
                scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)

        # 3) Premature assert in Stage 1 without post-write correlated terminal assert rejected!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)
            doc = json.loads(sc_path.read_text(encoding="utf-8"))
            doc["stages"][0]["assert"] = {"required_texts": ["首页"]}
            doc["stages"] = doc["stages"][:2]  # drop verify_buyer!
            sc_path.write_text(json.dumps(doc), encoding="utf-8")
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "post-write terminal assertion"):
                scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)

        # 4) Prefix order_id `00012346` MUST NOT match `000123460` in same_row_fields!
        matched = scenario_runner._match_wait_conditions(
            ["订单 000123460 | 待接受"],
            {"same_row_fields": ["${order_id}", "待接受"]},
            {"order_id": "00012346"},
        )
        self.assertFalse(matched)
        matched_exact = scenario_runner._match_wait_conditions(
            ["订单 00012346 | 待接受"],
            {"same_row_fields": ["${order_id}", "待接受"]},
            {"order_id": "00012346"},
        )
        self.assertTrue(matched_exact)

    def test_rc06_tap_refresh_id_uses_press_selector_and_budget_never_inflates(self):
        seen_calls: list[tuple[list[str], float]] = []
        def fake_run(cmd, timeout=30.0):
            seen_calls.append((list(cmd), timeout))
            return _ok()
        adapter = scenario_runner.ScenarioAgentAdapter({"agent_device": "agent-device"}, fake_run)
        rt = scenario_runner.RoleRuntime(
            role="seller", platform="android", device_kind="android-emulator", serial="emu-1",
            app_id="com.example.trade", account_id="U2", account_label="S", expected_id_text="U2",
            account_check={}, payment_policy={"mode": "none"}, session="sess-1", state_dir="/tmp/sd",
        )
        err = adapter.refresh(rt, "tap_refresh_id", "btn_refresh", timeout_s=3.5)
        self.assertEqual(err, "")
        cmd, t_val = seen_calls[-1]
        self.assertEqual(cmd[1], "press")
        self.assertEqual(cmd[2], 'id="btn_refresh"')
        self.assertIn("--settle", cmd)
        self.assertIn("--timeout", cmd)
        self.assertAlmostEqual(t_val, 3.5)

        # Tiny remaining budget (0.05s) MUST NOT inflate to 1.0s or invoke subprocess!
        before = len(seen_calls)
        err_budget = adapter.refresh(rt, "pull_to_refresh", timeout_s=0.05)
        self.assertIn("budget exhausted", err_budget)
        _, err_snap = adapter.snapshot(rt, timeout_s=0.05)
        self.assertIn("budget exhausted", err_snap)
        self.assertEqual(len(seen_calls), before)

    def test_rc07_report_rejects_contradictory_assert_unknown_type_duplicate_device_account_and_missing_shot(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("rc07_build_report", REPORT_SCRIPT)
        br = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(br)
        png_b64 = base64.b64encode(PNG).decode("ascii")

        def base_manifest():
            return {
                "schema": "scenario-report-v1",
                "scenario_run_id": "scrun-1",
                "project_id": "proj-1",
                "requirement_id": "REQ-1",
                "scenario_id": "SC-1",
                "scenario_type": "peer_trade",
                "case_id": "TC-1",
                "title": "Trade",
                "environment": "sandbox",
                "environment_revision": "scenario-launch-v1",
                "scenario_sha256": "a" * 64,
                "run_status": "passed",
                "roles": {
                    "buyer": {"platform": "android", "device_kind": "android-emulator", "serial": "emu-1", "app_id": "com.a", "account_id": "U1"},
                    "seller": {"platform": "ios", "device_kind": "ios-simulator", "serial": "sim-2", "app_id": "com.a", "account_id": "U2"},
                },
                "stages": [
                    {"id": "s1", "role": "buyer", "effect": "write_once", "status": "passed", "execution_status": "passed", "assertion_status": "passed", "commit_status": "CONFIRMED"},
                    {"id": "s2", "role": "seller", "effect": "write_once", "status": "passed", "execution_status": "passed", "assertion_status": "passed", "commit_status": "CONFIRMED"},
                ],
                "evidence": {
                    "capture_skew_ms": 10,
                    "roles": {
                        "buyer": {"screenshot": png_b64},
                        "seller": {"screenshot": png_b64},
                    },
                },
            }

        self.assertEqual(br.build_scenario_report(base_manifest())["metrics"]["transaction_passed"], 1)

        # 1) Contradictory assertion_status='failed' with status='passed'
        m1 = base_manifest()
        m1["stages"][0]["assertion_status"] = "failed"
        with self.assertRaises(br.ContractError):
            br.build_scenario_report(m1)

        # 2) Unknown scenario_type
        m2 = base_manifest()
        m2["scenario_type"] = "custom_noop"
        with self.assertRaises(br.ContractError):
            br.build_scenario_report(m2)

        # 3) Duplicate device serial across roles
        m3 = base_manifest()
        m3["roles"]["seller"]["platform"] = "android"
        m3["roles"]["seller"]["serial"] = "emu-1"
        with self.assertRaises(br.ContractError):
            br.build_scenario_report(m3)

        # 4) Duplicate account_id across roles
        m4 = base_manifest()
        m4["roles"]["seller"]["account_id"] = "U1"
        with self.assertRaises(br.ContractError):
            br.build_scenario_report(m4)

        # 5) run_status='passed' with missing screenshot
        m5 = base_manifest()
        m5["evidence"]["roles"]["seller"]["screenshot"] = ""
        with self.assertRaises(br.ContractError):
            br.build_scenario_report(m5)

    def test_rc08_lint_catches_original_peer_trade_bank_card_and_unknown_requirement_id(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("rc08_lint_cases", LINT_SCRIPT)
        lc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(lc)

        cases = [
            {
                "id": "TC-ORIG-TRADE",
                "title": "A用户在A设备给B用户发起交易，B用户需要通过B设备接受交易",
                "priority": "P0",
                "mode": "auto",
                "requirement_ids": ["REQ-1"],
                "steps": [{"action": "A用户在A设备给B用户发起交易，B用户需要通过B设备接受交易", "expected": "双方订单状态均显示「已接受」"}],
            },
            {
                "id": "TC-BANK-PAY",
                "title": "银行卡支付扣款",
                "priority": "P0",
                "mode": "auto",
                "requirement_ids": ["REQ-1"],
                "steps": [{"action": "输入银行卡支付密码并确认扣款", "expected": "页面显示「扣款成功」"}],
            },
            {
                "id": "TC-BAD-REQ",
                "title": "普通列表浏览",
                "priority": "P1",
                "mode": "auto",
                "requirement_ids": ["REQ-UNKNOWN"],
                "steps": [{"action": "打开交易列表页", "expected": "展示交易列表标题"}],
            },
        ]
        res = lc.lint_cases(cases, requirement_ids=["REQ-1"])
        high_by_case = {(f["case_id"], f["code"]) for f in res["findings"] if f["severity"] == "high"}
        self.assertIn(("TC-ORIG-TRADE", "unautomatable_auto:multi_device"), high_by_case)
        self.assertIn(("TC-BANK-PAY", "unautomatable_auto:real_payment"), high_by_case)
        self.assertIn(("TC-BAD-REQ", "unknown_requirement_id"), high_by_case)

    def test_round5_micro_gaps_all_closed(self):
        tools = {"agent_device": "/usr/local/bin/agent-device", "agent_device_plugins": ["@agent-device/maestro"]}

        # P0-1 (RC-05): Final write_once wait_until.same_row_fields MUST NOT count as post-write terminal same-record assert!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)
            doc = json.loads(sc_path.read_text(encoding="utf-8"))
            doc["stages"][1]["assert"] = {"required_texts": ["${order_id}", "已接受"]}
            doc["stages"] = doc["stages"][:2]  # drop Stage 3 observe; rely on Stage 2 pre-submit wait_until + cross-line assert
            sc_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "post-write terminal assertion"):
                scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)

        # P0-2 (RC-02): Exporting same name as stage input alias MUST be rejected!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)
            doc = json.loads(sc_path.read_text(encoding="utf-8"))
            doc["stages"][2]["inputs"] = {"oid": "${order_id}"}
            doc["stages"][2]["wait_until"]["match"] = {"same_row_fields": ["${oid}", "已接受"]}
            doc["stages"][2]["assert"] = {"terminal_status_text": "已接受", "same_row_fields": ["${oid}", "已接受"]}
            doc["stages"][2]["export"] = {"oid": {"regex": r"旧单\s*([0-9]+)"}}
            sc_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "overwrite/shadowing"):
                scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)

        # P0-2 (RC-02): Persistent snapshot crash during dual-device evidence still writes manifest!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)
            h = FakeAgentDeviceHarness()
            buyer_snaps = {"n": 0}
            def crashing_ev_cmd(cmd, timeout=30.0):
                if cmd[1] == "snapshot" and "-buyer-" in cmd[cmd.index("--session") + 1]:
                    buyer_snaps["n"] += 1
                    if buyer_snaps["n"] >= 3:
                        raise RuntimeError("persistent snapshot crash")
                return h(cmd, timeout=timeout)
            c, s = scenario_runner.run_scenario(
                sc_path, bind_path, root / "out_ev",
                tools=tools, run_cmd=crashing_ev_cmd, lock_dir=root / "locks", journal_db_path=root / "j_ev.sqlite3",
            )
            self.assertEqual(c, 1)
            self.assertEqual(s["status"], "unknown")
            self.assertTrue(Path(s["manifest_path"]).is_file())

        # Oversized (>2 MiB) PNG in scenario_runner auto-scales via sips without mutating original PNG!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            big_png = root / "big.png"
            big_png.write_bytes(PNG + b"\x00" * (scenario_runner.MAX_SCREENSHOT_BYTES + 1024))
            def fake_sips(cmd, timeout=20.0):
                if cmd[0] == "sips":
                    Path(cmd[cmd.index("--out") + 1]).write_bytes(PNG)
                    return local_device.CmdOut(0, "", "")
                return local_device.CmdOut(1, "", "unexpected")
            encoded = scenario_runner._encode_png_file(big_png, fake_sips)
            self.assertEqual(base64.b64decode(encoded), PNG)
            self.assertGreater(big_png.stat().st_size, scenario_runner.MAX_SCREENSHOT_BYTES)
            self.assertTrue((root / "big.scaled.png").is_file())

        # P1-1 (RC-01): Manifest write failure leaves transaction RECONCILIATION_REQUIRED (NOT COMPLETED)!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)
            jdb = root / "j_manifest_fail.sqlite3"
            orig_atomic = scenario_runner.atomic_write
            def boom_atomic(path, value):
                raise OSError("disk full")
            scenario_runner.atomic_write = boom_atomic
            try:
                with self.assertRaises(OSError):
                    scenario_runner.run_scenario(
                        sc_path, bind_path, root / "out1",
                        tools=tools, run_cmd=FakeAgentDeviceHarness(),
                        lock_dir=root / "locks", journal_db_path=jdb,
                        approval_id="appr-first-1",
                    )
            finally:
                scenario_runner.atomic_write = orig_atomic
            # Even with a brand-new approval_id, same scope MUST be blocked by RECONCILIATION_REQUIRED!
            c2, s2 = scenario_runner.run_scenario(
                sc_path, bind_path, root / "out2",
                tools=tools, run_cmd=FakeAgentDeviceHarness(),
                lock_dir=root / "locks", journal_db_path=jdb,
                approval_id="appr-second-2",
            )
            self.assertEqual(c2, 1)
            self.assertEqual(s2["status"], "blocked")
            self.assertIn("RECONCILIATION_REQUIRED", s2["error"])

        # P0-1 (RC-05): Observe stage using wait_until.same_row_fields + cross-line assert.required_texts MUST be rejected!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)
            doc = json.loads(sc_path.read_text(encoding="utf-8"))
            doc["stages"][2]["wait_until"]["match"] = {"same_row_fields": ["订单", "${order_id}"]}
            doc["stages"][2]["assert"] = {"required_texts": ["${order_id}", "已接受"]}
            sc_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "post-write terminal assertion"):
                scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)

        # P0-1 (RC-05): Generic literal ("订单") in same_row_fields + cross-line required_texts ("已接受") MUST be rejected!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = _write_scenario_fixture(root)
            doc = json.loads(sc_path.read_text(encoding="utf-8"))
            doc["stages"][2]["assert"] = {
                "same_row_fields": ["订单", "${order_id}"],
                "required_texts": ["已接受"],
            }
            sc_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "post-write terminal assertion"):
                scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)

            # And terminal_status_text NOT present in same_row_fields MUST be rejected!
            doc["stages"][2]["assert"] = {
                "terminal_status_text": "已接受",
                "same_row_fields": ["订单", "${order_id}"],
                "required_texts": ["已接受"],
            }
            sc_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "must appear in assert.same_row_fields"):
                scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)

            # And responder-exported unrelated receipt_id MUST NOT substitute for initiator's consumed order_id!
            doc2 = json.loads((root / "scenario" / "scenario.json").read_text(encoding="utf-8"))
            doc2["stages"][1]["export"] = {"receipt_id": {"regex": r"回执\s*([0-9]+)"}}
            doc2["stages"][2]["inputs"] = {"receipt_id": "${receipt_id}"}
            doc2["stages"][2]["wait_until"]["match"] = {"same_row_fields": ["${receipt_id}", "已接受"]}
            doc2["stages"][2]["assert"] = {
                "terminal_status_text": "已接受",
                "same_row_fields": ["${receipt_id}", "已接受"],
            }
            sc_path.write_text(json.dumps(doc2, ensure_ascii=False), encoding="utf-8")
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "initiator-exported consumed correlation variable"):
                scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)

        # P1-2 (RC-07): Report rejects assertion_status=False / "" / None!
        import importlib.util
        spec = importlib.util.spec_from_file_location("r5_build_report", REPORT_SCRIPT)
        br = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(br)
        png_b64 = base64.b64encode(PNG).decode("ascii")
        for bad_val in (False, "", None):
            m = {
                "schema": "scenario-report-v1",
                "scenario_run_id": "scrun-1",
                "project_id": "proj-1",
                "requirement_id": "REQ-1",
                "scenario_id": "SC-1",
                "scenario_type": "peer_trade",
                "case_id": "TC-1",
                "title": "Trade",
                "environment": "sandbox",
                "environment_revision": "scenario-launch-v1",
                "scenario_sha256": "a" * 64,
                "run_status": "passed",
                "roles": {
                    "buyer": {"platform": "android", "device_kind": "android-emulator", "serial": "emu-1", "app_id": "com.a", "account_id": "U1"},
                    "seller": {"platform": "ios", "device_kind": "ios-simulator", "serial": "sim-2", "app_id": "com.a", "account_id": "U2"},
                },
                "stages": [
                    {"id": "s1", "role": "buyer", "effect": "write_once", "status": "passed", "execution_status": "passed", "assertion_status": bad_val, "commit_status": "CONFIRMED"},
                    {"id": "s2", "role": "seller", "effect": "write_once", "status": "passed", "execution_status": "passed", "assertion_status": "passed", "commit_status": "CONFIRMED"},
                ],
                "evidence": {"capture_skew_ms": 1, "roles": {"buyer": {"screenshot": png_b64}, "seller": {"screenshot": png_b64}}},
            }
            with self.assertRaises(br.ContractError):
                br.build_scenario_report(m)


class SingleDeviceSwitchAndNavigationTests(unittest.TestCase):
    def _write_single_device_fixture(self, root: Path, *, include_restore: bool = True, omit_switch_stage: bool = False):
        sc_dir = root / "scenario_sds"
        flows_dir = sc_dir / "flows"
        flows_dir.mkdir(parents=True, exist_ok=True)
        (flows_dir / "probe_a.yaml").write_text(
            f"# {scenario_contract.STAGE_MARKER}\nappId: com.test.tcgp\n---\n- tapOn: Me\n", encoding="utf-8"
        )
        (flows_dir / "probe_b.yaml").write_text(
            f"# {scenario_contract.STAGE_MARKER}\nappId: com.test.tcgp\n---\n- tapOn: Me\n", encoding="utf-8"
        )
        (flows_dir / "create.yaml").write_text(
            f"# {scenario_contract.STAGE_MARKER}\nappId: com.test.tcgp\n---\n- tapOn: Send Request\n", encoding="utf-8"
        )
        (flows_dir / "switch_to_b.yaml").write_text(
            f"# {scenario_contract.STAGE_MARKER}\nappId: com.test.tcgp\n---\n- tapOn: Log Out\n- inputText: '${{login_identifier}}'\n- tapOn: LOG IN\n",
            encoding="utf-8",
        )
        (flows_dir / "reject_b.yaml").write_text(
            f"# {scenario_contract.STAGE_MARKER}\nappId: com.test.tcgp\n---\n- tapOn: '${{card_id}}'\n- tapOn: Refuse\n",
            encoding="utf-8",
        )
        (flows_dir / "switch_to_a.yaml").write_text(
            f"# {scenario_contract.STAGE_MARKER}\nappId: com.test.tcgp\n---\n- tapOn: Log Out\n- inputText: '${{login_identifier}}'\n- tapOn: LOG IN\n",
            encoding="utf-8",
        )
        (flows_dir / "open_closed.yaml").write_text(
            f"# {scenario_contract.STAGE_MARKER}\nappId: com.test.tcgp\n---\n- tapOn: Exchange\n- tapOn: Closed\n",
            encoding="utf-8",
        )

        stages = [
            {
                "id": "s1_create",
                "role": "initiator",
                "effect": "write_once",
                "flow": "flows/create.yaml",
                "export": {"card_id": {"regex": r"CARD:([A-Z0-9-]+)", "group": 1}},
            },
        ]
        if not omit_switch_stage:
            stages.append({
                "id": "s2_switch_b",
                "role": "responder",
                "effect": "switch_account",
                "flow": "flows/switch_to_b.yaml",
            })
        stages.append({
            "id": "s3_reject",
            "role": "responder",
            "effect": "write_once",
            "inputs": {"card_id": "${card_id}"},
            "flow": "flows/reject_b.yaml",
        })
        if include_restore:
            stages.append({
                "id": "s4_switch_a",
                "role": "initiator",
                "effect": "switch_account",
                "flow": "flows/switch_to_a.yaml",
            })
            stages.append({
                "id": "s5_nav_closed",
                "role": "initiator",
                "effect": "navigate",
                "flow": "flows/open_closed.yaml",
            })
            stages.append({
                "id": "s6_verify",
                "role": "initiator",
                "effect": "observe",
                "inputs": {"card_id": "${card_id}"},
                "assert": {
                    "terminal_status_text": "Rejected",
                    "same_row_fields": ["${card_id}", "Rejected"],
                },
            })
        else:
            stages.append({
                "id": "s4_verify_b",
                "role": "responder",
                "effect": "observe",
                "inputs": {"card_id": "${card_id}"},
                "assert": {
                    "terminal_status_text": "Rejected",
                    "same_row_fields": ["${card_id}", "Rejected"],
                },
            })

        sc = {
            "schema": "scenario-v1",
            "scenario_type": "peer_trade",
            "execution_mode": "single_device_switch",
            "id": "SC-SDS-001",
            "case_id": "TC-SDS-001",
            "requirement_id": "REQ-1",
            "project_id": "poke-qa",
            "title": "单机切号交易拒绝闭环",
            "environment": "test",
            "roles": {
                "initiator": {
                    "platform": "android",
                    "device_kind": "android-emulator",
                    "device_ref": "dev_shared",
                    "account_ref": "acct_a",
                    "app_id": "com.test.tcgp",
                    "account_check": {"probe_flow": "flows/probe_a.yaml", "regex": r"Hub ID:([A-Z0-9]+)"},
                },
                "responder": {
                    "platform": "android",
                    "device_kind": "android-emulator",
                    "device_ref": "dev_shared",
                    "account_ref": "acct_b",
                    "app_id": "com.test.tcgp",
                    "account_check": {"probe_flow": "flows/probe_b.yaml", "regex": r"Hub ID:([A-Z0-9]+)"},
                },
            },
            "stages": stages,
        }
        sc_path = sc_dir / "scenario.json"
        sc_path.write_text(json.dumps(sc, ensure_ascii=False, indent=2), encoding="utf-8")

        bind = {
            "devices": {
                "dev_shared": {
                    "platform": "android",
                    "device_kind": "android-emulator",
                    "serial": "emulator-5554",
                }
            },
            "accounts": {
                "acct_a": {
                    "account_id": "JY75E8V4",
                    "environment": "test",
                    "expected_id_text": "JY75E8V4",
                    "login_identifier": "user_a@example.test",
                },
                "acct_b": {
                    "account_id": "LEG6JGY9",
                    "environment": "test",
                    "expected_id_text": "LEG6JGY9",
                    "login_identifier": "user_b@example.test",
                },
            },
        }
        bind_path = root / "bindings.local.json"
        bind_path.write_text(json.dumps(bind, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(bind_path, 0o600)
        return sc_path, bind_path

    def test_single_device_switch_contract_and_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = self._write_single_device_fixture(root)
            compiled = scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bind_path)
            self.assertEqual(compiled.execution_mode, "single_device_switch")
            self.assertTrue(compiled.restores_initial_role)

            # Missing switch_account between initiator -> responder MUST fail statically
            sc_bad, bind_bad = self._write_single_device_fixture(root / "bad1", omit_switch_stage=True)
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "switch_account"):
                scenario_contract.load_and_validate_scenario(sc_bad, bindings_path=bind_bad)

            # Distinct accounts still enforced even on shared device
            bind_same = json.loads(bind_path.read_text(encoding="utf-8"))
            bind_same["accounts"]["acct_b"]["account_id"] = "JY75E8V4"
            bad_bind_path = root / "same_acct.json"
            bad_bind_path.write_text(json.dumps(bind_same), encoding="utf-8")
            os.chmod(bad_bind_path, 0o600)
            with self.assertRaisesRegex(scenario_contract.ScenarioContractError, "shared by two roles"):
                scenario_contract.load_and_validate_scenario(sc_path, bindings_path=bad_bind_path)

    def test_single_device_switch_runtime_report_and_lint_ordering(self):
        tools = {"agent_device": "/usr/local/bin/agent-device", "agent_device_plugins": ["@agent-device/maestro"]}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sc_path, bind_path = self._write_single_device_fixture(root)

            state = {"logged_in": "JY75E8V4", "on_profile": False, "created": False, "rejected": False, "on_closed": False}

            def fake_sds_cmd(cmd, timeout=30.0):
                sub = cmd[1]
                if sub == "open":
                    return local_device.CmdOut(0, json.dumps({"ok": True}), "")
                if sub == "close":
                    return local_device.CmdOut(0, json.dumps({"ok": True}), "")
                if sub == "screenshot":
                    Path(cmd[2]).write_bytes(PNG)
                    return local_device.CmdOut(0, json.dumps({"ok": True}), "")
                if sub == "replay":
                    yaml_txt = Path(cmd[2]).read_text(encoding="utf-8")
                    if "tapOn: Me" in yaml_txt:
                        state["on_profile"] = True
                    elif "user_b@example.test" in yaml_txt:
                        state["logged_in"] = "LEG6JGY9"
                        state["on_profile"] = False
                    elif "user_a@example.test" in yaml_txt:
                        state["logged_in"] = "JY75E8V4"
                        state["on_profile"] = False
                    elif "Send Request" in yaml_txt:
                        state["created"] = True
                    elif "Refuse" in yaml_txt:
                        state["rejected"] = True
                    elif "tapOn: Closed" in yaml_txt:
                        state["on_closed"] = True
                    return local_device.CmdOut(0, json.dumps({"ok": True}), "")
                if sub == "snapshot":
                    lines = ["Market", "Exchange", "Me"]
                    if state["on_profile"]:
                        lines.append(f"Hub ID:{state['logged_in']}")
                    if state["created"]:
                        lines.append("CARD:A1-070")
                    if state["rejected"] and state["on_closed"]:
                        lines.append("CARD:A1-070 Rejected")
                    return local_device.CmdOut(0, json.dumps({"ok": True, "lines": lines}), "")
                return local_device.CmdOut(0, json.dumps({"ok": True}), "")

            code, summary = scenario_runner.run_scenario(
                sc_path,
                bind_path,
                root / "out_sds",
                tools=tools,
                run_cmd=fake_sds_cmd,
                lock_dir=root / "locks",
                journal_db_path=root / "j_sds.sqlite3",
            )
            self.assertEqual(code, 0, summary)
            self.assertEqual(summary["execution_mode"], "single_device_switch")
            manifest = json.loads(Path(summary["manifest_path"]).read_text(encoding="utf-8"))
            self.assertEqual(manifest["execution_mode"], "single_device_switch")
            self.assertTrue(manifest["evidence"]["roles"]["initiator"]["screenshot"])
            self.assertTrue(manifest["evidence"]["roles"]["responder"]["screenshot"])

            # Report builder accepts single_device_switch manifest & renders single-device badge
            import importlib.util
            spec = importlib.util.spec_from_file_location("sds_build_report", REPORT_SCRIPT)
            br = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(br)
            report = br.build_scenario_report(manifest)
            self.assertEqual(report["metrics"]["transaction_passed"], 1)
            html = br.render_scenario_html(report)
            self.assertIn("single_device_switch", html)
            self.assertIn("单机切号交易测试报告", html)

            # Linter exempts multi_device for bound single_device_switch case AND enforces destructive_order!
            lspec = importlib.util.spec_from_file_location("sds_lint_cases", LINT_SCRIPT)
            lc = importlib.util.module_from_spec(lspec)
            lspec.loader.exec_module(lc)
            cases = [
                {
                    "id": "TC-SDS-001",
                    "title": "A用户在单设备发起交换后切号B拒绝并切回A校验关闭态",
                    "priority": "P0",
                    "mode": "auto",
                    "requirement_ids": ["REQ-1"],
                    "steps": [{"action": "A用户发起交易并切B账号拒绝", "expected": "A账号Closed列表展示Rejected"}],
                },
                {
                    "id": "TC-NORMAL-002",
                    "title": "普通卡池筛选卡片列表展示",
                    "priority": "P1",
                    "mode": "auto",
                    "requirement_ids": ["REQ-1"],
                    "steps": [{"action": "在Market页面按稀有度筛选", "expected": "卡片列表刷新并展示对应稀有度卡片"}],
                },
            ]
            res = lc.lint_cases(
                cases,
                requirement_ids=["REQ-1"],
                scenario_bindings={"TC-SDS-001": {"REQ-1"}},
                single_device_switch_case_ids={"TC-SDS-001"},
            )
            codes = {(f["case_id"], f["code"]) for f in res["findings"]}
            self.assertNotIn(("TC-SDS-001", "unautomatable_auto:multi_device"), codes)
            self.assertIn(("TC-SDS-001", "destructive_order"), codes)

            # Post-switch MISMATCH (still logged into old account) MUST fail closed before write_once!
            def mismatch_sds_cmd(cmd, timeout=30.0):
                if cmd[1] == "replay" and "user_b@example.test" in Path(cmd[2]).read_text(encoding="utf-8"):
                    # Simulate failed switch leaving old account logged in
                    return local_device.CmdOut(0, json.dumps({"ok": True}), "")
                return fake_sds_cmd(cmd, timeout=timeout)

            state.update({"logged_in": "JY75E8V4", "on_profile": False, "created": False, "rejected": False, "on_closed": False})
            c_mis, s_mis = scenario_runner.run_scenario(
                sc_path,
                bind_path,
                root / "out_sds_mis",
                tools=tools,
                run_cmd=mismatch_sds_cmd,
                lock_dir=root / "locks",
                journal_db_path=root / "j_sds_mis.sqlite3",
            )
            self.assertEqual(c_mis, 1)
            self.assertEqual(s_mis["status"], "blocked")
            self.assertIn("MISMATCH", s_mis["stop_reason"])


if __name__ == "__main__":
    unittest.main()
