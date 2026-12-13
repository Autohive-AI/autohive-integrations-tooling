## Bitly local MVP

This is a partial recreation of the existing Bitly integration.
It provides `get_user`, `expand_bitlink`, and `get_clicks_summary`.
It also provides `expand_and_get_clicks` to test chained API calls.
The chained action uses `id` from the expansion response in the click-summary request.
Both expansion actions return `found: false` and a clear no-match message for an expansion
HTTP `404`. The chained action then stops before requesting analytics. Zero clicks remain
a successful result. Other API failures include the HTTP status in the error message.

Use a Bitly generic access token in the `access_token` credential field.
See [Bitly authentication](https://dev.bitly.com/docs/getting-started/authentication/).
This MVP does not set up platform OAuth.

Supply a Bitlink in `domain/hash` form, such as `bit.ly/example`.
Full URLs are not accepted. Click actions require explicit `unit` and `units` inputs.
Use `unit: day` and `units: -1` for the default period used by the existing integration.
These input rules differ from the existing integration's URL normalization and optional defaults.

Example chained-action inputs:

```json
{"bitlink": "bit.ly/example", "unit": "day", "units": -1}
```

The local recipe is in `examples/openapi/bitly`.
It contains a selected snapshot of the [official OpenAPI spec](https://dev.bitly.com/v4/v4.json),
the workflow, independent request tests, and an offline demonstration script.
The spec records the source SHA-256. The recipe adds offline examples and checks for
a valid Bitlink path and a nonblank destination. The chain rejects incomplete expansion
results before it requests analytics.

The build recipe copies the Bitly icon included with the example. The automated tests do not make live API calls.
The local demonstration uses mocked HTTP responses and does not need credentials.
