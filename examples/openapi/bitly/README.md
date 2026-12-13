# Local Bitly build

This recipe builds the three supported Bitly actions and one chained action.
It uses the OpenAPI generator. It does not use AI during generation.

## Build

From the repository root, use Python 3.13 or later:

```powershell
uv venv --python 3.13 .venv
uv pip install --python .venv/Scripts/python.exe -e .
.venv/Scripts/python.exe examples/openapi/bitly/build.py
```

The default output is `build/bitly-generated`. The output directory must not exist.
For another local build, use a new output directory:

```powershell
.venv/Scripts/python.exe examples/openapi/bitly/build.py --output .venv/bitly-new-build
```

The build creates the SDK integration and its generated tests.
It also copies the independent request tests, the included Bitly icon, and the Bitly notes.
The recipe needs no checkout of the integrations repository.

## Run locally

```powershell
.venv/Scripts/python.exe examples/openapi/bitly/run_local.py
```

This command runs `expand_and_get_clicks` with offline HTTP responses.
It makes two mocked requests and returns the destination URL and total clicks.
It does not need a token or make a network request. There is no web server to start.
Use `--integration <directory>` to run another generated copy.

## Test

```powershell
.venv/Scripts/python.exe -m pytest build/bitly-generated/tests -m unit -q
hiveup check structure build/bitly-generated
hiveup check sync build/bitly-generated
hiveup check fetch build/bitly-generated
hiveup check lint build/bitly-generated
hiveup check format build/bitly-generated
```

The tests cover the generated schema contracts and independent Bitly request assertions.
They check that the chained action uses the first response's ID in the second request.
They also check zero clicks, invalid inputs, missing credentials, and failed responses.
These automated tests do not verify live API behavior.

## Source specification

`openapi.json` contains three operations selected from
[Bitly's official specification](https://dev.bitly.com/v4/v4.json).
The recipe retains the referenced components and adds two offline response examples.
Version `1.0.2` adds local checks for the Bitlink path and a nonblank expansion destination.
The chain checks the destination before it requests analytics.
The `x-autohive-source` field records the source URL and SHA-256 of the original download.

To prepare a new snapshot, download the official document and use a new output file:

```powershell
curl.exe -fL https://dev.bitly.com/v4/v4.json -o .venv/bitly-upstream.json
.venv/Scripts/python.exe examples/openapi/bitly/prepare_spec.py .venv/bitly-upstream.json .venv/bitly-selected.json
```

Compare the result with the checked-in snapshot before updating it.
`prepare_spec.py` does not replace an existing output file.

## Scope

The actions are `get_user`, `expand_bitlink`, `get_clicks_summary`, and `expand_and_get_clicks`.
The generated integration uses a custom `access_token` credential.
[Bitly supports generic bearer tokens](https://dev.bitly.com/docs/getting-started/authentication/).
The MVP does not create a platform OAuth connection.

Use a dotted domain and one hash segment, for example `bit.ly/abc-123`.
The hash accepts ASCII letters, digits, periods, underscores, hyphens and tildes.
Full URLs, extra path segments, query strings, fragments and blank IDs are rejected.
Supply `unit` and `units` for click actions. Use `day` and `-1` for the existing integration's usual defaults.
The other nine actions in the existing Bitly integration remain outside this build.

## Package and upload

After the mocked tests pass, build a ZIP:

```powershell
.venv/Scripts/hiveup.exe package build/bitly-generated --output build/bitly-generated.zip
```

Upload this ZIP through your local Autohive Admin integration upload page. Connect a Bitly
generic access token and test `get_user` first. The recipe does not upload, connect an account,
or publish an integration. The icon is copied from the existing [Bitly integration](https://github.com/Autohive-AI/autohive-integrations/blob/master/bitly/icon.png).
The extracted spec retains Bitly's Apache 2.0 license metadata.

Bitly calls are not part of the automated tests. A live click-summary test needs a link
owned by the connected account and an account plan with the required analytics access.
An unmapped failed call returns the HTTP status without the provider's raw error body.

## Empty results

Version `1.0.1` returns a normal result when Bitly expansion responds with HTTP `404`:

```json
{"result": true, "found": false, "long_url": null, "message": "No matching Bitlink was found."}
```

A successful expansion returns `found: true`. In `expand_and_get_clicks`, an expansion
`404` ends the action before the analytics request. Zero clicks also remain a success.
Analytics access errors, rate limits, and server failures remain errors with their HTTP status.
