from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
import math
import re
from datetime import datetime, timezone

app = FastAPI()

SAFE_INT_MAX = 9007199254740991

TIMESTAMP_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}"
    r"(?:\.\d{1,3})?"
    r"(?:Z|[+-]\d{2}:\d{2})$"
)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=400,
        content={"error": "INVALID_INPUT"}
    )


def invalid_input():
    return JSONResponse(
        status_code=400,
        content={"error": "INVALID_INPUT"}
    )


def is_safe_int(x):
    return (
        isinstance(x, int)
        and not isinstance(x, bool)
        and 0 <= x <= SAFE_INT_MAX
    )


def is_finite_number(x):
    return (
        isinstance(x, (int, float))
        and not isinstance(x, bool)
        and math.isfinite(float(x))
    )


def valid_unit_float(x):
    return is_finite_number(x) and 0 <= float(x) <= 1


def parse_timestamp(value):
    if not isinstance(value, str):
        return None

    if not TIMESTAMP_RE.fullmatch(value):
        return None

    try:
        normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
        dt = datetime.fromisoformat(normalized)

        if dt.tzinfo is None:
            return None

        return dt.astimezone(timezone.utc)

    except Exception:
        return None


def canonical_version(v):
    if not isinstance(v, str):
        return False

    if not re.fullmatch(r"[1-9]\d*", v):
        return False

    try:
        n = int(v)
    except Exception:
        return False

    return 1 <= n <= SAFE_INT_MAX and str(n) == v


def add_failure(failures, version, code):
    failures.setdefault(version, set()).add(code)


@app.post("/promote")
async def promote(request: Request):
    # ---------------------------------------------------------
    # Parse JSON body
    # ---------------------------------------------------------
    try:
        payload = await request.json()
    except Exception:
        return invalid_input()

    if not isinstance(payload, dict):
        return invalid_input()

    # ---------------------------------------------------------
    # Required top-level fields
    # ---------------------------------------------------------
    if "asOf" not in payload:
        return invalid_input()

    if "championVersion" not in payload:
        return invalid_input()

    if "policy" not in payload:
        return invalid_input()

    if "versions" not in payload:
        return invalid_input()

    as_of_raw = payload["asOf"]
    champion = payload["championVersion"]
    policy = payload["policy"]
    versions = payload["versions"]

    # Explicitly required input validation
    if not isinstance(champion, str):
        return invalid_input()

    if not isinstance(versions, list):
        return invalid_input()

    if not isinstance(policy, dict):
        return invalid_input()

    as_of = parse_timestamp(as_of_raw)

    # Invalid asOf is an input-level failure
    if as_of is None:
        return invalid_input()

    # ---------------------------------------------------------
    # Validate policy
    # ---------------------------------------------------------
    policy_valid = True

    required_policy = [
        "datasetDigest",
        "schemaDigest",
        "maxAgeSeconds",
        "accuracyFloor",
        "requiredSlices",
        "maxLatencyMs",
        "maxSizeBytes",
        "minImprovement",
    ]

    for key in required_policy:
        if key not in policy:
            policy_valid = False

    dataset_digest = policy.get("datasetDigest")
    schema_digest = policy.get("schemaDigest")

    if not isinstance(dataset_digest, str) or dataset_digest == "":
        policy_valid = False

    if not isinstance(schema_digest, str) or schema_digest == "":
        policy_valid = False

    max_age = policy.get("maxAgeSeconds")
    if not is_safe_int(max_age):
        policy_valid = False

    max_latency = policy.get("maxLatencyMs")
    if not is_safe_int(max_latency):
        policy_valid = False

    max_size = policy.get("maxSizeBytes")
    if not is_safe_int(max_size):
        policy_valid = False

    accuracy_floor = policy.get("accuracyFloor")
    if not valid_unit_float(accuracy_floor):
        policy_valid = False

    min_improvement = policy.get("minImprovement")
    if not valid_unit_float(min_improvement):
        policy_valid = False

    required_slices = policy.get("requiredSlices")

    if not isinstance(required_slices, dict):
        policy_valid = False
    else:
        for name, floor in required_slices.items():
            if not isinstance(name, str):
                policy_valid = False
                continue

            if not valid_unit_float(floor):
                policy_valid = False

    # ---------------------------------------------------------
    # Process versions
    # ---------------------------------------------------------
    failed = {}
    valid_entries = []

    # First pass: identify invalid and duplicate versions.
    occurrences = {}

    for item in versions:
        if not isinstance(item, dict):
            # No valid version identifier exists.
            failed.setdefault("", set()).add("INVALID_VERSION")
            continue

        version = item.get("version")

        if not canonical_version(version):
            key = version if isinstance(version, str) else ""
            add_failure(failed, key, "INVALID_VERSION")
            continue

        occurrences.setdefault(version, []).append(item)

    # Mark every occurrence of duplicates.
    duplicate_versions = {
        v for v, items in occurrences.items() if len(items) > 1
    }

    for v in duplicate_versions:
        add_failure(failed, v, "DUPLICATE_VERSION")

    # Only unique, canonical versions reach lookup/eligibility logic.
    for version, items in occurrences.items():

        if version in duplicate_versions:
            continue

        item = items[0]

        # -----------------------------------------------------
        # Invalid policy applies to each version.
        # -----------------------------------------------------
        if not policy_valid:
            add_failure(failed, version, "INVALID_POLICY")
            continue

        # -----------------------------------------------------
        # Evaluation must exist
        # -----------------------------------------------------
        evaluation = item.get("evaluation")

        if not isinstance(evaluation, dict):
            add_failure(failed, version, "MISSING_EVALUATION")
            continue

        # -----------------------------------------------------
        # Required evaluation fields
        # -----------------------------------------------------
        created_raw = evaluation.get("createdAt")
        artifact_eval = evaluation.get("artifactDigest")
        dataset_eval = evaluation.get("datasetDigest")
        schema_eval = evaluation.get("schemaDigest")
        accuracy = evaluation.get("accuracy")
        latency = evaluation.get("latencyMs")
        size = evaluation.get("sizeBytes")

        created = parse_timestamp(created_raw)

        # Invalid timestamp
        if created is None:
            add_failure(failed, version, "INVALID_TIMESTAMP")

        # Numeric validity
        numeric_bad = False

        if not is_finite_number(accuracy):
            numeric_bad = True

        if not is_finite_number(latency):
            numeric_bad = True

        if not is_safe_int(size):
            numeric_bad = True

        if numeric_bad:
            add_failure(failed, version, "NON_FINITE")

        # Metric ranges
        if is_finite_number(accuracy):
            if not (0 <= float(accuracy) <= 1):
                add_failure(failed, version, "METRIC_RANGE")

        if is_finite_number(latency):
            if float(latency) < 0:
                add_failure(failed, version, "METRIC_RANGE")

        if is_safe_int(size):
            if size < 0:
                add_failure(failed, version, "METRIC_RANGE")

        # -----------------------------------------------------
        # Timestamp gates
        # -----------------------------------------------------
        if created is not None:
            if created > as_of:
                add_failure(failed, version, "FUTURE_EVALUATION")
            else:
                age = (as_of - created).total_seconds()

                if age > max_age:
                    add_failure(failed, version, "STALE_EVALUATION")

        # -----------------------------------------------------
        # Artifact lineage
        # -----------------------------------------------------
        registered_artifact = item.get("artifactDigest")

        if not isinstance(registered_artifact, str):
            add_failure(failed, version, "ARTIFACT_MISMATCH")
        elif artifact_eval != registered_artifact:
            add_failure(failed, version, "ARTIFACT_MISMATCH")

        if dataset_eval != dataset_digest:
            add_failure(failed, version, "DATASET_MISMATCH")

        if schema_eval != schema_digest:
            add_failure(failed, version, "SCHEMA_MISMATCH")

        # -----------------------------------------------------
        # Aggregate gates
        # -----------------------------------------------------
        if is_finite_number(accuracy):
            if float(accuracy) < float(accuracy_floor):
                add_failure(failed, version, "ACCURACY_FLOOR")

        if is_finite_number(latency):
            if float(latency) > float(max_latency):
                add_failure(failed, version, "LATENCY_LIMIT")

        if is_safe_int(size):
            if size > max_size:
                add_failure(failed, version, "SIZE_LIMIT")

        # -----------------------------------------------------
        # Slice gates
        # -----------------------------------------------------
        slices = evaluation.get("slices")

        if not isinstance(slices, dict):
            for slice_name in required_slices:
                add_failure(
                    failed,
                    version,
                    f"MISSING_SLICE:{slice_name}"
                )
        else:
            for slice_name, floor in required_slices.items():

                if slice_name not in slices:
                    add_failure(
                        failed,
                        version,
                        f"MISSING_SLICE:{slice_name}"
                    )
                    continue

                value = slices[slice_name]

                if not is_finite_number(value):
                    add_failure(
                        failed,
                        version,
                        f"SLICE_RANGE:{slice_name}"
                    )
                    continue

                if not (0 <= float(value) <= 1):
                    add_failure(
                        failed,
                        version,
                        f"SLICE_RANGE:{slice_name}"
                    )
                    continue

                if float(value) < float(floor):
                    add_failure(
                        failed,
                        version,
                        f"SLICE_FLOOR:{slice_name}"
                    )

        # -----------------------------------------------------
        # Candidate eligibility
        # -----------------------------------------------------
        if version not in failed:
            valid_entries.append(item)

    # ---------------------------------------------------------
    # Convert failure sets to sorted unique UTF-8 codes
    # ---------------------------------------------------------
    failed_gates = {}

    for version, codes in failed.items():
        failed_gates[version] = sorted(
            list(set(codes)),
            key=lambda x: x.encode("utf-8")
        )

    # ---------------------------------------------------------
    # Champion must be a unique canonical listed version
    # ---------------------------------------------------------
    champion_valid = (
        canonical_version(champion)
        and champion in occurrences
        and len(occurrences[champion]) == 1
    )

    # A duplicate or invalid champion can never provide valid evidence.
    if not champion_valid:
        response = {
            "action": "block",
            "championVersion": champion,
            "selectedVersion": None,
            "eligibleVersions": sorted(
                [x for x in occurrences if x not in duplicate_versions],
                key=lambda x: int(x)
            ),
            "failedGates": failed_gates,
            "aliasMutation": None,
            "evidence": None,
        }
        return response

    # ---------------------------------------------------------
    # Champion evidence must be eligible
    # ---------------------------------------------------------
    champion_entry = None

    for entry in valid_entries:
        if entry.get("version") == champion:
            champion_entry = entry
            break

    if champion_entry is None:
        response = {
            "action": "block",
            "championVersion": champion,
            "selectedVersion": None,
            "eligibleVersions": sorted(
                [x.get("version") for x in valid_entries],
                key=lambda x: int(x)
            ),
            "failedGates": failed_gates,
            "aliasMutation": None,
            "evidence": None,
        }
        return response

    # ---------------------------------------------------------
    # Rank eligible versions
    # accuracy DESC
    # latency ASC
    # size ASC
    # version numeric ASC
    # ---------------------------------------------------------
    valid_entries.sort(
        key=lambda x: (
            -float(x["evaluation"]["accuracy"]),
            float(x["evaluation"]["latencyMs"]),
            int(x["evaluation"]["sizeBytes"]),
            int(x["version"]),
        )
    )

    eligible_versions = [
        x["version"] for x in valid_entries
    ]

    # The best eligible version is the winner.
    winner = valid_entries[0]

    selected_version = winner["version"]

    champion_accuracy = float(
        champion_entry["evaluation"]["accuracy"]
    )

    winner_accuracy = float(
        winner["evaluation"]["accuracy"]
    )

    improvement = round(
        winner_accuracy - champion_accuracy,
        12
    )

    # ---------------------------------------------------------
    # Promotion decision
    # ---------------------------------------------------------
    if improvement >= float(min_improvement):
        action = "promote"
        alias_mutation = {
            "alias": "champion",
            "version": selected_version
        }
    else:
        action = "retain"
        selected_version = champion
        alias_mutation = None

    selected_entry = None

    for entry in valid_entries:
        if entry["version"] == selected_version:
            selected_entry = entry
            break

    evidence = (
        selected_entry["evaluation"]
        if selected_entry is not None
        else None
    )

    return {
        "action": action,
        "championVersion": champion,
        "selectedVersion": selected_version,
        "eligibleVersions": eligible_versions,
        "failedGates": failed_gates,
        "aliasMutation": alias_mutation,
        "evidence": evidence,
    }


@app.get("/")
def root():
    return {"status": "ok"}
