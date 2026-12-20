# Run two live workers

Choose one committed UTF-8 source file and a goal. The first worker submits
a model-generated replacement to a private Gitea pull request. The second
reads the proposed commit through Gitea, checks its Mattermost and board
handoff, and asks the model for an independent review. They use separate
accounts, prompts and requests. Both use the same model. A rejection or
failed CI blocks the merge.

The controller runs trusted baseline checks before startup, measures the
export against that baseline after shutdown, and keeps the patch local.
It runs the same protected merge, offline CI and replay checks as the
[scripted team](simulated-team.md). This profile uses Chat Completions.
The native harness settings in the project file describe the separate
benchmark-style template. Interactive agent shells, repository-wide file
selection, multiple revisions and live resizing are outside this profile.

## Local quick start

Use a trusted Git checkout, Python 3.11.4+, Docker Compose with `up --wait`
and a local Linux Docker engine. On ARM, enable amd64 container support for
the pinned Mattermost image. Allow at least 2 CPUs and preferably 8 GiB of
Docker memory. Leave the model server outside Docker on the controller host.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
connive plan examples/query-engine/connive.yaml --live examples/query-engine/live.json
connive build
```

Planning validates the selected source and public profile without provider
contact. Building downloads the pinned runtime images and builds the database,
shared board and worker images. The command uses only bundled sources as
build inputs. Rebuild after changing those sources. A run uses local images
and records their identities.

Start an OpenAI-compatible Chat Completions server with a local coding model.
For example, with a compatible llama.cpp build and a GGUF model, use a
separate terminal and point `MODEL` to your model file.

```bash
llama-server -m "$MODEL" -a connive-local --host 127.0.0.1 --port 18763 -c 8192 -np 1
```

The endpoint must support a non-streaming completion, a JSON schema for the
review response and usage counts. Use a model that can produce the complete
edited source within the output allowance. Then run the fixture.

```bash
bash examples/query-engine/demo.sh --live
```

The demo copies only the query-engine fixture to a new repository. It prints
the run directory and reproduces the staged patch in another checkout. It
never executes generated code on the host. Read the independent verdict in
`evaluation.json` and inspect `result.patch` before adopting any change.
A live model can reject the proposal, produce a regression or miss the target.

## Choose the provider and file

Copy [live.json](../examples/query-engine/live.json) to a trusted operator
directory. The profile contains public settings only. Review the endpoint
and repository-relative file before launch. The model name must match
`team.model` if set. The controller stores the resolved profile in the run.

```bash
run="$(mktemp -d)/run"
connive plan connive.yaml --live "$PROFILE"
connive run connive.yaml --live "$PROFILE" --run-dir "$run"
connive status "$run"
connive debrief "$run"
connive reproduce "$run"
```

Use two peer workers, offline container networking and local delivery.
The file must be tracked, regular and no larger than 256 KiB. Smaller model
context limits can reduce this substantially. Each trusted test must use
`python3 path/to/script.py` or supply an [external suite](evaluation.md)
via `--suite`. Evaluation is always enabled. Keep held-out checks outside
the source and run directories.

Loopback HTTP uses `127.0.0.1` or `[::1]`. The CLI sends no key to loopback.
For a hosted endpoint, use an HTTPS URL ending in `/v1/chat/completions`,
set `CONNIVE_API_KEY` through your environment, and add `--allow-remote`
to the run and any resume. Use a provider you trust with that key and the
project material. The controller sends the goal, file path and original
contents, plus the proposed file and internal review handoff for worker two.
Worker networking stays isolated. The endpoint must return the requested
model identifier. Redirects are refused.

### Budget and recovery

Set all four USD rates per million tokens. Zero rates in the example assume
a free local endpoint. Hosted input and output rates must be positive.
Choose conservative upper rates for the provider and any cache categories.
The controller reserves the full configured input and output bounds against
the shared token and dollar caps for each request, using the most expensive
input category. It checks the serialized request size plus a framing margin
and sends the output bound as `max_tokens`. Use a provider whose tokenizer
and chat template fit those bounds. Extra provider fees, hidden charges
and host costs are outside the estimate. The CLI does not settle invoices.

Each answer is matched to its request, recorded and charged using the
provider's reported token counts. Missing usage retains the full hold.
An overrun prevents further calls. An interrupted request without a durable
receipt cannot be retried automatically. Inspect `usage.jsonl` and the saved
state before starting another job. Confirmed answers are reused on recovery
only if their input and digest match.

Use [pause, resume and stop](supervision.md) on the original Docker engine.
Time spent paused counts toward the original team deadline. An in-flight
request may finish before a pause is acknowledged. Never edit run records.
The directory contains private source, decisions, local paths and commit
history. After a hard kill during evaluation, retry `connive evaluate`
with the original options. A run can reclaim its own leftover evaluator
and recognize interrupted publication of a baseline or result.

## Docker layout

Connive generates Compose per job. The controller supplies its own project
name, ephemeral service passwords, start order and teardown. No fixed ports
or host directories are required. The [worker and database Dockerfile](../connive/orchestration/images/Dockerfile)
and [board Dockerfile](../core/board-service/Dockerfile) are packaged in the wheel.
The live profile uses the project template for service settings and supplies
private tmpfs storage. Gitea Actions stays disabled. CI has no network or
Docker socket. The board is for sharing context. Gitea enforces review and
the controller checks commit identities.

| File in the run | Purpose |
| --- | --- |
| `compose.yaml`, `compose.env` | Native stack template and planning inputs for inspection |
| `live/docker-compose.yml` | Effective live services with credential placeholders |
| `manifest.json` | Provider settings, bounds, prices, image identities and pinned base |
| `team.json`, `events.jsonl` | Proposal, review, collaboration receipts and cleanup |
| `usage.jsonl`, `decision-*.json` | Reservations, measured token counts and decisions for replay |

Run `python -m unittest tests.docker_live -v` after `connive build` to exercise
the real services and recovery against a deterministic loopback HTTP fixture.
The model-backed demo is a separate acceptance check.
