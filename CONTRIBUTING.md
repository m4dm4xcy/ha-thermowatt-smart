# Contributing

Thanks for helping. Bug reports, information about your heater and pull
requests are all welcome. Please follow the [code of conduct](CODE_OF_CONDUCT.md).

## Reporting bugs and heater details

- Use the **Bug report** form under Issues, and attach **Download
  diagnostics** from the device page. It removes your email, tokens, serial
  numbers and heater names.
- Security problems go through [SECURITY.md](SECURITY.md), not public issues.
- Information about your heater is valuable: its model, firmware, and what
  the app shows when a value in the diagnostics changes. Thermowatt publishes
  no API documentation, so most of what this integration knows came from
  comparing readings with the app.

## The account comes first

Thermowatt's cloud has a daily request quota of roughly 500 requests per
account, shared with the app, and repeated password logins have locked
accounts in the past. Every change must keep these rules:

- Never send a password login automatically. Logins happen only when the user
  signs in, re-authenticates or reconfigures.
- Never store the password; only the session tokens.
- Poll gently (only `/status`, 240 s at the fastest) and back off on errors and
  rate limits.
- Treat a `{"success": false}` reply as an error even when the HTTP status is
  200.
- Send every request through the client's counting method, so it shows in the
  "API requests (24 h)" sensor.

Don't test against the real cloud in loops or scripts. A few requests by hand
are fine; hundreds will lock you out for the day.

## Pull requests

- One change per pull request, with a short description of what and why.
- Write your own code. Other projects in this area have no licence, so their
  code can't be copied here. Reading them for information about the API is
  fine.
- Keep existing entity unique IDs unchanged; changing them breaks users'
  history and automations.
- Update `README.md` if you add or change entities, attributes or options.
  UI text goes in `translations/en.json`.
- Keep Home Assistant 2024.11 working (the minimum in `hacs.json`), or say
  why it needs raising.
- The hassfest and HACS checks run on every pull request and must pass.

The maintainer runs the full test suite on three Home Assistant versions
before merging. If your change needs new behaviour from the cloud, include
what you saw (with tokens and personal details removed) so it can be tested
against that.

Pull requests are merged by rebase, so keep commits tidy; the maintainer may
squash or reword them.

## Licence

By contributing, you agree that your contribution is released under the
project's [MIT licence](LICENSE).
