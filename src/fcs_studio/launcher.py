"""Command-line launcher for FCS Studio."""
import sys
from pathlib import Path


def main() -> None:
    try:
        from streamlit.web import cli as stcli
    except ImportError:
        sys.exit(
            "FCS Studio requires the 'studio' extra.\n"
            "Install it with: pip install \"fcs-data[studio]\""
        )

    app_path = Path(__file__).parent / "Home.py"

    # Forward any extra CLI args (e.g. --server.port 8502) to streamlit
    sys.argv = ["streamlit", "run", str(app_path), *sys.argv[1:]]
    sys.exit(stcli.main())


if __name__ == "__main__":
    main()