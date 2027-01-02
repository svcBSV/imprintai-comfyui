# ImprintAI Provenance for ComfyUI

Opt-in ComfyUI nodes for recording AI-generation provenance with ImprintAI,
embedding a confirmed Bitcoin SV transaction reference into an image, and
exporting a labelled PNG with an optional C2PA manifest.

**Version:** 1.3.2

Version 1.3.0 adds optional Txpass agent access (see below).

Since 1.2.1 the nodes explicitly declare `software_agent: "ComfyUI"` when
logging provenance. This distinguishes ComfyUI from other API callers without
changing the model name or model version.
**Default API:** <https://imprintai.link>  
**Licence:** Apache-2.0

This repository contains client-side ComfyUI integration code only. The
ImprintAI API, account system, transaction broadcaster, signing service, and
private operational configuration are not included.

## Installation

Requires Python 3.11 or newer and Pillow 13.0.0 or newer. Older Pillow
releases have known image-decoding and PDF-processing security vulnerabilities.
The requirements also enforce certifi 2026.10.19 or newer (updated trusted
certificate roots) and idna 3.15 or newer (domain-name input validation).
For an existing installation, run
`python -m pip install --upgrade -r requirements.txt` in this package's directory,
then restart ComfyUI.
If your ComfyUI installation uses Python 3.10, upgrade its Python runtime
to 3.11 or newer before reinstalling these requirements; Pillow 13 cannot
be installed on Python 3.10.

### ComfyUI Manager

The official listing is
<https://registry.comfy.org/publishers/imprintai/nodes/imprintai-provenance>
under publisher `imprintai`. Txpass agent access needs 1.3.0 or newer, and V4
needs 1.2.0 or newer. Versions up to 1.2.0 were marked
`NodeVersionStatusFlagged`, and 1.3.2 had not been reviewed when it was
released. Check the live listing: if Manager does not offer an approved 1.3.2,
use the GitHub release or the compatibility mirror. Remove any older copy of
these nodes first; two copies stop the Txpass connection from working.

### Git

```bash
cd ComfyUI/custom_nodes
git clone https://github.com/svcBSV/imprintai-comfyui.git
cd imprintai-comfyui
python -m pip install -r requirements.txt
```

Restart ComfyUI completely after installation or update.

### Tagged release

Download a tagged source archive from
<https://github.com/svcBSV/imprintai-comfyui/releases> and extract it to:

```text
ComfyUI/custom_nodes/imprintai-comfyui/
```

The Python files must be directly inside that directory, not another nested
folder. A versioned compatibility mirror remains at
<https://imprintai.link/comfyui/> while existing direct links migrate.

After extraction, verify the distributed source files from the package root:

```bash
sha256sum -c CHECKSUMS.sha256
```

`CHECKSUMS.sha256` covers the listed source and documentation files inside the
release; it is not a checksum of GitHub's generated ZIP or tar archive.

## API key

Create an approved ImprintAI account and API key through
<https://imprintai.link>. The recommended approach is to set
`IMPRINT_API_KEY` in the environment used to start ComfyUI, then connect
**Imprint - API Key** to the nodes that require it. Do not put an API key in a
workflow intended for sharing.

No node sends media or metadata when `enable_logging` is false. When logging or
final export is enabled, the relevant metadata and image are sent to the
configured API. ImprintAI processes uploaded media transiently; prompts and
other submitted metadata may be retained and published unencrypted on a public
blockchain. Omit private prompt text, use prompt encryption below, or submit an
appropriate summary/hash.

## Connect an agent with Txpass (no API key in ComfyUI)

You still need your own Imprint account and API key. The key stays on the
website. Instead of typing it into ComfyUI, you approve this machine as an agent
with your passkey, and you can remove it at any time without changing your key.

1. Get your free API key at <https://imprintai.link/apply>.
2. Pair your Txpass ID on your Dashboard: <https://imprintai.link/dashboard>.
3. Install the **Txpass** node pack (`comfyui-txpass`, 0.2.0 or newer) from ComfyUI
   Manager. Disable or remove any older copy of the ImprintAI nodes.
4. Add **Txpass - Connect Agent**, set `product` to `imprintai-api`, and connect
   `connection` to the `txpass` input of **Log Provenance** and **Export
   Labelled PNG**. Or open `example_workflows/txpass-agent-workflow.json`.
5. Click **Connect** on the Txpass node, then **Approve**, using the same Txpass
   ID you paired. When the node shows Connected, queue the workflow.

These steps are also at <https://imprintai.link/docs#agent-flow>.

A connected agent is always used instead of an API key, and only with
<https://imprintai.link>. Nothing is written unless the agent's Txpass ID is
paired with an account that has an active key. Usage counts toward that
account's plan. Remove the agent at <https://txpass.app/account>.

Anyone who can use your ComfyUI can use its connected agent until you remove it,
and any installed node can read files on that machine. Install only node packs
you trust.

## Safe workflow

```text
KSampler -> VAE Decode (IMAGE) ------------+-> Imprint - Log Provenance
                                            |            |
                                            |            +-> txid ---------+
                                            |            +-> anchor_ready -+
                                            |                              |
                                            +------------------------------+
                                                                           v
                                      Imprint - Export Labelled PNG (+ C2PA)
                                                                           |
                                                                           v
                                                              final PNG in output/
```

Only a real, non-mock `broadcast` or `confirmed` transaction produces a
64-hex `txid` with `anchor_ready=true`. A job ID is never a provenance
reference and must never be embedded. Pending jobs are polled for a bounded
period; timeout or failure leaves the reference empty and the anchor unready.

Do not route the dedicated export back through ComfyUI's native **Save Image**
node. Re-encoding can remove C2PA/JUMBF metadata. The exporter intentionally
returns a file path rather than an IMAGE preview.

## Nodes

### Imprint - API Key

Points the other nodes at the key in `IMPRINT_API_KEY`, or a variable whose name
starts `IMPRINT_API_KEY_`. Its output is a reference, not the key, so other nodes
cannot read it. The Log and Export nodes only send a key to
<https://imprintai.link>.

### Imprint - Log Provenance

Calculates the public `icph1` canonical pixel hash from one connected IMAGE,
derives a deterministic input-summary hash, and optionally asks ImprintAI to
anchor metadata. It returns:

- `txid`: a real 64-hex transaction reference, or an empty string
- `anchor_ready`: true only when that reference is eligible for labelling
- `output_hash`: SHA-256 only when an exact already-encoded file path is given
- `canonical_pixel_hash`: LSB-invariant `icph1` hash of connected pixels
- `input_summary_hash`: deterministic hash of supplied generation inputs

By default, optional prompts and workflow JSON may become public. The
exact-file hash is deliberately separate from the in-memory image hash.

#### Encrypting prompts locally

**Encrypt prompts locally** on the Log Provenance node is opt-in and defaults
to off for workflow compatibility. When enabled, raw `prompt` and
`negative_prompt` are omitted from the request. Their canonical UTF-8 JSON is
encrypted on this machine in an `imprint-prompt-enc-v1` envelope at the
top-level `encryptedPrompts` request field; public model and generation
settings can remain visible.

Choose `passphrase` and supply a passphrase (or set
`IMPRINT_PROMPT_PASSPHRASE`), or choose `local-key` and set
`IMPRINT_PROMPT_KEY_PATH` to a file containing exactly 32 raw bytes. A
base64-encoded 32-byte `IMPRINT_PROMPT_KEY` is also accepted when no key path
is supplied. Keep the passphrase/key yourself: ImprintAI never receives it and
cannot recover encrypted prompts. The node uses AES-256-GCM with a random DEK,
separate random 12-byte content and wrapping IVs, and PBKDF2-SHA256 with
310,000 iterations for passphrases.

The encrypted prompt JSON is conservatively limited to 4096 UTF-8 bytes and
the complete canonical envelope to 8192 bytes. In encrypted mode, workflow
metadata containing nested prompt/negative-prompt field names is rejected
rather than risking a plaintext leak. Its
`inputFingerprint` is calculated locally as SHA-256 of a random salt plus
canonical plaintext; it is not a plaintext fallback or a decryptable copy.
The input-summary hash is also calculated locally with this random salt.

### Imprint - Label Image

Embeds a confirmed reference into an IMAGE tensor for stego-only workflows.
`imprint-stego-v1` authenticates the original canonical pixels.
`imprint-stego-v3` and `imprint-stego-v4` are transform-resistant and may recover the reference after
common resizing and recompression. V4 keeps the fixed eleven-vote map while
leaving unsafe cells untouched, requiring ten safe cells per bit and at most
32 skipped cells overall. Its distinct `IMV4` magic is not a V3 upgrade in place.
Smooth or clipped images can still require V1. See `/spec/imprint-stego-v4.md`
for the limits and the reference-only trust boundary. Neither robust format
promises recovery after arbitrary transformations.

Reference recovery does not prove transformed pixel equality.
The legacy v2 method is decode-only and is not offered for new labels.

Native Save Image may be used for this stego-only output, but it cannot
preserve a C2PA manifest.

### Select V4 explicitly

1. Update to package 1.2.0 or newer and fully restart ComfyUI. Avoid duplicate
   installations of the nodes.
2. Connect `image`, the real anchored `txid`, and `anchor_ready` to **Label
   Image** or **Export Labelled PNG (+ C2PA)**.
3. Select `stego_method=imprint-stego-v4`; V1 remains the default.
4. V4 requires at least 512 × 512 pixels, at most 32 skipped unsafe cells and
   ten safe copies of every pilot/payload bit. Export runs this check before
   upload. Existing-reference finalization never broadcasts a second transaction.
5. Upload the PNG to <https://imprintai.link/decode> to recover and verify its
   reference. Keep the dedicated exported file intact for C2PA inspection.

Passing preflight is not a guarantee against compression, resizing, cropping
or screenshots. No automatic V3-to-V4 upgrade or relaxed admission is provided.
Use <https://imprintai.link/embed> transaction-free test mode to assess an image
without broadcasting; those random test references are not real anchors.

### Imprint - Export Labelled PNG (+ C2PA)

Sends the source image and confirmed reference to the dedicated finalization
endpoint and writes the exact returned PNG bytes. A valid labelled PNG remains
exportable when C2PA signing is unavailable or fails.

The `c2pa_status` output is one of:

- `signed`: a cryptographic C2PA signature was added
- `not-configured`: no signer was available
- `failed`: signing failed, but the returned PNG still has its provenance label

A cryptographically signed manifest does not imply C2PA certification,
membership, public trust-list inclusion, or acceptance by every verifier.
Trust is verifier-dependent.

### Imprint - Verify Transaction

Queries the public verification endpoint for a 64-hex transaction reference
and returns the current assertion metadata. This verifies the service's chain
record; exact-file v1 and transformed-copy v3/v4 have different media claims as
described above.

## Versioning and compatibility

Releases follow semantic versioning. Patch releases preserve node interfaces,
minor releases may add backwards-compatible inputs or nodes, and major
releases may change workflows or API contracts. The package version appears in
`pyproject.toml`, `release.json`, and `imprint_nodes.__version__`; CI requires
them to match.

The default API URL is stable, but every networked node exposes `api_url` for
self-hosted or development use. To send an API key anywhere else, also set
`IMPRINT_API_URL` to the same address before starting ComfyUI. This also applies
to Imprint - Verify.

Workflows cannot choose which files are read: `output_file_path` must be inside
ComfyUI's input, output or temp folder, and a prompt key file is set with
`IMPRINT_PROMPT_KEY_PATH`. Cross-origin status URLs returned during
polling are ignored so an API key is not sent to another origin.

## Development

```bash
python -m unittest discover -s tests -p "test_*.py"
python scripts/validate_distribution.py
```

The repository's workflows are already installed under `.github/workflows/`.
The copies in [workflow-templates](workflow-templates/) are references only;
do not copy them into the active directory as duplicate workflows. See
[CONTRIBUTING.md](CONTRIBUTING.md) for release steps.

## Support and security

Use GitHub Issues for reproducible node defects and documentation problems.
Account approval, billing, transaction, and hosted API incidents belong to the
ImprintAI service support channel rather than this client repository.

Do not open a public issue for a suspected credential leak or exploitable
security problem. Follow [SECURITY.md](SECURITY.md).