from fastapi import FastAPI, Body
from fastapi.responses import JSONResponse
from typing import Any
from datetime import datetime, timezone
import math
import re

app = FastAPI()

SAFE_INT_MAX = 9007199254740991

TIMESTAMP_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T"
    r"\d{2}:\d{2}:\d{2}"
    r"(?:\.\d{1,3})?"
    r"(?:Z|[+-]\d{2}:\d{2})$"
)


def is_safe_int(x):
    return (
        isinstance(x, int)
        and not isinstance(x, bool)
        and 0 <= x <= SAFE_INT_MAX
    )


def is_positive_safe_version(x):
    if not isinstance(x, str):
        return False

    if not re.fullmatch(r"[1-9]\d*", x):
        return False

    try:
        n = int(x)
    except Exception:
        return False

    return 1 <= n <= SAFE_INT_MAX and str(n) == x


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


def finite_number(x):
    return (
        isinstance(x, (int, float))
        and not isinstance(x, bool)
        and math.isfinite(float(x))
    )


def valid_unit_interval(x):
    return finite_number(x) and 0 <= float(x) <= 1


def valid_nonnegative_number(x):
    return finite_number(x) and float(x) >= 0


def add_failure(failed, version, code):
    if version is None:
        return

    if version not in failed:
        failed[version] = set()

    failed[version].add(code)


def validate_policy(policy):
    errors = []

    if not isinstance(policy, dict):
        return ["INVALID_POLICY"]

    required = [
        "datasetDigest",
        "schemaDigest",
        "maxAgeSeconds",
        "accuracyFloor",
        "requiredSlices",
        "maxLatencyMs",
        "maxSizeBytes",
        "minImprovement",
    ]

    for key in required:
        if key not in policy:
            errors.append("INVALID_POLICY")

    if errors:
        return ["INVALID_POLICY"]

    if not isinstance(policy["datasetDigest"], str) or not policy["datasetDigest"]:
        errors.append("INVALID_POLICY")

    if not isinstance(policy["schemaDigest"], str) or not policy["schemaDigest"]:
        errors.append("INVALID_POLICY")

    if not is_safe_int(policy["maxAgeSeconds"]):
        errors.append("INVALID_POLICY")

    if not valid_unit_interval(policy["accuracyFloor"]):
        errors.append("INVALID_POLICY")

    if not isinstance(policy["requiredSlices"], dict):
        errors.append("INVALID_POLICY")
    else:
        for name, floor in policy["requiredSlices"].items():
            if not isinstance(name, str):
                errors.append("INVALID_POLICY")
                break
            if not valid_unit_interval(floor):
                errors.append("INVALID_POLICY")
                break

    if not is_safe_int(policy["maxLatencyMs"]):
        errors.append("INVALID_POLICY")

    if not is_safe_int(policy["maxSizeBytes"]):
        errors.append("INVALID_POLICY")

    if not valid_unit_interval(policy["minImprovement"]):
        errors.append("INVALID_POLICY")

    return sorted(set(errors))


def evaluation_failures(version_obj, policy, as_of):
    failures = []

    if not isinstance(version_obj, dict):
        return ["INVALID_VERSION"]

    version = version_obj.get("version")

    evaluation = version_obj.get("evaluation")

    if evaluation is None or not isinstance(evaluation, dict):
        failures.append("MISSING_EVALUATION")
        return sorted(set(failures))

    # Required evaluation fields
    required_eval = [
        "createdAt",
        "artifactDigest",
        "datasetDigest",
        "schemaDigest",
        "accuracy",
        "latencyMs",
        "sizeBytes",
        "slices",
    ]

    # Timestamp
    created_at = parse_timestamp(evaluation.get("createdAt"))

    if created_at is None:
        failures.append("INVALID_TIMESTAMP")
    else:
        if created_at > as_of:
            failures.append("FUTURE_EVALUATION")
        else:
            age = (as_of - created_at).total_seconds()

            if age > policy["maxAgeSeconds"]:
                failures.append("STALE_EVALUATION")

    # Metrics must exist and be finite
    for field in ["accuracy", "latencyMs", "sizeBytes"]:
        if field not in evaluation or not finite_number(evaluation[field]):
            failures.append("NON_FINITE")

    # Accuracy range
    if "accuracy" in evaluation:
        if finite_number(evaluation["accuracy"]):
            if not 0 <= float(evaluation["accuracy"]) <= 1:
                failures.append("METRIC_RANGE")

    # Latency
    if "latencyMs" in evaluation:
        if finite_number(evaluation["latencyMs"]):
            if float(evaluation["latencyMs"]) < 0:
                failures.append("METRIC_RANGE")

    # Size
    if "sizeBytes" in evaluation:
        if finite_number(evaluation["sizeBytes"]):
            if float(evaluation["sizeBytes"]) < 0:
                failures.append("METRIC_RANGE")

    # Artifact lineage
    if evaluation.get("artifactDigest") != version_obj.get("artifactDigest"):
        failures.append("ARTIFACT_MISMATCH")

    # Dataset lineage
    if evaluation.get("datasetDigest") != policy["datasetDigest"]:
        failures.append("DATASET_MISMATCH")

    # Schema lineage
    if evaluation.get("schemaDigest") != policy["schemaDigest"]:
        failures.append("SCHEMA_MISMATCH")

    # Aggregate gates
    if finite_number(evaluation.get("accuracy")):
        if float(evaluation["accuracy"]) < float(policy["accuracyFloor"]):
            failures.append("ACCURACY_FLOOR")

    if finite_number(evaluation.get("latencyMs")):
        if float(evaluation["latencyMs"]) > policy["maxLatencyMs"]:
            failures.append("LATENCY_LIMIT")

    if finite_number(evaluation.get("sizeBytes")):
        if float(evaluation["sizeBytes"]) > policy["maxSizeBytes"]:
            failures.append("SIZE_LIMIT")

    # Slices
    slices = evaluation.get("slices")

    if not isinstance(slices, dict):
        for name in policy["requiredSlices"]:
            failures.append(f"MISSING_SLICE:{name}")
    else:
        for name, floor in policy["requiredSlices"].items():

            if name not in slices:
                failures.append(f"MISSING_SLICE:{name}")
                continue

            value = slices[name]

            if not finite_number(value) or not 0 <= float(value) <= 1:
                failures.append(f"SLICE_RANGE:{name}")
                continue

            if float(value) < float(floor):
                failures.append(f"SLICE_FLOOR:{name}")

    return sorted(set(failures))

@app.post("/promote")
async def promote(payload: Any):

    # ---------------------------------------------------------
    # Top-level input validation
    # ---------------------------------------------------------

    if not isinstance(payload, dict):
        return JSONResponse(
            status_code=400,
            content={"error": "INVALID_INPUT"}
        )

    # Explicitly required invalid-input cases
    if "policy" not in payload:
        return JSONResponse(
            status_code=400,
            content={"error": "INVALID_INPUT"}
        )

    if "versions" not in payload or not isinstance(payload["versions"], list):
        return JSONResponse(
            status_code=400,
            content={"error": "INVALID_INPUT"}
        )

    if "championVersion" not in payload or not isinstance(
        payload["championVersion"], str
    ):
        return JSONResponse(
            status_code=400,
            content={"error": "INVALID_INPUT"}
        )

    if "asOf" not in payload:
        return JSONResponse(
            status_code=400,
            content={"error": "INVALID_INPUT"}
        )

    as_of = parse_timestamp(payload["asOf"])

    if as_of is None:
        return JSONResponse(
            status_code=400,
            content={"error": "INVALID_INPUT"}
        )

    policy = payload["policy"]
    policy_errors = validate_policy(policy)

    # A malformed policy is an input failure.
    if policy_errors:
        return JSONResponse(
            status_code=400,
            content={"error": "INVALID_INPUT"}
        )

    champion = payload["championVersion"]
    versions = payload["versions"]

    # ---------------------------------------------------------
    # Validate ALL version IDs before constructing lookup maps.
    # ---------------------------------------------------------

    failed = {}
    seen = set()
    valid_version_objects = []

    for item in versions:

        if not isinstance(item, dict):
            # Cannot associate an invalid non-object with a version.
            continue

        version = item.get("version")

        if not is_positive_safe_version(version):
            # Invalid version IDs are not usable as lookup keys.
            # If a string is available, expose it in failedGates.
            if isinstance(version, str):
                add_failure(failed, version, "INVALID_VERSION")
            continue

        if version in seen:
            add_failure(failed, version, "DUPLICATE_VERSION")
        else:
            seen.add(version)

        valid_version_objects.append(item)

    # Noncanonical/invalid champion is an invalid request because
    # championVersion must identify a listed canonical version.
    if not is_positive_safe_version(champion):
        return JSONResponse(
            status_code=400,
            content={"error": "INVALID_INPUT"}
        )

    # Champion must identify one listed version.
    canonical_versions = [
        x.get("version")
        for x in valid_version_objects
        if isinstance(x, dict)
    ]

    if champion not in canonical_versions:
        return JSONResponse(
            status_code=400,
            content={"error": "INVALID_INPUT"}
        )

    # ---------------------------------------------------------
    # Evaluate every version.
    # ---------------------------------------------------------

    eligible = []
    evaluations_by_version = {}
    objects_by_version = {}

    for item in valid_version_objects:

        version = item["version"]

        # Duplicate versions are never eligible.
        if version in failed and "DUPLICATE_VERSION" in failed[version]:
            continue

        objects_by_version[version] = item

        failures = evaluation_failures(item, policy, as_of)

        if failures:
            for code in failures:
                add_failure(failed, version, code)
        else:
            eligible.append(version)
            evaluations_by_version[version] = item["evaluation"]

    # ---------------------------------------------------------
    # Deterministic ranking
    # accuracy DESC
    # latency ASC
    # size ASC
    # numeric version ASC
    # ---------------------------------------------------------

    eligible.sort(
        key=lambda v: (
            -float(evaluations_by_version[v]["accuracy"]),
            float(evaluations_by_version[v]["latencyMs"]),
            float(evaluations_by_version[v]["sizeBytes"]),
            int(v),
        )
    )

    # ---------------------------------------------------------
    # Champion evidence must be valid.
    # ---------------------------------------------------------

    champion_invalid = champion not in eligible

    if champion_invalid:
        selected = None
        action = "block"

    else:
        # Best eligible version is the deterministic candidate.
        candidate = eligible[0]

        if candidate == champion:
            selected = champion
            action = "retain"

        else:
            champion_accuracy = float(
                evaluations_by_version[champion]["accuracy"]
            )

            candidate_accuracy = float(
                evaluations_by_version[candidate]["accuracy"]
            )

            improvement = round(
                candidate_accuracy - champion_accuracy,
                12
            )

            if improvement >= float(policy["minImprovement"]):
                selected = candidate
                action = "promote"
            else:
                selected = champion
                action = "retain"

    # ---------------------------------------------------------
    # Sort failed gate codes.
    # ---------------------------------------------------------

    failed_output = {}

    for version in sorted(failed.keys(), key=lambda x: int(x)):
        failed_output[version] = sorted(
            set(failed[version])
        )

    # ---------------------------------------------------------
    # Evidence must be complete evaluation object.
    # Never use tags as evidence.
    # ---------------------------------------------------------

    evidence = None
    alias_mutation = None

    if action == "promote":
        evidence = evaluations_by_version[selected]
        alias_mutation = {
            "alias": "champion",
            "version": selected
        }
    elif action == "retain":
        evidence = evaluations_by_version[selected]

    return {
        "action": action,
        "championVersion": champion,
        "selectedVersion": selected,
        "eligibleVersions": eligible,
        "failedGates": failed_output,
        "aliasMutation": alias_mutation,
        "evidence": evidence
    }
