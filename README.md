---
title: Codevean Runner
emoji: 🚀
sdk: docker
app_port: 7860
---

# Codevean Runner

A small FastAPI service for running C and Python snippets in temporary working directories.

## Configure the Space

Set `RUNNER_SECRET` in the Hugging Face Space **Settings → Variables and secrets** as a secret. Requests to `/run` must include it as a bearer token. The `/health` endpoint is public and does not require authentication.

```sh
curl -X POST https://sidvean-codevean-runner.hf.space/run \
  -H "Authorization: Bearer $RUNNER_SECRET" \
  -H "Content-Type: application/json" \
  -d '{"language":"python","code":"print(input())","stdin":"hello"}'
```

The response contains `returncode`, `stdout`, `stderr`, and `timed_out`. C compilation is limited to 10 seconds, and program execution is limited to 5 seconds. Output is capped at 65,536 characters per stream.

## Security

The API requires the secret for code execution, but the per-request temporary directory and timeouts are not a security sandbox. Submitted programs execute as the container's non-root user and may access resources available inside the container (including network access). Do not expose this service to untrusted users or provide sensitive data to submitted code without adding stronger isolation and resource controls.
