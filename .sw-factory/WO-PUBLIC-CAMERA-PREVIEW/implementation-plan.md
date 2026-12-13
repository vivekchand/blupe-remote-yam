# Serve the existing public camera preview script

Plan written before source edits. Current native main was verified through GitHub as43c34e0c15176dcceda3f7ed59244d9a9fcbe6d3. Actual public workflow 49047867467 identified 401 for /static/camera-preview.js, while the native hosted document explicitly loads that existing file. The exact public static GET allowlist omits it, so a new anonymous visitor cannot load it.

Add only this exact existing JavaScript path to the native read-only static GET set. Do not add a wildcard, alter API/session/visitor authorization, change POST handling, modify the script, acquire a robot session or create a new control path. Shared runner changes belong in codex-runner according to native AGENTS.md. Root owns normal publication, CI, merge and downstream version/pin promotion.

First add an ASGI regression using the existing inert HostedTests fixture. Assert GET returns the exact existing script bytes and JavaScript content type without cookies or a visitor/session/provider being created. Verify POST to that path and unauthenticated control/API paths remain denied, unknown static paths remain denied, and unrecognized Host remains rejected. Run the new guard red against unchanged43 source, apply the one-path fix, then rerun the guard and relevant hosted tests. No socket server, model call, camera acquisition or robot movement is needed.

Ask dataset_readiness for independent review of the exact source/test delta. Preserve the observed production failure until normal released native installation and public verification establish the actual fix. A source merge alone is not installed proof.
