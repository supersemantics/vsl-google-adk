# Upstream source

`small-business-loan-agent/` is copied, **unmodified**, from Google's open-source ADK recipes. The
demo imports and runs it as it is; anything the demo adds lives in the folder above, never here.

| Folder | Repository | Commit | License |
|---|---|---|---|
| `small-business-loan-agent/` | https://github.com/google/adk-samples, `contrib/python/small-business-loan-agent` | `f303a3db4e89284eaf54cf2e19b0c7ad399e07a3` (2026-12-23) | Apache-2.0 (`LICENSE`) |

Copied: `app/`, `README.md` and `.env.example`. Not copied: tests, sample data, `Makefile`,
`manifest.yaml`, `pyproject.toml` and the diagram.

In the demo's `documents/`, `coffee-roasters-150k.pdf` is upstream's
`data/sample_applications/sample_application_complete.pdf`, renamed. `coffee-roasters-700k.pdf` was made
with upstream's `data/generate_sample_applications.py` from the same application, with the loan
amount changed to $700,000 and the purpose to Expansion.
