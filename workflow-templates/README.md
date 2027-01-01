# Workflow references

The active Validate, Release, and manual Registry publishing workflows are
already installed in the repository's `.github/workflows/` directory. These
copies are kept as references and are included in release archives; do not copy
them into the active directory or create duplicate workflows.

The manual publishing workflow uses the configured immutable `imprintai`
publisher. Keep its Registry credential in the repository's Actions secrets;
never commit or expose it.