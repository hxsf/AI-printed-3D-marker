"""Isolated, one-shot HTTPS transport. No redirects, proxy, retries or error bodies."""
import http.client
import json
import ssl
import sys
from urllib.parse import urlsplit

# Only exit codes cross the process boundary on failure (see provider.rs).
NETWORK, TIMEOUT, REJECTED, INVALID = 1, 2, 3, 4
AUTH, TOKEN_LIMIT, INCOMPLETE, REFUSAL = 5, 6, 7, 8


def obj(**properties):
    return dict(type="object", properties=properties, required=list(properties), additionalProperties=False)


def main():
    config = json.load(sys.stdin)
    endpoint = urlsplit(config["base"] + "/responses")
    if endpoint.scheme != "https" or not endpoint.hostname or endpoint.username is not None:
        return REJECTED
    number = dict(type="number")
    choices = [
        obj(create=obj(dimensions=obj(side_mm=number, thickness_mm=number, hole_diameter_mm=number))),
        obj(ask=obj(need=dict(type="string", enum=["initial_project_dimensions"]))),
        dict(type="string", enum=["no_action"]),
    ]
    instructions = (
        "Only create an explicitly requested square washer with a centered round through hole. "
        "For a follow-up, read clarification.earlier_text (if present), clarification.text, then text "
        "as one request in chronological order. Keep explicit dimensions unless the user revises them. "
        "Use plain mm decimals with at most two decimal places. Side 10-200, thickness 1-30, diameter 2 to side minus 4. "
        "Ask for missing dimensions. For anything else use no_action. Never infer unspecified dimensions.")
    if "parameters" in config["input"]:
        ids = [entry["id"] for entry in config["input"]["parameters"]]
        needs = ["source_washer_parameter"]
        if "thickness_mm" in ids:
            needs.append("source_washer_thickness")
        choices = [
            obj(edit=obj(parameter_id=dict(type="string", enum=ids), value=number)),
            obj(adjust=obj(parameter_id=dict(type="string", enum=ids),
                           operation=dict(type="string", enum=["increase", "decrease"]),
                           unit=dict(type="string", enum=["mm"]), current_value=number, amount=number)),
            obj(ask=obj(need=dict(type="string", enum=needs))),
            dict(type="string", enum=["no_action"]),
        ]
        instructions = (
            "Only edit one declared parameter of the selected square washer. Parameters are current values "
            "and limits, never requested values. Use clarification only for the pending question. "
            "The latest text must explicitly supply one mm operand, at most two decimal places. "
            "Use edit only for a requested absolute target (=), within range and step. "
            "Use adjust for an explicit increase (+=) or decrease (-=). Copy the declared current_value "
            "from that parameter's value and the positive amount from the user. Do not compute the result. "
            "Never infer, round, convert units, or treat a change amount as a target. "
            "Ask source_washer_thickness for a missing thickness value if declared. Ask source_washer_parameter "
            "for unclear targets, multiple changes or missing units. For unrelated text or unsupported edits "
            "use no_action. Never issue code or change the target archive.")
    body = json.dumps(dict(
        model=config["model"], store=False, max_output_tokens=1024, instructions=instructions,
        input=json.dumps(config["input"], ensure_ascii=False),
        text=dict(format=dict(type="json_schema", name="washer", strict=True,
                              schema=obj(decision=dict(anyOf=choices)))))).encode()
    conn = http.client.HTTPSConnection(endpoint.hostname, endpoint.port, timeout=20,
                                       context=ssl.create_default_context())
    conn.request("POST", endpoint.path, body, {"Authorization": "Bearer " + config["key"],
                                               "Content-Type": "application/json"})
    response = conn.getresponse()
    if response.status in (401, 403):
        return AUTH
    if response.status != 200:
        return REJECTED
    raw = response.read(262145)
    if len(raw) > 262144:
        return INVALID
    reply = json.loads(raw)
    details = reply.get("incomplete_details")
    if reply["status"] == "incomplete":
        if isinstance(details, dict) and details.get("reason") == "max_output_tokens":
            return TOKEN_LIMIT
        return INCOMPLETE
    if reply["status"] != "completed" or reply.get("error") is not None or details is not None:
        return INVALID
    message, = [item for item in reply["output"] if item["type"] != "reasoning"]
    if message["type"] != "message" or message["role"] != "assistant" or message["status"] != "completed":
        return INVALID
    part, = message["content"]
    if part["type"] == "refusal":
        return REFUSAL
    if part["type"] != "output_text" or not isinstance(part["text"], str) or len(part["text"]) > 4096:
        return INVALID
    # Preserve the original number tokens for Rust's dimensional checks.
    sys.stdout.write(part["text"])
    return 0


try:
    sys.exit(main())
except TimeoutError:
    sys.exit(TIMEOUT)
except (OSError, http.client.HTTPException):
    sys.exit(NETWORK)
except (TypeError, KeyError, ValueError, AttributeError, RecursionError):
    sys.exit(INVALID)
