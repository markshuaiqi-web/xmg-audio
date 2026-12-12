"""支持 `python -m xmg_audio`（launchd 与 xmg start 都走这条入口）。"""
from .cli import main

raise SystemExit(main())
