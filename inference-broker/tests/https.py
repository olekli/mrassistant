"""Run against the isolated rehearsal binary, without real credentials."""

import json
import secrets
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from loopback import ROOT, Lab, completion


def fixture(name):
    return json.loads((ROOT / "tests/fixtures" / (name + ".json")).read_text())


def test(lab):
    request = dict(fixture("pilot"), input="PRIVATE_CANARY")
    output = {"results": [{"index": 0, "summary": "Friday"}]}
    assert lab.http(path="/health")[0] == 200
    assert lab.http(path="/v1/capabilities", key="wrong")[0] == 401
    assert len(lab.http(path="/v1/capabilities")[1]["activities"]) == 7
    for extra, code in [
        ({"activity": "extract"}, 403),
        ({"model": "bad"}, 400),
        ({"input": "a" * 550000}, 413),
        ({"output": {"type": "text"}}, 403),
        (
            {"output": {"type": "json_schema", "schema": {"$ref": "https://invalid"}}},
            400,
        ),
    ]:
        assert lab.http(dict(request, **extra))[0] == code
    assert lab.calls == []
    lab.answer = lambda b: (200, completion(b, output))
    status, receipt = lab.http(request)
    assert status == 200 and receipt["result"] == output, receipt
    assert receipt["estimated_cost_nanos"] == (56 * 700 + 64 * 70 + 9 * 2100) * 11 // 10
    assert receipt["usage"]["reasoning_output_tokens"] is None
    assert receipt["attempt_id"] == request["attempt_id"]
    assert (
        lab.calls[-1]["response_format"]["json_schema"]["schema"]
        == request["output"]["schema"]
    )
    assert "HIDDEN_THOUGHT" not in str(receipt)
    lab.answer = lambda b: (
        200,
        completion(b, output, usage={"prompt_tokens": 120, "completion_tokens": 9}),
    )
    status, sparse = lab.http(dict(request, attempt_id=str(uuid4())))
    assert status == 200 and sparse["usage"]["cached_input_tokens"] is None
    assert sparse["estimated_cost_nanos"] == (120 * 700 + 9 * 2100) * 11 // 10
    for code, response, error in [
        (200, completion(lab.calls[0], {}), "invalid_output"),
        (
            200,
            completion(lab.calls[0], output, model="mistral-large-latest"),
            "model_mismatch",
        ),
        (
            200,
            completion(lab.calls[0], output, choices=[{"finish_reason": "length"}]),
            "invalid_output",
        ),
        (
            200,
            completion(
                lab.calls[0],
                output,
                choices=[
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "tool_calls": [{}],
                            "content": json.dumps(output),
                        },
                    }
                ],
            ),
            "invalid_output",
        ),
        (200, b"broken", "upstream"),
        (200, b"x" * 2200000, "upstream"),
        (401, "provider secret", "provider_auth"),
        (422, "provider secret", "schema_rejected"),
        (404, "provider secret", "unavailable_model"),
        (429, "provider secret", "rate_limit"),
        (307, "provider secret", "upstream"),
        (503, "provider secret", "upstream"),
        (None, None, "transport"),
    ]:
        before = len(lab.calls)
        lab.answer = lambda _, c=code, r=response: (c, r)
        status, receipt = lab.http(dict(request, attempt_id=str(uuid4())))
        assert status >= 400 and receipt["error"] == error, receipt
        assert before + 1 == len(lab.calls) and receipt["result"] is None
        assert "provider secret" not in str(receipt)
        if error == "invalid_output":
            assert (
                receipt["estimated_cost_nanos"]
                and receipt["usage"]["output_tokens"] == 9
            )
        if code == 429:
            assert receipt["retry_after"] == 45

    arrived, release = threading.Event(), threading.Event()

    def hold(b):
        arrived.set()
        release.wait(4)
        return 200, completion(b, output)

    lab.start(lab.policy.replace("max_in_flight = 2", "max_in_flight = 1"))
    lab.answer = hold
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(lab.http, dict(request, attempt_id=str(uuid4())))
        assert arrived.wait(3)
        assert lab.http(dict(request, attempt_id=str(uuid4())))[0] == 429
        release.set()
        assert future.result()[0] == 200
    old = lab.token
    (lab.root / "old").write_text(old)
    lab.token = secrets.token_hex(32)
    lab.key.write_text(lab.token)
    lab.start(
        lab.policy.replace(
            "providers =", f'previous_credential_file = "{lab.root}/old"\nproviders ='
        )
    )
    for key in [old, lab.token]:
        assert lab.http(path="/v1/capabilities", key=key)[0] == 200
    lab.start()
    assert lab.http(path="/v1/capabilities", key=old)[0] == 401
    assert lab.http(path="/v1/capabilities")[0] == 200
    print(
        "Passed verified TLS, policy, output validation, usage, failure, single dispatch, rotation and redaction"
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp, Lab(Path(tmp), sys.argv[1]) as lab:
        test(lab)
