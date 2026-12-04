# Audit fixes — integrated verification

## Scope

Local working-tree fixes for audit F01–F15, based on revision `8673cc4937e71f5024759eb08726d1146acdb516`. Implemented by six parallel workers, then reviewed/integrated by three workers and the parent. No production deployment, restart, secret access or production database mutation was performed.

## Verified result

Integrated snapshot: `C:/Users/Nam/AppData/Local/hermes/cache/scratch/zeryn_integrated_fixes/repo`.

Command: explicit Python 3.12 with `PYTHONPATH` unset, running `../run_suite.py`. The runner disables dotenv, sanitizes secrets, restricts SQLite to scratch and blocks external connections.

Result: **1456 passed, 1 skipped, 3 warnings in 108.11s; exit 0**. The skipped descriptor-count test requires Linux `/proc`; warnings are expected configuration-security tests. Eleven attempted external connections were blocked. All three former AutoMod xfails are now ordinary passing tests.

Evidence log: `C:/Users/Nam/AppData/Local/hermes/cache/scratch/zeryn_integrated_fixes/predeploy-full.log`.

Additional gates passed: Ruff F821/E9, six-locale parity (2179 keys each), watchdog Bash syntax and diff whitespace checks.

## Fix mapping

- F01: assignment configuration checks fresh actor/bot role authority, hierarchy and permission ceilings; runtime autoroles reject unsafe grants.
- F02: dashboard/worker enforce channel-operation permission gates and worker rechecks membership/authority before operations.
- F03: peak resource checks and fail-stop job execution prevent later destructive steps after an earlier failure. No automatic rollback is promised.
- F04: image/article HTTP transport pins validated public IPs while retaining original Host/TLS identity; redirects are revalidated and environment proxies bypassed.
- F05: lifecycle operations verify service path/cwd/role/process birth identity and revalidate before signals; unrelated watchdog sweeps removed.
- F06: message cooldown and XP award share an SQLite transaction.
- F07: giveaway winners are persisted, announcement delivery leased and completion fenced; retry reuses winners.
- F08: trailing cache refresh persists final burst state, retries write failures and cancels on unload/removal.
- F09: Verify/TempVoice master toggles checked on listener/view/modal paths; necessary cleanup remains possible.
- F10: TempVoice tracking retained after failed deletion, with bounded lifecycle-managed retry.
- F11: article bytes capped before decoding/parsing.
- F12: dashboard rejects invalid XP integers/ranges before saving; bot handles invalid legacy values defensively.
- F13: authenticated/rate-limited same-origin image preview validates and reencodes bounded raster data; external CSP policy was not widened.
- F14: Docs avatar uses an existing fallback asset.
- F15: bounded markdown-aware badword and combining-mark/repeated-line flood detection, with language/emoji/ordinary repetition false-positive coverage.

Existing ban interaction and channel parent-reorder fixes were preserved and included in regression runs.

The final pre-push reviewer found and verified a tunnel PATH ownership mismatch. Watchdog now resolves the executable before launching it; the new regression failed before the fix and all nine tunnel supervision tests pass afterward. The project Model-2 gate passed after reassessment with source/test evidence.

## Limitations and rollout requirements

- Local source is changed but not committed/pushed/deployed. Production still needs a separately verified rollout; the additive giveaway migration has not run on its database.
- Giveaway delivery is not exactly-once: a crash after Discord accepts a send but before the database acknowledges it, or a worker paused beyond its lease, can repeat the same winners. Legacy ended giveaways are intentionally not replayed.
- Already-orphaned TempVoice channels cannot safely be reconstructed automatically.
- Compressed HTTP responses are rejected; article decoding assumes UTF-8; preview freezes the first animation frame.
- Synchronous DNS resolution cannot be interrupted by the transport deadline. Four active fetches are bounded, but async submissions queued before slot acquisition are not. Only the first validated DNS address is attempted.
- TLS handshake, SNI/Host, deadline interruption, truncation rejection and cleanup were tested against owned local HTTP/HTTPS servers. Live Discord destructive workflows, OAuth login, real WAN provider behavior and device reboot were not exercised.
- Some ServerBuilder persisted technical diagnostics remain English; this is not a claim of complete localized diagnostics coverage.
