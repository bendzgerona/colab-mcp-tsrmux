# colab-mcp-tsrmux

Run Google Colab's MCP server from OpenCode (or any MCP client) on Termux, a
phone, or any headless box — without browser-based OAuth.

## The problem

`https://colaboratory.googleapis.com/mcp` is an OAuth-protected remote MCP
server. It publishes no authorization-server metadata and does not support
dynamic client registration, so `opencode mcp auth colab` fails with
`Incompatible auth server: does not support dynamic client registration`.

Its tools also need a token carrying the
`https://www.googleapis.com/auth/colaboratory` scope. A plain
`gcloud auth print-access-token` token does not have it.

## The fix

1. Create Application Default Credentials (ADC) **with the Colaboratory
   scope**.
2. Point OpenCode at a small local stdio proxy that forwards JSON-RPC to the
   remote Colab endpoint using that ADC token.

## Setup

Requirements: `gcloud`, `python3`, OpenCode.

The Colab API must be enabled in the quota project that ADC bills to:

```sh
gcloud services enable colaboratory.googleapis.com --project=<your-project>
```

### 1. Log in headlessly

On a desktop with a browser:

```sh
gcloud auth application-default login \
  --scopes=https://www.googleapis.com/auth/colaboratory,https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/userinfo.email
```

On Termux / SSH (no local browser), use the pty driver:

```sh
python3 adc_login.py --url-file /tmp/adc.url --code-file /tmp/adc.code &
sleep 5 && cat /tmp/adc.url
```

Open the URL on any device signed in as the same Google account, approve the
Colaboratory scope, copy the verification code, then:

```sh
printf '%s\n' '<code>' > /tmp/adc.code
```

The driver sends the code to gcloud and writes
`~/.config/gcloud/application_default_credentials.json` with the right scopes.

### 2. Register the proxy

```sh
./install.sh
```

That rewrites the `colab` entry in `~/.config/opencode/opencode.json` to a
local stdio server:

```json
"colab": {
  "type": "local",
  "command": ["/usr/bin/python3", "/path/to/colab_token_proxy.py"],
  "enabled": true
}
```

Check it:

```sh
opencode mcp list    # colab  connected
```

## Verify

```text
colab_get_subscription   -> plan / runtime quota
colab_list_runtimes      -> existing runtimes
colab_create_runtime     -> start a runtime
colab_execute_code       -> run Python in it
```

A token without the Colaboratory scope returns
`Request had insufficient authentication scopes.`

## Files

| file | purpose |
| --- | --- |
| `colab_token_proxy.py` | MCP stdio ⇄ Colab HTTPS proxy; fetches a fresh ADC token on demand and caches it in memory only |
| `adc_login.py` | drives `gcloud auth application-default login` over a pty so it works with no browser |
| `install.sh` | registers the proxy in `opencode.json` (with a timestamped backup) |

## Notes

- No credentials are stored by the proxy. The token lives in gcloud's ADC file
  (mode `0600`) and in process memory.
- The proxy forwards server notifications as well as responses, so tools that
  stream progress work.
- gcloud access tokens last ~60 minutes; the proxy refreshes at 45 minutes.
- The proxy reads `quota_project_id` from the ADC file and sends it as
  `x-goog-user-project`; the Colab API rejects ADC calls without it. Override
  with `GOOGLE_CLOUD_QUOTA_PROJECT`.
- `adc_login.py` sets `OAUTHLIB_RELAX_TOKEN_SCOPE=1` because Google returns the
  granted scopes in a different order plus `openid`, which oauthlib otherwise
  treats as a fatal scope change after the code has already been redeemed.
- `COLAB_MCP_URL` overrides the endpoint.
