# Gemini location diagnostics

This is a read-only connectivity probe. It does not index Confluence, query the
database, change key failover state, or print API keys. Run it from the
repository root in the Render service shell and on Windows locally:

```powershell
python -m scripts.diagnose_gemini_location --slot primary
```

The script selects the already-configured `SLACK_API_KEY_1` without displaying
it. To compare a different existing key, use its slot name (for example
`secondary` or `slot_3`). Do not paste a key into the command or logs. Locally,
the script reads the normal process environment and `.env` if present.

## Temporary protected Render endpoint

The application also exposes `GET /internal/diagnostics/gemini-location` for
the same probe. This route is omitted from OpenAPI. It returns 404 and performs
no diagnostic work unless `DIAGNOSTIC_TOKEN` is configured. With the token set,
requests must provide the exact value in the `X-Diagnostic-Token` header;
missing or incorrect tokens receive 401. The endpoint always uses the primary
configured Gemini key and never returns or logs tokens, API keys, headers, or
provider exception messages.

To enable it temporarily:

1. Generate a high-entropy token locally (for example,
   `python -c "import secrets; print(secrets.token_urlsafe(32))"`).
2. In the Render Dashboard, open the BROK web service's **Environment** page and
   add `DIAGNOSTIC_TOKEN` with that value. Save and allow Render to restart the
   service. Do not send the value in chat, a URL, or logs.
3. Call it from PowerShell, replacing the host with the service's Render URL.
   The secure prompt avoids putting the token in the command history:

```powershell
$secure = Read-Host "Diagnostic token" -AsSecureString
$pointer = [IntPtr]::Zero
try {
    $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    $token = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
    Invoke-RestMethod `
        -Method Get `
        -Uri "https://<service>.onrender.com/internal/diagnostics/gemini-location" `
        -Headers @{ "X-Diagnostic-Token" = $token }
} finally {
    if ($pointer -ne [IntPtr]::Zero) {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
    }
    Remove-Variable token -ErrorAction SilentlyContinue
}
```

After diagnosis, remove `DIAGNOSTIC_TOKEN` from the Render Environment page and
redeploy/restart. Then remove the marked temporary route from `src/main.py` and
the token entry from `render.yaml` in the follow-up cleanup change.

## What the results establish

- `outbound_ipv4` / `outbound_ipv6` query the corresponding ipify endpoints,
  with no Gemini credentials sent. IPv6 being unavailable is reported rather
  than treated as a Gemini failure.
- `google_api_host` checks DNS/TLS/HTTP reachability to Google's API host
  without authentication. Any HTTP response establishes host reachability;
  it does not establish API-key authorization.
- `gemini_embedding` makes exactly one small `gemini-embedding-001` retrieval
  embedding request with the configured 384-dimensional output. It does not
  invoke BROK ingestion or RAG retrieval. Failure output includes only key-slot
  label, status, exception class, and a location-error yes/no marker.
- A `400` location-restriction result proves the API returned that policy error
  for this request, but the public API does not reveal the internal stage at
  which it was rejected. It returns no embedding, so this diagnostic cannot
  prove a particular backend processing boundary.

Compare the same slot's result from Render and a local supported network.
Compare the reported public IP with independent IP-geolocation data, but treat
that data only as a database estimate: neither it nor Render's service region
proves Google's own location classification. Record the Render service region
from its Dashboard and the service's **Connect → Outbound** IP ranges; Render
may use any address in those ranges.

## Interpreting and correcting a location mismatch

Google's [Gemini API available-regions list](https://ai.google.dev/gemini-api/docs/available-regions)
lists countries and territories, including Singapore, Germany, and the United
States. It does not certify individual Render regions or Render egress IPs.
Render currently offers Oregon, Ohio, Virginia, Frankfurt, and Singapore; confirm
the current choice in the Dashboard. Keep the physical Render region, observed
egress IP/geolocation, and Google's actual API response as separate evidence.

If the same key succeeds locally but returns the location restriction from
Render, capture the UTC time, service region, observed outbound IPv4/IPv6 result,
and sanitized status from this script. Report an incorrectly classified IP via
[Google's IP problems form](https://support.google.com/websearch/contact/ip);
Google notes updates can take more than a month and it does not individually
follow up. Also contact [Render Support](https://render.com/support) with the
service, region, time, and outbound IP-range information and ask whether the
egress address/range is expected for that region.

If relocating is warranted, Render does not support changing an existing
service's region. Create a replacement service in a candidate Render region,
reapply the existing environment configuration and deployment settings, and
validate this one-request probe before switching traffic. The country list
alone is not evidence that a specific candidate's egress will pass Google's
location checks; do not select a new region or migrate production until tested.
Do not run the 100-case RAG evaluation until this embedding probe succeeds in
production.
