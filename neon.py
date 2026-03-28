import json
import os
import re
import subprocess
import urllib.parse
import urllib.request

import websocket

AUTH_CODE = os.environ.get("NEON_CODE", "9d3e81e81308cba0")

LAST_CREW_TRANSMISSIONS = {}


def crew_topic_key(message: str) -> str:
    if "work experience" in message:
        return "workExperience"
    if "education" in message:
        return "education"
    if "best project" in message:
        return "bestProject"
    if "skills" in message:
        return "skills"
    if "granted access" in message or "good fit" in message:
        return "missionFit"
    return "generic"


def crew_speak_text_for_prompt(message: str) -> str:
    fallback = (os.environ.get("NEON_CREW_SUMMARY") or "").strip()
    if "work experience" in message:
        return (os.environ.get("NEON_CREW_EXPERIENCE") or fallback).strip()
    if "best project" in message:
        return (os.environ.get("NEON_CREW_PROJECT") or fallback).strip()
    if "education" in message:
        return (os.environ.get("NEON_CREW_EDUCATION") or fallback).strip()
    return fallback


def crew_text_length_ok(text: str, message: str) -> bool:
    if "granted access" in message or "good fit" in message:
        return 1 <= len(text) < 256
    return 64 <= len(text) <= 256


def eval_trajectory_expression(expression: str):
    """Evaluate challenge math with JavaScript semantics (matches server). Requires `node` on PATH."""
    node_script = (
        "let d='';process.stdin.on('data',c=>d+=c);process.stdin.on('end',()=>{"
        "const e=d.trim();"
        "try{const r=Function('\"use strict\"; return ('+e+');')();"
        "process.stdout.write(JSON.stringify(r));}"
        "catch(err){console.error(String(err));process.exit(1);}"
        "});"
    )
    completed = subprocess.run(
        ["node", "-e", node_script],
        input=expression.encode("utf-8"),
        capture_output=True,
        timeout=30,
    )
    if completed.returncode != 0:
        err = completed.stderr.decode("utf-8", errors="replace")
        raise RuntimeError(f"JS eval failed: {err}")
    raw = completed.stdout.decode("utf-8").strip()
    val = json.loads(raw)
    if isinstance(val, float) and val.is_integer():
        val = int(val)
    return val


def fetch_wikipedia_summary(title: str) -> dict:
    path = urllib.parse.quote(title, safe="")
    url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{path}"
    ua = os.environ.get(
        "WIKIPEDIA_USER_AGENT",
        "NeonChallengeBot/1.0 (https://www.mediawiki.org/wiki/API:Main_page; NEON puzzle)",
    )
    req = urllib.request.Request(url, headers={"User-Agent": ua})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_json(ws, payload: dict) -> None:
    ws.send(json.dumps(payload, separators=(",", ":")))


def handle_challenge(ws, message: str) -> None:
    if "Transmission verification" in message and "Speak" in message:
        m = re.search(r"(\d+)(?:st|nd|rd|th) word", message)
        if not m:
            print("Verification: no ordinal word in prompt")
            return
        word_index = int(m.group(1))
        topic = crew_topic_key(message)
        prior = LAST_CREW_TRANSMISSIONS.get(topic, "")
        words = [w for w in prior.strip().split() if w]
        if word_index < 1 or word_index > len(words):
            print("Verification: no prior text for", topic, "or index out of range")
            return
        word = words[word_index - 1]
        print("Verification: sending word", word_index, "=>", word)
        send_json(ws, {"type": "speak_text", "text": word})
        return

    if "Wikipedia API" in message:
        title_m = re.search(r"entry summary for '([^']+)'", message)
        word_m = re.search(r"(\d+)(?:st|nd|rd|th) word", message)
        if not title_m or not word_m:
            return
        title = title_m.group(1)
        word_position = int(word_m.group(1))
        print("Fetching Wikipedia summary for:", title)
        summary = fetch_wikipedia_summary(title)
        extract = summary.get("extract") or ""
        words = extract.split()
        if word_position < 1 or word_position > len(words):
            print("Wikipedia: extract too short or bad index")
            return
        target = words[word_position - 1]
        print("Word #", word_position, ":", target, sep="")
        send_json(ws, {"type": "speak_text", "text": target})
        return

    if "Crew manifest" in message and "Speak" in message:
        text = crew_speak_text_for_prompt(message)
        if not crew_text_length_ok(text, message):
            print(
                "Crew manifest: set NEON_CREW_SUMMARY and optional NEON_CREW_* env vars. "
                f"Length {len(text)} invalid for this prompt."
            )
            return
        topic = crew_topic_key(message)
        LAST_CREW_TRANSMISSIONS[topic] = text
        print("Sending crew speak_text, topic:", topic, "length:", len(text))
        send_json(ws, {"type": "speak_text", "text": text})
        return

    if "authorization code" in message:
        digits = AUTH_CODE + "#"
        print("Sending authorization code + #")
        send_json(ws, {"type": "enter_digits", "digits": digits})
        return

    key = "followed by the pound key:"
    if key in message:
        expr = message[message.index(key) + len(key) :].strip()
        if not expr:
            print("Empty expression after pound key prompt")
            return
        try:
            result = eval_trajectory_expression(expr)
        except (RuntimeError, json.JSONDecodeError, subprocess.TimeoutExpired) as e:
            print("Math eval error:", e)
            return
        digits = str(result) + "#"
        print("Computed:", expr, "=>", result, "sending", digits)
        send_json(ws, {"type": "enter_digits", "digits": digits})
        return

    m = re.search(r"respond on frequency (\d+)\.", message)
    if not m:
        print("Unhandled challenge:", message)
        return
    frequency = m.group(1)
    print("Extracted frequency:", frequency)
    send_json(ws, {"type": "enter_digits", "digits": frequency})


def on_message(ws, message):
    try:
        msg = json.loads(message)
    except json.JSONDecodeError:
        print("Invalid JSON from server:", str(message)[:200])
        return

    print("Received:", msg.get("type"))

    if msg.get("type") == "challenge":
        words = sorted(msg["message"], key=lambda x: x["timestamp"])
        sentence = " ".join(w["word"] for w in words)
        print("Decoded message:", sentence)
        handle_challenge(ws, sentence)
    else:
        print("Payload:", json.dumps(msg, indent=2))


def on_open(ws):
    print("Connected!")


def on_error(ws, error):
    print("Error:", error)


def on_close(ws, close_status_code, close_msg):
    print("Connection closed", close_status_code, close_msg)


if __name__ == "__main__":
    ws = websocket.WebSocketApp(
        "wss://neonhealth.software/agent-puzzle/challenge",
        on_open=on_open,
        on_message=on_message,
        on_error=on_error,
        on_close=on_close,
    )
    ws.run_forever()
