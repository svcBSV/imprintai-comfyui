"""Focused contract checks for the bundled ComfyUI nodes.

Run with: python tests/comfyui_nodes.test.py
"""

import importlib.util
import hashlib
import json
import pathlib
import sys
import tempfile
import types
import unittest
import base64
import tomllib
from unittest.mock import Mock, patch


NODE_PATH = pathlib.Path(__file__).parents[1] / "imprint_nodes.py"
requests_stub = types.ModuleType("requests")
requests_stub.exceptions = types.SimpleNamespace(
    RequestException=RuntimeError,
)
requests_stub.post = None
requests_stub.get = None
sys.modules.setdefault("requests", requests_stub)
spec = importlib.util.spec_from_file_location("imprint_nodes", NODE_PATH)
nodes = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = nodes
spec.loader.exec_module(nodes)


class Response:
    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


class ComfyNodeContractTests(unittest.TestCase):
    def test_public_distribution_versions_and_repository_match(self):
        root = NODE_PATH.parent
        pyproject = tomllib.loads((root / "pyproject.toml").read_text())
        release = json.loads((root / "release.json").read_text())

        self.assertEqual(nodes.__version__, "1.3.2")
        self.assertEqual(pyproject["project"]["version"], nodes.__version__)
        self.assertEqual(release["version"], nodes.__version__)
        self.assertEqual(
            pyproject["project"]["urls"]["Repository"],
            release["repository"],
        )
        self.assertEqual(release["registryStatus"], "pending-review")
        self.assertEqual(release["registrySubmittedVersion"], "1.3.2")
        self.assertEqual(
            pyproject["tool"]["comfy"]["PublisherId"],
            "imprintai",
        )

    def test_log_node_derives_hashes_without_manual_hash_inputs(self):
        inputs = nodes.ImprintLog.INPUT_TYPES()
        optional_inputs = inputs["optional"]

        self.assertNotIn("output_hash", optional_inputs)
        self.assertNotIn("canonical_pixel_hash", optional_inputs)
        self.assertNotIn("input_summary_hash", optional_inputs)
        self.assertEqual(
            nodes.ImprintLog.RETURN_NAMES,
            (
                "txid",
                "anchor_ready",
                "output_hash",
                "canonical_pixel_hash",
                "input_summary_hash",
            ),
        )

    def test_pending_anchor_polls_until_reference_is_ready(self):
        txid = "c" * 64
        response = Response({
            "success": True,
            "job_id": "job-123",
            "status": "pending",
            "status_url": "/api/status/job-123",
        })
        pending = Response({"status": "pending", "txid": None})
        ready = Response({"status": "broadcast", "txid": txid})
        with patch.object(nodes.requests, "post", return_value=response), patch.object(
            nodes.requests, "get", side_effect=[pending, ready]
        ), patch.object(nodes.time, "sleep"):
            actual, success, output_hash, canonical_hash, input_hash = nodes.ImprintLog().log_metadata(
                model="SDXL", api_key="key"
            )
        self.assertEqual(actual, txid)
        self.assertTrue(success)
        self.assertEqual(output_hash, "")
        self.assertEqual(canonical_hash, "")
        self.assertRegex(input_hash, r"^[a-f0-9]{64}$")

    def test_pending_anchor_failure_never_returns_job_id(self):
        response = Response({
            "success": True,
            "job_id": "job-123",
            "status": "pending",
        })
        failed = Response({"status": "failed", "txid": None, "error": "provider failed"})
        with patch.object(nodes.requests, "post", return_value=response), patch.object(
            nodes.requests, "get", return_value=failed
        ):
            actual, success, _, _, _ = nodes.ImprintLog().log_metadata(
                model="SDXL", api_key="key"
            )
        self.assertEqual(actual, "")
        self.assertFalse(success)

    def test_pending_mock_anchor_stays_unready(self):
        response = Response({
            "success": True,
            "job_id": "job-123",
            "status_url": "/api/status/job-123",
        })
        mock_status = Response({
            "status": "broadcast",
            "txid": "d" * 64,
            "mock": True,
        })
        with patch.object(nodes.requests, "post", return_value=response), patch.object(
            nodes.requests, "get", return_value=mock_status
        ):
            actual, success, _, _, _ = nodes.ImprintLog().log_metadata(
                model="SDXL", api_key="key"
            )
        self.assertEqual(actual, "")
        self.assertFalse(success)

    def test_status_poll_timeout_returns_no_reference(self):
        clock = Mock(side_effect=[0.0, 0.0, 1.0, 1.0])
        with patch.object(
            nodes.requests,
            "get",
            return_value=Response({"status": "pending", "txid": None}),
        ):
            txid, reason = nodes._poll_for_provenance_reference(
                "https://imprintai.link",
                "/api/status/job-123",
                "job-123",
                "key",
                timeout_seconds=1.0,
                sleep_fn=lambda _delay: None,
                monotonic_fn=clock,
            )
        self.assertEqual(txid, "")
        self.assertEqual(reason, "timeout")

    def test_external_status_url_falls_back_to_api_origin(self):
        self.assertEqual(
            nodes._status_endpoint(
                "https://imprintai.link/",
                "https://attacker.invalid/collect",
                "job-123",
            ),
            "https://imprintai.link/api/status/job-123",
        )

    def test_immediate_anchor_returns_transaction_id(self):
        txid = "a" * 64
        response = Response({"success": True, "txid": txid})
        with patch.object(nodes.requests, "post", return_value=response) as post:
            actual, success, output_hash, canonical_hash, input_hash = nodes.ImprintLog().log_metadata(
                model="SDXL", api_key="key"
            )
        self.assertEqual(actual, txid)
        self.assertTrue(success)
        self.assertEqual(post.call_args.kwargs["json"]["software_agent"], "ComfyUI")
        self.assertEqual(post.call_args.kwargs["json"]["model"], "SDXL")
        self.assertEqual(output_hash, "")
        self.assertEqual(canonical_hash, "")
        self.assertRegex(input_hash, r"^[a-f0-9]{64}$")

    def test_immediate_invalid_reference_is_not_ready(self):
        response = Response({"success": True, "txid": "job-123"})
        with patch.object(nodes.requests, "post", return_value=response):
            actual, success, _, _, _ = nodes.ImprintLog().log_metadata(
                model="SDXL", api_key="key"
            )
        self.assertEqual(actual, "")
        self.assertFalse(success)

    def test_disabled_logging_makes_no_request_but_returns_derived_hashes(self):
        with patch.object(nodes.requests, "post") as post:
            txid, ready, output_hash, canonical_hash, input_hash = nodes.ImprintLog().log_metadata(
                model="SDXL",
                api_key="",
                enable_logging=False,
                prompt="a test prompt",
                workflow_inputs_json='{"seed": 42, "steps": 30}',
            )
        post.assert_not_called()
        self.assertEqual(txid, "")
        self.assertFalse(ready)
        self.assertEqual(output_hash, "")
        self.assertEqual(canonical_hash, "")
        self.assertRegex(input_hash, r"^[a-f0-9]{64}$")

    @unittest.skipIf(
        nodes.AESGCM is None, "cryptography is required for prompt encryption tests"
    )
    def test_prompt_encryption_envelope_round_trip_has_protocol_fields(self):
        """Fixed randomness gives a portable helper-level protocol vector."""
        random_values = [
            b"\x01" * 16, b"\x02" * 32, b"\x03" * 12,
            b"\x04" * 12, b"\x05" * 16,
        ]
        with patch.object(nodes.os, "urandom", side_effect=random_values):
            envelope, summary_salt = nodes._encrypt_prompts(
                "a river at dusk", "low quality", "passphrase", "test passphrase"
            )

        self.assertEqual(envelope["protocol"], "imprint-prompt-enc-v1")
        self.assertEqual(envelope["alg"], "A256GCM")
        self.assertEqual(envelope["kdf"]["name"], "PBKDF2-SHA256")
        self.assertEqual(envelope["kdf"]["salt"], "AQEBAQEBAQEBAQEBAQEBAQ==")
        self.assertEqual(envelope["kdf"]["iterations"], 310000)
        self.assertEqual(envelope["iv"], "BAQEBAQEBAQEBAQE")
        self.assertEqual(envelope["wrap"]["iv"], "AwMDAwMDAwMDAwMD")
        self.assertEqual(summary_salt, b"\x05" * 16)
        self.assertEqual(
            envelope["wrap"]["ciphertext"],
            "7/JOro2T2cJaPyWn5gHcwuQWbjVP2P7MK8+iu2ycabo/K6ko5dvaK8Iqkja+RdxQ",
        )
        self.assertEqual(
            envelope["ciphertext"],
            "f26/a5kq5DPrO4eS2S5p0jmI+6XtXLsKy6NUsL/CK/UQzkROoANmezTrxxWSN5qM04psxtpwZIdAF1gTDVSnhnaLQWoLUOuS+Kul",
        )
        self.assertEqual(envelope["inputFingerprint"], {
            "alg": "SHA-256",
            "salt": "BQUFBQUFBQUFBQUFBQUFBQ==",
            "value": "gQbLAWNQbeSeDpzMwjbOMeOc+TV614XYT5BkbWbUU0A=",
        })

        # Independently unwrap/decrypt with the documented canonical AAD.
        kdf = nodes.PBKDF2HMAC(
            algorithm=nodes.SHA256(), length=32,
            salt=base64.b64decode(envelope["kdf"]["salt"]), iterations=310000
        )
        kek = kdf.derive(b"test passphrase")
        aad = json.dumps({
            "alg": "A256GCM", "kdf": envelope["kdf"],
            "protocol": "imprint-prompt-enc-v1",
        }, sort_keys=True, separators=(",", ":")).encode("utf-8")
        dek = nodes.AESGCM(kek).decrypt(
            base64.b64decode(envelope["wrap"]["iv"]),
            base64.b64decode(envelope["wrap"]["ciphertext"]),
            aad,
        )
        plaintext = nodes.AESGCM(dek).decrypt(
            base64.b64decode(envelope["iv"]),
            base64.b64decode(envelope["ciphertext"]),
            aad,
        )
        self.assertEqual(
            plaintext,
            b'{"negativePrompt":"low quality","prompt":"a river at dusk"}',
        )

    def test_prompt_envelope_shape_and_size_are_enforced(self):
        envelope = {
            "protocol": "imprint-prompt-enc-v1",
            "alg": "A256GCM",
            "kdf": {"name": "raw-32"},
            "wrap": {"alg": "A256GCM", "iv": "a", "ciphertext": "b"},
            "iv": "c",
            "ciphertext": "x" * 8192,
            "inputFingerprint": {"alg": "SHA-256", "salt": "d", "value": "e"},
        }
        with self.assertRaisesRegex(ValueError, "8192-byte"):
            nodes._validate_generated_prompt_envelope(envelope)
        envelope["ciphertext"] = "x"
        nodes._validate_generated_prompt_envelope(envelope)
        envelope["unexpected"] = True
        with self.assertRaisesRegex(ValueError, "protocol shape"):
            nodes._validate_generated_prompt_envelope(envelope)

    def test_encrypted_mode_rejects_nested_prompt_workflow_metadata(self):
        with patch.object(nodes.requests, "post") as post:
            result = nodes.ImprintLog().log_metadata(
                model="SDXL",
                api_key="key",
                prompt="confidential prompt",
                encrypt_prompts=True,
                prompt_encryption_method="passphrase",
                prompt_encryption_passphrase="passphrase",
                workflow_inputs_json='{"sampler":{"negative_prompt":"leak"}}',
            )
        post.assert_not_called()
        self.assertEqual(result, ("", False, "", "", ""))

    @unittest.skipIf(
        nodes.AESGCM is None, "cryptography is required for prompt encryption tests"
    )
    def test_prompt_encryption_multibyte_plaintext_boundary(self):
        # 2030 two-byte code points plus JSON framing remains below 4096 bytes.
        nodes._encrypt_prompts("é" * 2030, "", "passphrase", "passphrase")
        with self.assertRaisesRegex(ValueError, "4096-byte"):
            nodes._encrypt_prompts("é" * 2048, "", "passphrase", "passphrase")

    @unittest.skipIf(
        nodes.AESGCM is None, "cryptography is required for prompt encryption tests"
    )
    def test_encrypted_prompt_request_never_contains_plaintext(self):
        captured = {}

        def capture_post(_url, json=None, **_kwargs):
            captured["payload"] = json
            return Response({"success": True, "txid": "a" * 64})

        with patch.object(nodes.requests, "post", side_effect=capture_post):
            txid, ready, _, _, input_hash = nodes.ImprintLog().log_metadata(
                model="SDXL",
                api_key="key",
                prompt="confidential prompt",
                negative_prompt="private negative",
                encrypt_prompts=True,
                prompt_encryption_method="passphrase",
                prompt_encryption_passphrase="correct horse battery staple",
            )
        self.assertEqual(txid, "a" * 64)
        self.assertTrue(ready)
        self.assertRegex(input_hash, r"^[a-f0-9]{64}$")
        encoded = json.dumps(captured["payload"])
        self.assertNotIn("confidential prompt", encoded)
        self.assertNotIn("private negative", encoded)
        self.assertNotIn("prompt", captured["payload"])
        self.assertNotIn("negative_prompt", captured["payload"])
        envelope = captured["payload"]["encryptedPrompts"]
        self.assertEqual(envelope["kdf"]["name"], "PBKDF2-SHA256")

    def test_prompt_encryption_refuses_missing_key_without_request(self):
        with patch.object(nodes.requests, "post") as post:
            result = nodes.ImprintLog().log_metadata(
                model="SDXL",
                api_key="key",
                prompt="never upload this",
                encrypt_prompts=True,
                prompt_encryption_method="passphrase",
            )
        post.assert_not_called()
        self.assertEqual(result, ("", False, "", "", ""))

    def test_prompt_encryption_enforces_utf8_byte_limit_without_request(self):
        with patch.object(nodes.requests, "post") as post:
            result = nodes.ImprintLog().log_metadata(
                model="SDXL",
                api_key="key",
                prompt="é" * 3000,
                encrypt_prompts=True,
                prompt_encryption_method="passphrase",
                prompt_encryption_passphrase="passphrase",
            )
        post.assert_not_called()
        self.assertEqual(result, ("", False, "", "", ""))

    def test_mock_response_is_not_eligible_for_labelling(self):
        response = Response({"success": True, "txid": "b" * 64, "mock": True})
        with patch.object(nodes.requests, "post", return_value=response):
            txid, ready, _, _, _ = nodes.ImprintLog().log_metadata(
                model="SDXL", api_key="key"
            )
        self.assertEqual(txid, "")
        self.assertFalse(ready)

    def test_exact_output_hash_comes_only_from_file_bytes(self):
        with tempfile.TemporaryDirectory() as folder, \
                tempfile.NamedTemporaryFile(dir=folder) as output:
            output.write(b"exact encoded image bytes")
            output.flush()
            comfy = types.ModuleType("folder_paths")
            for kind in ("output", "input", "temp"):
                setattr(comfy, f"get_{kind}_directory", lambda: folder)
            with patch.dict(sys.modules, {"folder_paths": comfy}), \
                    patch.object(nodes.requests, "post") as post:
                _, ready, output_hash, _, _ = nodes.ImprintLog().log_metadata(
                    model="SDXL",
                    api_key="",
                    enable_logging=False,
                    output_file_path=output.name,
                )
        post.assert_not_called()
        self.assertFalse(ready)
        self.assertEqual(
            output_hash,
            hashlib.sha256(b"exact encoded image bytes").hexdigest(),
        )

    def test_lsb_embedding_preserves_icph1_and_uses_prov_payload(self):
        width, height = 64, 64
        rgba = bytearray([120, 121, 122, 255] * (width * height))
        before = nodes._canonical_pixel_hash_from_rgba(width, height, rgba)
        txid = "c" * 64
        payload = b"PROV" + bytes([len(txid)]) + txid.encode("ascii")
        self.assertIsNone(nodes._check_label_capacity(rgba, "medium"))

        capacity = (len(rgba) * 3) // 4
        spacing = capacity // 6
        for copy_index in range(nodes.REDUNDANCY_COPIES["medium"]):
            self.assertTrue(
                nodes._encode_payload_into_rgba(rgba, payload, copy_index * spacing)
            )

        self.assertEqual(
            before, nodes._canonical_pixel_hash_from_rgba(width, height, rgba)
        )

        decoded_bits = []
        for index in range(0, len(rgba)):
            if (index + 1) % 4 != 0:
                decoded_bits.append(str(rgba[index] & 1))
            if len(decoded_bits) == len(payload) * 8:
                break
        decoded = bytes(
            int("".join(decoded_bits[offset:offset + 8]), 2)
            for offset in range(0, len(decoded_bits), 8)
        )
        self.assertEqual(decoded, payload)

    def test_label_node_refuses_unready_or_invalid_inputs(self):
        original_image = object()
        unchanged, labelled = nodes.ImprintLabel().embed_txid(
            original_image, "job-123", False
        )
        self.assertIs(unchanged, original_image)
        self.assertFalse(labelled)
        unchanged, labelled = nodes.ImprintLabel().embed_txid(
            original_image, "not-a-txid", True
        )
        self.assertIs(unchanged, original_image)
        self.assertFalse(labelled)

    def test_label_node_normalises_txid_before_embedding(self):
        width, height = 64, 64
        rgba = bytearray([120, 121, 122, 255] * (width * height))
        txid = "D" * 64
        with patch.object(
            nodes,
            "_single_image_to_rgba",
            return_value=(width, height, rgba, 3),
        ), patch.object(
            nodes,
            "_rgba_to_single_image",
            return_value="labelled-image",
        ):
            labelled_image, labelled = nodes.ImprintLabel().embed_txid(
                object(), f"  {txid}  ", True,
                stego_method="imprint-stego-v1", redundancy="low",
            )

        self.assertTrue(labelled)
        self.assertEqual(labelled_image, "labelled-image")
        bits = []
        for index in range(len(rgba)):
            if (index + 1) % 4 != 0:
                bits.append(str(rgba[index] & 1))
            if len(bits) == (4 + 1 + 64) * 8:
                break
        payload = bytes(
            int("".join(bits[offset:offset + 8]), 2)
            for offset in range(0, len(bits), 8)
        )
        self.assertEqual(payload, b"PROV" + bytes([64]) + txid.lower().encode("ascii"))

    def test_robust_capacity_check_rejects_small_images(self):
        self.assertIsNotNone(nodes._check_robust_label_capacity(383, 384))
        self.assertIsNotNone(nodes._check_robust_label_capacity(384, 383))
        self.assertIsNone(nodes._check_robust_label_capacity(384, 384))
        self.assertIsNone(nodes._check_robust_label_capacity(1024, 1024))

    def test_v2_is_not_offered_or_accepted(self):
        methods = nodes.ImprintLabel.INPUT_TYPES()["optional"]["stego_method"][0]
        export_methods = nodes.ImprintExportC2paPng.INPUT_TYPES()["optional"]["stego_method"][0]
        self.assertEqual(methods, ["imprint-stego-v1", "imprint-stego-v3", "imprint-stego-v4"])
        self.assertEqual(export_methods, ["imprint-stego-v1", "imprint-stego-v3", "imprint-stego-v4"])
        self.assertNotIn("imprint-stego-v2", methods)
        self.assertNotIn("imprint-stego-v2", export_methods)
        original_image = object()
        unchanged, labelled = nodes.ImprintLabel().embed_txid(
            original_image, "e" * 64, True, stego_method="imprint-stego-v2"
        )
        self.assertIs(unchanged, original_image)
        self.assertFalse(labelled)

    def test_v3_label_node_refuses_small_image(self):
        # A 300×300 image is below the v3 minimum.
        width, height = 300, 300
        rgba = bytearray([100, 120, 140, 255] * (width * height))
        original_image = object()
        with patch.object(
            nodes,
            "_single_image_to_rgba",
            return_value=(width, height, rgba, 3),
        ):
            result_image, labelled = nodes.ImprintLabel().embed_txid(
                original_image, "e" * 64, True,
                stego_method="imprint-stego-v3",
            )
        self.assertFalse(labelled)
        self.assertIs(result_image, original_image)

    def test_invisible_v3_label_node_embeds_with_bounded_modulation(self):
        width, height = 768, 768
        rgba = bytearray()
        for y in range(height):
            for x in range(width):
                v = 100 + (x % 31) + (y % 23)
                rgba += bytes([v, v + 10, v + 20, 255])
        original = bytes(rgba)

        with patch.object(
            nodes, "_single_image_to_rgba",
            return_value=(width, height, rgba, 3),
        ), patch.object(
            nodes,
            "_rgba_to_single_image",
            return_value="labelled-image",
        ):
            labelled_image, labelled = nodes.ImprintLabel().embed_txid(
                object(), "a1b2c3d4" * 8, True,
                stego_method="imprint-stego-v3",
            )

        self.assertTrue(labelled)
        self.assertEqual(labelled_image, "labelled-image")
        self.assertIn(
            "imprint-stego-v3",
            nodes.ImprintLabel.INPUT_TYPES()["optional"]["stego_method"][0],
        )
        largest_change = max(
            abs(rgba[index] - original[index]) for index in range(len(rgba))
        )
        self.assertGreater(largest_change, 0)
        self.assertLessEqual(largest_change, 7)

    def test_invisible_v3_preflight_rejects_small_images(self):
        width, height = 511, 511
        rgba = bytearray([128, 128, 128, 255] * (width * height))
        error = nodes._check_v3_carrier(rgba, width, height)
        self.assertIsNotNone(error)
        self.assertIn("512", error)

    def test_sparse_safe_v4_label_and_export_preflight(self):
        width = height = 768
        rgba = bytearray()
        for y in range(height):
            for x in range(width):
                v = 100 + (x % 31) + (y % 23)
                rgba += bytes([v, v + 10, v + 20, 255])
        # One fixed cell is intentionally unsuitable; it must stay untouched.
        tile = nodes._v3_tile_for_replica(33, 7, 11)
        x0, x1, y0, y1 = nodes._v3_cell_rect(width, height, tile)
        for y in range(y0, y1):
            for x in range(x0, x1):
                off = (y * width + x) * 4
                rgba[off:off + 3] = bytes([128] * 3)
        self.assertIsNone(nodes._check_v4_carrier(rgba, width, height))
        original = bytes(rgba)
        with patch.object(nodes, "_single_image_to_rgba", return_value=(width, height, rgba, 3)), patch.object(
            nodes, "_rgba_to_single_image", return_value="v4-output"
        ):
            output, labelled = nodes.ImprintLabel().embed_txid(
                object(), "a1b2c3d4" * 8, True, stego_method="imprint-stego-v4"
            )
        self.assertTrue(labelled)
        self.assertEqual(output, "v4-output")
        self.assertLessEqual(max(abs(rgba[i] - original[i]) for i in range(len(rgba))), 7)
        for y in range(y0, y1):
            for x in range(x0, x1):
                off = (y * width + x) * 4
                self.assertEqual(rgba[off:off + 4], original[off:off + 4])
        smooth = bytearray([128, 128, 128, 255] * width * height)
        with patch.object(nodes, "_single_image_to_rgba", return_value=(width, height, smooth, 3)), patch.object(nodes.requests, "post") as post:
            path, exported, status = nodes.ImprintExportC2paPng().export_png(
                object(), "offline-only", "a" * 64, True, stego_method="imprint-stego-v4"
            )
        post.assert_not_called()
        self.assertFalse(exported)
        self.assertEqual(path, "")

    def test_invisible_v3_preflight_accepts_textured_carrier(self):
        width, height = 768, 768
        rgba = bytearray()
        for y in range(height):
            for x in range(width):
                v = 100 + (x % 31) + (y % 23)
                rgba += bytes([v, v + 10, v + 20, 255])
        self.assertIsNone(nodes._check_v3_carrier(rgba, width, height))
        nodes._embed_v3_txid(rgba, width, height, "a1b2c3d4" * 8)

    def test_robust_crc32_matches_reference_vector(self):
        # CRC-32 of b"\x00" * 4 is a known IEEE 802.3 value.
        self.assertEqual(nodes._robust_crc32(b""), 0x00000000)
        self.assertEqual(nodes._robust_crc32(b"\x00" * 4), 0x2144DF1C)

    def test_c2pa_export_refuses_unready_anchor_without_request(self):
        original_image = object()
        with patch.object(nodes.requests, "post") as post:
            path, exported, status = nodes.ImprintExportC2paPng().export_png(
                original_image, "key", "a" * 64, False
            )
        post.assert_not_called()
        self.assertEqual(path, "")
        self.assertFalse(exported)
        self.assertEqual(status, "")
        self.assertEqual(
            nodes.ImprintExportC2paPng.RETURN_NAMES,
            ("labelled_png_path", "exported", "c2pa_status"),
        )
        self.assertNotIn("IMAGE", nodes.ImprintExportC2paPng.RETURN_TYPES)

    def test_c2pa_export_writes_labelled_png_when_signature_unavailable(self):
        import types as _types

        width, height = 64, 64
        rgba = bytearray([120, 121, 122, 255] * (width * height))
        txid = "b" * 64
        returned_png = b"UNSIGNED_LABELLED_PNG"

        class FakeResponse:
            ok = True
            content = returned_png
            headers = {"X-Imprint-C2PA-Status": "not-configured"}

        class _FakePILImg:
            def save(self, buf, format=None):
                buf.write(b"FAKE_PNG_BYTES")

        fake_pil_image_mod = _types.ModuleType("PIL.Image")
        fake_pil_image_mod.frombytes = lambda mode, size, data: _FakePILImg()
        fake_pil_mod = _types.ModuleType("PIL")
        fake_pil_mod.Image = fake_pil_image_mod

        with tempfile.TemporaryDirectory() as output_dir:
            fake_folder_paths = _types.ModuleType("folder_paths")
            fake_folder_paths.get_output_directory = lambda: output_dir
            with patch.object(nodes.requests, "post", return_value=FakeResponse()), \
                 patch.object(
                     nodes, "_single_image_to_rgba",
                     return_value=(width, height, rgba, 3),
                 ), \
                 patch.dict("sys.modules", {
                     "folder_paths": fake_folder_paths,
                     "PIL": fake_pil_mod,
                     "PIL.Image": fake_pil_image_mod,
                 }):
                path, exported, status = nodes.ImprintExportC2paPng().export_png(
                    object(),
                    api_key="testkey",
                    txid=txid,
                    anchor_ready=True,
                    filename_prefix="unsigned",
                )

            self.assertTrue(exported)
            self.assertEqual(status, "not-configured")
            self.assertEqual(pathlib.Path(path).read_bytes(), returned_png)

    def test_c2pa_export_v3_forwards_stego_method_and_skips_v1_capacity(self):
        """ImprintExportC2paPng with v3 forwards the method."""
        import types as _types
        import io as _io

        width, height = 512, 512
        rgba = bytearray()
        for y in range(height):
            for x in range(width):
                v = 100 + (x % 31) + (y % 23)
                rgba += bytes([v, v + 10, v + 20, 255])
        txid = "a1b2c3d4" * 8

        captured = {}

        class FakeResponse:
            ok = True
            content = b"PNG_DATA"
            headers = {"X-Imprint-C2PA-Status": "signed"}

            def json(self):
                return {}

        fake_folder_paths = _types.ModuleType("folder_paths")
        fake_folder_paths.get_output_directory = lambda: "/tmp/imprint_test_output"

        # Minimal PIL.Image stub — only the frombytes path is exercised here.
        class _FakePILImg:
            def save(self, buf, format=None):
                buf.write(b"FAKE_PNG_BYTES")

        fake_pil_image_mod = _types.ModuleType("PIL.Image")
        fake_pil_image_mod.frombytes = lambda mode, size, data: _FakePILImg()
        fake_pil_mod = _types.ModuleType("PIL")
        fake_pil_mod.Image = fake_pil_image_mod

        def fake_post(url, data=None, files=None, headers=None, timeout=None, allow_redirects=True):
            captured["data"] = data
            captured["files"] = files
            return FakeResponse()

        with patch.object(nodes.requests, "post", side_effect=fake_post), \
             patch.object(
                 nodes, "_single_image_to_rgba",
                 return_value=(width, height, rgba, 3),
             ), \
             patch.dict("sys.modules", {
                 "folder_paths": fake_folder_paths,
                 "PIL": fake_pil_mod,
                 "PIL.Image": fake_pil_image_mod,
             }):
            path, exported, status = nodes.ImprintExportC2paPng().export_png(
                object(),
                api_key="testkey",
                txid=txid,
                anchor_ready=True,
                stego_method="imprint-stego-v3",
                filename_prefix="test",
            )

        self.assertTrue(exported, "export_png should succeed with a signed response")
        self.assertEqual(status, "signed")
        # stegoMethod must be forwarded to the server
        self.assertEqual(captured["data"].get("stegoMethod"), "imprint-stego-v3")
        # redundancy should not be forwarded for v3
        self.assertNotIn("redundancy", captured["data"])
        # The image file must have been sent
        self.assertIn("image", captured["files"])

    def test_c2pa_export_v3_rejects_small_carrier_before_request(self):
        width, height = 511, 511
        rgba = bytearray([128, 128, 128, 255] * (width * height))

        with patch.object(nodes.requests, "post") as post, patch.object(
            nodes,
            "_single_image_to_rgba",
            return_value=(width, height, rgba, 3),
        ):
            path, exported, status = nodes.ImprintExportC2paPng().export_png(
                object(),
                api_key="testkey",
                txid="a1b2c3d4" * 8,
                anchor_ready=True,
                stego_method="imprint-stego-v3",
            )

        post.assert_not_called()
        self.assertEqual(path, "")
        self.assertFalse(exported)
        self.assertEqual(status, "")

    def test_verify_returns_current_assertion(self):
        assertion = {"actions": [{"action": "c2pa.created"}], "custom": {"x": 1}}
        response = Response({"valid": True, "assertion": assertion})
        with patch.object(nodes.requests, "get", return_value=response):
            valid, output = nodes.ImprintVerify().verify_txid("a" * 64)
        self.assertTrue(valid)
        self.assertEqual(json.loads(output), assertion)


class FakeTxpassError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


class FakeTxpassResponse:
    def __init__(self, body, status_code=200):
        self.body, self.status_code, self.headers = body, status_code, {}
        self.ok = status_code < 400

    def json(self):
        return self.body


class FakeConnection:
    version = 1
    product = "imprintai-api"

    def __init__(self, state="ready", linked=True, active_key=True, job=False):
        self.state, self.linked, self.active_key, self.job = state, linked, active_key, job
        self.calls = []

    def status(self):
        return {"state": self.state, "message": "status text",
                "approval_url": "https://txpass.app/account/connect?r=abc",
                "user_code": "BCDF-GHJK"}

    def request(self, method, url, **kwargs):
        self.calls.append((method, url))
        if url.endswith("/api/agent/account"):
            return FakeTxpassResponse({"linked": self.linked, "active_key": self.active_key})
        if "/api/status/" in url:
            return FakeTxpassResponse({"status": "broadcast", "txid": "d" * 64})
        if self.job:
            return FakeTxpassResponse({"success": True, "job_id": "j1", "status_url": "/api/status/j1"})
        return FakeTxpassResponse({"success": True, "txid": "d" * 64})


class ApiKeySafetyTests(unittest.TestCase):
    ENV = {"IMPRINT_API_KEY": "saved-key", "AWS_SECRET_ACCESS_KEY": "other-secret"}

    def test_key_is_never_sent_to_another_address(self):
        for key in ("", "typed-key", "imprint-env:IMPRINT_API_KEY"):
            for url in ("https://elsewhere.example", "http://imprintai.link",
                        "https://imprintai.link.elsewhere.example",
                        "https://imprintai.link@elsewhere.example"):
                with patch.dict(nodes.os.environ, self.ENV, clear=True), \
                        patch.object(nodes.requests, "post") as post:
                    result = nodes.ImprintLog().log_metadata(
                        model="SDXL", api_key=key, api_url=url)
                self.assertEqual(result[:2], ("", False))
                post.assert_not_called()

    def test_saved_key_reaches_default_address_without_redirects(self):
        with patch.dict(nodes.os.environ, self.ENV, clear=True), patch.object(
                nodes.requests, "post",
                return_value=Response({"success": True, "txid": "a" * 64})) as post:
            (reference,) = nodes.ImprintAPIKey().get_key()
            result = nodes.ImprintLog().log_metadata(model="SDXL", api_key=reference)
        self.assertNotIn("saved-key", reference)
        self.assertTrue(result[1])
        self.assertEqual(post.call_args.args[0], "https://imprintai.link/api/imprint")
        self.assertEqual(post.call_args.kwargs["headers"]["x-api-key"], "saved-key")
        self.assertFalse(post.call_args.kwargs["allow_redirects"])

    def test_owner_can_allow_their_own_server(self):
        env = {**self.ENV, "IMPRINT_API_URL": "http://127.0.0.1:5000"}
        with patch.dict(nodes.os.environ, env, clear=True):
            self.assertEqual(
                nodes._api_origin("http://127.0.0.1:5000/"), "http://127.0.0.1:5000")

    def test_other_secrets_cannot_be_read(self):
        with patch.dict(nodes.os.environ, self.ENV, clear=True):
            self.assertEqual(
                nodes.ImprintAPIKey().get_key("AWS_SECRET_ACCESS_KEY"), ("",))
            self.assertEqual(
                nodes._resolve_api_key("imprint-env:AWS_SECRET_ACCESS_KEY"), "")


class WorkflowFileSafetyTests(unittest.TestCase):
    def folders(self, root):
        stub = types.ModuleType("folder_paths")
        for kind in ("output", "input", "temp"):
            (root / kind).mkdir()
            setattr(stub, f"get_{kind}_directory", lambda kind=kind: str(root / kind))
        return patch.dict(sys.modules, {"folder_paths": stub})

    def test_only_comfyui_media_folders_are_readable(self):
        with tempfile.TemporaryDirectory() as folder:
            root = pathlib.Path(folder)
            with self.folders(root):
                (root / "secret").write_text("x")
                (root / "output" / "a.png").write_text("x")
                (root / "output" / "link").symlink_to(root / "secret")
                self.assertTrue(nodes._comfy_file_path(str(root / "output" / "a.png")))
                for bad in ("secret", "output/../secret", "output/link"):
                    with self.assertRaises(OSError):
                        nodes._comfy_file_path(str(root / bad))

    def test_workflow_cannot_choose_the_key_file(self):
        with patch.dict(nodes.os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "cannot choose"):
                nodes._resolve_local_prompt_key("/etc/passwd")

    def test_verify_only_contacts_imprint(self):
        with patch.dict(nodes.os.environ, {}, clear=True), \
                patch.object(nodes.requests, "get") as get:
            result = nodes.ImprintVerify().verify_txid("a" * 64, "http://127.0.0.1:8188")
        self.assertEqual(result, (False, "{}"))
        get.assert_not_called()


class TxpassAgentTests(unittest.TestCase):
    def log(self, connection, **kwargs):
        with patch.object(nodes.requests, "post") as post, patch.object(nodes.requests, "get") as get:
            try:
                return nodes.ImprintLog().log_metadata(
                    model="SDXL", api_key="typed-key", txpass=connection,
                    api_url="https://elsewhere.example", **kwargs)
            finally:
                post.assert_not_called()
                get.assert_not_called()

    def test_connection_replaces_api_key_and_fixed_origin_is_used(self):
        connection = FakeConnection(job=True)
        result = self.log(connection)
        self.assertEqual(result[:2], ("d" * 64, True))
        self.assertEqual(connection.calls, [
            ("GET", "https://imprintai.link/api/agent/account"),
            ("POST", "https://imprintai.link/api/imprint"),
            ("GET", "https://imprintai.link/api/status/j1"),
        ])

    def test_pending_agent_shows_setup_steps_and_writes_nothing(self):
        connection = FakeConnection(state="pending")
        with self.assertRaises(RuntimeError) as caught:
            self.log(connection)
        for text in ("imprintai.link/apply", "imprintai.link/dashboard", "BCDF-GHJK", "connect?r=abc"):
            self.assertIn(text, str(caught.exception))
        self.assertEqual(connection.calls, [])

    def test_unpaired_or_keyless_account_writes_nothing(self):
        for linked, active_key in ((False, False), (True, False)):
            connection = FakeConnection(linked=linked, active_key=active_key)
            with self.assertRaises(RuntimeError):
                self.log(connection)
            self.assertEqual([method for method, _ in connection.calls], ["GET"])

    def test_wrong_product_and_removed_agent_stop_the_workflow(self):
        wrong = FakeConnection()
        wrong.product = "other"
        removed = FakeConnection()
        removed.request = Mock(side_effect=FakeTxpassError("agent_removed", "Agent was removed."))
        for connection in (wrong, removed, FakeConnection(state="denied")):
            with self.assertRaises(RuntimeError):
                self.log(connection)

    def test_failed_write_is_not_retried(self):
        connection = FakeConnection()
        inner = connection.request

        def request(method, url, **kwargs):
            if method == "POST":
                connection.calls.append((method, url))
                raise FakeTxpassError("request_failed", "timed out")
            return inner(method, url, **kwargs)

        connection.request = request
        self.assertEqual(self.log(connection)[:2], ("", False))
        self.assertEqual([method for method, _ in connection.calls], ["GET", "POST"])

    def test_removal_found_at_write_time_stops_with_a_clear_message(self):
        connection = FakeConnection()
        inner = connection.request

        def request(method, url, **kwargs):
            if method == "POST":
                raise FakeTxpassError("agent_removed", "This agent was removed in Txpass.")
            return inner(method, url, **kwargs)

        connection.request = request
        with self.assertRaisesRegex(RuntimeError, "removed"):
            self.log(connection)

    def test_disabled_logging_never_touches_the_connection(self):
        connection = FakeConnection(state="pending")
        self.log(connection, enable_logging=False)
        self.assertEqual(connection.calls, [])

    def test_example_workflow_matches_node_inputs(self):
        path = NODE_PATH.parent / "example_workflows" / "txpass-agent-workflow.json"
        workflow = json.loads(path.read_text())
        for node in workflow["nodes"]:
            cls = nodes.NODE_CLASS_MAPPINGS.get(node["type"])
            if cls is None:
                continue
            types_ = cls.INPUT_TYPES()
            specs = {**types_["required"], **types_.get("optional", {})}
            widgets = [spec for spec in specs.values()
                       if isinstance(spec[0], list) or spec[0] in ("STRING", "BOOLEAN")]
            self.assertEqual(len(node["widgets_values"]), len(widgets))
            for item in node["inputs"]:
                self.assertIn(item["name"], specs)


if __name__ == "__main__":
    unittest.main()