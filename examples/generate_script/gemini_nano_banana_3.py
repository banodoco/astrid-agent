# generate(job, post, out): frozen request, approved JSON POST, binary output.
#
# Preview (computes script_sha256, code=<12-hex> consent token, request_sha256):
#   astrid generate script examples/generate_script/gemini_nano_banana_3.py \
#     --project "$ASTRID_PROJECT" --placement machine --provider vertex \
#     --model "$VERTEX_MODEL" --prompt "A greenhouse floating above Lisbon" \
#     --dry-run --json
#
# Execute (with independent code consent + host-issued PaidCallApproval):
#   astrid generate script examples/generate_script/gemini_nano_banana_3.py \
#     --project "$ASTRID_PROJECT" --placement machine --provider vertex \
#     --model "$VERTEX_MODEL" --prompt "A greenhouse floating above Lisbon" \
#     --consent "code=$SCRIPT_CONSENT" --approval-ref "$APPROVAL_REF"

import base64


def generate(job, post, out):
    response = post({
        "contents": [{"role": "user", "parts": [{"text": job["prompt"]}]}],
        "generationConfig": {"responseModalities": ["TEXT", "IMAGE"], "maxOutputTokens": 2048},
    })
    parts = response["candidates"][0]["content"]["parts"]
    image = next(
        p["inlineData"]
        for p in parts
        if p.get("inlineData", {}).get("mimeType") in {"image/png", "image/jpeg", "image/webp"}
    )
    out.write(base64.b64decode(image["data"], validate=True))
