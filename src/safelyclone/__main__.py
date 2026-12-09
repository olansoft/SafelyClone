"""支持 `python -m safelyclone`。"""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
