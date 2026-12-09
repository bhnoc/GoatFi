## What does this change?

<!-- A sentence or two. Link the issue if there is one: Fixes #123 -->

## How did you test it?

- [ ] `pytest -q` passes
- [ ] Tried it in `--mock` mode
- [ ] Tried it on real hardware: <!-- distro, Wi-Fi card, AP vendor -->

## Checklist

- [ ] New behaviour has a test (bug fixes: a test that failed before the fix)
- [ ] No PSKs, passwords, or private scan data in code, tests, fixtures or logs
- [ ] Cleans up after itself (processes, routes, rules, NetworkManager state) if it touches the Linux backend
- [ ] Docs updated (README / docs/GUIDE.md) if users will notice the change
