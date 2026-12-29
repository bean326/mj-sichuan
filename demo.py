"""独立计分 DEMO，沿用 mjjf 自己的参数和数据库。"""

import sys
from pathlib import Path


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent / 'mjjf'))
    from app import main

    main(default_port=8001)
