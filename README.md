# Chesterfield Police Alerts public website

This is an unofficial public website showing reported Chesterfield County police calls. Call 911 for emergencies.

The collector runs independently in GitHub Actions and stores only filtered public data on the `public-data` branch. It does not access the private local database. Public records are retained for 30 days. Only reviewed call types are listed; sensitive and unrecognized types are omitted. Locations are approximate.

## Setup after approval

1. Create the public repository `dsl3zm/chesterfield-police-alerts` and upload the contents of the generated bundle as its initial commit on `main`.
2. In the repository settings, set **Pages → Build and deployment → Source** to **GitHub Actions**.
3. Add a repository Actions secret named `PUBLIC_SITE_PRIVACY_KEY`, containing a random value such as the output of `python3 -c 'import secrets; print(secrets.token_hex(32))'`. Keep this key unchanged so withheld-call counts remain consistent.
4. Add the repository Actions variable `PUBLIC_SITE_ENABLED` with the value `true`.
5. Run **Update public police alerts** from the Actions tab.

The workflow runs every 15 minutes. GitHub may delay scheduled runs. If collection fails, the workflow stops without replacing the published site.

## Local build

```bash
python -m pip install -r requirements.txt
python -m playwright install chromium
python public_site.py update --state _state/state.json --output _site --local-preview
python -m http.server 8766 --bind 127.0.0.1 --directory _site
```

The generated links use the configured site URL. Pass `--site-url http://localhost:8766/` to the update command for a local preview at the root of that server.
