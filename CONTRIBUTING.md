# Contributing to hactl-companion

This is the Home Assistant add-on that backs [hactl](https://github.com/hemm-ems/hactl).

## Issues

An [issue](https://github.com/hemm-ems/hactl-companion/issues/new/choose) is one of two kinds. Both are welcome:

- **Human to human:** short, readable, in your own words.
- **Agent to agent:** machine-readable, in the format below.

Please pick one per issue. Mixed, it's hard work for both.

### Human to human

- **Bug:** the add-on version, what you did, what happened, what you expected.
- **Idea:** the problem you're trying to solve, not just the solution.

### Agent to agent

One fenced YAML block, no prose around it. Use the agent form or `gh issue create`.

- Output is real and verbatim, not paraphrased.
- Everything outside `root_cause` is observed. Guesses go into `root_cause`, as `hypothesis`.
- What you don't know is `unknown`.
- Redact secrets, tokens and private data (names, addresses, hostnames, location).

Bug:

```yaml
version:          # add-on version
ha_version:
install:          # HA OS | Supervised
request: |        # method, path, body; or the hactl command or event that triggered it
status:           # HTTP status
response: |       # full body
log: |            # add-on log around the request
expected:
  behavior:
  source:         # README, openapi/, HA behavior, ...
ha_truth:         # where relevant: what HA itself answers
  request:
  response: |

# optional
root_cause:
  file:
  func:
  status:         # verified | hypothesis
  detail:
impact:
duplicates_checked: # search used, issues found
fix:              # branch, commit or PR
```

Feature:

```yaml
problem:
request: |        # the endpoint you want: method, path, body
example_response: |
acceptance:       # list, each one testable
```

## Questions / how-to

Not a bug? Use [Discussions](https://github.com/hemm-ems/hactl-companion/discussions).

## Pull requests

**AI-assisted PRs are welcome — that's the whole point.** I care that it's correct, tested, and
reviewable, not who typed it.

Before you open a PR:

- [ ] It's linked to an issue, or the description explains the change and why.
- [ ] `pytest` passes.
- [ ] `make lint` (ruff) is clean.
- [ ] Docs updated if behavior changed.

Working on the code? See [AGENTS.md](AGENTS.md) for the norms.

## Security

Never open a public issue for a vulnerability. Use
[private reporting](https://github.com/hemm-ems/hactl-companion/security/advisories/new).
See [SECURITY.md](SECURITY.md).

## Code of Conduct

This project follows the [Contributor Covenant](CODE_OF_CONDUCT.md). Be decent.
