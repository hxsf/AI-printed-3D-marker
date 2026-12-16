"""Isolated, one-shot HTTPS transport. No redirects, proxy, retries or error bodies."""
import http.client
import json
import ssl
import sys
from urllib.parse import urlsplit


def obj(**properties):
    return dict(type="object", properties=properties, required=list(properties), additionalProperties=False)


def main():
    config = json.load(sys.stdin)
    endpoint = urlsplit(config["base"] + "/responses")
    if endpoint.scheme != "https" or not endpoint.hostname or endpoint.username is not None:
        return 3
    number = dict(type="number")
    choices = [
        obj(create=obj(dimensions=obj(side_mm=number, thickness_mm=number, hole_diameter_mm=number))),
        obj(ask=obj(need=dict(type="string", enum=["initial_project_dimensions"]))),
        dict(type="string", enum=["no_action"]),
    ]
    body = json.dumps(dict(
        model=config["model"], store=False, max_output_tokens=1024,
        instructions="Only create an explicitly requested square washer with a centered round through hole. "
        "Use plain mm decimals with at most two decimal places. Side 10-200, thickness 1-30, diameter 2 to side minus 4. "
        "Ask for missing dimensions. For anything else use no_action. Never infer unspecified dimensions.",
        input=json.dumps(config["input"], ensure_ascii=False),
        text=dict(format=dict(type="json_schema", name="washer", strict=True,
                              schema=obj(decision=dict(anyOf=choices)))))).encode()
    conn = http.client.HTTPSConnection(endpoint.hostname, endpoint.port, timeout=20,
                                       context=ssl.create_default_context())
    conn.request("POST", endpoint.path, body, {"Authorization": "Bearer " + config["key"],
                                               "Content-Type": "application/json"})
    response = conn.getresponse()
    if response.status != 200:
        return 3
    raw = response.read(262145)
    if len(raw) > 262144:
        return 4
    reply = json.loads(raw)
    if reply["status"] != "completed" or reply.get("error") or reply.get("incomplete_details"):
        return 4
    message, = [item for item in reply["output"] if item["type"] != "reasoning"]
    if message["type"] != "message" or message["role"] != "assistant" or message["status"] != "completed":
        return 4
    part, = message["content"]
    if part["type"] != "output_text" or not isinstance(part["text"], str) or len(part["text"]) > 4096:
        return 4
    # Preserve the original number tokens for Rust's dimensional checks.
    sys.stdout.write(part["text"])
    return 0


try:
    sys.exit(main())
except TimeoutError:
    sys.exit(2)
except (OSError, http.client.HTTPException):
    sys.exit(1)
except (TypeError, KeyError, ValueError, AttributeError):
    sys.exit(4)
