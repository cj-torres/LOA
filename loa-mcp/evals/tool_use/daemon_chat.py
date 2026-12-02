"""Evaluate a registered chat model through inferenced using synthetic LOA tool replies."""
import argparse
import json
import re
import secrets
import time

from inference_client import API, Fault

from evaluate import CATALOG, SYSTEM, check_arguments
from fixtures import CASES


def text_message(role, text):
    return {"role": role, "parts": [{"type": "text", "text": text}]}


def wait_job(api, method, params, timeout):
    job = api.call(method, {**params, "idempotency_key": secrets.token_hex(16)})
    try:
        return api.wait(job["job_id"], timeout=timeout)
    finally:
        try:
            api.call("job.release", {"job_id": job["job_id"]})
        except (Fault, OSError):
            # A disconnected client or a still-running job can rely on daemon retention.
            pass


def evaluate(case, catalog, generate):
    # Only pinned, read-only schemas and in-memory fixture replies enter the conversation.
    tools = [
        {key: catalog[name][key] for key in ("name", "description", "inputSchema")}
        for name in case["tools"] if catalog[name]["annotations"].get("readOnlyHint") is True
    ]
    messages = [text_message("system", SYSTEM), text_message("user", case["prompt"])]
    row = {"id": case["id"], "prompt": case["prompt"], "offered": [t["name"] for t in tools],
           "turns": [], "passed": False}
    for index in range(len(case["steps"]) + 1):
        started = time.monotonic()
        try:
            result = generate({"messages": messages, "tools": tools})
        except Fault as error:
            row["reason"] = f"{error.code}: {error}"
            return row
        row["turns"].append({"seconds": round(time.monotonic() - started, 3), "result": result})
        calls = result["tool_calls"]
        if result["finish_reason"] == "length":
            row["reason"] = "token limit reached"
            return row
        if index == len(case["steps"]):
            text = result["text"]
            if calls:
                row["reason"] = "unexpected tool call after the final fixture"
            elif not any(fact.casefold() in text.casefold() for fact in case["answer_any"]):
                row["reason"] = "answer missing expected evidence or clarification"
            elif case.get("answer_pattern") and not re.search(case["answer_pattern"], text, re.I | re.S):
                row["reason"] = "answer did not express the required intent"
            else:
                row["passed"] = True
            return row
        step = case["steps"][index]
        if len(calls) != 1 or calls[0]["name"] != step["name"] or calls[0]["name"] not in row["offered"]:
            row["reason"] = f"expected one {step['name']} proposal"
            return row
        error = check_arguments(calls[0], step, catalog)
        if error:
            row["reason"] = error
            return row
        messages.append({"role": "assistant", "parts": [{"type": "text", "text": result["text"]}],
                         "tool_calls": calls})
        messages.append({**text_message("tool", json.dumps(step["result"])), "tool_call_id": calls[0]["id"]})
        row["turns"][-1]["fixture_reply"] = step["result"]


def run(api, model, device, cases, max_tokens, wait_unload):
    descriptor = api.call("models.describe", {"model": model})
    if "tools" not in descriptor["io"]["input_schema"].get("properties", {}):
        raise ValueError("The registered model must advertise a structured tool input")
    catalog = {tool["name"]: tool for tool in json.loads(CATALOG.read_text())["tools"]}
    params = {"model": model, "schedule": {"device": device}, "ttl_seconds": 3600}
    before = api.call("residency.list", {"model": model})
    started = time.monotonic()
    pin = wait_job(api, "residency.acquire", params, 600)
    timings = {"first_acquire_seconds": round(time.monotonic() - started, 3), "workers_before": before.get("workers")}
    try:
        if len(api.call("residency.list", {})["pins"]) < 2:
            started = time.monotonic()
            warm = wait_job(api, "residency.acquire", params, 600)
            try:
                timings["resident_acquire_seconds"] = round(time.monotonic() - started, 3)
                if warm["execution_id"] != pin["execution_id"]:
                    raise RuntimeError("Repeated residency request selected a different execution")
            finally:
                api.call("residency.release", {"pin_id": warm["pin_id"]})

        def generate(inputs):
            request = {"schema_version": 1, "task": "generation", "model": model,
                       "pin_id": pin["pin_id"], "input": inputs, "timeout_ms": 120000,
                       "options": {"temperature": 0, "seed": 1, "max_new_tokens": max_tokens}}
            value = wait_job(api, "infer.submit", {"request": request}, 135)
            if value["receipt"]["execution_id"] != pin["execution_id"]:
                raise RuntimeError("Completion used a different execution from the acquired pin")
            return value

        results = [evaluate(case, catalog, generate) for case in cases]
    finally:
        released = time.monotonic()
        api.call("residency.release", {"pin_id": pin["pin_id"]})
        timings["release_pin_seconds"] = round(time.monotonic() - released, 3)

    timings["observed_reclamation_seconds"] = None
    while wait_unload and time.monotonic() - released <= wait_unload:
        state = api.call("residency.list", {"model": model})
        if "workers" not in state or state["pins"]:
            break
        workers = [w for w in state["workers"] if w["execution_id"] == pin["execution_id"]]
        if not any(w["state"] in ("READY", "LOADING") or w["reclamation_pending"] or
                   w["device_reclamation_pending"] for w in workers):
            timings["observed_reclamation_seconds"] = round(time.monotonic() - released, 3)
            break
        time.sleep(0.5)
    return {"model": model, "model_id": descriptor["model_id"], "package_id": descriptor["package_id"],
            "execution_id": pin["execution_id"], "device": pin["placement"], "max_new_tokens": max_tokens,
            "timings": timings, "cases": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True)
    parser.add_argument("--device", choices=("cpu", "gpu"), default="gpu")
    parser.add_argument("--socket", help="inferenced public socket, defaults to the installed client settings")
    parser.add_argument("--max-new-tokens", type=int, choices=range(1, 2049), metavar="1..2048", default=256)
    parser.add_argument("--wait-unload", type=int, metavar="SECONDS", default=0,
                        help="observe worker reclamation after releasing the evaluator's own pins")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--case", action="append", choices=[case["id"] for case in CASES])
    selection.add_argument("--all", action="store_true")
    args = parser.parse_args()
    cases = [case for case in CASES if args.all or case["id"] in (args.case or ["read_one_line"])]
    with API(args.socket) as api:
        result = run(api, args.model, args.device, cases, args.max_new_tokens, args.wait_unload)
    print(json.dumps(result, indent=2))
    return 0 if all(case["passed"] for case in result["cases"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
