cat > client.py <<'EOF'
import json, uuid, boto3
from botocore.config import Config

REGION = "us-east-1"
HARNESS_ARN = "<<harness arn>>"
SESSION_ID = str(uuid.uuid4())

agentcore = boto3.client("bedrock-agentcore", region_name=REGION,
                         config=Config(read_timeout=300))
ec2 = boto3.client("ec2", region_name=REGION)

TOOLS = [
    {"type": "inline_function", "name": "list_lab_instances",
     "config": {"inlineFunction": {
         "description": "List running EC2 instances tagged lab=true with their IDs and names.",
         "inputSchema": {"type": "object", "properties": {}}}}},
    {"type": "inline_function", "name": "request_stop_instances",
     "config": {"inlineFunction": {
         "description": "Propose stopping EC2 instances. A human must approve before anything is stopped.",
         "inputSchema": {"type": "object",
                         "properties": {"instance_ids": {"type": "array", "items": {"type": "string"}},
                                        "reason": {"type": "string"}},
                         "required": ["instance_ids", "reason"]}}}},
]

LISTED = set()  # IDs the client itself returned to the agent

def list_lab_instances(_args):
    resp = ec2.describe_instances(Filters=[
        {"Name": "tag:lab", "Values": ["true"]},
        {"Name": "instance-state-name", "Values": ["running"]}])
    out = []
    for r in resp["Reservations"]:
        for i in r["Instances"]:
            name = next((t["Value"] for t in i.get("Tags", []) if t["Key"] == "Name"), "")
            out.append({"id": i["InstanceId"], "name": name})
            LISTED.add(i["InstanceId"])
    return json.dumps(out), "success"

def request_stop_instances(args):
    ids, reason = args.get("instance_ids", []), args.get("reason", "")
    unknown = [i for i in ids if i not in LISTED]
    if unknown:
        return f"Refused: {unknown} were not in the lab instance list.", "error"
    print(f"\n\n=== APPROVAL NEEDED ===\nStop: {ids}\nReason: {reason}")
    if input("Approve? (y/n): ").strip().lower() != "y":
        return "REJECTED by human approver. Nothing was stopped. Do not re-propose. Stop and report.", "success"
    try:
        ec2.stop_instances(InstanceIds=ids)
        return f"APPROVED. Stopped {ids}.", "success"
    except Exception as e:
        return f"Stop failed: {e}", "error"

HANDLERS = {"list_lab_instances": list_lab_instances,
            "request_stop_instances": request_stop_instances}

def invoke(messages):
    resp = agentcore.invoke_harness(harnessArn=HARNESS_ARN, runtimeSessionId=SESSION_ID,
                                    tools=TOOLS, messages=messages)
    calls, stop = {}, None
    for ev in resp["stream"]:
        if "contentBlockStart" in ev:
            tu = ev["contentBlockStart"].get("start", {}).get("toolUse")
            if tu and tu["name"] in HANDLERS:
                calls[ev["contentBlockStart"]["contentBlockIndex"]] = {
                    "id": tu["toolUseId"], "name": tu["name"], "input": ""}
        elif "contentBlockDelta" in ev:
            idx = ev["contentBlockDelta"]["contentBlockIndex"]
            delta = ev["contentBlockDelta"].get("delta", {})
            if "text" in delta:
                print(delta["text"], end="", flush=True)
            if "toolUse" in delta and idx in calls:
                calls[idx]["input"] += delta["toolUse"].get("input", "")
        elif "messageStop" in ev:
            stop = ev["messageStop"].get("stopReason")
        elif "runtimeClientError" in ev:
            print("\nError:", ev["runtimeClientError"].get("message"))
    return stop, list(calls.values())

messages = [{"role": "user", "content": [{"text":
    "Review the running lab instances and propose which ones to stop to save cost."}]}]

while True:
    stop, calls = invoke(messages)
    if stop != "tool_use" or not calls:
        break
    results = []
    for c in calls:
        text, status = HANDLERS[c["name"]](json.loads(c["input"] or "{}"))
        results.append({"toolResult": {"toolUseId": c["id"],
                                       "content": [{"text": text}], "status": status}})
    messages = [{"role": "user", "content": results}]

print("\n\nDone. Final stop reason:", stop)
EOF
