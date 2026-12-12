"""`python -m runwatch`: one portable command line (Windows cannot exec the extensionless bin/runwatch)."""
import sys

from .cli import main

sys.exit(main())
