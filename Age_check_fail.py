#!/usr/bin/env python3
import time
import sys
import random
import requests
from urllib.parse import unquote


# =============================================================================
# CONFIGURATION
# =============================================================================
# Admin API endpoints for three ACA-Py agents in the demo:
# - ISSUER: issues credentials (university)
# - HOLDER: receives/stores credentials (student wallet)
# - VERIFIER: requests and verifies proofs (lab door)
ISSUER = "http://localhost:8031"
HOLDER = "http://localhost:8041"
VERIFIER = "http://localhost:8051"

# VON Network webserver used to register a DID to the Indy/Sov ledger.
# This is a convenience component for local demos (von-network).
VON_WEB = "http://localhost:9000"

# Stable DID seed is recommended to keep the issuer DID consistent across runs.
# Indy/Sov seeds must be exactly 32 characters.
ISSUER_SEED = "UniIssuerSeed0000000000000000000"  # 32 chars

# Static demo dataset (students).
STUDENTS = [
    {"id": 1, "first_name": "Jirka", "last_name": "Novak",   "age": 22},
    {"id": 2, "first_name": "Terka", "last_name": "Mala",    "age": 19},
    {"id": 3, "first_name": "Karel", "last_name": "Svoboda", "age": 16},
    {"id": 4, "first_name": "Honza", "last_name": "Dvorak",  "age": 17},
]


# =============================================================================
# HTTP HELPERS
# =============================================================================
def normalize_pres_ex_id(x) -> str:
    """
    Normalize presentation exchange id which may appear URL-encoded or include a path
    depending on transport/logging in some environments.
    """
    s = unquote(str(x)).strip()
    if "/" in s:
        s = s.split("/")[-1]
    return s


def get_public_did(agent_url: str) -> str:
    """
    Read current public DID from agent wallet.
    Public DID is required for writing anoncreds artifacts (schema/cred def) to ledger.
    """
    r = http("GET", f"{agent_url}/wallet/did/public")
    js = must_json(r, "GET /wallet/did/public")
    did = (js.get("result") or {}).get("did")
    if not did:
        raise RuntimeError("Issuer has no Public DID (wallet/did/public returned empty).")
    return did


def endpoint_exists(base_url: str, path: str) -> bool:
    """
    Lightweight probe to see whether an admin endpoint exists (404 => missing).
    Useful when running with different ACA-Py configurations.
    """
    r = http("GET", f"{base_url}{path}")
    return r.status_code != 404


def http(method, url, **kwargs):
    """
    Thin wrapper around requests.request with default timeout.
    All HTTP calls go through here to keep behavior consistent.
    """
    kwargs.setdefault("timeout", 30)
    r = requests.request(method, url, **kwargs)
    return r


def must_json(r: requests.Response, context: str):
    """
    Parse JSON response or raise with a contextual error message.
    Used for all admin API calls that are expected to return JSON.
    """
    if not r.ok:
        raise RuntimeError(f"{context} -> {r.status_code}: {r.text}")
    try:
        return r.json()
    except Exception:
        raise RuntimeError(f"{context} -> expected JSON, got: {r.text[:200]}")


def try_json(r: requests.Response):
    """
    Best-effort JSON parsing: returns None on failure.
    Used for optional diagnostics or endpoints that may return non-JSON on errors.
    """
    try:
        return r.json()
    except Exception:
        return None


# =============================================================================
# AGENT READY CHECK
# =============================================================================
def wait_agent(url):
    """
    Wait until ACA-Py admin API is reachable. This avoids racing the container startup.
    """
    print(f"Check agent {url}...")
    for _ in range(60):
        try:
            r = http("GET", f"{url}/status", timeout=2)
            if r.ok:
                return
        except Exception:
            pass
        time.sleep(1)
    raise RuntimeError(f"Admin API {url} is not reachable")


# =============================================================================
# LEDGER: ENSURE ISSUER PUBLIC DID (AUTOMATED)
# =============================================================================
def ensure_public_did_on_ledger(agent_url: str) -> str:
    """
    Ensure the agent has a Public DID that is written to the ledger.

    Flow:
      1) Check if public DID already exists.
      2) Create deterministic DID from stable seed.
      3) Register DID on ledger via VON /register (TRUST_ANCHOR).
      4) Set DID as agent's public DID.

    Note:
    - In typical production, DID onboarding is handled by governance/onboarding flows.
    - For local demo, VON provides a simplified registration endpoint.
    """
    # 1) Check if public DID already exists
    r = http("GET", f"{agent_url}/wallet/did/public")
    if r.ok:
        js = try_json(r) or {}
        if js.get("result") and js["result"].get("did"):
            did = js["result"]["did"]
            print(f"Issuer already has Public DID: {did}")
            return did

    print("Issuer has NO Public DID. Creating deterministic DID from seed...")

    # 2) Create DID from stable seed so it can be registered deterministically
    r_create = http("POST", f"{agent_url}/wallet/did/create", json={"seed": ISSUER_SEED})
    js_create = must_json(r_create, "POST /wallet/did/create")

    did = js_create.get("result", {}).get("did")
    verkey = js_create.get("result", {}).get("verkey")
    if not did:
        raise RuntimeError(f"Unexpected DID create response: {js_create}")

    # 'verkey' is currently not used further in this demo, but kept for debugging/logs.
    print(f"Created DID: {did}")

    # 3) Register DID to ledger via VON webserver
    # VON webserver provides POST /register with seed/role/alias
    print("Registering DID to ledger via VON webserver /register ...")
    r_reg = http("POST", f"{VON_WEB}/register", json={"seed": ISSUER_SEED, "role": "TRUST_ANCHOR", "alias": "Issuer"})
    if not r_reg.ok:
        # Some setups may return errors if already registered; treat that as non-fatal
        print(f"Warning: VON /register returned {r_reg.status_code}: {r_reg.text.strip()}")

    # 4) Set public DID (requires DID to exist on ledger; after /register it should work)
    r_pub = http("POST", f"{agent_url}/wallet/did/public", params={"did": did})
    if not r_pub.ok:
        raise RuntimeError(
            f"Failed to set Public DID (not on ledger?): {r_pub.status_code}: {r_pub.text}\n"
            f"Your DID was: {did}\n"
            f"Check VON webserver at {VON_WEB} and ensure von-network is running."
        )

    print("Public DID set successfully.")
    return did


# =============================================================================
# CONNECTIONS
# =============================================================================
def create_connection(inviter_url, invitee_url):
    """
    Create a DIDComm connection using:
      - inviter: create-invitation
      - invitee: receive-invitation

    The implementation avoids explicit accept endpoints and waits until
    the invitee connection becomes usable.

    Returns:
      (conn_id_inviter, conn_id_invitee)
    """
    inv_r = http("POST", f"{inviter_url}/connections/create-invitation", json={"auto_accept": True})
    inv = must_json(inv_r, "POST /connections/create-invitation")

    invitation = inv.get("invitation")
    if not invitation:
        raise RuntimeError(f"Bad invitation response: {inv}")

    rx_r = http("POST", f"{invitee_url}/connections/receive-invitation", json=invitation)
    rx = must_json(rx_r, "POST /connections/receive-invitation")
    conn_id_invitee = rx.get("connection_id")
    if not conn_id_invitee:
        raise RuntimeError(f"Bad receive-invitation response: {rx}")

    # Invitation recipient key is used to match the corresponding inviter-side record.
    recipient_key = invitation.get("recipientKeys", [None])[0]

    # Wait for invitee side to become usable (DIDs present / active state).
    for _ in range(120):
        st_r = http("GET", f"{invitee_url}/connections/{conn_id_invitee}")
        if st_r.ok:
            st = try_json(st_r) or {}
            if _conn_usable(st):
                break
        time.sleep(0.5)

    # Find inviter conn_id by invitation_key. This is more reliable than "pick last".
    conn_id_inviter = None
    l_r = http("GET", f"{inviter_url}/connections")
    l = must_json(l_r, "GET /connections")
    for c in l.get("results", []):
        if recipient_key and c.get("invitation_key") == recipient_key:
            conn_id_inviter = c.get("connection_id")
            break

    # Fallback: pick any usable connection (acceptable in demo environment only).
    if not conn_id_inviter:
        for c in l.get("results", []):
            if _conn_usable(c):
                conn_id_inviter = c.get("connection_id")
                break

    if not conn_id_inviter:
        raise RuntimeError("Could not find inviter connection_id")

    return conn_id_inviter, conn_id_invitee


def _conn_usable(rec):
    """
    Connection readiness heuristic.
    ACA-Py states can differ depending on protocol versions/configuration.
    """
    st = (rec.get("state") or "").lower()
    rfc23 = (rec.get("rfc23_state") or "").lower()
    if rec.get("my_did") and rec.get("their_did"):
        return True
    if st in ("active", "response", "completed"):
        return True
    if rfc23 in ("completed", "response-sent", "response-received", "done"):
        return True
    return False


# =============================================================================
# LEDGER OBJECTS: SCHEMA + CREDENTIAL DEFINITION (ANONCREDS)
# =============================================================================
def write_schema_and_creddef(issuer_admin):
    """
    Write AnonCreds schema and credential definition.

    Notes:
    - Some deployments do not expose legacy Indy endpoints (e.g., /schemas).
      This implementation uses modern anoncreds endpoints:
        - POST /anoncreds/schema
        - POST /anoncreds/credential-definition
    - A random patch version is used to avoid "already exists" conflicts on ledger.
    """
    print("\n--- Ledger preparation (Schema + Credential Definition) ---")

    random_ver = f"1.0.{random.randint(1000, 99999)}"
    print(f"Writing schema 'StudentCard' (version {random_ver}) ...")

    # Issuer DID must be public and registered to ledger.
    issuer_did = get_public_did(issuer_admin)

    schema_payload = {
        "schema": {
            "issuerId": issuer_did,                  # MUST reference issuer public DID
            "name": "StudentCard",
            "version": random_ver,
            "attrNames": ["first_name", "last_name", "age"]
        }
    }

    r_schema = http("POST", f"{issuer_admin}/anoncreds/schema", json=schema_payload)

    # Provide actionable diagnostics on 500-class responses (often misconfigured issuerId/DID).
    if not r_schema.ok:
        raise RuntimeError(
            f"POST /anoncreds/schema -> {r_schema.status_code}: {r_schema.text}\n"
            f"Sent issuerId={issuer_did}"
        )

    sres = must_json(r_schema, "POST /anoncreds/schema")
    schema_state = sres.get("schema_state") or {}
    schema_id = schema_state.get("schema_id")
    if not schema_id:
        raise RuntimeError(f"Anoncreds schema did not return schema_id: {sres}")

    print("Writing Credential Definition ...")

    cdef_payload = {
        "credential_definition": {
            "issuerId": issuer_did,                  # MUST reference issuer public DID
            "schemaId": schema_id,
            "tag": "default"
        },
        "options": {
            "support_revocation": False
        }
    }

    r_cd = http("POST", f"{issuer_admin}/anoncreds/credential-definition", json=cdef_payload)
    if not r_cd.ok:
        raise RuntimeError(f"POST /anoncreds/credential-definition -> {r_cd.status_code}: {r_cd.text}")

    cres = must_json(r_cd, "POST /anoncreds/credential-definition")
    cd_state = cres.get("credential_definition_state") or {}
    cred_def_id = cd_state.get("credential_definition_id")
    if not cred_def_id:
        raise RuntimeError(f"Anoncreds cred def did not return id: {cres}")

    print(f"Done. Schema ID: {schema_id}")
    print(f"Done. CredDef ID: {cred_def_id}\n")
    return schema_id, cred_def_id


# =============================================================================
# ISSUE CREDENTIAL 2.0
# =============================================================================
def issue_credential(issuer_admin, holder_admin, issuer_conn_id, holder_conn_id, cred_def_id, student):
    """
    Issue Credential v2.0 using Indy format.

    The offer includes:
      - credential_preview (attributes)
      - filter.indy.cred_def_id (points to the ledger cred def)

    The flow is then driven until completion (holder stores credential).
    """
    print(f"Issuing credential to: {student['first_name']} (Age: {student['age']})...")

    offer = {
        "connection_id": issuer_conn_id,
        "auto_remove": False,
        "credential_preview": {
            "@type": "issue-credential/2.0/credential-preview",
            "attributes": [
                {"name": "first_name", "value": student["first_name"]},
                {"name": "last_name", "value": student["last_name"]},
                {"name": "age", "value": str(student["age"])},
            ],
        },
        "filter": {
            "indy": {
                "cred_def_id": cred_def_id
            }
        }
    }

    r_send = http("POST", f"{issuer_admin}/issue-credential-2.0/send", json=offer)
    ex = must_json(r_send, "POST /issue-credential-2.0/send")

    # ACA-Py sometimes wraps the exchange record in "cred_ex_record".
    issuer_cred_ex_id = ex.get("cred_ex_id") or (ex.get("cred_ex_record") or {}).get("cred_ex_id")
    if not issuer_cred_ex_id:
        raise RuntimeError(f"Missing cred_ex_id in send response: {ex}")

    return wait_credential_done(issuer_admin, holder_admin, issuer_cred_ex_id, holder_conn_id)


def wait_credential_done(issuer_admin, holder_admin, issuer_cred_ex_id, holder_conn_id, timeout_s=180):
    """
    Wait for issue-credential-2.0 to reach completion.

    Practical considerations:
    - ACA-Py may return issuer record wrapped in {"cred_ex_record": {...}}.
    - Holder exchange record may be auto-removed after completion.
    - For this demo, issuer 'done' is sufficient to treat the exchange as complete.
    """
    deadline = time.time() + timeout_s
    last_log = 0

    # Try to capture thread_id for cross-agent correlation (optional).
    thread_id = None
    try:
        r0 = http("GET", f"{issuer_admin}/issue-credential-2.0/records/{issuer_cred_ex_id}")
        if r0.ok:
            js0 = try_json(r0) or {}
            i0 = js0.get("cred_ex_record") or js0
            thread_id = i0.get("thread_id")
    except Exception:
        pass

    holder_cred_ex_id = None
    last_istate = ""
    last_hstate = "unknown"

    while time.time() < deadline:
        # --- Issuer record (may be wrapped) ---
        irec_wrap = must_json(
            http("GET", f"{issuer_admin}/issue-credential-2.0/records/{issuer_cred_ex_id}"),
            "GET issuer issue-credential record"
        )
        irec = irec_wrap.get("cred_ex_record") or irec_wrap
        istate = (irec.get("state") or "").strip()

        # If issuer is done, stop waiting. Holder record may already be removed.
        if istate == "done":
            print("   Credential exchange completed (issuer done).")
            return issuer_cred_ex_id

        # --- Locate holder exchange record ---
        # Prefer matching by thread_id; fallback to newest record on the connection.
        if holder_cred_ex_id is None:
            hlist = must_json(
                http("GET", f"{holder_admin}/issue-credential-2.0/records"),
                "GET holder issue-credential records"
            )
            results = hlist.get("results", []) if isinstance(hlist, dict) else []

            if thread_id:
                for r in results:
                    if r.get("thread_id") == thread_id:
                        holder_cred_ex_id = r.get("cred_ex_id")
                        break

            if holder_cred_ex_id is None:
                candidates = [r for r in results if r.get("connection_id") == holder_conn_id]
                if candidates:
                    holder_cred_ex_id = candidates[-1].get("cred_ex_id")
                elif results:
                    holder_cred_ex_id = results[-1].get("cred_ex_id")

        # --- Drive the protocol (best-effort deterministic progression) ---
        hstate = "unknown"
        if holder_cred_ex_id:
            r_hrec = http("GET", f"{holder_admin}/issue-credential-2.0/records/{holder_cred_ex_id}")
            if r_hrec.ok:
                hrec_wrap = try_json(r_hrec) or {}
                hrec = hrec_wrap.get("cred_ex_record") or hrec_wrap
                hstate = (hrec.get("state") or "").strip()

                # Move forward only when the local state indicates the next required action.
                if hstate == "offer-received":
                    http("POST", f"{holder_admin}/issue-credential-2.0/records/{holder_cred_ex_id}/send-request", json={})
                if istate == "request-received":
                    http("POST", f"{issuer_admin}/issue-credential-2.0/records/{issuer_cred_ex_id}/issue", json={})
                if hstate == "credential-received":
                    http("POST", f"{holder_admin}/issue-credential-2.0/records/{holder_cred_ex_id}/store", json={})

                # Holder done is also sufficient for completion.
                if hstate == "done":
                    print("   Credential exchange completed (holder done).")
                    return issuer_cred_ex_id
            else:
                # Holder record may have been auto-removed after completion.
                holder_cred_ex_id = None
                hstate = "auto-removed"

        # --- Periodic progress logging ---
        if int(time.time()) - last_log >= 5:
            last_log = int(time.time())
            last_istate, last_hstate = istate, hstate
            print(f"   [issue-cred] issuer_state={istate} holder_state={hstate}")

        time.sleep(1)

    raise RuntimeError(
        "Credential issuance did not complete in time.\n"
        f"Last states: issuer_state={last_istate} holder_state={last_hstate}"
    )


# =============================================================================
# PRESENT PROOF 2.0 (VERIFICATION)
# =============================================================================
def request_proof(verifier_admin, holder_admin, verifier_conn_id, holder_conn_id, cred_def_id):
    """
    Send a present-proof-2.0 request.

    The request asks to reveal attribute "age" and restricts matches to the given cred_def_id.
    Returns:
      (verified_bool, pres_ex_id)
    """
    print("Sending proof request (Laboratory Access - Age Check)...")

    indy_req = {
        "name": "Laboratory Access",
        "version": "1.0",
        "requested_attributes": {
            "attr1_referent": {
                "name": "age",
                # Restrict to the issuer's credential definition for stable matching.
                "restrictions": [{"cred_def_id": cred_def_id}],
            }
        },
        "requested_predicates": {},
    }

    req = {
        "connection_id": verifier_conn_id,
        "comment": "Age check",
        # Keep exchange records for debugging and post-mortem analysis.
        "auto_remove": False,
        # Some ACA-Py builds expect both "presentation_request" and "by_format".
        "presentation_request": {"indy": indy_req},
        "by_format": {"pres_request": {"indy": indy_req}},
    }

    r_send = http("POST", f"{verifier_admin}/present-proof-2.0/send-request", json=req)

    if not r_send.ok:
        raise RuntimeError(
            f"POST /present-proof-2.0/send-request -> {r_send.status_code}: {r_send.text}"
        )

    pres_wrap = must_json(r_send, "POST /present-proof-2.0/send-request")
    pres_rec = pres_wrap.get("pres_ex_record") or pres_wrap

    # ACA-Py may return pres_ex_id at top-level or inside pres_ex_record.
    pres_ex_id = pres_rec.get("pres_ex_id") or pres_wrap.get("pres_ex_id")
    if not pres_ex_id:
        raise RuntimeError(
            "send-request succeeded but no pres_ex_id was returned.\n"
            f"Response: {pres_wrap}"
        )

    pres_ex_id = normalize_pres_ex_id(pres_ex_id)

    # Sanity check: record should exist immediately after creation.
    r_chk = http("GET", f"{verifier_admin}/present-proof-2.0/records/{pres_ex_id}")
    if r_chk.status_code == 404:
        # Recovery strategy: list all records and pick the newest for this connection.
        r_list = http("GET", f"{verifier_admin}/present-proof-2.0/records")
        if r_list.ok:
            js = try_json(r_list) or {}
            results = js.get("results", [])
            recovered = None
            for item in reversed(results):
                if item.get("connection_id") == verifier_conn_id and item.get("pres_ex_id"):
                    recovered = normalize_pres_ex_id(item["pres_ex_id"])
                    break

            if recovered:
                pres_ex_id = recovered
            else:
                raise RuntimeError(
                    "Verifier proof record not found right after creation (no matching record for verifier_conn_id).\n"
                    f"pres_ex_id={pres_ex_id}\n"
                    f"verifier_conn_id={verifier_conn_id}\n"
                    f"records_list={r_list.text[:1500]}\n"
                    f"raw_response={pres_wrap}"
                )
        else:
            raise RuntimeError(
                "Verifier proof record not found right after creation and records list failed.\n"
                f"pres_ex_id={pres_ex_id}\n"
                f"list_status={r_list.status_code} body={r_list.text[:1000]}\n"
                f"raw_response={pres_wrap}"
            )
    elif not r_chk.ok:
        raise RuntimeError(
            f"Verifier record check failed -> {r_chk.status_code}: {r_chk.text}"
        )

    return wait_proof_done(
        verifier_admin,
        holder_admin,
        pres_ex_id,
        verifier_conn_id,
        holder_conn_id,
    )


def wait_proof_done(verifier_admin, holder_admin, verifier_pres_ex_id, verifier_conn_id, holder_conn_id, timeout_s=180):
    """
    Wait for present-proof-2.0 protocol completion.

    If auto-present is disabled, this function drives the interaction:
      - holder selects credential to satisfy request
      - holder sends presentation
      - verifier verifies presentation

    Returns:
      (verified_bool, verifier_pres_ex_id)
    """
    verifier_pres_ex_id = normalize_pres_ex_id(verifier_pres_ex_id)

    def get_verifier_record_by_id(pres_ex_id):
        """
        Read verifier-side proof exchange record (handles possible wrapped responses).
        """
        pres_ex_id = normalize_pres_ex_id(pres_ex_id)
        r = http("GET", f"{verifier_admin}/present-proof-2.0/records/{pres_ex_id}")
        if not r.ok:
            return None, r
        js = try_json(r) or {}
        rec = js.get("pres_ex_record") or js
        return rec, r

    def find_verifier_record_id_by_conn(conn_id):
        """
        Fallback: scan verifier records and return the most recent one for a given connection.
        """
        r = http("GET", f"{verifier_admin}/present-proof-2.0/records")
        if not r.ok:
            return None
        js = try_json(r) or {}
        results = js.get("results", [])
        for item in reversed(results):
            if item.get("connection_id") == conn_id and item.get("pres_ex_id"):
                return normalize_pres_ex_id(item["pres_ex_id"])
        return None

    deadline = time.time() + timeout_s
    last_log = 0
    holder_pres_ex_id = None

    while time.time() < deadline:
        vrec, r_v = get_verifier_record_by_id(verifier_pres_ex_id)

        # If verifier record disappeared / id mismatch, try to recover it by listing.
        if vrec is None and r_v.status_code == 404:
            recovered = find_verifier_record_id_by_conn(verifier_conn_id)
            if recovered:
                verifier_pres_ex_id = recovered
                vrec, r_v = get_verifier_record_by_id(verifier_pres_ex_id)

        if vrec is None:
            raise RuntimeError(f"GET verifier proof record -> {r_v.status_code}: {r_v.text}")

        vstate = (vrec.get("state") or "").strip()

        # Locate holder proof record (if exists).
        # Holder may have multiple records; prefer the newest on this connection.
        hstate = "unknown"
        if holder_pres_ex_id is None:
            hlist = must_json(
                http("GET", f"{holder_admin}/present-proof-2.0/records"),
                "GET holder proof records",
            )
            results = hlist.get("results", []) if isinstance(hlist, dict) else []
            candidates = [r for r in results if r.get("connection_id") == holder_conn_id]
            if candidates:
                holder_pres_ex_id = normalize_pres_ex_id(candidates[-1].get("pres_ex_id"))
            elif results:
                holder_pres_ex_id = normalize_pres_ex_id(results[-1].get("pres_ex_id"))

        # Drive holder side if needed.
        if holder_pres_ex_id:
            hrec_wrap = must_json(
                http("GET", f"{holder_admin}/present-proof-2.0/records/{holder_pres_ex_id}"),
                "GET holder proof record",
            )
            hrec = hrec_wrap.get("pres_ex_record") or hrec_wrap
            hstate = (hrec.get("state") or "").strip()

            # When request arrives to holder, select a credential and build presentation spec.
            if hstate == "request-received":
                creds = must_json(
                    http("GET", f"{holder_admin}/present-proof-2.0/records/{holder_pres_ex_id}/credentials"),
                    "GET holder proof credentials",
                )

                # Pick first available credential referent (demo shortcut).
                cred_id = None
                if isinstance(creds, list):
                    for c in creds:
                        info = c.get("cred_info") or {}
                        if info.get("referent"):
                            cred_id = info["referent"]
                            break

                if not cred_id:
                    raise RuntimeError("No credential available to satisfy proof request.")

                # Extract indy presentation request (prefer holder record, fallback to verifier record).
                indy_req = ((hrec.get("by_format") or {}).get("pres_request") or {}).get("indy")
                if not indy_req:
                    indy_req = ((vrec.get("by_format") or {}).get("pres_request") or {}).get("indy")
                if not indy_req:
                    raise RuntimeError("Cannot read indy presentation request.")

                pres_spec = {
                    # Keep exchange records for debugging.
                    "auto_remove": False,
                    "presentation": {
                        "indy": {
                            "requested_attributes": {},
                            "requested_predicates": {},
                            "self_attested_attributes": {},
                        }
                    }
                }

                # For each requested attribute referent, reveal it from the selected credential.
                for ref in (indy_req.get("requested_attributes") or {}).keys():
                    pres_spec["presentation"]["indy"]["requested_attributes"][ref] = {
                        "cred_id": cred_id,
                        "revealed": True,
                    }

                # Predicates (unused in this demo) would be satisfied similarly.
                for ref in (indy_req.get("requested_predicates") or {}).keys():
                    pres_spec["presentation"]["indy"]["requested_predicates"][ref] = {"cred_id": cred_id}

                http(
                    "POST",
                    f"{holder_admin}/present-proof-2.0/records/{holder_pres_ex_id}/send-presentation",
                    json=pres_spec,
                )

        # Verifier completion: read the "verified" flag.
        if vstate == "done":
            vfinal, _ = get_verifier_record_by_id(verifier_pres_ex_id)
            verified = (vfinal or {}).get("verified")
            ok = (verified is True) or (str(verified).lower() == "true")
            return ok, verifier_pres_ex_id

        # Periodic progress logging.
        if int(time.time()) - last_log >= 5:
            last_log = int(time.time())
            print(f"   [proof] verifier_state={vstate} holder_state={hstate}")

        time.sleep(1)

    raise RuntimeError("Proof protocol did not complete in time.")


# =============================================================================
# DEMO UI (CLI)
# =============================================================================
def print_students():
    """
    Display available demo students and expected access decision based on age >= 18.
    """
    print("\n--- STUDENTS ---")
    print(f"{'ID':<5} {'Name':<20} {'Age':<5} {'Expected (18+)'}")
    print("-" * 55)
    for s in STUDENTS:
        access_txt = "ALLOW" if s["age"] >= 18 else "DENY"
        name = f"{s['first_name']} {s['last_name']}"
        print(f"{s['id']:<5} {name:<20} {s['age']:<5} {access_txt}")
    print("-" * 55)
    print("")


def run_demo_scenario(schema_id, cred_def_id):
    """
    Execute full demo scenario:
      1) Create Issuer <-> Holder connection
      2) Issue StudentCard credential
      3) Create Verifier <-> Holder connection
      4) Request proof of age and print result
    """
    print_students()
    try:
        choice = int(input("Select student ID (1-4): ").strip())
        student = next((s for s in STUDENTS if s["id"] == choice), None)
        if not student:
            print("Invalid ID.")
            return
    except ValueError:
        print("Invalid input.")
        return

    print(f"\n--- RUNNING SCENARIO FOR: {student['first_name']} {student['last_name']} ---")

    # 1) Issuer <-> Holder
    print("1) Creating connection: University (Issuer) <-> Student (Holder)")
    issuer_conn, holder_conn_for_issuer = create_connection(ISSUER, HOLDER)
    print("   Connection created.")

    print("2) University issues StudentCard credential ...")
    issue_credential(ISSUER, HOLDER, issuer_conn, holder_conn_for_issuer, cred_def_id, student)
    print("   -> Credential stored in the holder wallet.\n")

    # 2) Verifier <-> Holder
    print("3) Creating connection: Lab Door (Verifier) <-> Student (Holder)")
    verifier_conn, holder_conn_for_verifier = create_connection(VERIFIER, HOLDER)
    print("   Connection created.")

    print("4) Lab requests proof of age ...")
    verified, _ = request_proof(VERIFIER, HOLDER, verifier_conn, holder_conn_for_verifier, cred_def_id)

    if verified:
        print("\n[RESULT] Proof verified. ---> ACCESS GRANTED")
    else:
        print("\n[RESULT] Proof NOT verified. ---> ACCESS DENIED")

    print("\n--- End of scenario ---\n")


def main():
    """
    Entry point:
      - wait for all agents
      - ensure issuer public DID is on ledger
      - write schema + cred def once per run
      - run simple CLI menu loop
    """
    print("Starting system, waiting for agents...")
    for u in (ISSUER, HOLDER, VERIFIER):
        wait_agent(u)
    print("Agents are running.")

    # Ensure issuer has a public DID posted to ledger (automated via VON /register)
    ensure_public_did_on_ledger(ISSUER)

    # Create schema + cred def once per run
    schema_id, cred_def_id = write_schema_and_creddef(ISSUER)

    while True:
        print("=== MAIN MENU ===")
        print("1) Show students")
        print("2) Run Demo (Proof of Concept)")
        print("3) Exit")

        choice = input("Your choice: ").strip()

        if choice == "1":
            print_students()
        elif choice == "2":
            run_demo_scenario(schema_id, cred_def_id)
        elif choice == "3":
            print("Exiting...")
            sys.exit(0)
        else:
            print("Invalid choice. Try again.")


if __name__ == "__main__":
    main()
