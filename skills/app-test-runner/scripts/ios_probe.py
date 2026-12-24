"""Bounded, read-only discovery and probing for physical iOS devices (Xcode devicectl + WDA)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import ssl
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener


XCUITEST_ENGINE = "appium-xcuitest"
XCUITEST_CAPABILITY = "appium_xcuitest"
ENVIRONMENT = "launch-v1"
IOS_BUNDLE_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]*(?:\.[A-Za-z0-9][A-Za-z0-9_-]*){1,15}")
IOS_BUILD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")
IOS_UDID = re.compile(r"[A-Fa-f0-9-]{20,64}")
TEAM_ID_RE = re.compile(r"[A-Z0-9]{10}")
SIGNING_IDENTITY_RE = re.compile(r'(?:\b([0-9a-fA-F]{40})\s+)?"(Apple Development:[^"]+)"')
CERT_PEM_RE = re.compile(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", re.DOTALL)
WDA_RUNNER_HINT = "webdriveragentrunner"


@dataclass(frozen=True)
class IosTarget:
    package: str
    build: str
    engine: str = XCUITEST_ENGINE

    @classmethod
    def load(cls, value, *, engine=XCUITEST_ENGINE):
        if (
            not isinstance(value, dict)
            or set(value) != {"app_id", "app_build"}
            or not isinstance(value["app_id"], str)
            or not IOS_BUNDLE_ID.fullmatch(value["app_id"])
            or not isinstance(value["app_build"], str)
            or not IOS_BUILD.fullmatch(value["app_build"])
        ):
            raise ValueError("invalid iOS target bundle ID or build")
        return cls(value["app_id"], value["app_build"], engine)

    def wire(self):
        return {
            "app_id": self.package,
            "app_build": self.build,
            "engine": self.engine,
            "environment_revision": ENVIRONMENT,
        }

    def matches(self, value):
        return isinstance(value, dict) and all(value.get(key) == field for key, field in self.wire().items())


@dataclass(frozen=True)
class IosProbeResult:
    runtime: dict
    udid: str = ""
    wda_runners: tuple[str, ...] = ()
    wda_ready_url: str = ""
    user: str = "ios"
    activity: str = ""

    @property
    def ready(self):
        return not self.runtime.get("probe_reason")


def validate_wda_url(raw: str) -> str:
    value = str(raw or "").strip().rstrip("/")
    if not value:
        return ""
    parsed = urlsplit(value)
    if (
        parsed.scheme != "http"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        raise ValueError("wda_url must be a plain http://<host>:<port> URL")
    return value


def check_wda_url(url: str, *, timeout: float = 1.5) -> bool:
    clean = str(url or "").strip().rstrip("/")
    if not clean:
        return False
    opener = build_opener(ProxyHandler({}))
    request = Request(f"{clean}/status", method="GET")
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(64 * 1024)
        doc = json.loads(raw.decode("utf-8", errors="replace"))
        if not isinstance(doc, dict):
            return False
        val = doc.get("value")
        return isinstance(val, dict) and val.get("ready") is not False
    except (HTTPError, URLError, TimeoutError, OSError, ValueError):
        return False


def discover_wda_project() -> str | None:
    home = Path.home()
    candidates = [
        home / "node_modules" / "appium-xcuitest-driver" / "node_modules" / "appium-webdriveragent" / "WebDriverAgent.xcodeproj",
        home / ".appium" / "node_modules" / "appium-xcuitest-driver" / "node_modules" / "appium-webdriveragent" / "WebDriverAgent.xcodeproj",
        Path("/opt/homebrew/lib/node_modules/appium-xcuitest-driver/node_modules/appium-webdriveragent/WebDriverAgent.xcodeproj"),
        Path("/usr/local/lib/node_modules/appium-xcuitest-driver/node_modules/appium-webdriveragent/WebDriverAgent.xcodeproj"),
    ]
    for candidate in candidates:
        if candidate.is_dir() and (candidate / "project.pbxproj").is_file():
            return str(candidate.resolve())
    return None


def _signing_candidates(output: str):
    for line in output.splitlines():
        if "REVOKED" in line or "EXPIRED" in line:
            continue
        match = SIGNING_IDENTITY_RE.search(line)
        if not match:
            continue
        sha1, name = match.groups()
        member = re.search(r"\(([A-Z0-9]{10})\)$", name)
        yield (sha1 or "").upper(), name, member.group(1) if member else ""


def parse_signing_identities(output: str) -> list[dict[str, str]]:
    """Preserve the legacy CN-only result for callers without certificate data."""
    identities = {}
    for _, name, member_id in _signing_candidates(output):
        if member_id:
            identities.setdefault(member_id, {"name": name, "team_id": member_id})
    return list(identities.values())


def parse_cert_subject_team_id(subject: str) -> str:
    """Read the OU attribute from slash- or comma-separated X.509 subjects."""
    subject = re.sub(r"^\s*subject\s*=\s*", "", subject)
    for attribute in re.split(r"(?<!\\)[,/+]", subject):
        key, _, value = attribute.partition("=")
        if key.strip() == "OU" and TEAM_ID_RE.fullmatch(value.strip()):
            return value.strip()
    return ""


def _certificate_teams(run_cmd, security: str, wanted: set[str]) -> dict[str, str]:
    teams = {}
    try:
        result = run_cmd([security, "find-certificate", "-a", "-p", "-c", "Apple Development:"], timeout=4.0)
        if result.code != 0:
            return teams
        openssl = shutil.which("openssl") or "/usr/bin/openssl"
        with tempfile.TemporaryDirectory(prefix="mqa-ios-signing-") as tmp:
            cert_path = Path(tmp) / "identity.pem"
            for match in CERT_PEM_RE.finditer(result.stdout):
                pem = match.group()
                # Hash the DER directly: PEM output need not include security's hash headers.
                try:
                    der = ssl.PEM_cert_to_DER_cert(pem)
                except ValueError:
                    continue
                sha1 = hashlib.sha1(der, usedforsecurity=False).hexdigest().upper()
                if sha1 not in wanted or sha1 in teams:
                    continue
                cert_path.write_text(pem + "\n", encoding="ascii")
                subject = run_cmd([openssl, "x509", "-noout", "-subject", "-in", str(cert_path)], timeout=2.0)
                if subject.code == 0:
                    teams[sha1] = parse_cert_subject_team_id(subject.stdout)
    except OSError:
        # Certificate tools or temporary storage may be unavailable; retain CN fallback.
        pass
    return teams


def discover_signing_identities(run_cmd) -> list[dict[str, object]]:
    security = shutil.which("security") or "/usr/bin/security"
    if not os.path.isfile(security):
        return []
    res = run_cmd([security, "find-identity", "-v", "-p", "codesigning"], timeout=4.0)
    if res.code != 0:
        return []
    candidates = list(_signing_candidates(res.stdout))
    wanted = {sha1 for sha1, _, _ in candidates if sha1}
    teams = _certificate_teams(run_cmd, security, wanted) if wanted else {}
    # Preserve every distinct certificate (one Team can have multiple valid certs).
    identities: list[dict[str, object]] = []
    seen_keys: set[tuple[str, str]] = set()
    for sha1, name, member_id in candidates:
        verified_team = teams.get(sha1, "")
        team_id = verified_team or member_id
        if not team_id:
            continue
        dedup_key = (sha1, team_id) if sha1 else (name, team_id)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        identities.append({
            "name": name,
            "team_id": team_id,
            "team_verified": bool(verified_team),
            "sha1": sha1,
        })
    return identities


def _default_provisioning_profile_dirs() -> list[Path]:
    home = Path.home()
    return [
        home / "Library" / "MobileDevice" / "Provisioning Profiles",
        home / "Library" / "Developer" / "Xcode" / "UserData" / "Provisioning Profiles",
    ]


def _utc_iso(value: object) -> tuple[str, bool]:
    if not isinstance(value, datetime):
        return "", True
    dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    dt_utc = dt.astimezone(timezone.utc)
    return dt_utc.isoformat().replace("+00:00", "Z"), dt_utc <= datetime.now(timezone.utc)


def parse_provisioning_profile_plist(
    raw_plist: bytes,
    *,
    source_path: str = "",
    udid: str = "",
    identities: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    """Parse decoded CMS plist bytes of an Apple .mobileprovision into read-only metadata (zero secrets)."""
    doc = plistlib.loads(raw_plist)
    if not isinstance(doc, dict):
        raise ValueError("provisioning profile plist root must be a dict")

    uuid = str(doc.get("UUID") or "").strip()
    name = str(doc.get("Name") or "").strip()
    entitlements = doc.get("Entitlements") if isinstance(doc.get("Entitlements"), dict) else {}

    team_list = doc.get("TeamIdentifier") if isinstance(doc.get("TeamIdentifier"), list) else []
    team_id = str(
        (team_list[0] if team_list else "")
        or entitlements.get("com.apple.developer.team-identifier")
        or ""
    ).strip()

    app_id = str(entitlements.get("application-identifier") or "").strip()
    app_id_prefix, _, bundle_pattern = app_id.partition(".")
    is_wildcard = bundle_pattern == "*" or bundle_pattern.endswith(".*")

    platforms = [str(p) for p in (doc.get("Platform") or []) if isinstance(p, str)]
    is_ios = ("iOS" in platforms) or (not platforms and bool(app_id))
    get_task_allow = bool(entitlements.get("get-task-allow"))
    provisions_all_devices = bool(doc.get("ProvisionsAllDevices"))
    expires_at, expired = _utc_iso(doc.get("ExpirationDate"))

    raw_devices = doc.get("ProvisionedDevices") if isinstance(doc.get("ProvisionedDevices"), list) else []
    provisioned_devices = [str(d).strip() for d in raw_devices if isinstance(d, str) and str(d).strip()]
    matches_udid = (udid in provisioned_devices) if udid else None

    cert_sha1s: list[str] = []
    for cert_blob in (doc.get("DeveloperCertificates") or []):
        if isinstance(cert_blob, (bytes, bytearray)):
            sha1 = hashlib.sha1(bytes(cert_blob), usedforsecurity=False).hexdigest().upper()
            if sha1 not in cert_sha1s:
                cert_sha1s.append(sha1)

    matched_identity_sha1s: list[str] = []
    if identities:
        cert_set = set(cert_sha1s)
        for ident in identities:
            isha1 = str(ident.get("sha1") or "").upper()
            iteam = str(ident.get("team_id") or "")
            verified = bool(ident.get("team_verified", False))
            if isha1 and isha1 in cert_set and verified and (not team_id or iteam == team_id):
                if isha1 not in matched_identity_sha1s:
                    matched_identity_sha1s.append(isha1)

    unusable_reasons: list[str] = []
    if expired:
        unusable_reasons.append("expired")
    if provisions_all_devices:
        unusable_reasons.append("enterprise_provisions_all_devices")
    if not is_ios:
        unusable_reasons.append("not_ios_platform")
    if not get_task_allow:
        unusable_reasons.append("missing_get_task_allow")
    if identities is not None and not matched_identity_sha1s:
        unusable_reasons.append("no_matching_local_cert")
    if udid and not matches_udid:
        unusable_reasons.append("udid_not_provisioned")

    return {
        "uuid": uuid,
        "name": name,
        "team_id": team_id,
        "app_id_prefix": app_id_prefix,
        "bundle_pattern": bundle_pattern,
        "is_wildcard": is_wildcard,
        "platforms": platforms,
        "get_task_allow": get_task_allow,
        "provisions_all_devices": provisions_all_devices,
        "expires_at": expires_at,
        "expired": expired,
        "device_count": len(provisioned_devices),
        "provisioned_devices": provisioned_devices,
        "matches_udid": matches_udid,
        "cert_sha1s": cert_sha1s,
        "matched_identity_sha1s": matched_identity_sha1s,
        "revocation_status": "revocation_unknown",
        "usable_for_dev_signing": len(unusable_reasons) == 0,
        "unusable_reasons": unusable_reasons,
        "source_path": source_path,
    }


def discover_provisioning_profiles(
    run_cmd,
    *,
    udid: str = "",
    identities: list[dict[str, object]] | None = None,
    profile_dirs: list[Path] | None = None,
) -> list[dict[str, object]]:
    """Read-only scan of local .mobileprovision files via `security cms -D -i` (metadata only)."""
    security = shutil.which("security") or "/usr/bin/security"
    if not os.path.isfile(security):
        return []
    dirs = profile_dirs if profile_dirs is not None else _default_provisioning_profile_dirs()
    files: list[Path] = []
    for directory in dirs:
        if directory.is_dir():
            files.extend(sorted(directory.glob("*.mobileprovision")))
    if not files:
        return []

    by_uuid: dict[str, dict[str, object]] = {}
    no_uuid: list[dict[str, object]] = []
    for path in files:
        res = run_cmd([security, "cms", "-D", "-i", str(path)], timeout=4.0)
        if res.code != 0 or not res.stdout:
            continue
        try:
            parsed = parse_provisioning_profile_plist(
                res.stdout.encode("utf-8", errors="replace"),
                source_path=str(path),
                udid=udid,
                identities=identities,
            )
        except (ValueError, plistlib.InvalidFileException, OSError):
            continue
        uuid = str(parsed.get("uuid") or "")
        if uuid:
            if uuid in by_uuid:
                by_uuid[uuid].setdefault("duplicate_paths", []).append(str(path))
            else:
                by_uuid[uuid] = parsed
        else:
            no_uuid.append(parsed)

    results = list(by_uuid.values()) + no_uuid
    results.sort(key=lambda p: (not bool(p["usable_for_dev_signing"]), not bool(p["is_wildcard"]), str(p["name"])))
    return results


def summarize_device_signing_readiness(
    udid: str,
    identities: list[dict[str, object]],
    profiles: list[dict[str, object]],
) -> dict[str, object]:
    """Summarize offline manual-signing readiness for a physical iOS device without guessing or auto-selecting."""
    verified_certs = [i for i in identities if i.get("team_verified")]
    if not verified_certs:
        return {
            "status": "no_local_cert",
            "wildcard_profiles": [],
            "explicit_profiles_count": 0,
            "revocation_status": "revocation_unknown",
            "note": "No locally verified Apple Development signing certificate (with X.509 Team OU) found in Keychain.",
        }
    if not profiles:
        return {
            "status": "no_local_profiles",
            "wildcard_profiles": [],
            "explicit_profiles_count": 0,
            "revocation_status": "revocation_unknown",
            "note": "No local .mobileprovision files found; import a Development profile covering this device UDID.",
        }

    wildcard_ready: list[dict[str, object]] = []
    explicit_ready_count = 0
    for prof in profiles:
        if prof.get("expired") or prof.get("provisions_all_devices") or not prof.get("get_task_allow"):
            continue
        if not prof.get("matched_identity_sha1s"):
            continue
        if udid not in (prof.get("provisioned_devices") or []):
            continue
        if prof.get("is_wildcard"):
            wildcard_ready.append({
                "uuid": prof["uuid"],
                "name": prof["name"],
                "team_id": prof["team_id"],
                "app_id_prefix": prof["app_id_prefix"],
                "bundle_pattern": prof["bundle_pattern"],
                "expires_at": prof["expires_at"],
                "matched_identity_sha1s": prof["matched_identity_sha1s"],
            })
        else:
            explicit_ready_count += 1

    if wildcard_ready:
        status = "manual_wildcard_ready"
        note = "Local Wildcard Development profile matches this device UDID and a verified Keychain certificate."
    elif explicit_ready_count > 0:
        status = "manual_explicit_only"
        note = "Only explicit-AppID Development profile(s) match this UDID; XCTest runners usually require a Wildcard profile."
    else:
        status = "missing_device_udid"
        note = "Local Development profile(s) exist, but none include this device UDID with a matching local certificate."

    return {
        "status": status,
        "wildcard_profiles": wildcard_ready,
        "explicit_profiles_count": explicit_ready_count,
        "revocation_status": "revocation_unknown",
        "note": note,
    }


def parse_devicectl_devices(doc: dict) -> list[dict]:
    devices: list[dict] = []
    raw_devices = doc.get("result", {}).get("devices", [])
    if not isinstance(raw_devices, list):
        return devices
    for item in raw_devices:
        if not isinstance(item, dict):
            continue
        hw = item.get("hardwareProperties") or {}
        if hw.get("reality") != "physical":
            continue
        udid = str(hw.get("udid") or "").strip()
        if not udid or not IOS_UDID.fullmatch(udid):
            continue
        dp = item.get("deviceProperties") or {}
        conn = item.get("connectionProperties") or {}
        tunnel_state = str(conn.get("tunnelState") or "unavailable").strip()
        pairing_state = str(conn.get("pairingState") or "").strip()
        transport = str(conn.get("transportType") or "").strip()
        name = str(dp.get("name") or hw.get("marketingName") or udid).strip()
        model = str(hw.get("marketingName") or hw.get("productType") or "iOS Device").strip()
        os_version = str(dp.get("osVersionNumber") or "").strip()
        dev_mode = str(dp.get("developerModeStatus") or "unknown").strip()
        ddi = bool(dp.get("ddiServicesAvailable", False))
        connected = tunnel_state == "connected"
        devices.append({
            "serial": udid,
            "identifier": str(item.get("identifier") or udid).strip(),
            "state": "connected" if connected else (tunnel_state or "unavailable"),
            "kind": "physical",
            "device_kind": "ios-physical",
            "platform": "ios",
            "wireless": transport != "wired",
            "transport": transport or "unknown",
            "tunnel_state": tunnel_state,
            "pairing_state": pairing_state,
            "developer_mode": dev_mode,
            "ddi_available": ddi,
            "model": model,
            "os_version": os_version,
            "label": f"{name} ({model}, iOS {os_version})" if os_version else f"{name} ({model})",
            "device_name": name,
            "transport_id": str(item.get("identifier") or ""),
        })
    # Sort connected wired first, then connected wireless, then available/paired
    devices.sort(key=lambda d: (0 if d["state"] == "connected" else 1, 0 if not d["wireless"] else 1, d["label"]))
    return devices


def parse_devicectl_apps(doc: dict) -> tuple[list[dict[str, str]], list[str]]:
    raw_apps = doc.get("result", {}).get("apps", [])
    if not isinstance(raw_apps, list):
        return [], []
    apps: list[dict[str, str]] = []
    wda_runners: list[str] = []
    seen: set[str] = set()
    for item in raw_apps:
        if not isinstance(item, dict):
            continue
        bid = str(item.get("bundleIdentifier") or "").strip()
        if not bid or not IOS_BUNDLE_ID.fullmatch(bid):
            continue
        name = str(item.get("name") or bid).strip()
        if WDA_RUNNER_HINT in bid.lower() or WDA_RUNNER_HINT in name.lower():
            if bid not in wda_runners:
                wda_runners.append(bid)
            continue
        if bid.startswith("com.apple.") or bid.endswith(".xctrunner"):
            continue
        if bid in seen:
            continue
        seen.add(bid)
        bundle_ver = str(item.get("bundleVersion") or "").strip()
        short_ver = str(item.get("version") or "").strip()
        build = bundle_ver if (bundle_ver and IOS_BUILD.fullmatch(bundle_ver)) else (
            short_ver if (short_ver and IOS_BUILD.fullmatch(short_ver)) else "1"
        )
        apps.append({
            "app_id": bid,
            "app_build": build,
            "version": short_ver or build,
            "name": name,
        })
    apps.sort(key=lambda a: (a["name"].lower(), a["app_id"]))
    return apps, sorted(wda_runners)


def list_ios_devices(run_cmd, xcrun_bin: str | None) -> list[dict]:
    if not xcrun_bin:
        return []
    fd, tmp_path = tempfile.mkstemp(prefix="mqa-ios-devices-", suffix=".json")
    os.close(fd)
    try:
        res = run_cmd([xcrun_bin, "devicectl", "list", "devices", "--json-output", tmp_path], timeout=8.0)
        if res.code != 0 or not os.path.isfile(tmp_path):
            return []
        doc = json.loads(Path(tmp_path).read_text(encoding="utf-8", errors="replace"))
        return parse_devicectl_devices(doc)
    except (OSError, ValueError):
        return []
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _parse_sim_runtime_version(runtime_key: str) -> str:
    match = re.search(r"SimRuntime\.iOS-([0-9]+(?:-[0-9]+)*)", runtime_key)
    if not match:
        return ""
    return match.group(1).replace("-", ".")


def parse_simctl_devices(doc: dict) -> list[dict]:
    """Parse `xcrun simctl list devices booted -j` into normalized iOS simulator entries."""
    devices: list[dict] = []
    raw_map = doc.get("devices", {})
    if not isinstance(raw_map, dict):
        return devices
    for runtime_key, items in raw_map.items():
        if not isinstance(items, list):
            continue
        if "iOS" not in str(runtime_key):
            continue
        os_version = _parse_sim_runtime_version(str(runtime_key))
        for item in items:
            if not isinstance(item, dict):
                continue
            if str(item.get("state") or "") != "Booted":
                continue
            if item.get("isAvailable") is False:
                continue
            udid = str(item.get("udid") or "").strip()
            if not udid or not IOS_UDID.fullmatch(udid):
                continue
            name = str(item.get("name") or udid).strip()
            label = f"{name} (Simulator, iOS {os_version})" if os_version else f"{name} (Simulator)"
            devices.append({
                "serial": udid,
                "identifier": udid,
                "state": "connected",
                "kind": "simulator",
                "device_kind": "ios-simulator",
                "platform": "ios",
                "wireless": False,
                "transport": "simulator",
                "tunnel_state": "booted",
                "pairing_state": "simulator",
                "developer_mode": "simulator",
                "ddi_available": True,
                "model": name,
                "os_version": os_version,
                "label": label,
                "device_name": name,
                "transport_id": udid,
            })
    devices.sort(key=lambda d: (d["label"], d["serial"]))
    return devices


def list_ios_simulators(run_cmd, xcrun_bin: str | None) -> list[dict]:
    if not xcrun_bin:
        return []
    try:
        res = run_cmd([xcrun_bin, "simctl", "list", "devices", "booted", "-j"], timeout=8.0)
        if res.code != 0 or not res.stdout.strip():
            return []
        doc = json.loads(res.stdout)
        return parse_simctl_devices(doc)
    except (OSError, ValueError):
        return []


def list_all_ios_devices(run_cmd, xcrun_bin: str | None) -> list[dict]:
    """Discover both physical iOS devices (devicectl) and booted iOS simulators (simctl)."""
    physical = list_ios_devices(run_cmd, xcrun_bin)
    simulators = list_ios_simulators(run_cmd, xcrun_bin)
    seen = {d["serial"] for d in physical}
    merged = list(physical)
    for sim in simulators:
        if sim["serial"] not in seen:
            seen.add(sim["serial"])
            merged.append(sim)
    return merged


def parse_simctl_apps(doc: dict) -> list[dict[str, str]]:
    """Parse JSON-converted output of `xcrun simctl listapps <UDID>`."""
    if not isinstance(doc, dict):
        return []
    apps: list[dict[str, str]] = []
    for bid, info in doc.items():
        if not isinstance(bid, str) or not IOS_BUNDLE_ID.fullmatch(bid):
            continue
        if bid.startswith("com.apple.") or bid.endswith(".xctrunner"):
            continue
        if not isinstance(info, dict):
            continue
        name = str(info.get("CFBundleDisplayName") or info.get("CFBundleName") or bid).strip()
        bundle_ver = str(info.get("CFBundleVersion") or "").strip()
        short_ver = str(info.get("CFBundleShortVersionString") or "").strip()
        build = bundle_ver if (bundle_ver and IOS_BUILD.fullmatch(bundle_ver)) else (
            short_ver if (short_ver and IOS_BUILD.fullmatch(short_ver)) else "1"
        )
        apps.append({
            "app_id": bid,
            "app_build": build,
            "version": short_ver or build,
            "name": name,
        })
    apps.sort(key=lambda a: (a["name"].lower(), a["app_id"]))
    return apps


def list_ios_simulator_apps(run_cmd, xcrun_bin: str | None, udid: str) -> list[dict[str, str]]:
    if not xcrun_bin or not IOS_UDID.fullmatch(udid):
        return []
    plutil = shutil.which("plutil") or "/usr/bin/plutil"
    fd, tmp_path = tempfile.mkstemp(prefix="mqa-sim-apps-", suffix=".plist")
    os.close(fd)
    try:
        res = run_cmd([xcrun_bin, "simctl", "listapps", udid], timeout=10.0)
        if res.code != 0 or not res.stdout.strip():
            return []
        Path(tmp_path).write_text(res.stdout, encoding="utf-8")
        if os.path.isfile(plutil):
            conv = run_cmd([plutil, "-convert", "json", "-o", "-", tmp_path], timeout=5.0)
            if conv.code == 0 and conv.stdout.strip():
                return parse_simctl_apps(json.loads(conv.stdout))
        return []
    except (OSError, ValueError):
        return []
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def check_ios_app_installed(
    run_cmd,
    xcrun_bin: str | None,
    udid: str,
    app_id: str,
    *,
    kind: str = "physical",
) -> dict[str, str] | None:
    """Exact un-truncated lookup for a specific bundle ID on physical iOS or Simulator."""
    if not xcrun_bin or not IOS_UDID.fullmatch(udid) or not IOS_BUNDLE_ID.fullmatch(app_id):
        return None
    if kind == "simulator":
        res = run_cmd([xcrun_bin, "simctl", "get_app_container", udid, app_id, "app"], timeout=6.0)
        if res.code != 0 or not res.stdout.strip():
            return None
        apps = list_ios_simulator_apps(run_cmd, xcrun_bin, udid)
        found = next((a for a in apps if a["app_id"] == app_id), None)
        if found:
            return {**found, "build_verified": True}
        return {"app_id": app_id, "app_build": "", "version": "", "name": app_id, "build_verified": False}
    apps, _ = list_ios_apps(run_cmd, xcrun_bin, udid)
    found = next((a for a in apps if a["app_id"] == app_id), None)
    return ({**found, "build_verified": True} if found else None)


def list_ios_apps(run_cmd, xcrun_bin: str | None, udid: str) -> tuple[list[dict[str, str]], list[str]]:
    if not xcrun_bin or not IOS_UDID.fullmatch(udid):
        return [], []
    fd, tmp_path = tempfile.mkstemp(prefix="mqa-ios-apps-", suffix=".json")
    os.close(fd)
    try:
        res = run_cmd([xcrun_bin, "devicectl", "device", "info", "apps", "--device", udid, "--json-output", tmp_path], timeout=12.0)
        if res.code != 0 or not os.path.isfile(tmp_path):
            return [], []
        doc = json.loads(Path(tmp_path).read_text(encoding="utf-8", errors="replace"))
        return parse_devicectl_apps(doc)
    except (OSError, ValueError):
        return [], []
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def probe_ios_device(
    run_cmd,
    xcrun_bin: str | None,
    device_info: dict,
    target: IosTarget,
    *,
    wda_url: str = "",
    wda_project: str | None = None,
    team_id: str = "",
    xcodebuild_bin: str | None = None,
    wda_probe_fn=check_wda_url,
) -> IosProbeResult:
    observed_build = ""
    drivers_ready = False
    wda_runners: list[str] = []
    ready_url = ""
    udid = str(device_info.get("serial") or "")

    def result(reason: str = "") -> IosProbeResult:
        runtime = target.wire()
        runtime.update(app_build=observed_build, drivers_ready=drivers_ready)
        if reason:
            runtime["probe_reason"] = reason
        return IosProbeResult(runtime=runtime, udid=udid, wda_runners=tuple(wda_runners), wda_ready_url=ready_url)

    if not xcrun_bin:
        return result("engine_unavailable")
    if device_info.get("state") != "connected":
        return result("ios_unpaired")
    if device_info.get("developer_mode") != "enabled":
        return result("ios_dev_mode_disabled")
    if not device_info.get("ddi_available"):
        return result("probe_failed")

    apps, wda_runners = list_ios_apps(run_cmd, xcrun_bin, udid)
    matched = next((a for a in apps if a["app_id"] == target.package), None)
    if matched is None:
        return result("app_missing")
    observed_build = matched["app_build"]
    if observed_build != target.build:
        return result("app_build_mismatch")

    if wda_url and wda_probe_fn(wda_url):
        ready_url = wda_url
        drivers_ready = True
        return result("")

    # Check if local xcodebuild + WebDriverAgent.xcodeproj + signing team can launch WDA on demand
    can_build_wda = bool(xcodebuild_bin and wda_project and team_id)
    if can_build_wda or wda_runners:
        drivers_ready = True
        if not can_build_wda and not wda_url:
            return result("driver_unavailable")
        return result("")

    return result("driver_missing")
