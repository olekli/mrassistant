"""Offline OpenAPI, synthetic second tenant and document ingestion compatibility fixtures."""

import json
import secrets
import sys
import tempfile
from pathlib import Path
from uuid import UUID, uuid4

import yaml
from jsonschema import Draft202012Validator
from loopback import ROOT, Lab, completion

API = yaml.safe_load((ROOT / "api/openapi.yaml").read_text())


def fixture(name):
    return json.loads((ROOT / "tests/fixtures" / (name + ".json")).read_text())


def verify(schema, value):
    Draft202012Validator({"components": API["components"], **schema}).validate(value)


def test_documents():
    wire = fixture("documents")
    assert {s["client"] for s in wire["sync"]} == {"BrokerClient", "LlmClient"}
    for sample in wire["sync"]:
        assert sample["path"] == "/v1/messages" and sample["error"]["status"] >= 400
        assert sample["request"]["messages"][0]["role"] == "user"
        assert (
            next(
                b["text"] for b in sample["response"]["content"] if b["type"] == "text"
            )
            == sample["first_text"]
        )
        assert ("Authorization" in sample["headers"]) == (
            sample["client"] == "LlmClient"
        )
        assert ("X-Claude-Code-Token" in sample["headers"]) == (
            sample["client"] == "BrokerClient"
        )
    job = wire["keyed"]
    identifier = "route_" + str(UUID(job["headers"]["Idempotency-Key"]))
    assert job["preflight"] == {
        "path": "/v1/jobs/" + identifier,
        "status": 404,
        "body": {"durable_jobs": True},
    }
    assert UUID(job["request"]["work_id"]).version == 4
    assert (
        job["ack"] == job["exact_repost"] == {"job_id": identifier}
        and job["changed_body"] == 409
    )
    assert [r["status"] for r in job["polls"]] == ["queued", "running", "ended"]
    assert job["failure"]["failure"]["disposition"] == "unknown"
    assert all(r["execution"] == job["failure"]["execution"] for r in job["polls"])
    assert (
        job["polls"][-1]["message"]["model"] == job["polls"][-1]["execution"]["model"]
    )
    assert "Idempotency-Key" not in wire["unkeyed"]["headers"]
    assert wire["unkeyed"]["ack"]["job_id"] != identifier


def test_api(lab):
    for schema in API["components"]["schemas"].values():
        Draft202012Validator.check_schema(schema)
    for name in ("pilot", "document"):
        verify({"$ref": "#/components/schemas/Request"}, fixture(name))

    def request(body=None, *, path="/v1/infer", key=None):
        status, response = lab.http(body, path=path, key=key)
        operation = API["paths"][path]["get" if body is None else "post"]
        schema = operation["responses"][str(status)]
        if "$ref" in schema:
            schema = API["components"]["responses"]["Error"]
        verify(schema["content"]["application/json"]["schema"], response)
        return status, response

    key = secrets.token_hex(32)
    (lab.root / "documents").write_text(key)
    lab.start(
        lab.policy
        + f'''
[applications.documents]
credential_file="{lab.root}/documents"
providers=["mistral"]
models=["mistral-medium-3-5"]
outputs=["json_schema", "text"]
regions=["eu"]
max_in_flight=1
[applications.documents.activities.extract]
provider="mistral"
model="mistral-medium-3-5"
region="eu"
effort="high"
max_output_tokens=2048
[applications.documents.activities.mail_summary]
provider="mistral"
model="mistral-medium-3-5"
region="eu"
effort="none"
output="text"
max_output_tokens=500
'''
    )
    documents = request(path="/v1/capabilities", key=key)[1]["activities"]
    pilot = request(path="/v1/capabilities")[1]["activities"]
    assert set(documents) == {"extract", "mail_summary"}
    assert all(r["gdpr-strict"] is False for r in documents.values())
    assert all(r["gdpr-strict"] is True for r in pilot.values())
    assert request(path="/v1/capabilities", key="bad")[0] == 401
    assert request(fixture("document"))[0] == 403
    assert request(fixture("pilot"), key=key)[0] == 403
    for bad in (None, 0, 1, "true", "false", [], {}):
        body = {**fixture("pilot"), "gdpr-strict": bad}
        assert request(body)[0] == 400
    assert request(dict(fixture("pilot"), gdpr_strict=True))[0] == 400
    fields = fixture("pilot")
    positional = [
        fields["attempt_id"],
        fields["activity"],
        True,
        fields["system"],
        fields["input"],
        fields["output"],
    ]
    assert request(positional)[0] == 400
    document = {**fixture("document"), "gdpr-strict": True}
    verify({"$ref": "#/components/schemas/Request"}, document)
    assert request(document, key=key) == (
        403,
        {
            "attempt_id": document["attempt_id"],
            "error": "denied",
            "disposition": "not_dispatched",
        },
    )
    text = dict(fixture("pilot"), output={"type": "text"}, attempt_id=str(uuid4()))
    assert request({**text, "gdpr-strict": True}, key=key)[0] == 403
    assert not lab.calls
    output = {"results": [{"index": 0, "summary": "Friday"}]}
    lab.answer = lambda body: (200, completion(body, output))
    status, result = request({**fixture("pilot"), "gdpr-strict": True})
    assert status == 200 and result["route"] == pilot["mail_summary"]
    assert len(lab.calls) == 1 and "gdpr-strict" not in lab.calls[0]
    sample = {"title": "Paper Birds", "year": 2024, "journal": None}
    lab.answer = lambda body: (200, completion(body, sample))
    status, result = request(dict(fixture("document"), attempt_id=str(uuid4())), key=key)
    assert status == 200 and result["result"] == sample
    assert result["route"] == documents["extract"]
    assert (
        result["actual_model"] == "mistral-medium-3-5"
        and result["estimated_cost_nanos"] is None
    )
    lab.answer = lambda body: (200, completion(body, "Migration"))
    text.update({"gdpr-strict": False, "attempt_id": str(uuid4())})
    assert request(text, key=key)[1]["result"] == "Migration"
    assert request(text)[0] == 403
    assert request(fixture("pilot"))[0] == 502
    assert request(dict(fixture("pilot"), model="override"))[0] == 400
    assert request(dict(fixture("pilot"), input="x" * 524289))[0] == 413
    lab.answer = lambda body: (429, "provider secret")
    assert request(dict(fixture("pilot"), attempt_id=str(uuid4())))[0] == 429
    for path in ["/v1/messages", "/v1/jobs"]:
        assert lab.http(fixture("documents")["sync"][0]["request"], path=path)[0] == 404
    assert key not in lab.log.read_text()

    # A previous capabilities check cannot authorize a dispatch after revocation.
    before = len(lab.calls)
    lab.start(
        "\n".join(
            'revision = "revoked"' if line.startswith("revision =") else line
            for line in lab.policy.splitlines()
            if not line.startswith("gdpr_strict =")
        )
    )
    routes = request(path="/v1/capabilities")[1]["activities"]
    assert routes["mail_summary"]["gdpr-strict"] is False
    body = {**fixture("pilot"), "attempt_id": str(uuid4()), "gdpr-strict": True}
    assert request(body)[0] == 403
    assert len(lab.calls) == before


if __name__ == "__main__":
    test_documents()
    with tempfile.TemporaryDirectory() as root, Lab(Path(root), sys.argv[1]) as lab:
        test_api(lab)
    print(
        "Passed OpenAPI wire contract, strict policy, second identity, document output, text and document fixtures"
    )
