# Security

tesla_mtc handles your Tesla and MTC login details and submits claims for real money, so security
reports are welcome.

## Supported versions

Only the [latest release](https://github.com/WesSec/tesla_mtc/releases/latest) gets fixes.

## Reporting a problem

Do not describe the problem itself in a public issue. Use **Security → Report a vulnerability** on
GitHub if that button is available. Otherwise open an issue that only says you want to report a
security problem, and a maintainer will arrange a private way to share the details.

Never include refresh tokens, passwords, your IBAN, your VIN or unedited logs, also not in a private report.

## If your details leaked

- **Tesla refresh token:** change your Tesla password, then create a new token.
- **MTC password:** change it at MTC and check your recent claims.

## Running it safely

- Keep `.env` and `data/tesla_token.json` readable by yourself only.
- The web interface has no password by default. Set `RUNNER_TOKEN` when others can reach it, and do not
  make it reachable from the internet. See [docs/web-runner.md](docs/web-runner.md).
