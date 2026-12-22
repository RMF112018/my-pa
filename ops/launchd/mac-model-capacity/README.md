# Mac model capacity endpoint

**Owner directive, 2026-12-21:** the scheduler must not load a model onto the Mac while the Mac is under memory pressure.

The cycles scheduler runs on the NAS and calls the Mac's Ollama directly, so it can't see the Mac's memory. `mac_model_capacity.py` answers `GET /capacity` with `{"ok": true}` only when all of these hold:

- the Mac's standing `mac-load-gate` capacity rule passes: memory pressure normal, at least 3 GiB of free + inactive memory, at least 256 MiB of free swap, and a 1-minute load below the core count;
- no other session holds a `model` slot.

Every other answer is busy, and so is no answer.

## Install (owner)

**Unexecuted procedure.** Only the one-off check in step 1 and a loopback smoke test of the endpoint have been run. Installing it opens a new port on the Mac's tailnet address, so it needs the owner's go-ahead.

1. Check the decision once: `/usr/bin/python3 -I mac_model_capacity.py --host 127.0.0.1 --once`.
2. Copy `com.mypa.model-capacity.plist.template` to `~/Library/LaunchAgents/com.mypa.model-capacity.plist`. In it, replace `__SCRIPT__` with this script's absolute path, `__TAILNET_IP__` with the Mac's tailnet address, and `__NAS_TAILNET_IP__` with the NAS's tailnet address. Then run `launchctl load` on that path.
3. From the NAS, `curl http://<tailnet-ip>:11435/capacity` should return JSON.
4. Deploy with `MY_PA_LOCAL_MODEL_CAPACITY_URL=http://<tailnet-ip>:11435/capacity` on the cycles scheduler only.

## Scheduler behavior

- **Unset (the default):** the scheduler never asks this endpoint.
- **Set:** each sweep checks capacity before it probes or calls the model. A busy, unreachable or malformed answer counts as `skipped_unavailable`. That pass makes no model call, its work stays pending, and the next cycle tries again.
- **Interactive search:** never gated.

## Hardening

- **Allowlist.** `--allow <ip>` (repeatable) answers only those client addresses; every other client gets 403. The plist template allows the NAS's tailnet address alone.
- **One request at a time.** The server is single-threaded, and a client that stalls is dropped after 5 s. A burst of requests can't become a burst of threads and `sysctl` children on the Mac.
- **No swap file is not low swap.** After a reboot macOS often has no swap file (`total = 0.00M`). That means nothing has been swapped out, so swap is not counted as a constraint. Low free swap in an existing swap file still counts as busy.

The endpoint only reads system counters and the gate's slot directory. It writes nothing.
