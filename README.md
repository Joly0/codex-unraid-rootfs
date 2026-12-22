# codex-unraid-rootfs
Experimental per-command Linux rootfs patch and isolated Unraid test harness for [openai/codex#34008](https://github.com/openai/codex/issues/34008) (Codex 0.179.0).

## [Patch](./initial-rootfs.patch) · [Build](./build.sh) · [Integration test](./integration.py)

```text
Usage: bash ./build.sh TRUSTED_VENDOR_DIR CACHE_WORK_DIR
Use the official Codex 0.179.0 x86_64 Linux musl package root and an existing root-owned directory under /mnt/cache.
Requires root on Unraid x86-64, Python 3.12+, Docker, network for the build and 60 GiB free on the cache pool.
Builds in a new directory, then runs the isolated daemon test. The output remains there for inspection.
Usage: CODEX_TEST_BASE=/mnt/cache/codex-test python3 -IB ./integration.py /absolute/path/to/bin/codex
```

## [Offline tests](./test_harness.py)

```sh
python3 -IB ./test_harness.py
```

## [Original prototype results](https://github.com/openai/codex/issues/34008#issuecomment-7927468809)

I have now compiled and exercised a local Rust prototype against [0.179.0](https://github.com/openai/codex/commit/def35dcf1e9d26e96d542cbe87d9db15d088cb6b). The previous comment described a Python probe. This run used the patched CLI and a managed daemon installed by that CLI, with the original bundled Bubblewrap binary.

The prototype performs the initial-rootfs check and the unshare, open_tree, move_mount and root switch inside the short-lived Linux helper before the proc preflight in run_bwrap_with_proc_fallback. The daemon was started on the initial rootfs in a disposable outer mount namespace, without the launcher workaround.

On the same Unraid host:
- The patched CLI ran a sandboxed pwd successfully.
- Two concurrent command/exec clients read an original marker. An ordinary unmount succeeded with the daemon running. Both clients then read a replacement marker at the same path and the second ordinary unmount succeeded.
- Under workspaceWrite with networkAccess disabled and the fixture workspace explicitly listed in writableRoots, a write inside the workspace succeeded and a sibling write was denied. With just the request cwd and no explicit grant the first write had been read-only.
- A reconnected client ran pwd successfully. Daemon shutdown and test updater cleanup completed.

This tests a privileged x86-64 host with synthetic bind mounts. I have not verified unprivileged setups, a live array stop, or all policy and descriptor combinations. I would welcome guidance on whether this belongs in the Linux helper or Bubblewrap itself.

## [Interactive results](https://github.com/openai/codex/issues/34008#issuecomment-7928059505)

One more integration result for the 0.179.0 prototype. I tested a signed-in interactive session both with `--no-daemon` and with a separate patched app server listening on a private Unix socket. The latter used the normal Unraid rootfs, without the launcher namespace workaround.

The server recognized the existing ChatGPT login and ran a read-only sandbox probe. A TUI connected via `--remote` completed a live turn and ran `/bin/pwd` successfully in the workspace-write sandbox. After the TUI disconnected, a fresh API connection to the same server verified the login and read-only sandbox again. The server then stopped and the temporary socket was removed.

There was no system Bubblewrap on PATH. The CLI used its bundled copy. This covers authenticated interactive execution and a server reconnect, not automatic daemon selection, resuming an in-flight turn or a real Unraid array shutdown.

[Codex license](./upstream/LICENSE) · [Codex notices](./upstream/NOTICE)
