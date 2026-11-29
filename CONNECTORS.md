# Connectors

Connectors are outside services the website agents can use: image and
video generators, search, 3D, and any MCP server. The Planner lists the
images and videos a site needs; while the Builder writes the page, each
one is made by a connector and put into the page. If a connector fails,
times out or is not approved, the page gets a clean placeholder, and the
build carries on either way.

Everything lives in `plugins/`:

| File | What it is |
|---|---|
| `plugins/base.py` | The `Connector` interface (and `JobConnector` for start/poll generators) |
| `plugins/registry.py` | Finds every connector by itself, and runs them with a time limit |
| `plugins/media.py` | Images (FLUX, free), Higgsfield, Hugging Face video, PixVerse, Tripo 3D |
| `plugins/search.py` | Web search (Parallel first) |
| `plugins/mcp.py` | Any MCP server listed in `connectors.json` |

## Add a connector in 5 minutes

Create **one file** in `plugins/`, for example `plugins/my_images.py`.
Nothing else needs to change: the registry picks it up on the next start.

```python
import os
import requests
from plugins.base import Connector, Tool


class MyImages(Connector):
    name = "my-images"                      # unique, lowercase
    description = "Product photos from My Images."
    paid = True                             # spends money per call?
    needs_approval = True                   # ask the person before running
    default_on = False                      # ticked in the Connectors panel by default?

    def tools(self):
        return [Tool("make_image", "Make one image from a description.",
                     {"type": "object", "required": ["prompt"],
                      "properties": {"prompt": {"type": "string"}}},
                     kind="image")]           # image | video | 3d | search | other

    def available(self):
        if not os.environ.get("MY_IMAGES_KEY"):
            return False, "Set MY_IMAGES_KEY on the server."
        return True, ""

    def estimate(self, tool, args):
        return 0.04                          # US dollars per call

    def execute(self, tool, args, timeout=120):
        try:
            r = requests.post("https://api.my-images.example/v1/generate", timeout=timeout,
                              headers={"Authorization": "Bearer " + os.environ["MY_IMAGES_KEY"]},
                              json={"prompt": args["prompt"]})
            r.raise_for_status()
            return {"ok": True, "url": r.json()["url"], "cost_usd": 0.04}
        except Exception as e:               # never raise - return the error
            return {"ok": False, "error": str(e)}


CONNECTOR = MyImages()
```

Then:

1. Put the key on the server: add `MY_IMAGES_KEY=...` to `/opt/randomgenerals/.env`.
2. Deploy. It shows up in the Connectors panel on `/workspace`.
3. Check it: `python -c "import plugins; print(plugins.listing())"`.

### The rules a connector must follow

- **Keys come only from environment variables** (or `keystore.py`). Never
  put a key in the file, and never return one: `describe()` is what the
  browser sees, and it has no keys in it.
- **`execute` never raises.** Return `{"ok": False, "error": "..."}`. The
  registry also catches anything that slips through and enforces the time
  limit.
- **Paid means approved.** A connector with `paid = True` runs only for Pro
  accounts, only after the person approves its estimated cost, and only up
  to the build's spending limit (set in the Connectors panel; the server
  caps it with `WORKSPACE_ASSET_BUDGET_MAX_USD`, default $2).
- **Return a URL** for anything the page shows (`"url": ...`). A path on
  this server (`/static/...`) is turned into a full address automatically.

## Add an MCP server - no code at all

List it in `connectors.json` at the project root:

```json
{
  "mcp_servers": [
    {
      "name": "my-mcp",
      "url": "https://example.com/mcp",
      "token_env": "MY_MCP_TOKEN",
      "description": "What it does, for the Connectors panel.",
      "kinds": {"generate_image": "image"},
      "paid": false,
      "needs_approval": false,
      "usd_per_call": 0,
      "enabled": true
    }
  ]
}
```

- `token_env` names the environment variable holding its bearer token.
  The token itself never goes in this file.
- `kinds` tells the agents which of the server's tools makes images or
  videos. Tools are listed from the server itself.
- A URL in the tool's answer (an image, video or GLB link) becomes the
  asset's URL.

## Settings

| Variable | Default | What it does |
|---|---|---|
| `WORKSPACE_ASSET_BUDGET_USD` | 0.50 | Default spending limit per build for paid connectors |
| `WORKSPACE_ASSET_BUDGET_MAX_USD` | 2.00 | The most a person can set it to |
| `PUBLIC_BASE_URL` | `https://<PUBLISH_DOMAIN>` | Turns `/static/...` asset paths into full addresses |
