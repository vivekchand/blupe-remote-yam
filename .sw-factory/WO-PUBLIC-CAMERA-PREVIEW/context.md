# Public camera preview context

Status: in review, software source approved. Actual native main 43c34e0c15176dcceda3f7ed59244d9a9fcbe6d3 was checked through GitHub before edits.

Actual public workflow 49047867467 identified 401 for /static/camera-preview.js. Native hosted.html explicitly loads that existing file, but the exact static GET set omits it. This is the verified source defect; model-state.js was only an earlier hypothesis and is not changed here.

Reuse HostedRunner's existing exact read-only static file path and the HostedTests ASGI fixture. The fix adds one exact GET member. It does not change the file, use a wildcard, alter API/session/visitor authorization or add a new control path.

Native AGENTS.md assigns shared runner/UI work to codex-runner. The integration harness authorization contract covers the requested playground fix and normal public source delivery. Root owns the normal PR, current CI, merge, downstream pin and installed verification. No physical-test permission is exercised by these inert tests.
