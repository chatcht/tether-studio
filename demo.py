"""Start a temporary, offline normalization example with synthetic images."""
import os
import tempfile
from pathlib import Path


def main():
    with tempfile.TemporaryDirectory(prefix="tether-demo-") as tmp:
        os.environ.update(TETHER_DATA=tmp, TETHER_HOST="127.0.0.1",
                          TETHER_AUTO_CONNECT="0", TETHER_SHOPIFY_MODE="mock",
                          TETHER_SHOPIFY_WRITES="0")
        from app.image_pipeline.benchmark import SCENES, write_benchmark
        from app.image_pipeline.pipeline import process_bytes
        from app.image_pipeline.schema import directive_for
        from app.image_pipeline.settings import default_settings
        from app.config import PORT
        from app.main import main as serve

        print("Preparing six synthetic images. Demo jobs are temporary.")
        write_benchmark(Path(tmp))
        settings = default_settings()
        for scene in SCENES[4:10]:
            name = scene["name"]
            source = Path(tmp) / (name + ".png")
            process_bytes(
                source.read_bytes(), source.name,
                {"title": name.replace("-", " ").title(), "vendor": "Sample"},
                settings, directive=directive_for(scene["composition"], settings),
                offline=True,
            )
        print(f"Open http://127.0.0.1:{PORT}/normalize")
        try:
            serve()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
