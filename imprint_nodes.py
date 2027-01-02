"""
Imprint - ComfyUI Custom Nodes for AI Provenance
Blockchain-backed metadata logging for AI-generated content

Installation:
1. Copy this file to: ComfyUI/custom_nodes/imprint/imprint_nodes.py
2. Create __init__.py in the same folder (see below)
3. Restart ComfyUI

Get an API key and documentation at: https://imprintai.link/docs#comfyui

The logging node returns a txid and anchor_ready=True only when a real
blockchain transaction is available. A skipped, pending, failed, or simulated
anchor keeps anchor_ready=False; never label an image with its job ID.
"""

import requests
import json
import os
import hashlib
import math
import re
import io
import time
import base64
import binascii
from typing import Any, Optional, Tuple

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.hashes import SHA256
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
except ImportError:
    AESGCM = None
    SHA256 = None
    PBKDF2HMAC = None


__version__ = "1.3.2"

TXID_PATTERN = re.compile(r"^[a-fA-F0-9]{64}$")
HASH_PATTERN = re.compile(r"^[a-fA-F0-9]{64}$")
REDUNDANCY_COPIES = {"low": 1, "medium": 3, "high": 5}
SUPPORTED_STEGO_METHODS = {"imprint-stego-v1", "imprint-stego-v3", "imprint-stego-v4"}
STATUS_POLL_TIMEOUT_SECONDS = 105.0
STATUS_POLL_INITIAL_DELAY_SECONDS = 1.0
STATUS_POLL_MAX_DELAY_SECONDS = 8.0
PROMPT_ENCRYPTION_PROTOCOL = "imprint-prompt-enc-v1"
PROMPT_ENCRYPTION_ALGORITHM = "A256GCM"
PROMPT_ENCRYPTION_ITERATIONS = 310000
PROMPT_PLAINTEXT_MAX_BYTES = 4096
PROMPT_ENVELOPE_MAX_BYTES = 8192
PROTECTED_PROMPT_METADATA_KEYS = {
    "prompt", "negativePrompt", "positive_prompt", "negative_prompt",
}


# Txpass agent access (optional). The connection object comes from the separate
# "Txpass" node pack; nothing from that pack is imported here.
IMPRINT_TXPASS_PRODUCT = "imprintai-api"
IMPRINT_TXPASS_ORIGIN = "https://imprintai.link"


def _txpass_account_steps() -> str:
    return (
        f"1. Get your free API key at {IMPRINT_TXPASS_ORIGIN}/apply\n"
        f"2. Pair your Txpass ID on your Dashboard: {IMPRINT_TXPASS_ORIGIN}/dashboard"
    )


def _require_txpass_account(connection: Any) -> None:
    """Stop the workflow, with instructions, unless this agent may write.

    The agent must be approved, and its owner must have an Imprint account with
    an active API key. Raises RuntimeError so ComfyUI shows the message.
    """
    if (
        getattr(connection, "version", None) != 1
        or getattr(connection, "product", None) != IMPRINT_TXPASS_PRODUCT
    ):
        raise RuntimeError(
            "[Imprint] Set product to imprintai-api on the Txpass Connect Agent node. "
            "If it already is, update the Txpass and ImprintAI node packs."
        )

    status = connection.status()
    state = status.get("state")
    if state == "pending":
        raise RuntimeError(
            "[Imprint] Finish connecting this agent:\n"
            f"{_txpass_account_steps()}\n"
            "3. Click Connect on the Txpass - Connect Agent node, then Approve, signing "
            "in with the same Txpass ID\n"
            f"   (or open {status.get('approval_url')} , code {status.get('user_code')})\n"
            "4. Queue the workflow again\n"
            f"Full steps: {IMPRINT_TXPASS_ORIGIN}/docs#agent-flow"
        )
    if state != "ready":
        raise RuntimeError(
            f"[Imprint] Txpass agent is not connected. {status.get('message', '')} "
            "Queue the workflow again."
        )

    try:
        response = connection.request(
            "GET", f"{IMPRINT_TXPASS_ORIGIN}/api/agent/account", timeout=30
        )
    except Exception as error:
        if getattr(error, "code", "") == "scope_denied":
            raise RuntimeError(
                "[Imprint] This agent may not check your Imprint account. Remove it at "
                "https://txpass.app/account, queue again, and approve the new request."
            ) from None
        raise RuntimeError(
            "[Imprint] Could not check the Txpass agent: "
            f"{getattr(error, 'message', 'connection failed')}"
        ) from None

    try:
        account = response.json() if response.ok else None
    except ValueError:
        account = None
    if not isinstance(account, dict):
        raise RuntimeError(
            "[Imprint] ImprintAI could not check this agent "
            f"(HTTP {response.status_code}). Nothing was written."
        )
    if account.get("linked") is not True or account.get("active_key") is not True:
        raise RuntimeError(
            "[Imprint] This agent's Txpass ID is not paired with an Imprint account "
            "that has an active API key. Nothing was written.\n"
            f"{_txpass_account_steps()}\n"
            "3. Queue the workflow again\n"
            "If you approved with the wrong Txpass ID, remove the agent in Txpass and "
            "delete its folder under ~/.txpass-agent/comfyui/imprintai-api/."
        )


# API keys. Workflows are shared between people, so nothing inside a workflow may
# choose where a key is sent or which secret is read from this machine.
API_KEY_ENV_PREFIX = "imprint-env:"
API_KEY_ENV_NAME = re.compile(r"IMPRINT_API_KEY(_[A-Za-z0-9_]+)?")


def _resolve_api_key(api_key: str) -> str:
    """Return the typed key, or read the one named by the Imprint API Key node."""
    value = (api_key or "").strip()
    name = "IMPRINT_API_KEY"
    if value.startswith(API_KEY_ENV_PREFIX):
        name = value[len(API_KEY_ENV_PREFIX):]
    elif value:
        return value
    if not API_KEY_ENV_NAME.fullmatch(name):
        return ""
    return os.getenv(name, "").strip()


def _api_origin(api_url: str) -> str:
    """The only address the nodes may contact, or "" if api_url differs.

    Self-hosted and development users set IMPRINT_API_URL on their own machine.
    """
    allowed = (os.getenv("IMPRINT_API_URL", "").strip() or IMPRINT_TXPASS_ORIGIN).rstrip("/")
    if (api_url or "").strip().rstrip("/").lower() != allowed.lower():
        print(
            f"[Imprint] Nothing was sent: these nodes only contact {allowed}, but this "
            "workflow's api_url is different. If that server is yours, set "
            "IMPRINT_API_URL to it before starting ComfyUI."
        )
        return ""
    return allowed


def _comfy_file_path(path: str) -> str:
    """Resolve a workflow-supplied path, allowing only ComfyUI's media folders."""
    try:
        import folder_paths
    except ImportError as error:
        raise OSError("output_file_path only works inside ComfyUI.") from error
    resolved = os.path.realpath(path)
    for folder in (
        folder_paths.get_output_directory(),
        folder_paths.get_input_directory(),
        folder_paths.get_temp_directory(),
    ):
        root = os.path.realpath(folder)
        if resolved.startswith(os.path.join(root, "")):
            return resolved
    raise OSError("the file must be inside ComfyUI's input, output or temp folder.")


def _is_sha256(value: str) -> bool:
    return bool(value and HASH_PATTERN.fullmatch(value))


def _status_endpoint(api_url: str, status_url: Any, job_id: Any) -> str:
    """Resolve a status URL without sending the API key to another origin."""
    base = api_url.rstrip("/")
    if isinstance(status_url, str):
        candidate = status_url.strip()
        if candidate.startswith("/"):
            return f"{base}{candidate}"
        if candidate == base or candidate.startswith(f"{base}/"):
            return candidate
    return f"{base}/api/status/{job_id}"


def _poll_for_provenance_reference(
    api_url: str,
    status_url: Any,
    job_id: Any,
    api_key: str,
    timeout_seconds: float = STATUS_POLL_TIMEOUT_SECONDS,
    sleep_fn=time.sleep,
    monotonic_fn=time.monotonic,
    connection: Any = None,
) -> Tuple[str, str]:
    """Wait for a real broadcast reference.

    Returns (txid, reason), where txid is non-empty only for a non-mock,
    broadcast/confirmed job with a valid 64-hex transaction reference.
    """
    endpoint = _status_endpoint(api_url, status_url, job_id)
    headers = {"x-api-key": api_key}
    deadline = monotonic_fn() + max(0.0, timeout_seconds)
    delay = STATUS_POLL_INITIAL_DELAY_SECONDS

    while True:
        if monotonic_fn() >= deadline:
            return "", "timeout"

        try:
            if connection is not None:
                response = connection.request("GET", endpoint, timeout=15)
            else:
                response = requests.get(
                    endpoint, headers=headers, timeout=15, allow_redirects=False
                )
            if hasattr(response, "raise_for_status"):
                response.raise_for_status()
            result = response.json()
        except Exception as error:
            # Txpass errors carry a code; anything else unexpected is re-raised.
            if not (
                isinstance(error, (requests.exceptions.RequestException, ValueError, TypeError))
                or hasattr(error, "code")
            ):
                raise
            return "", "unavailable"

        if not isinstance(result, dict):
            return "", "invalid"

        if result.get("mock"):
            return "", "mock"

        status = str(result.get("status", "")).strip().lower()
        txid = str(result.get("txid") or "").strip().lower()

        if status in {"broadcast", "confirmed"}:
            if TXID_PATTERN.fullmatch(txid):
                return txid, ""
            return "", "invalid"

        if status == "failed":
            return "", "failed"

        if status not in {"pending", "submitted"}:
            return "", "invalid"

        remaining = deadline - monotonic_fn()
        if remaining <= 0:
            return "", "timeout"
        sleep_fn(min(delay, remaining))
        delay = min(delay * 2, STATUS_POLL_MAX_DELAY_SECONDS)


def _canonical_pixel_hash_from_rgba(width: int, height: int, rgba: bytes) -> str:
    """icph1: SHA-256 of LSB-zeroed, row-major RGB pixels."""
    rgb = bytearray(width * height * 3)
    destination = 0
    for source in range(0, len(rgba), 4):
        rgb[destination] = rgba[source] & 0xFE
        rgb[destination + 1] = rgba[source + 1] & 0xFE
        rgb[destination + 2] = rgba[source + 2] & 0xFE
        destination += 3
    prefix = f"icph1:{width}:{height}:".encode("utf-8")
    return hashlib.sha256(prefix + bytes(rgb)).hexdigest()


def _normalise_workflow_inputs(workflow_inputs_json: str) -> Optional[Any]:
    """Parse optional JSON before including it in the deterministic summary."""
    if not workflow_inputs_json or not workflow_inputs_json.strip():
        return None
    try:
        parsed = json.loads(workflow_inputs_json)
    except json.JSONDecodeError as error:
        raise ValueError(
            "workflow_inputs_json must be valid JSON when provided; it is used "
            "to derive input_summary_hash."
        ) from error
    if not isinstance(parsed, dict):
        raise ValueError(
            "workflow_inputs_json must be a JSON object so it can be recorded "
            "as workflow settings."
        )
    return parsed


def _input_summary_hash(
    model: str,
    model_version: str,
    prompt: str,
    negative_prompt: str,
    media_type: str,
    workflow_inputs: Optional[Any],
    salt: Optional[bytes] = None,
) -> str:
    """Create a deterministic, domain-separated summary of workflow inputs."""
    summary = {
        "version": "imprint-input-summary-v1",
        "model": model or "",
        "model_version": model_version or "",
        "prompt": prompt or "",
        "negative_prompt": negative_prompt or "",
        "type": media_type or "",
        "workflow_inputs": workflow_inputs,
    }
    canonical_json = json.dumps(
        summary, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    prefix = b"imprint-input-summary-v1:"
    if salt is not None:
        prefix += salt + b":"
    return hashlib.sha256(prefix + canonical_json.encode("utf-8")).hexdigest()


def _canonical_json(value: Any) -> bytes:
    """Encode protocol JSON deterministically for encryption and authenticated data."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _base64(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _prompt_encryption_aad(kdf: dict) -> bytes:
    """Canonical AAD shared with shared/promptEncryption.ts."""
    return _canonical_json({
        "alg": PROMPT_ENCRYPTION_ALGORITHM,
        "kdf": kdf,
        "protocol": PROMPT_ENCRYPTION_PROTOCOL,
    })


def _validate_generated_prompt_envelope(envelope: Any) -> None:
    """Reject malformed or oversized locally-built protocol envelopes."""
    if not isinstance(envelope, dict) or set(envelope) != {
        "protocol", "alg", "kdf", "wrap", "iv", "ciphertext", "inputFingerprint",
    }:
        raise ValueError("Generated prompt envelope has an invalid protocol shape.")
    kdf = envelope["kdf"]
    if not isinstance(kdf, dict) or not (
        (kdf.get("name") == "PBKDF2-SHA256"
         and set(kdf) == {"name", "iterations", "salt"}
         and kdf["iterations"] == PROMPT_ENCRYPTION_ITERATIONS)
        or (kdf.get("name") == "raw-32" and set(kdf) == {"name"})
    ):
        raise ValueError("Generated prompt envelope has an invalid KDF shape.")
    if (
        envelope["protocol"] != PROMPT_ENCRYPTION_PROTOCOL
        or envelope["alg"] != PROMPT_ENCRYPTION_ALGORITHM
        or not isinstance(envelope["wrap"], dict)
        or set(envelope["wrap"]) != {"alg", "iv", "ciphertext"}
        or envelope["wrap"]["alg"] != PROMPT_ENCRYPTION_ALGORITHM
        or not isinstance(envelope["inputFingerprint"], dict)
        or set(envelope["inputFingerprint"]) != {"alg", "salt", "value"}
        or envelope["inputFingerprint"]["alg"] != "SHA-256"
    ):
        raise ValueError("Generated prompt envelope has invalid protocol fields.")
    if len(_canonical_json(envelope)) > PROMPT_ENVELOPE_MAX_BYTES:
        raise ValueError("Encrypted prompt envelope exceeds the 8192-byte limit.")


def _contains_protected_prompt_metadata(value: Any) -> bool:
    """Detect recursive settings keys that would bypass encrypted prompt fields."""
    if isinstance(value, dict):
        return any(
            key in PROTECTED_PROMPT_METADATA_KEYS
            or _contains_protected_prompt_metadata(item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(_contains_protected_prompt_metadata(item) for item in value)
    return False


def _resolve_local_prompt_key(key_path: str) -> bytes:
    """Load a portable raw 32-byte local key without ever reporting its contents."""
    # Only this machine's settings choose which key file is read.
    path = os.getenv("IMPRINT_PROMPT_KEY_PATH", "").strip()
    if (key_path or "").strip() not in ("", path):
        raise ValueError(
            "For safety, a workflow cannot choose the key file. Set "
            "IMPRINT_PROMPT_KEY_PATH before starting ComfyUI and leave "
            "prompt_encryption_key_path empty."
        )
    if path:
        try:
            with open(path, "rb") as key_file:
                key = key_file.read()
        except OSError as error:
            raise ValueError("Unable to read the local prompt key file.") from error
    else:
        encoded_key = os.getenv("IMPRINT_PROMPT_KEY", "").strip()
        if not encoded_key:
            raise ValueError(
                "A 32-byte local key file/path or IMPRINT_PROMPT_KEY is required."
            )
        try:
            key = base64.b64decode(encoded_key, validate=True)
        except (ValueError, binascii.Error) as error:
            raise ValueError("IMPRINT_PROMPT_KEY must be base64-encoded 32-byte data.") from error
    if len(key) != 32:
        raise ValueError("The local prompt key must contain exactly 32 bytes.")
    return key


def _encrypt_prompts(
    prompt: str,
    negative_prompt: str,
    method: str,
    passphrase: str = "",
    key_path: str = "",
) -> Tuple[dict, bytes]:
    """Create an imprint-prompt-enc-v1 envelope and return its summary salt."""
    if AESGCM is None or PBKDF2HMAC is None or SHA256 is None:
        raise ValueError("Prompt encryption requires the cryptography package.")

    plaintext = {}
    if prompt:
        plaintext["prompt"] = prompt
    if negative_prompt:
        plaintext["negativePrompt"] = negative_prompt
    plaintext_bytes = _canonical_json(plaintext)
    if not plaintext:
        raise ValueError("At least one of prompt or negative_prompt is required.")
    if len(plaintext_bytes) > PROMPT_PLAINTEXT_MAX_BYTES:
        raise ValueError("Encrypted prompt text exceeds the 4096-byte UTF-8 limit.")

    if method == "passphrase":
        resolved_passphrase = passphrase or os.getenv("IMPRINT_PROMPT_PASSPHRASE", "")
        if not resolved_passphrase:
            raise ValueError(
                "A prompt encryption passphrase or IMPRINT_PROMPT_PASSPHRASE is required."
            )
        kdf = {
            "name": "PBKDF2-SHA256",
            "iterations": PROMPT_ENCRYPTION_ITERATIONS,
            "salt": _base64(os.urandom(16)),
        }
        kek = PBKDF2HMAC(
            algorithm=SHA256(), length=32, salt=base64.b64decode(kdf["salt"]),
            iterations=PROMPT_ENCRYPTION_ITERATIONS,
        ).derive(resolved_passphrase.encode("utf-8"))
    elif method == "local-key":
        kek = _resolve_local_prompt_key(key_path)
        kdf = {"name": "raw-32"}
    else:
        raise ValueError("Prompt encryption method must be passphrase or local-key.")

    aad = _prompt_encryption_aad(kdf)
    dek = os.urandom(32)
    wrap_iv = os.urandom(12)
    content_iv = os.urandom(12)
    fingerprint_salt = os.urandom(16)
    wrap = {
        "alg": PROMPT_ENCRYPTION_ALGORITHM,
        "iv": _base64(wrap_iv),
        "ciphertext": _base64(AESGCM(kek).encrypt(wrap_iv, dek, aad)),
    }
    envelope = {
        "protocol": PROMPT_ENCRYPTION_PROTOCOL,
        "alg": PROMPT_ENCRYPTION_ALGORITHM,
        "kdf": kdf,
        "wrap": wrap,
        "iv": _base64(content_iv),
        "ciphertext": _base64(AESGCM(dek).encrypt(content_iv, plaintext_bytes, aad)),
        "inputFingerprint": {
            "alg": "SHA-256",
            "salt": _base64(fingerprint_salt),
            "value": _base64(hashlib.sha256(fingerprint_salt + plaintext_bytes).digest()),
        },
    }
    _validate_generated_prompt_envelope(envelope)
    return envelope, fingerprint_salt


def _single_image_to_rgba(image) -> Tuple[int, int, bytearray, int]:
    """Convert one ComfyUI IMAGE tensor (1xHxWx3/4) to RGBA bytes.

    This intentionally uses ComfyUI's in-memory image tensor only for the
    canonical pixel hash and steganographic label. It does not claim those
    pixels are the bytes of a file saved later by a Save Image node.
    """
    try:
        import numpy as np
        import torch
    except ImportError as error:
        raise RuntimeError(
            "Imprint image-aware nodes require ComfyUI's torch and numpy runtime."
        ) from error

    if not isinstance(image, torch.Tensor):
        raise ValueError("image must be a ComfyUI IMAGE tensor.")
    if image.ndim != 4 or image.shape[0] != 1:
        raise ValueError(
            "Imprint records one image per anchor. Use a single-image batch "
            "or run each generated image through its own Imprint nodes."
        )

    height, width, channels = (int(image.shape[1]), int(image.shape[2]), int(image.shape[3]))
    if width <= 0 or height <= 0 or channels not in (3, 4):
        raise ValueError("image must have a non-empty HxWx3 or HxWx4 layout.")

    pixels = (
        image[0]
        .detach()
        .cpu()
        .clamp(0, 1)
        .mul(255)
        # ComfyUI's native Save Image encoder converts float pixels to uint8
        # by truncation. Use the same contract before calculating icph1 and
        # writing a label, otherwise the saved PNG can hash differently.
        .to(torch.uint8)
        .numpy()
    )
    if channels == 3:
        alpha = np.full((height, width, 1), 255, dtype=np.uint8)
        pixels = np.concatenate((pixels, alpha), axis=2)

    return width, height, bytearray(pixels.tobytes()), channels


def _rgba_to_single_image(rgba: bytearray, width: int, height: int, channels: int):
    """Return a ComfyUI IMAGE tensor from labelled RGBA bytes."""
    import numpy as np
    import torch

    pixels = np.frombuffer(bytes(rgba), dtype=np.uint8).reshape((height, width, 4))
    output = pixels[:, :, :channels].copy()
    return torch.from_numpy(output).unsqueeze(0).float().div(255.0)


def _payload_raw_span(payload_characters: int) -> int:
    # RGB channels hold one bit each while alpha bytes are skipped.
    return (payload_characters * 8 * 4 + 2) // 3


def _check_label_capacity(rgba: bytearray, redundancy: str, txid_length: int = 64) -> Optional[str]:
    copies = REDUNDANCY_COPIES[redundancy]
    capacity = (len(rgba) * 3) // 4
    spacing = capacity // 6
    span = _payload_raw_span(4 + 1 + txid_length)  # "PROV" + length + txid

    if copies > 1 and spacing < span:
        return (
            f"Image is too small for {redundancy} redundancy: copies would overlap. "
            "Use a larger image or redundancy=low."
        )
    if ((copies - 1) * spacing) + span > len(rgba):
        return (
            f"Image is too small for {redundancy} redundancy. "
            "Use a larger image or lower redundancy."
        )
    return None


def _encode_payload_into_rgba(rgba: bytearray, payload: bytes, offset: int) -> bool:
    bit_count = len(payload) * 8
    if bit_count > ((len(rgba) * 3) // 4) - offset:
        return False

    bit_index = 0
    for raw_index in range(offset, len(rgba)):
        if (raw_index + 1) % 4 == 0:  # alpha channel
            continue
        byte_index = bit_index // 8
        shift = 7 - (bit_index % 8)
        bit = (payload[byte_index] >> shift) & 1
        rgba[raw_index] = (rgba[raw_index] & 0xFE) | bit
        bit_index += 1
        if bit_index == bit_count:
            return True
    return False


# ---------------------------------------------------------------------------
# imprint-stego-v2 — invisible transform-domain watermark, Python port
#
# Pixel-identical to the TypeScript implementation in shared/robustSteganography.ts.
# All constants, CRC polynomial, LCG parameters, and tile-geometry calculations
# match exactly so labels produced here are decodable by the server and browser.
# ---------------------------------------------------------------------------

_ROBUST_GRID_SIZE    = 48
_ROBUST_REDUNDANCY   = 7
_ROBUST_MIN_DIM      = 384
_SUBTLE_MIN_DIM      = 768
_ROBUST_TARGET_DIFF  = 26
_ROBUST_MAX_ADJ      = 18
_ROBUST_MAGIC        = b"IMR2"
_ROBUST_TXID_BYTES   = 32
_ROBUST_PAYLOAD_BYTES = 4 + _ROBUST_TXID_BYTES + 4   # magic + txid + CRC-32
_ROBUST_PAYLOAD_BITS  = _ROBUST_PAYLOAD_BYTES * 8
_ROBUST_TILE_COUNT    = _ROBUST_GRID_SIZE * _ROBUST_GRID_SIZE
_ROBUST_REQUIRED_TILES = _ROBUST_PAYLOAD_BITS * _ROBUST_REDUNDANCY
_SUBTLE_MAGIC         = b"IMS2"
_SUBTLE_TARGET_DIFF   = 16
_SUBTLE_MAX_ADJ       = 12
_V2_MAGIC             = b"IMV2"
_V2_TARGET_COEFFICIENT = 8
_V2_MIN_COEFFICIENT    = 4
_V2_MAX_AMPLITUDE     = 4


def _robust_crc32(data: bytes) -> int:
    """IEEE 802.3 CRC-32, matching the TypeScript implementation."""
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xEDB88320 if (crc & 1) else 0)
    return crc ^ 0xFFFFFFFF


def _robust_build_tile_order() -> list:
    """Fisher-Yates shuffle with an LCG identical to the TypeScript version."""
    order = list(range(_ROBUST_TILE_COUNT))
    state = 0x9E3779B9
    for i in range(len(order) - 1, 0, -1):
        state = ((state * 1664525) + 1013904223) & 0xFFFFFFFF
        j = state % (i + 1)
        order[i], order[j] = order[j], order[i]
    return order


_ROBUST_TILE_ORDER = _robust_build_tile_order()


def _robust_tile_rects(width: int, height: int, tile_index: int):
    """Return (left_rect, right_rect) as (x0, x1, y0, y1) tuples."""
    row    = tile_index // _ROBUST_GRID_SIZE
    column = tile_index  % _ROBUST_GRID_SIZE
    cx0 = (column * width)       // _ROBUST_GRID_SIZE
    cx1 = ((column + 1) * width) // _ROBUST_GRID_SIZE
    cy0 = (row * height)          // _ROBUST_GRID_SIZE
    cy1 = ((row + 1) * height)    // _ROBUST_GRID_SIZE
    cw  = cx1 - cx0
    ch  = cy1 - cy0
    h_inset = max(1, int(cw * 0.16))
    v_inset = max(1, int(ch * 0.20))
    center  = (cx0 + cx1) // 2
    gap     = max(1, int(cw * 0.08))
    y0 = cy0 + v_inset
    y1 = max(y0 + 1, cy1 - v_inset)
    left  = (cx0 + h_inset,              max(cx0 + h_inset + 1, center - gap), y0, y1)
    right = (min(cx1 - h_inset - 1, center + gap), cx1 - h_inset,              y0, y1)
    return left, right


def _robust_mean_luma(rgba: bytearray, width: int, rect) -> float:
    x0, x1, y0, y1 = rect
    total = 0.0
    count = 0
    for y in range(y0, y1):
        for x in range(x0, x1):
            off = (y * width + x) * 4
            total += rgba[off] * 0.299 + rgba[off + 1] * 0.587 + rgba[off + 2] * 0.114
            count += 1
    return total / count if count else 0.0


def _robust_shift_luma(rgba: bytearray, width: int, rect, amount: float) -> None:
    x0, x1, y0, y1 = rect
    a = int(round(amount))
    for y in range(y0, y1):
        for x in range(x0, x1):
            off = (y * width + x) * 4
            rgba[off]     = max(0, min(255, rgba[off]     + a))
            rgba[off + 1] = max(0, min(255, rgba[off + 1] + a))
            rgba[off + 2] = max(0, min(255, rgba[off + 2] + a))


def _check_robust_label_capacity(width: int, height: int) -> Optional[str]:
    if width < _ROBUST_MIN_DIM or height < _ROBUST_MIN_DIM:
        return (
            f"Social-sharing-resistant watermark requires an image at least "
            f"{_ROBUST_MIN_DIM} × {_ROBUST_MIN_DIM} pixels."
        )
    return None


# ---------------------------------------------------------------------------
# imprint-stego-v2 — invisible transform-domain watermark
#
# This is the current public v2 encoder.
# ---------------------------------------------------------------------------

def _v2_cell_rect(width: int, height: int, tile_index: int):
    row = tile_index // _ROBUST_GRID_SIZE
    column = tile_index % _ROBUST_GRID_SIZE
    return (
        (column * width) // _ROBUST_GRID_SIZE,
        ((column + 1) * width) // _ROBUST_GRID_SIZE,
        (row * height) // _ROBUST_GRID_SIZE,
        ((row + 1) * height) // _ROBUST_GRID_SIZE,
    )


def _v2_dct_basis(u: int, v: int, x: float, y: float) -> float:
    alpha_u = math.sqrt(0.5) if u == 0 else 1.0
    alpha_v = math.sqrt(0.5) if v == 0 else 1.0
    return (
        0.25 * alpha_u * alpha_v *
        math.cos((math.pi * (2 * x + 1) * u) / 16) *
        math.cos((math.pi * (2 * y + 1) * v) / 16)
    )


def _v2_carrier_basis(x: float, y: float) -> float:
    return _v2_dct_basis(1, 2, x, y) - _v2_dct_basis(2, 1, x, y)


_V2_CARRIER_NORM = sum(
    _v2_carrier_basis(x, y) ** 2 for y in range(8) for x in range(8)
)


def _v2_sample_luma(rgba: bytearray, width: int, rect, sample_x: int, sample_y: int) -> float:
    x0, x1, y0, y1 = rect
    x = max(x0, min(x1 - 1, int(math.floor(x0 + ((sample_x + 0.5) * (x1 - x0)) / 8 - 0.5 + 0.5))))
    y = max(y0, min(y1 - 1, int(math.floor(y0 + ((sample_y + 0.5) * (y1 - y0)) / 8 - 0.5 + 0.5))))
    off = (y * width + x) * 4
    return rgba[off] * 0.299 + rgba[off + 1] * 0.587 + rgba[off + 2] * 0.114


def _v2_coefficient(rgba: bytearray, width: int, rect) -> float:
    return sum(
        _v2_sample_luma(rgba, width, rect, x, y) * _v2_carrier_basis(x, y)
        for y in range(8) for x in range(8)
    )


def _v2_supports_target(rgba: bytearray, width: int, rect, target: float) -> bool:
    coefficient = _v2_coefficient(rgba, width, rect)
    amplitude = max(
        -_V2_MAX_AMPLITUDE,
        min(_V2_MAX_AMPLITUDE, (target - coefficient) / _V2_CARRIER_NORM),
    )
    x0, x1, y0, y1 = rect
    projected = 0.0
    for y in range(8):
        for x in range(8):
            px = max(x0, min(x1 - 1, int(math.floor(x0 + ((x + 0.5) * (x1 - x0)) / 8))))
            py = max(y0, min(y1 - 1, int(math.floor(y0 + ((y + 0.5) * (y1 - y0)) / 8))))
            basis = _v2_carrier_basis(
                ((px - x0 + 0.5) / (x1 - x0)) * 8 - 0.5,
                ((py - y0 + 0.5) / (y1 - y0)) * 8 - 0.5,
            )
            adjustment = amplitude * basis
            off = (py * width + px) * 4
            luma = (
                _v2_round_byte(rgba[off] + adjustment) * 0.299 +
                _v2_round_byte(rgba[off + 1] + adjustment) * 0.587 +
                _v2_round_byte(rgba[off + 2] + adjustment) * 0.114
            )
            projected += luma * _v2_carrier_basis(x, y)
    return projected >= _V2_MIN_COEFFICIENT if target >= 0 else projected <= -_V2_MIN_COEFFICIENT


def _check_v2_carrier(rgba: bytearray, width: int, height: int) -> Optional[str]:
    if width < _ROBUST_MIN_DIM or height < _ROBUST_MIN_DIM:
        return f"V2 watermarking requires an image at least {_ROBUST_MIN_DIM} × {_ROBUST_MIN_DIM} pixels."
    quorum = (_ROBUST_REDUNDANCY // 2) + 1
    for bit_index in range(_ROBUST_PAYLOAD_BITS):
        negative = 0
        positive = 0
        for replica in range(_ROBUST_REDUNDANCY):
            tile = _ROBUST_TILE_ORDER[bit_index * _ROBUST_REDUNDANCY + replica]
            rect = _v2_cell_rect(width, height, tile)
            negative += _v2_supports_target(rgba, width, rect, -_V2_TARGET_COEFFICIENT)
            positive += _v2_supports_target(rgba, width, rect, _V2_TARGET_COEFFICIENT)
        if negative < quorum or positive < quorum:
            return (
                f"This image cannot safely carry the invisible v2 watermark: bit {bit_index + 1} has "
                f"{negative}/{_ROBUST_REDUNDANCY} dark and {positive}/{_ROBUST_REDUNDANCY} light "
                f"carrier directions; needs {quorum} of each."
            )
    return None


def _v2_round_byte(value: float) -> int:
    return max(0, min(255, int(math.floor(value + 0.5))))


def _embed_v2_txid(rgba: bytearray, width: int, height: int, txid: str) -> None:
    """Embed an IMV2 txid payload, matching shared/robustSteganography.ts."""
    err = _check_v2_carrier(rgba, width, height)
    if err:
        raise ValueError(err)
    if not TXID_PATTERN.fullmatch(txid):
        raise ValueError("txid must be a 64-character hexadecimal string.")

    payload = bytearray(_ROBUST_PAYLOAD_BYTES)
    payload[:4] = _V2_MAGIC
    for i in range(_ROBUST_TXID_BYTES):
        payload[4 + i] = int(txid[i * 2: i * 2 + 2], 16)
    crc = _robust_crc32(bytes(payload[:36]))
    payload[36:40] = crc.to_bytes(4, "big")

    for bit_index in range(_ROBUST_PAYLOAD_BITS):
        bit = (payload[bit_index // 8] >> (7 - (bit_index % 8))) & 1
        target = _V2_TARGET_COEFFICIENT if bit else -_V2_TARGET_COEFFICIENT
        for replica in range(_ROBUST_REDUNDANCY):
            tile = _ROBUST_TILE_ORDER[bit_index * _ROBUST_REDUNDANCY + replica]
            rect = _v2_cell_rect(width, height, tile)
            coefficient = _v2_coefficient(rgba, width, rect)
            amplitude = max(
                -_V2_MAX_AMPLITUDE,
                min(_V2_MAX_AMPLITUDE, (target - coefficient) / _V2_CARRIER_NORM),
            )
            x0, x1, y0, y1 = rect
            for y in range(y0, y1):
                for x in range(x0, x1):
                    basis = _v2_carrier_basis(
                        ((x - x0 + 0.5) / (x1 - x0)) * 8 - 0.5,
                        ((y - y0 + 0.5) / (y1 - y0)) * 8 - 0.5,
                    )
                    adjustment = amplitude * basis
                    off = (y * width + x) * 4
                    rgba[off] = _v2_round_byte(rgba[off] + adjustment)
                    rgba[off + 1] = _v2_round_byte(rgba[off + 1] + adjustment)
                    rgba[off + 2] = _v2_round_byte(rgba[off + 2] + adjustment)


# ---------------------------------------------------------------------------
# imprint-stego-v3 — public QIM watermark, matching robustSteganography.ts
# ---------------------------------------------------------------------------

_V3_GRID_SIZE = 64
_V3_REDUNDANCY = 7
_V3_EXTRA_REDUNDANCY = 4
_V3_STRONG_REDUNDANCY = _V3_REDUNDANCY + _V3_EXTRA_REDUNDANCY
_V3_MIN_DIM = 512
_V3_PILOT_BITS = 32
_V3_QUANTUM = 28
_V3_MIN_ACTIVITY = 0.25
_V3_MAGIC = b"IMV3"
_V3_LEGACY_SLOT_COUNT = (_V3_PILOT_BITS + _ROBUST_PAYLOAD_BITS) * _V3_REDUNDANCY
_V3_SLOT_COUNT = (_V3_PILOT_BITS + _ROBUST_PAYLOAD_BITS) * _V3_STRONG_REDUNDANCY


def _v3_tile_order() -> list:
    order = list(range(_V3_GRID_SIZE * _V3_GRID_SIZE))
    state = 0x517CC1B7
    for index in range(len(order) - 1, 0, -1):
        state = ((state * 1664525) + 1013904223) & 0xFFFFFFFF
        other = state % (index + 1)
        order[index], order[other] = order[other], order[index]
    return order


_V3_TILE_ORDER = _v3_tile_order()


def _v3_cell_rect(width: int, height: int, tile_index: int):
    row = tile_index // _V3_GRID_SIZE
    column = tile_index % _V3_GRID_SIZE
    return (
        (column * width) // _V3_GRID_SIZE,
        ((column + 1) * width) // _V3_GRID_SIZE,
        (row * height) // _V3_GRID_SIZE,
        ((row + 1) * height) // _V3_GRID_SIZE,
    )


def _v3_sample_point(rect, sample_x: int, sample_y: int):
    x0, x1, y0, y1 = rect
    x = max(x0, min(x1 - 1, int(math.floor(x0 + ((sample_x + 0.5) * (x1 - x0)) / 8))))
    y = max(y0, min(y1 - 1, int(math.floor(y0 + ((sample_y + 0.5) * (y1 - y0)) / 8))))
    return x, y


def _v3_basis(x: float, y: float) -> float:
    return _v2_dct_basis(1, 1, x, y)


def _v3_basis_at(x: float, y: float) -> float:
    return 0.25 * math.cos(math.pi * (2 * x + 1) / 16) * math.cos(math.pi * (2 * y + 1) / 16)


def _v3_coefficient(rgba: bytearray, width: int, rect) -> float:
    total = 0.0
    for y in range(8):
        for x in range(8):
            px, py = _v3_sample_point(rect, x, y)
            off = (py * width + px) * 4
            total += (rgba[off] * 0.299 + rgba[off + 1] * 0.587 + rgba[off + 2] * 0.114) * _v3_basis(x, y)
    return total


def _v3_activity(rgba: bytearray, width: int, rect) -> float:
    samples = []
    for y in range(8):
        for x in range(8):
            px, py = _v3_sample_point(rect, x, y)
            off = (py * width + px) * 4
            samples.append(rgba[off] * 0.299 + rgba[off + 1] * 0.587 + rgba[off + 2] * 0.114)
    total = 0.0
    count = 0
    for y in range(8):
        for x in range(8):
            index = y * 8 + x
            if x < 7:
                total += abs(samples[index] - samples[index + 1])
                count += 1
            if y < 7:
                total += abs(samples[index] - samples[index + 8])
                count += 1
    return total / count if count else 0.0


def _v3_candidates(rgba: bytearray, width: int, height: int):
    slots = _V3_TILE_ORDER[:_V3_SLOT_COUNT]
    return slots if all(
        _v3_activity(rgba, width, _v3_cell_rect(width, height, tile)) >= _V3_MIN_ACTIVITY
        for tile in slots
    ) else []


def _v3_tile_for_replica(bit_index: int, replica: int, redundancy: int) -> int:
    if redundancy == _V3_REDUNDANCY or replica < _V3_REDUNDANCY:
        return _V3_TILE_ORDER[bit_index * _V3_REDUNDANCY + replica]
    return _V3_TILE_ORDER[
        _V3_LEGACY_SLOT_COUNT + bit_index * _V3_EXTRA_REDUNDANCY + (replica - _V3_REDUNDANCY)
    ]


def _v3_nearest_target(coefficient: float, bit: int) -> float:
    center = int(math.floor(coefficient / (_V3_QUANTUM * 2) + 0.5))
    candidates = [
        (center * 2 + bit) * _V3_QUANTUM,
        ((center - 1) * 2 + bit) * _V3_QUANTUM,
        ((center + 1) * 2 + bit) * _V3_QUANTUM,
    ]
    return min(candidates, key=lambda candidate: abs(candidate - coefficient))


def _v3_bit(coefficient: float) -> int:
    return abs(int(math.floor(coefficient / _V3_QUANTUM + 0.5))) % 2


def _v3_projected_coefficient(rgba: bytearray, width: int, rect, target: float):
    coefficient = _v3_coefficient(rgba, width, rect)
    delta = target - coefficient
    x0, x1, y0, y1 = rect
    projected = 0.0
    maximum = 0.0
    for y in range(8):
        for x in range(8):
            px, py = _v3_sample_point(rect, x, y)
            basis = _v3_basis_at(
                ((px - x0 + 0.5) / (x1 - x0)) * 8 - 0.5,
                ((py - y0 + 0.5) / (y1 - y0)) * 8 - 0.5,
            )
            adjustment = delta * basis
            maximum = max(maximum, abs(adjustment))
            off = (py * width + px) * 4
            luma = (
                _v2_round_byte(rgba[off] + adjustment) * 0.299 +
                _v2_round_byte(rgba[off + 1] + adjustment) * 0.587 +
                _v2_round_byte(rgba[off + 2] + adjustment) * 0.114
            )
            projected += luma * _v3_basis(x, y)
    return projected, maximum


def _v3_supports_bit(rgba: bytearray, width: int, rect, bit: int) -> bool:
    target = _v3_nearest_target(_v3_coefficient(rgba, width, rect), bit)
    projected, maximum = _v3_projected_coefficient(rgba, width, rect, target)
    return _v3_bit(projected) == bit and abs(projected - target) <= 18 and maximum <= 7


def _check_v3_carrier(rgba: bytearray, width: int, height: int) -> Optional[str]:
    if width < _V3_MIN_DIM or height < _V3_MIN_DIM:
        return f"V3 watermarking requires an image at least {_V3_MIN_DIM} × {_V3_MIN_DIM} pixels."
    candidates = _v3_candidates(rgba, width, height)
    if len(candidates) != _V3_SLOT_COUNT:
        return (
            f"This image does not have enough stable textured carrier cells for the robust watermark. "
            f"Found fewer than {_V3_SLOT_COUNT}; use a larger or more detailed image."
        )
    for tile in candidates:
        rect = _v3_cell_rect(width, height, tile)
        if not _v3_supports_bit(rgba, width, rect, 0) or not _v3_supports_bit(rgba, width, rect, 1):
            return "This image has an unstable v3 carrier and would exceed its signed visual-change limit."
    return None


def _embed_v3_txid(rgba: bytearray, width: int, height: int, txid: str) -> None:
    err = _check_v3_carrier(rgba, width, height)
    if err:
        raise ValueError(err)
    if not TXID_PATTERN.fullmatch(txid):
        raise ValueError("txid must be a 64-character hexadecimal string.")
    _embed_fixed_qim(rgba, width, height, txid, _V3_MAGIC)


def _v4_eligible(rgba: bytearray, width: int, height: int):
    eligible = set()
    for tile in _V3_TILE_ORDER[:_V3_SLOT_COUNT]:
        rect = _v3_cell_rect(width, height, tile)
        if _v3_activity(rgba, width, rect) < _V3_MIN_ACTIVITY:
            continue
        coefficient = _v3_coefficient(rgba, width, rect)
        safe = True
        for bit in (0, 1):
            target = _v3_nearest_target(coefficient, bit)
            projected, maximum = _v3_projected_coefficient(rgba, width, rect, target)
            if _v3_bit(projected) != bit or abs(projected - target) > 8 or maximum > 7:
                safe = False
                break
        if safe:
            eligible.add(tile)
    return eligible


def _v4_admission(eligible) -> Optional[str]:
    skipped = _V3_SLOT_COUNT - len(eligible)
    if skipped > 32:
        return f"V4 has {skipped} unsafe fixed cells; at most 32 may be skipped. Use exact-file authenticity (V1); enlarging alone may not help."
    for bit in range(_V3_PILOT_BITS + _ROBUST_PAYLOAD_BITS):
        usable = sum(_v3_tile_for_replica(bit, r, _V3_STRONG_REDUNDANCY) in eligible
                     for r in range(_V3_STRONG_REDUNDANCY))
        if usable < 10:
            return f"V4 requires ten safe votes for every pilot and payload bit; bit {bit} has {usable}. Use exact-file authenticity (V1)."
    return None


def _check_v4_carrier(rgba: bytearray, width: int, height: int) -> Optional[str]:
    if width < _V3_MIN_DIM or height < _V3_MIN_DIM or len(rgba) != width * height * 4:
        return "V4 requires complete RGBA pixels at least 512 × 512."
    return _v4_admission(_v4_eligible(rgba, width, height))


def _embed_v4_txid(rgba: bytearray, width: int, height: int, txid: str) -> None:
    if not TXID_PATTERN.fullmatch(txid):
        raise ValueError("txid must be a 64-character hexadecimal string.")
    if width < _V3_MIN_DIM or height < _V3_MIN_DIM or len(rgba) != width * height * 4:
        raise ValueError("V4 requires complete RGBA pixels at least 512 × 512.")
    eligible = _v4_eligible(rgba, width, height)
    err = _v4_admission(eligible)
    if err:
        raise ValueError(err)
    _embed_fixed_qim(rgba, width, height, txid, b"IMV4", eligible)


def _embed_fixed_qim(rgba: bytearray, width: int, height: int, txid: str, magic, eligible=None) -> None:
    payload = bytearray(_ROBUST_PAYLOAD_BYTES)
    payload[:4] = magic
    for i in range(_ROBUST_TXID_BYTES):
        payload[4 + i] = int(txid[i * 2:i * 2 + 2], 16)
    payload[36:40] = _robust_crc32(bytes(payload[:36])).to_bytes(4, "big")
    for bit_index in range(_V3_PILOT_BITS + _ROBUST_PAYLOAD_BITS):
        bit = (bit_index % 2) if bit_index < _V3_PILOT_BITS else (
            payload[(bit_index - _V3_PILOT_BITS) // 8] >> (7 - ((bit_index - _V3_PILOT_BITS) % 8))
        ) & 1
        for replica in range(_V3_STRONG_REDUNDANCY):
            tile = _v3_tile_for_replica(bit_index, replica, _V3_STRONG_REDUNDANCY)
            if eligible is not None and tile not in eligible:
                continue
            rect = _v3_cell_rect(width, height, tile)
            target = _v3_nearest_target(_v3_coefficient(rgba, width, rect), bit)
            delta = target - _v3_coefficient(rgba, width, rect)
            x0, x1, y0, y1 = rect
            for y in range(y0, y1):
                for x in range(x0, x1):
                    adjustment = delta * _v3_basis_at(
                        ((x - x0 + 0.5) / (x1 - x0)) * 8 - 0.5,
                        ((y - y0 + 0.5) / (y1 - y0)) * 8 - 0.5,
                    )
                    off = (y * width + x) * 4
                    rgba[off] = _v2_round_byte(rgba[off] + adjustment)
                    rgba[off + 1] = _v2_round_byte(rgba[off + 1] + adjustment)
                    rgba[off + 2] = _v2_round_byte(rgba[off + 2] + adjustment)


def _subtle_mask_weight(rect, x: int, y: int) -> float:
    """Feathered mask matching shared/robustSteganography.ts exactly."""
    x0, x1, y0, y1 = rect
    horizontal = min((x - x0 + 0.5) / (x1 - x0), (x1 - x - 0.5) / (x1 - x0))
    vertical = min((y - y0 + 0.5) / (y1 - y0), (y1 - y - 0.5) / (y1 - y0))
    edge_distance = max(0.0, min(0.5, horizontal, vertical)) * 2
    return math.sin((math.pi / 2) * edge_distance) ** 0.5


def _subtle_mean_mask_weight(rect) -> float:
    x0, x1, y0, y1 = rect
    total = 0.0
    count = 0
    for y in range(y0, y1):
        for x in range(x0, x1):
            total += _subtle_mask_weight(rect, x, y)
            count += 1
    return total / count if count else 0.0


def _subtle_shift_luma(rgba: bytearray, width: int, rect, amount: float) -> None:
    x0, x1, y0, y1 = rect
    for y in range(y0, y1):
        for x in range(x0, x1):
            off = (y * width + x) * 4
            adjustment = int(round(amount * _subtle_mask_weight(rect, x, y)))
            rgba[off] = max(0, min(255, rgba[off] + adjustment))
            rgba[off + 1] = max(0, min(255, rgba[off + 1] + adjustment))
            rgba[off + 2] = max(0, min(255, rgba[off + 2] + adjustment))


def _subtle_shifted_mean_luma(rgba: bytearray, width: int, rect, amount: float) -> float:
    x0, x1, y0, y1 = rect
    total = 0.0
    count = 0
    for y in range(y0, y1):
        for x in range(x0, x1):
            off = (y * width + x) * 4
            adjustment = int(round(amount * _subtle_mask_weight(rect, x, y)))
            red = max(0, min(255, rgba[off] + adjustment))
            green = max(0, min(255, rgba[off + 1] + adjustment))
            blue = max(0, min(255, rgba[off + 2] + adjustment))
            total += red * 0.299 + green * 0.587 + blue * 0.114
            count += 1
    return total / count if count else 0.0


def _check_subtle_label_carrier(rgba: bytearray, width: int, height: int) -> Optional[str]:
    if width < _SUBTLE_MIN_DIM or height < _SUBTLE_MIN_DIM:
        return (
            f"Subtle watermarking requires an image at least "
            f"{_SUBTLE_MIN_DIM} × {_SUBTLE_MIN_DIM} pixels."
        )
    quorum = _ROBUST_REDUNDANCY // 2 + 1
    for bit_index in range(_ROBUST_PAYLOAD_BITS):
        negative_support = 0
        positive_support = 0
        for replica in range(_ROBUST_REDUNDANCY):
            tile = _ROBUST_TILE_ORDER[bit_index * _ROBUST_REDUNDANCY + replica]
            left, right = _robust_tile_rects(width, height, tile)
            difference = _robust_mean_luma(rgba, width, right) - _robust_mean_luma(rgba, width, left)
            mask_span = _subtle_mean_mask_weight(left) + _subtle_mean_mask_weight(right)
            for target in (-_SUBTLE_TARGET_DIFF, _SUBTLE_TARGET_DIFF):
                adjustment = max(
                    -_SUBTLE_MAX_ADJ,
                    min(_SUBTLE_MAX_ADJ, (target - difference) / mask_span),
                )
                projected_difference = (
                    _subtle_shifted_mean_luma(rgba, width, right, adjustment)
                    - _subtle_shifted_mean_luma(rgba, width, left, -adjustment)
                )
                supports_target = (
                    projected_difference < 0 if target < 0 else projected_difference >= 0
                )
                if supports_target:
                    if target < 0:
                        negative_support += 1
                    else:
                        positive_support += 1
        if negative_support < quorum or positive_support < quorum:
            return (
                f"This image does not leave enough tonal headroom for Subtle's "
                f"{_ROBUST_REDUNDANCY}-copy watermark (this bit has "
                f"{negative_support}/{_ROBUST_REDUNDANCY} dark and "
                f"{positive_support}/{_ROBUST_REDUNDANCY} light vote directions; "
                f"needs {quorum} of each). Choose v2 Robust or use a different "
                f"source image."
            )
    return None


def _embed_subtle_txid(rgba: bytearray, width: int, height: int, txid: str) -> None:
    """Embed a lower-visibility v2 label with an IMS2 payload."""
    err = _check_subtle_label_carrier(rgba, width, height)
    if err:
        raise ValueError(err)
    if not TXID_PATTERN.fullmatch(txid):
        raise ValueError("txid must be a 64-character hexadecimal string.")

    payload = bytearray(_ROBUST_PAYLOAD_BYTES)
    payload[:4] = _SUBTLE_MAGIC
    for i in range(_ROBUST_TXID_BYTES):
        payload[4 + i] = int(txid[i * 2: i * 2 + 2], 16)
    crc = _robust_crc32(bytes(payload[:36]))
    payload[36] = (crc >> 24) & 0xFF
    payload[37] = (crc >> 16) & 0xFF
    payload[38] = (crc >> 8) & 0xFF
    payload[39] = crc & 0xFF

    for bit_index in range(_ROBUST_PAYLOAD_BITS):
        bit = (payload[bit_index // 8] >> (7 - (bit_index % 8))) & 1
        target = _SUBTLE_TARGET_DIFF if bit else -_SUBTLE_TARGET_DIFF
        for replica in range(_ROBUST_REDUNDANCY):
            tile = _ROBUST_TILE_ORDER[bit_index * _ROBUST_REDUNDANCY + replica]
            left, right = _robust_tile_rects(width, height, tile)
            diff = _robust_mean_luma(rgba, width, right) - _robust_mean_luma(rgba, width, left)
            mask_span = _subtle_mean_mask_weight(left) + _subtle_mean_mask_weight(right)
            adj = max(-_SUBTLE_MAX_ADJ, min(_SUBTLE_MAX_ADJ, (target - diff) / mask_span))
            _subtle_shift_luma(rgba, width, left, -adj)
            _subtle_shift_luma(rgba, width, right, adj)


class ImprintLog:
    """
    Log AI workflow metadata to the BSV blockchain.
    Creates an immutable provenance record for AI-generated content.

    The record is written into an unspent 1-satoshi output using the
    imprint-chain-v1 envelope: one frozen UTXO per step, logically chained
    by previous-txid references (never spent). Anyone with a BSV explorer
    and the published format can verify it independently.

    Strongly recommended: provide `output_hash` — the SHA-256 of the exact
    saved image bytes (before any label/watermark is embedded) — and
    `canonical_pixel_hash`, which survives LSB label embedding so the
    distributed labelled file can be verified against the on-chain record.
    Both are recorded on-chain so the asset can be verified even if the
    service disappears. Use `input_summary_hash` to record a hash of the
    prompt and parameters instead of raw detail.

    Example (hash the saved file):
        sha256 = hashlib.sha256(open(path, "rb").read()).hexdigest()

    Canonical pixel hash (icph1) — sha256 over
    "icph1:<width>:<height>:" + RGB bytes (row-major) with LSBs zeroed:
        from PIL import Image
        import hashlib
        img = Image.open(path).convert("RGBA")
        w, h = img.size
        data = img.tobytes()  # RGBA
        rgb = bytearray()
        for i in range(0, len(data), 4):
            rgb.append(data[i] & 0xFE)
            rgb.append(data[i+1] & 0xFE)
            rgb.append(data[i+2] & 0xFE)
        cph = hashlib.sha256(f"icph1:{w}:{h}:".encode() + bytes(rgb)).hexdigest()
    """

    @staticmethod
    def canonical_pixel_hash_from_image(pil_image) -> str:
        """Compute icph1 from a PIL image (kept for standalone callers)."""
        image = pil_image.convert("RGBA")
        return _canonical_pixel_hash_from_rgba(
            image.width, image.height, image.tobytes()
        )
    
    def __init__(self):
        pass
    
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "model": ("STRING", {"default": "SDXL", "multiline": False}),
                "api_key": ("STRING", {"default": "", "multiline": False}),
                "enable_logging": (
                    "BOOLEAN",
                    {
                        "default": True,
                        "label_on": "Anchor metadata",
                        "label_off": "Skip anchoring",
                    },
                ),
            },
            "optional": {
                "image": ("IMAGE",),
                "prompt": ("STRING", {"default": "", "multiline": True}),
                "negative_prompt": ("STRING", {"default": "", "multiline": True}),
                "model_version": ("STRING", {"default": "", "multiline": False}),
                "workflow_id": ("STRING", {"default": "", "multiline": False}),
                "previous_txid": ("STRING", {"default": "", "multiline": False}),
                # output_file_path is the only automatic source of output_hash:
                # it must point to the exact bytes emitted by an encoder.
                "output_file_path": ("STRING", {"default": "", "multiline": False}),
                "workflow_inputs_json": ("STRING", {"default": "", "multiline": True}),
                "encrypt_prompts": (
                    "BOOLEAN",
                    {
                        "default": False,
                        "label_on": "Encrypt prompts locally",
                        "label_off": "Send prompts as entered",
                    },
                ),
                "prompt_encryption_method": (["passphrase", "local-key"],),
                "prompt_encryption_passphrase": (
                    "STRING", {"default": "", "multiline": False}
                ),
                "prompt_encryption_key_path": (
                    "STRING", {"default": "", "multiline": False}
                ),
                "type": (["image_generation", "video_generation", "image_edit", "upscale", "custom"],),
                "api_url": ("STRING", {"default": "https://imprintai.link", "multiline": False}),
                # From "Txpass - Connect Agent"; used instead of an API key.
                "txpass": ("TXPASS_CONNECTION",),
            }
        }
    
    RETURN_TYPES = ("STRING", "BOOLEAN", "STRING", "STRING", "STRING")
    RETURN_NAMES = (
        "txid",
        "anchor_ready",
        "output_hash",
        "canonical_pixel_hash",
        "input_summary_hash",
    )
    FUNCTION = "log_metadata"
    CATEGORY = "Imprint/Provenance"
    
    def log_metadata(
        self,
        model: str,
        api_key: str,
        enable_logging: bool = True,
        image=None,
        prompt: str = "",
        negative_prompt: str = "",
        model_version: str = "",
        workflow_id: str = "",
        previous_txid: str = "",
        output_file_path: str = "",
        output_hash: str = "",
        canonical_pixel_hash: str = "",
        input_summary_hash: str = "",
        workflow_inputs_json: str = "",
        encrypt_prompts: bool = False,
        prompt_encryption_method: str = "passphrase",
        prompt_encryption_passphrase: str = "",
        prompt_encryption_key_path: str = "",
        type: str = "image_generation",
        api_url: str = "https://imprintai.link",
        txpass: Any = None,
    ) -> Tuple[str, bool, str, str, str]:
        """Derive hashes locally, then optionally anchor a provenance assertion.

        `output_hash` is only computed automatically from `output_file_path`,
        which must name the exact already-encoded file bytes. The IMAGE tensor
        is never substituted as an exact-file hash.
        """
        encrypted_prompts = None
        summary_salt = None
        try:
            workflow_inputs = _normalise_workflow_inputs(workflow_inputs_json)
            if encrypt_prompts:
                if _contains_protected_prompt_metadata(workflow_inputs):
                    raise ValueError(
                        "Encrypted prompt mode cannot include prompt fields in workflow metadata."
                    )
                encrypted_prompts, summary_salt = _encrypt_prompts(
                    prompt,
                    negative_prompt,
                    prompt_encryption_method,
                    prompt_encryption_passphrase,
                    prompt_encryption_key_path,
                )
            derived_input_hash = _input_summary_hash(
                model,
                model_version,
                prompt,
                negative_prompt,
                type,
                workflow_inputs,
                summary_salt,
            )
        except ValueError as error:
            print(f"[Imprint] Error: {error}")
            return ("", False, "", "", "")

        # An encrypted request must use the locally-derived salted summary,
        # never a caller-provided value that could be an unsalted substitute.
        resolved_input_hash = (
            derived_input_hash if encrypt_prompts
            else input_summary_hash.strip().lower() or derived_input_hash
        )
        if not _is_sha256(resolved_input_hash):
            print("[Imprint] Error: input_summary_hash must be a 64-character SHA-256 hex value")
            return ("", False, "", "", "")

        resolved_canonical_hash = canonical_pixel_hash.strip().lower()
        if image is not None:
            try:
                width, height, rgba, _ = _single_image_to_rgba(image)
                derived_canonical_hash = _canonical_pixel_hash_from_rgba(width, height, rgba)
            except (RuntimeError, ValueError) as error:
                print(f"[Imprint] Error: cannot derive canonical pixel hash: {error}")
                return ("", False, "", "", resolved_input_hash)

            if resolved_canonical_hash and resolved_canonical_hash != derived_canonical_hash:
                print(
                    "[Imprint] Error: supplied canonical_pixel_hash does not match "
                    "the connected image tensor."
                )
                return ("", False, "", "", resolved_input_hash)
            resolved_canonical_hash = derived_canonical_hash
            print(f"[Imprint] Derived icph1 canonical pixel hash for {width}x{height} image.")

        if resolved_canonical_hash and not _is_sha256(resolved_canonical_hash):
            print("[Imprint] Error: canonical_pixel_hash must be a 64-character SHA-256 hex value")
            return ("", False, "", "", resolved_input_hash)

        resolved_output_hash = output_hash.strip().lower()
        if output_file_path.strip():
            try:
                with open(_comfy_file_path(output_file_path.strip()), "rb") as output_file:
                    file_hash = hashlib.sha256(output_file.read()).hexdigest()
            except OSError as error:
                print(f"[Imprint] Error: cannot read output_file_path: {error}")
                return ("", False, "", resolved_canonical_hash, resolved_input_hash)
            if resolved_output_hash and resolved_output_hash != file_hash:
                print(
                    "[Imprint] Error: supplied output_hash does not match the exact "
                    "bytes at output_file_path."
                )
                return ("", False, "", resolved_canonical_hash, resolved_input_hash)
            resolved_output_hash = file_hash
            print("[Imprint] Derived output_hash from exact encoded file bytes.")

        if resolved_output_hash and not _is_sha256(resolved_output_hash):
            print("[Imprint] Error: output_hash must be a 64-character SHA-256 hex value")
            return ("", False, "", resolved_canonical_hash, resolved_input_hash)

        if not enable_logging:
            print("[Imprint] Anchoring skipped by enable_logging=False. No API request was made.")
            return (
                "",
                False,
                resolved_output_hash,
                resolved_canonical_hash,
                resolved_input_hash,
            )

        # A connected Txpass agent is always used; never fall back to an API key.
        if txpass is not None:
            _require_txpass_account(txpass)
            api_key = ""
            api_url = IMPRINT_TXPASS_ORIGIN
        else:
            api_key = _resolve_api_key(api_key)
        
        if txpass is None and not api_key:
            print("[Imprint] Error: No API key provided")
            return (
                "",
                False,
                resolved_output_hash,
                resolved_canonical_hash,
                resolved_input_hash,
            )

        if txpass is None:
            api_url = _api_origin(api_url)
            if not api_url:
                return ("", False, resolved_output_hash, resolved_canonical_hash, resolved_input_hash)
        
        payload = {
            "model": model,
            "type": type,
            "software_agent": "ComfyUI",
        }
        
        if prompt and not encrypt_prompts:
            payload["prompt"] = prompt
        if negative_prompt and not encrypt_prompts:
            payload["negative_prompt"] = negative_prompt
        if model_version:
            payload["model_version"] = model_version
        if workflow_id:
            payload["workflow_id"] = workflow_id
        if previous_txid:
            payload["previous_txid"] = previous_txid
        if resolved_output_hash:
            payload["output_hash"] = resolved_output_hash
        if resolved_canonical_hash:
            payload["canonical_pixel_hash"] = resolved_canonical_hash
        if not resolved_output_hash and not resolved_canonical_hash:
            print("[Imprint] Warning: no output_hash provided - the on-chain "
                  "record will not carry a media fingerprint. Recommended: "
                  "sha256 of the exact saved image bytes (pre-embed).")
        payload["input_summary_hash"] = resolved_input_hash
        if encrypted_prompts is not None:
            payload["encryptedPrompts"] = encrypted_prompts
        if workflow_inputs is not None:
            payload["settings"] = workflow_inputs
        
        try:
            if txpass is not None:
                response = txpass.request(
                    "POST", f"{api_url}/api/imprint", json=payload, timeout=30
                )
            else:
                response = requests.post(
                    f"{api_url.rstrip('/')}/api/imprint",
                    json=payload,
                    headers={
                        "x-api-key": api_key,
                        "Content-Type": "application/json"
                    },
                    timeout=30,
                    allow_redirects=False,
                )
            
            result = response.json()
            
            if result.get("success"):
                txid = str(result.get("txid") or "").strip().lower()
                if txid:
                    is_mock = result.get("mock", False)
                    if is_mock:
                        print("[Imprint] Anchoring temporarily unavailable.")
                        return (
                            "",
                            False,
                            resolved_output_hash,
                            resolved_canonical_hash,
                            resolved_input_hash,
                        )
                    if not TXID_PATTERN.fullmatch(txid):
                        print("[Imprint] Anchoring failed: invalid provenance reference.")
                        return (
                            "",
                            False,
                            resolved_output_hash,
                            resolved_canonical_hash,
                            resolved_input_hash,
                        )
                    print(f"[Imprint] Provenance reference ready: {txid}")
                    return (
                        txid,
                        True,
                        resolved_output_hash,
                        resolved_canonical_hash,
                        resolved_input_hash,
                    )

                # /api/imprint can accept the request while the anchor is
                # still broadcasting. Do not turn the missing txid into a
                # successful ComfyUI result: the job ID is only a handle
                # that must be polled via status_url.
                job_id = result.get("job_id")
                if job_id:
                    status_url = result.get("status_url", "")
                    print("[Imprint] Waiting for provenance reference...")
                    txid, poll_error = _poll_for_provenance_reference(
                        api_url,
                        status_url,
                        job_id,
                        api_key,
                        connection=txpass,
                    )
                    if txid:
                        print(f"[Imprint] Provenance reference ready: {txid}")
                        return (
                            txid,
                            True,
                            resolved_output_hash,
                            resolved_canonical_hash,
                            resolved_input_hash,
                        )
                    if poll_error in {"timeout", "unavailable"}:
                        print("[Imprint] Anchoring temporarily unavailable.")
                    elif poll_error == "mock":
                        print("[Imprint] Anchoring temporarily unavailable.")
                    else:
                        print("[Imprint] Anchoring failed.")
                    return (
                        "",
                        False,
                        resolved_output_hash,
                        resolved_canonical_hash,
                        resolved_input_hash,
                    )

                print("[Imprint] Anchoring failed: no provenance reference was returned.")
                return (
                    "",
                    False,
                    resolved_output_hash,
                    resolved_canonical_hash,
                    resolved_input_hash,
                )
            else:
                print("[Imprint] Anchoring failed.")
                return (
                    "",
                    False,
                    resolved_output_hash,
                    resolved_canonical_hash,
                    resolved_input_hash,
                )
                
        except Exception as error:
            if not (
                isinstance(error, requests.exceptions.RequestException)
                or (txpass is not None and hasattr(error, "code"))
                or isinstance(error, json.JSONDecodeError)
            ):
                raise
            if getattr(error, "code", "") == "agent_removed":
                raise RuntimeError(
                    f"[Imprint] {error.message} Nothing further was written."
                ) from None
            if isinstance(error, json.JSONDecodeError):
                print("[Imprint] Invalid response from server")
            else:
                print("[Imprint] Anchoring temporarily unavailable.")
            return (
                "",
                False,
                resolved_output_hash,
                resolved_canonical_hash,
                resolved_input_hash,
            )


class ImprintLabel:
    """Embed a confirmed Imprint txid in a ComfyUI image.

    Two methods are available:

    • Exact-file authenticity label (imprint-stego-v1, default) — RGB
      least-significant-bit label. Invisible
      and lossless for PNG files saved without re-encoding. Robust to nothing
      beyond bit-exact copies; a social-media download will strip it.

    • Robust watermark (imprint-stego-v3) — an `IMV3` public transform-domain watermark spread
      across a 64 × 64 grid with pilots, 7+4 redundant voting, QIM, and CRC-32 validation.
      It is designed for common JPEG/WebP recompression and moderate resizing.
      It requires at least 512 × 512 pixels and does not
      make an icph1 canonical-pixel-hash claim for transformed derivatives.

    • Sparse-safe robust watermark (imprint-stego-v4) — distinct `IMV4` magic,
      same fixed eleven votes, but never marks unsafe cells. Requires ten safe
      cells per bit and at most 32 skipped cells overall. Does not authenticate
      transformed pixels; smooth/clipped images can still require V1.

    Connect `txid` and `anchor_ready` from Imprint - Log Provenance. A pending
    job, skipped anchor, failure, or simulated transaction leaves the image
    unchanged and returns `labelled=False`.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE",),
                "txid": ("STRING", {"default": "", "multiline": False}),
                "anchor_ready": ("BOOLEAN", {"default": False}),
            },
            "optional": {
                "stego_method": (
                    ["imprint-stego-v1", "imprint-stego-v3", "imprint-stego-v4"],
                    {"default": "imprint-stego-v1"},
                ),
                # redundancy only applies to imprint-stego-v1
                "redundancy": (["low", "medium", "high"], {"default": "medium"}),
            },
        }

    RETURN_TYPES = ("IMAGE", "BOOLEAN")
    RETURN_NAMES = ("labelled_image", "labelled")
    FUNCTION = "embed_txid"
    CATEGORY = "Imprint/Provenance"

    def embed_txid(
        self,
        image,
        txid: str,
        anchor_ready: bool,
        stego_method: str = "imprint-stego-v1",
        redundancy: str = "medium",
    ):
        if not anchor_ready:
            print(
                "[Imprint] Image not labelled: anchor_ready is false. "
                "Only a completed real blockchain anchor may be embedded."
            )
            return (image, False)
        if stego_method not in SUPPORTED_STEGO_METHODS:
            print(
                f"[Imprint] Image not labelled: unsupported stego method '{stego_method}'. "
                "Choose imprint-stego-v1, imprint-stego-v3, or imprint-stego-v4."
            )
            return (image, False)
        normalised_txid = (txid or "").strip().lower()
        if not TXID_PATTERN.fullmatch(normalised_txid):
            print(
                "[Imprint] Image not labelled: txid must be a confirmed "
                "64-character hexadecimal transaction ID."
            )
            return (image, False)

        try:
            width, height, rgba, channels = _single_image_to_rgba(image)

            if stego_method in ("imprint-stego-v3", "imprint-stego-v4"):
                # The redundancy dropdown is ignored for the fixed v3 carrier.
                capacity_error = (_check_v4_carrier if stego_method == "imprint-stego-v4" else _check_v3_carrier)(rgba, width, height)
                if capacity_error:
                    print(f"[Imprint] Image not labelled: {capacity_error}")
                    return (image, False)
                try:
                    (_embed_v4_txid if stego_method == "imprint-stego-v4" else _embed_v3_txid)(rgba, width, height, normalised_txid)
                except ValueError as embed_error:
                    print(f"[Imprint] Image not labelled: {embed_error}")
                    return (image, False)
                labelled = _rgba_to_single_image(rgba, width, height, channels)
                print(
                    f"[Imprint] Embedded confirmed txid using {stego_method}. "
                    "Connect labelled_image to Save Image to write the labelled PNG."
                )
                return (labelled, True)

            # Default: imprint-stego-v1 RGB-LSB label.
            if redundancy not in REDUNDANCY_COPIES:
                print("[Imprint] Image not labelled: redundancy must be low, medium, or high.")
                return (image, False)
            capacity_error = _check_label_capacity(rgba, redundancy, len(normalised_txid))
            if capacity_error:
                print(f"[Imprint] Image not labelled: {capacity_error}")
                return (image, False)

            payload = (
                b"PROV"
                + bytes([len(normalised_txid)])
                + normalised_txid.encode("ascii")
            )
            capacity = (len(rgba) * 3) // 4
            spacing = capacity // 6
            for copy_index in range(REDUNDANCY_COPIES[redundancy]):
                if not _encode_payload_into_rgba(rgba, payload, copy_index * spacing):
                    print(
                        "[Imprint] Image not labelled: insufficient capacity for "
                        f"{redundancy} redundancy."
                    )
                    return (image, False)

            labelled = _rgba_to_single_image(rgba, width, height, channels)
            print(
                f"[Imprint] Embedded confirmed txid with {redundancy} redundancy "
                "(imprint-stego-v1). Connect labelled_image to Save Image to write the labelled PNG."
            )
            return (labelled, True)
        except (ImportError, RuntimeError, ValueError) as error:
            print(f"[Imprint] Image not labelled: {error}")
            return (image, False)


class ImprintExportC2paPng:
    """Write a final labelled PNG, adding a C2PA manifest when available.

    A PNG/JUMBF C2PA manifest can only survive in exact encoded PNG bytes. This
    output node asks ImprintAI to apply the label and, when configured, attach
    the already-anchored assertion without re-anchoring. It writes those exact
    response bytes into ComfyUI's output directory and deliberately exposes no
    IMAGE output that could be re-encoded by a native Save Image node.
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE",),
                "api_key": ("STRING", {"default": "", "multiline": False}),
                "txid": ("STRING", {"default": "", "multiline": False}),
                "anchor_ready": ("BOOLEAN", {"default": False}),
                "filename_prefix": ("STRING", {"default": "imprint", "multiline": False}),
            },
            "optional": {
                "stego_method": (
                    ["imprint-stego-v1", "imprint-stego-v3", "imprint-stego-v4"],
                    {"default": "imprint-stego-v1"},
                ),
                # redundancy only applies to imprint-stego-v1
                "redundancy": (["low", "medium", "high"], {"default": "medium"}),
                "api_url": ("STRING", {"default": "https://imprintai.link", "multiline": False}),
                "txpass": ("TXPASS_CONNECTION",),
            },
        }

    RETURN_TYPES = ("STRING", "BOOLEAN", "STRING")
    RETURN_NAMES = ("labelled_png_path", "exported", "c2pa_status")
    FUNCTION = "export_png"
    CATEGORY = "Imprint/Provenance"
    OUTPUT_NODE = True

    def export_png(
        self,
        image,
        api_key: str,
        txid: str,
        anchor_ready: bool,
        stego_method: str = "imprint-stego-v1",
        redundancy: str = "medium",
        filename_prefix: str = "imprint",
        api_url: str = "https://imprintai.link",
        txpass: Any = None,
    ):
        if not anchor_ready:
            print(
                "[Imprint] Labelled PNG not exported: anchor_ready is false. "
                "Only a completed real provenance anchor may be labelled."
            )
            return ("", False, "")
        if stego_method not in SUPPORTED_STEGO_METHODS:
            print(
                f"[Imprint] Labelled PNG not exported: unsupported stego method '{stego_method}'. "
                "Choose imprint-stego-v1, imprint-stego-v3, or imprint-stego-v4."
            )
            return ("", False, "")
        normalised_txid = (txid or "").strip().lower()
        if not TXID_PATTERN.fullmatch(normalised_txid):
            print("[Imprint] Labelled PNG not exported: provenance reference must be 64 hexadecimal characters.")
            return ("", False, "")
        if txpass is not None:
            _require_txpass_account(txpass)
            api_key = ""
            api_url = IMPRINT_TXPASS_ORIGIN
        else:
            api_key = _resolve_api_key(api_key)
        if txpass is None and not api_key:
            print("[Imprint] Labelled PNG not exported: no API key provided.")
            return ("", False, "")
        if txpass is None:
            api_url = _api_origin(api_url)
            if not api_url:
                return ("", False, "")

        use_v3 = stego_method in ("imprint-stego-v3", "imprint-stego-v4")

        try:
            width, height, rgba, _channels = _single_image_to_rgba(image)

            if use_v3:
                # The server applies the luminance-domain watermark after its
                # canonical-pixel-hash eligibility check. Send original pixels.
                capacity_error = (_check_v4_carrier if stego_method == "imprint-stego-v4" else _check_v3_carrier)(rgba, width, height)
                if capacity_error:
                    print(f"[Imprint] Labelled PNG not exported: {capacity_error}")
                    return ("", False, "")
            else:
                if redundancy not in REDUNDANCY_COPIES:
                    print("[Imprint] Labelled PNG not exported: redundancy must be low, medium, or high.")
                    return ("", False, "")
                capacity_error = _check_label_capacity(rgba, redundancy, len(normalised_txid))
                if capacity_error:
                    print(f"[Imprint] Labelled PNG not exported: {capacity_error}")
                    return ("", False, "")

            # The server receives PNG bytes and returns the same pixels with the
            # steganographic label (v1 or v3) embedded and a C2PA/JUMBF manifest
            # attached. It looks up the existing assertion by txid and API-key
            # owner, so no second blockchain anchor is created.
            try:
                from PIL import Image
            except ImportError as error:
                raise RuntimeError(
                    "Imprint C2PA export requires Pillow, which is included with ComfyUI."
                ) from error

            encoded = io.BytesIO()
            Image.frombytes("RGBA", (width, height), bytes(rgba)).save(encoded, format="PNG")
            post_data = {
                "txid": normalised_txid,
                "stegoMethod": stego_method,
            }
            if not use_v3:
                post_data["redundancy"] = redundancy
            files = {"image": ("imprint-source.png", encoded.getvalue(), "image/png")}
            if txpass is not None:
                try:
                    response = txpass.request(
                        "POST", f"{api_url}/api/c2pa/label",
                        data=post_data, files=files, timeout=60,
                    )
                except Exception as error:
                    if not hasattr(error, "code"):
                        raise
                    print(f"[Imprint] Labelled PNG not exported: {error.message}")
                    return ("", False, "")
            else:
                response = requests.post(
                    f"{api_url.rstrip('/')}/api/c2pa/label",
                    data=post_data,
                    files=files,
                    headers={"x-api-key": api_key},
                    timeout=60,
                    allow_redirects=False,
                )
            if not getattr(response, "ok", False):
                try:
                    detail = response.json().get("error", "Unknown error")
                except (ValueError, AttributeError):
                    detail = "Unknown error"
                print(f"[Imprint] Labelled PNG not exported: {detail}")
                return ("", False, "")

            # Header names are case-insensitive, and not every mapping is.
            response_headers = {
                str(name).lower(): value
                for name, value in getattr(response, "headers", {}).items()
            }
            status = response_headers.get("x-imprint-c2pa-status", "").strip().lower()
            if status not in {"signed", "not-configured", "failed"}:
                print("[Imprint] Labelled PNG not exported: invalid signing status.")
                return ("", False, "")

            try:
                import folder_paths
            except ImportError as error:
                raise RuntimeError(
                    "Imprint C2PA export must run inside a ComfyUI installation."
                ) from error

            output_dir = os.path.abspath(folder_paths.get_output_directory())
            safe_prefix = re.sub(r"[^A-Za-z0-9_.-]+", "_", filename_prefix.strip() or "imprint")
            output_path = os.path.join(
                output_dir, f"{safe_prefix}_{normalised_txid[:12]}.png"
            )
            if os.path.commonpath([output_dir, os.path.abspath(output_path)]) != output_dir:
                raise ValueError("filename_prefix must resolve inside ComfyUI's output directory.")
            os.makedirs(os.path.dirname(output_path), exist_ok=True)
            with open(output_path, "wb") as output_file:
                output_file.write(response.content)

            method_label = stego_method if use_v3 else f"imprint-stego-v1 ({redundancy} redundancy)"
            if status == "signed":
                print(
                    f"[Imprint] Exported labelled PNG with a cryptographically signed "
                    f"C2PA manifest ({method_label}): {output_path}. "
                    "Public trust depends on the verifier."
                )
            else:
                print(
                    f"[Imprint] Exported labelled PNG ({method_label}): {output_path}. "
                    "C2PA signature unavailable."
                )
            return (output_path, True, status)
        except (ImportError, RuntimeError, ValueError, OSError, requests.exceptions.RequestException) as error:
            print(f"[Imprint] Labelled PNG not exported: {error}")
            return ("", False, "")


class ImprintVerify:
    """
    Verify a blockchain transaction ID and retrieve metadata.
    """
    
    def __init__(self):
        pass
    
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "txid": ("STRING", {"default": "", "multiline": False}),
            },
            "optional": {
                "api_url": ("STRING", {"default": "https://imprintai.link", "multiline": False}),
            }
        }
    
    RETURN_TYPES = ("BOOLEAN", "STRING")
    RETURN_NAMES = ("valid", "metadata_json")
    FUNCTION = "verify_txid"
    CATEGORY = "Imprint/Provenance"
    
    def verify_txid(
        self,
        txid: str,
        api_url: str = "https://imprintai.link"
    ) -> Tuple[bool, str]:
        """Verify a transaction and return metadata."""
        
        if not txid or not TXID_PATTERN.fullmatch(txid):
            print("[Imprint] Invalid txid format")
            return (False, "{}")
        api_url = _api_origin(api_url)
        if not api_url:
            return (False, "{}")
        
        try:
            response = requests.get(
                f"{api_url}/api/verify/{txid}",
                timeout=30,
                allow_redirects=False,
            )
            
            result = response.json()
            
            if result.get("valid"):
                # The public endpoint calls this C2PA object an assertion.
                # Keep the node output aligned with that current contract.
                assertion = result.get("assertion", {})
                print(f"[Imprint] Verified txid: {txid}")
                return (True, json.dumps(assertion, indent=2))
            else:
                error = result.get("error", "Not found")
                print(f"[Imprint] Verification failed: {error}")
                return (False, "{}")
                
        except requests.exceptions.RequestException as e:
            print(f"[Imprint] Request failed: {str(e)}")
            return (False, "{}")


class ImprintAPIKey:
    """
    Load Imprint API key from environment variable.
    Set IMPRINT_API_KEY in your environment or ComfyUI startup script.
    """
    
    def __init__(self):
        pass
    
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {},
            "optional": {
                "env_var_name": ("STRING", {"default": "IMPRINT_API_KEY", "multiline": False}),
            }
        }
    
    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("api_key",)
    FUNCTION = "get_key"
    CATEGORY = "Imprint/Provenance"
    
    def get_key(self, env_var_name: str = "IMPRINT_API_KEY") -> Tuple[str]:
        """Return a reference to the saved key, never the key itself.

        The Log and Export nodes read the key just before sending it, so other
        nodes in a workflow cannot see it.
        """
        name = (env_var_name or "").strip()
        if not API_KEY_ENV_NAME.fullmatch(name):
            print(
                "[Imprint] Warning: env_var_name must be IMPRINT_API_KEY or start "
                "with IMPRINT_API_KEY_. No key was loaded."
            )
            return ("",)
        if not os.getenv(name, "").strip():
            print(f"[Imprint] Warning: {name} not set")
            return ("",)
        print(f"[Imprint] Using the API key saved in {name}")
        return (API_KEY_ENV_PREFIX + name,)


NODE_CLASS_MAPPINGS = {
    "ImprintLog": ImprintLog,
    "ImprintLabel": ImprintLabel,
    "ImprintExportC2paPng": ImprintExportC2paPng,
    "ImprintVerify": ImprintVerify,
    "ImprintAPIKey": ImprintAPIKey,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "ImprintLog": "Imprint - Log Provenance",
    "ImprintLabel": "Imprint - Label Image",
    "ImprintExportC2paPng": "Imprint - Export Labelled PNG (+ C2PA)",
    "ImprintVerify": "Imprint - Verify Transaction",
    "ImprintAPIKey": "Imprint - API Key",
}
