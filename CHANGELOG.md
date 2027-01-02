# Changelog

All notable changes use semantic versioning.

## 1.3.2

Security fix for shared workflows, following ComfyUI Registry review.

- `output_file_path` only reads files in ComfyUI's input, output or temp folders
- The prompt key file is set with `IMPRINT_PROMPT_KEY_PATH` on your machine; a
  workflow can no longer choose it
- Imprint - Verify only contacts `https://imprintai.link` (or your own
  `IMPRINT_API_URL`) and does not follow redirects

## 1.3.1

Security fix for API-key workflows, including ones shared by other people.

- API keys are only sent to `https://imprintai.link`. Self-hosted and
  development users set `IMPRINT_API_URL` on their own machine
- Requests carrying a key no longer follow redirects
- The API Key node only reads `IMPRINT_API_KEY` or names starting
  `IMPRINT_API_KEY_`, and passes a reference rather than the key itself

## 1.3.0

- Log Provenance and Export Labelled PNG accept an optional Txpass connection
  from the separate Txpass node pack, so no API key is entered into ComfyUI
- Agents are checked against an Imprint account with an active API key before
  anything is written; setup instructions are shown when they are not ready
- API-key workflows are unchanged
- Added an example Txpass workflow
- Setup messages point to the Connect button in Txpass node pack 0.2.0

## 1.2.1

- Explicitly identify the ComfyUI client in new imprint requests instead of
  relying on server-side attribution of every API caller to ComfyUI.
- Preserve model/version, media hashing, encryption and anchor semantics.
- Bundled update only; no new Registry submission or approval is claimed.

## 1.2.0

- Added explicit sparse-safe V4 to Label Image and Export Labelled PNG (+ C2PA)
- Preserved V1 defaults and frozen V3 compatibility; V4 never silently replaces V3
- Enforced V4's 512 × 512 minimum, maximum 32 unsafe skipped cells and ten safe
  copies of each pilot/payload bit; unsafe cells remain untouched
- Documented API selection, reference-only verification and transformation limits
- Updated Pillow minimum to 12.3.0 and clarified Registry versus mirror versions

## 1.1.0

- Added opt-in `imprint-prompt-enc-v1` prompt encryption using AES-256-GCM,
  PBKDF2-SHA256 passphrases, or a portable raw 32-byte local key file
- Added local salted input-summary hashes and prompt-size limits so encryption
  never falls back to plaintext

## 1.0.1

- Added the complete Apache-2.0 licence text
- Corrected extracted-source checksum instructions and release packaging
- Published GitHub Actions definitions as inactive templates until repository
  workflow permission is granted

## 1.0.0

- Initial public package of the ImprintAI ComfyUI provenance nodes
- Real-reference polling with cross-origin API-key protection
- Exact-pixel v1 and transform-resistant v3 labelling
- Dedicated labelled PNG export with explicit C2PA signing status
- Environment-based API-key node and public transaction verification