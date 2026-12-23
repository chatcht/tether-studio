# Tether Studio · Tethered shooting and product photography

Capture from a USB camera with gPhoto2, organize a shoot, and review consistent product crops in a local browser. Connect Shopify for catalog work or OpenRouter for AI-assisted image processing. You can try the review workflow without a camera, store or API key.

![Tether Studio showing six synthetic framing tests in the Normalize review queue](docs/preview.png)

*The demo uses geometric stand-ins to test scale, margins and manual review.*

## Try the review queue

On Linux, install Python 3.11+ and ImageMagick 7 (the `magick` command). The core server uses the Python standard library. Tested with Python 3.14.

```sh
git clone https://github.com/chatcht/tether-studio.git
cd tether-studio
bash scripts/check-install.sh
python3 demo.py
```

Open [Normalize](http://127.0.0.1:4173/normalize) when the server starts. Select a card to compare the original with its output. Look for the bag strap flagged for review. Stop with Ctrl+C. The demo uses a temporary photo directory. Run it before configuring credentials, since other pages still use the normal integrations.

## Start a real shoot

```sh
python3 server.py
```

| Task | Where to start |
| --- | --- |
| Capture | Install gPhoto2, check `gphoto2 --auto-detect`, close other camera apps and select **Connect** in [Tether](http://127.0.0.1:4173/tether). Camera support varies by model. |
| Review | Add copies of photos in [Normalize](http://127.0.0.1:4173/normalize). Check placement, framing and background before approving. Some processing steps require OpenRouter. |
| Plan a shoot | Connect a store in [Setup](http://127.0.0.1:4173/setup), then open **Shoot list** to find products needing images. |
| Verify locally | Run `bash scripts/ci.sh` on a fresh checkout for the test suite, synthetic approval and mock publication, and backup round trip. |

## Configure integrations

Start with a clean checkout. Keep the server on loopback on a trusted machine. Local mode can run without authentication and has access to files and connected devices. Do not expose it to the internet.

- **Shopify** uses same-organization client credentials. Use a development store first. Set `TETHER_CATALOG_TAG` in the shell to limit the shoot list and dashboard to a Shopify tag. The default covers the whole catalog. Refresh cached results after changing tags.
- **Publishing** defaults to mock mode. Normalize records mock publishes in `data/mock-shopify/`. Mock mode applies to writes. Configured integrations can still read catalog data. Live changes require both `TETHER_SHOPIFY_MODE=live` and `TETHER_SHOPIFY_WRITES=1`. Review every replacement because publishing can remove existing product media.
- **OpenRouter** is optional for the demo and capture. AI tools can send images and prompts to external providers and incur charges. Use only material you have permission to share.
- **Local files** include credentials in `.env` and photos, jobs and caches in `data/`. Both are ignored by Git. Back up originals separately. Export `TETHER_DATA` to choose another data directory, `TETHER_PORT` to change ports or `TETHER_AUTO_CONNECT=1` to reconnect a camera automatically.

See [.env.example](.env.example) for settings and [requirements.txt](requirements.txt) for optional search and desktop dependencies.

[MIT license](LICENSE)
