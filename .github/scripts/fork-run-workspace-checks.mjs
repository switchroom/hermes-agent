// Nous's workspace-check runner with its cap read from WORKSPACE_CHECK_CONCURRENCY. Kept only for the
// fork-only test apps/desktop/scripts/run-workspace-checks.test.mjs; delete the two together.
process.argv.push('--concurrency', process.env.WORKSPACE_CHECK_CONCURRENCY ?? '2')
await import('./run-workspace-checks.mjs')
